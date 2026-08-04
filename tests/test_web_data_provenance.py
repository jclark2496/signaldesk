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
        ScenarioHandler.feed["generated_at"] = (
            datetime.now(timezone.utc) - timedelta(minutes=44)
        ).isoformat()
        self.load()
        self.assertFalse(self.page.locator("#dataAlert").is_visible())
        self.assertIn("Current", self.page.locator("#freshness").inner_text())

        ScenarioHandler.feed["generated_at"] = (
            datetime.now(timezone.utc) - timedelta(minutes=46)
        ).isoformat()
        self.page.goto(self.base + "?age=46", wait_until="domcontentloaded")
        self.page.wait_for_function("document.querySelector('#rankList')?.children.length > 0")
        text = self.page.locator("#dataAlert").inner_text()
        self.assertIn("Stale data", text)
        self.assertIn("Recommendations may be stale", text)
        self.assertIn("Stale", self.page.locator("#freshness").inner_text())

    def test_missing_pattern_stats_discloses_partial_fallback_only(self):
        ScenarioHandler.stats_status = 503
        self.load()
        alert = self.page.locator("#dataAlert")
        self.assertTrue(alert.is_visible())
        text = alert.inner_text()
        self.assertIn("Pattern history fallback", text)
        self.assertNotIn("Live feed unavailable", text)
        self.assertIn("Current", self.page.locator("#freshness").inner_text())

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
