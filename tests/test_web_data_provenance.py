#!/usr/bin/env python3
from __future__ import annotations

import copy
import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "web/index.html").read_bytes()
BASE_FEED = json.loads((ROOT / "web/signals.json").read_text())
BASE_STATS = json.loads((ROOT / "web/pattern_stats.json").read_text())


class ScenarioHandler(BaseHTTPRequestHandler):
    feed_status = 200
    stats_status = 200
    refresh_status = 503
    feed = BASE_FEED
    stats = BASE_STATS

    def log_message(self, *_args):
        return

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in {"/", "/index.html"}:
            self._send(200, HTML, "text/html; charset=utf-8")
        elif path == "/signals.json":
            self._send(self.feed_status, json.dumps(self.feed).encode(), "application/json")
        elif path == "/pattern_stats.json":
            self._send(self.stats_status, json.dumps(self.stats).encode(), "application/json")
        else:
            self._send(404, b"{}", "application/json")

    def do_POST(self):
        if self.path == "/api/refresh":
            self._send(self.refresh_status, b'{"status":"failed"}', "application/json")
        else:
            self._send(404, b"{}", "application/json")


class DataProvenanceBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), ScenarioHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}/index.html"
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        ScenarioHandler.feed_status = 200
        ScenarioHandler.stats_status = 200
        ScenarioHandler.refresh_status = 503
        ScenarioHandler.feed = copy.deepcopy(BASE_FEED)
        ScenarioHandler.stats = copy.deepcopy(BASE_STATS)
        now = datetime.now(timezone.utc)
        ScenarioHandler.feed["generated_at"] = now.isoformat()
        ScenarioHandler.stats["generated_at"] = now.isoformat()
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 900})

    def tearDown(self):
        self.page.close()

    def load(self):
        self.page.goto(self.base, wait_until="domcontentloaded")
        self.page.wait_for_function("document.querySelector('#rankList')?.children.length > 0")

    def test_current_external_feed_stays_compact(self):
        self.load()
        self.assertIn("Current", self.page.locator("#freshness").inner_text())
        self.assertFalse(self.page.locator("#dataAlert").is_visible())

    def test_political_disclosure_rows_do_not_inherit_app_header_height(self):
        ticker = next(
            ticker
            for ticker, smart in ScenarioHandler.feed["smartData"].items()
            if (smart.get("political") or {}).get("recent_trades")
        )
        self.page.goto(self.base + f"#{ticker}/smart", wait_until="domcontentloaded")
        self.page.wait_for_selector(".politicalDisclosures .discRow")

        top_heights = self.page.locator(".politicalDisclosures .discTop").evaluate_all(
            "rows => rows.map(row => row.getBoundingClientRect().height)"
        )
        row_heights = self.page.locator(".politicalDisclosures .discRow").evaluate_all(
            "rows => rows.map(row => row.getBoundingClientRect().height)"
        )

        self.assertLess(max(top_heights), 40)
        self.assertLess(max(row_heights), 96)

    def test_missing_live_feed_discloses_saved_fallback(self):
        ScenarioHandler.feed_status = 503
        self.load()
        alert = self.page.locator("#dataAlert")
        self.assertTrue(alert.is_visible())
        text = alert.inner_text()
        self.assertIn("Saved fallback feed", text)
        self.assertIn("Live feed unavailable", text)
        self.assertIn("Recommendations may be stale", text)
        self.assertIn("Saved fallback", self.page.locator("#freshness").inner_text())

    def test_stale_threshold_is_explicit_at_forty_five_minutes(self):
        trade_ticker = next(iter(ScenarioHandler.feed["data"]))
        trade = ScenarioHandler.feed["data"][trade_ticker]
        trade["list"] = list(dict.fromkeys([*(trade.get("list") or []), "day"]))
        trade["recClass"] = "buy"
        trade.setdefault("quality_gate", {})["active_buy_allowed"] = True
        trade["quality_gate"]["verdict"] = "Trade candidate"
        trade["data_integrity"] = {
            "trade_ready": True,
            "status": "verified_cross_source",
            "market_session_date": "2026-08-05",
            "intraday_age_minutes": 4.0,
            "price_divergence_pct": 0.12,
            "providers": ["Nasdaq public historical endpoint", "Yahoo chart endpoint"],
            "blockers": [],
            "warnings": ["public endpoints are not execution-grade"],
        }
        ScenarioHandler.feed["generated_at"] = (
            datetime.now(timezone.utc) - timedelta(minutes=44)
        ).isoformat()
        self.load()
        self.assertFalse(self.page.locator("#dataAlert").is_visible())
        self.assertIn("Current", self.page.locator("#freshness").inner_text())
        self.page.locator('[data-list="day"]').click()
        self.assertIn(trade_ticker, self.page.locator("#rankList").inner_text())
        self.assertEqual(self.page.evaluate("ticker => deskAction(data[ticker])", trade_ticker), "BUY")
        self.page.goto(self.base + f"#{trade_ticker}", wait_until="domcontentloaded")
        self.page.wait_for_function("document.querySelector('#workspace')?.classList.contains('on')")
        detail_text = self.page.locator("body").inner_text()
        self.assertIn("DATA INTEGRITY", detail_text)
        self.assertIn("Cross-source verified", detail_text)
        self.assertIn("Nasdaq public historical endpoint", detail_text)

        ScenarioHandler.feed["generated_at"] = (
            datetime.now(timezone.utc) - timedelta(minutes=46)
        ).isoformat()
        self.page.goto(self.base + "?age=46", wait_until="domcontentloaded")
        self.page.wait_for_function("document.querySelector('#rankList')?.children.length > 0")
        text = self.page.locator("#dataAlert").inner_text()
        self.assertIn("Stale data", text)
        self.assertIn("Recommendations may be stale", text)
        self.assertIn("Stale", self.page.locator("#freshness").inner_text())
        self.page.locator('[data-list="day"]').click()
        desk_text = self.page.locator("#rankList").inner_text()
        self.assertIn(trade_ticker, desk_text)
        self.assertEqual(self.page.evaluate("counts().active"), 0)
        self.assertFalse(self.page.evaluate("ticker => tradeItemReady(data[ticker])", trade_ticker))
        self.assertEqual(self.page.evaluate("ticker => deskAction(data[ticker])", trade_ticker), "WAIT")

    def test_missing_pattern_stats_discloses_partial_fallback_only(self):
        ScenarioHandler.stats_status = 503
        self.load()
        alert = self.page.locator("#dataAlert")
        self.assertTrue(alert.is_visible())
        text = alert.inner_text()
        self.assertIn("Pattern history fallback", text)
        self.assertNotIn("Live feed unavailable", text)
        self.assertIn("Current", self.page.locator("#freshness").inner_text())

    def test_directional_pattern_sample_does_not_show_rates_as_evidence(self):
        ScenarioHandler.stats["overall"].update({
            "sample_size": 40,
            "completed_sample_size": 20,
            "evidence_status": "directional",
            "target_hit_rate_pct": 60.0,
        })
        ScenarioHandler.stats["sample_warning"] = "Directional evidence only."
        self.load()
        ticker = next(iter(ScenarioHandler.feed["data"]))

        html = self.page.evaluate("ticker => historyHtml(ticker, data[ticker])", ticker)

        self.assertIn("Directional only", html)
        self.assertIn("Rates hidden until the calibration gate is met", html)
        self.assertNotIn("60.0%", html)

    def test_refresh_failure_keeps_previous_data_warning_visible(self):
        self.load()
        self.page.locator("#reloadBtn").click()
        self.page.wait_for_function(
            "document.querySelector('#dataAlert')?.textContent.includes('Refresh failed')"
        )
        text = self.page.locator("#dataAlert").inner_text()
        self.assertIn("Previous data retained", text)
        self.assertIn("Last updated", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
