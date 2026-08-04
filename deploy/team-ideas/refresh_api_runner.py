#!/usr/bin/env python3
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

APP_DIR = Path(os.environ.get("SIGNAL_DESK_GATEWAY_DIR", "/opt/signal.sandalsrocks.com"))
STATUS_PATH = Path(os.environ.get("SIGNAL_DESK_REFRESH_STATUS", str(APP_DIR / "refresh_status.json")))
STATUS_LOCK_PATH = Path(os.environ.get("SIGNAL_DESK_REFRESH_START_LOCK", str(STATUS_PATH.with_suffix(".start.lock"))))
LOG_DIR = Path(os.environ.get("SIGNAL_DESK_REFRESH_LOG_DIR", str(APP_DIR / "refresh_logs")))
LOCK_PATH = Path(os.environ.get("SIGNAL_DESK_REFRESH_LOCK", str(APP_DIR / "refresh.lock")))
SCRIPT = Path(os.environ.get("SIGNAL_DESK_REFRESH_SCRIPT", "/opt/signal-desk-data/run_signal_desk_refresh_vps.sh"))
WEB_DIR = Path(os.environ.get("SIGNAL_DESK_WEB_DIR", "/var/www/signal.sandalsrocks.com"))
TEAM_IDEAS_PATH = Path(os.environ.get("SIGNAL_DESK_TEAM_IDEAS", "/opt/signal-desk-data/team_ideas.json"))
TEAM_IDEAS_LOCK_PATH = Path(os.environ.get("SIGNAL_DESK_TEAM_IDEAS_LOCK", str(TEAM_IDEAS_PATH.with_suffix(".lock"))))
LIMIT = os.environ.get("SIGNAL_DESK_REFRESH_LIMIT", "20")
TIMEOUT = int(os.environ.get("SIGNAL_DESK_REFRESH_TIMEOUT", "600"))
MAX_ATTEMPTS = int(os.environ.get("SIGNAL_DESK_TEAM_IDEA_MAX_ATTEMPTS", "3"))


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json_atomic(path: Path, payload: dict, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n")
    if mode is not None:
        os.chmod(tmp, mode)
    tmp.replace(path)


@contextlib.contextmanager
def status_transaction():
    STATUS_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with STATUS_LOCK_PATH.open("a+") as lock_file:
        os.chmod(STATUS_LOCK_PATH, 0o640)
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def write_status(payload: dict, expected_run_id: str | None = None) -> bool:
    with status_transaction():
        if expected_run_id:
            try:
                current = json.loads(STATUS_PATH.read_text())
            except Exception:
                return False
            if current.get("run_id") != expected_run_id:
                return False
        write_json_atomic(STATUS_PATH, payload)
        return True


def read_team_ideas() -> dict:
    if not TEAM_IDEAS_PATH.exists():
        return {"version": 1, "updated_at": None, "ideas": []}
    payload = json.loads(TEAM_IDEAS_PATH.read_text())
    if not isinstance(payload, dict) or not isinstance(payload.get("ideas", []), list):
        raise ValueError("Team Ideas store is invalid")
    payload.setdefault("version", 1)
    payload.setdefault("ideas", [])
    return payload


def write_team_ideas(payload: dict) -> None:
    payload["updated_at"] = now()
    write_json_atomic(TEAM_IDEAS_PATH, payload, 0o640)


@contextlib.contextmanager
def team_ideas_transaction():
    TEAM_IDEAS_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with TEAM_IDEAS_LOCK_PATH.open("a+") as lock_file:
        os.chmod(TEAM_IDEAS_LOCK_PATH, 0o640)
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def mark_queued_as_analyzing() -> list[str]:
    with team_ideas_transaction():
        store = read_team_ideas()
        changed = False
        tickers = []
        for idea in store["ideas"]:
            ticker = str(idea.get("ticker") or "").upper()
            if not ticker:
                continue
            tickers.append(ticker)
            if idea.get("status") in {"queued", "data_unavailable", "error"}:
                idea["status"] = "analyzing"
                idea["error"] = None
                changed = True
        if changed:
            write_team_ideas(store)
    return tickers


def read_feed() -> dict:
    try:
        return json.loads((WEB_DIR / "signals.json").read_text())
    except Exception:
        return {}


def idea_is_in_feed(idea: dict, feed: dict) -> bool:
    ticker = str(idea.get("ticker") or "").upper()
    candidate = (feed.get("data") or {}).get(ticker) or {}
    metadata = candidate.get("teamIdea") or {}
    if not candidate or str(metadata.get("ticker") or "").upper() != ticker:
        return False
    requested_at = idea.get("updated_at")
    return not requested_at or metadata.get("updated_at") == requested_at


def pending_tickers(feed: dict) -> list[str]:
    store = read_team_ideas()
    active = {str(idea.get("ticker") or "").upper(): idea for idea in store["ideas"] if idea.get("ticker")}
    pending = {
        ticker
        for ticker, idea in active.items()
        if idea.get("status") in {"queued", "analyzing"} and not idea_is_in_feed(idea, feed)
    }
    feed_team_tickers = {
        str(ticker).upper()
        for ticker, candidate in (feed.get("data") or {}).items()
        if candidate.get("teamIdea")
    }
    pending.update(feed_team_tickers - set(active))
    return sorted(pending)


def sync_team_idea_results(feed: dict, pipeline_ok: bool) -> dict:
    with team_ideas_transaction():
        store = read_team_ideas()
        generated_at = feed.get("generated_at")
        data = feed.get("data") or {}
        counts = {"analyzed": 0, "data_unavailable": 0, "error": 0}
        for idea in store["ideas"]:
            if idea.get("status") != "analyzing":
                continue
            ticker = str(idea.get("ticker") or "").upper()
            candidate = data.get(ticker) or {}
            if idea_is_in_feed(idea, feed):
                idea["status"] = "analyzed"
                idea["analyzed_at"] = generated_at or now()
                idea["error"] = None
                idea["analysis"] = {
                    "score": candidate.get("score"),
                    "rec_class": candidate.get("recClass"),
                    "desk_call": candidate.get("recLine"),
                    "active_buy_allowed": bool((candidate.get("quality_gate") or {}).get("active_buy_allowed")),
                    "generated_at": generated_at,
                }
                counts["analyzed"] += 1
            elif pipeline_ok:
                idea["status"] = "data_unavailable"
                idea["analysis"] = None
                idea["error"] = "No complete market-data record was available for this ticker."
                counts["data_unavailable"] += 1
            else:
                idea["status"] = "error"
                idea["analysis"] = None
                idea["error"] = "The market-data refresh failed before analysis completed."
                counts["error"] += 1
        write_team_ideas(store)
    return counts


def log_tail(path: Path, lines: int = 80) -> str:
    if not path.exists():
        return ""
    text = path.read_text(errors="replace")
    return "\n".join(text.splitlines()[-lines:])


def read_feed_summary() -> dict:
    feed = read_feed()
    if not feed:
        return {"feed_error": "signals.json is unavailable"}
    return {
        "feed_version": feed.get("version"),
        "feed_generated_at": feed.get("generated_at"),
        "default_list": feed.get("default_list"),
        "default_ticker": feed.get("default_ticker"),
        "candidate_count": len(feed.get("data", {})),
        "team_idea_count": sum(1 for item in feed.get("data", {}).values() if item.get("teamIdea")),
        "chart_series_records": sum(1 for item in feed.get("data", {}).values() if item.get("intraday", {}).get("series")),
    }


def run_pipeline(log_path: Path, attempt: int) -> subprocess.CompletedProcess:
    cmd = ["/usr/bin/flock", "-n", str(LOCK_PATH), str(SCRIPT), str(LIMIT)]
    with log_path.open("a") as log:
        log.write(f"[{now()}] attempt {attempt}: starting {' '.join(cmd)}\n")
        log.flush()
        return subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, text=True, timeout=TIMEOUT)


