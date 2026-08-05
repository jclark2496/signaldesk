#!/usr/bin/env python3
"""Validate and apply one explicitly approved Signal Desk Core roster swap."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from roster_review import MIN_DISTINCT_SESSIONS, REVIEW_ADVANTAGE_THRESHOLD, RUN_ID_RE, load_json, normalized_roster, parse_iso, proposal_id, validate_proposal

AUDIT_SCHEMA_VERSION = 1
APPROVER_RE = re.compile(r"^[A-Za-z0-9_.@:-]{1,80}$")
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.-]{0,9}$")


def canonical_json(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def payload_hash(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload)).hexdigest()


def approved_ticker(value: str, field: str) -> str:
    if not isinstance(value, str) or not TICKER_RE.fullmatch(value):
        raise ValueError(f"expected {field} must be an uppercase ticker")
    return value


def build_change(
    proposal: dict[str, Any],
    expected_proposal_id: str,
    expected_candidate: str,
    expected_incumbent: str,
    approved_by: str,
) -> dict[str, Any]:
    proposal_roster = normalized_roster(proposal.get("current_roster") or {})
    validate_proposal(proposal, proposal_roster["core"])
    if proposal.get("recommendation") != "review_swap" or proposal.get("status") != "pending_approval":
        raise ValueError("proposal must be a pending review_swap")

    history = proposal.get("history")
    if not isinstance(history, dict):
        raise ValueError("proposal history is missing")
    distinct_sessions = history.get("distinct_sessions")
    minimum_sessions = history.get("minimum_distinct_sessions")
    if isinstance(distinct_sessions, bool) or not isinstance(distinct_sessions, int) or minimum_sessions != MIN_DISTINCT_SESSIONS or distinct_sessions < MIN_DISTINCT_SESSIONS:
        raise ValueError("proposal does not have sufficient distinct-session evidence")

    candidate_summary = proposal.get("candidate")
    incumbent_summary = proposal.get("incumbent")
    if not isinstance(candidate_summary, dict) or candidate_summary.get("eligible") is not True or candidate_summary.get("current_on_deck") is not True:
        raise ValueError("proposal candidate is not an eligible current On Deck name")
    if not isinstance(incumbent_summary, dict) or incumbent_summary.get("eligible") is not True:
        raise ValueError("proposal incumbent is not eligible for comparison")

    comparison = proposal.get("comparison")
    if not isinstance(comparison, dict):
        raise ValueError("proposal comparison is missing")
    advantage = comparison.get("priority_advantage")
    threshold = comparison.get("review_threshold")
    valid_advantage = isinstance(advantage, (int, float)) and not isinstance(advantage, bool) and math.isfinite(advantage)
    if not valid_advantage or threshold != REVIEW_ADVANTAGE_THRESHOLD or advantage < REVIEW_ADVANTAGE_THRESHOLD:
        raise ValueError("proposal advantage does not meet the review threshold")

    candidate = candidate_summary.get("ticker")
    incumbent = incumbent_summary.get("ticker")
    expected_candidate = approved_ticker(expected_candidate, "candidate")
    expected_incumbent = approved_ticker(expected_incumbent, "incumbent")
    if proposal.get("proposal_id") != expected_proposal_id:
        raise ValueError("proposal approval does not match proposal_id")
    if candidate != expected_candidate:
        raise ValueError("candidate approval does not match proposal")
    if incumbent != expected_incumbent:
        raise ValueError("incumbent approval does not match proposal")
    if not isinstance(approved_by, str) or not APPROVER_RE.fullmatch(approved_by):
        raise ValueError("approved_by must identify the human approver")

    source_last_run_id = proposal.get("source_last_run_id")
    if not isinstance(source_last_run_id, str) or not RUN_ID_RE.fullmatch(source_last_run_id):
        raise ValueError("proposal source_last_run_id is invalid")
    expected_id = proposal_id(source_last_run_id, "review_swap", candidate, incumbent)
    if proposal.get("proposal_id") != expected_id:
        raise ValueError("proposal_id does not match proposal contents")

    core_after = list(proposal_roster["core"])
    core_after[core_after.index(incumbent)] = candidate
    if set(core_after) != set(proposal["projected_core"]):
        raise ValueError("proposal projected Core does not match the deterministic replacement")
    roster_after = {**proposal_roster, "core": core_after}
    proposal_digest = payload_hash(proposal)
    before_digest = payload_hash(proposal_roster)
    after_digest = payload_hash(roster_after)
    change_id = "roster-change-" + hashlib.sha256(f"{proposal_digest}|{before_digest}|{after_digest}".encode("utf-8")).hexdigest()[:16]
    return {
        "change_id": change_id,
        "proposal_id": proposal["proposal_id"],
        "proposal_hash": proposal_digest,
        "source_last_run_id": proposal["source_last_run_id"],
        "candidate": candidate,
        "incumbent": incumbent,
        "approved_by": approved_by,
        "roster_before": proposal_roster,
        "roster_after": roster_after,
        "roster_before_hash": before_digest,
        "roster_after_hash": after_digest,
    }


def load_audit_events(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    events = []
    seen = set()
    for line_number, raw in enumerate(path.read_text().splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid roster audit JSON on line {line_number}") from exc
        if not isinstance(event, dict) or event.get("schema_version") != AUDIT_SCHEMA_VERSION or event.get("event") not in {"planned", "applied"}:
            raise ValueError(f"invalid roster audit event on line {line_number}")
        event_key = (event.get("change_id"), event["event"])
        if not isinstance(event_key[0], str) or event_key in seen:
            raise ValueError(f"duplicate or invalid roster audit event on line {line_number}")
        seen.add(event_key)
        events.append(event)
    return events


def audit_event(change: dict[str, Any], event: str, timestamp: str, recovered: bool = False) -> dict[str, Any]:
    return {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "event": event,
        "recorded_at": timestamp,
        "recovered": recovered,
        **{key: value for key, value in change.items() if key not in {"roster_before", "roster_after"}},
        "core_before": change["roster_before"]["core"],
        "core_after": change["roster_after"]["core"],
    }


def append_audit_event(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as ledger:
        ledger.write(canonical_json(event).decode("utf-8") + "\n")
        ledger.flush()
        os.fsync(ledger.fileno())
    os.chmod(path, 0o640)


def write_roster_atomic(path: Path, roster: dict[str, Any]) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(roster, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def result_payload(change: dict[str, Any], status: str, apply: bool) -> dict[str, Any]:
    return {
        "status": status,
        "apply_requested": apply,
        "change_id": change["change_id"],
        "proposal_id": change["proposal_id"],
        "candidate": change["candidate"],
        "incumbent": change["incumbent"],
        "approved_by": change["approved_by"],
        "roster_before_hash": change["roster_before_hash"],
        "roster_after_hash": change["roster_after_hash"],
        "core_before": change["roster_before"]["core"],
        "core_after": change["roster_after"]["core"],
    }


def execute_swap(
    *,
    proposal_path: Path,
    roster_path: Path,
    audit_path: Path,
    expected_proposal_id: str,
    expected_candidate: str,
    expected_incumbent: str,
    approved_by: str,
    apply: bool = False,
    now: str,
) -> dict[str, Any]:
    parse_iso(now, "recorded_at")
    proposal = load_json(proposal_path)
    change = build_change(proposal, expected_proposal_id, expected_candidate, expected_incumbent, approved_by)

    if not apply:
        current = normalized_roster(load_json(roster_path))
        if current != change["roster_before"]:
            raise ValueError("current roster drifted from the proposal")
        return result_payload(change, "ready", False)

    audit_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = audit_path.with_suffix(audit_path.suffix + ".lock")
    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            current = normalized_roster(load_json(roster_path))
            events = load_audit_events(audit_path)
            matching = [event for event in events if event.get("change_id") == change["change_id"]]
            for event in matching:
                for field in ["proposal_id", "proposal_hash", "candidate", "incumbent", "approved_by", "roster_before_hash", "roster_after_hash"]:
                    if event.get(field) != change[field]:
                        raise ValueError("roster audit contains a conflicting change record")
                if event.get("core_before") != change["roster_before"]["core"] or event.get("core_after") != change["roster_after"]["core"]:
                    raise ValueError("roster audit contains conflicting Core membership")
            planned = next((event for event in matching if event["event"] == "planned"), None)
            applied = next((event for event in matching if event["event"] == "applied"), None)

            if current == change["roster_after"]:
                if applied:
                    return result_payload(change, "already_applied", True)
                if planned:
                    append_audit_event(audit_path, audit_event(change, "applied", now, recovered=True))
                    return result_payload(change, "already_applied", True)
                raise ValueError("current roster drifted to the proposed result without audit evidence")
            if current != change["roster_before"]:
                raise ValueError("current roster drifted from the proposal")
            if applied:
                raise ValueError("roster audit says applied but current roster does not match")

            if not planned:
                append_audit_event(audit_path, audit_event(change, "planned", now))
            write_roster_atomic(roster_path, change["roster_after"])
            append_audit_event(audit_path, audit_event(change, "applied", now))
            return result_payload(change, "applied", True)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proposal", type=Path, required=True)
    parser.add_argument("--roster", type=Path, required=True)
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--proposal-id", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--incumbent", required=True)
    parser.add_argument("--approved-by", required=True)
    parser.add_argument("--apply", action="store_true", help="apply the validated swap; the default is a read-only dry-run")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = execute_swap(
            proposal_path=args.proposal,
            roster_path=args.roster,
            audit_path=args.audit,
            expected_proposal_id=args.proposal_id,
            expected_candidate=args.candidate,
            expected_incumbent=args.incumbent,
            approved_by=args.approved_by,
            apply=args.apply,
            now=datetime.now(timezone.utc).isoformat(),
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, **result}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
