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


if __name__ == "__main__":
    unittest.main()
