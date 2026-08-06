#!/usr/bin/env python3
"""Update Signal Desk outcome ledger from saved signal snapshots.

Reads the active target-model-versioned snapshot ledger and writes matching:
  - append-only changed/new outcomes
  - latest outcome per snapshot_id

This is intentionally conservative. Daily bars cannot prove intraday order when
entry/stop/target are all touched in the same candle, so those cases are marked
ambiguous instead of wins.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta, date
from pathlib import Path
from typing import Any

from target_integrity import validate_observed_target

ROOT = Path(__file__).resolve().parent
RESULT_DIR = ROOT / "results"
TARGET_MODEL_VERSION = "observed_resistance_v2"
SNAPSHOT_LOG = RESULT_DIR / f"signal_snapshots_{TARGET_MODEL_VERSION}.jsonl"
OUTCOME_LOG = RESULT_DIR / f"signal_outcomes_{TARGET_MODEL_VERSION}.jsonl"
OUTCOME_LATEST = RESULT_DIR / f"signal_outcomes_{TARGET_MODEL_VERSION}_latest.json"
OUTCOME_RUN_PREFIX = f"signal_outcomes_{TARGET_MODEL_VERSION}_"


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
            d = datetime.fromtimestamp(int(ts), tz=timezone.utc).date()
            rows.append({"date": d.isoformat(), "open": float(o), "high": float(h), "low": float(l), "close": float(c), "volume": int(v or 0)})
    return [r for r in rows if start <= date.fromisoformat(r["date"]) <= end]


def horizon_days(snapshot: dict[str, Any]) -> int:
    lists = set(snapshot.get("lists") or [])
    if "day" in lists and "swing" not in lists:
        return 1
    if "swing" in lists:
        return 3
    # Trap warnings are evaluated over a short window too: did avoiding it prevent pain, or did it repair?
    return 3


def outcome_from_bars(snapshot: dict[str, Any], bars: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    generated = parse_dt(snapshot.get("generated_at")) or parse_dt(snapshot.get("captured_at"))
    ticker = snapshot.get("ticker")
    entry = parse_price(snapshot.get("entry") or snapshot.get("rec_line"))
    stop = parse_price(snapshot.get("stop"))
    target1 = parse_price(snapshot.get("target1"))
    target2 = parse_price(snapshot.get("target2"))
    hdays = horizon_days(snapshot)
    base = {
        "snapshot_id": snapshot.get("snapshot_id"),
        "ticker": ticker,
        "generated_at": snapshot.get("generated_at"),
        "evaluated_at": now.isoformat(),
        "feed_version": snapshot.get("feed_version"),
        "target_model_version": snapshot.get("target_model_version"),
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

    signal_day = generated.date()
    # Do not score the live/current session as if complete.
    if now.date() <= signal_day:
        return {**base, "outcome_label": "open_pending", "bars_evaluated": 0, "reason": "same-day signal; wait for a completed daily bar"}

    future_bars = [r for r in bars if date.fromisoformat(r["date"]) > signal_day]
    window = future_bars[:hdays]
    if len(window) < hdays:
        return {**base, "outcome_label": "open_pending", "bars_evaluated": len(window), "reason": f"needs {hdays} completed bars"}

    first_open = window[0]["open"]
    last_close = window[-1]["close"]
    max_high = max(r["high"] for r in window)
    min_low = min(r["low"] for r in window)
    hit_entry = any(r["high"] >= entry for r in window)
    hit_stop = False
    hit_target1 = False
    hit_target2 = False
    ambiguous = False
    triggered_date = None
    triggered_index = None
    resolved_date = None
    resolved_index = None

    if hit_entry:
        triggered = False
        for bar_index, r in enumerate(window):
            touched_entry = r["high"] >= entry
            if not triggered and touched_entry:
                triggered = True
                triggered_date = r["date"]
                triggered_index = bar_index
            if not triggered:
                continue
            stop_touch = r["low"] <= stop
            t1_touch = r["high"] >= target1
            t2_touch = bool(target2 is not None and r["high"] >= target2)
            if stop_touch and (t1_touch or t2_touch):
                ambiguous = True
                hit_stop = stop_touch
                hit_target1 = t1_touch
                hit_target2 = t2_touch
                resolved_date = r["date"]
                resolved_index = bar_index
                break
            if t2_touch:
                hit_target2 = True
                hit_target1 = True
                resolved_date = r["date"]
                resolved_index = bar_index
                break
            if t1_touch:
                hit_target1 = True
                resolved_date = r["date"]
                resolved_index = bar_index
                break
            if stop_touch:
                hit_stop = True
                resolved_date = r["date"]
                resolved_index = bar_index
                break

    if ambiguous:
        label = "ambiguous_same_day_touch"
    elif not hit_entry:
        label = "never_triggered"
    elif hit_target2:
        label = "target2_hit"
    elif hit_target1:
        label = "target1_hit"
    elif hit_stop:
        label = "stopped_out"
    else:
        label = "triggered_open_window"

    next_close = future_bars[0]["close"] if future_bars else None
    return {
        **base,
        "outcome_label": label,
        "bars_evaluated": len(window),
        "window_start": window[0]["date"],
        "window_end": window[-1]["date"],
        "triggered_date": triggered_date,
        "resolved_date": resolved_date,
        "bars_to_trigger": triggered_index,
        "bars_trigger_to_resolution": (
            resolved_index - triggered_index
            if resolved_index is not None and triggered_index is not None
            else None
        ),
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


def outcome_signature(record: dict[str, Any]) -> dict[str, Any]:
    keys = ["outcome_label", "bars_evaluated", "window_end", "triggered_date", "resolved_date", "bars_to_trigger", "bars_trigger_to_resolution", "hit_entry", "hit_stop", "hit_target1", "hit_target2", "horizon_return_pct"]
    return {k: record.get(k) for k in keys}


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


def run(args: argparse.Namespace) -> int:
    now = parse_dt(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        raise SystemExit("--now must be ISO datetime")
    snapshots = [
        row for row in load_jsonl(args.snapshots)
        if row.get("target_model_version") == TARGET_MODEL_VERSION and validate_observed_target(row)[0]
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

    bar_cache: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}
    evaluated: list[dict[str, Any]] = []
    for ticker, snaps in sorted(by_ticker.items()):
        dates = [parse_dt(s.get("generated_at")) or parse_dt(s.get("captured_at")) for s in snaps]
        valid_dates = [d.date() for d in dates if d]
        if not valid_dates:
            for s in snaps:
                evaluated.append(outcome_from_bars(s, [], now))
            continue
        start = min(valid_dates)
        end = now.date()
        try:
            bar_cache[ticker] = fetch_daily_bars(ticker, start, end)
        except Exception as exc:  # noqa: BLE001
            errors[ticker] = str(exc)
            bar_cache[ticker] = []
        for snap in snaps:
            evaluated.append(outcome_from_bars(snap, bar_cache[ticker], now))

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
        "summary": summarize(evaluated),
        "outcomes": evaluated,
    }
    latest_payload = {
        "generated_at": now.isoformat(),
        "target_model_version": TARGET_MODEL_VERSION,
        "count": len(latest),
        "errors": errors,
        "summary": summarize(latest),
        "outcomes": latest,
    }
    if not args.dry_run:
        args.latest.write_text(json.dumps(latest_payload, indent=2) + "\n")
        run_path = args.results_dir / f"{OUTCOME_RUN_PREFIX}{now.strftime('%Y%m%dT%H%M%SZ')}.json"
        run_path.write_text(json.dumps(run_payload, indent=2) + "\n")
    else:
        run_path = None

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
    assert outcome_from_bars(base, bars, now)["outcome_label"] == "target1_hit"
    stopped = dict(base, snapshot_id="test:STOP")
    bars2 = [{"date": "2026-08-02", "open": 99, "high": 101, "low": 94, "close": 95}, {"date": "2026-08-03", "open": 95, "high": 96, "low": 93, "close": 94}, {"date": "2026-08-04", "open": 94, "high": 97, "low": 92, "close": 93}]
    assert outcome_from_bars(stopped, bars2, now)["outcome_label"] == "stopped_out"
    amb = dict(base, snapshot_id="test:AMB")
    bars3 = [{"date": "2026-08-02", "open": 99, "high": 111, "low": 94, "close": 100}, {"date": "2026-08-03", "open": 100, "high": 100, "low": 99, "close": 99}, {"date": "2026-08-04", "open": 99, "high": 100, "low": 98, "close": 99}]
    assert outcome_from_bars(amb, bars3, now)["outcome_label"] == "ambiguous_same_day_touch"
    nt = dict(base, snapshot_id="test:NT")
    bars4 = [{"date": "2026-08-02", "open": 90, "high": 99, "low": 89, "close": 95}, {"date": "2026-08-03", "open": 95, "high": 99, "low": 93, "close": 98}, {"date": "2026-08-04", "open": 98, "high": 99, "low": 95, "close": 96}]
    assert outcome_from_bars(nt, bars4, now)["outcome_label"] == "never_triggered"
    print(json.dumps({"self_test": "passed"}, indent=2))
    return 0


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Update Signal Desk outcome ledger")
    ap.add_argument("--results-dir", type=Path, default=RESULT_DIR)
    ap.add_argument("--snapshots", type=Path, default=SNAPSHOT_LOG)
    ap.add_argument("--outcomes", type=Path, default=OUTCOME_LOG)
    ap.add_argument("--latest", type=Path, default=OUTCOME_LATEST)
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
