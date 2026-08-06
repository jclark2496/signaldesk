#!/usr/bin/env python3
from __future__ import annotations

import functools
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        return


class CommandHeaderBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(QuietHandler, directory=str(WEB))
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}/"
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def open_first_ticker(self, width=1440, height=1000):
        page = self.browser.new_page(viewport={"width": width, "height": height})
        page.goto(self.base, wait_until="domcontentloaded")
        page.locator("#rankList a.row").first.wait_for(state="visible")
        page.locator("#rankList a.row").first.click()
        page.locator("#workspace.on .tickerHead").wait_for(state="visible")
        return page

    def test_header_is_the_authoritative_command_spine(self):
        page = self.open_first_ticker()
        header = page.locator(".tickerHead")

        self.assertIn(
            header.locator(".deskAction").inner_text(),
            {"BUY", "WAIT", "AVOID", "INVESTIGATE"},
        )
        self.assertTrue(header.locator(".commandLead").inner_text().strip())
        self.assertTrue(header.locator(".commandRule.buy").inner_text().strip())
        self.assertTrue(header.locator(".commandRule.invalid").inner_text().strip())

        labels = header.locator(".commandMetric label").all_inner_texts()
        self.assertEqual(labels, ["NOW", "STOP", "T1", "R/R", "TRIGGER GAP"])
        values = header.locator(".commandMetric b").all_inner_texts()
        self.assertEqual(len(values), 5)
        self.assertTrue(all(value.strip() for value in values))
        self.assertLess(header.bounding_box()["height"], 330)
        page.close()

    def test_ranking_evidence_is_secondary_and_duplicate_callout_is_removed(self):
        page = self.open_first_ticker()
        ranking = page.locator("details.rankingEvidence")
        self.assertEqual(ranking.count(), 1)
        self.assertFalse(ranking.get_attribute("open"))
        summary = ranking.locator("summary").inner_text()
        self.assertIn("Ranking evidence", summary)
        self.assertIn("Day", summary)
        self.assertIn("Swing", summary)
        self.assertIn("Trap", summary)

        panel = page.locator(".decisionPanel")
        self.assertEqual(panel.locator(".statusChip").count(), 0)
        self.assertEqual(page.locator(".deskRail .railCard").count(), 1)
        self.assertNotIn("TRADE PLAN", page.locator(".deskRail").inner_text())
        self.assertNotIn("The rest of the plan", page.locator(".tradePlanPanel").inner_text())
        self.assertIn(
            "TARGETS AND MANAGEMENT",
            page.locator(".tradePlanPanel").inner_text(),
        )
        page.close()

    def test_command_header_has_no_mobile_overflow(self):
        page = self.open_first_ticker(width=390, height=844)
        metrics = page.locator(".tickerHead .commandMetric")
        self.assertEqual(metrics.count(), 5)
        values_fit = page.locator(".tickerHead .commandMetric b").evaluate_all(
            "els => els.every(el => el.scrollWidth <= el.clientWidth + 1)"
        )
        self.assertTrue(values_fit)
        dimensions = page.evaluate(
            "({scrollWidth: document.documentElement.scrollWidth, width: innerWidth})"
        )
        self.assertLessEqual(dimensions["scrollWidth"], dimensions["width"])
        page.close()

    def test_workspace_uses_major_surface_elevation_without_lifting_nested_cards(self):
        page = self.open_first_ticker()
        styles = page.evaluate(
            """() => {
              const style = selector => getComputedStyle(document.querySelector(selector));
              return {
                headerShadow: style('.tickerHead').boxShadow,
                tabsShadow: style('.tickerTabs').boxShadow,
                tabsSurface: style('.tickerTabs').backgroundColor,
                railShadow: style('.deskRail .railCard').boxShadow,
                panelShadow: style('.tabPanel.active .decisionPanel').boxShadow,
                nestedCardShadow: style('.tabPanel.active .decisionPanel .sdCard').boxShadow,
              };
            }"""
        )
        self.assertNotEqual(styles["headerShadow"], "none")
        self.assertNotEqual(styles["tabsShadow"], "none")
        self.assertNotEqual(styles["railShadow"], "none")
        self.assertNotEqual(styles["panelShadow"], "none")
        self.assertEqual(styles["nestedCardShadow"], "none")
        self.assertEqual(styles["tabsSurface"], "rgb(246, 249, 252)")

        page.locator("#themeBtn").click()
        dark_shadows = page.evaluate(
            """() => ({
              header: getComputedStyle(document.querySelector('.tickerHead')).boxShadow,
              tabs: getComputedStyle(document.querySelector('.tickerTabs')).boxShadow,
              rail: getComputedStyle(document.querySelector('.deskRail .railCard')).boxShadow,
              panel: getComputedStyle(document.querySelector('.tabPanel.active .decisionPanel')).boxShadow,
            })"""
        )
        self.assertEqual(set(dark_shadows.values()), {"none"})
        page.close()


if __name__ == "__main__":
    unittest.main()
