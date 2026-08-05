#!/usr/bin/env python3
"""Publish a validated, read-only SignalDesk Operator brief sidecar."""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from signaldesk_operator import validate_daily_brief, validate_operator_context


def _load_object(path: Path, label: str) -> dict:
    try:
        value = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} is unreadable or invalid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def build_publication(context_path: Path, brief_path: Path, status_path: Path, published_at: str) -> dict:
    context = _load_object(context_path, "operator context")
    brief = _load_object(brief_path, "daily desk brief")
    status = _load_object(status_path, "operator status")
    validate_operator_context(context)
    validate_daily_brief(brief, context)
    if status.get("status") != "success":
        raise ValueError("operator status is not successful")
    if status.get("daily_desk_brief") != "published":
        raise ValueError("operator status does not report a published daily brief")
    if status.get("context_id") != context.get("context_id"):
        raise ValueError("operator status context does not match the validated context")
    if brief.get("context_id") != context.get("context_id"):
        raise ValueError("daily brief context does not match the validated context")
    try:
        parsed = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("published_at must be a timezone-aware ISO timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError("published_at must be timezone-aware")
    return {
        "schema_version": 1,
        "published_at": published_at,
        "source": "signaldesk-operator",
        "context_id": context["context_id"],
        "feed_generated_at": brief["generated_at"],
        "operator_status": {
            "daily_desk_brief": status["daily_desk_brief"],
            "roster_analysis": status.get("roster_analysis", "unavailable"),
        },
        "brief": brief,
    }


def write_atomic(path: Path, payload: dict) -> None:
    if path.name != "operator_brief.json":
        raise ValueError("output filename must be operator_brief.json")
    if not path.parent.is_dir():
        raise ValueError("output directory must already exist")
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(payload, handle, allow_nan=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
        directory_descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description="Publish a validated SignalDesk Operator brief")
    value.add_argument("--context", type=Path, required=True)
    value.add_argument("--brief", type=Path, required=True)
    value.add_argument("--status", type=Path, required=True)
    value.add_argument("--output", type=Path, required=True)
    value.add_argument("--published-at", default=None)
    return value


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    published_at = args.published_at or datetime.now(timezone.utc).isoformat()
    try:
        payload = build_publication(args.context, args.brief, args.status, published_at)
        write_atomic(args.output, payload)
    except (OSError, ValueError) as exc:
        print(f"signaldesk-operator-publish: {exc}", file=os.sys.stderr)
        return 2
    print(json.dumps({"output": str(args.output), "context_id": payload["context_id"], "feed_generated_at": payload["feed_generated_at"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
