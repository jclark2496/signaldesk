#!/usr/bin/env python3
"""Update Signal Desk outcome ledger from saved signal snapshots.

Reads the active target-model-versioned snapshot ledger and writes matching:
  - append-only changed/new outcomes
  - latest outcome per snapshot_id

This is intentionally conservative. Daily bars cannot prove intraday order when
entry/stop/target are all touched in the same candle, so those cases are marked
ambiguous instead of wins.

Outcome model `fills_v2` fills each plan the way its order would have filled:
extended setups rest a pullback limit below price, every other plan is a buy
stop at or above price. Gaps fill at the open, triggered trades that reach
neither stop nor target exit at the last window close, and only completed
America/New_York session bars are scored.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, time, timezone, timedelta, date
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from reliability_observations import XNYS_EARLY_CLOSES
from target_integrity import validate_observed_target
import next_open_plans as nop
from market_data_verification import fetch_daily_history

ROOT = Path(__file__).resolve().parent
RESULT_DIR = ROOT / "results"
TARGET_MODEL_VERSION = "observed_resistance_v2"
OUTCOME_MODEL_VERSION = "fills_v2"
SNAPSHOT_LOG = RESULT_DIR / f"signal_snapshots_{TARGET_MODEL_VERSION}.jsonl"
OUTCOME_LOG = RESULT_DIR / f"signal_outcomes_{TARGET_MODEL_VERSION}.jsonl"
OUTCOME_LATEST = RESULT_DIR / f"signal_outcomes_{TARGET_MODEL_VERSION}_latest.json"
OUTCOME_RUN_PREFIX = f"signal_outcomes_{TARGET_MODEL_VERSION}_"
FEED_PATH = ROOT / "signals.json"
PLAN_EVENTS = RESULT_DIR / "plan_book_next_open_v1.jsonl"
PLAN_LATEST = RESULT_DIR / "plan_book_next_open_v1_latest.json"
PLAN_OUTCOMES = RESULT_DIR / "plan_outcomes_next_open_v1_latest.json"
NEW_YORK = ZoneInfo("America/New_York")
# A daily bar counts once its session's close is this far in the past.
BAR_SETTLE = timedelta(minutes=30)
# A daily bar is final 30 minutes after the XNYS close (16:00, or 13:00 on early-close days).
BAR_COMPLETE_AT = time(16, 30)
EARLY_CLOSE_BAR_COMPLETE_AT = time(13, 30)


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def session_date(moment: datetime) -> date:
    """America/New_York calendar date of an aware timestamp."""
    return moment.astimezone(NEW_YORK).date()


def completed_bars(bars: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Keep only daily bars whose New York session had finished by `now`."""
    now_ny = now.astimezone(NEW_YORK)
    today = now_ny.date()
    complete_at = EARLY_CLOSE_BAR_COMPLETE_AT if today.isoformat() in XNYS_EARLY_CLOSES else BAR_COMPLETE_AT
    today_complete = now_ny.time() >= complete_at
    return [
        bar for bar in bars
        if (bar_day := date.fromisoformat(bar["date"])) < today or (bar_day == today and today_complete)
    ]


def plan_entry_type(snapshot: dict[str, Any]) -> str:
    """Mirror universe_scan.calculate_risk_reward: only extended setups enter below price."""
    return "pullback_limit" if "extended" in str(snapshot.get("setup") or "").lower() else "breakout_stop"


def parse_price(value: Any) -> float | None:
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    if value is None:
        return None
    text = str(value).replace(",", "")
    m = re.search(r"\b(\d+(?:\.\d+)?)\b", text)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line_no, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{line_no}: invalid JSONL: {exc}") from exc
    return rows


def fetch_daily_bars(ticker: str, start: date, end: date, timeout: float = 10.0) -> list[dict[str, Any]]:
    # Yahoo period2 is exclusive; include a few extra days for weekends/holidays.
    start_dt = datetime.combine(start - timedelta(days=3), datetime.min.time(), tzinfo=timezone.utc)
    end_dt = datetime.combine(end + timedelta(days=2), datetime.min.time(), tzinfo=timezone.utc)
    sym = urllib.parse.quote(ticker)
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
        f"?period1={int(start_dt.timestamp())}&period2={int(end_dt.timestamp())}&interval=1d"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "SignalDeskPrototype/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        payload = json.loads(res.read().decode("utf-8"))
    result = (payload.get("chart", {}).get("result") or [None])[0]
    if not result:
        raise ValueError("no chart result")
    timestamps = result.get("timestamp") or []
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    rows = []
    for ts, o, h, l, c, v in zip(
        timestamps,
        quote.get("open", []),
        quote.get("high", []),
        quote.get("low", []),
        quote.get("close", []),
        quote.get("volume", []),
    ):
        if all(isinstance(x, (int, float)) for x in [o, h, l, c]):
            d = datetime.fromtimestamp(int(ts), tz=NEW_YORK).date()
            rows.append({"date": d.isoformat(), "open": float(o), "high": float(h), "low": float(l), "close": float(c), "volume": int(v or 0)})
    return [r for r in rows if start <= date.fromisoformat(r["date"]) <= end]


