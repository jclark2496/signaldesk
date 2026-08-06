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


class MarketBriefBrowserTests(unittest.TestCase):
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

    def open_board(self, width=1440, height=1000):
        page = self.browser.new_page(viewport={"width": width, "height": height})
        page.goto(self.base, wait_until="domcontentloaded")
        page.locator("#marketBrief .marketBriefCall").wait_for(state="visible")
        return page

    def test_brief_keeps_decision_rules_and_market_evidence_visible(self):
        page = self.open_board()
        brief = page.locator("#marketBrief")
        self.assertIn("Bullish but selective", brief.locator(".marketBriefCall").inner_text())
        self.assertIn("Selective trading only", brief.locator(".marketBriefAction").inner_text())
        self.assertIn("mixed", brief.locator(".marketBriefState").get_attribute("class"))
        self.assertEqual(brief.locator(".marketRule").count(), 3)
        self.assertTrue(brief.locator(".marketEvidence").is_visible())
        self.assertEqual(brief.locator(".marketPulseItem").count(), 4)
        self.assertEqual(
            brief.locator(".marketPulseItem .marketPulseSymbol").all_inner_texts(),
            ["SPY", "QQQ", "IWM", "VIX"],
        )
        page.close()

    def test_sector_details_preserve_feed_rows_and_core_exposure(self):
        page = self.open_board()
        details = page.locator("#marketSectorDetails")
        self.assertIsNone(details.get_attribute("open"))
        self.assertIn("6 sectors", details.locator(":scope > summary").inner_text())
        details.locator(":scope > summary").click()

        rows = details.locator(".marketSectorRow")
        self.assertEqual(rows.count(), 6)
        self.assertEqual(rows.first.locator(".marketSectorName b").inner_text(), "Software")
        self.assertEqual(rows.nth(2).locator(".marketSectorName b").inner_text(), "Auto / EV")
        software = rows.filter(has_text="Software").first
        self.assertIn("IGV", software.inner_text())
        self.assertIn("PLTR", software.inner_text())
        self.assertIn("UBER", software.inner_text())

        dimensions = page.evaluate(
            "({scrollWidth: document.documentElement.scrollWidth, width: innerWidth})"
        )
        self.assertLessEqual(dimensions["scrollWidth"], dimensions["width"])
        page.close()

    def test_layered_blue_surfaces_create_quiet_home_hierarchy(self):
        page = self.open_board()
        styles = page.evaluate(
            """() => {
              const style = selector => getComputedStyle(document.querySelector(selector));
              const brief = document.querySelector('#marketBrief');
              const desk = document.querySelector('.listCard');
              return {
                body: style('body').backgroundColor,
                briefSurface: style('.marketBriefCall').backgroundColor,
                evidenceSurface: style('.marketEvidence').backgroundColor,
                deskHeader: style('.listCard .tabs').backgroundColor,
                deskRows: style('.listCard .rankList').backgroundColor,
                briefShadow: style('#marketBrief').boxShadow,
                deskShadow: style('.listCard').boxShadow,
                gap: desk.getBoundingClientRect().top - brief.getBoundingClientRect().bottom,
              };
            }"""
        )

        self.assertEqual(styles["body"], "rgb(238, 242, 246)")
        self.assertEqual(styles["briefSurface"], "rgb(237, 244, 248)")
        self.assertNotEqual(styles["briefSurface"], styles["evidenceSurface"])
        self.assertNotEqual(styles["deskHeader"], styles["deskRows"])
        self.assertNotEqual(styles["briefShadow"], "none")
        self.assertNotEqual(styles["deskShadow"], "none")
        self.assertNotEqual(styles["briefShadow"], styles["deskShadow"])
        self.assertAlmostEqual(styles["gap"], 18, delta=0.5)

        page.locator("#themeBtn").click()
        dark = page.evaluate(
            """() => {
              const style = selector => getComputedStyle(document.querySelector(selector));
              return {
                briefSurface: style('.marketBriefCall').backgroundColor,
                evidenceSurface: style('.marketEvidence').backgroundColor,
                briefShadow: style('#marketBrief').boxShadow,
                deskShadow: style('.listCard').boxShadow,
              };
            }"""
        )
        self.assertEqual(dark["briefSurface"], "rgb(29, 43, 61)")
        self.assertNotEqual(dark["briefSurface"], dark["evidenceSurface"])
        self.assertEqual(dark["briefShadow"], "none")
        self.assertEqual(dark["deskShadow"], "none")
        page.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)