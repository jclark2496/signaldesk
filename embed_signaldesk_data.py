#!/usr/bin/env python3
"""Embed the current Signal Desk feed and pattern stats into its standalone HTML."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any


def javascript_json(value: Any) -> str:
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def replace_constant(html: str, name: str, value: Any) -> str:
    prefix = f"const {name} = "
    lines = html.splitlines(keepends=True)
    matches = [index for index, line in enumerate(lines) if line.startswith(prefix)]
    if len(matches) != 1:
        raise ValueError(f"expected one {name} assignment, found {len(matches)}")
    index = matches[0]
    newline = "\n" if lines[index].endswith("\n") else ""
    lines[index] = f"{prefix}{javascript_json(value)};{newline}"
    return "".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--html", type=Path, required=True)
    parser.add_argument("--feed", type=Path, required=True)
    parser.add_argument("--pattern-stats", type=Path)
    args = parser.parse_args()

    feed = json.loads(args.feed.read_text())
    html = replace_constant(args.html.read_text(), "EMBEDDED_FEED", feed)
    stats = None
    if args.pattern_stats:
        stats = json.loads(args.pattern_stats.read_text())
        html = replace_constant(html, "EMBEDDED_PATTERN_STATS", stats)

    temporary = args.html.with_name(f".{args.html.name}.embed-{os.getpid()}")
    temporary.write_text(html)
    temporary.chmod(args.html.stat().st_mode)
    temporary.replace(args.html)

    print(json.dumps({
        "html": str(args.html),
        "feed_generated_at": feed.get("generated_at"),
        "candidate_count": len(feed.get("data", {})),
        "pattern_generated_at": stats.get("generated_at") if stats else None,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
