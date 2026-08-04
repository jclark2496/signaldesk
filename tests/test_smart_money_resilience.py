import unittest
from unittest import mock

import update_smart_money_context as smart


class CorporateInsiderResilienceTests(unittest.TestCase):
    @mock.patch.object(smart.time, "sleep", return_value=None)
    @mock.patch.object(smart, "parse_openinsider", side_effect=TimeoutError("timed out"))
    def test_failed_lookup_retains_last_good_snapshot(self, _parse, _sleep):
        previous = {
            "GOOGL": {
                "corporate": {
                    "status": "ok",
                    "transaction_count": 3,
                    "open_market_purchases": 0,
                    "sales": 3,
                    "signal_read": "Recent activity is sale-heavy with no open-market purchases.",
                    "latest_sale": {"ticker": "malformed", "code": "S"},
                    "recent_transactions": [{"ticker": "malformed", "code": "S"}],
                }
            }
        }

        result = smart.gen_corporate([{"ticker": "GOOGL"}], previous)["GOOGL"]

        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["transaction_count"], 3)
        self.assertEqual(result["error"], None)
        self.assertIn("Last successful snapshot retained", result["signal_read"])
        self.assertNotIn("timed out", result["signal_read"].lower())
        self.assertEqual(result["latest_sale"]["ticker"], "GOOGL")
        self.assertEqual(result["recent_transactions"][0]["ticker"], "GOOGL")

    @mock.patch.object(smart.time, "sleep", return_value=None)
    @mock.patch.object(smart, "parse_openinsider", side_effect=TimeoutError("timed out"))
    def test_failed_lookup_without_cache_uses_neutral_user_message(self, _parse, _sleep):
        result = smart.gen_corporate([{"ticker": "NEW"}], {})["NEW"]

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["transaction_count"], 0)
        self.assertEqual(result["error"], None)
        self.assertIn("temporarily unavailable", result["signal_read"])
        self.assertNotIn("timed out", result["signal_read"].lower())


if __name__ == "__main__":
    unittest.main()
