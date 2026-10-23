from __future__ import annotations

from datetime import datetime
from typing import Any

from market_event_calendar import normalize_split_ratio


def reconcile_corporate_actions(
    yahoo: dict[str, Any],
    split_calendar: dict[str, Any] | None,
    bars: list[dict[str, Any]],
) -> dict[str, Any]:
    raw_corporate_actions = yahoo.get("corporate_actions")
    corporate_actions: dict[str, Any] = raw_corporate_actions if isinstance(raw_corporate_actions, dict) else {}
    raw_splits = corporate_actions.get("splits")
    splits: list[dict[str, Any]] = raw_splits if isinstance(raw_splits, list) else []
    raw_dividends = corporate_actions.get("dividends")
    dividends: list[dict[str, Any]] = raw_dividends if isinstance(raw_dividends, list) else []
    yahoo_events = []
    for split in splits:
        if not isinstance(split, dict):
            raise ValueError("Yahoo split metadata is invalid")
        try:
            split_date = datetime.fromisoformat(str(split.get("date") or "")).date().isoformat()
            ratio = normalize_split_ratio(split.get("ratio"))
        except ValueError as exc:
            raise ValueError("Yahoo split metadata is invalid") from exc
        yahoo_events.append({"date": split_date, "ratio": ratio})

    calendar = split_calendar if isinstance(split_calendar, dict) else {}
    events_by_ticker = calendar.get("events_by_ticker")
    ticker = str(yahoo.get("ticker") or "").upper()
    raw_nasdaq_events = events_by_ticker.get(ticker, []) if isinstance(events_by_ticker, dict) else []
    nasdaq_events: list[dict[str, Any]] = raw_nasdaq_events if isinstance(raw_nasdaq_events, list) else []
    coverage_available = (
        calendar.get("status") == "available"
        and isinstance(events_by_ticker, dict)
        and bool(calendar.get("fetched_at"))
        and bool(calendar.get("window_start"))
        and bool(calendar.get("window_end"))
    )
    if coverage_available:
        window_start = str(calendar["window_start"])
        window_end = str(calendar["window_end"])
        yahoo_window_events = [event for event in yahoo_events if window_start <= event["date"] <= window_end]
        yahoo_set = {(event["date"], event["ratio"]) for event in yahoo_window_events}
        nasdaq_set = {(str(event.get("date")), normalize_split_ratio(event.get("ratio"))) for event in nasdaq_events}
        agreement_status = "agree" if yahoo_set == nasdaq_set else "disagree"
    else:
        yahoo_window_events = []
        agreement_status = "unavailable"

    all_events = [*yahoo_window_events, *nasdaq_events] if coverage_available else yahoo_events
    split_dates = sorted({str(event.get("date")) for event in all_events if event.get("date")})
    sessions_since_latest_split = None
    if split_dates:
        latest_split = split_dates[-1]
        sessions_since_latest_split = sum(1 for bar in bars if str(bar["session_date"]) > latest_split)
    recent_split = sessions_since_latest_split is not None and sessions_since_latest_split <= 5
    review_reasons = []
    if not coverage_available:
        review_reasons.append("independent split-calendar coverage unavailable")
    if agreement_status == "disagree":
        review_reasons.append("Yahoo and Nasdaq split events disagree")
    if recent_split:
        review_reasons.append("split occurred within five completed sessions")
    return {
        "status": "available" if coverage_available else "unavailable",
        "provider": "Yahoo chart events + Nasdaq public splits calendar",
        "fetched_at": calendar.get("fetched_at") or (yahoo.get("source_health") or {}).get("fetched_at"),
        "window_start": calendar.get("window_start"),
        "window_end": calendar.get("window_end"),
        "splits": splits,
        "nasdaq_splits": nasdaq_events,
        "dividends": dividends,
        "agreement_status": agreement_status,
        "sessions_since_latest_split": sessions_since_latest_split,
        "review_required": recent_split or (coverage_available and agreement_status == "disagree"),
        "review_reasons": review_reasons,
    }
