#!/usr/bin/env bash
set -euo pipefail

ROOT="${SIGNAL_DESK_ROOT:-/opt/signal-desk-data}"
WEB_DIR="${SIGNAL_DESK_WEB_DIR:-/var/www/signal.sandalsrocks.com}"
SIGNAL_13F_CACHE="${SIGNAL_13F_CACHE:-/var/cache/signal-desk/sec-13f}"
export SIGNAL_13F_CACHE
UI_HTML="$WEB_DIR/index.html"
LIMIT="${1:-20}"
RUN_DIR="$ROOT/runs"
RESULT_DIR="$ROOT/results"
TARGET_MODEL_VERSION="observed_resistance_v2"
TS="$(date -u +%Y%m%dT%H%M%SZ)"
CANDIDATES="$ROOT/candidate_universe.json"
GENERATED_FEED="$ROOT/signals.json"
SUMMARY="$RUN_DIR/refresh_${TS}.json"
LOG_COPY="$RUN_DIR/refresh_${TS}.pipeline.log"
SNAPSHOT_LOG="$RESULT_DIR/signal_snapshots_${TARGET_MODEL_VERSION}.jsonl"
SNAPSHOT_RUN="$RESULT_DIR/signal_snapshots_${TARGET_MODEL_VERSION}_${TS}.json"
SNAPSHOT_LATEST="$RESULT_DIR/signal_snapshots_${TARGET_MODEL_VERSION}_latest.json"
PATTERN_STATS="$RESULT_DIR/pattern_stats.json"
ROSTER_OBSERVATIONS="$RESULT_DIR/roster_observations_v2.jsonl"
ROSTER_OBSERVATION_LATEST="$RESULT_DIR/roster_observations_v2_latest.json"
ROSTER_REVIEW_LATEST="$RESULT_DIR/roster_review_latest.json"

mkdir -p "$RUN_DIR" "$RESULT_DIR" "$SIGNAL_13F_CACHE"
exec > >(tee "$LOG_COPY") 2>&1

printf '[%s] Signal Desk VPS refresh starting\n' "$TS"
printf 'Root: %s\nWeb: %s\nLimit: %s\n' "$ROOT" "$WEB_DIR" "$LIMIT"

python3 -m py_compile "$ROOT/universe_scan.py" "$ROOT/reliability_decisions.py" "$ROOT/reliability_observations.py" "$ROOT/market_data_verification.py" "$ROOT/market_event_calendar.py" "$ROOT/update_13f_context.py" "$ROOT/update_smart_money_context.py" "$ROOT/generate_signals.py" "$ROOT/roster_review.py" "$ROOT/update_signal_outcomes.py" "$ROOT/update_pattern_stats.py" "$ROOT/embed_signaldesk_data.py"
"$ROOT/universe_scan.py" --out "$CANDIDATES" --snapshot "$ROOT/scanner_snapshot.json" --limit "$LIMIT" --team-ideas "$ROOT/team_ideas.json"
"$ROOT/update_13f_context.py" --seed "$CANDIDATES" --out "$ROOT/institutional_13f_context.json"
"$ROOT/update_smart_money_context.py" --seed "$CANDIDATES" --out "$ROOT/smart_money_context.json" --funds "$ROOT/institutional_13f_context.json"
"$ROOT/generate_signals.py" --seed "$CANDIDATES" --out "$GENERATED_FEED" --no-sidecar --live-regime

python3 - "$GENERATED_FEED" "$UI_HTML" "$SUMMARY" "$SNAPSHOT_LOG" "$SNAPSHOT_RUN" "$SNAPSHOT_LATEST" "$ROOT" <<'PY'
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, sys.argv[7])
from target_integrity import classify_observed_target

feed_path = Path(sys.argv[1])
html_path = Path(sys.argv[2])
summary_path = Path(sys.argv[3])
snapshot_log_path = Path(sys.argv[4])
snapshot_run_path = Path(sys.argv[5])
snapshot_latest_path = Path(sys.argv[6])
feed = json.loads(feed_path.read_text())
html = html_path.read_text()
data = feed.get("data", {})
errors = []
warnings = []
if not data:
    errors.append("feed has no candidates")
