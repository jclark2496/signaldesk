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


class MobilePriorityBrowserTests(unittest.TestCase):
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

    def open_board(self, width=390, height=844):
        page = self.browser.new_page(viewport={"width": width, "height": height})
        page.goto(self.base, wait_until="domcontentloaded")
        page.locator("#rankList a.row").first.wait_for(state="visible")
        return page

    def test_mobile_board_keeps_market_brief_before_candidates_with_sector_depth_collapsed(self):
        page = self.open_board()
        tops = page.evaluate(
            """({
              brief: document.querySelector('#marketBrief').getBoundingClientRect().top,
              list: document.querySelector('.listCard').getBoundingClientRect().top
            })"""
        )
        self.assertLess(tops["brief"], tops["list"])

        self.assertTrue(page.locator("#marketBrief .marketEvidence").is_visible())
        self.assertEqual(page.locator("#marketBrief .marketPulseItem").count(), 4)
        self.assertEqual(page.locator("#marketBrief .mobileDepthToggle").count(), 0)

        sector_details = page.locator("#marketSectorDetails")
        self.assertIsNone(sector_details.get_attribute("open"))
        self.assertFalse(sector_details.locator(".marketSectorTable").is_visible())
        summary = sector_details.locator(":scope > summary")
        self.assertGreaterEqual(summary.bounding_box()["height"], 44)
        summary.click()
        self.assertTrue(sector_details.locator(".marketSectorTable").is_visible())
        self.assertGreater(sector_details.locator(".marketSectorRow").count(), 0)

        dimensions = page.evaluate(
            "({scrollWidth: document.documentElement.scrollWidth, width: innerWidth})"
        )
        self.assertLessEqual(dimensions["scrollWidth"], dimensions["width"])
        page.close()

    def test_mobile_list_starts_with_three_and_reveals_all(self):
        page = self.open_board()
        total = page.locator("#rankList .rowWrap").count()
        self.assertGreater(total, 3)
        self.assertEqual(page.locator("#rankList .rowWrap:visible").count(), 3)

        toggle = page.locator("#rankList .mobileListToggle")
        self.assertTrue(toggle.is_visible())
        self.assertEqual(toggle.get_attribute("aria-expanded"), "false")
        self.assertGreaterEqual(toggle.bounding_box()["height"], 44)
        self.assertIn(str(total - 3), toggle.inner_text())

        toggle.click()
        self.assertEqual(toggle.get_attribute("aria-expanded"), "true")
        self.assertEqual(page.locator("#rankList .rowWrap:visible").count(), total)
        self.assertIn("top 3", toggle.inner_text().lower())
        page.close()

    def test_mobile_row_keeps_decision_signals_and_discloses_secondary_data(self):
        page = self.open_board()
        first = page.locator("#rankList .rowWrap").first
        row = first.locator("a.row")
        self.assertTrue(row.locator(".sym").is_visible())
        self.assertTrue(row.locator(".rec").is_visible())
        self.assertTrue(row.locator(".blocker").is_visible())
        signals = row.locator(".tradeRailCell")
        self.assertTrue(signals.is_visible())
        signal_text = signals.inner_text().lower()
        self.assertIn("trigger", signal_text)
        self.assertIn("r to t1", signal_text)
        self.assertFalse(signals.locator(".miniMap").is_visible())

        details = first.locator("details.mobileRowDetails")
        self.assertFalse(details.get_attribute("open"))
        summary = details.locator("summary")
        self.assertGreaterEqual(summary.bounding_box()["height"], 44)
        summary.click()
        self.assertTrue(details.locator(".mobileRowDetailBody").is_visible())
        detail_text = details.inner_text().lower()
        self.assertIn("last", detail_text)
        self.assertIn("rvol", detail_text)
        self.assertTrue(details.locator(".miniMap").is_visible())
        page.close()

    def test_mobile_workspace_keeps_command_immediate_and_collapses_depth(self):
        page = self.open_board()
        page.locator("#rankList a.row").first.click()
        page.locator("#workspace.on .tickerHead").wait_for(state="visible")

        self.assertFalse(page.locator("#dashboard").is_visible())
        self.assertTrue(page.locator(".tickerHead .commandLead").is_visible())
        self.assertTrue(page.locator(".tickerTabs").is_visible())

        rail_toggle = page.locator(".deskRail .mobileDepthToggle")
        self.assertTrue(rail_toggle.is_visible())
        self.assertEqual(rail_toggle.get_attribute("aria-expanded"), "false")
        self.assertFalse(page.locator(".deskRail .mobileDepthContent").is_visible())
        rail_toggle.click()
        self.assertTrue(page.locator(".deskRail .mobileDepthContent").is_visible())

        sections = page.locator("details.mobileWorkspaceSection")
        self.assertEqual(sections.count(), 2)
        for index in range(sections.count()):
            section = sections.nth(index)
            self.assertFalse(section.get_attribute("open"))
            self.assertGreaterEqual(section.locator(":scope > summary").bounding_box()["height"], 44)
        sections.first.locator(":scope > summary").click()
        self.assertTrue(sections.first.locator(".mobileWorkspaceSectionBody").is_visible())

        dimensions = page.evaluate(
            "({scrollWidth: document.documentElement.scrollWidth, width: innerWidth})"
        )
        self.assertLessEqual(dimensions["scrollWidth"], dimensions["width"])
        page.close()

    def test_desktop_preserves_full_depth_and_original_order(self):
        page = self.open_board(width=1440, height=1000)
        total = page.locator("#rankList .rowWrap").count()
        self.assertGreater(total, 3)
        self.assertEqual(page.locator("#rankList .rowWrap:visible").count(), total)
        self.assertFalse(page.locator("#rankList .mobileListToggle").is_visible())
        self.assertTrue(page.locator("#marketBrief .marketEvidence").is_visible())
        self.assertEqual(page.locator("#marketBrief .marketPulseItem").count(), 4)
        self.assertIsNone(page.locator("#marketSectorDetails").get_attribute("open"))
        tops = page.evaluate(
            """({
              market: document.querySelector('#marketBrief').getBoundingClientRect().top,
              list: document.querySelector('.listCard').getBoundingClientRect().top
            })"""
        )
        self.assertLess(tops["market"], tops["list"])

        page.locator("#rankList a.row").first.click()
        page.locator("#workspace.on .tickerHead").wait_for(state="visible")
        self.assertFalse(page.locator(".deskRail .mobileDepthToggle").is_visible())
        self.assertTrue(page.locator(".deskRail .mobileDepthContent").is_visible())
        sections = page.locator("details.mobileWorkspaceSection")
        self.assertEqual(sections.count(), 2)
        self.assertTrue(all(sections.nth(i).get_attribute("open") is not None for i in range(2)))
        self.assertTrue(page.locator(".decisionPanel").is_visible())
        self.assertTrue(page.locator(".tradePlanPanel").is_visible())
        page.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
