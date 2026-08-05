#!/usr/bin/env python3
"""Record persistent roster observations and build read-only Core swap reviews."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

OBSERVATION_SCHEMA_VERSION = 2
PROPOSAL_SCHEMA_VERSION = 1
CORE_SIZE = 15
ON_DECK_SIZE = 5
MIN_DISTINCT_SESSIONS = 5
MIN_ON_DECK_APPEARANCES = 3
REVIEW_ADVANTAGE_THRESHOLD = 8.0
VALID_RECOMMENDATIONS = {"insufficient_evidence", "keep_current_roster", "review_swap"}
VALID_STATUSES = {"watching", "pending_approval"}
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


class IncompleteRosterCoverage(ValueError):
    pass


class StaleMarketSession(IncompleteRosterCoverage):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed


def parse_session_date(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise StaleMarketSession(f"{field} market session date is missing")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise StaleMarketSession(f"{field} market session date is invalid") from exc
    if parsed.isoformat() != value:
        raise StaleMarketSession(f"{field} market session date is invalid")
    return value


def number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, str):
        cleaned = value.strip().replace(",", "").replace("$", "")
        cleaned = cleaned.removeprefix("+").removesuffix("%").removesuffix("x")
        try:
            result = float(cleaned)
        except ValueError:
            return None
    else:
        return None
    return result if math.isfinite(result) else None


def normalized_roster(roster: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(roster, dict) or roster.get("version") != 1:
        raise ValueError("desk_roster must use version 1")
    core = [str(ticker).strip().upper() for ticker in roster.get("core", [])]
    if len(core) != CORE_SIZE or len(set(core)) != CORE_SIZE:
        raise ValueError(f"desk_roster must contain {CORE_SIZE} unique Core tickers")
    if not all(re.fullmatch(r"[A-Z][A-Z0-9.-]{0,9}", ticker) for ticker in core):
        raise ValueError("desk_roster contains an invalid Core ticker")
    on_deck_limit = roster.get("on_deck_limit")
    if on_deck_limit != ON_DECK_SIZE:
        raise ValueError(f"desk_roster on_deck_limit must be {ON_DECK_SIZE}")
    return {"version": 1, "core": core, "on_deck_limit": on_deck_limit}


def build_observation(row: dict[str, Any], snapshot: dict[str, Any], run_id: str, ticker: str, lane: str) -> dict[str, Any]:
    snapshot_price = number(snapshot.get("price"))
    price = snapshot_price if snapshot_price is not None else number(row.get("price"))
    latest_volume = number(snapshot.get("latest_volume"))
    average_volume = number(snapshot.get("avg_volume"))
    atr = number((row.get("risk_reward") or {}).get("atr14"))
    gate = row.get("quality_gate") or {}
    risk_reward = row.get("risk_reward") or {}
    return {
        "observation_id": f"{run_id}:{ticker}",
        "ticker": ticker,
        "lane": lane,
        "company": row.get("company"),
        "sector": row.get("sector"),
        "setup": row.get("setup"),
        "price": price,
        "day_change_pct": number(snapshot.get("day_change_pct")) if snapshot else number(row.get("day")),
        "relative_volume": number(snapshot.get("rel_volume")) if snapshot else number(row.get("rel")),
        "latest_volume": latest_volume,
        "average_volume": average_volume,
        "current_dollar_volume": round(price * latest_volume, 2) if price is not None and latest_volume is not None else None,
        "average_dollar_volume": round(price * average_volume, 2) if price is not None and average_volume is not None else None,
        "atr_pct": round(atr / price * 100.0, 4) if atr is not None and price not in (None, 0) else None,
        "score": number(row.get("score")),
        "day_score": number(row.get("dayScore")),
        "swing_score": number(row.get("swingScore")),
        "trap_score": number(row.get("trapScore")),
        "rec_class": row.get("recClass"),
        "quality_verdict": gate.get("verdict"),
        "active_buy_allowed": bool(gate.get("active_buy_allowed")),
        "r_to_target1": number(risk_reward.get("r_to_target1")),
        "rr_quality": risk_reward.get("quality"),
        "event_severity": (row.get("event_risk") or {}).get("severity"),
    }


def validate_observation_run(run: dict[str, Any]) -> None:
    if not isinstance(run, dict) or run.get("schema_version") != OBSERVATION_SCHEMA_VERSION:
        raise ValueError("observation run has unsupported schema_version")
    run_id = run.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError("observation run has invalid run_id")
    parse_iso(run.get("feed_generated_at"), "feed_generated_at")
    parse_iso(run.get("captured_at"), "captured_at")
    parse_session_date(run.get("market_session_date"), "observation")
    roster = normalized_roster(run.get("roster") or {})
    observations = run.get("observations")
    if not isinstance(observations, list) or len(observations) != CORE_SIZE + ON_DECK_SIZE:
        raise ValueError(f"observation run must contain {CORE_SIZE + ON_DECK_SIZE} observations")
    tickers = [row.get("ticker") for row in observations if isinstance(row, dict)]
    if len(tickers) != len(observations) or len(set(tickers)) != len(tickers):
        raise ValueError("observation run contains invalid or duplicate tickers")
    core = [row["ticker"] for row in observations if row.get("lane") == "core"]
    on_deck = [row["ticker"] for row in observations if row.get("lane") == "on_deck"]
    if set(core) != set(roster["core"]) or len(core) != CORE_SIZE:
        raise ValueError("Core coverage does not match the declared roster")
    if len(on_deck) != ON_DECK_SIZE:
        raise ValueError("On Deck coverage does not match the declared limit")
    if any(row.get("lane") not in {"core", "on_deck"} for row in observations):
        raise ValueError("observation run contains an unsupported lane")
    for row in observations:
        if row.get("observation_id") != f"{run_id}:{row.get('ticker')}":
            raise ValueError("observation run contains an invalid observation_id")


def build_observation_run(feed: dict[str, Any], run_id: str, captured_at: str | None = None) -> dict[str, Any]:
    if not isinstance(feed, dict):
        raise ValueError("feed must be a JSON object")
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError("run_id contains unsupported characters")
    generated_at = feed.get("generated_at")
    generated = parse_iso(generated_at, "feed.generated_at")
    captured = captured_at or utc_now()
    parse_iso(captured, "captured_at")
    roster = normalized_roster(feed.get("desk_roster") or {})
    analyzed_core = [str(ticker).upper() for ticker in (feed.get("desk_roster") or {}).get("analyzed_core", [])]
    missing_core = (feed.get("desk_roster") or {}).get("missing_core", [])
    if set(analyzed_core) != set(roster["core"]) or missing_core:
        raise IncompleteRosterCoverage("Core coverage does not match the analyzed roster")

    data = feed.get("data")
    if not isinstance(data, dict):
        raise ValueError("feed.data must be an object")
    core_rows = {ticker: row for ticker, row in data.items() if isinstance(row, dict) and row.get("desk_lane") == "core"}
    on_deck_rows = {ticker: row for ticker, row in data.items() if isinstance(row, dict) and row.get("desk_lane") == "on_deck"}
    if set(core_rows) != set(roster["core"]):
        raise IncompleteRosterCoverage("Core coverage does not match the declared roster")
    if len(on_deck_rows) != roster["on_deck_limit"] or set(on_deck_rows) & set(core_rows):
        raise IncompleteRosterCoverage("On Deck coverage does not match the declared limit")

    snapshot = feed.get("price_volume_snapshot")
    if not isinstance(snapshot, dict):
        raise StaleMarketSession("price snapshot market session is missing")
    market_session_date = parse_session_date(snapshot.get("market_session_date"), "price snapshot")
    feed_market_date = generated.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    if market_session_date != feed_market_date:
        raise StaleMarketSession(f"price snapshot market session {market_session_date} does not match feed date {feed_market_date}")
    snapshots = snapshot.get("results") or {}
    observations = [
        build_observation(core_rows[ticker], snapshots.get(ticker) or {}, run_id, ticker, "core")
        for ticker in roster["core"]
    ]
    on_deck_order = sorted(on_deck_rows, key=lambda ticker: ((on_deck_rows[ticker].get("rank") or {}).get("on_deck", 10_000), ticker))
    observations.extend(
        build_observation(on_deck_rows[ticker], snapshots.get(ticker) or {}, run_id, ticker, "on_deck")
        for ticker in on_deck_order
    )
    run = {
        "schema_version": OBSERVATION_SCHEMA_VERSION,
        "run_id": run_id,
        "feed_generated_at": generated_at,
        "market_session_date": market_session_date,
        "captured_at": captured,
        "feed_version": feed.get("version"),
        "roster": roster,
        "observations": observations,
    }
    validate_observation_run(run)
    return run


def load_observation_runs(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    runs = []
    seen = set()
    for line_number, raw in enumerate(path.read_text().splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            run = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid observation JSON on line {line_number}") from exc
        validate_observation_run(run)
        if run["run_id"] in seen:
            raise ValueError(f"duplicate observation run_id {run['run_id']}")
        seen.add(run["run_id"])
        runs.append(run)
    return runs


def load_observation_runs_locked(path: Path) -> list[dict[str, Any]]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
        try:
            return load_observation_runs(path)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def same_observation_run(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_payload = {key: value for key, value in left.items() if key != "captured_at"}
    right_payload = {key: value for key, value in right.items() if key != "captured_at"}
    return left_payload == right_payload


def append_observation_run(path: Path, run: dict[str, Any]) -> bool:
    validate_observation_run(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            existing = load_observation_runs(path)
            for item in existing:
                if item["run_id"] == run["run_id"]:
                    if not same_observation_run(item, run):
                        raise ValueError(f"run_id {run['run_id']} already exists with different observations")
                    return False
            with path.open("a") as ledger:
                ledger.write(json.dumps(run, sort_keys=True, separators=(",", ":")) + "\n")
                ledger.flush()
                os.fsync(ledger.fileno())
            os.chmod(path, 0o640)
            return True
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def mean(values: list[float | None]) -> float | None:
    present = [value for value in values if value is not None]
    return sum(present) / len(present) if present else None


def summarize_observations(ticker: str, observations: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    scores = [number(row.get("score")) for _, row in observations]
    trap_scores = [number(row.get("trap_score")) for _, row in observations]
    active_rate = sum(bool(row.get("active_buy_allowed")) for _, row in observations) / len(observations)
    rr_rate = sum((number(row.get("r_to_target1")) or 0) >= 1.0 for _, row in observations) / len(observations)
    avg_score = mean(scores) or 0.0
    avg_trap = mean(trap_scores) or 0.0
    priority = avg_score + active_rate * 12.0 + rr_rate * 8.0 - avg_trap * 0.2
    return {
        "ticker": ticker,
        "lane": observations[-1][1]["lane"],
        "appearances": len(observations),
        "distinct_sessions": len({session for session, _ in observations}),
        "average_score": round(avg_score, 2),
        "average_day_score": round(mean([number(row.get("day_score")) for _, row in observations]) or 0.0, 2),
        "average_swing_score": round(mean([number(row.get("swing_score")) for _, row in observations]) or 0.0, 2),
        "average_trap_score": round(avg_trap, 2),
        "active_buy_rate": round(active_rate, 4),
        "acceptable_rr_rate": round(rr_rate, 4),
        "average_r_to_target1": round(mean([number(row.get("r_to_target1")) for _, row in observations]) or 0.0, 4),
        "average_dollar_volume": round(mean([number(row.get("average_dollar_volume")) for _, row in observations]) or 0.0, 2),
        "average_atr_pct": round(mean([number(row.get("atr_pct")) for _, row in observations]) or 0.0, 4),
        "review_priority": round(priority, 2),
    }


def proposal_id(last_run_id: str, recommendation: str, candidate: str | None, incumbent: str | None) -> str:
    value = "|".join([last_run_id, recommendation, candidate or "-", incumbent or "-"])
    return "roster-" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def build_roster_review(runs: list[dict[str, Any]], roster: dict[str, Any], now: str | None = None) -> dict[str, Any]:
    current = normalized_roster(roster)
    generated_at = now or utc_now()
    parse_iso(generated_at, "review.generated_at")
    for run in runs:
        validate_observation_run(run)
    ordered = sorted(runs, key=lambda item: (item["market_session_date"], parse_iso(item["feed_generated_at"], "feed_generated_at")))
    distinct_sessions = sorted({run["market_session_date"] for run in ordered})
    last_run_id = ordered[-1]["run_id"] if ordered else "no-observations"

    observations_by_session: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for run in ordered:
        session = run["market_session_date"]
        for observation in run["observations"]:
            observations_by_session[observation["ticker"]][session] = observation
    grouped = {
        ticker: sorted(observations.items())
        for ticker, observations in observations_by_session.items()
    }
    current_on_deck = {
        observation["ticker"]
        for observation in (ordered[-1]["observations"] if ordered else [])
        if observation["lane"] == "on_deck"
    }

    base = {
        "schema_version": PROPOSAL_SCHEMA_VERSION,
        "generated_at": generated_at,
        "source_last_run_id": last_run_id,
        "current_roster": current,
        "history": {
            "run_count": len(ordered),
            "distinct_sessions": len(distinct_sessions),
            "first_session": distinct_sessions[0] if distinct_sessions else None,
            "last_session": distinct_sessions[-1] if distinct_sessions else None,
            "minimum_distinct_sessions": MIN_DISTINCT_SESSIONS,
            "minimum_on_deck_appearances": MIN_ON_DECK_APPEARANCES,
        },
    }
    if len(distinct_sessions) < MIN_DISTINCT_SESSIONS:
        proposal = {
            **base,
            "proposal_id": proposal_id(last_run_id, "insufficient_evidence", None, None),
            "status": "watching",
            "recommendation": "insufficient_evidence",
            "candidate": None,
            "incumbent": None,
            "comparison": None,
            "projected_core": list(current["core"]),
            "rationale": [f"Need at least {MIN_DISTINCT_SESSIONS} distinct trading sessions; {len(distinct_sessions)} recorded."],
        }
        validate_proposal(proposal, current["core"])
        return proposal

    candidate_summaries = [
        summarize_observations(ticker, observations)
        for ticker, observations in grouped.items()
        if ticker in current_on_deck
        and observations[-1][1].get("lane") == "on_deck"
        and len({session for session, _ in observations}) >= MIN_ON_DECK_APPEARANCES
    ]
    if not candidate_summaries:
        proposal = {
            **base,
            "proposal_id": proposal_id(last_run_id, "insufficient_evidence", None, None),
            "status": "watching",
            "recommendation": "insufficient_evidence",
            "candidate": None,
            "incumbent": None,
            "comparison": None,
            "projected_core": list(current["core"]),
            "rationale": [f"No current On Deck ticker has appeared in at least {MIN_ON_DECK_APPEARANCES} distinct sessions."],
        }
        validate_proposal(proposal, current["core"])
        return proposal

    core_summaries = [summarize_observations(ticker, grouped[ticker]) for ticker in current["core"] if grouped.get(ticker)]
    if len(core_summaries) != CORE_SIZE:
        raise ValueError("review history does not cover every current Core ticker")
    candidate = max(candidate_summaries, key=lambda item: (item["review_priority"], item["ticker"]))
    incumbent = min(core_summaries, key=lambda item: (item["review_priority"], item["ticker"]))
    advantage = round(candidate["review_priority"] - incumbent["review_priority"], 2)
    recommendation = "review_swap" if advantage >= REVIEW_ADVANTAGE_THRESHOLD else "keep_current_roster"
    status = "pending_approval" if recommendation == "review_swap" else "watching"
    projected_core = [ticker for ticker in current["core"] if ticker != incumbent["ticker"]]
    if recommendation == "review_swap":
        projected_core.append(candidate["ticker"])
    else:
        projected_core = list(current["core"])
    rationale = [
        f"{candidate['ticker']} appeared On Deck in {candidate['distinct_sessions']} distinct sessions.",
        f"Review-priority advantage versus {incumbent['ticker']}: {advantage:+.2f} points.",
        "This is a review recommendation only; no roster file or production state was changed.",
    ]
    proposal = {
        **base,
        "proposal_id": proposal_id(last_run_id, recommendation, candidate["ticker"], incumbent["ticker"]),
        "status": status,
        "recommendation": recommendation,
        "candidate": candidate,
        "incumbent": incumbent,
        "comparison": {
            "candidate_priority": candidate["review_priority"],
            "incumbent_priority": incumbent["review_priority"],
            "priority_advantage": advantage,
            "review_threshold": REVIEW_ADVANTAGE_THRESHOLD,
        },
        "projected_core": projected_core,
        "rationale": rationale,
    }
    validate_proposal(proposal, current["core"])
    return proposal


def validate_proposal(proposal: dict[str, Any], current_core: list[str]) -> None:
    normalized = normalized_roster({"version": 1, "core": current_core, "on_deck_limit": ON_DECK_SIZE})
    if not isinstance(proposal, dict) or proposal.get("schema_version") != PROPOSAL_SCHEMA_VERSION:
        raise ValueError("proposal has unsupported schema_version")
    if proposal.get("recommendation") not in VALID_RECOMMENDATIONS:
        raise ValueError("proposal has invalid recommendation")
    if proposal.get("status") not in VALID_STATUSES:
        raise ValueError("proposal has invalid status")
    if not isinstance(proposal.get("proposal_id"), str) or not proposal["proposal_id"].startswith("roster-"):
        raise ValueError("proposal has invalid proposal_id")
    parse_iso(proposal.get("generated_at"), "proposal.generated_at")
    if (proposal.get("current_roster") or {}).get("core") != normalized["core"]:
        raise ValueError("proposal current roster does not match validation roster")
    candidate = proposal.get("candidate")
    incumbent = proposal.get("incumbent")
    projected = proposal.get("projected_core")
    if not isinstance(projected, list) or len(projected) != CORE_SIZE or len(set(projected)) != CORE_SIZE:
        raise ValueError("proposal projected_core must contain 15 unique tickers")
    if proposal["recommendation"] == "insufficient_evidence":
        if candidate is not None or incumbent is not None or projected != normalized["core"] or proposal["status"] != "watching":
            raise ValueError("insufficient-evidence proposal has invalid swap fields")
        return
    if not isinstance(candidate, dict) or not isinstance(incumbent, dict):
        raise ValueError("proposal candidate and incumbent must be objects")
    candidate_ticker = candidate.get("ticker")
    incumbent_ticker = incumbent.get("ticker")
    if candidate_ticker in normalized["core"] or not isinstance(candidate_ticker, str):
        raise ValueError("proposal candidate must not already be in Core")
    if incumbent_ticker not in normalized["core"]:
        raise ValueError("proposal incumbent must be a current Core ticker")
    if proposal["recommendation"] == "review_swap":
        expected = (set(normalized["core"]) - {incumbent_ticker}) | {candidate_ticker}
        if proposal["status"] != "pending_approval" or set(projected) != expected:
            raise ValueError("review-swap proposal does not preserve one-for-one Core membership")
    elif proposal["status"] != "watching" or projected != normalized["core"]:
        raise ValueError("keep-current proposal must preserve the current roster")


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o640)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text())
    if not isinstance(payload, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return payload


def load_feed(path: Path) -> dict[str, Any]:
    feed = load_json(path)
    snapshot = feed.get("price_volume_snapshot")
    if isinstance(snapshot, str):
        snapshot_path = Path(snapshot)
        if not snapshot_path.is_absolute():
            snapshot_path = path.parent / snapshot_path
        feed = dict(feed)
        feed["price_volume_snapshot"] = load_json(snapshot_path)
    elif snapshot is not None and not isinstance(snapshot, dict):
        raise ValueError("price_volume_snapshot must be an object or JSON path")
    return feed


def record_command(args: argparse.Namespace) -> int:
    run = build_observation_run(load_feed(args.feed), args.run_id, args.captured_at)
    appended = append_observation_run(args.ledger, run)
    if not appended:
        run = next(existing for existing in load_observation_runs_locked(args.ledger) if existing["run_id"] == run["run_id"])
    if args.latest:
        write_json_atomic(args.latest, run)
    print(json.dumps({"run_id": run["run_id"], "appended": appended, "observation_count": len(run["observations"]), "ledger": str(args.ledger)}, indent=2))
    return 0


def review_command(args: argparse.Namespace) -> int:
    roster = load_json(args.roster)
    proposal = build_roster_review(load_observation_runs_locked(args.ledger), roster)
    write_json_atomic(args.out, proposal)
    print(json.dumps({"proposal_id": proposal["proposal_id"], "status": proposal["status"], "recommendation": proposal["recommendation"], "out": str(args.out)}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record", help="append one validated refresh observation run")
    record.add_argument("--feed", type=Path, required=True)
    record.add_argument("--ledger", type=Path, required=True)
    record.add_argument("--run-id", required=True)
    record.add_argument("--captured-at")
    record.add_argument("--latest", type=Path)
    record.set_defaults(func=record_command)
    review = commands.add_parser("review", help="build a read-only roster review")
    review.add_argument("--ledger", type=Path, required=True)
    review.add_argument("--roster", type=Path, required=True)
    review.add_argument("--out", type=Path, required=True)
    review.set_defaults(func=review_command)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except IncompleteRosterCoverage as exc:
        print(json.dumps({"skipped": True, "reason": str(exc)}), file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
