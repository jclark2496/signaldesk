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
import math
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from typing import Any
from zoneinfo import ZoneInfo

# Notes that block a BUY without being a problem to repair; single-blocker buckets ignore them. Taken
# from the generator so the texts can't drift.
from generate_signals import STRUCTURAL_BUY_NOTES

import next_open_plans as nop

ROOT = Path(__file__).resolve().parent
RESULT_DIR = ROOT / "results"
TARGET_MODEL_VERSION = "observed_resistance_v2"
# Must match update_signal_outcomes.OUTCOME_MODEL_VERSION; only its rows carry fill-based R.
OUTCOME_MODEL_VERSION = "fills_v2"
SNAPSHOT_LOG = RESULT_DIR / f"signal_snapshots_{TARGET_MODEL_VERSION}.jsonl"
OUTCOME_LATEST = RESULT_DIR / f"signal_outcomes_{TARGET_MODEL_VERSION}_latest.json"
PLAN_LATEST = RESULT_DIR / "plan_book_next_open_v1_latest.json"
PLAN_OUTCOMES = RESULT_DIR / "plan_outcomes_next_open_v1_latest.json"
OLD_RULES_LABEL = "Old plan rules (trigger entry, close stop, first target)"
PATTERN_STATS = RESULT_DIR / "pattern_stats.json"
NEW_YORK = ZoneInfo("America/New_York")

SUCCESS_LABELS = {"target1_hit", "target2_hit"}
FAIL_LABELS = {"stopped_out"}
# triggered_open_window is only produced by the pre-fills_v2 model; those rows stay pending.
PENDING_LABELS = {"open_pending", "triggered_open_window"}
AMBIG_LABELS = {"ambiguous_same_day_touch"}
NO_POSITION_LABELS = {"never_triggered", "gap_below_stop_no_trade"}
COMPLETED_LABELS = SUCCESS_LABELS | FAIL_LABELS | NO_POSITION_LABELS | {"time_exit"} | AMBIG_LABELS
DIRECTIONAL_MIN_COMPLETED = 20
DIRECTIONAL_MIN_R = 20
CALIBRATED_MIN_COMPLETED = 50
CALIBRATED_MIN_R = 30
CALIBRATED_MIN_SIGNAL_DATES = 20
SINGLE_BLOCKER_SECTION_NOTE = (
    "Counts rows with exactly one blocker, ignoring structural notes (no BUY recommendation from the "
    "setup yet) that are not a problem to repair. Snapshots from before and after logic review batch 1 "
    "carry different blocker note sets, and both mix here until the older snapshots age out."
)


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


def load_json_object(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return {}
    try:
        value = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: unreadable plan file") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{path}: unreadable plan file")
    return value


def pct(n: int, d: int) -> float | None:
    if d <= 0:
        return None
    return round(n / d * 100, 1)


def signal_session_date(generated_at: Any) -> str | None:
    """America/New_York date of generated_at, the same session-date rule update_signal_outcomes scores with."""
    text = str(generated_at or "")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(NEW_YORK).date().isoformat()


def avg(values: list[Any]) -> float | None:
    nums = [float(v) for v in values if isinstance(v, (int, float))]
    return round(mean(nums), 2) if nums else None


def realized_r(row: dict[str, Any]) -> float | None:
    """Fill-based R from the current outcome model; rows from any other model never enter R."""
    if row.get("outcome_model_version") != OUTCOME_MODEL_VERSION:
        return None
    value = row.get("realized_r")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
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