if not feed.get("default_list"):
    errors.append("feed missing default_list")
if feed.get("default_ticker") not in data:
    errors.append("default_ticker not present in data")
if feed.get("default_ticker") in data and feed.get("default_list") not in data[feed["default_ticker"]].get("list", []):
    errors.append("default_ticker is not in default_list")
for required in [
    "feed.default_list",
    "const UI_VERSION",
    "const VALID_TABS",
    "chartSvg",
    "parsePx",
    "patternStats",
    "vmapHtml",
    "deskRailHtml",
    "decisionCommandHtml",
    "chartTechnicalsHtml",
    "smartMoneyHtml",
    "dataTapeHtml",
    "newsHeadlineLink",
    "historyHtml",
    "switchTickerTab",
    "Trade Plan",
    "Technicals",
    "Smart Money",
    "Data Tape",
    "History",
    "event_risk",
    "risk_reward",
    "quality_gate",
    "decision",
    "Plain-English action",
    "catalyst_detail",
    "Ticker workspace",
    "refreshMarketData",
    "pollRefreshStatus",
    "loadTeamIdeas",
    "submitTeamIdea",
]:
    if required not in html:
        errors.append(f"UI missing expected dynamic marker: {required}")
chart_series_count = sum(1 for item in data.values() if item.get("intraday", {}).get("series"))
if chart_series_count == 0:
    errors.append("feed missing intraday chart series for all candidates")

desk_note = feed.get("desk_note") or {}
if not desk_note:
    errors.append("feed missing desk_note")
else:
    for key in ["title", "market", "action", "bullets", "plain_text"]:
        if not desk_note.get(key):
            errors.append(f"desk_note missing {key}")

for ticker, d in data.items():
    integrity = d.get("data_integrity", {})
    integrity_ready = integrity.get("trade_ready") is True
    research_ready = integrity.get("research_ready") is True and integrity.get("research_blockers") == []
    research_authorized = integrity_ready or research_ready
    required_candidate = ["recLine", "recClass", "score", "list", "why"]
    if research_authorized:
        required_candidate.extend(["plan", "chart"])
    for key in required_candidate:
        if key not in d or d[key] in (None, "", []):
            errors.append(f"{ticker}: missing {key}")
    if d.get("recLine", "").lower().startswith("hold; trim") and d.get("company") != "Team-added idea":
        errors.append(f"{ticker}: scanner-generated HOLD/TRIM action is not allowed")
    required_evidence = ["intraday", "event_risk", "catalyst_detail", "quality_gate"]
    if research_authorized:
        required_evidence.append("risk_reward")
    for key in required_evidence:
        if not d.get(key):
            errors.append(f"{ticker}: missing {key}")
    if d.get("recClass") == "buy" and not d.get("quality_gate", {}).get("active_buy_allowed"):
        errors.append(f"{ticker}: BUY action without passing quality gate")
    decision = d.get("decision") or {}
    required_decision = ["action", "entry_rule", "risk_rule", "target_rule", "avoid_rule", "why_selected", "what_to_watch_next", "one_sentence_verdict"] if research_authorized else ["action", "one_sentence_verdict"]
    if not decision:
        errors.append(f"{ticker}: missing decision")
    else:
        for key in required_decision:
            if not decision.get(key):
                errors.append(f"{ticker}: decision missing {key}")
        joined_decision = " ".join(str(decision.get(k, "")) for k in required_decision)
        if "Best effort:" in joined_decision or "score_inputs" in joined_decision:
            errors.append(f"{ticker}: decision copy is not plain-English enough")
        if not research_authorized and (decision.get("verdict") != "Research only" or decision.get("action") != "WAIT"):
            errors.append(f"{ticker}: blocked decision is not explicitly research only")
        if research_ready and (decision.get("verdict") != "Verified research — WAIT" or decision.get("action") != "WAIT"):
            errors.append(f"{ticker}: completed-session research decision is not explicitly WAIT")
    news_items = d.get("news") or []
    if not news_items:
        warnings.append(f"{ticker}: no news headlines")
    for index, item in enumerate(news_items):
        if not isinstance(item, dict):
            errors.append(f"{ticker}: news item {index} is not structured metadata")
            continue
        for key in ["title", "source", "published_at", "relevance", "relevance_reason"]:
            if not item.get(key):
                errors.append(f"{ticker}: news item {index} missing {key}")
        if item.get("relevance") not in {"text_match", "direct", "broad"}:
            errors.append(f"{ticker}: news item {index} has invalid relevance")
        if not item.get("url"):
            warnings.append(f"{ticker}: news item {index} missing source URL")

