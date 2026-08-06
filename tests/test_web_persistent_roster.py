from __future__ import annotations

import functools
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "web/index.html"
WEB = ROOT / "web"


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        return


class PersistentRosterSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = HTML.read_text()

    def test_core_and_on_deck_tabs_precede_setup_filters(self):
        core = self.html.index('data-list="core"')
        on_deck = self.html.index('data-list="on_deck"')
        day = self.html.index('data-list="day"')
        self.assertLess(core, on_deck)
        self.assertLess(on_deck, day)
        self.assertIn('class="chip active" data-list="core"', self.html)

    def test_core_is_the_initial_mode_and_counts_are_available(self):
        self.assertIn("mode='core'", self.html)
        self.assertIn("core:c('core')", self.html)
        self.assertIn("onDeck:c('on_deck')", self.html)

    def test_rows_expose_membership_without_replacing_recommendations(self):
        self.assertIn("deskLaneBadge", self.html)
        self.assertIn("d.desk_lane==='core'", self.html)
        self.assertIn("d.desk_lane==='on_deck'", self.html)

    def test_on_deck_and_trade_tab_copy_distinguish_candidates_from_readiness(self):
        self.assertIn("Five rotating discoveries to monitor, not trade", self.html)
        self.assertIn("Candidates may still be waiting for a trigger", self.html)
        self.assertIn("No day-trade candidates right now.", self.html)
        self.assertIn("No swing-trade candidates right now.", self.html)

    def test_missing_core_coverage_is_actionable(self):
        self.assertIn("Core coverage incomplete", self.html)
        self.assertIn("feed?.desk_roster?.missing_core", self.html)


class PersistentRosterBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(QuietHandler, directory=str(WEB))
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def test_core_default_and_on_deck_switch_use_independent_lanes(self):
        page = self.browser.new_page(viewport={"width": 1440, "height": 1000})
        page.goto(self.base, wait_until="domcontentloaded")
        page.locator("#rankList a.row").first.wait_for(state="visible")

        self.assertIn("active", page.locator('[data-list="core"]').get_attribute("class"))
        self.assertEqual(page.locator("#rankList .rowWrap").count(), 15)
        self.assertEqual(page.locator("#rankList .deskLaneBadge.core").count(), 15)

        page.locator('[data-list="on_deck"]').click()
        self.assertEqual(page.locator("#rankList .rowWrap").count(), 5)
        self.assertEqual(page.locator("#rankList .deskLaneBadge.onDeck").count(), 5)
        self.assertCountEqual(
            page.locator("#rankList .sym").evaluate_all("nodes => nodes.map(node => node.firstChild.textContent.trim())"),
            page.evaluate("Object.entries(data).filter(([, row]) => row.desk_lane === 'on_deck').map(([ticker]) => ticker)"),
        )
        page.close()

    def test_trade_tabs_never_show_on_deck_but_keep_wait_candidates(self):
        page = self.browser.new_page(viewport={"width": 1440, "height": 1000})
        page.goto(self.base, wait_until="domcontentloaded")
        page.locator("#rankList").wait_for(state="visible")

        for mode, empty_copy in [
            ("day", "No day-trade candidates right now."),
            ("swing", "No swing-trade candidates right now."),
        ]:
            with self.subTest(mode=mode):
                page.locator(f'[data-list="{mode}"]').click()
                violations = page.evaluate(
                    """kind => items(kind)
                      .filter(([, row]) => row.desk_lane === 'on_deck')
                      .map(([ticker]) => ticker)""",
                    mode,
                )
                self.assertEqual(violations, [])
                self.assertEqual(page.locator("#rankList .deskLaneBadge.onDeck").count(), 0)
                source_candidates = page.evaluate(
                    "kind => Object.values(data).filter(row => row.list?.includes(kind) && row.desk_lane !== 'on_deck').length",
                    mode,
                )
                self.assertEqual(page.locator("#rankList .rowWrap").count(), source_candidates)
                if page.locator("#rankList .rowWrap").count() == 0:
                    text = page.locator("#rankList").inner_text()
                    self.assertTrue(
                        empty_copy in text or "Active trade guidance is hidden" in text,
                        text,
                    )

        page.close()


if __name__ == "__main__":
    unittest.main()
