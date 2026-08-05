from __future__ import annotations

import copy
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "web/index.html"
WEB = ROOT / "web"
BASE_FEED = json.loads((WEB / "signals.json").read_text())
BASE_STATS = json.loads((WEB / "pattern_stats.json").read_text())
TICKER = next(iter(BASE_FEED["data"]))


def publication(*, current: bool = True) -> dict:
    generated_at = BASE_FEED["generated_at"] if current else "2026-08-01T18:00:00+00:00"
    context_id = "a" * 64
    brief = {
        "schema_version": 1,
        "context_id": context_id,
        "generated_at": generated_at,
        "summary": "The deterministic desk is selective and the operator found one priority for review.",
        "items": [
            {
                "category": "priority",
                "ticker": TICKER,
                "text": "The supplied setup remains a priority for human review.",
                "source_references": [f"current_observations.{TICKER}.score"],
                "numeric_facts": [
                    {"source_reference": f"current_observations.{TICKER}.score", "value": 72.0}
                ],
            }
        ],
        "uncertainties": ["This is explanatory research support and cannot take action."],
    }
    return {
        "schema_version": 1,
        "published_at": "2026-08-05T16:30:00+00:00",
        "source": "signaldesk-operator",
        "context_id": context_id,
        "feed_generated_at": generated_at,
        "operator_status": {"daily_desk_brief": "published", "roster_analysis": "unavailable"},
        "brief": brief,
    }


class OperatorBriefHandler(BaseHTTPRequestHandler):
    brief_status = 200
    brief = publication()

    def log_message(self, format, *args):
        return

    def send_payload(self, status: int, payload: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in {"/", "/index.html"}:
            self.send_payload(200, HTML_PATH.read_bytes(), "text/html; charset=utf-8")
        elif path == "/signals.json":
            self.send_payload(200, json.dumps(BASE_FEED).encode(), "application/json")
        elif path == "/pattern_stats.json":
            self.send_payload(200, json.dumps(BASE_STATS).encode(), "application/json")
        elif path == "/operator_brief.json":
            self.send_payload(self.brief_status, json.dumps(self.brief).encode(), "application/json")
        else:
            self.send_payload(404, b"{}", "application/json")


class OperatorBriefBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), OperatorBriefHandler)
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

    def setUp(self):
        OperatorBriefHandler.brief_status = 200
        OperatorBriefHandler.brief = publication()
        self.page = self.browser.new_page(viewport={"width": 1440, "height": 1000})

    def tearDown(self):
        self.page.close()

    def open_brief(self):
        self.page.goto(self.base, wait_until="domcontentloaded")
        self.page.locator("#operatorBriefBtn").wait_for(state="visible")
        self.page.locator("#operatorBriefBtn").click()
        self.page.locator("#operatorBriefDialog").wait_for(state="visible")

    def test_current_brief_is_grounded_read_only_and_keyboard_closable(self):
        self.open_brief()
        dialog = self.page.locator("#operatorBriefDialog")
        self.assertIn("Current operator read", dialog.inner_text())
        self.assertIn("Current feed", dialog.inner_text())
        self.assertIn("VALIDATED", dialog.inner_text())
        self.assertIn(TICKER, dialog.inner_text())
        self.assertIn("Explanation only", dialog.inner_text())
        self.assertEqual(dialog.get_by_role("button").count(), 1)
        self.assertEqual(self.page.evaluate("document.activeElement?.id"), "closeOperatorBriefBtn")
        dialog.locator(".operatorBriefEvidence summary").click()
        self.assertIn("72", dialog.locator(".operatorBriefFacts").inner_text())
        self.page.keyboard.press("Escape")
        self.assertFalse(dialog.is_visible())

    def test_older_and_unavailable_states_do_not_break_the_desk(self):
        OperatorBriefHandler.brief = publication(current=False)
        self.open_brief()
        dialog = self.page.locator("#operatorBriefDialog")
        self.assertIn("Previous operator read", dialog.inner_text())
        self.assertIn("Older feed", dialog.inner_text())
        self.page.keyboard.press("Escape")
        OperatorBriefHandler.brief_status = 404
        self.page.reload(wait_until="domcontentloaded")
        self.page.locator("#operatorBriefBtn").click()
        self.assertIn("Operator brief unavailable", dialog.inner_text())
        self.assertGreater(self.page.locator("#rankList .rowWrap").count(), 0)

    def test_malformed_publication_is_rejected(self):
        invalid = copy.deepcopy(publication())
        invalid["brief"]["items"][0]["numeric_facts"][0]["value"] = "72"
        OperatorBriefHandler.brief = invalid
        self.open_brief()
        self.assertIn("Operator brief unavailable", self.page.locator("#operatorBriefDialog").inner_text())

    def test_mobile_dialog_fits_and_dark_theme_remains_readable(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.goto(self.base, wait_until="domcontentloaded")
        self.page.locator("#operatorBriefBtn").wait_for(state="visible")
        self.page.locator("#themeBtn").click()
        self.page.locator("#operatorBriefBtn").click()
        dialog = self.page.locator("#operatorBriefDialog")
        dialog.wait_for(state="visible")
        metrics = dialog.evaluate(
            "el => ({width: el.getBoundingClientRect().width, scroll: el.scrollWidth, client: el.clientWidth, theme: document.body.dataset.theme, bodyScroll: el.querySelector('.rosterReviewBody').scrollHeight, bodyClient: el.querySelector('.rosterReviewBody').clientHeight})"
        )
        self.assertEqual(metrics["theme"], "dark")
        self.assertLessEqual(metrics["width"], 390)
        self.assertLessEqual(metrics["scroll"], metrics["client"])
        self.assertGreater(metrics["bodyScroll"], metrics["bodyClient"])
        self.assertGreaterEqual(self.page.locator("#closeOperatorBriefBtn").evaluate("el => el.getBoundingClientRect().height"), 44)


if __name__ == "__main__":
    unittest.main()
