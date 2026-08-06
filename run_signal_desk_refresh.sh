#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WEB_DIR="$ROOT/web"
UI_HTML="$WEB_DIR/index.html"
LOCAL_FEED="$WEB_DIR/signals.json"
LOCAL_PATTERN_STATS="$WEB_DIR/pattern_stats.json"
LOCAL_ROSTER_REVIEW="$WEB_DIR/roster_review.json"
CANDIDATES="$ROOT/candidate_universe.json"
RUN_DIR="$ROOT/runs"
RESULT_DIR="$ROOT/results"
TARGET_MODEL_VERSION="observed_resistance_v2"
TS="$(date -u +%Y%m%dT%H%M%SZ)"
SUMMARY="$RUN_DIR/refresh_${TS}.json"
LOG="$RUN_DIR/refresh_${TS}.log"
NOTE_MD="$RUN_DIR/desk_note_${TS}.md"
NOTE_LATEST="$RUN_DIR/desk_note_latest.md"
SNAPSHOT_LOG="$RESULT_DIR/signal_snapshots_${TARGET_MODEL_VERSION}.jsonl"
SNAPSHOT_RUN="$RESULT_DIR/signal_snapshots_${TARGET_MODEL_VERSION}_${TS}.json"
SNAPSHOT_LATEST="$RESULT_DIR/signal_snapshots_${TARGET_MODEL_VERSION}_latest.json"
PATTERN_STATS="$RESULT_DIR/pattern_stats.json"
ROSTER_OBSERVATIONS="$RESULT_DIR/roster_observations_v2.jsonl"
ROSTER_OBSERVATION_LATEST="$RESULT_DIR/roster_observations_v2_latest.json"
ROSTER_REVIEW_LATEST="$RESULT_DIR/roster_review_latest.json"
DEPLOY=0
LIMIT=20
VPS_HOST="deploy-user@your-server"
VPS_DIR="/var/www/signal.sandalsrocks.com"

usage() {
  cat <<'USAGE'
Signal Desk refresh

Usage:
  run_signal_desk_refresh.sh [--deploy] [--limit N]

Default behavior is safe/local-only:
  1. scan broad starter universe
  2. update cached SEC 13F institutional-position context
  3. generate signals.json with live regime
  4. run coherence validation
  5. write run summary under signal-desk-data/runs/

Options:
  --deploy   Copy index.html + signals.json to the Signal Desk VPS after validation passes
  --limit N  Total Core + On Deck candidates to keep (default: 20)
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --deploy)
      DEPLOY=1
      shift
      ;;
    --limit)
      LIMIT="${2:-}"
      if [[ -z "$LIMIT" || ! "$LIMIT" =~ ^[0-9]+$ ]]; then
        echo "ERROR: --limit requires an integer" >&2
        exit 2
      fi
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

mkdir -p "$WEB_DIR" "$RUN_DIR" "$RESULT_DIR"
exec > >(tee "$LOG") 2>&1

printf '[%s] Signal Desk refresh starting\n' "$TS"
printf 'Mode: %s\n' "$([[ "$DEPLOY" == "1" ]] && echo deploy || echo local-only)"
printf 'Limit: %s\n' "$LIMIT"

python3 -m py_compile "$ROOT/universe_scan.py" "$ROOT/market_data_verification.py" "$ROOT/market_event_calendar.py" "$ROOT/update_13f_context.py" "$ROOT/update_smart_money_context.py" "$ROOT/generate_signals.py" "$ROOT/roster_review.py" "$ROOT/embed_signaldesk_data.py" "$ROOT/verify_signaldesk_deploy.py"

"$ROOT/universe_scan.py" --limit "$LIMIT" --team-ideas "$ROOT/team_ideas.json"
"$ROOT/update_13f_context.py" --seed "$CANDIDATES" --out "$ROOT/institutional_13f_context.json"
"$ROOT/update_smart_money_context.py" --seed "$CANDIDATES" --out "$ROOT/smart_money_context.json" --funds "$ROOT/institutional_13f_context.json"
"$ROOT/generate_signals.py" --seed "$CANDIDATES" --live-regime

python3 - "$LOCAL_FEED" "$UI_HTML" "$SUMMARY" "$DEPLOY" "$NOTE_MD" "$NOTE_LATEST" "$SNAPSHOT_LOG" "$SNAPSHOT_RUN" "$SNAPSHOT_LATEST" "$ROOT" <<'PY'
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, sys.argv[10])
from target_integrity import classify_observed_target

