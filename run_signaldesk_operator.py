#!/usr/bin/env python3
"""Command-line entry point for the bounded SignalDesk model adapter."""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from signaldesk_operator import (
    ModelAdapterError,
    bounded_env_float,
    bounded_env_int,
    run_model_adapter,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the SignalDesk model adapter")
    parser.add_argument("--context", type=Path, required=True)
    parser.add_argument("--daily-prompt", type=Path, required=True)
    parser.add_argument("--roster-prompt", type=Path, required=True)
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--status", type=Path, required=True)
    parser.add_argument("--generated-at", default=None)
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
    )
    parser.add_argument(
        "--max-output-bytes",
        type=int,
        default=None,
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="adapter command followed by its fixed arguments; the prompt is appended",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        timeout_default = bounded_env_float(
            "OPERATOR_TIMEOUT_SECONDS", 180.0, minimum=1.0, maximum=600.0
        )
        output_default = bounded_env_int(
            "OPERATOR_MAX_OUTPUT_BYTES", 64_000, minimum=1, maximum=1_000_000
        )
    except ValueError as exc:
        from sys import stderr
        print(f"signaldesk-operator: configuration error: {exc}", file=stderr)
        return 2

    parser = argument_parser()
    parser.set_defaults(timeout=timeout_default, max_output_bytes=output_default)
    args = parser.parse_args(argv)
    command = list(args.command)
    if command and command[0] == "--":
        command.pop(0)
    try:
        status = run_model_adapter(
            context_path=args.context,
            daily_prompt_path=args.daily_prompt,
            roster_prompt_path=args.roster_prompt,
            artifact_dir=args.artifact_dir,
            status_path=args.status,
            command=command,
            generated_at=args.generated_at or utc_now(),
            timeout=args.timeout,
            max_output_bytes=args.max_output_bytes,
            dry_run=args.dry_run,
        )
    except ModelAdapterError as exc:
        print(json.dumps({"status": "failed", "error_code": exc.code}, sort_keys=True))
        return 2
    print(json.dumps(status, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
