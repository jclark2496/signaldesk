#!/usr/bin/env python3
"""Next-open swing plans for the one-list desk.

Rule version next_open_atr2_sellby5_v1 (docs/plans/2026-09-11-one-list-design.md):
buy at the next session's open, stop 2x ATR(14) below the signal session's close, sell by
the close of the 5th session counting the buy day, skip when the open is at or below the
stop. No cap on how many plans run at once (docs/plans/2026-09-14-open-plan-book-design.md).
Pure functions plus plan-book file I/O.
"""
from __future__ import annotations

import json
import math
import os
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from reliability_observations import (
    XNYS_CALENDAR_COVERAGE_END,
    XNYS_CALENDAR_COVERAGE_START,
    XNYS_CLOSURES,
    XNYS_EARLY_CLOSES,
)

RULE_VERSION = "next_open_atr2_sellby5_v1"
HOLD_SESSIONS = 5
STOP_ATR_MULTIPLE = 2.0
COST_PER_SIDE = 0.0005
SCOREBOARD_MIN_FINISHED = 20
RISKY_CATALYSTS = frozenset({"regulatory_legal", "ma_strategic", "labor_supply_chain", "analyst_downgrade"})
NEW_YORK = ZoneInfo("America/New_York")

PENDING = "pending"
OPEN = "open"
SKIPPED_GAP = "skipped_gap"
SKIPPED_NO_BAR = "skipped_no_bar"
STOPPED = "stopped"
SOLD_BY_DATE = "sold_by_date"
ACTIVE_STATUSES = frozenset({PENDING, OPEN})
FINISHED_STATUSES = frozenset({STOPPED, SOLD_BY_DATE})
SKIPPED_STATUSES = frozenset({SKIPPED_GAP, SKIPPED_NO_BAR})

REASON_AFTER_CLOSE = "Plans are made after the close"
REASON_VERIFIED = "Waiting for verified prices"
REASON_AVOID = "On Avoid"
REASON_LEVELS = "Plan levels unavailable"
REASON_CALENDAR = "Outside the trading calendar"
REASON_EARNINGS_UNREADABLE = "Earnings date unreadable"
REASON_EARNINGS_CALENDAR = "Earnings calendar unavailable"
REASON_NEWS = "News unavailable"
REASON_CORPORATE_ACTIONS = "Corporate action review needed"
VERIFIED_DAILY_PROVIDER = "Nasdaq public historical endpoint"
MAX_PRICE_DIVERGENCE_PCT = 1.0  # the generator's MAX_INTERNAL_PRICE_DIVERGENCE_PCT

PLAN_FIELDS = (
    "plan_id", "ticker", "rule_version", "made_at", "signal_session", "reference_close",
    "atr14", "stop", "buy_day", "sell_by", "first_resistance", "swing_rank",
)


# ---- calendar ---------------------------------------------------------------------------

def is_session(day: date) -> bool:
    return (
        XNYS_CALENDAR_COVERAGE_START <= day <= XNYS_CALENDAR_COVERAGE_END
        and day.weekday() < 5
        and day.isoformat() not in XNYS_CLOSURES
    )


def next_session(day: date) -> date | None:
    probe = day + timedelta(days=1)
    while probe <= XNYS_CALENDAR_COVERAGE_END:
        if is_session(probe):
            return probe
        probe += timedelta(days=1)
    return None


def session_number(start: date, n: int) -> date | None:
    """The nth session counting `start` (which must be a session) as the first."""
    if n < 1 or not is_session(start):
        return None
    day = start
    for _ in range(n - 1):
        following = next_session(day)
        if following is None:
            return None
        day = following
    return day


def sessions_through(start: date, end: date) -> list[date]:
    days: list[date] = []
    day: date | None = start if is_session(start) else next_session(start)
    while day is not None and day <= end:
        days.append(day)
        day = next_session(day)
    return days


def session_open_utc(day: date) -> datetime:
    return datetime.combine(day, time(9, 30), tzinfo=NEW_YORK).astimezone(timezone.utc)


