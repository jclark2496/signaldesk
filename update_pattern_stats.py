#!/usr/bin/env python3
"""Build local Pattern History stats for Signal Desk.

Reads latest deduped outcomes plus original snapshots, then writes:
  - results/pattern_stats.json
  - results/pattern_stats_<timestamp>.json

This does not fabricate win rates. Buckets with no completed outcomes are marked
`pending_only` with explicit sample counts.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from typing import Any

ROOT = Path(__file__).resolve().parent
RESULT_DIR = ROOT / "results"
TARGET_MODEL_VERSION = "observed_resistance_v2"
SNAPSHOT_LOG = RESULT_DIR / f"signal_snapshots_{TARGET_MODEL_VERSION}.jsonl"
OUTCOME_LATEST = RESULT_DIR / f"signal_outcomes_{TARGET_MODEL_VERSION}_latest.json"
PATTERN_STATS = RESULT_DIR / "pattern_stats.json"

SUCCESS_LABELS = {"target1_hit", "target2_hit"}
FAIL_LABELS = {"stopped_out"}
PENDING_LABELS = {"open_pending", "triggered_open_window"}
AMBIG_LABELS = {"ambiguous_same_day_touch"}
COMPLETED_LABELS = SUCCESS_LABELS | FAIL_LABELS | {"never_triggered"} | AMBIG_LABELS
DIRECTIONAL_MIN_COMPLETED = 20
DIRECTIONAL_MIN_R = 20
CALIBRATED_MIN_COMPLETED = 50
CALIBRATED_MIN_R = 30
CALIBRATED_MIN_SIGNAL_DATES = 20


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    for line_no, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{line_no}: invalid JSONL: {exc}") from exc
    return rows


def pct(n: int, d: int) -> float | None:
    if d <= 0:
        return None
    return round(n / d * 100, 1)


def avg(values: list[Any]) -> float | None:
    nums = [float(v) for v in values if isinstance(v, (int, float))]
    return round(mean(nums), 2) if nums else None


def realized_r(row: dict[str, Any]) -> float | None:
    label = row.get("outcome_label")
    if label == "stopped_out":
        return -1.0
    field = "r_to_target2" if label == "target2_hit" else "r_to_target1" if label == "target1_hit" else None
    value = row.get(field) if field else None
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    return float(value)


def setup_bucket(text: str | None) -> str:
    if not text:
        return "unknown_setup"
    value = text.strip().lower()
    if "extended" in value:
        return "extended_pullback_wait"
    if "breakout" in value:
        return "breakout_reclaim"
    if "trend" in value:
        return "trend_hold"
    if "no clean" in value or "setup watch" in value:
        return "needs_structure"
    return value.replace(" ", "_")[:60]


def list_bucket(lists: list[str] | None) -> list[str]:
    if not lists:
        return ["unlisted"]
    return sorted(set(lists))


def outcome_join(snapshots: list[dict[str, Any]], latest_outcomes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    snap_by_id = {s.get("snapshot_id"): s for s in snapshots if s.get("snapshot_id")}
    rows = []
    for out in latest_outcomes:
        sid = out.get("snapshot_id")
        snap = snap_by_id.get(sid, {})
        merged = {**snap, **{f"outcome_{k}": v for k, v in out.items()}}
        # Preserve common outcome keys unprefixed for summarizer convenience.
        for k, v in out.items():
            merged[k] = v
        rows.append(merged)
    return rows


def dedupe_signal_observations(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep one observation per ticker and effective evaluation window.

    A refresh can append many snapshots for the same ticker before the same future
    candle closes. Counting each refresh as an independent outcome overstates the
    sample size and can turn one market move into many wins or losses. Prefer the
    latest snapshot for each ticker/window; pending rows without a window use the
    signal date instead.
    """
    selected: dict[tuple[str, str, int], dict[str, Any]] = {}
    for row in rows:
        ticker = str(row.get("ticker") or "").strip().upper()
        generated_at = str(row.get("generated_at") or "")
        signal_date = generated_at[:10] if len(generated_at) >= 10 else str(row.get("snapshot_id") or "unknown")
        effective_date = str(row.get("window_start") or signal_date)
        horizon = int(row.get("horizon_days") or 0)
        key = (ticker, effective_date, horizon)
        current = selected.get(key)
        if current is None or generated_at >= str(current.get("generated_at") or ""):
            selected[key] = row
    return sorted(selected.values(), key=lambda r: (str(r.get("generated_at") or ""), str(r.get("ticker") or "")))