feed_path = Path(sys.argv[1])
html_path = Path(sys.argv[2])
summary_path = Path(sys.argv[3])
deploy = sys.argv[4] == "1"
note_md_path = Path(sys.argv[5])
note_latest_path = Path(sys.argv[6])
snapshot_log_path = Path(sys.argv[7])
snapshot_run_path = Path(sys.argv[8])
snapshot_latest_path = Path(sys.argv[9])
feed = json.loads(feed_path.read_text())
html = html_path.read_text()

data = feed.get("data", {})
errors = []
warnings = []
old_level_markers = ["458.20", "143.10", "222.40", "128.20", "9.25 without"]

if not data:
    errors.append("feed has no candidates")
if not feed.get("default_list"):
    errors.append("feed missing default_list")
if feed.get("default_ticker") not in data:
    errors.append("default_ticker not present in data")
if feed.get("default_ticker") in data and feed.get("default_list") not in data[feed["default_ticker"]].get("list", []):
    errors.append("default_ticker is not in default_list")
if any(marker in json.dumps(feed) for marker in old_level_markers):
    errors.append("stale old mock level found in feed")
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
    for key in ["recLine", "recClass", "score", "list", "plan", "chart", "why"]:
        if key not in d or d[key] in (None, "", []):
            errors.append(f"{ticker}: missing {key}")
    if d.get("recLine", "").lower().startswith("hold; trim") and d.get("company") != "Team-added idea":
        errors.append(f"{ticker}: scanner-generated HOLD/TRIM action is not allowed")
    if not d.get("intraday"):
        errors.append(f"{ticker}: missing intraday")
    if not d.get("risk_reward"):
        errors.append(f"{ticker}: missing risk_reward")
    if not d.get("event_risk"):
        errors.append(f"{ticker}: missing event_risk")
    if not d.get("catalyst_detail"):
        errors.append(f"{ticker}: missing catalyst_detail")
    if not d.get("quality_gate"):
        errors.append(f"{ticker}: missing quality_gate")
    elif d.get("recClass") == "buy" and not d.get("quality_gate", {}).get("active_buy_allowed"):
        errors.append(f"{ticker}: BUY action without passing quality gate")
    decision = d.get("decision") or {}
    required_decision = ["action", "entry_rule", "risk_rule", "target_rule", "avoid_rule", "why_selected", "what_to_watch_next", "one_sentence_verdict"]
    if not decision:
        errors.append(f"{ticker}: missing decision")
    else:
        for key in required_decision:
            if not decision.get(key):
                errors.append(f"{ticker}: decision missing {key}")
        joined_decision = " ".join(str(decision.get(k, "")) for k in required_decision)
        if "Best effort:" in joined_decision or "score_inputs" in joined_decision:
            errors.append(f"{ticker}: decision copy is not plain-English enough")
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
    rr = d.get("risk_reward", {})
    try:
        r1 = float(rr.get("r_to_target1", 0))
        if r1 < 1.0 and (d.get("recClass") == "buy" or d.get("quality_gate", {}).get("active_buy_allowed")):
            errors.append(f"{ticker}: actionable setup with sub-1R reward")
    except (TypeError, ValueError):
        errors.append(f"{ticker}: invalid r_to_target1")