def session_close_utc(day: date) -> datetime:
    close = time(13, 0) if day.isoformat() in XNYS_EARLY_CLOSES else time(16, 0)
    return datetime.combine(day, close, tzinfo=NEW_YORK).astimezone(timezone.utc)


# ---- parsing ----------------------------------------------------------------------------

def parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def parse_day(value: Any) -> date | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def positive_price(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.replace(",", "").strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) and number > 0 else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


# ---- eligibility and proposals ------------------------------------------------------------

def plan_making_session(generated_at: datetime, session_text: Any) -> date | None:
    """The session plans may be made from: generated after its close and before the next open."""
    session = parse_day(session_text)
    if session is None or not is_session(session) or generated_at < session_close_utc(session):
        return None
    buy_day = next_session(session)
    if buy_day is None or generated_at >= session_open_utc(buy_day):
        return None
    return session


def _blocked(reason: str) -> dict[str, Any]:
    return {"eligible": False, "reason": reason}


def last_completed_session(generated_at: datetime) -> date | None:
    """The latest XNYS session whose close is at or before generated_at, within calendar coverage."""
    day = generated_at.astimezone(ZoneInfo("America/New_York")).date()
    for _ in range(10):
        if is_session(day) and session_close_utc(day) <= generated_at:
            return day
        day -= timedelta(days=1)
    return None


def verified_session_close(candidate: dict[str, Any], session: date) -> float | None:
    """Nasdaq's verified close for the session: its daily bar is posted and agrees with Yahoo within 1%."""
    daily = _dict(_dict(candidate.get("source_health")).get("daily"))
    divergence = daily.get("cross_source_price_divergence_pct")
    if (
        daily.get("status") != "available"
        or daily.get("provider") != VERIFIED_DAILY_PROVIDER
        or daily.get("market_session_date") != session.isoformat()
        or daily.get("history_limited") is True
        or parse_utc(daily.get("fetched_at")) is None
        or isinstance(divergence, bool)
        or not isinstance(divergence, (int, float))
        or not math.isfinite(float(divergence))
        or abs(float(divergence)) > MAX_PRICE_DIVERGENCE_PCT
    ):
        return None
    return positive_price(daily.get("price"))


def evaluate_candidate(ticker: str, candidate: dict[str, Any], generated_at: datetime) -> dict[str, Any] | None:
    """Design rules 1-5. None when the stock is not on the swing list (not a plan candidate)."""
    # §3.6: a Watch record never gets a plan, even in addition to the missing-swing-list guard below.
    if candidate.get("desk_lane") == "watch":
        return None
    lists = candidate.get("list") if isinstance(candidate.get("list"), list) else []
    if "swing" not in lists:
        return None
    completed = last_completed_session(generated_at)
    session = plan_making_session(generated_at, completed.isoformat() if completed else None)
    if session is None:
        return _blocked(REASON_AFTER_CLOSE)
    # Plans rest on Nasdaq's verified bar for the session, posted about 22:00 ET; its close sets the stop.
    close = verified_session_close(candidate, session)
    if close is None:
        return _blocked(REASON_VERIFIED)
    health = _dict(candidate.get("source_health"))
    if _dict(health.get("event_calendar")).get("status") != "available":
        return _blocked(REASON_EARNINGS_CALENDAR)
    if _dict(health.get("news")).get("status") != "available":
        return _blocked(REASON_NEWS)
    actions = _dict(health.get("corporate_actions"))
    if actions.get("status") != "available" or actions.get("review_required") is True:
        return _blocked(REASON_CORPORATE_ACTIONS)
    if "avoid" in lists or candidate.get("recClass") == "no":
        return _blocked(REASON_AVOID)
    catalyst = _dict(candidate.get("catalyst_detail"))
    if catalyst.get("type") in RISKY_CATALYSTS:
        return _blocked(f"Risky news: {catalyst.get('label') or catalyst.get('type')}")
    risk_reward = _dict(candidate.get("risk_reward"))
    atr = positive_price(risk_reward.get("atr14"))
    if atr is None:
        return _blocked(REASON_LEVELS)
    stop = round(close - STOP_ATR_MULTIPLE * atr, 2)
    if stop <= 0:
        return _blocked(REASON_LEVELS)
    buy_day = next_session(session)
    sell_by = session_number(buy_day, HOLD_SESSIONS) if buy_day else None
    if buy_day is None or sell_by is None:
        return _blocked(REASON_CALENDAR)
    earnings_text = _dict(candidate.get("event_risk")).get("nearest_earnings")
    if earnings_text not in (None, ""):
        earnings = parse_day(str(earnings_text))
        if earnings is None:
            return _blocked(REASON_EARNINGS_UNREADABLE)
        if buy_day <= earnings <= sell_by:
            return _blocked(f"Earnings {earnings.strftime('%b')} {earnings.day}, before the sell-by date")
    swing_rank = _dict(candidate.get("rank")).get("swing")
    plan = {
        "plan_id": f"{ticker}:{session.isoformat()}",
        "ticker": ticker,
        "rule_version": RULE_VERSION,
        "made_at": generated_at.isoformat(),
        "signal_session": session.isoformat(),
        "reference_close": round(close, 4),
        "atr14": round(atr, 4),
        "stop": stop,
        "buy_day": buy_day.isoformat(),
        "sell_by": sell_by.isoformat(),
        "first_resistance": positive_price(risk_reward.get("target1")),
        "swing_rank": swing_rank if isinstance(swing_rank, int) and not isinstance(swing_rank, bool) else 99,
    }
    return {"eligible": True, "plan": plan}