def main() -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    run_id = os.environ.get("SIGNAL_DESK_REFRESH_RUN_ID") or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path = LOG_DIR / f"refresh_{run_id}.log"
    base = {
        "run_id": run_id,
        "status": "running",
        "started_at": os.environ.get("SIGNAL_DESK_REFRESH_STARTED_AT") or now(),
        "pid": os.getpid(),
        "source": "runner",
        "log_path": str(log_path),
    }
    if not write_status(base, run_id):
        return 1
    attempts = 0
    proc: subprocess.CompletedProcess | None = None
    pending: list[str] = []
    try:
        while attempts < MAX_ATTEMPTS:
            attempts += 1
            requested = mark_queued_as_analyzing()
            if not write_status({**base, "attempt": attempts, "requested_tickers": requested}, run_id):
                return 1
            proc = run_pipeline(log_path, attempts)
            if proc.returncode != 0:
                break
            feed = read_feed()
            pending = pending_tickers(feed)
            if not pending:
                time.sleep(1.0)
                pending = pending_tickers(read_feed())
            if not pending:
                break
            with log_path.open("a") as log:
                log.write(f"[{now()}] queued during refresh; retrying for {', '.join(pending)}\n")
        pipeline_ok = bool(proc and proc.returncode == 0)
        feed = read_feed()
        idea_counts = sync_team_idea_results(feed, pipeline_ok)
        status = "ok" if pipeline_ok else "error"
        payload = {
            **base,
            "status": status,
            "finished_at": now(),
            "exit_code": proc.returncode if proc else 1,
            "attempts": attempts,
            "pending_after_attempts": pending,
            "team_ideas": idea_counts,
            "log_tail": log_tail(log_path),
            **read_feed_summary(),
        }
        write_status(payload, run_id)
        return payload["exit_code"]
    except subprocess.TimeoutExpired:
        feed = read_feed()
        idea_counts = sync_team_idea_results(feed, False)
        payload = {
            **base,
            "status": "error",
            "finished_at": now(),
            "exit_code": 124,
            "attempts": attempts,
            "error": f"refresh timed out after {TIMEOUT}s",
            "team_ideas": idea_counts,
            "log_tail": log_tail(log_path),
            **read_feed_summary(),
        }
        write_status(payload, run_id)
        return 124
    except Exception as exc:  # noqa: BLE001
        try:
            idea_counts = sync_team_idea_results(read_feed(), False)
        except Exception:
            idea_counts = {"analyzed": 0, "data_unavailable": 0, "error": 0}
        payload = {
            **base,
            "status": "error",
            "finished_at": now(),
            "exit_code": 1,
            "attempts": attempts,
            "error": str(exc),
            "team_ideas": idea_counts,
            "log_tail": log_tail(log_path),
            **read_feed_summary(),
        }
        write_status(payload, run_id)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