summary = {
    "ok": not errors,
    "generated_at": datetime.now(timezone.utc).isoformat(),
    "feed_path": str(feed_path),
    "html_path": str(html_path),
    "version": feed.get("version"),
    "source": feed.get("source"),
    "market_regime": (feed.get("market_regime") or {}).get("label"),
    "desk_note": desk_note.get("plain_text"),
    "no_trade_state": bool(feed.get("no_trade_state")),
    "active_buy_count": feed.get("active_buy_count"),
    "default_list": feed.get("default_list"),
    "default_ticker": feed.get("default_ticker"),
    "candidate_count": len(data),
    "intraday_records": sum(1 for d in data.values() if d.get("intraday")),
    "chart_series_records": chart_series_count,
    "risk_reward_records": sum(1 for d in data.values() if d.get("risk_reward")),
    "event_risk_records": sum(1 for d in data.values() if d.get("event_risk")),
    "catalyst_detail_records": sum(1 for d in data.values() if d.get("catalyst_detail")),
    "quality_gate_records": sum(1 for d in data.values() if d.get("quality_gate")),
    "news_records": sum(1 for d in data.values() if d.get("news")),
    "news_article_records": sum(len(d.get("news") or []) for d in data.values()),
    "news_metadata_records": sum(1 for d in data.values() for item in (d.get("news") or []) if isinstance(item, dict) and item.get("title") and item.get("source") and item.get("published_at")),
    "team_idea_records": sum(1 for d in data.values() if d.get("teamIdea")),
    "news_relevance": {kind: sum(1 for d in data.values() for item in (d.get("news") or []) if isinstance(item, dict) and item.get("relevance") == kind) for kind in ["text_match", "direct", "broad"]},
    "warnings": warnings,
    "errors": errors,
}
summary_path.write_text(json.dumps(summary, indent=2) + "\n")
print(json.dumps(summary, indent=2))
if errors:
    raise SystemExit(1)