def attach_plan_proposals(feed: dict[str, Any]) -> None:
    generated_at = parse_utc(feed.get("generated_at"))
    for ticker, candidate in (feed.get("data") or {}).items():
        if not isinstance(candidate, dict):
            continue
        candidate.pop("next_open_plan_proposal", None)
        candidate.pop("next_open_plan_blocked", None)
        if generated_at is None:
            continue
        result = evaluate_candidate(ticker, candidate, generated_at)
        if result is None:
            continue
        if result["eligible"]:
            candidate["next_open_plan_proposal"] = result["plan"]
        else:
            candidate["next_open_plan_blocked"] = {"reason": result["reason"], "rule_version": RULE_VERSION}


def validate_plan_fields(ticker: str, candidate: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    proposal = candidate.get("next_open_plan_proposal")
    block = candidate.get("next_open_plan_blocked")
    if proposal is not None and block is not None:
        errors.append(f"{ticker}: carries both a plan proposal and a plan block")
    if block is not None and (
        type(block) is not dict
        or set(block) != {"reason", "rule_version"}
        or not isinstance(block.get("reason"), str)
        or not block["reason"].strip()
        or block.get("rule_version") != RULE_VERSION
    ):
        errors.append(f"{ticker}: malformed next_open_plan_blocked")
    if proposal is None:
        return errors
    if type(proposal) is not dict or tuple(proposal) != PLAN_FIELDS:
        errors.append(f"{ticker}: malformed next_open_plan_proposal")
        return errors
    if proposal.get("ticker") != ticker or proposal.get("rule_version") != RULE_VERSION:
        errors.append(f"{ticker}: plan proposal identity mismatch")
    lists = candidate.get("list") if isinstance(candidate.get("list"), list) else []
    signal_day = parse_day(proposal.get("signal_session"))
    verified_close = verified_session_close(candidate, signal_day) if signal_day else None
    if verified_close is None or "swing" not in lists:
        errors.append(f"{ticker}: plan proposal without Nasdaq's verified bar for its session on the swing list")
    elif positive_price(proposal.get("reference_close")) != round(verified_close, 4):
        errors.append(f"{ticker}: plan proposal close is not the verified close")
    close, stop = positive_price(proposal.get("reference_close")), positive_price(proposal.get("stop"))
    if close is None or stop is None or stop >= close:
        errors.append(f"{ticker}: plan proposal stop must sit below the reference close")
    signal, buy_day, sell_by = (parse_day(proposal.get(key)) for key in ("signal_session", "buy_day", "sell_by"))
    if signal is None or buy_day is None or sell_by is None or not signal < buy_day <= sell_by:
        errors.append(f"{ticker}: plan proposal dates out of order")
    return errors


# ---- plan book ----------------------------------------------------------------------------

NEXT_STATUSES = {
    PENDING: frozenset({OPEN, SKIPPED_GAP, SKIPPED_NO_BAR}),
    OPEN: frozenset({STOPPED, SOLD_BY_DATE}),
}
STATUS_FIELDS = ("fill_session", "fill_price", "exit_session", "exit_price")


def _unterminated_tail(text: str) -> str | None:
    """The file's final line when it isn't newline-terminated, or None when the text is
    empty or already ends cleanly. Doesn't judge whether that tail is valid JSON."""
    if not text or text.endswith("\n"):
        return None
    return text.rsplit("\n", 1)[-1]


def has_torn_tail(path: Path) -> bool:
    """True only when the file's final line was never completed: it's missing its trailing
    newline *and* isn't valid JSON on its own. A complete JSON object simply recorded
    without its trailing newline is still a real event, not a torn tail -- only a fragment
    that fails to parse is."""
    if not path.exists():
        return False
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size == 0:
        return False
    with path.open("rb") as handle:
        handle.seek(-1, 2)
        last_byte = handle.read(1)
    if last_byte == b"\n":
        return False
    tail = _unterminated_tail(path.read_text())
    if tail is None:
        return False
    try:
        json.loads(tail)
    except json.JSONDecodeError:
        return True
    return False


def read_events(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    text = path.read_text()
    lines = text.splitlines()
    torn = bool(text) and not text.endswith("\n")
    total = len(lines)
    events: list[dict[str, Any]] = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError as exc:
            if torn and number == total:
                # The last line was never completed (no trailing newline): it was never a
                # recorded event, so this fragment is ignored rather than raised.
                continue
            raise ValueError(f"{path}:{number}: invalid plan-book line: {exc}") from exc
    return events


def append_events(path: Path, events: list[dict[str, Any]]) -> None:
    if not events:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        text = path.read_text()
        tail = _unterminated_tail(text)
        if tail is not None:
            try:
                json.loads(tail)
            except json.JSONDecodeError:
                # The trailing fragment was never a complete event, so dropping it isn't a
                # history rewrite: it truncates back to the last event this book actually
                # recorded.
                path.write_text(text.rsplit("\n", 1)[0] + "\n" if "\n" in text else "")
            else:
                # A complete event that was simply never newline-terminated: keep it, just
                # terminate its line so the new events below don't get merged onto it.
                with path.open("a") as handle:
                    handle.write("\n")
    payload = "".join(json.dumps(event, sort_keys=True) + "\n" for event in events)
    with path.open("a") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())


def apply_events(state: dict[str, dict[str, Any]], events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return a new state. Plan fields never change; statuses only move forward."""
    result = {plan_id: dict(plan) for plan_id, plan in state.items()}
    for event in events:
        kind = event.get("event")
        if kind == "made":
            plan = event["plan"]
            if plan["plan_id"] in result:
                raise ValueError(f"plan {plan['plan_id']} made twice")
            result[plan["plan_id"]] = {**plan, "status": PENDING, "made_recorded_at": event["at"]}
        elif kind == "status":
            plan_id = event.get("plan_id")
            current = result.get(plan_id)
            if current is None:
                raise ValueError(f"status event for unknown plan {plan_id}"[:200])
            missing = [key for key in ("status", "session") if key not in event]
            if missing:
                raise ValueError(f"plan {plan_id}: status event missing {', '.join(missing)}"[:200])
            status = event["status"]
            if status not in NEXT_STATUSES.get(current["status"], frozenset()):
                raise ValueError(f"plan {plan_id} cannot move from {current['status']} to {status}"[:200])
            current["status"] = status
            current["status_session"] = event["session"]
            for key in STATUS_FIELDS:
                if key in event:
                    current[key] = event[key]
        else:
            raise ValueError(f"unknown plan-book event {kind!r}")
    return result


def book_started_at(events: list[dict[str, Any]]) -> str | None:
    made_at = [event["at"] for event in events if event.get("event") == "made"]
    return min(made_at) if made_at else None


def commit_proposals(
    state: dict[str, dict[str, Any]],
    proposals: list[dict[str, Any]],
    at: str,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Design rules 6-7 as of Sep 15 2026: one plan per stock while its plan runs; no cap on how many
    plans run at once (the 5-plan cap was retired: it was a portfolio rule, not a desk rule --
    docs/plans/2026-09-14-open-plan-book-design.md). Swing rank first. `limit_blocked` is kept, always
    empty, for the summary and page contracts."""
    made: list[dict[str, Any]] = []
    limit_blocked: dict[str, str] = {}
    working = apply_events(state, [])
    ordered = sorted(
        (p for p in proposals if isinstance(p, dict) and tuple(p) == PLAN_FIELDS and p.get("rule_version") == RULE_VERSION),
        key=lambda p: (p["swing_rank"], p["ticker"]),
    )
    for proposal in ordered:
        if proposal["plan_id"] in working:
            continue
        if any(plan["ticker"] == proposal["ticker"] and plan["status"] in ACTIVE_STATUSES for plan in working.values()):
            continue
        event = {"event": "made", "at": at, "plan": dict(proposal)}
        made.append(event)
        working = apply_events(working, [event])
    return made, limit_blocked


# ---- statuses and scoring -------------------------------------------------------------------

def status_event(plan: dict[str, Any], status: str, session: str, at: str, **fields: Any) -> dict[str, Any]:
    return {"event": "status", "plan_id": plan["plan_id"], "status": status, "session": session, "at": at, **fields}


def advance_plan(plan: dict[str, Any], bars_by_session: dict[str, dict[str, Any]], at: str) -> list[dict[str, Any]]:
    """Status events from verified daily bars keyed by ISO session date. Processing stops at the
    first calendar session without a bar, so a missing price is never guessed."""
    if plan.get("status") not in ACTIVE_STATUSES:
        return []
    stop = float(plan["stop"])
    events: list[dict[str, Any]] = []
    if plan["status"] == PENDING:
        bar = bars_by_session.get(plan["buy_day"])
        if bar is None:
            if any(session > plan["buy_day"] for session in bars_by_session):
                return [status_event(plan, SKIPPED_NO_BAR, plan["buy_day"], at)]
            return []
        if float(bar["open"]) <= stop:
            return [status_event(plan, SKIPPED_GAP, plan["buy_day"], at)]
        fill_session = plan["buy_day"]
        events.append(status_event(plan, OPEN, fill_session, at, fill_session=fill_session, fill_price=round(float(bar["open"]), 4)))
    else:
        fill_session = plan["fill_session"]
    for session in sessions_through(parse_day(plan["buy_day"]), parse_day(plan["sell_by"])):
        key = session.isoformat()
        bar = bars_by_session.get(key)
        if bar is None:
            return events
        if key != fill_session and float(bar["open"]) <= stop:
            events.append(status_event(plan, STOPPED, key, at, exit_session=key, exit_price=round(float(bar["open"]), 4)))
            return events
        if float(bar["low"]) <= stop:
            events.append(status_event(plan, STOPPED, key, at, exit_session=key, exit_price=round(stop, 4)))
            return events
        if key == plan["sell_by"]:
            events.append(status_event(plan, SOLD_BY_DATE, key, at, exit_session=key, exit_price=round(float(bar["close"]), 4)))
            return events
    return events


def score_plan(plan: dict[str, Any], spy_by_session: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    if plan.get("status") not in FINISHED_STATUSES:
        return None
    fill, exit_price = float(plan["fill_price"]), float(plan["exit_price"])
    bought, sold = fill * (1 + COST_PER_SIDE), exit_price * (1 - COST_PER_SIDE)
    return_pct = (sold - bought) / bought * 100
    spy_open = positive_price(_dict(spy_by_session.get(plan["fill_session"])).get("open"))
    spy_close = positive_price(_dict(spy_by_session.get(plan["exit_session"])).get("close"))
    spy_pct = (spy_close - spy_open) / spy_open * 100 if spy_open and spy_close else None
    return {
        "plan_id": plan["plan_id"], "ticker": plan["ticker"], "outcome_model_version": RULE_VERSION,
        "status": plan["status"], "signal_session": plan["signal_session"], "buy_day": plan["buy_day"],
        "sell_by": plan["sell_by"], "stop": plan["stop"], "fill_session": plan["fill_session"],
        "fill_price": plan["fill_price"], "exit_session": plan["exit_session"], "exit_price": plan["exit_price"],
        "return_pct": round(return_pct, 3),
        "spy_return_pct": round(spy_pct, 3) if spy_pct is not None else None,
        "excess_return_pct": round(return_pct - spy_pct, 3) if spy_pct is not None else None,
    }


def scoreboard(plans: dict[str, dict[str, Any]], outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    rows = sorted((row for row in outcomes if row), key=lambda row: (row["exit_session"], row["ticker"]), reverse=True)
    returns = [row["return_pct"] for row in rows]
    excess = [row["excess_return_pct"] for row in rows if row["excess_return_pct"] is not None]
    finished = len(rows)
    totals = {
        "win_rate_pct": round(100 * sum(1 for value in returns if value > 0) / finished, 1) if finished else None,
        "avg_return_pct": round(sum(returns) / finished, 3) if finished else None,
        "avg_excess_return_pct": round(sum(excess) / len(excess), 3) if excess else None,
        "worst_return_pct": round(min(returns), 3) if finished else None,
        "benchmark_count": len(excess),
    }
    if finished < SCOREBOARD_MIN_FINISHED:
        verdict = "too_few_to_judge"
    elif totals["avg_excess_return_pct"] is None:
        verdict = "benchmark_unavailable"
    elif totals["avg_excess_return_pct"] > 0:
        verdict = "beating_spy"
    else:
        verdict = "not_beating_spy"
    statuses = [plan.get("status") for plan in plans.values() if isinstance(plan, dict)]
    return {
        "rule_version": RULE_VERSION,
        "min_finished_to_judge": SCOREBOARD_MIN_FINISHED,
        "finished_count": finished,
        "open_count": statuses.count(OPEN),
        "pending_count": statuses.count(PENDING),
        "skipped": {status: statuses.count(status) for status in sorted(SKIPPED_STATUSES)},
        "verdict": verdict,
        "totals": totals,
        "rows": rows,
    }


def plans_section(book_latest: dict[str, Any]) -> dict[str, Any]:
    latest = _dict(book_latest)
    values = [plan for plan in _dict(latest.get("plans")).values() if isinstance(plan, dict)]
    active = sorted(
        (plan for plan in values if plan.get("status") in ACTIVE_STATUSES),
        key=lambda plan: (plan["status"] != OPEN, plan["sell_by"], plan["swing_rank"], plan["ticker"]),
    )
    recent = sorted(
        (plan for plan in values if plan.get("status") not in ACTIVE_STATUSES),
        key=lambda plan: (plan.get("status_session") or plan["buy_day"], plan["ticker"]),
        reverse=True,
    )[:20]
    return {
        "rule_version": RULE_VERSION,
        "generated_at": latest.get("generated_at"),
        "book_started_at": latest.get("book_started_at"),
        "active": active,
        "recent": recent,
        "limit_blocked": _dict(latest.get("limit_blocked")),
        "errors": _dict(latest.get("errors")),
    }
