from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class MarketSessionNormalizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.signals = load_module("generate_signals_market_session", ROOT / "generate_signals.py")

    def test_latest_daily_bar_is_normalized_to_new_york_session_date(self):
        result = {
            "timestamp": [1785787800, 1785874200],
            "indicators": {"quote": [{"close": [100.0, 101.0]}]},
        }

        self.assertEqual(self.signals.latest_market_session_date(result), "2026-08-04")

    def test_snapshot_requires_complete_unanimous_session_dates(self):
        seed = {"candidates": [{"ticker": "AAA"}, {"ticker": "BBB"}]}
        responses = {
            "AAA": {"ticker": "AAA", "price": 10.0, "market_session_date": "2026-08-04"},
            "BBB": {"ticker": "BBB", "price": 20.0, "market_session_date": "2026-08-04"},
        }
        with tempfile.TemporaryDirectory() as temporary:
            snapshot = Path(temporary) / "prices.json"
            with mock.patch.object(self.signals, "fetch_yahoo_price_volume", side_effect=lambda ticker: responses[ticker]), mock.patch.object(self.signals.time, "sleep"):
                self.signals.enrich_seeds_with_price_volume(seed, snapshot)

            payload = json.loads(snapshot.read_text())

        self.assertEqual(payload["market_session_date"], "2026-08-04")

    def test_snapshot_omits_session_when_results_disagree(self):
        seed = {"candidates": [{"ticker": "AAA"}, {"ticker": "BBB"}]}
        responses = {
            "AAA": {"ticker": "AAA", "price": 10.0, "market_session_date": "2026-08-04"},
            "BBB": {"ticker": "BBB", "price": 20.0, "market_session_date": "2026-08-01"},
        }
        with tempfile.TemporaryDirectory() as temporary:
            snapshot = Path(temporary) / "prices.json"
            with mock.patch.object(self.signals, "fetch_yahoo_price_volume", side_effect=lambda ticker: responses[ticker]), mock.patch.object(self.signals.time, "sleep"):
                self.signals.enrich_seeds_with_price_volume(seed, snapshot)

            payload = json.loads(snapshot.read_text())

        self.assertIsNone(payload["market_session_date"])

    def test_snapshot_omits_session_when_any_result_lacks_a_date(self):
        seed = {"candidates": [{"ticker": "AAA"}, {"ticker": "BBB"}]}
        responses = {
            "AAA": {"ticker": "AAA", "price": 10.0, "market_session_date": "2026-08-04"},
            "BBB": {"ticker": "BBB", "price": 20.0, "market_session_date": None},
        }
        with tempfile.TemporaryDirectory() as temporary:
            snapshot = Path(temporary) / "prices.json"
            with mock.patch.object(self.signals, "fetch_yahoo_price_volume", side_effect=lambda ticker: responses[ticker]), mock.patch.object(self.signals.time, "sleep"):
                self.signals.enrich_seeds_with_price_volume(seed, snapshot)

            payload = json.loads(snapshot.read_text())

        self.assertIsNone(payload["market_session_date"])


if __name__ == "__main__":
    unittest.main()