counts = {kind: sum(1 for d in data.values() if kind in d.get("list", [])) for kind in ["day", "swing", "friend", "avoid"]}
summary = {
    "ok": not errors,
    "generated_at": datetime.now(timezone.utc).isoformat(),
    "deploy_requested": deploy,
    "feed_path": str(feed_path),
    "html_path": str(html_path),
    "version": feed.get("version"),
    "source": feed.get("source"),
    "market_regime": feed.get("market_regime", {}).get("label"),
    "desk_note": desk_note.get("plain_text"),
    "no_trade_state": desk_note.get("no_trade_state"),
    "active_buy_count": desk_note.get("active_buy_count"),
    "risk_level": feed.get("market_regime", {}).get("risk_level"),
    "default_list": feed.get("default_list"),
    "default_ticker": feed.get("default_ticker"),
    "candidate_count": len(data),
    "counts": counts,
    "intraday_records": sum(1 for d in data.values() if d.get("intraday")),
    "risk_reward_records": sum(1 for d in data.values() if d.get("risk_reward")),
    "event_risk_records": sum(1 for d in data.values() if d.get("event_risk")),
    "catalyst_detail_records": sum(1 for d in data.values() if d.get("catalyst_detail")),
    "quality_gate_records": sum(1 for d in data.values() if d.get("quality_gate")),
    "decision_records": sum(1 for d in data.values() if d.get("decision")),
    "quality_verdicts": sorted({d.get("quality_gate", {}).get("verdict", "unknown") for d in data.values()}),
    "active_buys": sorted([t for t, d in data.items() if d.get("recClass") == "buy"]),
    "catalyst_types": sorted({d.get("catalyst_detail", {}).get("type", "unknown") for d in data.values()}),
    "event_flags": [(t, d.get("event_risk", {}).get("label"), d.get("event_risk", {}).get("severity")) for t, d in data.items() if d.get("event_risk", {}).get("severity") in {"medium", "high"}],
    "news_records": sum(1 for d in data.values() if d.get("news")),
    "news_article_records": sum(len(d.get("news") or []) for d in data.values()),
    "news_metadata_records": sum(1 for d in data.values() for item in (d.get("news") or []) if isinstance(item, dict) and item.get("title") and item.get("source") and item.get("published_at")),
    "team_idea_records": sum(1 for d in data.values() if d.get("teamIdea")),
    "news_relevance": {kind: sum(1 for d in data.values() for item in (d.get("news") or []) if isinstance(item, dict) and item.get("relevance") == kind) for kind in ["text_match", "direct", "broad"]},
    "top_day": sorted([(d.get("rank", {}).get("day"), t, d.get("score"), d.get("recLine"), d.get("chart", {}).get("rr")) for t, d in data.items() if "day" in d.get("list", [])])[:5],
    "top_swing": sorted([(d.get("rank", {}).get("swing"), t, d.get("score"), d.get("recLine"), d.get("chart", {}).get("rr")) for t, d in data.items() if "swing" in d.get("list", [])])[:5],
    "trap_warnings": sorted([(d.get("rank", {}).get("avoid"), t, d.get("score"), d.get("recLine"), d.get("chart", {}).get("rr")) for t, d in data.items() if "avoid" in d.get("list", [])])[:10],
    "warnings": warnings,
    "errors": errors,
}
summary_path.write_text(json.dumps(summary, indent=2) + "\n")
if desk_note and desk_note.get("no_trade_state") and "NO CLEAN BUY SETUPS" not in desk_note.get("action", "") and "NO TRADE IS THE TRADE" not in desk_note.get("action", ""):
    errors.append("desk_note no_trade_state missing explicit no-trade action")
if desk_note:
    best_day = desk_note.get("best_day") or {}
    swing = desk_note.get("best_swing") or []
    traps = desk_note.get("traps") or []
    md = [
        f"# {desk_note.get('title', 'Signal Desk Note')}",
        "",
        f"Generated: {summary['generated_at']}",
        f"Market: {desk_note.get('market', summary.get('market_regime'))}",
        "",
        f"## Action",
        desk_note.get("action", "Use clean triggers and defined risk."),
        "",
        "## Best day idea",
        f"{best_day.get('ticker', 'None')} — {best_day.get('action', 'None clean enough')}",
        f"R/R: {best_day.get('risk_reward', '-')}",
        f"Intraday: {best_day.get('intraday', '-')}",
        "",
        "## Swing focus",
        *(f"- {x.get('ticker')} — {x.get('action')} ({x.get('risk_reward', 'R/R n/a')})" for x in swing),
        "",
        "## Main traps",
        *(f"- {x.get('ticker')} — {x.get('action')}; {x.get('intraday', '')}" for x in traps),
        "",
        "## Event risk",
        *(f"- {x.get('ticker')} — {x.get('label')} ({x.get('severity')}); {x.get('read', '')}" for x in (desk_note.get("event_flags") or [])),
        "",
        "## Plain text",
        desk_note.get("plain_text", ""),
        "",
    ]
    note_md_path.write_text("\n".join(md))
    note_latest_path.write_text("\n".join(md))
print(json.dumps(summary, indent=2))
if errors:
    sys.exit(1)

