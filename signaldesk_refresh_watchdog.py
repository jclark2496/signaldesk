#!/usr/bin/env python3
"""Deterministic SignalDesk refresh and publication health monitor."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


SCHEMA_VERSION = 1
NEW_YORK = ZoneInfo("America/New_York")
EXPECTED_CANDIDATES = 20
EXPECTED_CORE = 15
EXPECTED_ON_DECK = 5
REFRESH_GRACE_TIME = time(17, 30)


def parse_timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} timestamp is required")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def latest_expected_refresh_deadline(now: datetime) -> datetime:
    local_now = now.astimezone(NEW_YORK)
    day = local_now.date()
    if local_now.weekday() >= 5 or local_now.timetz().replace(tzinfo=None) < REFRESH_GRACE_TIME:
        day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return datetime.combine(day, REFRESH_GRACE_TIME, tzinfo=NEW_YORK).astimezone(timezone.utc)


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def evaluate_refresh_health(
    runtime_feed: dict[str, Any],
    published_feed: dict[str, Any],
    refresh_summary: dict[str, Any],
    service_state: dict[str, str],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    blocked: list[str] = []
    degraded: list[str] = []

    if service_state.get("Type") != "oneshot":
        blocked.append("refresh_service_contract_invalid")
    if service_state.get("ActiveState") not in {"active", "activating"}:
        if service_state.get("Result") != "success" or service_state.get("ExecMainStatus") != "0":
            blocked.append("refresh_service_failed")

    runtime_generated = parse_timestamp(runtime_feed.get("generated_at"), "runtime feed generated_at")
    published_generated = parse_timestamp(published_feed.get("generated_at"), "published feed generated_at")
    expected_deadline = latest_expected_refresh_deadline(current)
    if runtime_generated < expected_deadline:
        blocked.append("refresh_deadline_missed")

    if canonical_hash(runtime_feed) != canonical_hash(published_feed) or runtime_generated != published_generated:
        blocked.append("published_feed_mismatch")

    data = runtime_feed.get("data")
    roster = runtime_feed.get("desk_roster")
    if not isinstance(data, dict) or not isinstance(roster, dict):
        blocked.append("feed_contract_invalid")
        data = {}
        roster = {}
    raw_core = roster.get("core")
    core: list[Any] = raw_core if isinstance(raw_core, list) else []
    core_rows = [ticker for ticker, row in data.items() if isinstance(row, dict) and row.get("desk_lane") == "core"]
    on_deck_rows = [ticker for ticker, row in data.items() if isinstance(row, dict) and row.get("desk_lane") == "on_deck"]
    if (
        len(data) != EXPECTED_CANDIDATES
        or len(core) != EXPECTED_CORE
        or len(set(core)) != EXPECTED_CORE
        or set(core_rows) != set(core)
        or len(on_deck_rows) != EXPECTED_ON_DECK
        or roster.get("on_deck_limit") != EXPECTED_ON_DECK
        or roster.get("missing_core") not in (None, [])
    ):
        blocked.append("desk_roster_incomplete")

    integrity_blocked: dict[str, list[str]] = {}
    active_bypass: list[str] = []
    overlap: list[str] = []
    for ticker, row in data.items():
        if not isinstance(row, dict):
            blocked.append("feed_contract_invalid")
            continue
        raw_integrity = row.get("data_integrity")
        integrity: dict[str, Any] = raw_integrity if isinstance(raw_integrity, dict) else {}
        raw_quality_gate = row.get("quality_gate")
        quality_gate: dict[str, Any] = raw_quality_gate if isinstance(raw_quality_gate, dict) else {}
        if not integrity.get("trade_ready"):
            integrity_blocked[ticker] = [str(value) for value in (integrity.get("blockers") or [])]
        if quality_gate.get("active_buy_allowed") and not integrity.get("trade_ready"):
            active_bypass.append(ticker)
        lists = set(row.get("list") or [])
        if "on_deck" in lists and lists & {"day", "swing"}:
            overlap.append(ticker)
    if integrity_blocked:
        degraded.append("symbol_integrity_blocked")
    if active_bypass:
        blocked.append("active_guidance_bypasses_integrity")
    if overlap:
        blocked.append("on_deck_trade_list_overlap")

    if refresh_summary.get("ok") is not True:
        blocked.append("refresh_summary_failed")
    summary_generated = parse_timestamp(refresh_summary.get("generated_at"), "refresh summary generated_at")
    if abs((summary_generated - runtime_generated).total_seconds()) > 300:
        blocked.append("refresh_summary_mismatch")
    if refresh_summary.get("candidate_count") != len(data):
        blocked.append("refresh_summary_mismatch")
    if refresh_summary.get("errors"):
        blocked.append("refresh_errors")
    if refresh_summary.get("warnings"):
        degraded.append("refresh_warnings")

    issues = list(dict.fromkeys([*blocked, *degraded]))
    status = "blocked" if blocked else "degraded" if degraded else "healthy"
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": current.isoformat(),
        "status": status,
        "issues": issues,
        "expected_refresh_deadline": expected_deadline.isoformat(),
        "feed_generated_at": runtime_generated.isoformat(),
        "candidate_count": len(data),
        "integrity_blocked": integrity_blocked,
        "active_guidance_bypass": sorted(active_bypass),
        "on_deck_trade_list_overlap": sorted(overlap),
        "refresh_warnings": list(refresh_summary.get("warnings") or []),
        "refresh_errors": list(refresh_summary.get("errors") or []),
        "service": service_state,
    }


def load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def latest_refresh_summary(runs_dir: Path) -> Path:
    paths = sorted(runs_dir.glob("refresh_*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not paths:
        raise ValueError("no refresh summary exists")
    return paths[0]


def read_service_state(service: str) -> dict[str, str]:
    result = subprocess.run(
        ["systemctl", "show", service, "--property=Type,Result,ExecMainStatus,ActiveState,SubState"],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        raise ValueError(f"cannot read service state: {result.stderr.strip()}")
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-feed", type=Path, default=Path("/opt/signal-desk-data/signals.json"))
    parser.add_argument("--published-feed", type=Path, default=Path("/var/www/signal.sandalsrocks.com/signals.json"))
    parser.add_argument("--runs-dir", type=Path, default=Path("/opt/signal-desk-data/runs"))
    parser.add_argument("--service", default="signal-desk-refresh.service")
    parser.add_argument("--quiet-healthy", action="store_true")
    args = parser.parse_args()
    try:
        report = evaluate_refresh_health(
            load_json(args.runtime_feed),
            load_json(args.published_feed),
            load_json(latest_refresh_summary(args.runs_dir)),
            read_service_state(args.service),
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        report = {
            "schema_version": SCHEMA_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "status": "blocked",
            "issues": ["watchdog_input_invalid"],
            "error": str(exc)[:500],
        }
    if not (args.quiet_healthy and report["status"] == "healthy"):
        print(json.dumps(report, indent=2, sort_keys=True))
    return {"healthy": 0, "degraded": 1, "blocked": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
