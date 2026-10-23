from __future__ import annotations

import json
import math
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from typing import Any

NASDAQ_BASE = "https://api.nasdaq.com/api"
NASDAQ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; SignalDeskPrototype/1.0; private decision-support)",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.nasdaq.com/market-activity/stocks/",
}


def _number(value: Any, *, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"Nasdaq {field} is not numeric")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        cleaned = value.strip().replace("$", "").replace(",", "")
        if not cleaned or cleaned.upper() in {"N/A", "NA", "--"}:
            raise ValueError(f"Nasdaq {field} is unavailable")
        number = float(cleaned)
    else:
        raise ValueError(f"Nasdaq {field} is not numeric")
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"Nasdaq {field} must be positive")
    return number


def _session_date(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Nasdaq history date is unavailable")
    try:
        return datetime.strptime(value.strip(), "%m/%d/%Y").date().isoformat()
    except ValueError as exc:
        raise ValueError(f"Nasdaq history date is invalid: {value}") from exc


def parse_history_payload(payload: dict[str, Any], ticker: str, *, fetched_at: str | None = None) -> dict[str, Any]:
    status = payload.get("status") if isinstance(payload, dict) else None
    if not isinstance(status, dict) or status.get("rCode") != 200:
        raise ValueError(f"Nasdaq history request failed for {ticker}")
    data = payload.get("data")
    table = data.get("tradesTable") if isinstance(data, dict) else None
    rows = table.get("rows") if isinstance(table, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"Nasdaq history returned no rows for {ticker}")

    row_sessions = []
    for raw in rows:
        if not isinstance(raw, dict):
            raise ValueError(f"Nasdaq history row is invalid for {ticker}")
        row_sessions.append(_session_date(raw.get("date")))
    latest_reported_session = max(row_sessions)

    bars: list[dict[str, Any]] = []
    dropped_volume_rows: list[dict[str, str]] = []
    sessions: set[str] = set()
    for raw, session in zip(rows, row_sessions):
        if session in sessions:
            raise ValueError(f"Nasdaq history contains duplicate session {session} for {ticker}")
        sessions.add(session)
        open_price = _number(raw.get("open"), field="open")
        high = _number(raw.get("high"), field="high")
        low = _number(raw.get("low"), field="low")
        close = _number(raw.get("close"), field="close")
        if low > high or not low <= open_price <= high or not low <= close <= high:
            raise ValueError(f"Nasdaq OHLC integrity failed for {ticker} on {session}")
        try:
            volume = _number(raw.get("volume"), field="volume")
        except (TypeError, ValueError):
            if session == latest_reported_session or len(dropped_volume_rows) >= 2:
                raise
            dropped_volume_rows.append({"session_date": session, "reason": "volume unavailable"})
            continue
        bars.append({
            "session_date": session,
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "volume": int(volume),
        })

    bars.sort(key=lambda row: row["session_date"])
    fetched = fetched_at or datetime.now(timezone.utc).isoformat()
    latest = bars[-1]
    return {
        "status": "available",
        "provider": "Nasdaq public historical endpoint",
        "fetched_at": fetched,
        "market_session_date": latest["session_date"],
        "price": latest["close"],
        "bars": bars,
        "bar_count": len(bars),
        "dropped_volume_rows": dropped_volume_rows,
    }


def fetch_daily_history(
    ticker: str,
    start_date: date,
    end_date: date,
    *,
    timeout: float = 15.0,
    asset_class: str = "stocks",
) -> dict[str, Any]:
    symbol = ticker.upper().strip()
    if not symbol or not all(character.isalnum() or character in {".", "-"} for character in symbol):
        raise ValueError("invalid Nasdaq ticker")
    query = urllib.parse.urlencode({
        "assetclass": asset_class,
        "fromdate": start_date.isoformat(),
        "todate": end_date.isoformat(),
        "limit": 5000,
    })
    # The two vendors disagree on how a class share is written, and the pipeline sends one
    # ticker string to both. Measured against both live APIs on 2026-09-21, after BRK-B was
    # added to the desk and never reached the feed:
    #
    #     BRK-B   Yahoo 79 bars    Nasdaq rCode 400, no rows
    #     BRK.B   Yahoo no quote   Nasdaq rCode 200, 6 rows
    #
    # Without a verified close a record is never trade-ready, so before this NO class share
    # could be analysed at all. This translation is necessary but not always sufficient: it
    # makes Nasdaq RECOGNISE the symbol (rCode 200 rather than 400 "Symbol not exists"), and
    # BRK.B and BRK.A then return full history. BF.B, HEI.A and LEN.B are recognised but
    # return totalRecords 0 even over a 3.5-month window -- a vendor coverage gap, not a
    # format problem, and nothing here can close it. They now fail as "returned no rows",
    # which is at least the honest reason. The hyphen form is
    # this pipeline's canonical one (it is the feed key, the scan-universe entry and the
    # team-idea store entry), so translate for THIS VENDOR'S URL and change nothing else:
    # `parse_history_payload` uses the caller's ticker only in error messages, so a failure
    # still reads "BRK-B" and stays greppable as the name the rest of the system uses.
    nasdaq_symbol = symbol.replace("-", ".")
    url = f"{NASDAQ_BASE}/quote/{urllib.parse.quote(nasdaq_symbol)}/historical?{query}"
    request = urllib.request.Request(url, headers=NASDAQ_HEADERS)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return parse_history_payload(payload, symbol)
