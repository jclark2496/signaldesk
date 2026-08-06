from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any

NASDAQ_CALENDAR_URL = "https://api.nasdaq.com/api/calendar/earnings"
NASDAQ_CALENDAR_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; SignalDeskPrototype/1.0; private decision-support)",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.nasdaq.com/market-activity/earnings",
}


def parse_earnings_day(payload: dict[str, Any], session_date: date) -> list[dict[str, Any]]:
    status = payload.get("status") if isinstance(payload, dict) else None
    if not isinstance(status, dict) or status.get("rCode") != 200:
        raise ValueError(f"Nasdaq earnings calendar failed for {session_date.isoformat()}")
    data = payload.get("data")
    if data is None:
        return []
    rows = data.get("rows") if isinstance(data, dict) else None
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ValueError(f"Nasdaq earnings rows are invalid for {session_date.isoformat()}")
    parsed = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"Nasdaq earnings row is invalid for {session_date.isoformat()}")
        symbol = str(row.get("symbol") or "").upper().strip()
        if not symbol or not all(character.isalnum() or character in {".", "-"} for character in symbol):
            raise ValueError(f"Nasdaq earnings symbol is invalid for {session_date.isoformat()}")
        if symbol in seen:
            raise ValueError(f"Nasdaq earnings calendar duplicates {symbol} on {session_date.isoformat()}")
        seen.add(symbol)
        parsed.append({
            "symbol": symbol,
            "date": session_date.isoformat(),
            "timing": str(row.get("time") or "time-not-supplied"),
            "name": str(row.get("name") or symbol),
            "fiscal_quarter_ending": row.get("fiscalQuarterEnding"),
            "eps_forecast": row.get("epsForecast"),
        })
    return parsed


def fetch_earnings_day(session_date: date, *, timeout: float = 15.0) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({"date": session_date.isoformat()})
    request = urllib.request.Request(f"{NASDAQ_CALENDAR_URL}?{query}", headers=NASDAQ_CALENDAR_HEADERS)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return parse_earnings_day(payload, session_date)


def fetch_earnings_window(
    start_date: date,
    end_date: date,
    *,
    timeout: float = 15.0,
) -> dict[str, Any]:
    if end_date < start_date:
        raise ValueError("earnings window end precedes start")
    by_ticker: dict[str, list[dict[str, Any]]] = {}
    requested_dates = []
    successful_dates = []
    failed_dates = []
    errors = {}
    cursor = start_date
    while cursor <= end_date:
        session_date = cursor.isoformat()
        requested_dates.append(session_date)
        try:
            events = fetch_earnings_day(cursor, timeout=timeout)
        except (OSError, ValueError) as exc:
            failed_dates.append(session_date)
            errors[session_date] = str(exc)
        else:
            successful_dates.append(session_date)
            for event in events:
                by_ticker.setdefault(event["symbol"], []).append(event)
        cursor += timedelta(days=1)
    return {
        "status": "available" if not failed_dates else "partial" if successful_dates else "unavailable",
        "provider": "Nasdaq public earnings calendar",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "window_start": start_date.isoformat(),
        "window_end": end_date.isoformat(),
        "requested_dates": requested_dates,
        "successful_dates": successful_dates,
        "failed_dates": failed_dates,
        "errors": errors,
        "events_by_ticker": by_ticker,
        "event_count": sum(len(events) for events in by_ticker.values()),
    }


def ticker_calendar(calendar: dict[str, Any], ticker: str) -> dict[str, Any]:
    events_by_ticker = calendar.get("events_by_ticker") if isinstance(calendar, dict) else None
    events = events_by_ticker.get(ticker.upper(), []) if isinstance(events_by_ticker, dict) else []
    return {
        "earnings_dates": sorted({str(event["date"]) for event in events if event.get("date")}),
        "earnings_events": events,
        "coverage_status": calendar.get("status", "unavailable"),
        "requested_dates": list(calendar.get("requested_dates") or []),
        "successful_dates": list(calendar.get("successful_dates") or []),
        "failed_dates": list(calendar.get("failed_dates") or []),
    }
