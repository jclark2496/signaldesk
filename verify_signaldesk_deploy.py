#!/usr/bin/env python3
"""Verify a deployed Signal Desk web directory and print a JSON summary."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("web_dir", type=Path)
    args = parser.parse_args()
    base = args.web_dir
    html = (base / "index.html").read_text()
    feed = json.loads((base / "signals.json").read_text())
    stats_path = base / "pattern_stats.json"
    stats = json.loads(stats_path.read_text()) if stats_path.exists() else {}
    review_path = base / "roster_review.json"
    review = json.loads(review_path.read_text()) if review_path.exists() else {}
    match = re.search(r"const UI_VERSION\s*=\s*[\"']([^\"']+)", html)
    data = feed.get("data", {})
    summary = {
        "deployed": True,
        "html_ui_version": match.group(1) if match else None,
        "html_workspace_ui": all(marker in html for marker in ["Ticker workspace", "vmapHtml", "deskRailHtml"]),
        "html_tabbed_ui": all(marker in html for marker in ["const VALID_TABS", "tickerTabs", "switchTickerTab", "Trade Plan", "Technicals", "Smart Money", "Data Tape", "History"]),
        "html_decision_ui": "decisionCommandHtml" in html and "Plain-English action" in html,
        "html_chart_ui": all(marker in html for marker in ["chartTechnicalsHtml", "chartSvg", "parsePx"]),
        "html_smart_ui": "smartMoneyHtml" in html,
        "html_tape_ui": "dataTapeHtml" in html,
        "html_pattern_ui": "historyHtml" in html and "Nothing has closed yet" in html,
        "html_shared_team_ideas": all(marker in html for marker in ["TEAM_IDEA_API", "loadTeamIdeas", "submitTeamIdea", "scheduleTeamIdeaPoll"]),
        "html_persistent_roster": all(marker in html for marker in ['data-list="core"', 'data-list="on_deck"', "deskLaneBadge", "Core coverage incomplete"]),
        "html_roster_review": all(marker in html for marker in ["rosterReviewDialog", "loadRosterReview", "rosterComparisonHtml", "Read-only proposal"]),
        "version": feed.get("version"),
        "source_has_chart_series": "intraday-chart-series-v1" in str(feed.get("source", "")),
        "has_desk_note": bool(feed.get("desk_note")),
        "candidate_count": len(data),
        "default_list": feed.get("default_list"),
        "default_ticker": feed.get("default_ticker"),
        "risk_reward_records": sum(1 for row in data.values() if row.get("risk_reward")),
        "event_risk_records": sum(1 for row in data.values() if row.get("event_risk")),
        "intraday_records": sum(1 for row in data.values() if row.get("intraday")),
        "chart_series_records": sum(1 for row in data.values() if row.get("intraday", {}).get("series")),
        "team_idea_records": sum(1 for row in data.values() if row.get("teamIdea")),
        "core_records": sum(1 for row in data.values() if row.get("desk_lane") == "core"),
        "on_deck_records": sum(1 for row in data.values() if row.get("desk_lane") == "on_deck"),
        "desk_roster": feed.get("desk_roster"),
        "pattern_stats": {
            "exists": bool(stats),
            "sample": stats.get("overall", {}).get("sample_size"),
            "completed": stats.get("overall", {}).get("completed_sample_size"),
            "status": stats.get("overall", {}).get("status"),
        },
        "roster_review": {
            "exists": bool(review),
            "recommendation": review.get("recommendation"),
            "proposal_id": review.get("proposal_id"),
            "distinct_sessions": review.get("history", {}).get("distinct_sessions"),
        },
    }
    print(json.dumps(summary, indent=2))
    required_true = [
        "html_workspace_ui", "html_tabbed_ui", "html_decision_ui", "html_chart_ui",
        "html_smart_ui", "html_tape_ui", "html_pattern_ui", "html_shared_team_ideas", "html_persistent_roster", "html_roster_review",
        "source_has_chart_series", "has_desk_note",
    ]
    roster = feed.get("desk_roster") or {}
    core = roster.get("core") or []
    analyzed_core = roster.get("analyzed_core") or []
    missing_core = roster.get("missing_core") or []
    roster_valid = (
        roster.get("version") == 1
        and bool(core)
        and summary["core_records"] == len(analyzed_core) == len(core) - len(missing_core)
        and summary["on_deck_records"] <= int(roster.get("on_deck_limit") or 0)
    )
    review_core = (review.get("current_roster") or {}).get("core") or []
    review_valid = (
        review.get("schema_version") == 1
        and review.get("recommendation") in {"insufficient_evidence", "keep_current_roster", "review_swap"}
        and isinstance(review.get("proposal_id"), str)
        and len(review_core) == 15
        and len(set(review_core)) == 15
    )
    return 0 if summary["html_ui_version"] and all(summary[key] for key in required_true) and data and roster_valid and review_valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
