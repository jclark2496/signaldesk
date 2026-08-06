from __future__ import annotations

import copy
import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class DataIntegrityGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.signals = load_module("generate_signals_data_integrity", ROOT / "generate_signals.py")

    def valid_source_health(self) -> dict:
        return {
            "daily": {
                "status": "available",
                "provider": "Yahoo chart endpoint",
                "fetched_at": "2026-08-05T19:45:00+00:00",
                "latest_bar_at": "2026-08-05T13:30:00+00:00",
                "market_session_date": "2026-08-05",
                "price": 100.0,
            },
            "intraday": {
                "status": "available",
                "provider": "Yahoo chart endpoint",
                "fetched_at": "2026-08-05T19:45:00+00:00",
                "latest_bar_at": "2026-08-05T19:40:00+00:00",
                "market_session_date": "2026-08-05",
                "price": 100.2,
            },
            "final_price": {
                "status": "available",
                "provider": "Yahoo chart endpoint",
                "fetched_at": "2026-08-05T19:46:00+00:00",
                "market_session_date": "2026-08-05",
                "price": 100.1,
            },
            "news": {"status": "available", "provider": "Yahoo search endpoint", "fetched_at": "2026-08-05T19:44:00+00:00"},
            "event_calendar": {"status": "available", "provider": "Yahoo calendar endpoint", "fetched_at": "2026-08-05T19:44:30+00:00"},
            "market_regime": {"status": "available", "provider": "Yahoo chart endpoint", "fetched_at": "2026-08-05T19:44:45+00:00", "market_session_date": "2026-08-05"},
            "corporate_actions": {"status": "available", "provider": "Yahoo chart events", "fetched_at": "2026-08-05T19:44:45+00:00", "review_required": False, "splits": []},
        }

    def test_complete_consistent_sources_are_trade_ready(self):
        gate = self.signals.data_integrity_gate({"source_health": self.valid_source_health()})

        self.assertTrue(gate["trade_ready"])
        self.assertEqual(gate["status"], "verified_internal")
        self.assertEqual(gate["blockers"], [])
        self.assertEqual(gate["market_session_date"], "2026-08-05")
        self.assertLess(gate["price_divergence_pct"], 1.0)

    def test_limited_daily_history_blocks_trade_guidance_without_hiding_available_data(self):
        health = self.valid_source_health()
        health["daily"].update({"history_limited": True, "bar_count": 5, "required_bar_count": 50})

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertFalse(gate["trade_ready"])
        self.assertEqual(gate["status"], "blocked")
        self.assertIn("verified daily history has only 5 bars; 50 required for trade guidance", gate["blockers"])

    def test_limited_daily_history_cannot_receive_a_visible_trade_score(self):
        seed = {
            "source_health": {"daily": {"history_limited": True}},
            "score_inputs": {
                "trend": 20,
                "volume": 20,
                "catalyst": 20,
                "technical": 20,
                "risk_reward": 15,
                "timing": 10,
                "market_fit": 10,
                "smart_context": 5,
                "trap_risk": 0,
            },
            "lists": ["friend"],
            "recClass_seed": "buy",
            "recLine_seed": "Buy above 100",
            "chart": {"entry": "N/A", "stop": "N/A"},
            "plan": {"Buy trigger": "None — insufficient verified history"},
        }

        self.signals.refresh_trade_levels_from_price(seed, 100.0)
        scored = self.signals.score_candidate(seed)

        self.assertEqual(seed["recLine_seed"], "Buy above 100")
        self.assertEqual(seed["chart"], {"entry": "N/A", "stop": "N/A"})
        self.assertEqual(seed["plan"], {"Buy trigger": "None — insufficient verified history"})
        self.assertEqual(scored.day_score, 0)
        self.assertEqual(scored.swing_score, 0)
        self.assertEqual(scored.visible_score, 0)
        self.assertEqual(scored.rec_class, "wait")
        self.assertEqual(scored.lists, ["friend"])

    def test_partial_event_calendar_coverage_is_not_trade_ready(self):
        health = self.valid_source_health()
        health["event_calendar"] = {
            "status": "partial",
            "provider": "Nasdaq public earnings calendar",
            "fetched_at": "2026-08-05T19:44:30+00:00",
            "failed_dates": ["2026-08-08"],
        }

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertFalse(gate["trade_ready"])
        self.assertIn("event calendar source is unavailable", gate["blockers"])

    def test_independent_price_providers_are_labeled_cross_source(self):
        health = self.valid_source_health()
        health["daily"]["provider"] = "Nasdaq public historical endpoint"

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertTrue(gate["trade_ready"])
        self.assertEqual(gate["status"], "verified_cross_source")
        self.assertTrue(any("not execution-grade" in warning for warning in gate["warnings"]))

    def test_missing_final_price_refresh_blocks_seed_fallback(self):
        health = self.valid_source_health()
        health["final_price"] = {"status": "unavailable", "provider": "Yahoo chart endpoint"}

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertFalse(gate["trade_ready"])
        self.assertIn("final price refresh is unavailable", gate["blockers"])

    def test_session_mismatch_blocks_active_guidance(self):
        health = self.valid_source_health()
        health["intraday"]["market_session_date"] = "2026-08-04"

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertFalse(gate["trade_ready"])
        self.assertTrue(any("market sessions disagree" in value for value in gate["blockers"]))

    def test_open_session_accepts_prior_completed_daily_session(self):
        health = self.valid_source_health()
        now = datetime.now(timezone.utc)
        current_session = now.astimezone(ZoneInfo("America/New_York")).date()
        prior_session = current_session - timedelta(days=1)
        for source in health.values():
            if isinstance(source, dict):
                source["fetched_at"] = now.isoformat()
        health["daily"].update({
            "provider": "Nasdaq public historical endpoint",
            "market_session_date": prior_session.isoformat(),
            "price": 100.0,
        })
        health["intraday"].update({
            "market_session_date": current_session.isoformat(),
            "latest_bar_at": (now - timedelta(minutes=5)).isoformat(),
            "session_state": "regular_open",
            "price": 103.0,
        })
        health["final_price"].update({
            "market_session_date": current_session.isoformat(),
            "price": 103.1,
        })

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertTrue(gate["trade_ready"])
        self.assertEqual(gate["market_session_date"], current_session.isoformat())
        self.assertLess(gate["price_divergence_pct"], 1.0)

    def test_open_session_rejects_old_daily_session(self):
        health = self.valid_source_health()
        now = datetime.now(timezone.utc)
        current_session = now.astimezone(ZoneInfo("America/New_York")).date()
        for source in health.values():
            if isinstance(source, dict):
                source["fetched_at"] = now.isoformat()
        health["daily"]["market_session_date"] = (current_session - timedelta(days=5)).isoformat()
        health["intraday"].update({
            "market_session_date": current_session.isoformat(),
            "latest_bar_at": (now - timedelta(minutes=5)).isoformat(),
            "session_state": "regular_open",
        })
        health["final_price"]["market_session_date"] = current_session.isoformat()

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertFalse(gate["trade_ready"])
        self.assertTrue(any("daily session is not the recent completed session" in value for value in gate["blockers"]))

    def test_stale_intraday_bar_blocks_active_guidance(self):
        health = self.valid_source_health()
        health["intraday"]["latest_bar_at"] = "2026-08-05T17:00:00+00:00"

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertFalse(gate["trade_ready"])
        self.assertGreater(gate["intraday_age_minutes"], 90)
        self.assertTrue(any("intraday bar is stale" in value for value in gate["blockers"]))

    def test_completed_session_bar_does_not_age_out_overnight(self):
        health = self.valid_source_health()
        health["intraday"].update({
            "latest_bar_at": "2026-08-05T20:00:00+00:00",
            "session_state": "closed_after_session",
        })
        for source in health.values():
            if isinstance(source, dict) and source.get("fetched_at"):
                source["fetched_at"] = "2026-08-06T04:20:00+00:00"

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertTrue(gate["trade_ready"])
        self.assertEqual(gate["intraday_freshness_basis"], "completed_session")
        self.assertFalse(any("intraday bar is stale" in value for value in gate["blockers"]))

    def test_open_session_still_requires_recent_intraday_bar(self):
        health = self.valid_source_health()
        health["intraday"].update({
            "latest_bar_at": "2026-08-05T17:00:00+00:00",
            "session_state": "regular_open",
        })

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertFalse(gate["trade_ready"])
        self.assertEqual(gate["intraday_freshness_basis"], "wall_clock")
        self.assertTrue(any("intraday bar is stale" in value for value in gate["blockers"]))

    def test_open_session_uses_absolute_clock_when_all_fetches_are_equally_old(self):
        health = self.valid_source_health()
        old_fetch = datetime.now(timezone.utc) - timedelta(minutes=120)
        old_bar = old_fetch - timedelta(minutes=1)
        session_date = old_bar.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        for source in health.values():
            source["fetched_at"] = old_fetch.isoformat()
        for key in ("daily", "intraday", "final_price"):
            health[key]["market_session_date"] = session_date
        health["intraday"].update({
            "latest_bar_at": old_bar.isoformat(),
            "session_state": "regular_open",
        })

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertGreater(gate["intraday_age_minutes"], 90)
        self.assertTrue(any("intraday bar is stale" in value for value in gate["blockers"]))

    def test_material_price_divergence_blocks_active_guidance(self):
        health = self.valid_source_health()
        health["intraday"]["price"] = 103.0

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertFalse(gate["trade_ready"])
        self.assertGreater(gate["price_divergence_pct"], 1.0)
        self.assertTrue(any("source prices disagree" in value for value in gate["blockers"]))

    def test_missing_news_or_calendar_checks_block_active_guidance(self):
        for key in ("news", "event_calendar"):
            with self.subTest(key=key):
                health = self.valid_source_health()
                health[key]["status"] = "unavailable"
                gate = self.signals.data_integrity_gate({"source_health": health})
                self.assertFalse(gate["trade_ready"])
                self.assertTrue(any(key.replace("_", " ") in value for value in gate["blockers"]))

    def test_recent_split_requires_explicit_review(self):
        health = self.valid_source_health()
        health["corporate_actions"].update({
            "review_required": True,
            "splits": [{"date": "2026-08-04", "ratio": "10:1"}],
        })

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertFalse(gate["trade_ready"])
        self.assertTrue(any("recent split" in value for value in gate["blockers"]))

    def test_unavailable_independent_split_coverage_blocks_active_guidance(self):
        health = self.valid_source_health()
        health["corporate_actions"] = {
            "status": "unavailable",
            "provider": "Yahoo chart events + Nasdaq public splits calendar",
            "fetched_at": "2026-08-05T19:44:45+00:00",
            "agreement_status": "unavailable",
            "review_required": False,
        }

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertFalse(gate["trade_ready"])
        self.assertIn("corporate-action source is unavailable", gate["blockers"])

    def test_available_label_without_provenance_timestamp_still_blocks(self):
        health = self.valid_source_health()
        health["news"].pop("fetched_at")

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertFalse(gate["trade_ready"])
        self.assertIn("news fetch timestamp is unavailable", gate["blockers"])

    def test_each_price_source_requires_its_own_session_date(self):
        health = self.valid_source_health()
        health["final_price"].pop("market_session_date")

        gate = self.signals.data_integrity_gate({"source_health": health})

        self.assertFalse(gate["trade_ready"])
        self.assertIn("final price market session is unavailable", gate["blockers"])

    def test_quality_gate_requires_data_integrity(self):
        seed = {
            "recClass_seed": "buy",
            "candidate_type": "day",
            "risk_reward": {
                "target_model_version": "observed_resistance_v2",
                "target1_source": "observed_resistance",
                "observed_resistance_levels": ["104.00", "108.00"],
                "entry": "100.00",
                "stop": "98.00",
                "target1": "104.00",
                "target2": "108.00",
                "r_to_target1": 2.0,
                "quality": "Acceptable R/R",
            },
            "intraday": {"status": "confirmed"},
            "event_risk": {"severity": "low"},
            "catalyst_detail": {"type": "earnings_guidance", "label": "Earnings"},
            "score_inputs": {"market_fit": 8, "volume": 16, "technical": 16, "catalyst": 14, "trap_risk": 10},
            "data_integrity": {
                "trade_ready": False,
                "status": "blocked",
                "blockers": ["intraday bar is stale"],
            },
        }

        gate = self.signals.quality_gate(seed)

        self.assertFalse(gate["active_buy_allowed"])
        self.assertEqual(seed["recClass_seed"], "wait")
        self.assertEqual(seed["recLine_seed"], "Wait for verified data")
        self.assertIn("intraday bar is stale", gate["blockers"])

    def test_blocked_integrity_can_remain_visible_as_a_trade_candidate(self):
        candidate = {
            "company": "Example",
            "score": 80,
            "recLine": "Buy above 100",
            "recClass": "buy",
            "recText": "Defined-risk setup.",
            "list": ["day", "core"],
            "desk_lane": "core",
            "why": "Test.",
            "doNot": "Do not chase.",
            "chart": {},
            "metrics": {},
            "plan": {"Invalidation": "Below 98"},
            "quality_gate": {"active_buy_allowed": True},
            "data_integrity": {"trade_ready": False},
        }

        errors = self.signals.validate_candidate("TEST", copy.deepcopy(candidate))

        self.assertFalse(any("data-integrity gate" in value for value in errors))


if __name__ == "__main__":
    unittest.main()