snapshot_log_path.parent.mkdir(parents=True, exist_ok=True)
records = []
skipped_no_target = []
skipped_invalid_target = []
seen = set()
for ticker, d in sorted(data.items()):
    generated = feed.get("generated_at") or summary["generated_at"]
    sid = f"{generated}|{ticker}"
    if sid in seen:
        raise SystemExit(f"duplicate snapshot_id {sid}")
    seen.add(sid)
    daily_health = (d.get("source_health") or {}).get("daily") or {}
    if daily_health.get("history_limited"):
        skipped_no_target.append({"ticker": ticker, "reason": "limited verified daily history"})
        continue
    plan = d.get("plan") or {}
    chart = d.get("chart") or {}
    intraday = d.get("intraday") or {}
    rr = d.get("risk_reward") or {}
    event = d.get("event_risk") or {}
    gate = d.get("quality_gate") or {}
    record = {
        "snapshot_id": sid,
        "captured_at": summary["generated_at"],
        "generated_at": generated,
        "feed_version": feed.get("version"),
        "ticker": ticker,
        "company": d.get("company"),
        "lists": d.get("list", []),
        "rank": d.get("rank", {}),
        "score": d.get("score"),
        "day_score": d.get("dayScore"),
        "swing_score": d.get("swingScore"),
        "trap_score": d.get("trapScore"),
        "rec_class": d.get("recClass"),
        "rec_line": d.get("recLine"),
        "quality_verdict": gate.get("verdict"),
        "quality_active_buy_allowed": gate.get("active_buy_allowed"),
        "quality_blockers": gate.get("blockers"),
        "quality_positives": gate.get("positives"),
        "entry": chart.get("entry") or plan.get("Buy trigger"),
        "stop": chart.get("stop") or plan.get("Stop"),
        "target1": rr.get("target1"),
        "target2": rr.get("target2"),
        "target1_source": rr.get("target1_source"),
        "target2_source": rr.get("target2_source"),
        "target_model_version": rr.get("target_model_version"),
        "observed_resistance_levels": rr.get("observed_resistance_levels"),
        "invalidation": plan.get("Invalidation"),
        "rr_label": chart.get("rr"),
        "r_to_target1": rr.get("r_to_target1"),
        "rr_quality": rr.get("quality"),
        "nearest_support": rr.get("nearest_support"),
        "nearest_resistance": rr.get("nearest_resistance"),
        "intraday_status": intraday.get("status"),
        "intraday_label": intraday.get("label"),
        "event_type": event.get("type"),
        "event_severity": event.get("severity"),
        "event_label": event.get("label"),
        "event_read": event.get("read"),
        "catalyst": d.get("catalyst"),
        "catalyst_type": (d.get("catalyst_detail") or {}).get("type"),
        "catalyst_confidence": (d.get("catalyst_detail") or {}).get("confidence"),
        "catalyst_read": (d.get("catalyst_detail") or {}).get("plain_english"),
        "setup": d.get("setup"),
        "why": d.get("why"),
    }
    target_status, target_reason, _ = classify_observed_target(record)
    if target_status == "unavailable":
        skipped_no_target.append({"ticker": ticker, "reason": target_reason})
        continue
    if target_status != "valid":
        skipped_invalid_target.append({"ticker": ticker, "reason": target_reason})
        continue
    records.append(record)
if skipped_invalid_target:
    summary["warnings"].extend(
        f"{item['ticker']}: skipped invalid v2 snapshot: {item['reason']}"
        for item in skipped_invalid_target
    )
    summary_path.write_text(json.dumps(summary, indent=2) + "\n")
with snapshot_log_path.open("a") as f:
    for record in records:
        f.write(json.dumps(record, sort_keys=True) + "\n")
snapshot_payload = {"generated_at": feed.get("generated_at"), "captured_at": summary["generated_at"], "count": len(records), "skipped_no_target": skipped_no_target, "skipped_invalid_target": skipped_invalid_target, "records": records}
# No timestamped snapshot copy: the append-only ledger is the history (signaldesk #13).
snapshot_latest_path.write_text(json.dumps(snapshot_payload, indent=2) + "\n")
print(json.dumps({"ledger_appended": True, "snapshot_records": len(records), "skipped_no_target": skipped_no_target, "skipped_invalid_target": skipped_invalid_target, "snapshot_log": str(snapshot_log_path)}, indent=2))
PY

if [[ "$LIMIT" == "20" ]]; then
  if python3 "$ROOT/roster_review.py" record --feed "$GENERATED_FEED" --ledger "$ROSTER_OBSERVATIONS" --run-id "$TS" --latest "$ROSTER_OBSERVATION_LATEST"; then
    python3 "$ROOT/roster_review.py" review --ledger "$ROSTER_OBSERVATIONS" --roster "$ROOT/desk_roster.json" --out "$ROSTER_REVIEW_LATEST"
  else
    roster_status=$?
    if [[ "$roster_status" == "3" ]]; then
      printf 'Skipping persistent roster review because this refresh lacks complete 15+5 coverage\n' >&2
    else
      exit "$roster_status"
    fi
  fi
