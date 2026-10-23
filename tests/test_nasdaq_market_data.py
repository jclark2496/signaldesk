from __future__ import annotations

import copy
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import market_data_verification as verification
import universe_scan


class NasdaqHistoryContractTests(unittest.TestCase):
    def payload(self) -> dict:
        return {
            "status": {"rCode": 200, "bCodeMessage": None},
            "data": {
                "tradesTable": {
                    "rows": [
                        {"date": "08/05/2026", "close": "$219.22", "volume": "158,187,400", "open": "$216.86", "high": "$222.22", "low": "$216.40"},
                        {"date": "08/04/2026", "close": "$211.94", "volume": "134,922,000", "open": "$211.30", "high": "$213.06", "low": "$209.05"},
                    ]
                }
            },
        }

    def test_parses_and_sorts_official_history_rows(self):
        parsed = verification.parse_history_payload(
            self.payload(), "NVDA", fetched_at="2026-08-05T20:10:00+00:00"
        )

        self.assertEqual(parsed["provider"], "Nasdaq public historical endpoint")
        self.assertEqual(parsed["market_session_date"], "2026-08-05")
        self.assertEqual(parsed["price"], 219.22)
        self.assertEqual(parsed["bar_count"], 2)
        self.assertEqual([row["session_date"] for row in parsed["bars"]], ["2026-08-04", "2026-08-05"])
        self.assertEqual(parsed["bars"][-1]["volume"], 158_187_400)

    def test_rejects_bad_provider_status_or_empty_history(self):
        failed = self.payload()
        failed["status"]["rCode"] = 500
        with self.assertRaisesRegex(ValueError, "request failed"):
            verification.parse_history_payload(failed, "NVDA")

        empty = self.payload()
        empty["data"]["tradesTable"]["rows"] = []
        with self.assertRaisesRegex(ValueError, "no rows"):
            verification.parse_history_payload(empty, "NVDA")

    def test_rejects_duplicate_sessions(self):
        payload = self.payload()
        payload["data"]["tradesTable"]["rows"][1]["date"] = "08/05/2026"

        with self.assertRaisesRegex(ValueError, "duplicate session"):
            verification.parse_history_payload(payload, "NVDA")

    def test_rejects_impossible_ohlc(self):
        payload = self.payload()
        payload["data"]["tradesTable"]["rows"][0]["low"] = "$225.00"

        with self.assertRaisesRegex(ValueError, "OHLC integrity"):
            verification.parse_history_payload(payload, "NVDA")

    def test_rejects_nonpositive_or_missing_values(self):
        for field, value in (("volume", "0"), ("close", "N/A"), ("open", None)):
            with self.subTest(field=field):
                payload = self.payload()
                payload["data"]["tradesTable"]["rows"][0][field] = value
                with self.assertRaises(ValueError):
                    verification.parse_history_payload(payload, "NVDA")

    def test_payload_is_not_mutated(self):
        payload = self.payload()
        before = copy.deepcopy(payload)
        verification.parse_history_payload(payload, "NVDA")
        self.assertEqual(payload, before)

    def test_drops_and_discloses_isolated_old_volume_hole(self):
        payload = self.payload()
        payload["data"]["tradesTable"]["rows"].append({
            "date": "08/03/2026",
            "close": "$210.00",
            "volume": "N/A",
            "open": "$210.00",
            "high": "$210.00",
            "low": "$210.00",
        })

        parsed = verification.parse_history_payload(payload, "NVDA")

        self.assertEqual(parsed["dropped_volume_rows"], [{"session_date": "2026-08-03", "reason": "volume unavailable"}])
        self.assertEqual(parsed["bar_count"], 2)

    def verified_history(self, latest_close: float = 120.0) -> dict:
        bars = []
        for index in range(60):
            close = latest_close - (59 - index) * 0.25
            bars.append({
                "session_date": f"2026-07-{index + 1:02d}" if index < 31 else f"2026-08-{index - 30:02d}",
                "open": close - 0.2,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": 1_000_000 + index * 10_000,
            })
        # Only ordering and the latest source session matter to the reconciliation
        # helper; use valid ISO dates for the tail consumed by metrics.
        for index, bar in enumerate(bars):
            bar["session_date"] = f"2026-06-{index + 1:02d}" if index < 30 else f"2026-07-{index - 29:02d}"
        bars[-1]["session_date"] = "2026-08-05"
        return {
            "status": "available",
            "provider": "Nasdaq public historical endpoint",
            "fetched_at": "2026-08-05T20:10:00+00:00",
            "market_session_date": "2026-08-05",
            "price": latest_close,
            "bars": bars,
            "bar_count": len(bars),
        }

    def yahoo_chart(self, current_price: float = 120.05, history_price: float = 120.05, quote_session: str = "2026-08-05") -> dict:
        return {
            "ticker": "TEST",
            "price": current_price,
            "prev_close": 119.0,
            "day_change_pct": 1.0,
            "rel_volume": 1.25,
            "volume": 250_000,
            "high_today": current_price + 1.0,
            "low_today": current_price - 1.0,
            "daily_history": [{"session_date": "2026-08-05", "close": history_price}],
            "source_health": {
                "provider": "Yahoo chart endpoint",
                "market_session_date": quote_session,
            },
        }

    def split_calendar(self, events: list[dict] | None = None, status: str = "available") -> dict:
        events = events or []
        return {
            "status": status,
            "provider": "Nasdaq public splits calendar",
            "fetched_at": "2026-08-05T20:10:00+00:00",
            "window_start": "2026-07-22",
            "window_end": "2026-08-05",
            "events_by_ticker": {"TEST": events} if events else {},
        }

    def test_reconciliation_uses_verified_history_for_technicals(self):
        yahoo = self.yahoo_chart()

        reconciled = universe_scan.reconcile_verified_daily(yahoo, self.verified_history())

        self.assertEqual(reconciled["price"], 120.05)
        self.assertEqual(reconciled["source_health"]["provider"], "Nasdaq public historical endpoint")
        self.assertEqual(reconciled["source_health"]["market_session_date"], "2026-08-05")
        self.assertEqual(reconciled["volume"], 1_590_000)
        self.assertAlmostEqual(reconciled["sma50"], sum(row["close"] for row in self.verified_history()["bars"][-50:]) / 50)

    def test_limited_history_team_idea_preserves_verified_analysis_but_marks_history_limited(self):
        verified = self.verified_history()
        verified["bars"] = verified["bars"][-5:]
        verified["bar_count"] = len(verified["bars"])
        yahoo = self.yahoo_chart()

        result = universe_scan.reconcile_limited_history_team_idea(yahoo, verified, self.split_calendar())

        self.assertEqual(result["price"], 120.05)
        self.assertEqual(result["source_health"]["bar_count"], 5)
        self.assertEqual(result["source_health"]["required_bar_count"], 50)
        self.assertTrue(result["source_health"]["history_limited"])
        self.assertEqual(result["source_health"]["provider"], "Nasdaq public historical endpoint")
        self.assertEqual(result["corporate_action_health"]["status"], "available")
        for field in ("sma10", "sma20", "sma50", "atr14", "hi10", "lo10", "hi20", "lo20", "hi60", "change_5d_pct", "above_20d", "above_50d"):
            self.assertIsNone(result[field])

        candidate = universe_scan.build_seed_candidate(result)
        self.assertEqual(candidate["setup"], "Limited history — newly listed")
        self.assertEqual(candidate["recClass_seed"], "wait")
        self.assertEqual(candidate["chart"]["entry"], "N/A")
        self.assertEqual(candidate["chart"]["stop"], "N/A")
        self.assertEqual(candidate["risk_reward"]["r_to_target1"], 0.0)
        self.assertEqual(candidate["score_inputs"]["technical"], 0)

    def test_limited_history_never_publishes_partial_window_technicals(self):
        for bar_count in (2, 5, 10, 14, 20, 49):
            with self.subTest(bar_count=bar_count):
                verified = self.verified_history()
                verified["bars"] = verified["bars"][-bar_count:]
                verified["bar_count"] = bar_count
                result = universe_scan.reconcile_limited_history_team_idea(self.yahoo_chart(), verified, self.split_calendar())

                self.assertIsNone(result["sma10"])
                self.assertIsNone(result["sma20"])
                self.assertIsNone(result["sma50"])
                self.assertIsNone(result["atr14"])
                self.assertIsNone(result["change_5d_pct"])

    def test_limited_history_team_idea_still_requires_cross_source_agreement(self):
        verified = self.verified_history()
        verified["bars"] = verified["bars"][-5:]
        verified["bar_count"] = len(verified["bars"])

        with self.assertRaisesRegex(ValueError, "price disagreement"):
            universe_scan.reconcile_limited_history_team_idea(self.yahoo_chart(history_price=123.0), verified)

    def test_reconciliation_rejects_cross_source_price_disagreement(self):
        yahoo = self.yahoo_chart(history_price=123.0)

        with self.assertRaisesRegex(ValueError, "price disagreement"):
            universe_scan.reconcile_verified_daily(yahoo, self.verified_history())

    def test_reconciliation_allows_live_quote_to_differ_from_prior_verified_close(self):
        reconciled = universe_scan.reconcile_verified_daily(
            self.yahoo_chart(current_price=123.0, history_price=120.05, quote_session="2026-08-06"),
            self.verified_history(),
        )

        self.assertEqual(reconciled["price"], 123.0)
        self.assertEqual(reconciled["prev_close"], 120.0)
        self.assertEqual(reconciled["rel_volume"], 1.25)
        self.assertLess(reconciled["source_health"]["cross_source_price_divergence_pct"], 1.0)

    def test_reconciliation_uses_same_session_quote_when_the_daily_bar_lags(self):
        yahoo = self.yahoo_chart(current_price=120.05)
        yahoo["daily_history"][0]["session_date"] = "2026-08-04"
        yahoo["daily_history"][0]["close"] = 200.0

        reconciled = universe_scan.reconcile_verified_daily(yahoo, self.verified_history())

        self.assertEqual(reconciled["source_health"]["daily_close_witness"], "quote")
        self.assertEqual(reconciled["source_health"]["market_session_date"], "2026-08-05")
        self.assertEqual(reconciled["price"], 120.05)
        self.assertEqual(
            reconciled["source_health"]["cross_source_price_divergence_pct"],
            round(abs(120.05 - 120.0) / 120.0 * 100.0, 4),
        )
        self.assertEqual(reconciled["volume"], 1_590_000)

    def test_reconciliation_rejects_when_neither_bar_nor_quote_matches_verified_session(self):
        yahoo = self.yahoo_chart(quote_session="2026-08-04")
        yahoo["daily_history"][0]["session_date"] = "2026-08-04"

        with self.assertRaisesRegex(ValueError, "session disagreement"):
            universe_scan.reconcile_verified_daily(yahoo, self.verified_history())

    def test_reconciliation_marks_recent_split_for_review(self):
        yahoo = self.yahoo_chart()
        yahoo["source_health"]["fetched_at"] = "2026-08-05T20:10:00+00:00"
        yahoo["corporate_actions"] = {"splits": [{"date": "2026-08-04", "ratio": "10:1"}], "dividends": []}
        verified = self.verified_history()

        result = universe_scan.reconcile_verified_daily(yahoo, verified)

        self.assertTrue(result["corporate_action_health"]["review_required"])
        self.assertEqual(result["corporate_action_health"]["sessions_since_latest_split"], 1)

    def test_reconciliation_accepts_independent_no_split_coverage(self):
        yahoo = self.yahoo_chart()
        yahoo["source_health"]["fetched_at"] = "2026-08-05T20:10:00+00:00"
        yahoo["corporate_actions"] = {"splits": [], "dividends": []}

        result = universe_scan.reconcile_verified_daily(yahoo, self.verified_history(), self.split_calendar())

        health = result["corporate_action_health"]
        self.assertEqual(health["status"], "available")
        self.assertEqual(health["agreement_status"], "agree")
        self.assertFalse(health["review_required"])

    def test_reconciliation_fails_closed_when_independent_split_coverage_is_unavailable(self):
        yahoo = self.yahoo_chart()
        yahoo["source_health"]["fetched_at"] = "2026-08-05T20:10:00+00:00"
        yahoo["corporate_actions"] = {"splits": [], "dividends": []}

        result = universe_scan.reconcile_verified_daily(
            yahoo,
            self.verified_history(),
            self.split_calendar(status="unavailable"),
        )

        self.assertEqual(result["corporate_action_health"]["status"], "unavailable")

    def test_reconciliation_requires_review_for_nasdaq_only_recent_split(self):
        yahoo = self.yahoo_chart()
        yahoo["source_health"]["fetched_at"] = "2026-08-05T20:10:00+00:00"
        yahoo["corporate_actions"] = {"splits": [], "dividends": []}
        nasdaq_event = {"symbol": "TEST", "date": "2026-08-04", "ratio": "10:1"}

        result = universe_scan.reconcile_verified_daily(
            yahoo,
            self.verified_history(),
            self.split_calendar([nasdaq_event]),
        )

        health = result["corporate_action_health"]
        self.assertEqual(health["agreement_status"], "disagree")
        self.assertTrue(health["review_required"])
        self.assertEqual(health["sessions_since_latest_split"], 1)

    def test_reconciliation_requires_review_for_ratio_disagreement(self):
        yahoo = self.yahoo_chart()
        yahoo["source_health"]["fetched_at"] = "2026-08-05T20:10:00+00:00"
        yahoo["corporate_actions"] = {"splits": [{"date": "2026-08-04", "ratio": "2:1"}], "dividends": []}
        nasdaq_event = {"symbol": "TEST", "date": "2026-08-04", "ratio": "10:1"}

        result = universe_scan.reconcile_verified_daily(
            yahoo,
            self.verified_history(),
            self.split_calendar([nasdaq_event]),
        )

        health = result["corporate_action_health"]
        self.assertEqual(health["agreement_status"], "disagree")
        self.assertTrue(health["review_required"])

    def test_nasdaq_asset_class_uses_yahoo_instrument_type(self):
        self.assertEqual(universe_scan.nasdaq_asset_class({"instrument_type": "ETF"}), "etf")
        self.assertEqual(universe_scan.nasdaq_asset_class({"instrument_type": "EQUITY"}), "stocks")


if __name__ == "__main__":
    unittest.main()