def rec_class_bucket(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in {"buy", "wait", "no"} else "unknown"


def verdict_bucket(value: Any) -> str:
    text = str(value).strip() if value else ""
    return text or "unknown"


def single_blocker_key(text: str) -> str:
    """The blocker's leading clause, before its first parenthetical or colon detail."""
    cut_candidates = [i for i in (text.find(" ("), text.find(":")) if i != -1]
    cut = min(cut_candidates) if cut_candidates else len(text)
    return text[:cut].strip()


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
    New York signal date instead.
    """
    selected: dict[tuple[str, str, int], dict[str, Any]] = {}
    for row in rows:
        ticker = str(row.get("ticker") or "").strip().upper()
        generated_at = str(row.get("generated_at") or "")
        signal_date = signal_session_date(generated_at) or str(row.get("snapshot_id") or "unknown")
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
    actionable_completed = [r for r in completed if r.get("outcome_label") not in NO_POSITION_LABELS]
    success = sum(1 for r in completed if r.get("outcome_label") in SUCCESS_LABELS)
    stopped = sum(1 for r in completed if r.get("outcome_label") in FAIL_LABELS)
    never = sum(1 for r in completed if r.get("outcome_label") == "never_triggered")
    ambiguous = sum(1 for r in completed if r.get("outcome_label") in AMBIG_LABELS)
    time_exits = sum(1 for r in completed if r.get("outcome_label") == "time_exit")
    pending = sum(1 for r in rows if r.get("outcome_label") in PENDING_LABELS)
    r_rows = [(r, realized_r(r)) for r in rows]
    r_rows = [(r, value) for r, value in r_rows if value is not None]
    r_values = [value for _r, value in r_rows]
    avg_r = avg(r_values)
    distinct_signal_dates = len({
        session
        for row in completed
        if (session := signal_session_date(row.get("generated_at"))) is not None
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
    excess_values = [r.get("excess_return_pct") for r in completed if isinstance(r.get("excess_return_pct"), (int, float))]
    window_excess_values = [
        r["window_return_pct"] - r["spy_window_return_pct"]
        for r in completed
        if isinstance(r.get("window_return_pct"), (int, float)) and isinstance(r.get("spy_window_return_pct"), (int, float))
    ]
    return {
        "bucket": name,
        "sample_size": len(rows),
        "completed_sample_size": len(completed),
        "pending_sample_size": pending,
        "status": status,
        "labels": dict(labels),
        "time_exit": time_exits,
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
        "avg_excess_return_pct": avg(excess_values),
        "excess_return_n": len(excess_values),
        "avg_window_excess_pct": avg(window_excess_values),
        "window_excess_n": len(window_excess_values),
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
        "by_rec_class": defaultdict(list),
        "by_verdict": defaultdict(list),
        "by_single_blocker": defaultdict(list),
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
        buckets["by_rec_class"][rec_class_bucket(r.get("rec_class"))].append(r)
        buckets["by_verdict"][verdict_bucket(r.get("quality_verdict"))].append(r)
        blockers = r.get("quality_blockers")
        if isinstance(blockers, list):
            repairable = [str(blocker) for blocker in blockers if str(blocker) not in STRUCTURAL_BUY_NOTES]
            if len(repairable) == 1:
                buckets["by_single_blocker"][single_blocker_key(repairable[0])].append(r)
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
        "section_notes": {"by_single_blocker": SINGLE_BLOCKER_SECTION_NOTE},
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
    plan_latest = load_json_object(getattr(args, "plan_latest", None))
    plan_outcomes = load_json_object(getattr(args, "plan_outcomes", None))
    cutover = plan_latest.get("book_started_at") if isinstance(plan_latest.get("book_started_at"), str) else None
    frozen_rows = rows
    if cutover:
        # Old-rule rates stop updating once the first next-open plan is recorded.
        frozen_rows = [row for row in rows if str(row.get("generated_at") or "") < cutover]
    stats = build_stats(frozen_rows)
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
        "old_rules": {"label": OLD_RULES_LABEL, "frozen_at": cutover},
        "plans": nop.plans_section(plan_latest),
        "scoreboard": nop.scoreboard(
            plan_latest.get("plans") if isinstance(plan_latest.get("plans"), dict) else {},
            [row for row in (plan_outcomes.get("outcomes") if isinstance(plan_outcomes.get("outcomes"), list) else []) if isinstance(row, dict)],
        ),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n")
    # No timestamped copy of the stats; the ledgers are the history (signaldesk #13).
    print(json.dumps({
        "ok": True,
        "out": str(args.out),
        "run_file": None,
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
        # Same non-evidentiary framing as the page's History tab: a met sample-size gate shows rates,
        # it does not validate them.
        return "Sample-size gate met: enough closed outcomes to show rates, but they are not proof that the calls work."
    if overall.get("evidence_status") == "directional":
        return "Directional evidence only. Outcome counts are usable for monitoring, but session diversity is below the calibration gate."
    return "Evidence is still collecting. Do not use percentages as edge evidence yet."


def self_test() -> int:
    rows = [
        {"snapshot_id": "1", "ticker": "A", "lists": ["day"], "setup": "Extended momentum", "intraday_status": "confirmed", "event_severity": "low", "event_label": "No known near-term event", "market_regime": "Bull", "rr_quality": "Good R/R", "catalyst": "AI", "outcome_label": "target1_hit", "horizon_return_pct": 2.1, "max_favorable_move_pct": 3.0, "max_adverse_move_pct": -0.5, "rec_class": "buy", "quality_verdict": "Actionable if trigger holds", "quality_blockers": []},
        {"snapshot_id": "2", "ticker": "B", "lists": ["avoid"], "setup": "No clean setup yet", "intraday_status": "weak", "event_severity": "medium", "event_label": "Earnings/guidance headline", "market_regime": "Defensive", "rr_quality": "Acceptable R/R", "catalyst": "earnings", "outcome_label": "stopped_out", "horizon_return_pct": -2.4, "max_favorable_move_pct": 0.4, "max_adverse_move_pct": -4.0, "rec_class": "no", "quality_verdict": "Trap warning", "quality_blockers": ["reward/risk is not clean enough (0.80R to first target)"]},
        {"snapshot_id": "3", "ticker": "C", "lists": ["swing"], "setup": "Trend continuation", "intraday_status": "constructive", "event_severity": "low", "event_label": "No known near-term event", "market_regime": "Bull", "rr_quality": "Good R/R", "catalyst": "AI", "outcome_label": "open_pending"},
    ]
    stats = build_stats(rows)
    assert stats["overall"]["sample_size"] == 3
    assert stats["overall"]["completed_sample_size"] == 2
    assert stats["overall"]["target_hit_rate_pct"] == 50.0
    assert stats["sections"]["by_list"]
    # Only fills_v2 rows carry realized R; time exits are completed and enter R.
    assert stats["overall"]["r_sample_size"] == 0
    timed = bucket_summary("timed", [{"outcome_label": "time_exit", "outcome_model_version": OUTCOME_MODEL_VERSION, "realized_r": 0.6}])
    assert (timed["completed_sample_size"], timed["time_exit"], timed["avg_realized_r"]) == (1, 1, 0.6)
    # New sections: rec_class/verdict/single-blocker carry the call through from snapshots.
    assert {s["bucket"]: s["sample_size"] for s in stats["sections"]["by_rec_class"]} == {"buy": 1, "no": 1, "unknown": 1}
    assert {s["bucket"] for s in stats["sections"]["by_verdict"]} == {"Actionable if trigger holds", "Trap warning", "unknown"}
    assert [s["bucket"] for s in stats["sections"]["by_single_blocker"]] == ["reward/risk is not clean enough"]
    # SPY excess-return averages are null with no sample, and are computed once trade/window pairs exist.
    assert stats["overall"]["excess_return_n"] == 0 and stats["overall"]["avg_excess_return_pct"] is None
    excess = bucket_summary("excess", [
        {"outcome_label": "target1_hit", "outcome_model_version": OUTCOME_MODEL_VERSION, "realized_r": 2.0, "excess_return_pct": 1.5, "window_return_pct": 2.0, "spy_window_return_pct": 0.5},
        {"outcome_label": "stopped_out", "outcome_model_version": OUTCOME_MODEL_VERSION, "realized_r": -1.0, "excess_return_pct": -0.5, "window_return_pct": -1.0, "spy_window_return_pct": 0.2},
    ])
    assert (excess["excess_return_n"], excess["avg_excess_return_pct"]) == (2, 0.5)
    assert excess["window_excess_n"] == 2
    duplicates = [
        {"snapshot_id": "a1", "ticker": "A", "generated_at": "2026-08-01T10:00:00Z", "window_start": "2026-08-03", "horizon_days": 1},
        {"snapshot_id": "a2", "ticker": "A", "generated_at": "2026-08-02T10:00:00Z", "window_start": "2026-08-03", "horizon_days": 1},
        {"snapshot_id": "b1", "ticker": "B", "generated_at": "2026-08-02T10:00:00Z", "window_start": "2026-08-03", "horizon_days": 1},
    ]
    deduped = dedupe_signal_observations(duplicates)
    assert len(deduped) == 2
    assert next(r for r in deduped if r["ticker"] == "A")["snapshot_id"] == "a2"
    # Without a window, 15:00 ET and 20:04 ET (00:04Z next day) are the same New York signal date.
    evening = [
        {"snapshot_id": "e1", "ticker": "E", "generated_at": "2026-08-04T19:00:00Z", "horizon_days": 1},
        {"snapshot_id": "e2", "ticker": "E", "generated_at": "2026-08-05T00:04:00Z", "horizon_days": 1},
    ]
    assert [r["snapshot_id"] for r in dedupe_signal_observations(evening)] == ["e2"]
    print(json.dumps({"self_test": "passed"}, indent=2))
    return 0


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Build Signal Desk Pattern History stats")
    ap.add_argument("--snapshots", type=Path, default=SNAPSHOT_LOG)
    ap.add_argument("--outcomes-latest", type=Path, default=OUTCOME_LATEST)
    ap.add_argument("--plan-latest", type=Path, default=PLAN_LATEST)
    ap.add_argument("--plan-outcomes", type=Path, default=PLAN_OUTCOMES)
    ap.add_argument("--out", type=Path, default=PATTERN_STATS)
    ap.add_argument("--self-test", action="store_true")
    return ap.parse_args()


if __name__ == "__main__":
    ns = parse_args()
    if ns.self_test:
        raise SystemExit(self_test())
    raise SystemExit(run(ns))
