from __future__ import annotations

import json
import re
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


def summary(ticker: str, priority: float) -> dict:
    return {
        "ticker": ticker,
        "appearances": 5,
        "distinct_sessions": 5,
        "average_score": 72.4,
        "average_day_score": 76.2,
        "average_swing_score": 68.6,
        "average_trap_score": 18.0,
        "active_buy_rate": 0.6,
        "acceptable_rr_rate": 0.8,
        "average_r_to_target1": 1.72,
        "average_dollar_volume": 925_000_000,
        "average_atr_pct": 3.25,
        "review_priority": priority,
    }


CORE = ["NVDA", "AMD", "AVGO", "AAPL", "MSFT", "META", "GOOGL", "AMZN", "TSLA", "PLTR", "COIN", "BA", "UBER", "JPM", "XOM"]


def evidence_review() -> dict:
    return {
        "schema_version": 1,
        "generated_at": "2026-08-04T23:18:30+00:00",
        "source_last_run_id": "local-preview",
        "proposal_id": "roster-evidence",
        "status": "watching",
        "recommendation": "insufficient_evidence",
        "current_roster": {"version": 1, "core": CORE, "on_deck_limit": 5},
        "history": {
            "run_count": 1,
            "distinct_sessions": 1,
            "first_session": "2026-08-04",
            "last_session": "2026-08-04",
            "minimum_distinct_sessions": 5,
            "minimum_on_deck_appearances": 3,
        },
        "candidate": None,
        "incumbent": None,
        "comparison": None,
        "projected_core": CORE,
        "rationale": ["Need at least 5 distinct trading sessions; 1 recorded."],
    }


def swap_review() -> dict:
    candidate = summary("ORCL", 84.2)
    incumbent = summary("BA", 70.0)
    projected = [ticker for ticker in CORE if ticker != "BA"] + ["ORCL"]
    return {
        "schema_version": 1,
        "generated_at": "2026-08-11T20:30:00+00:00",
        "source_last_run_id": "20260811T203000Z",
        "proposal_id": "roster-swap",
        "status": "pending_approval",
        "recommendation": "review_swap",
        "current_roster": {"version": 1, "core": CORE, "on_deck_limit": 5},
        "history": {
            "run_count": 5,
            "distinct_sessions": 5,
            "first_session": "2026-08-05",
            "last_session": "2026-08-11",
            "minimum_distinct_sessions": 5,
            "minimum_on_deck_appearances": 3,
        },
        "candidate": candidate,
        "incumbent": incumbent,
        "comparison": {
            "candidate_priority": 84.2,
            "incumbent_priority": 70.0,
            "priority_advantage": 14.2,
            "review_threshold": 8.0,
        },
        "projected_core": projected,
        "rationale": [
            "ORCL appeared On Deck in 5 distinct sessions.",
            "Review-priority advantage versus BA: +14.20 points.",
            "This is a review recommendation only; no roster file or production state was changed.",
        ],
    }


class RosterReviewHandler(BaseHTTPRequestHandler):
    review_status = 200
    review = evidence_review()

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
        elif path == "/roster_review.json":
            self.send_payload(self.review_status, json.dumps(self.review).encode(), "application/json")
        else:
            self.send_payload(404, b"{}", "application/json")


class RosterReviewSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = HTML_PATH.read_text()
        cls.local_refresh = (ROOT / "run_signal_desk_refresh.sh").read_text()
        cls.vps_refresh = (ROOT / "run_signal_desk_refresh_vps.sh").read_text()
        cls.gitignore = (ROOT / ".gitignore").read_text()

    def test_review_is_loaded_independently_and_has_native_dialog(self):
        self.assertIn("fetch('./roster_review.json'", self.html)
        self.assertIn("function loadRosterReview", self.html)
        self.assertIn('id="rosterReviewBtn"', self.html)
        self.assertIn('<dialog class="rosterReviewDialog" id="rosterReviewDialog"', self.html)

    def test_phase_two_has_no_mutation_controls(self):
        dialog_source = self.html[self.html.index('<dialog class="rosterReviewDialog"'):self.html.index('</dialog>')]
        self.assertNotRegex(dialog_source.lower(), r"approve|apply|execute|deploy|edit roster")
        self.assertIn("Read-only", self.html)

    def test_refresh_scripts_publish_the_generated_review(self):
        self.assertIn('LOCAL_ROSTER_REVIEW="$WEB_DIR/roster_review.json"', self.local_refresh)
        self.assertIn('cp "$ROSTER_REVIEW_LATEST" "$LOCAL_ROSTER_REVIEW"', self.local_refresh)
        self.assertIn('scp "$LOCAL_ROSTER_REVIEW" "$VPS_HOST:$VPS_DIR/roster_review.json"', self.local_refresh)
        self.assertIn('install -m 0644 "$ROSTER_REVIEW_LATEST" "$WEB_DIR/roster_review.json"', self.vps_refresh)
        self.assertIn("web/roster_review.json", self.gitignore)


class RosterReviewBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), RosterReviewHandler)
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
        RosterReviewHandler.review_status = 200
        RosterReviewHandler.review = evidence_review()
        self.page = self.browser.new_page(viewport={"width": 1440, "height": 1000})

    def tearDown(self):
        self.page.close()

    def open_review(self):
        self.page.goto(self.base, wait_until="domcontentloaded")
        self.page.locator("#rosterReviewBtn").wait_for(state="visible")
        self.page.locator("#rosterReviewBtn").click()
        self.page.locator("#rosterReviewDialog").wait_for(state="visible")

    def test_collecting_evidence_state_and_keyboard_close(self):
        self.open_review()
        dialog = self.page.locator("#rosterReviewDialog")
        self.assertIn("Collecting evidence", dialog.inner_text())
        self.assertIn("1 of 5 sessions", dialog.inner_text())
        self.assertIn("Aug 4, 2026", dialog.inner_text())
        self.assertIn("Need at least 5 distinct trading sessions", dialog.inner_text())
        self.assertEqual(dialog.get_by_role("button").count(), 1)
        self.assertEqual(self.page.evaluate("document.activeElement?.id"), "closeRosterReviewBtn")
        self.page.keyboard.press("Escape")
        self.assertFalse(dialog.is_visible())
        self.page.locator("#rosterReviewBtn").click()
        self.page.mouse.click(20, 500)
        self.assertFalse(dialog.is_visible())

    def test_swap_state_is_side_by_side_and_read_only(self):
        RosterReviewHandler.review = swap_review()
        self.open_review()
        dialog = self.page.locator("#rosterReviewDialog")
        self.assertIn("Review a Core swap", dialog.inner_text())
        self.assertIn("ORCL", dialog.locator("[data-review-candidate]").inner_text())
        self.assertIn("BA", dialog.locator("[data-review-incumbent]").inner_text())
        self.assertIn("+14.20", dialog.inner_text())
        self.assertIn("No roster change has been made", dialog.inner_text())
        self.assertEqual(dialog.get_by_role("button").count(), 1)

    def test_unavailable_state_does_not_break_the_desk(self):
        RosterReviewHandler.review_status = 404
        self.open_review()
        self.assertIn("Roster review unavailable", self.page.locator("#rosterReviewDialog").inner_text())
        self.assertGreater(self.page.locator("#rankList .rowWrap").count(), 0)

    def test_mobile_dialog_fits_and_dark_theme_remains_readable(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.goto(self.base, wait_until="domcontentloaded")
        self.page.locator("#rosterReviewBtn").wait_for(state="visible")
        self.page.locator("#themeBtn").click()
        self.page.locator("#rosterReviewBtn").click()
        self.page.locator("#rosterReviewDialog").wait_for(state="visible")
        metrics = self.page.locator("#rosterReviewDialog").evaluate(
            "el => ({width: el.getBoundingClientRect().width, scroll: el.scrollWidth, client: el.clientWidth, theme: document.body.dataset.theme})"
        )
        self.assertEqual(metrics["theme"], "dark")
        self.assertLessEqual(metrics["width"], 390)
        self.assertLessEqual(metrics["scroll"], metrics["client"])
        self.assertGreaterEqual(self.page.locator("#closeRosterReviewBtn").evaluate("el => el.getBoundingClientRect().height"), 44)


if __name__ == "__main__":
    unittest.main()
