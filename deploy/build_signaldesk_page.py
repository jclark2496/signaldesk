#!/usr/bin/env python3
"""Build the Signal Desk page by embedding a frozen feed into the pinned UI.

The page source is web/index.html at 6b4cbeca (UI 2.33.4-week).
The feed and pattern stats are the payload already embedded in
307c84e's web/index.html. This script copies those JSON bytes into a
temporary directory and runs that commit's embed_signaldesk_data.py.
It does not write signals.json or pattern_stats.json into the repo,
and it does not publish anything.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


PAGE_SOURCE = "6b4cbeca98b97061707f1a42789bf4d05871d319"
FEED_SOURCE = "307c84edd7e1173923ae0f2f672249481438ea83"
PAGE_UI_VERSION = "2.33.4-week"
FROZEN_UI_VERSION = "2.29.1-week"
FEED_GENERATED_AT = "2026-10-03T03:31:07.959437+00:00"
STATS_GENERATED_AT = "2026-10-03T03:31:19.633620+00:00"
CANDIDATE_COUNT = 36
PUBLISH_PATH = "/var/www/signal.sandalsrocks.com/index.html"

EMBED_NAMES = ("EMBEDDED_FEED", "EMBEDDED_PATTERN_STATS")
REPO_ROOT = Path(__file__).resolve().parents[1]


def fail(message: str) -> None:
    raise SystemExit(message)


def read_html(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def assignment_lines(html: str, name: str) -> list[str]:
    prefix = f"const {name} = "
    return [line for line in html.splitlines() if line.startswith(prefix)]


def assignment_raw(html: str, name: str) -> str:
    matches = assignment_lines(html, name)
    if len(matches) != 1:
        fail(f"expected one {name} assignment, found {len(matches)}")
    raw = matches[0][len(f"const {name} = ") :]
    if not raw.endswith(";"):
        fail(f"{name} assignment does not end with a semicolon")
    return raw[:-1]


def assignment_value(html: str, name: str) -> Any:
    raw = assignment_raw(html, name)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        fail(f"{name} is not JSON: {exc}")


def ui_version(html: str) -> str:
    matches = assignment_lines(html, "UI_VERSION")
    if len(matches) != 1:
        fail(f"expected one UI_VERSION assignment, found {len(matches)}")
    raw = matches[0][len("const UI_VERSION = ") :]
    if not (raw.startswith('"') and raw.endswith('";')):
        fail("UI_VERSION assignment is not a quoted string")
    return raw[1:-2]


def without_embeds(html: str) -> str:
    prefixes = tuple(f"const {name} = " for name in EMBED_NAMES)
    chunks: list[str] = []
    for line in html.splitlines(keepends=True):
        if line.startswith(prefixes):
            chunks.append("<<embed>>\n")
        else:
            chunks.append(line)
    return "".join(chunks)


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def refuse_repo_output(path: Path) -> None:
    resolved = path.resolve()
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        fail("refusing to write the built page inside the repository")


def embed_frozen_payload(
    page_html: Path,
    frozen_html: Path,
    embed_script: Path,
    out: Path,
) -> dict[str, Any]:
    """Copy the pinned page and replace its two embed lines from the frozen payload."""
    if page_html.resolve() == frozen_html.resolve():
        fail("page source and frozen feed HTML are the same file")
    refuse_repo_output(out)
    if not embed_script.is_file():
        fail(f"embed script is missing: {embed_script}")

    page_text = read_html(page_html)
    frozen_text = read_html(frozen_html)
    feed_raw = assignment_raw(frozen_text, "EMBEDDED_FEED")
    stats_raw = assignment_raw(frozen_text, "EMBEDDED_PATTERN_STATS")
    frozen_feed = json.loads(feed_raw)
    frozen_stats = json.loads(stats_raw)

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page_text, encoding="utf-8")

    with tempfile.TemporaryDirectory(prefix="signaldesk-feed-") as tmp:
        feed_path = Path(tmp) / "feed.json"
        stats_path = Path(tmp) / "pattern.json"
        feed_path.write_bytes(feed_raw.encode("utf-8"))
        stats_path.write_bytes(stats_raw.encode("utf-8"))
        if feed_path.read_bytes() != feed_raw.encode("utf-8"):
            fail("feed bytes changed before embed")
        if stats_path.read_bytes() != stats_raw.encode("utf-8"):
            fail("pattern stats bytes changed before embed")
        result = subprocess.run(
            [
                sys.executable,
                str(embed_script),
                "--html",
                str(out),
                "--feed",
                str(feed_path),
                "--pattern-stats",
                str(stats_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    if result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        fail(f"embed_signaldesk_data.py exited {result.returncode}")

    built_text = read_html(out)
    if without_embeds(built_text) != without_embeds(page_text):
        fail("built page changed something other than the two embed lines")
    built_feed = assignment_value(built_text, "EMBEDDED_FEED")
    built_stats = assignment_value(built_text, "EMBEDDED_PATTERN_STATS")
    if canonical(built_feed) != canonical(frozen_feed):
        fail("embedded feed values differ from the frozen payload")
    if canonical(built_stats) != canonical(frozen_stats):
        fail("embedded pattern stats values differ from the frozen payload")
    if out.read_bytes() == frozen_html.read_bytes():
        fail("built page is a copy of the frozen prebuilt HTML")
    if out.read_bytes() == page_html.read_bytes():
        fail("built page is a copy of the unembedded page source")
    return {
        "ui_version": ui_version(built_text),
        "feed_generated_at": built_feed.get("generated_at"),
        "candidate_count": len(built_feed.get("data", {})),
        "pattern_generated_at": built_stats.get("generated_at"),
    }


def assert_pinned_payload(page_text: str, frozen_text: str, built_text: str) -> dict[str, Any]:
    if ui_version(page_text) != PAGE_UI_VERSION:
        fail(f"page source UI is {ui_version(page_text)!r}, expected {PAGE_UI_VERSION}")
    if ui_version(frozen_text) != FROZEN_UI_VERSION:
        fail(
            "frozen HTML is not the prebuilt page at "
            f"{FEED_SOURCE} (UI {ui_version(frozen_text)!r})"
        )
    if ui_version(built_text) != PAGE_UI_VERSION:
        fail(f"built page UI is {ui_version(built_text)!r}, expected {PAGE_UI_VERSION}")
    if without_embeds(built_text) != without_embeds(page_text):
        fail("built page is not the pinned page source with embeds replaced")

    frozen_feed = assignment_value(frozen_text, "EMBEDDED_FEED")
    frozen_stats = assignment_value(frozen_text, "EMBEDDED_PATTERN_STATS")
    built_feed = assignment_value(built_text, "EMBEDDED_FEED")
    built_stats = assignment_value(built_text, "EMBEDDED_PATTERN_STATS")
    if canonical(built_feed) != canonical(frozen_feed):
        fail("built feed does not match the frozen payload")
    if canonical(built_stats) != canonical(frozen_stats):
        fail("built pattern stats do not match the frozen payload")
    if frozen_feed.get("generated_at") != FEED_GENERATED_AT:
        fail(f"frozen feed generated_at is {frozen_feed.get('generated_at')!r}")
    if not isinstance(frozen_feed.get("data"), dict) or len(frozen_feed["data"]) != CANDIDATE_COUNT:
        fail(f"frozen feed candidate count is {len(frozen_feed.get('data', {}))}")
    if frozen_stats.get("generated_at") != STATS_GENERATED_AT:
        fail(f"frozen pattern stats generated_at is {frozen_stats.get('generated_at')!r}")
    summary = {
        "ui_version": PAGE_UI_VERSION,
        "page_source": PAGE_SOURCE,
        "feed_source": FEED_SOURCE,
        "feed_generated_at": FEED_GENERATED_AT,
        "candidate_count": CANDIDATE_COUNT,
        "pattern_generated_at": STATS_GENERATED_AT,
        "publish_path": PUBLISH_PATH,
    }
    return summary


def build(page_html: Path, frozen_html: Path, embed_script: Path, out: Path) -> dict[str, Any]:
    embed_frozen_payload(page_html, frozen_html, embed_script, out)
    summary = assert_pinned_payload(read_html(page_html), read_html(frozen_html), read_html(out))
    summary["html"] = str(out)
    print(json.dumps(summary, indent=2))
    return summary


def check(page_html: Path, frozen_html: Path, built: Path) -> dict[str, Any]:
    if built.resolve() in {page_html.resolve(), frozen_html.resolve()}:
        fail("refusing to treat a git HTML file as the built page")
    summary = assert_pinned_payload(read_html(page_html), read_html(frozen_html), read_html(built))
    if built.read_bytes() == frozen_html.read_bytes():
        fail("built page is a copy of the frozen prebuilt HTML")
    if built.read_bytes() == page_html.read_bytes():
        fail("built page is a copy of the page source")
    summary["html"] = str(built)
    print(json.dumps(summary, indent=2))
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    build_parser = sub.add_parser("build")
    build_parser.add_argument("--page-html", type=Path, required=True)
    build_parser.add_argument("--frozen-html", type=Path, required=True)
    build_parser.add_argument("--embed-script", type=Path, required=True)
    build_parser.add_argument("--out", type=Path, required=True)

    check_parser = sub.add_parser("check")
    check_parser.add_argument("--page-html", type=Path, required=True)
    check_parser.add_argument("--frozen-html", type=Path, required=True)
    check_parser.add_argument("--built", type=Path, required=True)

    args = parser.parse_args(argv)
    if args.cmd == "build":
        build(args.page_html, args.frozen_html, args.embed_script, args.out)
    else:
        check(args.page_html, args.frozen_html, args.built)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
