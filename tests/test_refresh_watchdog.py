from __future__ import annotations

import copy
import unittest
from datetime import datetime, timezone

import signaldesk_refresh_watchdog as watchdog


NOW = datetime(2026, 8, 6, 22, 0, tzinfo=timezone.utc)


def feed(generated_at: str = "2026-08-06T21:45:00+00:00") -> dict:
    core = [f"C{i:02d}" for i in range(15)]
    on_deck = [f"O{i:02d}" for i in range(5)]
    data = {}
    for ticker in core:
        data[ticker] = {
            "desk_lane": "core",
            "list": ["core"],
            "data_integrity": {"status": "verified_cross_source", "trade_ready": True, "blockers": []},
            "quality_gate": {"active_buy_allowed": False},
        }
    for ticker in on_deck:
        data[ticker] = {
            "desk_lane": "on_deck",
            "list": ["on_deck"],
            "data_integrity": {"status": "verified_cross_source", "trade_ready": True, "blockers": []},
            "quality_gate": {"active_buy_allowed": False},
        }
    return {
        "generated_at": generated_at,
        "desk_roster": {"core": core, "on_deck_limit": 5, "missing_core": []},
        "data": data,
    }


def summary(generated_at: str = "2026-08-06T21:45:03+00:00") -> dict:
    return {"ok": True, "generated_at": generated_at, "candidate_count": 20, "warnings": [], "errors": []}


def service(**overrides) -> dict:
    value = {"Type": "oneshot", "Result": "success", "ExecMainStatus": "0", "ActiveState": "inactive", "SubState": "dead"}
    value.update(overrides)
    return value


class RefreshWatchdogTests(unittest.TestCase):
    def test_healthy_completed_oneshot_is_not_treated_as_down(self):
        report = watchdog.evaluate_refresh_health(feed(), feed(), summary(), service(), now=NOW)

        self.assertEqual(report["status"], "healthy")
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["candidate_count"], 20)

    def test_feed_before_latest_weekday_deadline_is_blocked(self):
        stale = feed("2026-08-05T21:00:00+00:00")
        report = watchdog.evaluate_refresh_health(stale, copy.deepcopy(stale), summary("2026-08-05T21:00:03+00:00"), service(), now=NOW)

        self.assertEqual(report["status"], "blocked")
        self.assertIn("refresh_deadline_missed", report["issues"])

    def test_failed_service_is_blocked(self):
        report = watchdog.evaluate_refresh_health(feed(), feed(), summary(), service(Result="exit-code", ExecMainStatus="126"), now=NOW)

        self.assertEqual(report["status"], "blocked")
        self.assertIn("refresh_service_failed", report["issues"])

    def test_runtime_and_published_feed_mismatch_is_blocked(self):
        published = feed()
        published["data"].pop("O04")
        report = watchdog.evaluate_refresh_health(feed(), published, summary(), service(), now=NOW)

        self.assertEqual(report["status"], "blocked")
        self.assertIn("published_feed_mismatch", report["issues"])

    def test_integrity_blockers_and_refresh_warnings_are_degraded(self):
        runtime = feed()
        runtime["data"]["C00"]["data_integrity"] = {"status": "blocked", "trade_ready": False, "blockers": ["intraday source is unavailable"]}
        report = watchdog.evaluate_refresh_health(runtime, copy.deepcopy(runtime), {**summary(), "warnings": ["C00: invalid target quarantined"]}, service(), now=NOW)

        self.assertEqual(report["status"], "degraded")
        self.assertIn("symbol_integrity_blocked", report["issues"])
        self.assertIn("refresh_warnings", report["issues"])

    def test_actionable_guidance_without_integrity_is_blocked(self):
        runtime = feed()
        runtime["data"]["C00"]["data_integrity"]["trade_ready"] = False
        runtime["data"]["C00"]["quality_gate"]["active_buy_allowed"] = True
        report = watchdog.evaluate_refresh_health(runtime, copy.deepcopy(runtime), summary(), service(), now=NOW)

        self.assertEqual(report["status"], "blocked")
        self.assertIn("active_guidance_bypasses_integrity", report["issues"])


if __name__ == "__main__":
    unittest.main()
