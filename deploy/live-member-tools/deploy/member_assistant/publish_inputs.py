#!/usr/bin/env python3
"""Validate and atomically stage the exact JSON inputs exposed to member tools."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import grp
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_SOURCE_BYTES = 25 * 1024 * 1024


class PublishError(ValueError):
    """A source snapshot failed the publication contract."""


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _secure_json_read(path: Path, allowed_source_uids: set[int]) -> tuple[dict[str, Any], bytes]:
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PublishError("source must be a regular file")
        if info.st_uid not in allowed_source_uids:
            raise PublishError("source owner is not allowlisted")
        if info.st_mode & stat.S_IWOTH:
            raise PublishError("source must not be world writable")
        if info.st_size > MAX_SOURCE_BYTES:
            raise PublishError("source exceeds the size limit")
        raw = os.read(fd, info.st_size + 1)
        if len(raw) != info.st_size:
            raise PublishError("source changed while being read")
        payload = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except PublishError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise PublishError("source is unavailable or malformed") from exc
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(payload, dict):
        raise PublishError("source root must be a JSON object")
    return payload, raw


def _validate_shape(payload: dict[str, Any], kind: str) -> str | None:
    if kind == "signals":
        if not isinstance(payload.get("data"), dict):
            raise PublishError("signals snapshot requires a data object")
        regime = payload.get("market_regime")
        if not isinstance(regime, dict) or not isinstance(regime.get("data_integrity"), dict):
            raise PublishError("signals snapshot requires feed integrity metadata")
        generated_at = payload.get("generated_at")
        if _parse_time(generated_at) is None:
            raise PublishError("signals snapshot requires a valid generated_at timestamp")
        return generated_at
    if kind == "team_ideas":
        if not isinstance(payload.get("ideas"), list):
            raise PublishError("team ideas snapshot requires an ideas array")
        updated_at = payload.get("updated_at")
        if updated_at is not None and _parse_time(updated_at) is None:
            raise PublishError("team ideas updated_at must be a timestamp")
        return updated_at
    raise PublishError("unknown snapshot kind")


def publish_snapshot(
    source: str | Path,
    destination: str | Path,
    *,
    kind: str,
    allowed_source_uids: set[int],
    output_uid: int | None = None,
    output_gid: int | None = None,
) -> dict[str, Any]:
    source = Path(source)
    destination = Path(destination)
    payload, source_raw = _secure_json_read(source, allowed_source_uids)
    generation = _validate_shape(payload, kind)

    if destination.exists() and generation:
        previous, _ = _secure_json_read(destination, {destination.stat().st_uid})
        previous_generation = previous.get("generated_at" if kind == "signals" else "updated_at")
        previous_time = _parse_time(previous_generation)
        candidate_time = _parse_time(generation)
        if previous_time and candidate_time and candidate_time < previous_time:
            raise PublishError("snapshot generation moved backwards")

    encoded = (json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode()
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb", closefd=True) as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o640)
        if output_uid is not None or output_gid is not None:
            os.chown(temporary, -1 if output_uid is None else output_uid, -1 if output_gid is None else output_gid)
        os.replace(temporary, destination)
        directory_fd = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)

    return {
        "kind": kind,
        "generated_at": generation,
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "source_sha256": hashlib.sha256(source_raw).hexdigest(),
        "bytes": len(encoded),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--signals-source", default="/opt/signal-desk-data/signals.json")
    parser.add_argument("--team-ideas-source", default="/opt/signal-desk-data/team_ideas.json")
    parser.add_argument("--destination", default="/var/lib/signaldesk-member-input")
    parser.add_argument("--source-user", action="append", default=["signaldesk"])
    parser.add_argument("--output-group", default="signaldesk-member-tools")
    args = parser.parse_args()

    allowed_uids = {0}
    for name in args.source_user:
        try:
            allowed_uids.add(pwd.getpwnam(name).pw_uid)
        except KeyError:
            continue
    output_gid = grp.getgrnam(args.output_group).gr_gid
    destination = Path(args.destination)
    destination.mkdir(parents=True, exist_ok=True, mode=0o750)
    os.chown(destination, 0, output_gid)
    os.chmod(destination, 0o750)

    results = [
        publish_snapshot(
            args.signals_source,
            destination / "signals.json",
            kind="signals",
            allowed_source_uids=allowed_uids,
            output_uid=0,
            output_gid=output_gid,
        ),
        publish_snapshot(
            args.team_ideas_source,
            destination / "team_ideas.json",
            kind="team_ideas",
            allowed_source_uids=allowed_uids,
            output_uid=0,
            output_gid=output_gid,
        ),
    ]
    for result in results:
        print(f"published {result['kind']} bytes={result['bytes']} sha256={result['sha256']}")


if __name__ == "__main__":
    main()