def bars_by_date(bars: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    return {r["date"]: r for r in bars or []}


def horizon_days(snapshot: dict[str, Any]) -> int:
    lists = set(snapshot.get("lists") or [])
    if "day" in lists and "swing" not in lists:
        return 1
    if "swing" in lists:
        return 3
    # Trap warnings are evaluated over a short window too: did avoiding it prevent pain, or did it repair?
    return 3


def outcome_from_bars(
    snapshot: dict[str, Any],
    bars: list[dict[str, Any]],
    now: datetime,
    spy_bars: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    generated = parse_dt(snapshot.get("generated_at")) or parse_dt(snapshot.get("captured_at"))
    ticker = snapshot.get("ticker")
    entry = parse_price(snapshot.get("entry") or snapshot.get("rec_line"))
    stop = parse_price(snapshot.get("stop"))
    target1 = parse_price(snapshot.get("target1"))
    target2 = parse_price(snapshot.get("target2"))
    hdays = horizon_days(snapshot)
    entry_type = plan_entry_type(snapshot)
    base = {
        "snapshot_id": snapshot.get("snapshot_id"),
        "ticker": ticker,
        "generated_at": snapshot.get("generated_at"),
        "evaluated_at": now.isoformat(),
        "feed_version": snapshot.get("feed_version"),
        "target_model_version": snapshot.get("target_model_version"),
        "outcome_model_version": OUTCOME_MODEL_VERSION,
        "entry_type": entry_type,
        "horizon_days": hdays,
        "lists": snapshot.get("lists", []),
        "rank": snapshot.get("rank", {}),
        "rec_line": snapshot.get("rec_line"),
        "entry": entry,
        "stop": stop,
        "target1": target1,
        "target2": target2,
        "target1_source": snapshot.get("target1_source"),
        "target2_source": snapshot.get("target2_source"),
        "observed_resistance_levels": snapshot.get("observed_resistance_levels"),
        "r_to_target1": snapshot.get("r_to_target1"),
        "intraday_status": snapshot.get("intraday_status"),
        "event_severity": snapshot.get("event_severity"),
        "event_label": snapshot.get("event_label"),
        "market_regime": snapshot.get("market_regime"),
        "rr_quality": snapshot.get("rr_quality"),
    }
    if not generated:
        return {**base, "outcome_label": "invalid_snapshot_time", "error": "generated_at/captured_at is invalid"}
    target_valid, target_reason, computed_r = validate_observed_target(snapshot)
    if not target_valid:
        return {**base, "outcome_label": "invalid_levels", "error": target_reason, "computed_r_to_target1": computed_r}

    signal_day = session_date(generated)
    # Do not score the live/current session as if complete.
    if session_date(now) <= signal_day:
        return {**base, "outcome_label": "open_pending", "bars_evaluated": 0, "reason": "same-day signal; wait for a completed daily bar"}

    future_bars = [r for r in completed_bars(bars, now) if date.fromisoformat(r["date"]) > signal_day]
    window = future_bars[:hdays]
    if len(window) < hdays:
        return {**base, "outcome_label": "open_pending", "bars_evaluated": len(window), "reason": f"needs {hdays} completed bars"}

    first_open = window[0]["open"]
    last_close = window[-1]["close"]
    max_high = max(r["high"] for r in window)
    min_low = min(r["low"] for r in window)

    triggered_index = None
    fill_price = None
    for bar_index, r in enumerate(window):
        if entry_type == "pullback_limit" and r["low"] <= entry:
            triggered_index, fill_price = bar_index, min(r["open"], entry)
            break
        if entry_type == "breakout_stop" and r["high"] >= entry:
            triggered_index, fill_price = bar_index, max(r["open"], entry)
            break

    hit_entry = triggered_index is not None
    hit_stop = False
    hit_target1 = False
    hit_target2 = False
    ambiguous = False
    resolved_index = None
    exit_index = None
    exit_price = None

    if not hit_entry:
        label = "never_triggered"
    elif entry_type == "pullback_limit" and fill_price <= stop:
        # The bar gapped through entry and stop: a buy below its own stop is not a valid trade.
        label = "gap_below_stop_no_trade"
    else:
        label = "time_exit"
        fill_bar_open = window[triggered_index]["open"]
        filled_at_open = fill_bar_open >= entry if entry_type == "breakout_stop" else fill_bar_open <= entry
        for bar_index in range(triggered_index, len(window)):
            r = window[bar_index]
            on_trigger_bar = bar_index == triggered_index
            stop_touch = r["low"] <= stop
            t1_touch = r["high"] >= target1
            t2_touch = bool(target2 is not None and r["high"] >= target2)
            if on_trigger_bar and not filled_at_open:
                # An intrabar fill only orders touches beyond it. A breakout rose through entry, so a
                # target came after the fill but a stop may have come before; a pullback fell through
                # entry, so a stop came after but a target may have come before.
                unordered = stop_touch if entry_type == "breakout_stop" else (t1_touch or t2_touch)
            else:
                # Later bars, and a fill at the open (which precedes the rest of its bar): daily bars
                # still cannot order a stop and a target touched on the same bar.
                unordered = stop_touch and (t1_touch or t2_touch)
            if unordered:
                label = "ambiguous_same_day_touch"
                ambiguous = True
                hit_stop = stop_touch
                hit_target1 = t1_touch
                hit_target2 = t2_touch
                resolved_index = bar_index
                break
            # Later bars can gap through a level, so they exit at the worse open for a stop and the
            # better open for a target. On the fill bar a fill already beyond a target exits at the fill.
            if stop_touch:
                label = "stopped_out"
                hit_stop = True
                exit_price = stop if on_trigger_bar else min(r["open"], stop)
            elif t2_touch:
                label = "target2_hit"
                hit_target2 = True
                hit_target1 = True
                exit_price = max(fill_price if on_trigger_bar else r["open"], target2)
            elif t1_touch:
                label = "target1_hit"
                hit_target1 = True
                exit_price = max(fill_price if on_trigger_bar else r["open"], target1)
            else:
                continue
            resolved_index = exit_index = bar_index
            break
        if label == "time_exit":
            exit_index = len(window) - 1
            exit_price = last_close

    # R is in planned-risk units (entry - stop): position size is set from the plan, not the fill.
    realized_r = round((exit_price - fill_price) / (entry - stop), 3) if exit_price is not None else None
    next_close = future_bars[0]["close"] if future_bars else None
    triggered_date = window[triggered_index]["date"] if triggered_index is not None else None
    exit_date = window[exit_index]["date"] if exit_index is not None else None
    window_start = window[0]["date"]
    window_end = window[-1]["date"]

    # SPY benchmark: compare the ticker's own window/trade return with SPY over the identical
    # sessions. A session SPY does not have (a fetch failure, or a gap in its own history) leaves
    # the SPY-derived field null; it is never interpolated from a neighboring session.
    spy_by_date = bars_by_date(spy_bars)
    window_return_pct = round((last_close - first_open) / first_open * 100, 3) if first_open else None
    spy_window_open = (spy_by_date.get(window_start) or {}).get("open")
    spy_window_close = (spy_by_date.get(window_end) or {}).get("close")
    spy_window_return_pct = (
        round((spy_window_close - spy_window_open) / spy_window_open * 100, 3)
        if spy_window_open and spy_window_close is not None
        else None
    )

    has_trade = fill_price is not None and exit_price is not None
    trade_return_pct = round((exit_price - fill_price) / fill_price * 100, 3) if has_trade and fill_price else None
    spy_trade_open = (spy_by_date.get(triggered_date) or {}).get("open") if has_trade else None
    spy_trade_close = (spy_by_date.get(exit_date) or {}).get("close") if has_trade else None
    spy_trade_return_pct = (
        round((spy_trade_close - spy_trade_open) / spy_trade_open * 100, 3)
        if has_trade and spy_trade_open and spy_trade_close is not None
        else None
    )
    excess_return_pct = (
        round(trade_return_pct - spy_trade_return_pct, 3)
        if trade_return_pct is not None and spy_trade_return_pct is not None
        else None
    )

    return {
        **base,
        "outcome_label": label,
        "bars_evaluated": len(window),
        "window_start": window_start,
        "window_end": window_end,
        "triggered_date": triggered_date,
        "resolved_date": window[resolved_index]["date"] if resolved_index is not None else None,
        "bars_to_trigger": triggered_index,
        "bars_trigger_to_resolution": (
            resolved_index - triggered_index
            if resolved_index is not None and triggered_index is not None
            else None
        ),
        "fill_price": round(fill_price, 4) if fill_price is not None else None,
        "exit_price": round(exit_price, 4) if exit_price is not None else None,
        "exit_date": exit_date,
        "realized_r": realized_r,
        "window_return_pct": window_return_pct,
        "spy_window_return_pct": spy_window_return_pct,
        "trade_return_pct": trade_return_pct,
        "spy_trade_return_pct": spy_trade_return_pct,
        "excess_return_pct": excess_return_pct,
        "hit_entry": hit_entry,
        "hit_stop": hit_stop,
        "hit_target1": hit_target1,
        "hit_target2": hit_target2,
        "ambiguous": ambiguous,
        "next_day_return_pct": round((next_close - first_open) / first_open * 100, 2) if next_close and first_open else None,
        "horizon_return_pct": round((last_close - first_open) / first_open * 100, 2) if first_open else None,
        "max_favorable_move_pct": round((max_high - entry) / entry * 100, 2) if entry else None,
        "max_adverse_move_pct": round((min_low - entry) / entry * 100, 2) if entry else None,
    }


SPY_DERIVED_FIELDS = ("spy_window_return_pct", "spy_trade_return_pct", "excess_return_pct")
# A previous outcome's SPY-derived fields describe the same benchmark only when it was scored over
# these identical sessions.
BENCHMARK_SESSION_KEYS = ("window_start", "window_end", "triggered_date", "exit_date")


def outcome_signature(record: dict[str, Any]) -> dict[str, Any]:
    # Benchmark fields are deliberately absent: a SPY fetch failure or recovery must never create
    # ledger rows by itself. window_return_pct and trade_return_pct are left out too: trade returns
    # follow from fill_price/exit_price (already here) and a window return's inputs are not
    # signature fields, so neither may add a row trigger of its own.
    keys = [
        "outcome_model_version", "outcome_label", "bars_evaluated", "window_end", "triggered_date",
        "resolved_date", "bars_to_trigger", "bars_trigger_to_resolution", "hit_entry", "hit_stop",
        "hit_target1", "hit_target2", "horizon_return_pct", "fill_price", "exit_price", "exit_date",
        "realized_r",
    ]
    return {k: record.get(k) for k in keys}


def carry_forward_benchmark(outcome: dict[str, Any], previous: list[dict[str, Any] | None]) -> dict[str, Any]:
    """Keep known SPY-derived fields through a SPY fetch failure.

    Uses the first previous outcome for the same snapshot that was scored over identical window and
    trade sessions and has benchmark values. SPY's return over fixed past sessions does not change,
    so this reports a measured value rather than inventing one. Without such a match the fields stay
    null. The excess return is recomputed from this run's trade return.
    """
    if outcome.get("window_start") is None or outcome.get("window_end") is None:
        return outcome
    for prior in previous:
        if not isinstance(prior, dict) or prior.get("snapshot_id") != outcome.get("snapshot_id"):
            continue
        if any(prior.get(key) != outcome.get(key) for key in BENCHMARK_SESSION_KEYS):
            continue
        if all(prior.get(key) is None for key in SPY_DERIVED_FIELDS):
            continue
        spy_window = prior.get("spy_window_return_pct")
        spy_trade = prior.get("spy_trade_return_pct")
        trade_return = outcome.get("trade_return_pct")
        return {
            **outcome,
            "spy_window_return_pct": spy_window,
            "spy_trade_return_pct": spy_trade,
            "excess_return_pct": (
                round(trade_return - spy_trade, 3) if trade_return is not None and spy_trade is not None else None
            ),
            "benchmark_carried_forward": True,
        }
    return outcome


def load_previous_latest(path: Path) -> dict[str, dict[str, Any]]:
    """Outcomes from the previous latest payload, by snapshot id; empty when unreadable."""
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("target_model_version") != TARGET_MODEL_VERSION:
        return {}
    rows = payload.get("outcomes")
    if not isinstance(rows, list):
        return {}
    return {str(row["snapshot_id"]): row for row in rows if isinstance(row, dict) and row.get("snapshot_id")}


def summarize(outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    labels = Counter(o.get("outcome_label") for o in outcomes)
    by_list: dict[str, Counter] = defaultdict(Counter)
    for o in outcomes:
        for kind in o.get("lists") or ["unlisted"]:
            by_list[kind][o.get("outcome_label")] += 1
    return {
        "count": len(outcomes),
        "labels": dict(labels),
        "by_list": {k: dict(v) for k, v in sorted(by_list.items())},
    }


def write_json_atomic(path: Path, payload: Any) -> None:
    """Write JSON so a reader never sees a partial file: serialize first (so a payload that
    can't be encoded never touches disk), then write-fsync-replace in the same directory."""
    text = json.dumps(payload, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def verified_bars(ticker: str, start: date, end: date, now: datetime, fetch=fetch_daily_history) -> dict[str, dict[str, Any]]:
    """Verified daily bars, keyed by session date, dropping any session that hasn't
    completed yet: a plan only advances on bars from sessions whose close (plus a
    30-minute settle) has already passed `now`."""
    history = fetch(ticker, start, end, asset_class="etf" if ticker == "SPY" else "stocks")
    bars = history.get("bars") if isinstance(history, dict) else None
    if not isinstance(bars, list):
        raise ValueError("verified daily history unavailable")
    result: dict[str, dict[str, Any]] = {}
    for bar in bars:
        if not (
            isinstance(bar, dict)
            and isinstance(bar.get("session_date"), str)
            and all(isinstance(bar.get(key), (int, float)) and not isinstance(bar.get(key), bool) for key in ("open", "high", "low", "close"))
        ):
            continue
        session = nop.parse_day(bar["session_date"])
        if session is None:
            continue
        if nop.session_close_utc(session) + BAR_SETTLE > now:
            continue
        result[bar["session_date"]] = bar
    return result


def update_plan_book(
    feed_path: Path,
    events_path: Path,
    latest_path: Path,
    outcomes_path: Path,
    now: datetime,
    *,
    fetch=fetch_daily_history,
    write: bool = True,
) -> dict[str, Any]:
    """Advance running plans from verified bars, commit this feed's proposals, then score finished plans.
    Advancing first lets a plan that ended at today's close free its stock for tonight's plan."""
    at = now.isoformat()
    today = session_date(now)
    errors: dict[str, str] = {}
    if nop.has_torn_tail(events_path):
        errors["plan_events"] = "incomplete last line ignored"
    events = nop.read_events(events_path)
    state = nop.apply_events({}, events)
    new_events: list[dict[str, Any]] = []

    def bars_for(ticker: str, start: date) -> dict[str, dict[str, Any]] | None:
        try:
            return verified_bars(ticker, start, today, now, fetch)
        except Exception as exc:  # noqa: BLE001
            errors[ticker] = f"{type(exc).__name__}: {exc}"[:200]
            return None

    active = sorted((p for p in state.values() if p["status"] in nop.ACTIVE_STATUSES), key=lambda p: p["plan_id"])
    # A plan moves only on a verified bar from its buy day on, and a bar counts only once its session has
    # settled, so there is nothing to ask Nasdaq before then. Asking for a range that starts on a future buy
    # day is refused, which logged a "request failed" error for every pending plan.
    due = [p for p in active if nop.session_close_utc(date.fromisoformat(p["buy_day"])) + BAR_SETTLE <= now]

    def fetch_start(record: dict[str, Any]) -> date:
        # The signal session's bar is already posted, so the range isn't empty before tonight's bar posts.
        # An unreadable signal session, or one after the buy day, falls back to the buy day.
        buy_day = date.fromisoformat(record["buy_day"])
        signal = nop.parse_day(record.get("signal_session"))
        return min(signal, buy_day) if signal else buy_day

    if due:
        start = min(fetch_start(p) for p in due)
        cache: dict[str, dict[str, dict[str, Any]] | None] = {}
        for plan in due:
            if plan["ticker"] not in cache:
                cache[plan["ticker"]] = bars_for(plan["ticker"], start)
            bars = cache[plan["ticker"]]
            if bars is None:
                continue
            step = nop.advance_plan(state[plan["plan_id"]], bars, at)
            new_events.extend(step)
            state = nop.apply_events(state, step)

    feed = json.loads(feed_path.read_text()) if feed_path.exists() else {}
    candidate_proposals = [
        record["next_open_plan_proposal"]
        for record in (feed.get("data") or {}).values()
        if isinstance(record, dict) and isinstance(record.get("next_open_plan_proposal"), dict)
    ]
    proposals: list[dict[str, Any]] = []
    for proposal in candidate_proposals:
        buy_day = nop.parse_day(proposal.get("buy_day"))
        if buy_day is not None and now >= nop.session_open_utc(buy_day):
            errors[str(proposal.get("ticker"))] = "Buy day already open; plan not made"
            continue
        proposals.append(proposal)
    made, limit_blocked = nop.commit_proposals(state, proposals, at)
    new_events.extend(made)
    state = nop.apply_events(state, made)

    previous: dict[str, dict[str, Any]] = {}
    if outcomes_path.exists():
        previous_payload: Any = None
        try:
            previous_payload = json.loads(outcomes_path.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            previous_payload = None
        if isinstance(previous_payload, dict) and isinstance(previous_payload.get("outcomes"), list):
            previous = {
                row["plan_id"]: row
                for row in previous_payload["outcomes"]
                if isinstance(row, dict) and row.get("plan_id")
            }
        else:
            # Derived data, not the source of truth: rescore every finished plan from events
            # and bars rather than fail the run over a damaged outcomes file.
            errors["outcomes_file"] = f"{outcomes_path}: unreadable, rescored from events"[:200]
    finished = sorted((p for p in state.values() if p["status"] in nop.FINISHED_STATUSES), key=lambda p: p["plan_id"])
    rescore = {p["plan_id"] for p in finished if (previous.get(p["plan_id"]) or {}).get("spy_return_pct") is None}
    spy: dict[str, dict[str, Any]] = {}
    if rescore:
        spy = bars_for("SPY", min(date.fromisoformat(state[pid]["fill_session"]) for pid in rescore)) or {}
    outcomes = [nop.score_plan(p, spy) if p["plan_id"] in rescore else previous[p["plan_id"]] for p in finished]

    if write:
        nop.append_events(events_path, new_events)
        write_json_atomic(latest_path, {
            "generated_at": at,
            "rule_version": nop.RULE_VERSION,
            "book_started_at": nop.book_started_at(events + new_events),
            "plans": state,
            "limit_blocked": limit_blocked,
            "errors": errors,
        })
        write_json_atomic(outcomes_path, {
            "generated_at": at,
            "outcome_model_version": nop.RULE_VERSION,
            "outcomes": outcomes,
        })
    return {
        "made": len(made),
        "made_plan_ids": [event["plan"]["plan_id"] for event in made],
        "status_events": len(new_events) - len(made),
        "limit_blocked": limit_blocked,
        "errors": errors,
        "active": sum(1 for p in state.values() if p["status"] in nop.ACTIVE_STATUSES),
        "finished": len(outcomes),
    }


def _plan_book_warning(summary: dict[str, Any]) -> str | None:
    """The one-line stderr warning for a plan-book step that raised or recorded errors, or
    None when there's nothing to report. Never raises: this must not be able to crash run()."""
    error = summary.get("error")
    if error:
        return f"WARNING: next-open plan book: 1 error(s): {str(error)[:200]}"
    plan_errors = summary.get("errors")
    if isinstance(plan_errors, dict) and plan_errors:
        first = next(iter(plan_errors.values()))
        return f"WARNING: next-open plan book: {len(plan_errors)} error(s): {str(first)[:200]}"
    return None


def is_watch_snapshot(row: dict[str, Any]) -> bool:
    """True for a snapshot of a Watch-lane record. The locked runner snapshots every feed record
    (its `lists` field copies the feed's `list`), but Watch names are never offered as plans, so
    they are neither fetched nor scored: otherwise every name the nightly Watch scan ever surfaced
    would cost one Yahoo chart call on every refresh, forever."""
    lists = row.get("lists")
    if isinstance(lists, str):
        lists = [lists]
    return isinstance(lists, list) and any(str(item).strip().lower() == "watch" for item in lists)


def run(args: argparse.Namespace) -> int:
    now = parse_dt(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        raise SystemExit("--now must be ISO datetime")

    def run_plan_book() -> dict[str, Any]:
        if getattr(args, "feed", None) is None:
            return {"skipped": "plan-book paths not configured"}
        try:
            return update_plan_book(
                args.feed, args.plan_events, args.plan_latest, args.plan_outcomes, now,
                write=not getattr(args, "dry_run", False),
            )
        except Exception as exc:  # noqa: BLE001
            return {"error": f"{type(exc).__name__}: {exc}"[:300]}

    plan_summary: dict[str, Any] = {}
    try:
        snapshots = [
            row for row in load_jsonl(args.snapshots)
            if row.get("target_model_version") == TARGET_MODEL_VERSION and validate_observed_target(row)[0]
            and not is_watch_snapshot(row)
        ]
        existing_rows = [
            row for row in load_jsonl(args.outcomes)
            if row.get("target_model_version") == TARGET_MODEL_VERSION and validate_observed_target(row)[0]
        ]
        latest_by_id: dict[str, dict[str, Any]] = {}
        for row in existing_rows:
            sid = row.get("snapshot_id")
            if sid:
                latest_by_id[sid] = row

        selected = snapshots[-args.limit :] if args.limit else snapshots
        by_ticker: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for snap in selected:
            if snap.get("snapshot_id"):
                by_ticker[str(snap.get("ticker"))].append(snap)

        end = session_date(now)
        all_valid_dates: list[date] = [
            session_date(d)
            for snaps in by_ticker.values()
            for s in snaps
            if (d := parse_dt(s.get("generated_at")) or parse_dt(s.get("captured_at")))
        ]
        # SPY is fetched once, over the same span the run's tickers need, so every outcome in this
        # run can be compared against the identical benchmark sessions. A fetch failure never fails
        # the run: it just leaves every SPY-derived field null for this run.
        benchmark_error: str | None = None
        spy_bars: list[dict[str, Any]] = []
        if all_valid_dates:
            try:
                spy_bars = fetch_daily_bars("SPY", min(all_valid_dates), end)
            except Exception as exc:  # noqa: BLE001
                benchmark_error = str(exc)
                spy_bars = []

        bar_cache: dict[str, list[dict[str, Any]]] = {}
        errors: dict[str, str] = {}
        evaluated: list[dict[str, Any]] = []
        for ticker, snaps in sorted(by_ticker.items()):
            dates = [parse_dt(s.get("generated_at")) or parse_dt(s.get("captured_at")) for s in snaps]
            valid_dates = [session_date(d) for d in dates if d]
            if not valid_dates:
                for s in snaps:
                    evaluated.append(outcome_from_bars(s, [], now, spy_bars=spy_bars))
                continue
            start = min(valid_dates)
            try:
                bar_cache[ticker] = fetch_daily_bars(ticker, start, end)
            except Exception as exc:  # noqa: BLE001
                errors[ticker] = str(exc)
                bar_cache[ticker] = []
            for snap in snaps:
                evaluated.append(outcome_from_bars(snap, bar_cache[ticker], now, spy_bars=spy_bars))

        if benchmark_error is not None:
            # Without SPY this run, keep the benchmark already measured for the same sessions (the
            # previous latest payload first, then the ledger's last row); otherwise the fields stay null.
            previous_latest = load_previous_latest(args.latest)
            evaluated = [
                carry_forward_benchmark(out, [previous_latest.get(str(out.get("snapshot_id"))), latest_by_id.get(out.get("snapshot_id"))])
                for out in evaluated
            ]

        changed: list[dict[str, Any]] = []
        for out in evaluated:
            sid = out.get("snapshot_id")
            prev = latest_by_id.get(sid)
            if prev is None or outcome_signature(prev) != outcome_signature(out):
                changed.append(out)
            if sid:
                latest_by_id[sid] = out

        args.results_dir.mkdir(parents=True, exist_ok=True)
        if changed and not args.dry_run:
            with args.outcomes.open("a") as f:
                for out in changed:
                    f.write(json.dumps(out, sort_keys=True) + "\n")

        latest = [latest_by_id[k] for k in sorted(latest_by_id)]
        run_payload = {
            "generated_at": now.isoformat(),
            "target_model_version": TARGET_MODEL_VERSION,
            "snapshot_count": len(selected),
            "evaluated_count": len(evaluated),
            "changed_count": len(changed),
            "errors": errors,
            "benchmark_error": benchmark_error,
            "summary": summarize(evaluated),
            "outcomes": evaluated,
        }
        latest_payload = {
            "generated_at": now.isoformat(),
            "target_model_version": TARGET_MODEL_VERSION,
            "count": len(latest),
            "errors": errors,
            "benchmark_error": benchmark_error,
            "summary": summarize(latest),
            "outcomes": latest,
        }
        if not args.dry_run:
            args.latest.write_text(json.dumps(latest_payload, indent=2) + "\n")
            # No timestamped copy; the append-only outcome log is the history (signaldesk #13).
            run_path = None
        else:
            run_path = None
    finally:
        # Best-effort even if the fills_v2 ledger above raised: an exception from it re-raises
        # automatically once this finally block completes, since nothing here returns or swallows it.
        plan_summary = run_plan_book()
        warning = _plan_book_warning(plan_summary)
        if warning:
            print(warning, file=sys.stderr)

    print(json.dumps({
        "ok": not errors,
        "snapshots_considered": len(selected),
        "evaluated": len(evaluated),
        "changed_appended": len(changed),
        "outcome_log": str(args.outcomes),
        "latest": str(args.latest),
        "run_file": str(run_path) if run_path else None,
        "summary": run_payload["summary"],
        "errors": errors,
        "benchmark_error": benchmark_error,
        "next_open_plans": plan_summary,
    }, indent=2))
    return 0 if not errors else 1


def self_test() -> int:
    now = datetime(2026, 8, 10, tzinfo=timezone.utc)
    base = {
        "snapshot_id": "test:ABC",
        "ticker": "ABC",
        "generated_at": "2026-08-01T15:00:00+00:00",
        "target_model_version": TARGET_MODEL_VERSION,
        "target1_source": "observed_resistance",
        "observed_resistance_levels": ["110"],
        "lists": ["swing"],
        "entry": "100",
        "stop": "95",
        "target1": "110",
        "target2": "120",
        "r_to_target1": 2.0,
    }
    bars = [
        {"date": "2026-08-02", "open": 99, "high": 101, "low": 98, "close": 100},
        {"date": "2026-08-03", "open": 100, "high": 111, "low": 99, "close": 110},
        {"date": "2026-08-04", "open": 110, "high": 112, "low": 109, "close": 111},
    ]
    hit = outcome_from_bars(base, bars, now)
    assert hit["outcome_label"] == "target1_hit"
    assert hit["outcome_model_version"] == OUTCOME_MODEL_VERSION
    assert (hit["fill_price"], hit["exit_price"], hit["realized_r"]) == (100.0, 110.0, 2.0)
    # SPY benchmark: computed from the same three sessions, and null when a needed session is missing.
    spy_bars = [
        {"date": "2026-08-02", "open": 500, "high": 502, "low": 499, "close": 501},
        {"date": "2026-08-03", "open": 501, "high": 503, "low": 500, "close": 502},
        {"date": "2026-08-04", "open": 502, "high": 504, "low": 501, "close": 503},
    ]
    benchmarked = outcome_from_bars(base, bars, now, spy_bars=spy_bars)
    assert benchmarked["window_return_pct"] == 12.121
    assert benchmarked["spy_window_return_pct"] == 0.6
    assert benchmarked["trade_return_pct"] == 10.0
    assert benchmarked["spy_trade_return_pct"] == 0.4
    assert benchmarked["excess_return_pct"] == 9.6
    no_benchmark = outcome_from_bars(base, bars, now, spy_bars=spy_bars[1:])
    assert no_benchmark["window_return_pct"] == 12.121
    assert no_benchmark["spy_window_return_pct"] is None
    assert no_benchmark["spy_trade_return_pct"] is None
    assert no_benchmark["excess_return_pct"] is None
    # Filled at the open, so the later fall through the stop on the same bar is ordered.
    stopped = dict(base, snapshot_id="test:STOP")
    bars2 = [{"date": "2026-08-02", "open": 100, "high": 101, "low": 94, "close": 95}, {"date": "2026-08-03", "open": 95, "high": 96, "low": 93, "close": 94}, {"date": "2026-08-04", "open": 94, "high": 97, "low": 92, "close": 93}]
    stopped_out = outcome_from_bars(stopped, bars2, now)
    assert stopped_out["outcome_label"] == "stopped_out"
    assert stopped_out["realized_r"] == -1.0
    amb = dict(base, snapshot_id="test:AMB")
    bars3 = [{"date": "2026-08-02", "open": 99, "high": 111, "low": 94, "close": 100}, {"date": "2026-08-03", "open": 100, "high": 100, "low": 99, "close": 99}, {"date": "2026-08-04", "open": 99, "high": 100, "low": 98, "close": 99}]
    ambiguous = outcome_from_bars(amb, bars3, now)
    assert ambiguous["outcome_label"] == "ambiguous_same_day_touch"
    assert ambiguous["realized_r"] is None
    # Opened below entry and touched the stop: the low may have come before the fill.
    intrabar_stop = [dict(bars3[0], high=101)] + bars3[1:]
    assert outcome_from_bars(amb, intrabar_stop, now)["outcome_label"] == "ambiguous_same_day_touch"
    nt = dict(base, snapshot_id="test:NT")
    bars4 = [{"date": "2026-08-02", "open": 90, "high": 99, "low": 89, "close": 95}, {"date": "2026-08-03", "open": 95, "high": 99, "low": 93, "close": 98}, {"date": "2026-08-04", "open": 98, "high": 99, "low": 95, "close": 96}]
    assert outcome_from_bars(nt, bars4, now)["outcome_label"] == "never_triggered"
    timed = dict(base, snapshot_id="test:TIME")
    bars5 = [{"date": "2026-08-02", "open": 99, "high": 101, "low": 98, "close": 100}, {"date": "2026-08-03", "open": 100, "high": 103, "low": 99, "close": 102}, {"date": "2026-08-04", "open": 102, "high": 104, "low": 101, "close": 103}]
    time_exit = outcome_from_bars(timed, bars5, now)
    assert (time_exit["outcome_label"], time_exit["exit_price"], time_exit["realized_r"]) == ("time_exit", 103.0, 0.6)
    # A breakout that gaps above Target 1 on its fill bar exits at the fill, not below it.
    gapped = dict(base, snapshot_id="test:GAP", target1="101", observed_resistance_levels=["101"], r_to_target1=0.2)
    bars7 = [{"date": "2026-08-02", "open": 102, "high": 103, "low": 101.5, "close": 102.5}] + bars5[1:]
    gap_hit = outcome_from_bars(gapped, bars7, now)
    assert (gap_hit["outcome_label"], gap_hit["exit_price"], gap_hit["realized_r"]) == ("target1_hit", 102.0, 0.0)
    # An extended pullback resting at 95 never fills on bars that stay above it.
    pullback = dict(base, snapshot_id="test:PULL", setup="Extended momentum", entry="95", stop="90", r_to_target1=3.0)
    assert outcome_from_bars(pullback, bars, now)["outcome_label"] == "never_triggered"
    bars6 = [{"date": "2026-08-02", "open": 89, "high": 96, "low": 88, "close": 95}] + bars5[1:]
    assert outcome_from_bars(pullback, bars6, now)["outcome_label"] == "gap_below_stop_no_trade"
    print(json.dumps({"self_test": "passed"}, indent=2))
    return 0


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Update Signal Desk outcome ledger")
    ap.add_argument("--results-dir", type=Path, default=RESULT_DIR)
    ap.add_argument("--snapshots", type=Path, default=SNAPSHOT_LOG)
    ap.add_argument("--outcomes", type=Path, default=OUTCOME_LOG)
    ap.add_argument("--latest", type=Path, default=OUTCOME_LATEST)
    ap.add_argument("--feed", type=Path, default=FEED_PATH)
    ap.add_argument("--plan-events", type=Path, default=PLAN_EVENTS)
    ap.add_argument("--plan-latest", type=Path, default=PLAN_LATEST)
    ap.add_argument("--plan-outcomes", type=Path, default=PLAN_OUTCOMES)
    ap.add_argument("--limit", type=int, default=0, help="Only evaluate last N snapshots; 0 = all")
    ap.add_argument("--now", help="Override current UTC datetime for tests/backfills")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    return ap.parse_args()


if __name__ == "__main__":
    ns = parse_args()
    if ns.self_test:
        raise SystemExit(self_test())
    raise SystemExit(run(ns))
