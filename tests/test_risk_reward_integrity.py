#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests.live_script_import_seam import install

install()
TARGET_MODEL_VERSION = "observed_resistance_v2"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class RiskRewardIntegrityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scan = load_module("risk_reward_universe_scan", ROOT / "universe_scan.py")
        cls.signals = load_module("risk_reward_generate_signals", ROOT / "generate_signals.py")
        cls.outcomes = load_module("risk_reward_outcomes", ROOT / "update_signal_outcomes.py")
        cls.integrity = load_module("risk_reward_target_integrity", ROOT / "target_integrity.py")

    @staticmethod
    def candidate(**overrides):
        candidate = {
            "price": 100.0,
            "atr14": 1.0,
            "lo10": 99.6,
            "lo20": 98.0,
            "sma20": 99.0,
            "hi10": 100.8,
            "hi20": 103.0,
            "hi60": 105.0,
        }
        candidate.update(overrides)
        return candidate

    @staticmethod
    def intraday(**overrides):
        intraday = {
            "vwap": 100.0,
            "opening_range_high": 100.4,
            "opening_range_low": 99.7,
        }
        intraday.update(overrides)
        return intraday

    def test_target1_is_next_observed_resistance_above_entry(self):
        rr = self.scan.calculate_risk_reward(
            self.candidate(),
            "buy",
            "Breakout / high-tight setup",
            self.intraday(),
        )

        self.assertEqual(rr["entry"], "100.60")
        self.assertEqual(rr["nearest_resistance"], "100.40")
        self.assertEqual(rr["target1"], "100.80")
        self.assertEqual(rr["target1_source"], "observed_resistance")
        self.assertEqual(rr["target_model_version"], TARGET_MODEL_VERSION)
        self.assertEqual(rr["target2_source"], "modeled_2r")
        self.assertLess(rr["r_to_target1"], 1.0)
        self.assertGreater(float(rr["target2"]), float(rr["target1"]))

    def test_no_observed_resistance_above_entry_is_not_actionable(self):
        rr = self.scan.calculate_risk_reward(
            self.candidate(hi10=100.4, hi20=100.4, hi60=100.4),
            "buy",
            "Breakout / high-tight setup",
            self.intraday(),
        )
        self.assertIsNone(rr["target1"])
        self.assertIsNone(rr["target2"])
        self.assertEqual(rr["r_to_target1"], 0.0)
        self.assertIn("No observed resistance target", rr["quality"])

        seed = {
            "recClass_seed": "buy",
            "candidate_type": "day",
            "risk_reward": rr,
            "intraday": {"status": "confirmed"},
            "event_risk": {"severity": "low"},
            "catalyst_detail": {"type": "earnings_guidance", "label": "Earnings"},
            "score_inputs": {
                "market_fit": 8,
                "volume": 16,
                "technical": 16,
                "catalyst": 14,
                "trap_risk": 10,
            },
        }
        gate = self.signals.quality_gate(seed)
        self.assertFalse(gate["active_buy_allowed"])
        self.assertEqual(seed["recClass_seed"], "wait")
        self.assertEqual(seed["recLine_seed"], "Wait for better R/R")

    def test_no_target_without_eligible_resistance_is_unavailable_not_invalid(self):
        status, reason, computed_r = self.integrity.classify_observed_target({
            "target_model_version": TARGET_MODEL_VERSION,
            "target1_source": None,
            "observed_resistance_levels": ["362.00", "363.00"],
            "entry": "363.65",
            "stop": "359.06",
            "target1": None,
            "r_to_target1": 0.0,
        })

        self.assertEqual(status, "unavailable")
        self.assertIn("no observed resistance", reason.lower())
        self.assertIsNone(computed_r)

    def test_missing_target_with_eligible_resistance_remains_invalid(self):
        status, reason, _ = self.integrity.classify_observed_target({
            "target_model_version": TARGET_MODEL_VERSION,
            "target1_source": None,
            "observed_resistance_levels": ["362.00", "365.00"],
            "entry": "363.65",
            "stop": "359.06",
            "target1": None,
            "r_to_target1": 0.0,
        })

        self.assertEqual(status, "invalid")
        self.assertIn("exists above entry", reason)

    def test_vps_refresh_script_quarantines_unusable_snapshot_targets(self):
        script = (ROOT / "run_signal_desk_refresh_vps.sh").read_text()
        self.assertIn("classify_observed_target", script)
        self.assertIn('target_status == "unavailable"', script)
        self.assertIn("skipped_no_target", script)
        self.assertIn("skipped_invalid_target", script)
        self.assertIn("skipped invalid v2 snapshot", script)
        self.assertNotIn('raise SystemExit(f"{ticker}: refusing invalid v2 snapshot', script)

    def test_local_refresh_script_aborts_on_an_invalid_v2_snapshot(self):
        # The live local runner still fails the whole refresh. The VPS runner skips
        # that ticker instead. Left unchanged; called out on the PR.
        script = (ROOT / "run_signal_desk_refresh.sh").read_text()
        self.assertIn("validate_observed_target", script)
        self.assertIn('raise SystemExit(f"{ticker}: refusing invalid v2 snapshot', script)
        self.assertNotIn("classify_observed_target", script)
        self.assertNotIn("skipped_invalid_target", script)

    def test_live_price_refresh_recalculates_crossed_resistance(self):
        seed = {
            "recClass_seed": "wait",
            "setup": "Reclaim / gap-and-hold",
            "risk_reward_input": self.candidate(),
            "risk_reward": self.scan.calculate_risk_reward(self.candidate(), "wait", "Reclaim / gap-and-hold", self.intraday()),
            "intraday": self.intraday(),
            "plan": {},
            "chart": {},
        }

        self.signals.refresh_trade_levels_from_price(seed, 100.9)

        rr = seed["risk_reward"]
        self.assertEqual(rr["target1"], "103.00")
        self.assertGreater(float(rr["target1"]), 100.9)
        self.assertEqual(seed["plan"]["Target 1"], rr["target1"])
        self.assertEqual(seed["chart"]["entry"], rr["entry"])

    def test_session_mismatched_quote_does_not_refresh_price_or_trade_levels(self):
        seed = {
            "ticker": "TEST",
            "price": "100.00",
            "recClass_seed": "wait",
            "setup": "Reclaim / gap-and-hold",
            "risk_reward_input": self.candidate(),
            "risk_reward": self.scan.calculate_risk_reward(self.candidate(), "wait", "Reclaim / gap-and-hold", self.intraday()),
            "intraday": self.intraday(),
            "plan": {},
            "chart": {},
        }
        original_entry = seed["risk_reward"]["entry"]
        mismatched = {
            "price": 120.0,
            "market_session_date": "2026-08-06",
            "history_session_date": "2026-08-05",
            "history_current": False,
            "provider": "Yahoo chart endpoint",
            "fetched_at": "2026-08-06T13:00:00+00:00",
        }

        with mock.patch.object(self.signals, "fetch_yahoo_price_volume", return_value=mismatched):
            enriched = self.signals.enrich_seeds_with_price_volume({"candidates": [seed]})

        result = enriched["candidates"][0]
        self.assertEqual(result["price"], "100.00")
        self.assertEqual(result["risk_reward"]["entry"], original_entry)
        self.assertEqual(result["source_health"]["final_price"]["market_session_date"], "2026-08-06")

    def test_forged_r_multiple_cannot_authorize_buy(self):
        rr = self.scan.calculate_risk_reward(
            self.candidate(hi10=103.0, hi20=105.0, hi60=108.0),
            "buy",
            "Breakout / high-tight setup",
            self.intraday(),
        )
        rr["r_to_target1"] = 99.0
        seed = {
            "recClass_seed": "buy",
            "candidate_type": "day",
            "risk_reward": rr,
            "intraday": {"status": "confirmed"},
            "event_risk": {"severity": "low"},
            "catalyst_detail": {"type": "earnings_guidance", "label": "Earnings"},
            "score_inputs": {"market_fit": 8, "volume": 16, "technical": 16, "catalyst": 14, "trap_risk": 10},
        }

        gate = self.signals.quality_gate(seed)

        self.assertFalse(gate["target_integrity_valid"])
        self.assertFalse(gate["active_buy_allowed"])
        self.assertEqual(seed["recClass_seed"], "wait")

    def test_farther_observed_level_cannot_replace_nearest_target(self):
        rr = {
            "target_model_version": TARGET_MODEL_VERSION,
            "target1_source": "observed_resistance",
            "observed_resistance_levels": ["103.00", "110.00"],
            "entry": "100.00",
            "stop": "95.00",
            "target1": "110.00",
            "r_to_target1": 2.0,
            "quality": "Good R/R",
        }
        seed = {
            "recClass_seed": "buy",
            "candidate_type": "day",
            "risk_reward": rr,
            "intraday": {"status": "confirmed"},
            "event_risk": {"severity": "low"},
            "catalyst_detail": {"type": "earnings_guidance", "label": "Earnings"},
            "score_inputs": {"market_fit": 8, "volume": 16, "technical": 16, "catalyst": 14, "trap_risk": 10},
        }

        gate = self.signals.quality_gate(seed)
        outcome = self.outcomes.outcome_from_bars(
            {**rr, "snapshot_id": "far:ABC", "ticker": "ABC", "generated_at": "2026-08-01T15:00:00+00:00"},
            [],
            datetime(2026, 8, 10, tzinfo=timezone.utc),
        )

        self.assertFalse(gate["target_integrity_valid"])
        self.assertFalse(gate["active_buy_allowed"])
        self.assertIn("nearest", gate["target_integrity_reason"])
        self.assertEqual(outcome["outcome_label"], "invalid_levels")
        self.assertIn("nearest", outcome["error"])

    def test_outcome_rejects_target_at_or_below_entry(self):
        snapshot = {
            "snapshot_id": "bad-levels:ABC",
            "ticker": "ABC",
            "generated_at": "2026-08-01T15:00:00+00:00",
            "target_model_version": TARGET_MODEL_VERSION,
            "lists": ["swing"],
            "entry": "100",
            "stop": "95",
            "target1": "99",
        }
        bars = [
            {"date": "2026-08-02", "open": 99, "high": 101, "low": 98, "close": 100},
            {"date": "2026-08-03", "open": 100, "high": 102, "low": 99, "close": 101},
            {"date": "2026-08-04", "open": 101, "high": 103, "low": 100, "close": 102},
        ]
        outcome = self.outcomes.outcome_from_bars(snapshot, bars, datetime(2026, 8, 10, tzinfo=timezone.utc))
        self.assertEqual(outcome["outcome_label"], "invalid_levels")
        self.assertEqual(outcome["target_model_version"], TARGET_MODEL_VERSION)

    def test_outcome_rejects_non_observed_target_provenance(self):
        snapshot = {
            "snapshot_id": "forged:ABC",
            "ticker": "ABC",
            "generated_at": "2026-08-01T15:00:00+00:00",
            "target_model_version": TARGET_MODEL_VERSION,
            "target1_source": "modeled_stretch",
            "observed_resistance_levels": ["105.00"],
            "entry": "100.00",
            "stop": "95.00",
            "target1": "105.00",
            "r_to_target1": 1.0,
        }
        outcome = self.outcomes.outcome_from_bars(snapshot, [], datetime(2026, 8, 10, tzinfo=timezone.utc))
        self.assertEqual(outcome["outcome_label"], "invalid_levels")
        self.assertIn("not sourced", outcome["error"])

    def test_active_outcome_ledger_excludes_legacy_rows(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            snapshots = root / "snapshots.jsonl"
            outcomes = root / "outcomes.jsonl"
            latest = root / "latest.json"
            legacy = {
                "snapshot_id": "legacy:ABC",
                "ticker": "ABC",
                "generated_at": "2026-08-01T15:00:00+00:00",
                "target_model_version": "synthetic_target_v1",
                "entry": "100",
                "stop": "95",
                "target1": "106",
            }
            active = {
                **legacy,
                "snapshot_id": "active:ABC",
                "target_model_version": TARGET_MODEL_VERSION,
                "target1_source": "observed_resistance",
                "observed_resistance_levels": ["106.00"],
                "r_to_target1": 1.2,
            }
            snapshots.write_text("\n".join(json.dumps(row) for row in [legacy, active]) + "\n")
            outcomes.write_text(json.dumps({**legacy, "outcome_label": "target1_hit"}) + "\n")
            args = SimpleNamespace(
                now="2026-08-10T00:00:00+00:00",
                snapshots=snapshots,
                outcomes=outcomes,
                latest=latest,
                results_dir=root,
                limit=0,
                dry_run=False,
            )
            bars = [
                {"date": "2026-08-02", "open": 99, "high": 101, "low": 98, "close": 100},
                {"date": "2026-08-03", "open": 100, "high": 107, "low": 99, "close": 106},
                {"date": "2026-08-04", "open": 106, "high": 108, "low": 105, "close": 107},
            ]
            with mock.patch.object(self.outcomes, "fetch_daily_bars", return_value=bars), redirect_stdout(io.StringIO()):
                self.assertEqual(self.outcomes.run(args), 0)

            payload = json.loads(latest.read_text())
            self.assertEqual(payload["count"], 1)
            self.assertEqual(payload["outcomes"][0]["snapshot_id"], "active:ABC")
            self.assertEqual(payload["target_model_version"], TARGET_MODEL_VERSION)


if __name__ == "__main__":
    unittest.main(verbosity=2)
