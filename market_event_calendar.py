from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from typing import Any

NASDAQ_CALENDAR_URL = "https://api.nasdaq.com/api/calendar/earnings"
NASDAQ_SPLITS_URL = "https://api.nasdaq.com/api/calendar/splits"
NASDAQ_CALENDAR_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; SignalDeskPrototype/1.0; private decision-support)",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.nasdaq.com/market-activity/earnings",
}
NASDAQ_SPLITS_HEADERS = {
    **NASDAQ_CALENDAR_HEADERS,
    "Referer": "https://www.nasdaq.com/market-activity/stock-splits",
}


def normalize_split_ratio(value: Any) -> str:
    text = str(value or "").replace(" ", "")
    try:
        if text.endswith("%"):
            ratio = (Fraction(100) + Fraction(text[:-1])) / 100
        else:
            parts = text.split(":")
            if len(parts) != 2:
                raise ValueError
            ratio = Fraction(parts[0]) / Fraction(parts[1])
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError("split ratio is invalid") from exc
    if ratio <= 0:
        raise ValueError("split ratio is invalid")
    return f"{ratio.numerator}:{ratio.denominator}"


def parse_split_window(
    payload: dict[str, Any],
    start_date: date,
    end_date: date,
    *,
    fetched_at: str | None = None,
) -> dict[str, Any]:
    if end_date < start_date:
        raise ValueError("split window end precedes start")
    status = payload.get("status") if isinstance(payload, dict) else None
    if not isinstance(status, dict) or status.get("rCode") != 200:
        raise ValueError(f"Nasdaq splits calendar failed for {start_date.isoformat()}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("Nasdaq splits calendar data is unavailable")
    try:
        as_of = datetime.strptime(str(data.get("asOf") or ""), "%a, %b %d, %Y").date()
    except ValueError as exc:
        raise ValueError("Nasdaq splits calendar as-of date is invalid") from exc
    if as_of < end_date:
        raise ValueError(f"Nasdaq splits calendar does not cover {end_date.isoformat()}")
    rows = data.get("rows")
    if not isinstance(rows, list):
        raise ValueError("Nasdaq splits calendar rows are invalid")

    events_by_ticker: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Nasdaq split row is invalid")
        symbol = str(row.get("symbol") or "").upper().strip()
        if not symbol or not all(character.isalnum() or character in {".", "-"} for character in symbol):
            raise ValueError("Nasdaq split symbol is invalid")
        try:
            execution_date = datetime.strptime(str(row.get("executionDate") or ""), "%m/%d/%Y").date()
        except ValueError as exc:
            raise ValueError(f"Nasdaq split date is invalid for {symbol}") from exc
        if execution_date < start_date:
            raise ValueError(f"Nasdaq split for {symbol} precedes requested start")
        ratio = normalize_split_ratio(row.get("ratio"))
        event_key = (symbol, execution_date.isoformat())
        if event_key in seen:
            raise ValueError(f"Nasdaq splits calendar duplicates {symbol} on {event_key[1]}")
        seen.add(event_key)
        if execution_date > end_date:
            continue
        events_by_ticker.setdefault(symbol, []).append({
            "symbol": symbol,
            "name": str(row.get("name") or symbol),
            "date": execution_date.isoformat(),
            "ratio": ratio,
        })

    return {
        "status": "available",
        "provider": "Nasdaq public splits calendar",
        "fetched_at": fetched_at or datetime.now(timezone.utc).isoformat(),
        "as_of": as_of.isoformat(),
        "window_start": start_date.isoformat(),
        "window_end": end_date.isoformat(),
        "query_dates": [start_date.isoformat()],
        "events_by_ticker": events_by_ticker,
        "event_count": sum(len(events) for events in events_by_ticker.values()),
    }


def fetch_split_window(start_date: date, end_date: date, *, timeout: float = 15.0) -> dict[str, Any]:
    """Fetch Nasdaq's lower-bound date query and retain completed events through end_date.

    The splits endpoint returns rows whose execution date is on or after the requested
    date and reports the response coverage date in data.asOf. parse_split_window rejects
    rows before start_date and responses whose asOf does not cover end_date.
    """
    query = urllib.parse.urlencode({"date": start_date.isoformat()})
    request = urllib.request.Request(f"{NASDAQ_SPLITS_URL}?{query}", headers=NASDAQ_SPLITS_HEADERS)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return parse_split_window(payload, start_date, end_date)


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
