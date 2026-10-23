#!/usr/bin/env python3
"""Immutable, reason-coded SignalDesk selection-funnel decision ledger."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_SCANNER_VERSION = "scan-v1"
DEFAULT_SELECTION_MODEL_VERSION = "selection-funnel-v1"
DEFAULT_VERIFICATION_MODEL_VERSION = "nasdaq-shortlist-v1"

TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
RUN_ID_RE = re.compile(r"^reliability-[0-9a-f]{24}$")
REQUEST_SOURCES = {"starter_universe", "core", "team_idea"}
SELECTED_LANES = {"core", "on_deck", "team_idea"}
TERMINAL_CLASS = {
    "selected_core": "selected",
    "selected_on_deck": "selected",
    "selected_team_idea": "selected",
    "rejected_prefilter": "rejected",
    "rejected_context_instrument": "rejected",
    "rejected_verification_budget": "rejected",
    "rejected_verification": "rejected",
    "rejected_rank_capacity": "rejected",
    "source_unavailable": "unavailable",
    "discovery_pipeline_failure": "unavailable",
}
LANE_TERMINAL = {
    "core": "selected_core",
    "on_deck": "selected_on_deck",
    "team_idea": "selected_team_idea",
}
FEATURE_COVERAGE = {"unavailable", "discovery_only", "independently_corroborated_limited", "independently_verified"}
VERIFICATION_COVERAGE = {None, "full", "limited"}
SOURCE_PROVIDERS = {None, "Yahoo chart endpoint", "Nasdaq public historical endpoint"}
SOURCE_STATUSES = {None, "available", "history_limited"}
INSTRUMENT_TYPES = {None, "EQUITY", "ETF", "UNKNOWN"}
VERSION_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
PREFILTER_BYPASS_REASONS = {None, "core", "team_idea"}
REASON_CODES = (
    set(TERMINAL_CLASS)
    | FEATURE_COVERAGE
    | {f"requested_{source}" for source in REQUEST_SOURCES}
    | {"prefilter_bypassed_core", "prefilter_bypassed_team_idea"}
)
SOURCE_ERROR_CODES = {
    None,
    "chart_fetch_failed",
    "discovery_pipeline_failed",
    "daily_history_unavailable",
    "insufficient_verified_history",
    "session_mismatch",
    "price_mismatch",
    "corporate_action_review",
    "verification_failed_other",
}
SOURCE_UNAVAILABLE_ERRORS = {"chart_fetch_failed"}
DISCOVERY_PIPELINE_ERRORS = {"discovery_pipeline_failed"}
VERIFICATION_ERRORS = {
    "daily_history_unavailable",
    "insufficient_verified_history",
    "session_mismatch",
    "price_mismatch",
    "corporate_action_review",
    "verification_failed_other",
}
FEATURE_KEYS = {
    "instrument_type",
    "price",
    "prev_close",
    "day_change_pct",
    "rel_volume",
    "volume",
    "avg_volume",
    "sma10",
    "sma20",
    "sma50",
    "atr14",
    "hi10",
    "lo10",
    "hi20",
    "lo20",
    "hi60",
    "change_5d_pct",
    "above_20d",
    "above_50d",
}
BOOLEAN_FEATURE_KEYS = {"above_20d", "above_50d"}
STRING_FEATURE_KEYS = {"instrument_type"}
NUMERIC_FEATURE_KEYS = FEATURE_KEYS - BOOLEAN_FEATURE_KEYS - STRING_FEATURE_KEYS
STAGE_KEYS = {
    "source_fetched",
    "discovery_pipeline_completed",
    "context_excluded",
    "prefilter_qualified",
    "prefilter_bypassed",
    "verification_shortlisted",
    "verification_omitted",
    "verification_passed",
    "final_selected",
}
DECISION_KEYS = {
    "decision_id",
    "ticker",
    "request_sources",
    "decision_class",
    "terminal_reason",
    "desk_lane",
    "stages",
    "reason_codes",
    "source_error_code",
    "discovery_market_session_date",
    "discovery_source_provider",
    "discovery_source_fetched_at",
    "discovery_source_status",
    "discovery_features",
    "verification_market_session_date",
    "verification_source_provider",
    "verification_source_fetched_at",
    "verification_source_status",
    "verification_features",
    "feature_coverage",
    "prefilter_score",
    "prefilter_rank",
    "verification_score",
    "verification_rank",
}
RUN_KEYS = {
    "schema_version",
    "run_id",
    "scan_generated_at",
    "captured_at",
    "scanner_version",
    "selection_model_version",
    "verification_model_version",
    "requested_count",
    "selected_count",
    "terminal_counts",
    "decisions",
    "payload_sha256",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso_timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed


def parse_session_date(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO date") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{field} must be an ISO date")
    return value


def finite_number(value: Any, field: str, *, allow_none: bool = True) -> float | int | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    if not math.isfinite(float(value)):
        raise ValueError(f"{field} must be a finite number")
    return value


def normalized_tickers(values: list[str], field: str) -> list[str]:
    if not isinstance(values, list):
        raise ValueError(f"{field} must be a list")
    normalized = [str(value).strip().upper() for value in values]
    if any(not TICKER_RE.fullmatch(ticker) for ticker in normalized):
        raise ValueError(f"{field} contains an invalid ticker")
    if len(set(normalized)) != len(normalized):
        raise ValueError(f"{field} contains duplicate tickers")
    return normalized


def rank_scores(scores: dict[str, float | int | None]) -> dict[str, int]:
    eligible = [
        (ticker, float(score))
        for ticker, score in scores.items()
        if score is not None and not isinstance(score, bool) and isinstance(score, (int, float)) and math.isfinite(float(score))
    ]
    eligible.sort(key=lambda item: (-item[1], item[0]))
    return {ticker: index for index, (ticker, _score) in enumerate(eligible, start=1)}


def deterministic_run_id(scan_generated_at: str, scanner_version: str, selection_model_version: str, verification_model_version: str, tickers: list[str]) -> str:
    identity = {
        "scan_generated_at": scan_generated_at,
        "scanner_version": scanner_version,
        "selection_model_version": selection_model_version,
        "verification_model_version": verification_model_version,
        "scan_universe": sorted(tickers),
    }
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return f"reliability-{digest[:24]}"


def decision_payload_sha256(run: dict[str, Any]) -> str:
    payload = {key: value for key, value in run.items() if key != "payload_sha256"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def reject_duplicate_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object member: {key}")
        result[key] = value
    return result


def strict_json_loads(raw: str) -> Any:
    return json.loads(raw, object_pairs_hook=reject_duplicate_json_pairs)


def sanitized_features(raw: Any, ticker: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{ticker} features must be an object")
    features: dict[str, Any] = {}
    for key in sorted(FEATURE_KEYS):
        if key not in raw:
            continue
        value = raw[key]
        if key in BOOLEAN_FEATURE_KEYS:
            if value is not None and not isinstance(value, bool):
                raise ValueError(f"{ticker} feature {key} must be boolean or null")
        elif key in STRING_FEATURE_KEYS:
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{ticker} feature {key} must be a string or null")
        else:
            finite_number(value, f"{ticker} feature {key}")
        features[key] = value
    return features


def terminal_reason_for_trace(ticker: str, trace: dict[str, Any]) -> tuple[str, str | None]:
    source_fetched = trace.get("source_fetched")
    if source_fetched is False:
        return "source_unavailable", None
    if source_fetched is not True:
        raise ValueError(f"{ticker} trace source_fetched must be boolean")
    pipeline_completed = trace.get("discovery_pipeline_completed")
    if pipeline_completed is False:
        return "discovery_pipeline_failure", None
    if pipeline_completed is not True:
        raise ValueError(f"{ticker} trace discovery_pipeline_completed must be boolean")
    if trace.get("context_excluded") is True:
        return "rejected_context_instrument", None

    qualified = trace.get("prefilter_qualified")
    bypass = trace.get("prefilter_bypass_reason")
    if qualified not in {True, False, None}:
        raise ValueError(f"{ticker} trace prefilter_qualified must be boolean or null")
    if bypass not in PREFILTER_BYPASS_REASONS:
        raise ValueError(f"{ticker} trace has invalid prefilter_bypass_reason")
    if qualified is False and bypass is None:
        return "rejected_prefilter", None
    if qualified is None and bypass is None:
        raise ValueError(f"{ticker} trace is missing a prefilter decision")
    if trace.get("verification_omitted") is True:
        return "rejected_verification_budget", None
    if trace.get("verification_shortlisted") is not True:
        raise ValueError(f"{ticker} trace reached verification without shortlist status")
    if trace.get("verification_passed") is False:
        return "rejected_verification", None
    if trace.get("verification_passed") is not True:
        raise ValueError(f"{ticker} trace is missing verification outcome")
    lane = trace.get("selected_lane")
    if lane is None:
        return "rejected_rank_capacity", None
    if lane not in SELECTED_LANES:
        raise ValueError(f"{ticker} trace has invalid selected_lane")
    return LANE_TERMINAL[lane], lane


def request_sources_for(ticker: str, starter: set[str], core: set[str], team: set[str]) -> list[str]:
    sources = []
    if ticker in starter:
        sources.append("starter_universe")
    if ticker in core:
        sources.append("core")
    if ticker in team:
        sources.append("team_idea")
    if not sources:
        raise ValueError(f"{ticker} has no request source")
    return sources


def reason_codes_for(
    terminal_reason: str,
    request_sources: list[str],
    prefilter_bypass_reason: str | None,
    feature_coverage: str,
) -> list[str]:
    codes = [terminal_reason, feature_coverage]
    codes.extend(f"requested_{source}" for source in request_sources)
    if prefilter_bypass_reason:
        codes.append(f"prefilter_bypassed_{prefilter_bypass_reason}")
    return sorted(set(codes))


def build_decision_run(
    *,
    scan_generated_at: str,
    captured_at: str | None,
    scan_universe: list[str],
    starter_tickers: list[str],
    core_tickers: list[str],
    team_idea_tickers: list[str],
    traces: dict[str, dict[str, Any]],
    scanner_version: str = DEFAULT_SCANNER_VERSION,
    selection_model_version: str = DEFAULT_SELECTION_MODEL_VERSION,
    verification_model_version: str = DEFAULT_VERIFICATION_MODEL_VERSION,
) -> dict[str, Any]:
    parse_iso_timestamp(scan_generated_at, "scan_generated_at")
    captured = captured_at or utc_now()
    parse_iso_timestamp(captured, "captured_at")
    universe = normalized_tickers(scan_universe, "scan_universe")
    starter = set(normalized_tickers(starter_tickers, "starter_tickers"))
    core = set(normalized_tickers(core_tickers, "core_tickers"))
    team = set(normalized_tickers(team_idea_tickers, "team_idea_tickers"))
    if not starter | core | team <= set(universe):
        raise ValueError("request sources must be contained in scan_universe")
    if not isinstance(traces, dict) or set(traces) != set(universe):
        raise ValueError("trace coverage must match scan_universe exactly")
    if not all(isinstance(value, str) and value for value in (scanner_version, selection_model_version, verification_model_version)):
        raise ValueError("model versions must be non-empty strings")

    run_id = deterministic_run_id(scan_generated_at, scanner_version, selection_model_version, verification_model_version, universe)

    prefilter_scores: dict[str, float | int | None] = {}
    verification_scores: dict[str, float | int | None] = {}
    for ticker in universe:
        trace = traces[ticker]
        if not isinstance(trace, dict):
            raise ValueError(f"{ticker} trace must be an object")
        prefilter_score = finite_number(trace.get("prefilter_score"), f"{ticker} prefilter_score")
        if trace.get("prefilter_qualified") is not True and prefilter_score is not None:
            raise ValueError(f"{ticker} prefilter_score requires ordinary prefilter qualification")
        prefilter_scores[ticker] = prefilter_score
        verification_score = finite_number(trace.get("verification_score"), f"{ticker} verification_score")
        verification_coverage = trace.get("verification_coverage")
        if verification_coverage not in VERIFICATION_COVERAGE:
            raise ValueError(f"{ticker} trace has invalid verification_coverage")
        if verification_coverage != "full" and verification_score is not None:
            raise ValueError(f"{ticker} verification_score requires full independent verification")
        verification_scores[ticker] = verification_score
    prefilter_ranks = rank_scores(prefilter_scores)
    verification_ranks = rank_scores(verification_scores)

    decisions = []
    for ticker in sorted(universe):
        trace = traces[ticker]
        terminal_reason, lane = terminal_reason_for_trace(ticker, trace)
        source_fetched = trace.get("source_fetched") is True
        context_excluded = bool(trace.get("context_excluded"))
        prefilter_bypass_reason = (
            trace.get("prefilter_bypass_reason")
            if (
                source_fetched
                and trace.get("discovery_pipeline_completed") is True
                and not context_excluded
                and trace.get("prefilter_qualified") is not True
            )
            else None
        )
        verification_passed = trace.get("verification_passed") is True
        verification_coverage = trace.get("verification_coverage")
        feature_coverage = (
            "independently_verified"
            if verification_passed and verification_coverage == "full"
            else "independently_corroborated_limited"
            if verification_passed and verification_coverage == "limited"
            else "discovery_only"
            if source_fetched
            else "unavailable"
        )
        discovery_health = trace.get("discovery_source_health") or {}
        verification_health = trace.get("verification_source_health") or {}
        if not isinstance(discovery_health, dict) or not isinstance(verification_health, dict):
            raise ValueError(f"{ticker} source health must be an object")
        source_error_code = trace.get("verification_error_code") or trace.get("source_error_code")
        if source_error_code not in SOURCE_ERROR_CODES:
            raise ValueError(f"{ticker} source_error_code is unsupported")
        request_sources = request_sources_for(ticker, starter, core, team)
        decision = {
            "decision_id": f"{run_id}:{ticker}",
            "ticker": ticker,
            "request_sources": request_sources,
            "decision_class": TERMINAL_CLASS[terminal_reason],
            "terminal_reason": terminal_reason,
            "desk_lane": lane,
            "stages": {
                "source_fetched": source_fetched,
                "discovery_pipeline_completed": trace.get("discovery_pipeline_completed"),
                "context_excluded": context_excluded,
                "prefilter_qualified": trace.get("prefilter_qualified"),
                "prefilter_bypassed": prefilter_bypass_reason is not None,
                "verification_shortlisted": bool(trace.get("verification_shortlisted")),
                "verification_omitted": bool(trace.get("verification_omitted")),
                "verification_passed": trace.get("verification_passed"),
                "final_selected": lane is not None,
            },
            "reason_codes": reason_codes_for(terminal_reason, request_sources, prefilter_bypass_reason, feature_coverage),
            "source_error_code": source_error_code,
            "discovery_market_session_date": discovery_health.get("market_session_date"),
            "discovery_source_provider": discovery_health.get("provider"),
            "discovery_source_fetched_at": discovery_health.get("fetched_at"),
            "discovery_source_status": discovery_health.get("status"),
            "discovery_features": sanitized_features(trace.get("discovery_features"), ticker),
            "verification_market_session_date": verification_health.get("market_session_date"),
            "verification_source_provider": verification_health.get("provider"),
            "verification_source_fetched_at": verification_health.get("fetched_at"),
            "verification_source_status": verification_health.get("status"),
            "verification_features": sanitized_features(trace.get("verification_features"), ticker),
            "feature_coverage": feature_coverage,
            "prefilter_score": prefilter_scores[ticker],
            "prefilter_rank": prefilter_ranks.get(ticker),
            "verification_score": verification_scores[ticker],
            "verification_rank": verification_ranks.get(ticker),
        }
        decisions.append(decision)

    terminal_counts = {
        reason: sum(row["terminal_reason"] == reason for row in decisions)
        for reason in sorted(TERMINAL_CLASS)
    }
    run = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "scan_generated_at": scan_generated_at,
        "captured_at": captured,
        "scanner_version": scanner_version,
        "selection_model_version": selection_model_version,
        "verification_model_version": verification_model_version,
        "requested_count": len(universe),
        "selected_count": sum(row["decision_class"] == "selected" for row in decisions),
        "terminal_counts": terminal_counts,
        "decisions": decisions,
    }
    run["payload_sha256"] = decision_payload_sha256(run)
    validate_decision_run(run)
    return run


def validate_features(features: Any, ticker: str) -> None:
    if not isinstance(features, dict) or not set(features) <= FEATURE_KEYS:
        raise ValueError(f"{ticker} features contain unsupported fields")
    for key, value in features.items():
        if key in BOOLEAN_FEATURE_KEYS:
            if value is not None and not isinstance(value, bool):
                raise ValueError(f"{ticker} feature {key} must be boolean or null")
        elif key in STRING_FEATURE_KEYS:
            if value not in INSTRUMENT_TYPES:
                raise ValueError(f"{ticker} feature {key} is unsupported")
        else:
            finite_number(value, f"{ticker} feature {key}")


def validate_decision_run(run: dict[str, Any]) -> None:
    if not isinstance(run, dict) or set(run) != RUN_KEYS:
        raise ValueError("decision run contains unsupported or missing fields")
    if type(run.get("schema_version")) is not int or run["schema_version"] != SCHEMA_VERSION:
        raise ValueError("decision run has unsupported schema_version")
    run_id = run.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError("decision run has invalid run_id")
    scan_time = parse_iso_timestamp(run.get("scan_generated_at"), "scan_generated_at")
    captured_time = parse_iso_timestamp(run.get("captured_at"), "captured_at")
    if captured_time < scan_time:
        raise ValueError("decision run captured_at predates scan_generated_at")
    for field in ("scanner_version", "selection_model_version", "verification_model_version"):
        if not isinstance(run.get(field), str) or not VERSION_RE.fullmatch(run[field]):
            raise ValueError(f"decision run has invalid {field}")
    decisions = run.get("decisions")
    if not isinstance(decisions, list):
        raise ValueError("decision run decisions must be a list")
    if type(run.get("requested_count")) is not int or run["requested_count"] < 0:
        raise ValueError("decision run requested_count must be a nonnegative integer")
    if run["requested_count"] != len(decisions):
        raise ValueError("decision run requested_count does not match decisions")
    if not all(isinstance(row, dict) for row in decisions):
        raise ValueError("decision run decisions must contain objects")
    tickers: list[str] = []
    for row in decisions:
        ticker_value = row.get("ticker")
        if not isinstance(ticker_value, str):
            raise ValueError("decision run contains an invalid ticker")
        tickers.append(ticker_value)
    if len(set(tickers)) != len(tickers):
        raise ValueError("decision run contains duplicate tickers")
    if tickers != sorted(tickers):
        raise ValueError("decision run tickers must be sorted")
    expected_run_id = deterministic_run_id(
        run["scan_generated_at"],
        run["scanner_version"],
        run["selection_model_version"],
        run["verification_model_version"],
        tickers,
    )
    if run_id != expected_run_id:
        raise ValueError("decision run run_id does not match deterministic identity")

    for row in decisions:
        if set(row) != DECISION_KEYS:
            raise ValueError(f"{row.get('ticker')} decision contains unsupported or missing fields")
        ticker = row.get("ticker")
        if not isinstance(ticker, str) or not TICKER_RE.fullmatch(ticker):
            raise ValueError("decision contains invalid ticker")
        if row.get("decision_id") != f"{run_id}:{ticker}":
            raise ValueError(f"{ticker} decision has invalid decision_id")
        terminal_reason = row.get("terminal_reason")
        if terminal_reason not in TERMINAL_CLASS:
            raise ValueError(f"{ticker} decision has invalid terminal_reason")
        if row.get("decision_class") != TERMINAL_CLASS[terminal_reason]:
            raise ValueError(f"{ticker} decision class does not match terminal_reason")
        expected_lane = terminal_reason.removeprefix("selected_") if terminal_reason.startswith("selected_") else None
        if row.get("desk_lane") != expected_lane:
            raise ValueError(f"{ticker} desk_lane does not match terminal_reason")
        request_sources = row.get("request_sources")
        if not isinstance(request_sources, list) or not request_sources or len(set(request_sources)) != len(request_sources) or not set(request_sources) <= REQUEST_SOURCES:
            raise ValueError(f"{ticker} request_sources are invalid")
        stages = row.get("stages")
        if not isinstance(stages, dict) or set(stages) != STAGE_KEYS:
            raise ValueError(f"{ticker} stages are invalid")
        for key, value in stages.items():
            if key in {"prefilter_qualified", "verification_passed"}:
                if value is not None and type(value) is not bool:
                    raise ValueError(f"{ticker} stage {key} must be boolean or null")
            elif type(value) is not bool:
                raise ValueError(f"{ticker} stage {key} must be boolean")
        if stages["final_selected"] != terminal_reason.startswith("selected_"):
            raise ValueError(f"{ticker} final_selected does not match terminal_reason")
        source_error = row.get("source_error_code")
        if stages["prefilter_qualified"] is True and stages["prefilter_bypassed"]:
            raise ValueError(f"{ticker} cannot both qualify and bypass the prefilter")
        reached_prefilter = stages["prefilter_qualified"] is True or stages["prefilter_bypassed"]
        if terminal_reason == "source_unavailable":
            consistent = (
                not stages["source_fetched"]
                and not stages["discovery_pipeline_completed"]
                and not stages["context_excluded"]
                and stages["prefilter_qualified"] is None
                and not stages["prefilter_bypassed"]
                and not stages["verification_shortlisted"]
                and not stages["verification_omitted"]
                and stages["verification_passed"] is None
                and source_error in SOURCE_UNAVAILABLE_ERRORS
            )
        elif terminal_reason == "discovery_pipeline_failure":
            consistent = (
                stages["source_fetched"]
                and not stages["discovery_pipeline_completed"]
                and not stages["context_excluded"]
                and stages["prefilter_qualified"] is None
                and not stages["prefilter_bypassed"]
                and not stages["verification_shortlisted"]
                and not stages["verification_omitted"]
                and stages["verification_passed"] is None
                and source_error in DISCOVERY_PIPELINE_ERRORS
            )
        elif terminal_reason == "rejected_context_instrument":
            consistent = (
                stages["source_fetched"]
                and stages["discovery_pipeline_completed"]
                and stages["context_excluded"]
                and stages["prefilter_qualified"] is None
                and not stages["prefilter_bypassed"]
                and not stages["verification_shortlisted"]
                and not stages["verification_omitted"]
                and stages["verification_passed"] is None
                and source_error is None
            )
        elif terminal_reason == "rejected_prefilter":
            consistent = (
                stages["source_fetched"]
                and stages["discovery_pipeline_completed"]
                and not stages["context_excluded"]
                and stages["prefilter_qualified"] is False
                and not stages["prefilter_bypassed"]
                and not stages["verification_shortlisted"]
                and not stages["verification_omitted"]
                and stages["verification_passed"] is None
                and source_error is None
            )
        elif terminal_reason == "rejected_verification_budget":
            consistent = (
                stages["source_fetched"]
                and stages["discovery_pipeline_completed"]
                and not stages["context_excluded"]
                and reached_prefilter
                and not stages["verification_shortlisted"]
                and stages["verification_omitted"]
                and stages["verification_passed"] is None
                and source_error is None
            )
        elif terminal_reason == "rejected_verification":
            consistent = (
                stages["source_fetched"]
                and stages["discovery_pipeline_completed"]
                and not stages["context_excluded"]
                and reached_prefilter
                and stages["verification_shortlisted"]
                and not stages["verification_omitted"]
                and stages["verification_passed"] is False
                and source_error in VERIFICATION_ERRORS
            )
        else:
            consistent = (
                stages["source_fetched"]
                and stages["discovery_pipeline_completed"]
                and not stages["context_excluded"]
                and reached_prefilter
                and stages["verification_shortlisted"]
                and not stages["verification_omitted"]
                and stages["verification_passed"] is True
                and source_error is None
            )
        if not consistent:
            raise ValueError(f"{ticker} {terminal_reason} stages are inconsistent")
        coverage = row.get("feature_coverage")
        if coverage not in FEATURE_COVERAGE:
            raise ValueError(f"{ticker} has invalid feature_coverage")
        expected_coverage = (
            "unavailable"
            if not stages["source_fetched"]
            else "independently_verified"
            if stages["verification_passed"] is True and row.get("verification_score") is not None
            else "independently_corroborated_limited"
            if stages["verification_passed"] is True
            else "discovery_only"
        )
        if coverage != expected_coverage:
            raise ValueError(f"{ticker} feature_coverage contradicts stages and scores")
        if terminal_reason == "rejected_rank_capacity" and coverage != "independently_verified":
            raise ValueError(f"{ticker} rank-capacity rejection requires comparable verification")
        if terminal_reason in {"selected_core", "selected_on_deck"} and coverage != "independently_verified":
            raise ValueError(f"{ticker} selected lane requires comparable verification")
        if coverage != "independently_verified" and row.get("verification_score") is not None:
            raise ValueError(f"{ticker} verification_score requires full independent verification")
        if (row.get("verification_score") is None) != (row.get("verification_rank") is None):
            raise ValueError(f"{ticker} verification score/rank coverage is inconsistent")
        if (row.get("prefilter_score") is None) != (row.get("prefilter_rank") is None):
            raise ValueError(f"{ticker} prefilter score/rank coverage is inconsistent")
        if stages["prefilter_qualified"] is not True and row.get("prefilter_score") is not None:
            raise ValueError(f"{ticker} prefilter score requires ordinary qualification")
        finite_number(row.get("prefilter_score"), f"{ticker} prefilter_score")
        finite_number(row.get("verification_score"), f"{ticker} verification_score")
        for rank_field in ("prefilter_rank", "verification_rank"):
            rank = row.get(rank_field)
            if rank is not None and (isinstance(rank, bool) or not isinstance(rank, int) or rank < 1):
                raise ValueError(f"{ticker} has invalid {rank_field}")
        if row.get("source_error_code") not in SOURCE_ERROR_CODES:
            raise ValueError(f"{ticker} source_error_code is unsupported")

        for prefix in ("discovery", "verification"):
            session = row.get(f"{prefix}_market_session_date")
            provider = row.get(f"{prefix}_source_provider")
            fetched_at = row.get(f"{prefix}_source_fetched_at")
            status = row.get(f"{prefix}_source_status")
            features = row.get(f"{prefix}_features")
            if provider not in SOURCE_PROVIDERS or status not in SOURCE_STATUSES:
                raise ValueError(f"{ticker} {prefix} source metadata is unsupported")
            if session is not None:
                parse_session_date(session, f"{ticker} {prefix}_market_session_date")
            if fetched_at is not None:
                parse_iso_timestamp(fetched_at, f"{ticker} {prefix}_source_fetched_at")
            validate_features(features, f"{ticker} {prefix}")
            any_metadata = any(value is not None for value in (session, provider, fetched_at, status)) or bool(features)
            all_metadata = all(value is not None for value in (session, provider, fetched_at, status))
            if any_metadata and not all_metadata:
                raise ValueError(f"{ticker} {prefix} evidence is incomplete")
        discovery_present = row["discovery_source_provider"] is not None
        verification_present = row["verification_source_provider"] is not None
        if discovery_present != stages["source_fetched"]:
            raise ValueError(f"{ticker} discovery evidence contradicts source stage")
        if discovery_present and (
            row["discovery_source_provider"] != "Yahoo chart endpoint"
            or row["discovery_source_status"] != "available"
        ):
            raise ValueError(f"{ticker} discovery evidence must be available Yahoo evidence")
        if not discovery_present and row["discovery_features"]:
            raise ValueError(f"{ticker} unavailable discovery cannot carry features")
        if coverage in {"independently_verified", "independently_corroborated_limited"}:
            if not verification_present or not row["verification_features"]:
                raise ValueError(f"{ticker} verified coverage requires verification evidence")
        elif row["verification_features"]:
            raise ValueError(f"{ticker} non-passing verification cannot carry verified features")
        if verification_present and not stages["verification_shortlisted"]:
            raise ValueError(f"{ticker} verification evidence requires shortlist status")
        if verification_present:
            expected_verification_status = (
                "history_limited"
                if coverage == "independently_corroborated_limited"
                else "available"
            )
            if (
                row["verification_source_provider"] != "Nasdaq public historical endpoint"
                or row["verification_source_status"] != expected_verification_status
            ):
                raise ValueError(f"{ticker} verification evidence has invalid source provenance")

        codes = row.get("reason_codes")
        expected_codes = {terminal_reason, coverage, *(f"requested_{source}" for source in request_sources)}
        if stages["prefilter_bypassed"]:
            bypass = "core" if "core" in request_sources else "team_idea"
            expected_codes.add(f"prefilter_bypassed_{bypass}")
        if not isinstance(codes, list) or codes != sorted(expected_codes) or not set(codes) <= REASON_CODES:
            raise ValueError(f"{ticker} reason_codes are invalid")

    expected_prefilter_ranks = rank_scores({row["ticker"]: row["prefilter_score"] for row in decisions})
    expected_verification_ranks = rank_scores({row["ticker"]: row["verification_score"] for row in decisions})
    for row in decisions:
        ticker = row["ticker"]
        if row["prefilter_rank"] != expected_prefilter_ranks.get(ticker):
            raise ValueError(f"{ticker} prefilter_rank is not deterministic")
        if row["verification_rank"] != expected_verification_ranks.get(ticker):
            raise ValueError(f"{ticker} verification_rank is not deterministic")

    expected_selected = sum(row["decision_class"] == "selected" for row in decisions)
    if type(run.get("selected_count")) is not int or run["selected_count"] < 0:
        raise ValueError("decision run selected_count must be a nonnegative integer")
    if run["selected_count"] != expected_selected:
        raise ValueError("decision run selected_count does not match decisions")
    terminal_counts = run.get("terminal_counts")
    if (
        not isinstance(terminal_counts, dict)
        or set(terminal_counts) != set(TERMINAL_CLASS)
        or any(type(value) is not int or value < 0 for value in terminal_counts.values())
    ):
        raise ValueError("decision run terminal_counts must be exact nonnegative integers")
    expected_counts = {
        reason: sum(row["terminal_reason"] == reason for row in decisions)
        for reason in sorted(TERMINAL_CLASS)
    }
    if terminal_counts != expected_counts:
        raise ValueError("decision run terminal_counts do not match decisions")
    checksum = run.get("payload_sha256")
    if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
        raise ValueError("decision run has invalid payload_sha256")
    if checksum != decision_payload_sha256(run):
        raise ValueError("decision run payload_sha256 does not match payload")


def load_decision_runs(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    runs = []
    seen = set()
    for line_number, raw in enumerate(path.read_text().splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            run = strict_json_loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"invalid reliability decision JSON on line {line_number}") from exc
        validate_decision_run(run)
        if run["run_id"] in seen:
            raise ValueError(f"duplicate reliability run_id {run['run_id']}")
        seen.add(run["run_id"])
        runs.append(run)
    return runs


def load_decision_runs_locked(path: Path) -> list[dict[str, Any]]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
        try:
            return load_decision_runs(path)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def same_decision_run(left: dict[str, Any], right: dict[str, Any]) -> bool:
    ignored = {"captured_at", "payload_sha256"}
    return {key: value for key, value in left.items() if key not in ignored} == {
        key: value for key, value in right.items() if key not in ignored
    }


def append_decision_run_unlocked(path: Path, run: dict[str, Any], existing: list[dict[str, Any]]) -> bool:
    for item in existing:
        if item["run_id"] == run["run_id"]:
            if not same_decision_run(item, run):
                raise ValueError(f"run_id {run['run_id']} already exists with different decisions")
            return False
    ledger_existed = path.exists()
    original_size = path.stat().st_size if ledger_existed else 0
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
        os.fchmod(descriptor, 0o640)
        with os.fdopen(descriptor, "a") as ledger:
            descriptor = None
            ledger.write(json.dumps(run, sort_keys=True, separators=(",", ":")) + "\n")
            ledger.flush()
            os.fsync(ledger.fileno())
        if not ledger_existed:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        return True
    except Exception:
        if descriptor is not None:
            os.close(descriptor)
        if path.exists() and path.stat().st_size > original_size:
            with path.open("r+b") as ledger:
                ledger.truncate(original_size)
                ledger.flush()
                os.fsync(ledger.fileno())
        if not ledger_existed:
            path.unlink(missing_ok=True)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        raise


def append_decision_run(path: Path, run: dict[str, Any]) -> bool:
    validate_decision_run(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            return append_decision_run_unlocked(path, run, load_decision_runs(path))
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def write_latest_run(path: Path, run: dict[str, Any]) -> None:
    validate_decision_run(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=f".{path.name}.", delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            json.dump(run, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o640)
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def paths_alias(first: Path, second: Path) -> bool:
    if first.resolve() == second.resolve():
        return True
    try:
        return os.path.samefile(first, second)
    except FileNotFoundError:
        return False


def record_decision_run(ledger_path: Path, latest_path: Path, run: dict[str, Any]) -> bool:
    """Append and advance latest under one lock; an old retry cannot regress latest."""
    lock_path = ledger_path.with_suffix(ledger_path.suffix + ".lock")
    destinations = (("ledger", ledger_path), ("latest", latest_path), ("lock", lock_path))
    for index, (first_name, first_path) in enumerate(destinations):
        for second_name, second_path in destinations[index + 1 :]:
            if paths_alias(first_path, second_path):
                raise ValueError(
                    f"reliability {first_name} and {second_name} paths must be distinct"
                )
    validate_decision_run(run)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            existing = load_decision_runs(ledger_path)
            ledger_existed = ledger_path.exists()
            original_size = ledger_path.stat().st_size if ledger_existed else 0
            appended = append_decision_run_unlocked(ledger_path, run, existing)
            all_runs = [*existing, run] if appended else existing
            latest_run = max(
                all_runs,
                key=lambda item: (
                    parse_iso_timestamp(item["scan_generated_at"], "scan_generated_at"),
                    parse_iso_timestamp(item["captured_at"], "captured_at"),
                    item["run_id"],
                ),
            )
            try:
                write_latest_run(latest_path, latest_run)
            except Exception:
                try:
                    published = strict_json_loads(latest_path.read_text()) == latest_run
                except (OSError, json.JSONDecodeError, ValueError):
                    published = False
                if published:
                    return appended
                if appended:
                    with ledger_path.open("r+b") as ledger:
                        ledger.truncate(original_size)
                        ledger.flush()
                        os.fsync(ledger.fileno())
                    if not ledger_existed:
                        ledger_path.unlink(missing_ok=True)
                    directory_fd = os.open(ledger_path.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                raise
            return appended
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def record_command(args: argparse.Namespace) -> int:
    run = strict_json_loads(args.run.read_text())
    validate_decision_run(run)
    appended = record_decision_run(args.ledger, args.latest, run)
    print(json.dumps({"ok": True, "run_id": run["run_id"], "appended": appended, "decisions": len(run["decisions"])}))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Record immutable SignalDesk selection-funnel decisions")
    subparsers = parser.add_subparsers(dest="command", required=True)
    record = subparsers.add_parser("record")
    record.add_argument("--run", type=Path, required=True)
    record.add_argument("--ledger", type=Path, required=True)
    record.add_argument("--latest", type=Path, required=True)
    record.set_defaults(handler=record_command)
    args = parser.parse_args()
    return args.handler(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        raise SystemExit(1)