def bucket_summary(name: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    labels = Counter(r.get("outcome_label") for r in rows)
    completed = [r for r in rows if r.get("outcome_label") in COMPLETED_LABELS]
    actionable_completed = [r for r in completed if r.get("outcome_label") != "never_triggered"]
    success = sum(1 for r in completed if r.get("outcome_label") in SUCCESS_LABELS)
    stopped = sum(1 for r in completed if r.get("outcome_label") in FAIL_LABELS)
    never = sum(1 for r in completed if r.get("outcome_label") == "never_triggered")
    ambiguous = sum(1 for r in completed if r.get("outcome_label") in AMBIG_LABELS)
    pending = sum(1 for r in rows if r.get("outcome_label") in PENDING_LABELS)
    r_rows = [(r, realized_r(r)) for r in rows]
    r_rows = [(r, value) for r, value in r_rows if value is not None]
    r_values = [value for _r, value in r_rows]
    avg_r = avg(r_values)
    distinct_signal_dates = len({
        str(row.get("generated_at"))[:10]
        for row in completed
        if len(str(row.get("generated_at") or "")) >= 10
    })
    if len(r_values) < 20:
        r_expectancy_status = "insufficient_sample"
    elif avg_r is not None and avg_r > 0:
        r_expectancy_status = "positive_expectancy"
    elif avg_r is not None and avg_r < 0:
        r_expectancy_status = "negative_expectancy"
    else:
        r_expectancy_status = "flat_expectancy"
    if (
        len(completed) >= CALIBRATED_MIN_COMPLETED
        and len(r_values) >= CALIBRATED_MIN_R
        and distinct_signal_dates >= CALIBRATED_MIN_SIGNAL_DATES
    ):
        evidence_status = "calibrated"
    elif len(completed) >= DIRECTIONAL_MIN_COMPLETED and len(r_values) >= DIRECTIONAL_MIN_R:
        evidence_status = "directional"
    else:
        evidence_status = "collecting"
    status = "enough_sample" if len(completed) >= 20 else "small_sample" if completed else "pending_only"
    return {
        "bucket": name,
        "sample_size": len(rows),
        "completed_sample_size": len(completed),
        "pending_sample_size": pending,
        "status": status,
        "labels": dict(labels),
        "target_hit_rate_pct": pct(success, len(completed)),
        "stopped_rate_pct": pct(stopped, len(completed)),
        "never_triggered_rate_pct": pct(never, len(completed)),
        "ambiguous_rate_pct": pct(ambiguous, len(completed)),
        "r_sample_size": len(r_values),
        "avg_realized_r": avg_r,
        "r_expectancy_status": r_expectancy_status,
        "distinct_signal_dates": distinct_signal_dates,
        "evidence_status": evidence_status,
        "avg_bars_to_trigger": avg([r.get("bars_to_trigger") for r, _value in r_rows]),
        "avg_bars_trigger_to_resolution": avg([r.get("bars_trigger_to_resolution") for r, _value in r_rows]),
        "avg_horizon_return_pct": avg([r.get("horizon_return_pct") for r in completed]),
        "avg_max_favorable_move_pct": avg([r.get("max_favorable_move_pct") for r in actionable_completed]),
        "avg_max_adverse_move_pct": avg([r.get("max_adverse_move_pct") for r in actionable_completed]),
        "plain_english": plain_read(name, len(rows), len(completed), success, stopped, never, ambiguous, pending),
        "examples": [
            {
                "ticker": r.get("ticker"),
                "generated_at": r.get("generated_at"),
                "rec_line": r.get("rec_line"),
                "outcome": r.get("outcome_label"),
                "lists": r.get("lists"),
            }
            for r in rows[-5:]
        ],
    }


def plain_read(name: str, total: int, completed: int, success: int, stopped: int, never: int, ambiguous: int, pending: int) -> str:
    if total == 0:
        return "No local samples yet."
    if completed == 0:
        return f"{total} local sample(s), but all are still pending. Do not use this as edge evidence yet."
    bits = [f"{completed} completed local sample(s)"]
    if success:
        bits.append(f"{success} hit target")
    if stopped:
        bits.append(f"{stopped} stopped first")
    if never:
        bits.append(f"{never} never triggered")
    if ambiguous:
        bits.append(f"{ambiguous} ambiguous daily-candle result")
    if pending:
        bits.append(f"{pending} still pending")
    return "; ".join(bits) + "."


def build_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    buckets: dict[str, dict[str, list[dict[str, Any]]]] = {
        "by_list": defaultdict(list),
        "by_setup": defaultdict(list),
        "by_intraday_status": defaultdict(list),
        "by_event_severity": defaultdict(list),
        "by_event_label": defaultdict(list),
        "by_market_regime": defaultdict(list),
        "by_rr_quality": defaultdict(list),
        "by_catalyst": defaultdict(list),
        "by_composite": defaultdict(list),
    }
    for r in rows:
        for kind in list_bucket(r.get("lists")):
            buckets["by_list"][kind].append(r)
        buckets["by_setup"][setup_bucket(r.get("setup"))].append(r)
        buckets["by_intraday_status"][r.get("intraday_status") or "unknown_intraday"].append(r)
        buckets["by_event_severity"][r.get("event_severity") or "unknown_event"].append(r)
        buckets["by_event_label"][r.get("event_label") or "unknown_event"].append(r)
        buckets["by_market_regime"][r.get("market_regime") or "unknown_regime"].append(r)
        buckets["by_rr_quality"][r.get("rr_quality") or "unknown_rr"].append(r)
        buckets["by_catalyst"][r.get("catalyst") or "unknown_catalyst"].append(r)
        composite = " | ".join([
            setup_bucket(r.get("setup")),
            r.get("intraday_status") or "unknown_intraday",
            r.get("event_severity") or "unknown_event",
            r.get("rr_quality") or "unknown_rr",
        ])
        buckets["by_composite"][composite].append(r)

    sections = {}
    for section, grouped in buckets.items():
        summaries = [bucket_summary(name, group) for name, group in grouped.items()]
        summaries.sort(key=lambda x: (x["completed_sample_size"], x["sample_size"], x["bucket"]), reverse=True)
        sections[section] = summaries

    overall = bucket_summary("overall", rows)
    completed_sections = [s for s in sections["by_composite"] if s["completed_sample_size"] > 0]
    validated_sections = [
        s for s in completed_sections
        if s["evidence_status"] == "calibrated"
    ]
    positive_sections = [s for s in validated_sections if s["r_expectancy_status"] == "positive_expectancy"]
    negative_sections = [s for s in validated_sections if s["r_expectancy_status"] == "negative_expectancy"]
    exploratory_sections = [s for s in completed_sections if s not in validated_sections]
    pending_sections = [s for s in sections["by_composite"] if s["completed_sample_size"] == 0]
    return {
        "overall": overall,
        "evidence_gate": {
            "observation_basis": "prospective_refresh_snapshots_deduped_by_ticker_and_evaluation_window",
            "directional_min_completed": DIRECTIONAL_MIN_COMPLETED,
            "directional_min_r": DIRECTIONAL_MIN_R,
            "calibrated_min_completed": CALIBRATED_MIN_COMPLETED,
            "calibrated_min_r": CALIBRATED_MIN_R,
            "calibrated_min_signal_dates": CALIBRATED_MIN_SIGNAL_DATES,
            "promotion_rule": "best and weak buckets require calibrated evidence",
        },
        "sections": sections,
        "best_buckets": sorted(
            positive_sections,
            key=lambda x: ((x["avg_realized_r"] or 0), x["completed_sample_size"], (x["target_hit_rate_pct"] or 0)),
            reverse=True,
        )[:10],
        "weak_buckets": sorted(
            negative_sections,
            key=lambda x: (-(x["avg_realized_r"] or 0), x["completed_sample_size"], (x["stopped_rate_pct"] or 0)),
            reverse=True,
        )[:10],
        "exploratory_buckets": exploratory_sections[:10],
        "pending_buckets": pending_sections[:10],
    }


def run(args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc)
    snapshots = [row for row in load_jsonl(args.snapshots) if row.get("target_model_version") == TARGET_MODEL_VERSION]
    latest_payload = json.loads(args.outcomes_latest.read_text()) if args.outcomes_latest.exists() else {"outcomes": []}
    latest_outcomes = [row for row in latest_payload.get("outcomes", []) if row.get("target_model_version") == TARGET_MODEL_VERSION]
    raw_rows = outcome_join(snapshots, latest_outcomes)
    rows = dedupe_signal_observations(raw_rows)
    stats = build_stats(rows)
    payload = {
        "generated_at": now.isoformat(),
        "target_model_version": TARGET_MODEL_VERSION,
        "source": {
            "snapshots": str(args.snapshots),
            "outcomes_latest": str(args.outcomes_latest),
            "snapshot_count": len(snapshots),
            "outcome_count": len(latest_outcomes),
            "raw_observation_count": len(raw_rows),
            "deduped_observation_count": len(rows),
            "aggregation": "latest_per_ticker_evaluation_window",
        },
        "sample_warning": sample_warning(stats["overall"]),
        **stats,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n")
    run_path = args.out.parent / f"pattern_stats_{now.strftime('%Y%m%dT%H%M%SZ')}.json"
    run_path.write_text(json.dumps(payload, indent=2) + "\n")
    print(json.dumps({
        "ok": True,
        "out": str(args.out),
        "run_file": str(run_path),
        "snapshot_count": len(snapshots),
        "outcome_count": len(latest_outcomes),
        "raw_observation_count": len(raw_rows),
        "deduped_observation_count": len(rows),
        "overall": payload["overall"],
        "sample_warning": payload["sample_warning"],
    }, indent=2))
    return 0


def sample_warning(overall: dict[str, Any]) -> str:
    completed = overall.get("completed_sample_size") or 0
    total = overall.get("sample_size") or 0
    if total == 0:
        return "No local signal history yet."
    if completed == 0:
        return "Signal history exists, but all outcomes are still pending. Show sample counts only; do not show win rates as evidence yet."
    if overall.get("evidence_status") == "calibrated":
        return "Calibration gate met for this bucket; treat rates as local evidence, not a prediction."
    if overall.get("evidence_status") == "directional":
        return "Directional evidence only. Outcome counts are usable for monitoring, but session diversity is below the calibration gate."
    return "Evidence is still collecting. Do not use percentages as edge evidence yet."


def self_test() -> int:
    rows = [
        {"snapshot_id": "1", "ticker": "A", "lists": ["day"], "setup": "Extended momentum", "intraday_status": "confirmed", "event_severity": "low", "event_label": "No known near-term event", "market_regime": "Bull", "rr_quality": "Good R/R", "catalyst": "AI", "outcome_label": "target1_hit", "horizon_return_pct": 2.1, "max_favorable_move_pct": 3.0, "max_adverse_move_pct": -0.5},
        {"snapshot_id": "2", "ticker": "B", "lists": ["avoid"], "setup": "No clean setup yet", "intraday_status": "weak", "event_severity": "medium", "event_label": "Earnings/guidance headline", "market_regime": "Defensive", "rr_quality": "Acceptable R/R", "catalyst": "earnings", "outcome_label": "stopped_out", "horizon_return_pct": -2.4, "max_favorable_move_pct": 0.4, "max_adverse_move_pct": -4.0},
        {"snapshot_id": "3", "ticker": "C", "lists": ["swing"], "setup": "Trend continuation", "intraday_status": "constructive", "event_severity": "low", "event_label": "No known near-term event", "market_regime": "Bull", "rr_quality": "Good R/R", "catalyst": "AI", "outcome_label": "open_pending"},
    ]
    stats = build_stats(rows)
    assert stats["overall"]["sample_size"] == 3
    assert stats["overall"]["completed_sample_size"] == 2
    assert stats["overall"]["target_hit_rate_pct"] == 50.0
    assert stats["sections"]["by_list"]
    duplicates = [
        {"snapshot_id": "a1", "ticker": "A", "generated_at": "2026-08-01T10:00:00Z", "window_start": "2026-08-03", "horizon_days": 1},
        {"snapshot_id": "a2", "ticker": "A", "generated_at": "2026-08-02T10:00:00Z", "window_start": "2026-08-03", "horizon_days": 1},
        {"snapshot_id": "b1", "ticker": "B", "generated_at": "2026-08-02T10:00:00Z", "window_start": "2026-08-03", "horizon_days": 1},
    ]
    deduped = dedupe_signal_observations(duplicates)
    assert len(deduped) == 2
    assert next(r for r in deduped if r["ticker"] == "A")["snapshot_id"] == "a2"
    print(json.dumps({"self_test": "passed"}, indent=2))
    return 0


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Build Signal Desk Pattern History stats")
    ap.add_argument("--snapshots", type=Path, default=SNAPSHOT_LOG)
    ap.add_argument("--outcomes-latest", type=Path, default=OUTCOME_LATEST)
    ap.add_argument("--out", type=Path, default=PATTERN_STATS)
    ap.add_argument("--self-test", action="store_true")
    return ap.parse_args()


if __name__ == "__main__":
    ns = parse_args()
    if ns.self_test:
        raise SystemExit(self_test())
    raise SystemExit(run(ns))