else
  printf 'Skipping persistent roster observation for diagnostic limit %s\n' "$LIMIT"
fi

printf 'Updating Signal Desk outcome ledger\n'
if ! "$ROOT/update_signal_outcomes.py"; then
  echo "WARNING: outcome updater failed; continuing because feed validation already passed" >&2
fi
printf 'Updating Signal Desk pattern stats\n'
if ! "$ROOT/update_pattern_stats.py"; then
  echo "WARNING: pattern stats updater failed; continuing because feed validation already passed" >&2
fi

EMBED_ARGS=(--html "$UI_HTML" --feed "$GENERATED_FEED")
if [[ -f "$PATTERN_STATS" ]]; then
  EMBED_ARGS+=(--pattern-stats "$PATTERN_STATS")
fi
"$ROOT/embed_signaldesk_data.py" "${EMBED_ARGS[@]}"

install -m 0644 "$GENERATED_FEED" "$WEB_DIR/signals.json"
if [[ -f "$PATTERN_STATS" ]]; then
  install -m 0644 "$PATTERN_STATS" "$WEB_DIR/pattern_stats.json"
fi
if [[ -f "$ROSTER_REVIEW_LATEST" ]]; then
  install -m 0644 "$ROSTER_REVIEW_LATEST" "$WEB_DIR/roster_review.json"
fi
chown www-data:www-data "$WEB_DIR/signals.json" "$WEB_DIR/pattern_stats.json" "$WEB_DIR/roster_review.json" 2>/dev/null || true

python3 - "$WEB_DIR" <<'PY'
import json, re, sys
from pathlib import Path
base=Path(sys.argv[1])
html=(base/'index.html').read_text()
feed=json.loads((base/'signals.json').read_text())
stats=json.loads((base/'pattern_stats.json').read_text()) if (base/'pattern_stats.json').exists() else {}
review=json.loads((base/'roster_review.json').read_text()) if (base/'roster_review.json').exists() else {}
ui_version_match=re.search(r'const UI_VERSION\s*=\s*["\']([^"\']+)', html)
print(json.dumps({
  "deployed": True,
  "html_ui_version": ui_version_match.group(1) if ui_version_match else None,
  "html_workspace_ui": "Ticker workspace" in html and "vmapHtml" in html and "deskRailHtml" in html,
  "html_tabbed_ui": "const VALID_TABS" in html and "switchTickerTab" in html and all(label in html for label in ["Trade Plan", "Technicals", "Smart Money", "Data Tape", "History"]),
  "html_decision_ui": "decisionCommandHtml" in html and "Plain-English action" in html,
  "html_chart_ui": "chartTechnicalsHtml" in html and "chartSvg" in html and "parsePx" in html,
  "html_smart_ui": "smartMoneyHtml" in html,
  "html_tape_ui": "dataTapeHtml" in html,
  "html_pattern_ui": "historyHtml" in html and "Nothing has closed yet" in html,
  "html_refresh_ui": "refreshMarketData" in html and "pollRefreshStatus" in html,
  "version": feed.get("version"),
  "source_has_chart_series": "intraday-chart-series-v1" in str(feed.get("source", "")),
  "generated_at": feed.get("generated_at"),
  "candidate_count": len(feed.get("data", {})),
  "chart_series_records": sum(1 for d in feed.get("data", {}).values() if d.get("intraday", {}).get("series")),
  "pattern_stats": {"exists": bool(stats), "sample": stats.get("overall", {}).get("sample_size"), "completed": stats.get("overall", {}).get("completed_sample_size"), "status": stats.get("overall", {}).get("status")},
  "roster_review": {"exists": bool(review), "recommendation": review.get("recommendation"), "proposal_id": review.get("proposal_id"), "distinct_sessions": review.get("history", {}).get("distinct_sessions")},
}, indent=2))
PY

printf '[%s] Signal Desk VPS refresh complete. Summary: %s\n' "$(date -u +%Y%m%dT%H%M%SZ)" "$SUMMARY"
