from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests.live_script_import_seam import install

install()


def fills(**fields):
    row = {"outcome_model_version": "fills_v2"}
    row.update(fields)
    return row


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class OutcomeCalibrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.outcomes = load_module("calibration_outcomes", ROOT / "update_signal_outcomes.py")
        cls.stats = load_module("calibration_stats", ROOT / "update_pattern_stats.py")

    @staticmethod
    def snapshot(**overrides):
        row = {
            "snapshot_id": "test:ABC",
            "ticker": "ABC",
            "generated_at": "2026-08-01T15:00:00+00:00",
            "target_model_version": "observed_resistance_v2",
            "target1_source": "observed_resistance",
            "observed_resistance_levels": ["110"],
            "lists": ["swing"],
            "entry": "100",
            "stop": "95",
            "target1": "110",
            "target2": "120",
            "r_to_target1": 2.0,
            "r_to_target2": 4.0,
            "horizon_days": 5,
        }
        row.update(overrides)
        return row

    def test_outcome_records_trigger_and_resolution_bar_timing(self):
        bars = [
            {"date": "2026-08-02", "open": 98, "high": 99, "low": 97, "close": 98},
            {"date": "2026-08-03", "open": 99, "high": 101, "low": 99, "close": 100},
            {"date": "2026-08-04", "open": 100, "high": 111, "low": 99, "close": 110},
            {"date": "2026-08-05", "open": 110, "high": 112, "low": 109, "close": 111},
        ]

        result = self.outcomes.outcome_from_bars(self.snapshot(), bars, datetime(2026, 8, 10, tzinfo=timezone.utc))

        self.assertEqual(result["outcome_label"], "target1_hit")
        self.assertEqual(result["triggered_date"], "2026-08-03")
        self.assertEqual(result["resolved_date"], "2026-08-04")
        self.assertEqual(result["bars_to_trigger"], 1)
        self.assertEqual(result["bars_trigger_to_resolution"], 1)

    def test_r_expectancy_excludes_ambiguous_and_never_triggered(self):
        rows = [
            fills(outcome_label="target1_hit", realized_r=2.0, bars_to_trigger=1, bars_trigger_to_resolution=2),
            fills(outcome_label="target2_hit", realized_r=4.0, bars_to_trigger=0, bars_trigger_to_resolution=3),
            fills(outcome_label="stopped_out", realized_r=-1.0, bars_to_trigger=2, bars_trigger_to_resolution=1),
            fills(outcome_label="ambiguous_same_day_touch", realized_r=None),
            {"outcome_label": "never_triggered"},
            {"outcome_label": "target1_hit", "r_to_target1": 9.0},
        ]

        summary = self.stats.bucket_summary("test", rows)

        self.assertEqual(summary["r_sample_size"], 3)
        self.assertEqual(summary["avg_realized_r"], 1.67)
        self.assertEqual(summary["r_expectancy_status"], "insufficient_sample")
        self.assertEqual(summary["avg_bars_to_trigger"], 1.0)
        self.assertEqual(summary["avg_bars_trigger_to_resolution"], 2.0)

    def test_expectancy_guardrail_requires_twenty_unambiguous_outcomes(self):
        rows = [
            fills(outcome_label="target1_hit", realized_r=2.0, generated_at="2026-08-01T15:00:00+00:00")
            for _ in range(20)
        ]

        summary = self.stats.bucket_summary("test", rows)

        self.assertEqual(summary["r_expectancy_status"], "positive_expectancy")
        self.assertEqual(summary["evidence_status"], "directional")

    def test_calibration_requires_fifty_completed_outcomes_across_twenty_dates(self):
        start = datetime(2026, 6, 1, 15, tzinfo=timezone.utc)
        rows = [
            fills(
                outcome_label="target1_hit" if index % 2 == 0 else "stopped_out",
                realized_r=2.0 if index % 2 == 0 else -1.0,
                generated_at=(start + timedelta(days=index % 20)).isoformat(),
            )
            for index in range(50)
        ]

        summary = self.stats.bucket_summary("test", rows)

        self.assertEqual(summary["completed_sample_size"], 50)
        self.assertEqual(summary["r_sample_size"], 50)
        self.assertEqual(summary["distinct_signal_dates"], 20)
        self.assertEqual(summary["evidence_status"], "calibrated")

    def test_pending_dates_do_not_satisfy_calibration_diversity(self):
        start = datetime(2026, 6, 1, 15, tzinfo=timezone.utc)
        rows = [
            fills(outcome_label="target1_hit", realized_r=2.0, generated_at=start.isoformat())
            for _ in range(50)
        ]
        rows.extend(
            {"outcome_label": "open_pending", "generated_at": (start + timedelta(days=index)).isoformat()}
            for index in range(1, 20)
        )

        summary = self.stats.bucket_summary("test", rows)

        self.assertEqual(summary["distinct_signal_dates"], 1)
        self.assertEqual(summary["evidence_status"], "directional")

    def test_small_samples_are_not_ranked_as_best_or_weak_buckets(self):
        stats = self.stats.build_stats([
            {"ticker": "ABC", "lists": ["swing"], "setup": "Trend continuation", "outcome_label": "target1_hit", "r_to_target1": 2.0}
        ])

        self.assertEqual(stats["best_buckets"], [])
        self.assertEqual(stats["weak_buckets"], [])
        self.assertTrue(stats["exploratory_buckets"])

    def test_calibrated_positive_and_negative_buckets_do_not_overlap(self):
        start = datetime(2026, 6, 1, 15, tzinfo=timezone.utc)
        rows = []
        for index in range(50):
            generated_at = (start + timedelta(days=index % 20)).isoformat()
            rows.append(fills(
                ticker=f"WIN{index}",
                lists=["swing"],
                setup="Trend continuation",
                outcome_label="target1_hit",
                realized_r=2.0,
                generated_at=generated_at,
            ))
            rows.append(fills(
                ticker=f"LOSS{index}",
                lists=["swing"],
                setup="Reclaim / gap-and-hold",
                outcome_label="stopped_out",
                realized_r=-1.0,
                generated_at=generated_at,
            ))

        stats = self.stats.build_stats(rows)

        best = {bucket["bucket"] for bucket in stats["best_buckets"]}
        weak = {bucket["bucket"] for bucket in stats["weak_buckets"]}
        self.assertTrue(best)
        self.assertTrue(weak)
        self.assertTrue(best.isdisjoint(weak))
        self.assertTrue(all(bucket["r_expectancy_status"] == "positive_expectancy" for bucket in stats["best_buckets"]))
        self.assertTrue(all(bucket["r_expectancy_status"] == "negative_expectancy" for bucket in stats["weak_buckets"]))


if __name__ == "__main__":
    unittest.main()