records = []
skipped_no_target = []
skipped_invalid_target = []
for ticker, d in sorted(data.items()):
    daily_health = (d.get("source_health") or {}).get("daily") or {}
    if daily_health.get("history_limited"):
        skipped_no_target.append({"ticker": ticker, "reason": "limited verified daily history"})
        continue
    plan = d.get("plan", {})
    chart = d.get("chart", {})
    intraday = d.get("intraday", {})
    event = d.get("event_risk", {})
    rr = d.get("risk_reward", {})
    gate = d.get("quality_gate", {})
    decision = d.get("decision", {})
    record = {
        "snapshot_id": f"{feed.get('generated_at')}:{ticker}",
        "captured_at": summary["generated_at"],
        "generated_at": feed.get("generated_at"),
        "feed_version": feed.get("version"),
        "ticker": ticker,
        "company": d.get("company"),
        "market_regime": summary.get("market_regime"),
        "risk_level": summary.get("risk_level"),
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
        "decision_action": decision.get("action"),
        "decision_entry_rule": decision.get("entry_rule"),
        "decision_risk_rule": decision.get("risk_rule"),
        "decision_avoid_rule": decision.get("avoid_rule"),
        "decision_why_selected": decision.get("why_selected"),
        "decision_watch_next": decision.get("what_to_watch_next"),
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
snapshot_run_path.write_text(json.dumps(snapshot_payload, indent=2) + "\n")
snapshot_latest_path.write_text(json.dumps(snapshot_payload, indent=2) + "\n")
print(json.dumps({"ledger_appended": True, "snapshot_records": len(records), "skipped_no_target": skipped_no_target, "skipped_invalid_target": skipped_invalid_target, "snapshot_log": str(snapshot_log_path), "snapshot_run": str(snapshot_run_path)}, indent=2))
PY

if [[ "$LIMIT" == "20" ]]; then
  if python3 "$ROOT/roster_review.py" record --feed "$LOCAL_FEED" --ledger "$ROSTER_OBSERVATIONS" --run-id "$TS" --latest "$ROSTER_OBSERVATION_LATEST"; then
    python3 "$ROOT/roster_review.py" review --ledger "$ROSTER_OBSERVATIONS" --roster "$ROOT/desk_roster.json" --out "$ROSTER_REVIEW_LATEST"
    cp "$ROSTER_REVIEW_LATEST" "$LOCAL_ROSTER_REVIEW"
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

echo "Updating Signal Desk outcome ledger"
if ! "$ROOT/update_signal_outcomes.py"; then
  echo "WARNING: outcome updater failed; continuing because feed validation already passed" >&2
fi

echo "Updating Signal Desk pattern stats"
if ! "$ROOT/update_pattern_stats.py"; then
  echo "WARNING: pattern stats updater failed; continuing because feed validation already passed" >&2
fi
if [[ -f "$PATTERN_STATS" ]]; then
  cp "$PATTERN_STATS" "$LOCAL_PATTERN_STATS"
fi

EMBED_ARGS=(--html "$UI_HTML" --feed "$LOCAL_FEED")
if [[ -f "$LOCAL_PATTERN_STATS" ]]; then
  EMBED_ARGS+=(--pattern-stats "$LOCAL_PATTERN_STATS")
fi
"$ROOT/embed_signaldesk_data.py" "${EMBED_ARGS[@]}"

if [[ "$DEPLOY" == "1" ]]; then
  echo "Validation passed; deploying to $VPS_HOST:$VPS_DIR"
  scp "$UI_HTML" "$VPS_HOST:$VPS_DIR/index.html"
  scp "$LOCAL_FEED" "$VPS_HOST:$VPS_DIR/signals.json"
  if [[ -f "$PATTERN_STATS" ]]; then
    scp "$PATTERN_STATS" "$VPS_HOST:$VPS_DIR/pattern_stats.json"
  fi
  if [[ -f "$LOCAL_ROSTER_REVIEW" ]]; then
    scp "$LOCAL_ROSTER_REVIEW" "$VPS_HOST:$VPS_DIR/roster_review.json"
  fi
  ssh "$VPS_HOST" "chown www-data:www-data '$VPS_DIR/index.html' '$VPS_DIR/signals.json' '$VPS_DIR/pattern_stats.json' '$VPS_DIR/roster_review.json' 2>/dev/null || true"
  REMOTE_VERIFY="/tmp/signaldesk-verify-${TS}.py"
  scp "$ROOT/verify_signaldesk_deploy.py" "$VPS_HOST:$REMOTE_VERIFY"
  ssh "$VPS_HOST" "python3 '$REMOTE_VERIFY' '$VPS_DIR'; status=\$?; rm -f '$REMOTE_VERIFY'; exit \$status"
fi

printf '[%s] Signal Desk refresh complete. Summary: %s\n' "$(date -u +%Y%m%dT%H%M%SZ)" "$SUMMARY"
