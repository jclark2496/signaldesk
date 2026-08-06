from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path
import sys
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import market_event_calendar as calendar


class NasdaqEventCalendarTests(unittest.TestCase):
    def payload(self) -> dict:
        return {
            "status": {"rCode": 200, "bCodeMessage": None},
            "data": {
                "rows": [
                    {"symbol": "NVDA", "name": "NVIDIA Corporation", "time": "time-after-hours", "fiscalQuarterEnding": "Jul/2026", "epsForecast": "$1.23"},
                    {"symbol": "AMD", "name": "Advanced Micro Devices", "time": "time-pre-market", "fiscalQuarterEnding": "Jun/2026", "epsForecast": "$0.98"},
                ]
            },
        }

    def test_parses_requested_date_as_event_provenance(self):
        events = calendar.parse_earnings_day(self.payload(), date(2026, 8, 6))

        self.assertEqual([event["symbol"] for event in events], ["NVDA", "AMD"])
        self.assertTrue(all(event["date"] == "2026-08-06" for event in events))
        self.assertEqual(events[0]["timing"], "time-after-hours")

    def test_rejects_failed_status_and_duplicate_symbols(self):
        failed = self.payload()
        failed["status"]["rCode"] = 500
        with self.assertRaisesRegex(ValueError, "calendar failed"):
            calendar.parse_earnings_day(failed, date(2026, 8, 6))

        duplicate = self.payload()
        duplicate["data"]["rows"][1]["symbol"] = "NVDA"
        with self.assertRaisesRegex(ValueError, "duplicates NVDA"):
            calendar.parse_earnings_day(duplicate, date(2026, 8, 6))

    def test_empty_success_day_is_valid(self):
        payload = {"status": {"rCode": 200}, "data": {"rows": []}}
        self.assertEqual(calendar.parse_earnings_day(payload, date(2026, 8, 8)), [])

    def test_window_preserves_successful_days_and_reports_failed_dates(self):
        responses = {
            date(2026, 8, 5): [{"symbol": "NVDA", "date": "2026-08-05"}],
            date(2026, 8, 6): ValueError("provider unavailable"),
        }

        def fake(day, *, timeout=15.0):
            result = responses[day]
            if isinstance(result, Exception):
                raise result
            return result

        with mock.patch.object(calendar, "fetch_earnings_day", side_effect=fake):
            result = calendar.fetch_earnings_window(date(2026, 8, 5), date(2026, 8, 6))

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["successful_dates"], ["2026-08-05"])
        self.assertEqual(result["failed_dates"], ["2026-08-06"])
        self.assertEqual(result["errors"], {"2026-08-06": "provider unavailable"})
        self.assertEqual(result["events_by_ticker"]["NVDA"][0]["date"], "2026-08-05")

    def test_window_is_unavailable_when_every_day_fails(self):
        with mock.patch.object(calendar, "fetch_earnings_day", side_effect=ValueError("provider unavailable")):
            result = calendar.fetch_earnings_window(date(2026, 8, 5), date(2026, 8, 6))

        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["successful_dates"], [])
        self.assertEqual(result["failed_dates"], ["2026-08-05", "2026-08-06"])
        self.assertEqual(result["events_by_ticker"], {})

    def test_ticker_calendar_returns_only_requested_symbol(self):
        source = {
            "status": "partial",
            "requested_dates": ["2026-08-06", "2026-08-07"],
            "successful_dates": ["2026-08-06"],
            "failed_dates": ["2026-08-07"],
            "events_by_ticker": {
                "NVDA": [{"symbol": "NVDA", "date": "2026-08-06"}],
                "AMD": [{"symbol": "AMD", "date": "2026-08-07"}],
            }
        }
        result = calendar.ticker_calendar(source, "nvda")
        self.assertEqual(result["earnings_dates"], ["2026-08-06"])
        self.assertEqual(len(result["earnings_events"]), 1)
        self.assertEqual(result["coverage_status"], "partial")
        self.assertEqual(result["failed_dates"], ["2026-08-07"])


class NasdaqSplitCalendarTests(unittest.TestCase):
    def payload(self) -> dict:
        return {
            "status": {"rCode": 200, "bCodeMessage": None},
            "data": {
                "asOf": "Thu, Aug 6, 2026",
                "rows": [
                    {"symbol": "RMTI", "name": "Rockwell Medical, Inc.", "ratio": "1 : 10", "executionDate": "8/01/2026"},
                    {"symbol": "IESC", "name": "IES Holdings, Inc.", "ratio": "2:1", "executionDate": "8/24/2026"},
                ],
            },
        }

    def test_parses_bounded_completed_split_window(self):
        result = calendar.parse_split_window(
            self.payload(),
            date(2026, 7, 23),
            date(2026, 8, 6),
            fetched_at="2026-08-06T17:00:00+00:00",
        )

        self.assertEqual(result["status"], "available")
        self.assertEqual(result["as_of"], "2026-08-06")
        self.assertEqual(result["window_start"], "2026-07-23")
        self.assertEqual(result["window_end"], "2026-08-06")
        self.assertEqual(result["event_count"], 1)
        self.assertEqual(result["events_by_ticker"]["RMTI"][0]["ratio"], "1:10")
        self.assertNotIn("IESC", result["events_by_ticker"])

    def test_rejects_stale_coverage_and_events_before_requested_start(self):
        stale = self.payload()
        stale["data"]["asOf"] = "Wed, Aug 5, 2026"
        with self.assertRaisesRegex(ValueError, "does not cover"):
            calendar.parse_split_window(stale, date(2026, 7, 23), date(2026, 8, 6))

        out_of_window = self.payload()
        out_of_window["data"]["rows"][0]["executionDate"] = "7/22/2026"
        with self.assertRaisesRegex(ValueError, "precedes requested start"):
            calendar.parse_split_window(out_of_window, date(2026, 7, 23), date(2026, 8, 6))

    def test_rejects_bad_status_ratio_and_duplicate_events(self):
        failed = self.payload()
        failed["status"]["rCode"] = 500
        with self.assertRaisesRegex(ValueError, "splits calendar failed"):
            calendar.parse_split_window(failed, date(2026, 7, 23), date(2026, 8, 6))

        bad_ratio = self.payload()
        bad_ratio["data"]["rows"][0]["ratio"] = "not supplied"
        with self.assertRaisesRegex(ValueError, "ratio is invalid"):
            calendar.parse_split_window(bad_ratio, date(2026, 7, 23), date(2026, 8, 6))

        duplicate = self.payload()
        duplicate["data"]["rows"].append(dict(duplicate["data"]["rows"][0]))
        with self.assertRaisesRegex(ValueError, "duplicates RMTI"):
            calendar.parse_split_window(duplicate, date(2026, 7, 23), date(2026, 8, 6))

    def test_normalizes_stock_dividend_percentages_as_ratios(self):
        payload = self.payload()
        payload["data"]["rows"][0]["ratio"] = "5%"

        result = calendar.parse_split_window(payload, date(2026, 7, 23), date(2026, 8, 6))

        self.assertEqual(result["events_by_ticker"]["RMTI"][0]["ratio"], "21:20")

    def test_rejects_inverted_window(self):
        with self.assertRaisesRegex(ValueError, "end precedes start"):
            calendar.parse_split_window(self.payload(), date(2026, 8, 7), date(2026, 8, 6))


if __name__ == "__main__":
    unittest.main()
