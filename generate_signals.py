#!/usr/bin/env python3
"""Generate Signal Desk's signals.json feed.

v1 intentionally uses seeded candidate inputs, but the pipeline is real:
seed candidates -> score -> action-first recommendation -> validate -> write feed.
Future live data modules should update the seed fields or replace load_seed_feed(), not the UI.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import urllib.parse
import urllib.request
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import market_board
from target_integrity import validate_observed_target
from universe_scan import SECTOR_MAP, calculate_risk_reward, fetch_verified_chart, paced_rel_volume
from next_open_plans import ACTIVE_STATUSES, attach_plan_proposals, validate_plan_fields

ROOT = Path(__file__).resolve().parent
DEFAULT_SEED = ROOT / "seed_candidates.json"
DEFAULT_OUT = ROOT / "signals.json"
DEFAULT_SIDECAR = ROOT / "web" / "signals.json"
DEFAULT_PRICE_SNAPSHOT = ROOT / "price_volume_snapshot.json"
DEFAULT_REGIME_SNAPSHOT = ROOT / "market_regime_snapshot.json"

# Every sector a ticker can be assigned has its own ETF; `market` (SPY) covers tickers without one.
SECTOR_ETFS = {
    "semiconductors": "SOXX",
    "software": "IGV",
    "mega_cap_tech": "QQQ",
    "crypto_beta": "BLOK",
    "fintech": "FINX",
    "auto_ev": "CARZ",
    "banks": "XLF",
    "energy": "XLE",
    "healthcare": "XLV",
    "industrials": "XLI",
    "consumer_discretionary": "XLY",
    "consumer_staples": "XLP",
    "market": "SPY",
}
# The market-wide regime: if any of these fail or disagree on the session, every record fails closed.
MARKET_WIDE_VERIFIED_SYMBOLS = ("SPY", "QQQ", "IWM")
MARKET_WIDE_REQUIRED_SYMBOLS = (*MARKET_WIDE_VERIFIED_SYMBOLS, "^VIX")

MAX_INTRADAY_AGE_MINUTES = 15.0
MAX_INTERNAL_PRICE_DIVERGENCE_PCT = 1.0


def parse_source_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


COMPLETED_RESEARCH_STATES = {"regular_closed", "closed_after_session"}
COMPLETED_RESEARCH_POINT_KEYS = {"t", "o", "h", "l", "c", "vwap"}


def validated_completed_research_series(value: Any, session_date: str) -> list[dict[str, Any]] | None:
    """Return a bounded observational candle series or fail closed."""
    if type(value) is not list or not 6 <= len(value) <= 96:
        return None
    clean: list[dict[str, Any]] = []
    previous_timestamp: int | None = None
    for point in value:
        if type(point) is not dict or set(point) != COMPLETED_RESEARCH_POINT_KEYS:
            return None
        timestamp = point.get("t")
        if type(timestamp) is not int or (previous_timestamp is not None and timestamp <= previous_timestamp):
            return None
        try:
            observed_session = datetime.fromtimestamp(timestamp, timezone.utc).astimezone(ZoneInfo("America/New_York")).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
        if observed_session != session_date:
            return None
        prices = {key: point.get(key) for key in ("o", "h", "l", "c")}
        if not all(type(item) in {int, float} and math.isfinite(float(item)) and float(item) > 0 for item in prices.values()):
            return None
        low, high = float(prices["l"]), float(prices["h"])
        if low > high or not all(low <= float(prices[key]) <= high for key in ("o", "c")):
            return None
        vwap = point.get("vwap")
        if vwap is not None and not (type(vwap) in {int, float} and math.isfinite(float(vwap)) and float(vwap) > 0):
            return None
        clean.append(dict(point))
        previous_timestamp = timestamp
    return clean


def completed_session_research_readiness(seed: dict[str, Any], sources: dict[str, dict[str, Any]]) -> tuple[bool, str | None, list[str]]:
    """Authorize only a bounded, non-actionable completed-session candle projection."""
    blockers: list[str] = []
    intraday = sources["intraday"]
    daily = sources["daily"]
    session_state = intraday.get("session_state")
    session_date = intraday.get("market_session_date")
    if session_state not in COMPLETED_RESEARCH_STATES:
        blockers.append("intraday session is not completed")
    if type(session_date) is not str:
        blockers.append("completed research session date is unavailable")
        session_date = None
    if intraday.get("status") != "available" or intraday.get("provider") != "Yahoo chart endpoint":
        blockers.append("completed intraday research source is unavailable or unapproved")
    latest = parse_source_timestamp(intraday.get("latest_bar_at"))
    if parse_source_timestamp(intraday.get("fetched_at")) is None or latest is None:
        blockers.append("completed intraday research timestamps are unavailable")
    elif session_date and latest.astimezone(ZoneInfo("America/New_York")).date().isoformat() != session_date:
        blockers.append("completed intraday timestamp does not match its declared session")

    daily_session = daily.get("market_session_date")
    if daily.get("status") != "available" or daily.get("provider") != "Nasdaq public historical endpoint":
        blockers.append("daily research source is unavailable or unapproved")
    if parse_source_timestamp(daily.get("fetched_at")) is None:
        blockers.append("daily research timestamp is unavailable")
    if daily.get("history_limited") is True:
        blockers.append("daily research history is limited")
    if session_date and type(daily_session) is str:
        try:
            completed_date = datetime.fromisoformat(session_date).date()
            prior_date = datetime.fromisoformat(daily_session).date()
        except ValueError:
            blockers.append("research market session date is invalid")
        else:
            expected_days = 3 if completed_date.weekday() == 0 else 1
            if (completed_date - prior_date).days != expected_days:
                blockers.append("daily research session is not the conservative immediately preceding session")
    else:
        blockers.append("daily research session date is unavailable")

    for key in ("news", "event_calendar", "market_regime", "corporate_actions"):
        source = sources[key]
        if source.get("status") != "available" or parse_source_timestamp(source.get("fetched_at")) is None:
            blockers.append(f"{key.replace('_', ' ')} research lane is unavailable")
    if sources["corporate_actions"].get("review_required") is True:
        blockers.append("corporate-action review is required")

    raw_intraday = seed.get("intraday") if type(seed.get("intraday")) is dict else {}
    if not session_date or validated_completed_research_series(raw_intraday.get("series"), session_date) is None:
        blockers.append("completed intraday research series is malformed or unbounded")
    return not blockers, session_date, blockers


# Verified daily history is the recent completed session when it ends 1-4 calendar days before the market
# session: the prior weekday, or a weekend plus a one-day holiday. Further back, it is stale. Both the
# open-market check and the after-close lag wording use this one window.
RECENT_DAILY_SESSION_MIN_DAYS = 1
RECENT_DAILY_SESSION_MAX_DAYS = 4


def daily_session_is_recent(days_behind: int) -> bool:
    return RECENT_DAILY_SESSION_MIN_DAYS <= days_behind <= RECENT_DAILY_SESSION_MAX_DAYS


def verified_daily_days_behind_completed_session(
    session_state: str, daily_session: str, intraday_session: str, final_price_session: str,
) -> int | None:
    """How many calendar days verified daily history ends before a completed session, when the Yahoo bars
    and quote agree on that session. Otherwise None.

    On the evening of a session, verified Nasdaq history still ends at an earlier session. That is a lag
    or, beyond the recent window, stale history. Neither is a disagreement between sources. A final price
    with no session date can't contradict the bars, and its own missing-session blocker still applies.
    """
    if session_state not in COMPLETED_RESEARCH_STATES or not daily_session or not intraday_session:
        return None
    if final_price_session not in ("", intraday_session):
        return None
    try:
        days_behind = (datetime.fromisoformat(intraday_session).date() - datetime.fromisoformat(daily_session).date()).days
    except ValueError:
        return None
    return days_behind if days_behind > 0 else None


def sector_etf_unavailable(source_health: Any) -> str | None:
    """Name the sector ETF when it alone made a record's market_regime lane unavailable.

    The market-wide regime passed but this sector's ETF was missing or off-session.
    """
    lane = source_health.get("market_regime") if isinstance(source_health, dict) else None
    etf = lane.get("unavailable_sector_etf") if isinstance(lane, dict) else None
    return etf if etf in SECTOR_ETFS.values() else None


def data_integrity_gate(seed: dict[str, Any]) -> dict[str, Any]:
    raw_health = seed.get("source_health")
    health: dict[str, Any] = raw_health if isinstance(raw_health, dict) else {}
    blockers: list[str] = []
    warnings = ["single-provider internal verification only; independent price corroboration is not connected"]
    labels = {
        "daily": "daily source is unavailable",
        "intraday": "intraday source is unavailable",
        "final_price": "final price refresh is unavailable",
        "news": "news source is unavailable",
        "event_calendar": "event calendar source is unavailable",
        "market_regime": "market and sector source is unavailable",
        "corporate_actions": "corporate-action source is unavailable",
    }
    display_names = {
        "daily": "daily",
        "intraday": "intraday",
        "final_price": "final price",
        "news": "news",
        "event_calendar": "event calendar",
        "market_regime": "market and sector",
        "corporate_actions": "corporate actions",
    }
    unavailable_sector_etf = sector_etf_unavailable(health)
    if unavailable_sector_etf:
        labels["market_regime"] = f"sector ETF {unavailable_sector_etf} unavailable"
    sources: dict[str, dict[str, Any]] = {}
    for key, message in labels.items():
        value = health.get(key)
        source = value if isinstance(value, dict) else {}
        sources[key] = source
        if source.get("status") != "available":
            blockers.append(message)
        elif parse_source_timestamp(source.get("fetched_at")) is None:
            blockers.append(f"{display_names[key]} fetch timestamp is unavailable")

    for key in ("daily", "intraday", "final_price"):
        if not sources[key].get("market_session_date"):
            blockers.append(f"{display_names[key]} market session is unavailable")

    daily_bar_count = sources["daily"].get("bar_count")
    required_daily_bars = sources["daily"].get("required_bar_count")
    if sources["daily"].get("history_limited"):
        blockers.append(f"verified daily history has only {daily_bar_count} bars; {required_daily_bars} required for trade guidance")

    reference_times = [
        parsed
        for parsed in (parse_source_timestamp(source.get("fetched_at")) for source in sources.values())
        if parsed is not None
    ]
    latest_intraday = parse_source_timestamp(sources["intraday"].get("latest_bar_at"))
    intraday_age_minutes = None
    intraday_session_state = str(sources["intraday"].get("session_state") or "unknown")
    intraday_freshness_basis = "completed_session" if intraday_session_state in {"regular_closed", "closed_after_session"} else "wall_clock"
    daily_session = str(sources["daily"].get("market_session_date") or "")
    intraday_session = str(sources["intraday"].get("market_session_date") or "")
    final_price_session = str(sources["final_price"].get("market_session_date") or "")
    market_session_date = None
    if intraday_session_state == "regular_open":
        if intraday_session and intraday_session == final_price_session:
            market_session_date = intraday_session
        elif intraday_session and final_price_session:
            blockers.append("intraday and final-price market sessions disagree")
        if daily_session and market_session_date:
            try:
                daily_date = datetime.fromisoformat(daily_session).date()
                current_date = datetime.fromisoformat(market_session_date).date()
                completed_session_age = (current_date - daily_date).days
            except ValueError:
                blockers.append("market session date is invalid")
            else:
                if not daily_session_is_recent(completed_session_age):
                    blockers.append("daily session is not the recent completed session for the open market")
    else:
        sessions = {daily_session, intraday_session, final_price_session} - {""}
        daily_days_behind = verified_daily_days_behind_completed_session(
            intraday_session_state, daily_session, intraday_session, final_price_session,
        )
        if len(sessions) == 1:
            market_session_date = next(iter(sessions))
        elif daily_days_behind is not None:
            # The bars and quote agree on the completed session; only verified history is behind. Name
            # that rather than calling it a disagreement. Its close is never compared with the session's
            # prices, and either blocker keeps trade guidance closed.
            market_session_date = intraday_session
            if daily_session_is_recent(daily_days_behind):
                blockers.append(
                    f"verified daily history does not include the completed {intraday_session} session yet"
                    f" (latest verified session: {daily_session})"
                )
            else:
                blockers.append(
                    f"verified daily history is stale (latest verified session: {daily_session};"
                    f" completed session: {intraday_session})"
                )
        elif len(sessions) > 1:
            blockers.append("daily, intraday, and final-price market sessions disagree")
    if market_session_date is None and not any("market sessions disagree" in blocker for blocker in blockers):
        blockers.append("market session date is unavailable")
    if latest_intraday is None:
        blockers.append("intraday latest-bar timestamp is unavailable")
    elif reference_times:
        age_reference = datetime.now(timezone.utc) if intraday_session_state == "regular_open" else max(reference_times)
        intraday_age_minutes = round((age_reference - latest_intraday).total_seconds() / 60.0, 1)
        latest_intraday_session = latest_intraday.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        declared_intraday_session = sources["intraday"].get("market_session_date")
        if declared_intraday_session and latest_intraday_session != declared_intraday_session:
            blockers.append("intraday latest-bar timestamp does not match its declared market session")
        if intraday_age_minutes < -5:
            blockers.append("intraday latest-bar timestamp is in the future")
        elif intraday_freshness_basis == "wall_clock" and intraday_age_minutes > MAX_INTRADAY_AGE_MINUTES:
            blockers.append(f"intraday bar is stale ({intraday_age_minutes:.1f} minutes old)")
    else:
        blockers.append("source fetch timestamps are unavailable")

    prices: dict[str, float] = {}
    for key in ("daily", "intraday", "final_price"):
        value = sources[key].get("price")
        if isinstance(value, (int, float)) and math.isfinite(float(value)) and float(value) > 0:
            prices[key] = float(value)
    price_divergence_pct = None
    if len(prices) != 3:
        blockers.append("daily, intraday, and final prices are not all available")
    else:
        # Compare only prices from the gate's market session. A lane on another session carries that
        # session's close, so the gap would be the market's move, not a disagreement. Every case that
        # leaves fewer than two same-session prices already has a session blocker. While the market is
        # open, the daily close is never the current price.
        price_lanes = ("intraday", "final_price") if intraday_session_state == "regular_open" else ("daily", "intraday", "final_price")
        lane_sessions = {"daily": daily_session, "intraday": intraday_session, "final_price": final_price_session}
        comparable_prices = [
            prices[key] for key in price_lanes
            if market_session_date is not None and lane_sessions[key] == market_session_date
        ]
        if len(comparable_prices) >= 2:
            price_divergence_pct = round((max(comparable_prices) - min(comparable_prices)) / min(comparable_prices) * 100.0, 3)
            if price_divergence_pct > MAX_INTERNAL_PRICE_DIVERGENCE_PCT:
                blockers.append(f"source prices disagree by {price_divergence_pct:.3f}%")

    if sources["corporate_actions"].get("review_required"):
        blockers.append("recent split requires corporate-action review before technical guidance")

    providers = sorted({str(source.get("provider")) for source in sources.values() if source.get("provider")})
    price_providers = {
        str(sources[key].get("provider"))
        for key in ("daily", "intraday", "final_price")
        if sources[key].get("provider")
    }
    cross_source = len(price_providers) >= 2
    warnings = (
        ["cross-source agreement passed, but public endpoints are not execution-grade and have no availability SLA"]
        if cross_source
        else warnings
    )
    verified_status = "verified_cross_source" if cross_source else "verified_internal"
    research_ready, research_session_date, research_blockers = completed_session_research_readiness(seed, sources)
    return {
        "schema_version": 1,
        "status": verified_status if not blockers else "blocked",
        "trade_ready": not blockers,
        "research_ready": research_ready,
        "research_session_date": research_session_date,
        "research_blockers": research_blockers,
        "market_session_date": market_session_date,
        "intraday_age_minutes": intraday_age_minutes,
        "intraday_session_state": intraday_session_state,
        "intraday_freshness_basis": intraday_freshness_basis,
        "price_divergence_pct": price_divergence_pct,
        "blockers": blockers,
        "warnings": warnings,
        "providers": providers,
    }


def apply_data_integrity_gate(seed: dict[str, Any]) -> dict[str, Any]:
    gate = data_integrity_gate(seed)
    seed["data_integrity"] = gate
    return gate

# The scanner's map is the one sector source; tests/test_sector_context_and_buy_vetoes.py checks they agree.
TICKER_SECTOR = dict(SECTOR_MAP)


@dataclass(frozen=True)
class ScoreResult:
    day_score: int
    swing_score: int
    trap_score: int
    visible_score: int
    rec_class: str
    rec_line: str
    rec_text: str
    lists: list[str]
    ranks: dict[str, int]


ACTIVE_TRADE_LISTS = {"day", "swing"}
BLOCKED_CANDIDATE_FIELDS = {
    # build_candidate()'s published schema plus the two blocked-news disclosure fields.
    "company", "price", "day", "rel", "setup", "score", "dayScore", "swingScore",
    "trapScore", "rec", "recClass", "recLine", "recText", "catalyst",
    "catalyst_detail", "sector", "list", "desk_lane", "rank", "why", "doNot",
    "chart", "trend", "pattern", "metrics", "plan", "friends", "news", "intraday",
    "risk_reward", "event_risk", "source_health", "data_integrity", "quality_gate",
    "decision", "teamIdea", "news_count", "news_guidance", "research_snapshot", "watch",
}
BLOCKED_LIST_VALUES = {"core", "on_deck", "friend", "avoid", "team_idea", "watch"}
BLOCKED_RANK_FIELDS = {"core", "on_deck", "friend", "avoid", "team_idea"}
BLOCKED_INTRADAY_SAFE_FIELDS = {
    "bars", "price", "series", "series_source", "session_change", "status",
}
BLOCKED_DECISION_ACTION_FIELDS = {
    "entry_rule", "risk_rule", "target_rule", "avoid_rule", "why_selected",
    "what_to_watch_next", "primary_price", "risk_price", "target_price",
}
METRIC_FIELDS = ("Trend", "Volume", "Catalyst", "Technical", "Risk/R", "Timing", "Market")
BLOCKED_PROSE_FIELDS = ("recLine", "recText", "why", "doNot")
BLOCKED_DECISION_PROSE_FIELDS = ("action", "verdict", "one_sentence_verdict")
BLOCKED_NEWS_GUIDANCE = "Research only; raw news prose withheld."
BLOCKED_SMART_GUIDANCE = "Research only; smart-money guidance withheld."
BLOCKED_SMART_PROSE_FIELDS = ("verdict", "read", "trade_impact", "action_note", "signal_read")
BLOCKED_SOURCE_HEALTH_LANES = {
    "daily", "final_price", "quote", "intraday", "news", "event_calendar",
    "market_regime", "corporate_actions",
}
BLOCKED_SOURCE_HEALTH_FIELDS = {
    "provider", "status", "fetched_at", "latest_bar_at", "latest_quote_at",
    "latest_history_bar_at", "market_session_date", "history_session_date",
    "session_state", "regular_session_start_at", "regular_session_end_at",
    "price", "bar_count", "required_bar_count", "history_limited",
    "cross_source_price_divergence_pct", "window_start", "window_end",
    "sessions_since_latest_split", "review_required", "agreement_status",
}
KNOWN_SOURCE_PROVIDERS = {
    "Yahoo chart endpoint", "Yahoo search endpoint", "Yahoo calendar endpoint",
    "Yahoo chart events", "Nasdaq public historical endpoint",
    "Nasdaq public earnings calendar", "Nasdaq public splits calendar",
    "Yahoo chart events + Nasdaq public splits calendar", "Nasdaq historical + Yahoo VIX quote",
}
KNOWN_SOURCE_STATUSES = {
    "available", "unavailable", "partial", "error", "stale", "fresh", "verified",
    "verified_internal", "verified_cross_source", "history_limited",
}
KNOWN_SESSION_STATES = {"pre", "pre_market", "regular", "regular_open", "post", "post_market", "closed"}
KNOWN_AGREEMENT_STATUSES = {"agree", "disagree", "unknown", "unavailable"}
RAW_NEWS_PROSE_FIELDS = {"title", "headline", "summary", "body", "article"}
ACTIONABLE_PROSE_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"\b(?:buy|sell|enter|exit|add|trim|accumulate)\b\s*(?:$|[.!;,]|above\b|below\b|at\b|near\b|around\b|on\b|if\b|when\b|after\b|before\b|once\b|only\b|until\b|now\b|\$?\d)",
    r"\b(?:buy|sell)\s+(?:setup|signal|idea|opportunity)\b",
    r"\bgo\s+(?:long|short)\b(?:\s+(?:at|above|below|near)\s+\$?\d)?",
    r"\b(?:long|short)\b(?![- ](?:term|interest)\b)(?:\s+[A-Z][A-Z0-9.]{0,9})?\s+(?:(?:at|above|below|near|around)\s+\$?\d|now\b|\$?\d)",
    r"\bscale\s+in\b(?:.{0,24}\b(?:at|above|below|near)\s+\$?\d)?",
    r"\bdefined[- ]risk\b",
    r"\b(?:buy|sell|entry|stop(?:[- ]loss)?|target(?:\s*[12])?|confirmation|trigger)\b(?:\s+(?:level|price))?\s*(?:is\b|at\b|above\b|below\b|near\b|around\b|of\b|to\b|on\b|if\b|when\b|after\b|before\b|once\b|only\b|=|:|@|\$?\d)",
    r"\brisk[- ]?at\s+\$?\d",
    r"\bwait\s+for\s+(?:a\s+)?confirmation\b",
    r"\b(?:hold|reclaim|break|breakout|lose|loses|cross|chase|avoid|skip)\b.{0,24}\b(?:above|below|past|near)\s+\$?\d",
    r"\b\d+(?:\.\d+)?\s*(?:R(?:/R)?\b|x\s+risk\b|[- ]to[- ]1\b)",
    r"\bR(?:/R)?\s*(?:multiple|ratio)?\s*(?:is\b|of\b|=|:)\s*\d+(?:\.\d+)?",
    r"\b1\s*:\s*\d+(?:\.\d+)?\s+(?:risk[- ]?reward|R/R)\b",
))


def prose_is_actionable(value: Any) -> bool:
    """Identify executable trade prose without rejecting neutral blocker metadata."""
    return isinstance(value, str) and any(pattern.search(value) for pattern in ACTIONABLE_PROSE_PATTERNS)


def publication_is_blocked(candidate: dict[str, Any]) -> bool:
    """Block research only when neither current nor completed-session evidence is trusted."""
    integrity = candidate.get("data_integrity")
    if not isinstance(integrity, dict):
        return True
    if integrity.get("trade_ready") is True:
        return False
    return not (
        integrity.get("research_ready") is True
        and integrity.get("research_blockers") == []
    )


def action_is_authorized(candidate: dict[str, Any]) -> bool:
    """Require exact integrity and quality authority for an active action."""
    integrity = candidate.get("data_integrity")
    quality = candidate.get("quality_gate")
    return (
        isinstance(integrity, dict)
        and integrity.get("trade_ready") is True
        and isinstance(quality, dict)
        and quality.get("active_buy_allowed") is True
    )


def neutralize_quality_blocked_decision(value: Any) -> dict[str, Any]:
    """Preserve verified research rules while replacing only action authority."""
    decision = deepcopy(value) if type(value) is dict else {}
    decision.update({
        "version": "decision-v1",
        "verdict": "Verified research — WAIT",
        "action": "WAIT",
        "one_sentence_verdict": "Verified research is available, but an active BUY is not cleared.",
    })
    return decision


def neutralize_quality_blocked_action(candidate: dict[str, Any]) -> dict[str, Any]:
    """Keep verified research intact while removing an uncleared active action."""
    if action_is_authorized(candidate):
        return candidate
    if "intraday" in candidate:
        candidate["intraday"] = neutralize_quality_blocked_intraday(candidate.get("intraday"))
    if candidate.get("recClass") in {"wait", "no"}:
        candidate["rec"] = "WAIT"
        if prose_is_actionable(candidate.get("recText")):
            candidate["recText"] = "Verified research is visible; active BUY is not cleared by the quality gate."
        decision = candidate.get("decision")
        if type(decision) is dict and (
            decision.get("action") not in {None, "WAIT"}
            or any(prose_is_actionable(decision.get(key)) for key in BLOCKED_DECISION_PROSE_FIELDS)
        ):
            candidate["decision"] = neutralize_quality_blocked_decision(decision)
        return candidate
    candidate.update({
        "rec": "WAIT",
        "recClass": "wait",
        "recLine": "WAIT — verified research; no fresh BUY",
        "recText": "Verified research is visible; active BUY is not cleared by the quality gate.",
        "decision": neutralize_quality_blocked_decision(candidate.get("decision")),
    })
    return candidate


def normalized_indicator(value: Any) -> str:
    text = str(value)
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", text)
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def intraday_authority_key(key: Any) -> bool:
    """Return whether an intraday key name implies publication authority."""
    normalized = normalized_indicator(key)
    tokens = normalized.split()
    authority_term = re.compile(r"^(?:action|confirm|signal|ready|readiness|status)")
    if any(authority_term.match(token) for token in tokens):
        return True
    compact = "".join(tokens)
    return compact.endswith((
        "action", "actionable", "confirmation", "confirmed", "signal",
        "ready", "readiness", "status",
    ))


def neutralize_quality_blocked_intraday(value: Any) -> Any:
    """Remove nested action-authority aliases while retaining observational research."""
    if type(value) is not dict:
        return value
    clean = deepcopy(value)
    unsafe_statuses = {"buy", "buy ready", "buyready", "cleared", "pass", "ready"}
    for key in tuple(clean):
        normalized = normalized_indicator(key)
        if normalized == "status":
            if normalized_indicator(clean[key]) in unsafe_statuses:
                clean[key] = "withheld"
        elif intraday_authority_key(key):
            del clean[key]
    return clean


def blocked_intraday_forbidden_fields(intraday: dict[Any, Any], *, research_ready: bool = False) -> list[Any]:
    """Fail closed: blocked intraday data may contain only observational fields."""
    forbidden = []
    for key, value in intraday.items():
        normalized = normalized_indicator(key).replace(" ", "_")
        if normalized == "status":
            expected = "completed_session_research" if research_ready else "withheld"
            if key != "status" or value != expected:
                forbidden.append(key)
        elif normalized not in BLOCKED_INTRADAY_SAFE_FIELDS:
            forbidden.append(key)
        elif intraday_authority_key(key):
            forbidden.append(key)
    return forbidden


def blocked_news_findings(news: Any) -> tuple[list[str], list[str]]:
    """Return raw-prose paths and malformed paths in a blocked news lane."""
    if not isinstance(news, list):
        return [], ["news"]
    raw_prose: list[str] = []
    malformed: list[str] = []
    for index, item in enumerate(news):
        if not isinstance(item, dict):
            malformed.append(f"news[{index}]")
            continue
        for key, value in item.items():
            normalized = normalized_indicator(key).replace(" ", "_")
            if normalized not in RAW_NEWS_PROSE_FIELDS:
                continue
            path = f"news[{index}].{key}"
            if not isinstance(value, str):
                malformed.append(path)
            elif value.strip():
                raw_prose.append(path)
    return raw_prose, malformed


def finite_number(value: Any) -> bool:
    return type(value) in {int, float} and math.isfinite(float(value))


COMPLETED_RESEARCH_PROVIDER = "Yahoo 5-minute completed-session bars"
COMPLETED_RESEARCH_SOURCE_LABEL = "Open source item"
COMPLETED_RESEARCH_SOURCE_HOST = "finance.yahoo.com"
COMPLETED_RESEARCH_SUMMARY_FIELDS = {"open", "high", "low", "close", "change_pct"}


def completed_research_summary(series: list[dict[str, Any]]) -> dict[str, float]:
    opened = float(series[0]["o"])
    closed = float(series[-1]["c"])
    return {
        "open": opened,
        "high": max(float(row["h"]) for row in series),
        "low": min(float(row["l"]) for row in series),
        "close": closed,
        "change_pct": round((closed / opened - 1.0) * 100.0, 4),
    }


def generic_completed_research_sources(value: Any) -> list[dict[str, str]]:
    if type(value) is not list:
        return []
    clean: list[dict[str, str]] = []
    for item in value[:5]:
        if type(item) is not dict:
            continue
        published_at, url = item.get("published_at"), item.get("url")
        if type(published_at) is not str or parse_source_timestamp(published_at) is None:
            continue
        if type(url) is not str or len(url) > 2000:
            continue
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or parsed.hostname != COMPLETED_RESEARCH_SOURCE_HOST:
            continue
        clean.append({
            "label": COMPLETED_RESEARCH_SOURCE_LABEL,
            "published_at": published_at,
            "url": url,
        })
    return clean


def build_completed_research_snapshot(candidate: dict[str, Any]) -> dict[str, Any]:
    integrity = candidate.get("data_integrity")
    if type(integrity) is not dict or integrity.get("research_ready") is not True:
        return {}
    session_date = integrity.get("research_session_date")
    if type(session_date) is not str:
        return {}
    raw_intraday = candidate.get("intraday")
    intraday: dict[str, Any] = raw_intraday if type(raw_intraday) is dict else {}
    series = validated_completed_research_series(intraday.get("series"), session_date)
    if series is None:
        return {}
    return {
        "version": 2,
        "session_date": session_date,
        "provider": COMPLETED_RESEARCH_PROVIDER,
        "summary": completed_research_summary(series),
        "source_items": generic_completed_research_sources(candidate.get("news")),
    }


def sanitize_completed_research_snapshot(value: Any) -> dict[str, Any]:
    if type(value) is not dict or set(value) != {"version", "session_date", "provider", "summary", "source_items"}:
        return {}
    if value.get("version") != 2 or value.get("provider") != COMPLETED_RESEARCH_PROVIDER:
        return {}
    session_date = value.get("session_date")
    if type(session_date) is not str:
        return {}
    try:
        if datetime.fromisoformat(session_date).date().isoformat() != session_date:
            return {}
    except ValueError:
        return {}
    summary = value.get("summary")
    if type(summary) is not dict or set(summary) != COMPLETED_RESEARCH_SUMMARY_FIELDS:
        return {}
    if not all(finite_number(summary.get(key)) for key in COMPLETED_RESEARCH_SUMMARY_FIELDS):
        return {}
    opened, high, low, closed = (float(summary[key]) for key in ("open", "high", "low", "close"))
    if min(opened, high, low, closed) <= 0 or low > min(opened, closed) or high < max(opened, closed) or low > high:
        return {}
    expected_change = round((closed / opened - 1.0) * 100.0, 4)
    if abs(float(summary["change_pct"]) - expected_change) > 0.0001:
        return {}
    source_items = value.get("source_items")
    if type(source_items) is not list or len(source_items) > 5:
        return {}
    clean_sources: list[dict[str, str]] = []
    for item in source_items:
        if type(item) is not dict or set(item) != {"label", "published_at", "url"}:
            return {}
        if item.get("label") != COMPLETED_RESEARCH_SOURCE_LABEL:
            return {}
        published_at, url = item.get("published_at"), item.get("url")
        if type(published_at) is not str or parse_source_timestamp(published_at) is None:
            return {}
        if type(url) is not str or len(url) > 2000:
            return {}
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or parsed.hostname != COMPLETED_RESEARCH_SOURCE_HOST:
            return {}
        clean_sources.append(dict(item))
    return {
        "version": 2,
        "session_date": session_date,
        "provider": COMPLETED_RESEARCH_PROVIDER,
        "summary": dict(summary),
        "source_items": clean_sources,
    }


def sanitize_blocked_intraday(value: Any, *, retain_completed_series: bool = False, session_date: str | None = None) -> dict[str, Any]:
    if type(value) is not dict:
        return {"status": "withheld"}
    clean: dict[str, Any] = {}
    if type(value.get("bars")) is int and value["bars"] >= 0:
        clean["bars"] = value["bars"]
    if finite_number(value.get("price")) and float(value["price"]) > 0:
        clean["price"] = value["price"]
    if finite_number(value.get("session_change")):
        clean["session_change"] = value["session_change"]
    if type(value.get("series_source")) is str and not prose_is_actionable(value["series_source"]):
        clean["series_source"] = value["series_source"]
    series = validated_completed_research_series(value.get("series"), session_date) if retain_completed_series and session_date else None
    if series is not None:
        clean["series"] = series
        clean["bars"] = len(series)
        clean["status"] = "completed_session_research"
    else:
        clean["status"] = "withheld"
    return clean


def sanitize_blocked_event_risk(value: Any) -> dict[str, Any]:
    if type(value) is not dict:
        return {}
    severity = value.get("severity")
    return {"severity": severity} if type(severity) is str and severity in {"none", "low", "medium", "high", "unknown"} else {}


def sanitize_blocked_catalyst(value: Any) -> dict[str, Any]:
    if type(value) is not dict:
        return {}
    clean: dict[str, Any] = {}
    for key in ("type", "confidence", "durability"):
        item = value.get(key)
        if type(item) is str and not prose_is_actionable(item):
            clean[key] = item
    return clean


def sanitize_blocked_gate(value: Any, *, integrity: bool) -> dict[str, Any]:
    """Retain only the generated gate contract, with exact JSON scalar/list types."""
    if type(value) is not dict:
        return {}
    clean: dict[str, Any] = {}
    if integrity:
        bool_fields = {"trade_ready", "research_ready"}
        int_fields = {"schema_version"}
        number_fields = {"intraday_age_minutes", "price_divergence_pct"}
        string_fields = {
            "status", "market_session_date", "intraday_session_state", "intraday_freshness_basis", "research_session_date",
        }
        list_fields = {"blockers", "warnings", "providers", "research_blockers"}
    else:
        bool_fields = {"active_buy_allowed", "target_integrity_valid"}
        int_fields = set()
        number_fields = {"r_to_target1"}
        string_fields = {
            "verdict", "why_best", "why_not_yet", "desk_summary", "rr_quality",
            "target_integrity_reason",
        }
        list_fields = {"positives", "blockers"}
    for key in bool_fields:
        if type(value.get(key)) is bool:
            clean[key] = value[key]
    for key in int_fields:
        if type(value.get(key)) is int:
            clean[key] = value[key]
    for key in number_fields:
        item = value.get(key)
        if item is None:
            if key in value:
                clean[key] = None
        elif finite_number(item):
            clean[key] = item
    for key in string_fields:
        item = value.get(key)
        if item is None:
            if key in value:
                clean[key] = None
        elif type(item) is str:
            clean[key] = item
    for key in list_fields:
        item = value.get(key)
        if type(item) is list and all(type(entry) is str for entry in item):
            clean[key] = list(item)
    return clean


def sanitize_blocked_team_idea(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if type(value) is not dict:
        return None
    clean: dict[str, Any] = {}
    for key in ("ticker", "setup", "status", "updated_at"):
        item = value.get(key)
        if type(item) is str and not prose_is_actionable(item):
            clean[key] = item
    return clean or None


def sanitize_blocked_watch(value: Any) -> dict[str, Any] | None:
    """Retain only the Watch envelope's exact scalar fields; nothing else survives a block."""
    if type(value) is not dict:
        return None
    clean: dict[str, Any] = {}
    for key in ("arrived_session", "as_of"):
        item = value.get(key)
        if item is None:
            if key in value:
                clean[key] = None
        elif type(item) is str and not prose_is_actionable(item):
            clean[key] = item
    facts = value.get("facts")
    if type(facts) is dict:
        clean_facts: dict[str, Any] = {}
        for key in ("day_change_pct", "change_5d_pct"):
            if finite_number(facts.get(key)):
                clean_facts[key] = facts[key]
        above_20d = facts.get("above_20d")
        if type(above_20d) is bool:
            clean_facts["above_20d"] = above_20d
        if clean_facts:
            clean["facts"] = clean_facts
    return clean or None


def nested_actionable_prose(value: Any, *, max_depth: int = 6, max_nodes: int = 512) -> list[str]:
    """Bounded, exact-type recursive defense for prose outside primary schema checks."""
    findings: list[str] = []
    stack: list[tuple[str, Any, int]] = [("", value, 0)]
    visited = 0
    while stack and visited < max_nodes:
        path, item, depth = stack.pop()
        visited += 1
        if type(item) is str:
            if prose_is_actionable(item):
                findings.append(path or "<root>")
        elif depth < max_depth and type(item) is dict:
            for key, child in item.items():
                child_path = f"{path}.{key}" if path else str(key)
                stack.append((child_path, child, depth + 1))
        elif depth < max_depth and type(item) is list:
            for index, child in enumerate(item):
                stack.append((f"{path}[{index}]", child, depth + 1))
    return findings


def sanitize_blocked_source_health(value: Any) -> dict[str, dict[str, Any]]:
    if type(value) is not dict:
        return {}
    result: dict[str, dict[str, Any]] = {}
    positive_prices = {"price"}
    counts = {"bar_count", "required_bar_count", "sessions_since_latest_split"}
    percentages = {"cross_source_price_divergence_pct"}
    boolean = {"history_limited", "review_required"}
    enums = {
        "provider": KNOWN_SOURCE_PROVIDERS, "status": KNOWN_SOURCE_STATUSES,
        "session_state": KNOWN_SESSION_STATES, "agreement_status": KNOWN_AGREEMENT_STATUSES,
    }
    timestamps = {
        "fetched_at", "latest_bar_at", "latest_quote_at", "latest_history_bar_at",
        "regular_session_start_at", "regular_session_end_at",
    }
    dates = {"market_session_date", "history_session_date", "window_start", "window_end"}
    for lane, raw in value.items():
        if lane not in BLOCKED_SOURCE_HEALTH_LANES or type(raw) is not dict:
            continue
        clean: dict[str, Any] = {}
        for key, item in raw.items():
            if key not in BLOCKED_SOURCE_HEALTH_FIELDS:
                continue
            if key in enums and type(item) is str and item in enums[key]:
                clean[key] = item
            elif key in positive_prices and type(item) in {int, float} and math.isfinite(float(item)) and float(item) > 0:
                clean[key] = item
            elif key in counts and type(item) is int and item >= 0:
                clean[key] = item
            elif key in percentages and type(item) in {int, float} and math.isfinite(float(item)) and 0 <= float(item) <= 100:
                clean[key] = item
            elif key in boolean and type(item) is bool:
                clean[key] = item
            elif key in timestamps and parse_source_timestamp(item) is not None:
                clean[key] = item
            elif key in dates and type(item) is str:
                try:
                    parsed_date = datetime.fromisoformat(item).date()
                except ValueError:
                    pass
                else:
                    if item == parsed_date.isoformat():
                        clean[key] = item
        if clean:
            result[lane] = clean
    return result


def sanitize_blocked_smart_data(value: Any) -> dict[str, Any]:
    raw = value if type(value) is dict else {}
    clean: dict[str, Any] = {field: BLOCKED_SMART_GUIDANCE for field in BLOCKED_SMART_PROSE_FIELDS}
    for key in ("generated_at", "fetched_at"):
        if parse_source_timestamp(raw.get(key)) is not None:
            clean[key] = raw[key]
    if type(raw.get("provider")) is str and raw["provider"] in KNOWN_SOURCE_PROVIDERS:
        clean["provider"] = raw["provider"]
    if type(raw.get("status")) is str and raw["status"] in KNOWN_SOURCE_STATUSES:
        clean["status"] = raw["status"]
    for key, item in raw.items():
        if key.endswith("_count") and type(item) is int and item >= 0:
            clean[key] = item
    return clean


def blocked_source_health_errors(value: Any) -> list[str]:
    if type(value) is not dict:
        return ["source_health structure is malformed"]
    return [] if sanitize_blocked_source_health(value) == value else [
        "source_health contains unknown, malformed, or nested fields"
    ]


def scrub_blocked_publication(candidate: dict[str, Any]) -> dict[str, Any]:
    """Project blocked publications onto the explicit research-only schema."""
    if not publication_is_blocked(candidate):
        return neutralize_quality_blocked_action(candidate)

    raw_news = candidate.get("news")
    raw_list = candidate.get("list")
    raw_rank = candidate.get("rank")
    raw_integrity = candidate.get("data_integrity")
    research_ready = type(raw_integrity) is dict and raw_integrity.get("research_ready") is True
    research_session_date = raw_integrity.get("research_session_date") if research_ready else None
    research_snapshot = build_completed_research_snapshot(candidate)
    candidate.update({
        "score": 0,
        "dayScore": 0,
        "swingScore": 0,
        "rec": "WAIT",
        "recClass": "wait",
        "recLine": "Wait for verified data",
        "recText": "Research only: active trade guidance is withheld until integrity and quality gates pass.",
        "why": "Research candidate only; the integrity and quality gates do not authorize a trade.",
        "doNot": "Active trade guidance is withheld.",
        "list": [item for item in raw_list if type(item) is str and item in BLOCKED_LIST_VALUES]
        if type(raw_list) is list else [],
        "chart": {},
        "trend": [],
        "pattern": {},
        "metrics": {key: 0 for key in METRIC_FIELDS},
        "plan": {},
        "risk_reward": {},
        "news": [],
        "news_count": len(raw_news) if type(raw_news) is list else 0,
        "news_guidance": BLOCKED_NEWS_GUIDANCE,
        "research_snapshot": research_snapshot,
        "friends": [],
        "source_health": sanitize_blocked_source_health(candidate.get("source_health")),
        "intraday": sanitize_blocked_intraday(
            candidate.get("intraday"),
            retain_completed_series=research_ready,
            session_date=research_session_date if type(research_session_date) is str else None,
        ),
        "event_risk": sanitize_blocked_event_risk(candidate.get("event_risk")),
        "catalyst_detail": sanitize_blocked_catalyst(candidate.get("catalyst_detail")),
        "data_integrity": sanitize_blocked_gate(candidate.get("data_integrity"), integrity=True),
        "quality_gate": sanitize_blocked_gate(candidate.get("quality_gate"), integrity=False),
        "teamIdea": sanitize_blocked_team_idea(candidate.get("teamIdea")),
        **({"watch": sanitize_blocked_watch(candidate.get("watch"))} if "watch" in candidate else {}),
        "decision": {
            "version": "decision-v1",
            "verdict": "Research only",
            "action": "WAIT",
            "one_sentence_verdict": "Active trade guidance is withheld until integrity and quality gates pass.",
        },
    })
    candidate["rank"] = {
        key: value for key, value in raw_rank.items()
        if key in BLOCKED_RANK_FIELDS and type(value) is int and value > 0
    } if type(raw_rank) is dict else {}
    for key in tuple(candidate):
        if key not in BLOCKED_CANDIDATE_FIELDS:
            del candidate[key]
    return candidate


def clamp_int(value: float, low: int = 0, high: int = 100) -> int:
    return max(low, min(high, int(round(value))))


def fmt_price(value: float | None) -> str:
    if value is None or not math.isfinite(value):
        return "-"
    if value >= 1000:
        return f"{value:.2f}"
    if value >= 10:
        return f"{value:.2f}"
    return f"{value:.2f}"


def fmt_pct(value: float | None) -> str:
    if value is None or not math.isfinite(value):
        return "-"
    return f"{value:+.1f}%"


def fmt_rel(value: float | None) -> str:
    if value is None or not math.isfinite(value):
        return "-"
    return f"{value:.1f}x"


def volume_component_from_rel(rel_volume: float | None) -> int | None:
    if rel_volume is None or not math.isfinite(rel_volume):
        return None
    # Plain-English mapping: normal interest ~= 8, strong interest ~= 14-17, extreme ~= 20.
    return max(0, min(20, int(round(7 + rel_volume * 3.4))))


def level(value: float) -> str:
    return f"{value:.2f}"


def refresh_observed_risk_reward(seed: dict[str, Any], price: float) -> bool:
    source = seed.get("risk_reward_input")
    if not isinstance(source, dict):
        return False

    inputs = dict(source)
    inputs["price"] = price
    rr = calculate_risk_reward(inputs, seed.get("recClass_seed", "wait"), str(seed.get("setup") or "setup"), seed.get("intraday") or {})
    seed["risk_reward"] = rr

    rec_class = str(seed.get("recClass_seed") or "wait").lower()
    if rec_class == "no":
        return True

    entry = rr["entry"]
    stop = rr["stop"]
    target1 = rr.get("target1")
    target2 = rr.get("target2")
    setup = str(seed.get("setup") or "").lower()
    if rec_class == "buy":
        trigger = f"{entry} confirmed hold"
        seed["recLine_seed"] = f"Buy above {entry}"
    elif "extended" in setup:
        trigger = f"Controlled pullback near {entry} that holds support"
        seed["recLine_seed"] = f"Wait for controlled pullback near {entry}"
    else:
        trigger = f"Wait for {entry} reclaim"
        seed["recLine_seed"] = trigger

    plan = seed.setdefault("plan", {})
    plan["Buy trigger"] = trigger
    plan["Stop"] = stop
    plan["Target 1"] = target1 or "Not defined"
    plan["Target 2"] = f"{target2} (modeled 2R)" if target2 else "Not defined"
    plan["Sell/trim"] = "Trim at observed T1; stop rest at entry if momentum fades" if target1 else "No fresh trade until observed resistance provides enough room"
    plan["Invalidation"] = f"Loses {stop} or market/sector rolls over"
    plan["Risk/reward"] = f"{rr['r_to_target1']}R to first target — {rr['quality']}"
    plan["Support/resistance"] = f"Support {rr['nearest_support']} · Resistance {rr['nearest_resistance']} · ATR {rr['atr14']}"

    chart = seed.setdefault("chart", {})
    chart["entry"] = entry
    chart["stop"] = stop
    chart["rr"] = f"{rr['r_to_target1']}R to T1 · {rr['quality']}"
    return True


def has_limited_daily_history(seed: dict[str, Any]) -> bool:
    source_health = seed.get("source_health")
    if not isinstance(source_health, dict):
        return False
    daily_health = source_health.get("daily")
    return isinstance(daily_health, dict) and daily_health.get("history_limited") is True


def refresh_trade_levels_from_price(seed: dict[str, Any], price: float) -> None:
    """Keep live price enrichment from creating stale mock trade levels.

    v1 derives simple provisional levels from current price. These are not meant to be
    production-grade entries yet; they are guardrails so the UI stays internally coherent
    until real support/resistance/VWAP modules replace this function.
    """
    if has_limited_daily_history(seed):
        return
    refreshed_observed_levels = refresh_observed_risk_reward(seed, price)
    rec_class = seed.get("recClass_seed", "wait")
    setup = str(seed.get("setup", "setup")).lower()
    market_break = "market/sector rolls over"
    if refreshed_observed_levels:
        pass
    elif rec_class == "buy":
        trigger = price * 1.008
        stop = price * 0.976
        target1 = price * 1.035
        target2 = price * 1.070
        seed["recLine_seed"] = f"Buy above {level(trigger)}"
        seed["recText_seed"] = f"Best effort: buy only if it breaks and holds above {level(trigger)} with volume. No buy if it loses {level(stop)}."
        seed["main_trap"] = f"Do not chase a fast spike above {level(trigger * 1.015)}. Skip if it loses {level(stop)}."
        seed["plan"] = {
            "Buy trigger": f"{level(trigger)} confirmed hold",
            "Do not buy": f"Under {level(stop)} or extended after a vertical move",
            "Stop": level(stop),
            "Target 1": level(target1),
            "Target 2": level(target2),
            "Sell/trim": "Trim 1/3 at T1; trail the rest if strength continues",
            "Invalidation": f"Loses {level(stop)} or {market_break}",
        }
        seed.setdefault("chart", {})["entry"] = f"{level(trigger)} confirmed hold"
        seed["chart"]["stop"] = level(stop)
        seed["chart"]["rr"] = "~1.5R to T1"
        seed["chart"]["signal"] = f"Bullish only if {level(trigger)} holds"
        seed.setdefault("pattern", {})["best"] = f"Trigger confirmation near {level(trigger)}"
        seed["pattern"]["caution"] = f"Skip if it loses {level(stop)} or spikes too far past entry."
    elif rec_class == "wait":
        if "extended" in setup:
            pullback_low = price * 0.985
            pullback_high = price * 0.995
            stop = price * 0.965
            target1 = price * 1.025
            target2 = price * 1.055
            seed["recLine_seed"] = "Wait for controlled pullback"
            seed["recText_seed"] = f"Best effort: no fresh high chase. Consider only a controlled pullback into {level(pullback_low)}-{level(pullback_high)} that holds VWAP/support."
            seed["main_trap"] = "No fresh high chase. Let it pull back or build a fresh base first."
            seed["plan"] = {
                "Buy trigger": f"Controlled pullback {level(pullback_low)}-{level(pullback_high)} that holds VWAP/support",
                "Do not buy": "Fresh high after vertical move or below VWAP",
                "Stop": level(stop),
                "Target 1": level(target1),
                "Target 2": level(target2),
                "Sell/trim": f"Trim at {level(target1)} if volume stalls",
                "Invalidation": f"Loses {level(stop)} after the move",
            }
            seed.setdefault("chart", {})["entry"] = f"Pullback {level(pullback_low)}-{level(pullback_high)}"
            seed["chart"]["stop"] = level(stop)
            seed["chart"]["rr"] = "Only acceptable after pullback"
            seed["chart"]["signal"] = "Extended; wait for pullback"
            seed.setdefault("pattern", {})["best"] = f"Controlled pullback {level(pullback_low)}-{level(pullback_high)}"
            seed["pattern"]["caution"] = "No fresh high chase."
        else:
            trigger = price * 1.012
            stop = price * 0.975
            target1 = price * 1.035
            target2 = price * 1.065
            word = "reclaim" if "reclaim" in setup or "gap" in setup else "hold"
            seed["recLine_seed"] = f"Wait for {level(trigger)} {word}"
            seed["recText_seed"] = f"Best effort: alert only until it confirms above {level(trigger)}. No buy if it loses {level(stop)}."
            seed["main_trap"] = f"Skip below {level(stop)} or if volume fades before confirmation."
            seed["plan"] = {
                "Buy trigger": f"{level(trigger)} {word}",
                "Do not buy": f"Below {level(stop)} or without volume confirmation",
                "Stop": level(stop),
                "Target 1": level(target1),
                "Target 2": level(target2),
                "Sell/trim": "Trim quickly at T1 if volume fades",
                "Invalidation": f"Loses {level(stop)} or fails the reclaim",
            }
            seed.setdefault("chart", {})["entry"] = f"{level(trigger)} {word}"
            seed["chart"]["stop"] = level(stop)
            seed["chart"]["rr"] = "Conditional; needs confirmation"
            seed["chart"]["signal"] = f"Needs {level(trigger)} confirmation"
            seed.setdefault("pattern", {})["best"] = f"Wait for {level(trigger)} {word}"
            seed["pattern"]["caution"] = f"Skip below {level(stop)} or without volume."
    elif rec_class == "trim":
        pullback_low = price * 0.985
        pullback_high = price * 0.995
        stop = price * 0.965
        target1 = price * 1.025
        target2 = price * 1.055
        seed["recLine_seed"] = f"Hold; trim near {level(target1)}"
        seed["recText_seed"] = f"Best effort: if already in, hold above {level(stop)} and trim into {level(target1)}. New buys only on pullback."
        seed["main_trap"] = "No fresh high chase. New buys need a controlled pullback first."
        seed["plan"] = {
            "Buy trigger": f"Only pullback to {level(pullback_low)}-{level(pullback_high)}",
            "Do not buy": "Fresh high after vertical move",
            "Stop": level(stop),
            "Target 1": level(target1),
            "Target 2": level(target2),
            "Sell/trim": f"Trim at {level(target1)} if volume stalls",
            "Invalidation": f"Loses {level(stop)} after the move",
        }
        seed.setdefault("chart", {})["entry"] = f"Pullback {level(pullback_low)}-{level(pullback_high)}"
        seed["chart"]["stop"] = level(stop)
        seed["chart"]["rr"] = "Poor for new buys unless it pulls back"
        seed["chart"]["signal"] = "Manage existing position, do not chase"
        seed.setdefault("pattern", {})["best"] = f"Controlled pullback {level(pullback_low)}-{level(pullback_high)}"
        seed["pattern"]["caution"] = "No fresh high chase."
    elif rec_class == "no":
        reclaim = price * 1.030
        seed["recLine_seed"] = "No trade until base forms"
        seed["recText_seed"] = f"Best effort: do not buy here. Reassess only if it builds a base and reclaims {level(reclaim)}."
        seed["main_trap"] = "Avoid the first bounce. Wait for a base and cleaner reclaim."
        seed["plan"] = {
            "Buy trigger": "None today",
            "Do not buy": f"Any bounce under {level(reclaim)}",
            "Stop": "N/A",
            "Target 1": "N/A",
            "Target 2": "N/A",
            "Sell/trim": "If already holding, reduce if weakness continues",
            "Invalidation": "Chasing first bounce without a base",
        }
        seed.setdefault("chart", {})["entry"] = "None today"
        seed["chart"]["stop"] = "N/A"
        seed["chart"]["rr"] = "Unclear / unfavorable"
        seed["chart"]["signal"] = "Avoid until the setup repairs"
        seed.setdefault("pattern", {})["best"] = "No trade / reassess after base forms"
        seed["pattern"]["caution"] = "Avoid first bounce without a base."

    intraday = seed.get("intraday") or {}
    if intraday:
        status = intraday.get("status", "unavailable")
        label = intraday.get("label", "Intraday unavailable")
        read = intraday.get("read", "No intraday confirmation available.")
        seed.setdefault("plan", {})["Intraday confirmation"] = label
        seed["plan"]["Do not buy"] = f"{seed['plan'].get('Do not buy', 'No buy without confirmation')}; intraday check: {label}"
        seed.setdefault("chart", {})["signal"] = read
        seed.setdefault("pattern", {})["read"] = f"{seed.get('pattern', {}).get('read', '')} Intraday check: {label}.".strip()
        seed["pattern"]["caution"] = f"VWAP {intraday.get('vwap', '-')}; opening range {intraday.get('opening_range_low', '-')}-{intraday.get('opening_range_high', '-')}"
        if status in {"weak", "failed_breakout"} and seed.get("recClass_seed") in {"buy", "wait"}:
            seed["recClass_seed"] = "wait"
            seed["recLine_seed"] = "Wait for VWAP reclaim"
            seed["recText_seed"] = "Best effort: no fresh buy until it reclaims VWAP/opening range and holds."
            seed["main_trap"] = "Do not buy while it is below VWAP or after a failed opening-range break."
            seed["plan"]["Buy trigger"] = f"VWAP reclaim above {intraday.get('vwap', '-')} and opening-range repair"
            seed["plan"]["Do not buy"] = f"Below VWAP {intraday.get('vwap', '-')} or after a failed opening-range break"
            seed["chart"]["entry"] = f"VWAP reclaim above {intraday.get('vwap', '-')}"
            seed["pattern"]["best"] = "Wait for VWAP reclaim / opening-range repair"

    event_risk = seed.get("event_risk") or {}
    if event_risk:
        label = event_risk.get("label", "Event risk not checked")
        read = event_risk.get("read", "No event-risk read available.")
        severity = event_risk.get("severity", "unknown")
        seed.setdefault("plan", {})["Event risk"] = f"{label} — {read}"
        seed["plan"]["Do not buy"] = f"{seed['plan'].get('Do not buy', 'No buy without confirmation')}; event risk: {label}"
        seed.setdefault("pattern", {})["caution"] = f"{seed.get('pattern', {}).get('caution', '')} Event risk: {label}.".strip()
        if not event_risk.get("swing_allowed", True):
            seed["lists"] = [x for x in seed.get("lists", []) if x != "swing"] or ["day"]
            seed.setdefault("chart", {})["timeframe"] = "Day trade only; event risk blocks normal swing hold"
            seed["recText_seed"] = f"{seed.get('recText_seed', 'Best effort: wait for confirmation.')} Do not carry as a normal swing: {read}"
            seed["main_trap"] = f"Do not ignore event risk: {label}. {seed.get('main_trap', '')}".strip()
        if severity == "high" and seed.get("recClass_seed") == "buy":
            seed["recClass_seed"] = "wait"
            seed["recLine_seed"] = "Wait through event risk"
            seed["recText_seed"] = f"Best effort: event risk is too high for a fresh automatic buy. {read}"
        if severity in {"high", "medium"} and not event_risk.get("score_adjustments_applied"):
            s = seed.setdefault("score_inputs", {})
            s["catalyst"] = max(0, int(s.get("catalyst", 6)) + int(event_risk.get("score_delta", 0)))
            s["trap_risk"] = min(40, int(s.get("trap_risk", 0)) + int(event_risk.get("trap_delta", 0)))

    rr = seed.get("risk_reward") or {}
    if rr and seed.get("recClass_seed") != "no":
        seed.setdefault("plan", {})["Stop"] = rr.get("stop", seed["plan"].get("Stop", "N/A"))
        seed["plan"]["Target 1"] = rr.get("target1") or "Not defined"
        seed["plan"]["Target 2"] = f"{rr['target2']} (modeled 2R)" if rr.get("target2") else "Not defined"
        seed["plan"]["Invalidation"] = f"Loses {rr.get('stop', seed['plan'].get('Stop', 'support'))} or market/sector rolls over"
        seed["plan"]["Risk/reward"] = f"{rr.get('r_to_target1', '-')}R to first target — {rr.get('quality', 'R/R unknown')}"
        seed["plan"]["Support/resistance"] = f"Support {rr.get('nearest_support', '-')} · Resistance {rr.get('nearest_resistance', '-')} · ATR {rr.get('atr14', '-')}"
        seed.setdefault("chart", {})["entry"] = rr.get("entry", seed.get("chart", {}).get("entry", "N/A"))
        seed["chart"]["stop"] = rr.get("stop", seed.get("chart", {}).get("stop", "N/A"))
        seed["chart"]["rr"] = f"{rr.get('r_to_target1', '-')}R to T1 · {rr.get('quality', 'R/R unknown')}"
        if rr.get("r_to_target1", 0) < 1.0 and seed.get("recLine_seed", "").lower().startswith(("buy", "wait for")):
            seed["recClass_seed"] = "wait"
            seed["recLine_seed"] = "Wait for better R/R"
            seed["recText_seed"] = "Best effort: setup has activity, but reward-to-risk is not good enough for a fresh trade yet."
            seed["main_trap"] = "Do not force a trade when resistance is too close to the entry."


def latest_market_session_date(result: dict[str, Any]) -> str | None:
    timestamps = result.get("timestamp") or []
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    closes = quote.get("close") or []
    for timestamp, close in reversed(list(zip(timestamps, closes))):
        if isinstance(timestamp, (int, float)) and isinstance(close, (int, float)):
            return datetime.fromtimestamp(timestamp, timezone.utc).astimezone(ZoneInfo("America/New_York")).date().isoformat()
    return None


def fetch_yahoo_price_volume(ticker: str, timeout: float = 8.0) -> dict[str, Any]:
    """Fetch simple daily price/volume context from Yahoo's public chart endpoint.

    This is prototype-grade market context, not an execution feed. The generator keeps
    seeded values if this request fails or returns incomplete data.
    """
    symbol = urllib.parse.quote(ticker.upper())
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1mo&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": "SignalDeskPrototype/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        payload = json.loads(res.read().decode("utf-8"))
    result = (payload.get("chart", {}).get("result") or [None])[0]
    if not result:
        raise ValueError(f"No chart result for {ticker}")
    meta = result.get("meta", {})
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    closes = [x for x in quote.get("close", []) if isinstance(x, (int, float))]
    volumes = [x for x in quote.get("volume", []) if isinstance(x, (int, float)) and x > 0]
    latest_price = meta.get("regularMarketPrice")
    if not isinstance(latest_price, (int, float)) and closes:
        latest_price = closes[-1]
    # For multi-day chart ranges, chartPreviousClose is the close before the requested range,
    # not yesterday's close. Use the prior daily candle for day-change math.
    prev_close = closes[-2] if len(closes) >= 2 else None
    day_change_pct = None
    if isinstance(latest_price, (int, float)) and isinstance(prev_close, (int, float)) and prev_close:
        day_change_pct = (latest_price - prev_close) / prev_close * 100.0
    latest_volume = volumes[-1] if volumes else None
    previous_volumes = volumes[-21:-1] if len(volumes) > 1 else []
    avg_volume = sum(previous_volumes) / len(previous_volumes) if previous_volumes else None
    rel_volume = latest_volume / avg_volume if latest_volume and avg_volume else None
    sma_20 = sum(closes[-20:]) / len(closes[-20:]) if len(closes) >= 20 else None
    change_5d_pct = None
    if len(closes) >= 6 and closes[-6]:
        change_5d_pct = (closes[-1] - closes[-6]) / closes[-6] * 100.0
    quote_timestamp = meta.get("regularMarketTime")
    quote_session_date = (
        datetime.fromtimestamp(int(quote_timestamp), timezone.utc).astimezone(ZoneInfo("America/New_York")).date().isoformat()
        if isinstance(quote_timestamp, (int, float))
        else None
    )
    history_session_date = latest_market_session_date(result)
    return {
        "ticker": ticker.upper(),
        "price": float(latest_price) if isinstance(latest_price, (int, float)) else None,
        "previous_close": float(prev_close) if isinstance(prev_close, (int, float)) else None,
        "day_change_pct": day_change_pct,
        "latest_volume": latest_volume,
        "avg_volume": avg_volume,
        "rel_volume": rel_volume,
        "sma_20": sma_20,
        "above_20d": bool(latest_price and sma_20 and latest_price >= sma_20),
        "change_5d_pct": change_5d_pct,
        "market_session_date": quote_session_date,
        "history_session_date": history_session_date,
        "history_current": bool(quote_session_date and history_session_date and quote_session_date == history_session_date),
        "provider": "Yahoo chart endpoint",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def enrich_seeds_with_price_volume(seed_feed: dict[str, Any], snapshot_path: Path | None = None) -> dict[str, Any]:
    enriched = deepcopy(seed_feed)
    candidates = enriched.get("candidates", [])
    snapshot: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider": "Yahoo chart endpoint",
        "results": {},
        "errors": {},
    }
    for seed in candidates:
        ticker = seed["ticker"].upper()
        source_health = seed.setdefault("source_health", {})
        source_health["final_price"] = {"status": "unavailable", "provider": "Yahoo chart endpoint"}
        try:
            pv = fetch_yahoo_price_volume(ticker)
            snapshot["results"][ticker] = pv
            source_health["final_price"] = {
                "status": "available",
                "provider": pv.get("provider", "Yahoo chart endpoint"),
                "fetched_at": pv.get("fetched_at") or snapshot["generated_at"],
                "market_session_date": pv.get("market_session_date"),
                "price": pv.get("price"),
            }
            if pv.get("price") is not None and pv.get("history_current"):
                seed["price"] = fmt_price(pv["price"])
                refresh_trade_levels_from_price(seed, float(pv["price"]))
            if pv.get("day_change_pct") is not None and pv.get("history_current"):
                seed["day"] = fmt_pct(pv["day_change_pct"])
            if pv.get("rel_volume") is not None and pv.get("history_current"):
                seed["rel"] = fmt_rel(pv["rel_volume"])
                seed["rel_volume_pace"] = paced_rel_volume(pv["rel_volume"], parse_source_timestamp(pv.get("fetched_at")))
                vol_score = volume_component_from_rel(seed["rel_volume_pace"] if seed["rel_volume_pace"] is not None else pv["rel_volume"])
                if vol_score is not None:
                    seed.setdefault("score_inputs", {})["volume"] = vol_score
        except Exception as exc:  # noqa: BLE001 - deliberate fallback for prototype feed.
            snapshot["errors"][ticker] = str(exc)
        time.sleep(0.08)
    session_dates = {row.get("market_session_date") for row in snapshot["results"].values() if row.get("market_session_date")}
    complete_session_dates = len(snapshot["results"]) == len(candidates) and all(row.get("market_session_date") for row in snapshot["results"].values())
    snapshot["market_session_date"] = next(iter(session_dates)) if complete_session_dates and len(session_dates) == 1 else None
    if snapshot_path:
        write_json(snapshot_path, snapshot)
    return enriched


def regime_bucket(snapshot: dict[str, Any]) -> str:
    change = snapshot.get("change_5d_pct")
    above = snapshot.get("above_20d")
    if above and isinstance(change, (int, float)) and change >= 1.0:
        return "strong"
    if above:
        return "supportive"
    if isinstance(change, (int, float)) and change <= -2.0:
        return "risky"
    return "mixed"


def sector_score_from_bucket(bucket: str) -> int:
    return {"strong": 9, "supportive": 7, "mixed": 5, "risky": 3}.get(bucket, 5)


def sector_label_from_bucket(bucket: str) -> tuple[str, str]:
    labels = {
        "strong": ("Ripe for trading", "Momentum and trend are helping clean setups."),
        "supportive": ("Selective longs", "Backdrop is usable, but still require confirmation."),
        "mixed": ("Be selective", "Only take names with clean triggers and stops."),
        "risky": ("Trade smaller / avoid", "Backdrop is fighting the setup."),
    }
    return labels.get(bucket, labels["mixed"])


def fetch_market_regime(snapshot_path: Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    symbols = ["SPY", "QQQ", "IWM", "^VIX", *sorted(set(SECTOR_ETFS.values()))]
    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for symbol in symbols:
        try:
            results[symbol] = fetch_yahoo_price_volume(symbol) if symbol == "^VIX" else fetch_verified_chart(symbol)
        except Exception as exc:  # noqa: BLE001 - prototype should fall back cleanly.
            errors[symbol] = str(exc)
        time.sleep(0.08)

    spy = results.get("SPY", {})
    qqq = results.get("QQQ", {})
    iwm = results.get("IWM", {})
    vix = results.get("^VIX", {})
    risk_on_count = sum(1 for x in [spy, qqq, iwm] if x.get("above_20d"))
    vix_price = vix.get("price")
    vix_contained = isinstance(vix_price, (int, float)) and vix_price < 18

    if risk_on_count >= 2 and vix_contained:
        label = "Bullish but selective"
        risk_level = "Moderate"
        summary = "Trade clean long setups, but keep triggers and risk lines strict."
    elif risk_on_count >= 2:
        label = "Constructive but jumpy"
        risk_level = "Elevated"
        summary = "Indexes are holding trend, but volatility argues for smaller size."
    elif risk_on_count == 1:
        label = "Mixed / choppy"
        risk_level = "Elevated"
        summary = "Use smaller size and favor only the cleanest setups."
    else:
        label = "Defensive tape"
        risk_level = "High"
        summary = "Avoid weak structures; most ideas should wait for repair."

    def verified_session(symbol: str) -> str | None:
        raw = results.get(symbol)
        health = raw.get("source_health") if isinstance(raw, dict) else None
        session = health.get("market_session_date") if isinstance(health, dict) else None
        return session if isinstance(session, str) and session else None

    market_sessions = {verified_session(symbol) for symbol in MARKET_WIDE_VERIFIED_SYMBOLS}
    market_session_date = next(iter(market_sessions)) if len(market_sessions) == 1 else None
    market_sources_ready = market_session_date is not None and "^VIX" in results

    # A sector has context only when its ETF is on the market-wide session. A missing or
    # off-session ETF makes just that sector unavailable, and only its records fail closed.
    sectors: dict[str, Any] = {}
    unavailable_sectors: dict[str, str] = {}
    for sector, symbol in SECTOR_ETFS.items():
        if market_session_date is None or verified_session(symbol) != market_session_date:
            unavailable_sectors[sector] = symbol
            continue
        snap = results[symbol]
        bucket = regime_bucket(snap)
        title, text = sector_label_from_bucket(bucket)
        sectors[sector] = {
            "etf": symbol,
            "bucket": bucket,
            "label": title,
            "summary": text,
            "price": fmt_price(snap.get("price")),
            "day": fmt_pct(snap.get("day_change_pct")),
            "five_day": fmt_pct(snap.get("change_5d_pct")),
            "above_20d": bool(snap.get("above_20d")),
            "market_score": sector_score_from_bucket(bucket),
        }

    regime_checked_at = datetime.now(timezone.utc).isoformat()
    regime = {
        "label": label,
        "summary": summary,
        "risk_level": risk_level,
        "default_view": "best day trades" if risk_level != "High" else "trap warnings first",
        "watching": "SPY + QQQ + IWM + VIX",
        "window": "2-4 weeks if SPY/QQQ hold 20DMA" if risk_level != "High" else "Day-by-day until trend repairs",
        "invalidation": "VIX > 18 or SPY/QQQ lose 20DMA" if risk_level != "High" else "Failed reclaim / breadth keeps fading",
        "pulse": {
            "SPY": {"price": fmt_price(spy.get("price")), "day": fmt_pct(spy.get("day_change_pct")), "above_20d": bool(spy.get("above_20d"))},
            "QQQ": {"price": fmt_price(qqq.get("price")), "day": fmt_pct(qqq.get("day_change_pct")), "above_20d": bool(qqq.get("above_20d"))},
            "IWM": {"price": fmt_price(iwm.get("price")), "day": fmt_pct(iwm.get("day_change_pct")), "above_20d": bool(iwm.get("above_20d"))},
            "VIX": {"price": fmt_price(vix.get("price")), "day": fmt_pct(vix.get("day_change_pct")), "above_20d": bool(vix.get("above_20d"))},
        },
        "sectors": sectors,
        "data_integrity": {
            "status": "available" if market_sources_ready else "unavailable",
            "provider": "Nasdaq historical + Yahoo VIX quote",
            "fetched_at": regime_checked_at,
            "market_session_date": market_session_date,
            "required_symbols": sorted(MARKET_WIDE_REQUIRED_SYMBOLS),
            "missing_symbols": sorted(set(MARKET_WIDE_REQUIRED_SYMBOLS) - set(results)),
            # Feed-level readers (the member assistant) block every record on these, so they stay
            # market-wide. Sector ETF failures live in unavailable_sectors and on each affected record.
            "errors": sorted(set(errors) & set(MARKET_WIDE_REQUIRED_SYMBOLS)),
            "unavailable_sectors": unavailable_sectors,
        },
    }
    snapshot = {"generated_at": datetime.now(timezone.utc).isoformat(), "results": results, "errors": errors, "regime": regime}
    if snapshot_path:
        write_json(snapshot_path, snapshot)
    return regime, snapshot


def apply_market_sector_context(seed_feed: dict[str, Any], regime: dict[str, Any]) -> dict[str, Any]:
    enriched = deepcopy(seed_feed)
    sectors = regime.get("sectors", {})
    for seed in enriched.get("candidates", []):
        ticker = seed["ticker"].upper()
        sector = seed.get("sector") or TICKER_SECTOR.get(ticker, "market")
        seed["sector"] = sector
        context_sector = sector if sector in SECTOR_ETFS else "market"
        sector_etf = SECTOR_ETFS[context_sector]
        context = sectors.get(context_sector) or {}
        regime_health = deepcopy(regime.get("data_integrity", {}))
        regime_health.update({"sector": context_sector, "sector_etf": sector_etf})
        if not context and regime_health.get("status") == "available":
            # The market-wide regime passed but this sector's ETF did not: fail only this record closed.
            regime_health.update({"status": "unavailable", "unavailable_sector_etf": sector_etf})
        seed.setdefault("source_health", {})["market_regime"] = regime_health
        market_score = int(context.get("market_score", seed.get("score_inputs", {}).get("market_fit", 5)))
        seed.setdefault("score_inputs", {})["market_fit"] = market_score
        if context:
            prefix = f"{sector_etf} backdrop: {context.get('label', 'Market context mixed')}."
        else:
            prefix = f"{sector_etf} backdrop unavailable."
        why = seed.get("why_seed", "Needs review.")
        if prefix not in why:
            seed["why_seed"] = f"{why} {prefix}"
        if context.get("bucket") == "risky" and seed.get("recClass_seed") == "buy":
            old_line = seed.get("recLine_seed", "Wait for confirmation")
            trigger_text = old_line.replace("Buy above", "").strip()
            seed["recClass_seed"] = "wait"
            seed["recLine_seed"] = f"Wait for {trigger_text} confirmation" if trigger_text else "Wait for sector confirmation"
            seed["recText_seed"] = f"Best effort: wait for confirmation because {sector_etf} backdrop is weak. Keep size smaller until sector improves."
            seed["main_trap"] = f"Do not front-run a weak sector. Need {sector_etf} confirmation first."
    enriched["market_regime"] = regime
    return enriched


def norm_component(value: Any, max_value: int = 20) -> float:
    """Convert 0-max component into 0-100 scale."""
    try:
        return max(0.0, min(100.0, float(value) / max_value * 100.0))
    except (TypeError, ValueError):
        return 0.0


def score_candidate(seed: dict[str, Any]) -> ScoreResult:
    if has_limited_daily_history(seed):
        return ScoreResult(
            day_score=0,
            swing_score=0,
            trap_score=0,
            visible_score=0,
            rec_class="wait",
            rec_line="Wait for sufficient verified history",
            rec_text=seed.get("recText_seed") or "Research only: insufficient verified daily history for technical guidance.",
            lists=list(seed.get("lists") or []),
            ranks=dict(seed.get("ranks") or {}),
        )
    s = seed.get("score_inputs", {})
    trend = norm_component(s.get("trend"))
    volume = norm_component(s.get("volume"))
    catalyst = norm_component(s.get("catalyst"))
    technical = norm_component(s.get("technical"))
    # Risk/reward is generated on a 0-15 scale (base 13 plus at most +2).
    # Normalize against its real ceiling so the visible component and total agree.
    risk_reward = norm_component(s.get("risk_reward"), 15)
    timing = norm_component(s.get("timing"), 10)
    market_fit = norm_component(s.get("market_fit"), 10)
    smart_context = norm_component(s.get("smart_context"), 5)
    trap_risk = max(0.0, min(100.0, float(s.get("trap_risk", 20))))

    # Day trades care most about today's activity, timing, catalyst freshness, and a clean trigger.
    day_raw = (
        volume * 0.23
        + technical * 0.20
        + catalyst * 0.17
        + risk_reward * 0.15
        + timing * 0.12
        + market_fit * 0.08
        + smart_context * 0.05
        - trap_risk * 0.12
    )

    # Swings care more about trend, market/sector fit, durable catalyst, and risk/reward.
    swing_raw = (
        trend * 0.25
        + market_fit * 0.18
        + technical * 0.17
        + risk_reward * 0.16
        + catalyst * 0.12
        + volume * 0.07
        + smart_context * 0.05
        - trap_risk * 0.10
    )

    # Calibration v1: seeded inputs are 0-20 component reads, and the visible desk should
    # resemble the earlier human-reviewed mockup while still being computed by rules.
    trap_score = clamp_int(trap_risk)
    day_score = clamp_int(day_raw + 12)
    swing_score = clamp_int(swing_raw + 8)

    lists = list(seed.get("lists") or [])
    candidate_type = seed.get("candidate_type", "day")
    rec_line = seed.get("recLine_seed") or "Wait - needs data"
    rec_class = seed.get("recClass_seed") or "wait"
    rec_text = seed.get("recText_seed") or "Best effort: wait for confirmation before trading."

    # Hard-gate obvious trap names into Trap Warnings even if sub-scores are tempting.
    if candidate_type == "trap" or trap_score >= 30 or rec_class == "no":
        lists = ["avoid"]
        rec_class = "no" if rec_class == "no" else "wait"
        if rec_class == "no" and not rec_line.lower().startswith(("no trade", "avoid")):
            rec_line = "Avoid today"
        elif rec_class == "wait" and not rec_line.lower().startswith(("wait", "no trade", "avoid")):
            rec_line = "Wait for setup repair"
        rec_text = seed.get("recText_seed") or "Best effort: no trade until the setup repairs."
        if rec_class == "wait" and "repair" in rec_line.lower():
            rec_text = "Best effort: no fresh buy here. The name is active, but structure/risk needs to repair first."
        visible_score = min(max(day_score, swing_score), 65)
    elif "swing" in lists and "day" not in lists:
        visible_score = swing_score
    else:
        visible_score = day_score

    ranks = dict(seed.get("ranks") or {})
    return ScoreResult(
        day_score=day_score,
        swing_score=swing_score,
        trap_score=trap_score,
        visible_score=visible_score,
        rec_class=rec_class,
        rec_line=rec_line,
        rec_text=rec_text,
        lists=lists,
        ranks=ranks,
    )


def build_metrics(seed: dict[str, Any]) -> dict[str, int]:
    s = seed.get("score_inputs", {})
    return {
        "Trend": int(s.get("trend", 0)),
        "Volume": int(s.get("volume", 0)),
        "Catalyst": int(s.get("catalyst", 0)),
        "Technical": int(s.get("technical", 0)),
        "Risk/R": int(s.get("risk_reward", 0)),
        "Timing": int(s.get("timing", 0)),
        "Market": int(s.get("market_fit", 0)),
    }


def score_input_value(seed: dict[str, Any], key: str, default: int = 0) -> int:
    try:
        return int(seed.get("score_inputs", {}).get(key, default))
    except (TypeError, ValueError):
        return default


# The seed_rec veto's note. It stays true for a breakout that was downgraded upstream: the setup has
# not produced a BUY recommendation yet, whatever its type.
SEED_NOT_BUY_NOTE = "no BUY recommendation from the setup yet (only a confirmed breakout can issue one)"
# Structural notes block the BUY and are listed, but aren't a problem to repair: they don't count
# toward the "Close watch" limit, and update_pattern_stats' by_single_blocker ignores them.
STRUCTURAL_BUY_NOTES: tuple[str, ...] = (SEED_NOT_BUY_NOTE,)


@dataclass(frozen=True)
class BuyVeto:
    """One named BUY veto in quality_gate.

    `passed` feeds active_buy_allowed; `blockers` and `positives` are the notes it adds.
    A veto that fails must say why, so it always carries at least one blocker note.
    `counts_toward_verdict` says whether its blocker notes count toward the verdict tier.
    """

    name: str
    passed: bool
    blockers: tuple[str, ...] = ()
    positives: tuple[str, ...] = ()
    counts_toward_verdict: bool = True

    def __post_init__(self) -> None:
        if not self.passed and not self.blockers:
            raise ValueError(f"BUY veto {self.name!r} failed without a blocker note")


def quality_gate(seed: dict[str, Any]) -> dict[str, Any]:
    """Plain-English action gate for the private desk.

    Scores are useful for ranking attention, but BUY ABOVE should require a cleaner
    combination of market, sector/tape, catalyst, intraday confirmation, and R/R.
    This gate is deliberately conservative: a WAIT is still a useful candidate.
    """
    rr = seed.get("risk_reward") or {}
    intraday = seed.get("intraday") or {}
    event = seed.get("event_risk") or {}
    catalyst = seed.get("catalyst_detail") or {}
    integrity = seed.get("data_integrity") or {
        # build_candidate() always evaluates integrity first, and validate_candidate()
        # rejects trade memberships without it. The standalone quality function keeps
        # neutral defaults so focused scoring/RR tests are not masked by orchestration.
        "trade_ready": True,
        "status": "not_evaluated",
        "blockers": [],
    }
    rec_class = str(seed.get("recClass_seed") or "wait").lower()

    target_valid, target_integrity_reason, computed_r = validate_observed_target(rr)
    r_to_t1 = computed_r if target_valid and computed_r is not None else 0.0
    trap_risk = score_input_value(seed, "trap_risk", 20)
    market_fit = score_input_value(seed, "market_fit", 5)
    volume = score_input_value(seed, "volume", 0)
    technical = score_input_value(seed, "technical", 0)
    catalyst_score = score_input_value(seed, "catalyst", 0)

    integrity_ready = bool(integrity.get("trade_ready"))
    rel_volume_pace = seed.get("rel_volume_pace")
    pace_note = (
        f" ({rel_volume_pace:.1f}x a typical day's pace by now)"
        if isinstance(rel_volume_pace, (int, float)) and math.isfinite(rel_volume_pace)
        else ""
    )
    intraday_status = intraday.get("status")
    rr_quality = str(rr.get("quality") or "R/R unknown")
    ctype = catalyst.get("type") or "unknown"
    weak_catalysts = {"none", "general_news", "unknown"}
    risky_catalysts = {"regulatory_legal", "ma_strategic", "labor_supply_chain", "analyst_downgrade"}

    # Blocker notes per veto. A failing veto always has one. Some passing vetoes keep a
    # near-miss or caution note: volume/technical 12, R 1.25-1.35, medium event risk, a thin catalyst score.
    integrity_notes = tuple(integrity.get("blockers") or ())
    if not integrity_ready and not integrity_notes:
        integrity_notes = ("required market inputs did not pass internal integrity checks",)

    # Only a measured backdrop may produce score notes. Once integrity has been evaluated (always, in
    # build_candidate), an unavailable or missing market_regime lane means market_fit is the scanner's
    # placeholder, not a reading. The standalone neutral default above takes market_fit as given.
    raw_health = seed.get("source_health")
    regime_lane = raw_health.get("market_regime") if isinstance(raw_health, dict) else None
    backdrop_measured = not seed.get("data_integrity") or (
        isinstance(regime_lane, dict) and regime_lane.get("status") == "available"
    )
    if not backdrop_measured:
        unavailable_etf = sector_etf_unavailable(raw_health)
        market_notes: tuple[str, ...] = (
            (f"sector backdrop unavailable ({unavailable_etf} did not load)",) if unavailable_etf
            else ("market backdrop unavailable (market-wide data did not load)",)
        )
    elif market_fit <= 4:
        market_notes = ("market or sector backdrop is fighting the setup",)
    elif market_fit == 5:
        market_notes = ("sector backdrop is not supportive enough yet (score 5, 6 needed)",)
    else:
        market_notes = ()

    if intraday_status in {"confirmed", "constructive"}:
        intraday_notes: tuple[str, ...] = ()
    elif intraday_status in {"weak", "failed_breakout"}:
        intraday_notes = ("intraday tape is weak or failed the opening move",)
    else:
        intraday_notes = ("intraday confirmation is not strong enough",)

    if not target_valid:
        rr_notes: tuple[str, ...] = (f"target integrity failed: {target_integrity_reason}",)
    elif r_to_t1 >= 1.35:
        rr_notes = ()
    else:
        rr_notes = (f"reward/risk is not clean enough ({r_to_t1:.2f}R to first target)",)

    # the owner, Sep 11 2026: a technical breakout may BUY without a news catalyst; risky news still blocks.
    no_news_breakout = "breakout" in str(seed.get("setup") or "").lower() and ctype in weak_catalysts
    if ctype in risky_catalysts:
        catalyst_notes: tuple[str, ...] = (f"catalyst is binary/risky: {catalyst.get('label', ctype)}",)
    elif (ctype in weak_catalysts or catalyst_score < 8) and not no_news_breakout:
        catalyst_notes = ("catalyst is not specific enough yet",)
    else:
        catalyst_notes = ()

    if event.get("severity") == "high":
        event_notes: tuple[str, ...] = (f"high event risk: {event.get('label', 'event risk')}",)
    elif event.get("severity") == "medium":
        event_notes = (f"event risk needs caution: {event.get('label', 'event risk')}",)
    else:
        event_notes = ()

    # Every BUY veto, named once. active_buy_allowed and the gate's notes both come from this list.
    vetoes = (
        BuyVeto("data_integrity", integrity_ready, integrity_notes,
                ("required market inputs passed internal integrity checks",) if integrity_ready else ()),
        BuyVeto("market_fit", backdrop_measured and market_fit >= 6, market_notes,
                ("market/sector backdrop supports selective longs",) if backdrop_measured and market_fit >= 7 else ()),
        BuyVeto("volume", volume >= 12,
                () if volume >= 13 else (f"volume is not strong enough yet{pace_note}",),
                (f"volume shows real interest{pace_note}",) if volume >= 13 else ()),
        BuyVeto("technical", technical >= 12,
                () if technical >= 13 else ("price structure needs repair",),
                ("price structure is usable",) if technical >= 13 else ()),
        BuyVeto("intraday", intraday_status in {"confirmed", "constructive"}, intraday_notes,
                () if intraday_notes else ("intraday tape is confirming",)),
        BuyVeto("reward_risk", target_valid and r_to_t1 >= 1.25, rr_notes,
                () if rr_notes else (f"reward/risk is acceptable ({r_to_t1:.2f}R to first target)",)),
        BuyVeto("catalyst", ctype not in risky_catalysts and (no_news_breakout or ctype not in weak_catalysts), catalyst_notes,
                () if catalyst_notes else (("breakout qualifies without a news catalyst",) if no_news_breakout
                                           else (f"catalyst is identifiable: {catalyst.get('label', ctype)}",))),
        BuyVeto("event_risk", event.get("severity") != "high", event_notes),
        BuyVeto("trap_risk", trap_risk < 28,
                ("trap risk is too high for a fresh action",) if trap_risk >= 28 else (),
                ("trap risk is controlled",) if trap_risk <= 16 else ()),
        # Structural: it blocks the BUY and is listed, but it isn't a new problem to repair, so it
        # doesn't count toward the "Close watch" limit and can't shift verdict wording on its own.
        BuyVeto("seed_rec", rec_class == "buy",
                () if rec_class == "buy" else (SEED_NOT_BUY_NOTE,),
                counts_toward_verdict=False),
    )
    positives: list[str] = [note for veto in vetoes for note in veto.positives]
    blockers: list[str] = [note for veto in vetoes for note in veto.blockers]
    verdict_blocker_count = sum(len(veto.blockers) for veto in vetoes if veto.counts_toward_verdict)
    active_buy_allowed = all(veto.passed for veto in vetoes)

    if rec_class == "buy" and not active_buy_allowed:
        # Convert borderline buys into useful wait states without discarding them.
        seed["recClass_seed"] = "wait"
        if not integrity.get("trade_ready"):
            seed["recLine_seed"] = "Wait for verified data"
        elif r_to_t1 < 1.25:
            seed["recLine_seed"] = "Wait for better R/R"
        elif intraday_status not in {"confirmed", "constructive"}:
            seed["recLine_seed"] = "Wait for intraday confirmation"
        elif market_fit < 6:
            seed["recLine_seed"] = "Wait for sector confirmation"
        elif ctype in weak_catalysts:
            seed["recLine_seed"] = "Wait for clearer catalyst"
        else:
            seed["recLine_seed"] = "Wait for cleaner confirmation"
        top_blocker = blockers[0] if blockers else "the full quality gate is not clean enough"
        seed["recText_seed"] = f"Best effort: do not use this as an automatic buy yet — {top_blocker}."
        seed["main_trap"] = f"Quality gate: {top_blocker}. {seed.get('main_trap', 'Do not chase.')}".strip()
        rec_class = "wait"

    if rec_class == "no" or seed.get("candidate_type") == "trap" or trap_risk >= 32:
        verdict = "Trap warning"
    elif rec_class == "buy" and active_buy_allowed:
        verdict = "Actionable if trigger holds"
    elif positives and verdict_blocker_count <= 2:
        verdict = "Close watch, not automatic"
    else:
        verdict = "Wait for repair"

    why_best = "Why it ranks here: " + ("; ".join(positives[:4]) if positives else "it has enough activity to monitor, but no decisive edge yet") + "."
    why_not = "Why not yet: " + ("; ".join(blockers[:4]) if blockers else "no major blocker, but still require the exact trigger and stop discipline") + "."
    if verdict == "Actionable if trigger holds":
        desk_summary = "Clean enough for the active list, but only if the trigger holds and the stop is respected."
    elif verdict == "Trap warning":
        desk_summary = "High attention, but structure/risk is poor enough that avoiding it is the trade."
    elif verdict == "Close watch, not automatic":
        desk_summary = "Worth watching closely; wait for the missing confirmation before acting."
    else:
        desk_summary = "Not clean enough yet; the desk should save focus for stronger setups."

    return {
        "verdict": verdict,
        "active_buy_allowed": active_buy_allowed,
        "why_best": why_best,
        "why_not_yet": why_not,
        "desk_summary": desk_summary,
        "positives": positives,
        "blockers": blockers,
        "r_to_target1": r_to_t1,
        "rr_quality": rr_quality,
        "target_integrity_valid": target_valid,
        "target_integrity_reason": target_integrity_reason,
    }


def apply_quality_gate(seed: dict[str, Any]) -> dict[str, Any]:
    gate = quality_gate(seed)
    seed["quality_gate"] = gate
    seed.setdefault("plan", {})["Quality gate"] = f"{gate['verdict']} — {gate['desk_summary']}"
    seed.setdefault("pattern", {})["quality"] = gate["verdict"]
    seed["why_seed"] = f"{seed.get('why_seed', 'Needs review.')} {gate['why_best']} {gate['why_not_yet']}".strip()
    return gate


def plain_price(text: Any) -> str:
    return str(text or "-").replace("Best effort:", "").strip()


def build_decision(seed: dict[str, Any], gate: dict[str, Any]) -> dict[str, Any]:
    """Build the plain-English decision layer shown first in the app.

    This is intentionally repetitive and human-facing. The scanner can keep technical
    fields, but the UI should lead with what to do, what price matters, what breaks
    the setup, why it made the desk, and the biggest trap.
    """
    plan = seed.get("plan") or {}
    chart = seed.get("chart") or {}
    rr = seed.get("risk_reward") or {}
    intraday = seed.get("intraday") or {}
    catalyst = seed.get("catalyst_detail") or {}
    event = seed.get("event_risk") or {}

    verdict = gate.get("verdict") or "Wait for confirmation"
    rec_line = seed.get("recLine_seed") or "Wait for confirmation"
    rec_text = seed.get("recText_seed") or "Wait for confirmation before trading."
    blocker = (gate.get("blockers") or [None])[0]
    positive = (gate.get("positives") or [None])[0]

    entry = chart.get("entry") or rr.get("entry") or plan.get("Buy trigger") or "the stated trigger"
    stop = chart.get("stop") or rr.get("stop") or plan.get("Stop") or "the defined stop"
    target = rr.get("target1")

    if verdict == "Trap warning" or seed.get("recClass_seed") == "no":
        action = "Avoid this for now."
        entry_rule = "Revisit only after it builds a cleaner base and reclaims the key level."
    elif gate.get("active_buy_allowed"):
        action = f"Use the trigger, but only if it holds: {rec_line}."
        entry_rule = f"Consider it only around {entry} with confirmation and volume."
    elif "pullback" in rec_line.lower():
        action = "Wait for a controlled pullback. Do not chase strength."
        entry_rule = f"Only consider it near {entry} if it holds VWAP/support."
    elif "r/r" in rec_line.lower():
        action = "Wait for a better reward-to-risk setup."
        entry_rule = "Do not enter until the target is far enough from the stop to justify the trade."
    elif "sector" in rec_line.lower():
        action = "Wait for the sector to confirm first."
        entry_rule = f"Only consider it if the ticker and sector both reclaim strength near {entry}."
    elif "catalyst" in rec_line.lower():
        action = "Wait for a clearer reason behind the move."
        entry_rule = "Do not treat price action alone as enough until the catalyst is clearer."
    elif "vwap" in rec_line.lower() or "intraday" in rec_line.lower():
        action = "Wait for intraday confirmation."
        entry_rule = f"Only consider it if price reclaims VWAP/opening range near {entry}."
    else:
        cleaned_line = plain_price(rec_line)
        if cleaned_line.lower().startswith("wait for") and cleaned_line.lower().endswith(" hold"):
            action = cleaned_line[:-5] + " to hold."
        elif cleaned_line.lower().startswith("wait for") and cleaned_line.lower().endswith(" reclaim"):
            action = cleaned_line[:-8] + " to reclaim."
        else:
            action = cleaned_line
        entry_rule = plain_price(rec_text)

    risk_rule = f"The setup is broken if it loses {stop}."
    target_rule = f"First observed-resistance target is {target}. Trim or reassess if momentum stalls before then." if target else "No observed resistance target is available above entry; wait for a setup with measurable room."
    avoid_rule = seed.get("main_trap") or plan.get("Do not buy") or "Do not chase a fast move without confirmation."

    why_bits = []
    if positive:
        why_bits.append(positive)
    if catalyst.get("label"):
        why_bits.append(f"catalyst: {catalyst.get('label')}")
    if intraday.get("label"):
        why_bits.append(f"intraday: {intraday.get('label')}")
    why_selected = "Made the desk because " + "; ".join(why_bits[:3]) + "." if why_bits else "Made the desk because it has enough activity to monitor, but it still needs confirmation."

    what_next = blocker or "the trigger must hold with defined risk"
    if event.get("severity") in {"high", "medium"}:
        what_next = f"event risk needs caution: {event.get('label', 'event risk')}"

    return {
        "version": "decision-v1",
        "verdict": verdict,
        "action": action,
        "entry_rule": entry_rule,
        "risk_rule": risk_rule,
        "target_rule": target_rule,
        "avoid_rule": plain_price(avoid_rule),
        "why_selected": why_selected,
        "what_to_watch_next": f"Watch next: {what_next}.",
        "one_sentence_verdict": gate.get("desk_summary") or plain_price(rec_text),
        "primary_price": entry,
        "risk_price": stop,
        "target_price": target,
    }


def apply_decision_layer(seed: dict[str, Any], gate: dict[str, Any]) -> dict[str, Any]:
    decision = build_decision(seed, gate)
    seed["decision"] = decision
    seed.setdefault("plan", {})["Plain-English action"] = decision["action"]
    seed.setdefault("plan", {})["What to watch next"] = decision["what_to_watch_next"]
    return decision


def catalyst_plain_line(seed: dict[str, Any]) -> str:
    detail = seed.get("catalyst_detail") or {}
    label = detail.get("label") or seed.get("catalyst") or "Catalyst unclassified"
    plain = detail.get("plain_english") or "No plain-English catalyst read available."
    confidence = detail.get("confidence") or "low"
    durability = detail.get("durability") or "unknown durability"
    return f"{label} ({confidence} confidence): {plain} Durability: {durability}."


def apply_catalyst_context(seed: dict[str, Any]) -> None:
    detail = seed.get("catalyst_detail") or {}
    ctype = detail.get("type", "unknown")
    label = detail.get("label") or seed.get("catalyst", "Catalyst unclassified")
    plain_line = catalyst_plain_line(seed)
    seed.setdefault("plan", {})["Catalyst"] = plain_line
    seed.setdefault("pattern", {})["read"] = f"{seed.get('pattern', {}).get('read', '')} Catalyst check: {plain_line}".strip()
    seed["why_seed"] = f"{seed.get('why_seed', 'Needs review.')} Catalyst type: {label}.".strip()

    negative_or_binary = ctype in {"analyst_downgrade", "regulatory_legal", "ma_strategic", "labor_supply_chain"}
    weak_catalyst = ctype in {"none", "general_news", "unknown"}
    if negative_or_binary:
        seed.setdefault("score_inputs", {})["trap_risk"] = min(40, int(seed.get("score_inputs", {}).get("trap_risk", 0)) + 5)
        seed["main_trap"] = f"Catalyst risk: {label}. {seed.get('main_trap', 'Do not chase headline volatility.')}".strip()
        if seed.get("recClass_seed") == "buy":
            seed["recClass_seed"] = "wait"
            seed["recLine_seed"] = "Wait for headline risk to settle"
            seed["recText_seed"] = f"Best effort: do not treat this as an automatic buy. {plain_line} Require VWAP/reclaim confirmation first."
    elif weak_catalyst and seed.get("recClass_seed") == "buy":
        seed["recClass_seed"] = "wait"
        seed["recLine_seed"] = "Wait for real catalyst confirmation"
        seed["recText_seed"] = "Best effort: price/volume is interesting, but the headline driver is not clear enough for an automatic buy."
        seed["main_trap"] = "Do not chase a move without a clear catalyst and confirmation."
    elif ctype in {"analyst_upgrade", "ai_sector_sympathy", "contract_customer_win", "product_launch", "guidance"}:
        seed["recText_seed"] = f"{seed.get('recText_seed', 'Best effort: use defined risk.')} Catalyst check: {plain_line}"


def finalize_list_memberships(lists: list[str], desk_lane: str | None) -> list[str]:
    if desk_lane in {"on_deck", "watch"}:
        lists = [kind for kind in lists if kind not in {"day", "swing"}]
    if desk_lane in {"core", "on_deck", "watch"} and desk_lane not in lists:
        lists.append(desk_lane)
    return lists


def build_candidate(seed: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    apply_catalyst_context(seed)
    integrity = apply_data_integrity_gate(seed)
    gate = apply_quality_gate(seed)
    decision = apply_decision_layer(seed, gate)
    scored = score_candidate(seed)
    desk_lane = seed.get("desk_lane")
    lists = finalize_list_memberships(list(scored.lists), desk_lane)
    candidate = {
        "company": seed["company"],
        "price": seed.get("price", "-"),
        "day": seed.get("day", "-"),
        "rel": seed.get("rel", "-"),
        "setup": seed.get("setup", "Needs setup review"),
        "score": scored.visible_score,
        "dayScore": scored.day_score,
        "swingScore": scored.swing_score,
        "trapScore": scored.trap_score,
        "rec": seed.get("rec", scored.rec_line.split()[0].upper() if scored.rec_line else "WAIT"),
        "recClass": scored.rec_class,
        "recLine": scored.rec_line,
        "recText": scored.rec_text,
        "catalyst": seed.get("catalyst", "Needs catalyst review"),
        "catalyst_detail": deepcopy(seed.get("catalyst_detail", {})),
        "sector": seed.get("sector", "market"),
        "list": lists,
        "desk_lane": desk_lane,
        "rank": scored.ranks,
        "why": seed.get("why_seed", "Needs review."),
        "doNot": seed.get("main_trap", "No trade until risk is defined."),
        "chart": deepcopy(seed.get("chart", {})),
        "trend": deepcopy(seed.get("trend", [])),
        "pattern": deepcopy(seed.get("pattern", {})),
        "metrics": build_metrics(seed),
        "plan": deepcopy(seed.get("plan", {})),
        **({"watch": deepcopy(seed["watch"])} if desk_lane == "watch" and isinstance(seed.get("watch"), dict) else {}),
        "friends": deepcopy(seed.get("friends", [])),
        "news": deepcopy(seed.get("news", [])),
        "intraday": deepcopy(seed.get("intraday", {})),
        "risk_reward": deepcopy(seed.get("risk_reward", {})),
        "event_risk": deepcopy(seed.get("event_risk", {})),
        "source_health": deepcopy(seed.get("source_health", {})),
        "data_integrity": deepcopy(integrity),
        "quality_gate": deepcopy(gate),
        "decision": deepcopy(decision),
        "teamIdea": ({**deepcopy(seed.get("team_idea")), "status": "analyzed"} if seed.get("team_idea") else None),
    }
    # This is deliberately the final candidate operation: no later decision or
    # scoring stage may repopulate authority fields after either gate blocks.
    scrub_blocked_publication(candidate)
    return seed["ticker"].upper(), candidate


def rank_key(kind: str, ticker: str, candidate: dict[str, Any]) -> tuple[Any, ...]:
    """Sort candidates after live scoring/regime adjustments.

    Lower tuple wins. Day/Swing prioritize the appropriate generated score, while Trap
    Warnings prioritize risk/discipline names over merely low-quality candidates.
    """
    rec_priority = {"buy": 0, "trim": 1, "wait": 2, "no": 3}.get(candidate.get("recClass"), 2)
    if kind in {"core", "on_deck"}:
        return (rec_priority, -int(candidate.get("dayScore", candidate.get("score", 0))), ticker)
    if kind == "swing":
        return (-int(candidate.get("swingScore", candidate.get("score", 0))), rec_priority, ticker)
    if kind == "avoid":
        return (-int(candidate.get("trapScore", 0)), int(candidate.get("score", 0)), ticker)
    if kind == "friend":
        return (-int(candidate.get("score", 0)), ticker)
    return (-int(candidate.get("dayScore", candidate.get("score", 0))), rec_priority, ticker)


def recalculate_ranks(data: dict[str, dict[str, Any]]) -> None:
    for candidate in data.values():
        candidate["rank"] = {}
    for kind in ["core", "on_deck", "day", "swing", "friend", "avoid"]:
        items = [(ticker, c) for ticker, c in data.items() if kind in c.get("list", [])]
        items.sort(key=lambda item: rank_key(kind, item[0], item[1]))
        for idx, (_ticker, candidate) in enumerate(items, start=1):
            candidate.setdefault("rank", {})[kind] = idx


def default_list_for_regime(regime: dict[str, Any] | None) -> str:
    if not regime:
        return "day"
    if regime.get("default_view") == "trap warnings first" or regime.get("risk_level") == "High":
        return "avoid"
    return "day"


def choose_default_list_and_ticker(data: dict[str, dict[str, Any]], regime: dict[str, Any] | None) -> tuple[str, str]:
    desired = "core" if any("core" in candidate.get("list", []) for candidate in data.values()) else default_list_for_regime(regime)
    for kind in [desired, "day", "swing", "avoid", "on_deck", "friend"]:
        items = [(ticker, c) for ticker, c in data.items() if kind in c.get("list", [])]
        if items:
            items.sort(key=lambda item: rank_key(kind, item[0], item[1]))
            return kind, items[0][0]
    return "day", next(iter(data.keys()), "NVDA")


def ranked_items(data: dict[str, dict[str, Any]], kind: str, limit: int = 5) -> list[tuple[str, dict[str, Any]]]:
    items = [(ticker, c) for ticker, c in data.items() if kind in c.get("list", [])]
    items.sort(key=lambda item: rank_key(kind, item[0], item[1]))
    return items[:limit]


def build_desk_note(data: dict[str, dict[str, Any]], regime: dict[str, Any] | None, default_list: str, default_ticker: str) -> dict[str, Any]:
    regime = regime or {}
    day = ranked_items(data, "day", 3)
    swing = ranked_items(data, "swing", 5)
    traps = ranked_items(data, "avoid", 5)
    active_buys = sorted(
        [(ticker, d) for ticker, d in data.items() if d.get("recClass") == "buy" and d.get("quality_gate", {}).get("active_buy_allowed")],
        key=lambda item: rank_key("day", item[0], item[1]),
    )
    no_trade_state = not active_buys
    risk_level = regime.get("risk_level", "Unknown")
    label = regime.get("label", "Market regime unavailable")
    if default_list == "avoid" or risk_level == "High":
        action = "NO TRADE IS THE TRADE: protect capital first. Treat every idea as an alert until the tape repairs."
    elif no_trade_state:
        watch = ", ".join(t for t, _d in day[:2]) or ", ".join(t for t, _d in swing[:2]) or "the watchlist"
        action = f"NO CLEAN BUY SETUPS RIGHT NOW. Best action: watch {watch} for confirmation, avoid chasing."
    else:
        action = "Selective trading only: take only names that pass the quality gate, trigger, VWAP/opening-range confirmation, and defined stop."

    best_day = None
    if day:
        t, d = day[0]
        best_day = {
            "ticker": t,
            "action": d.get("decision", {}).get("action") or d.get("recLine"),
            "score": d.get("score"),
            "risk_reward": d.get("chart", {}).get("rr"),
            "intraday": d.get("intraday", {}).get("label"),
            "catalyst": d.get("catalyst_detail", {}).get("label") or d.get("catalyst"),
        }
    best_swing = [
        {"ticker": t, "action": d.get("recLine"), "score": d.get("score"), "risk_reward": d.get("chart", {}).get("rr"), "catalyst": d.get("catalyst_detail", {}).get("label") or d.get("catalyst")}
        for t, d in swing[:3]
    ]
    trap_list = [
        {"ticker": t, "action": d.get("recLine"), "reason": d.get("doNot"), "intraday": d.get("intraday", {}).get("label")}
        for t, d in traps[:4]
    ]
    event_flags = [
        {"ticker": t, "label": d.get("event_risk", {}).get("label"), "severity": d.get("event_risk", {}).get("severity"), "read": d.get("event_risk", {}).get("read")}
        for t, d in data.items()
        if d.get("event_risk", {}).get("severity") in {"medium", "high"}
    ]
    event_flags.sort(key=lambda x: ({"high": 0, "medium": 1}.get(str(x.get("severity")), 2), x.get("ticker") or ""))
    bullets = [
        f"Market: {label} / risk {risk_level}.",
        f"Default view: {default_list} with {default_ticker} selected.",
        f"Counts: Day {len(ranked_items(data, 'day', 999))}, Swing {len(ranked_items(data, 'swing', 999))}, Traps {len(ranked_items(data, 'avoid', 999))}.",
    ]
    if no_trade_state:
        bullets.append("Active buys: none. No Trade Is the Trade until at least one setup passes the quality gate.")
    else:
        bullets.append("Active buys: " + ", ".join(t for t, _d in active_buys[:4]) + ".")
    if best_day:
        label_text = "Best watch idea" if no_trade_state else "Best day idea"
        bullets.append(f"{label_text}: {best_day['ticker']} — {best_day['action']} ({best_day['risk_reward']}).")
    else:
        bullets.append("Best day idea: none clean enough right now.")
    if traps:
        bullets.append("Main traps: " + ", ".join(t for t, _d in traps[:4]) + ".")
    if event_flags:
        bullets.append("Event risk: " + ", ".join(f"{x['ticker']} ({x['label']})" for x in event_flags[:4]) + ".")
    return {
        "title": "Morning Desk Note · No Trade Is the Trade" if no_trade_state else "Morning Desk Note",
        "market": f"{label} · Risk {risk_level}",
        "action": action,
        "no_trade_state": no_trade_state,
        "active_buy_count": len(active_buys),
        "active_buys": [t for t, _d in active_buys[:6]],
        "best_day": best_day,
        "best_swing": best_swing,
        "traps": trap_list,
        "event_flags": event_flags[:6],
        "catalyst_focus": [
            {"ticker": t, "label": d.get("catalyst_detail", {}).get("label") or d.get("catalyst"), "type": d.get("catalyst_detail", {}).get("type"), "confidence": d.get("catalyst_detail", {}).get("confidence")}
            for t, d in ranked_items(data, default_list, 5)
        ],
        "bullets": bullets,
        "plain_text": "\n".join([action, *bullets]),
    }


def validate_candidate(ticker: str, c: dict[str, Any]) -> list[str]:
    required = ["company", "score", "recLine", "recClass", "recText", "list", "why", "doNot", "chart", "metrics", "plan"]
    errors = [f"{ticker}: missing {key}" for key in required if key not in c or c[key] in (None, "")]
    raw_lists = c.get("list")
    lists_have_valid_schema = type(raw_lists) is list and all(type(item) is str for item in raw_lists)
    candidate_lists = cast(list[str], raw_lists) if lists_have_valid_schema else []
    if not lists_have_valid_schema:
        errors.append(f"{ticker}: list schema must be an exact list containing only exact strings")
    blocked = publication_is_blocked(c)
    if not candidate_lists and not blocked:
        errors.append(f"{ticker}: must belong to at least one list")
    desk_lane = c.get("desk_lane")
    if desk_lane not in {None, "core", "on_deck", "team_idea", "watch"}:
        errors.append(f"{ticker}: invalid desk_lane")
    if desk_lane in {"core", "on_deck", "watch"} and desk_lane not in candidate_lists:
        errors.append(f"{ticker}: {desk_lane} membership missing from lists")
    trade_lists = ACTIVE_TRADE_LISTS.intersection(candidate_lists)
    if desk_lane == "on_deck" and trade_lists:
        errors.append(f"{ticker}: On Deck names cannot belong to trade lists")
    if desk_lane == "watch" and trade_lists:
        errors.append(f"{ticker}: Watch names cannot belong to trade lists")
    if desk_lane == "watch" and not isinstance(c.get("watch"), dict):
        errors.append(f"{ticker}: Watch names need their watch facts")
    if not isinstance(c.get("score"), int) or not 0 <= c["score"] <= 100:
        errors.append(f"{ticker}: score must be 0-100 int")
    if not blocked and "Invalidation" not in c.get("plan", {}):
        errors.append(f"{ticker}: plan needs Invalidation risk line")
    if not blocked and "Buy trigger" not in c.get("plan", {}):
        errors.append(f"{ticker}: plan needs Buy trigger")
    if not c.get("event_risk") and not blocked:
        errors.append(f"{ticker}: missing event_risk")
    catalyst_detail = c.get("catalyst_detail") or {}
    if not catalyst_detail:
        if not blocked:
            errors.append(f"{ticker}: missing catalyst_detail")
    elif not blocked:
        for key in ["type", "label", "plain_english", "confidence"]:
            if not catalyst_detail.get(key):
                errors.append(f"{ticker}: catalyst_detail missing {key}")
    if blocked:
        forbidden: list[str] = []
        raw_integrity_gate = c.get("data_integrity")
        integrity_gate: dict[str, Any] = raw_integrity_gate if type(raw_integrity_gate) is dict else {}
        research_ready = integrity_gate.get("research_ready") is True
        research_session_date = integrity_gate.get("research_session_date") if research_ready else None
        unknown_top = sorted(str(key) for key in c if key not in BLOCKED_CANDIDATE_FIELDS)
        if unknown_top:
            errors.append(f"{ticker}: blocked candidate has unknown top-level fields: {', '.join(unknown_top)}")

        nested_schemas = (
            ("intraday", sanitize_blocked_intraday(
                c.get("intraday"),
                retain_completed_series=research_ready,
                session_date=research_session_date if type(research_session_date) is str else None,
            )),
            ("event_risk", sanitize_blocked_event_risk(c.get("event_risk"))),
            ("catalyst_detail", sanitize_blocked_catalyst(c.get("catalyst_detail"))),
            ("data_integrity", sanitize_blocked_gate(c.get("data_integrity"), integrity=True)),
            ("quality_gate", sanitize_blocked_gate(c.get("quality_gate"), integrity=False)),
            ("teamIdea", sanitize_blocked_team_idea(c.get("teamIdea"))),
            ("research_snapshot", sanitize_completed_research_snapshot(c.get("research_snapshot"))),
            ("watch", sanitize_blocked_watch(c.get("watch"))),
        )
        for lane, sanitized in nested_schemas:
            if lane in c and c.get(lane) != sanitized:
                errors.append(f"{ticker}: blocked {lane} contains unknown, malformed, or nested fields")
        snapshot = c.get("research_snapshot")
        if research_ready:
            if integrity_gate.get("trade_ready") is not False or integrity_gate.get("research_blockers") != []:
                errors.append(f"{ticker}: completed research requires an exact non-trade-ready gate with no research blockers")
            if not isinstance(snapshot, dict) or not snapshot:
                errors.append(f"{ticker}: completed research snapshot is missing")
            elif snapshot.get("session_date") != research_session_date:
                errors.append(f"{ticker}: completed research snapshot session does not match the integrity gate")
            else:
                raw_intraday_projection = c.get("intraday")
                intraday_projection: dict[str, Any] = raw_intraday_projection if type(raw_intraday_projection) is dict else {}
                series = validated_completed_research_series(intraday_projection.get("series"), research_session_date) if type(research_session_date) is str else None
                if series is None or snapshot.get("summary") != completed_research_summary(series):
                    errors.append(f"{ticker}: completed research summary does not match the retained candles")
        elif snapshot not in ({}, None):
            errors.append(f"{ticker}: non-research-ready record exposes a completed research snapshot")

        blocked_list = candidate_lists
        if lists_have_valid_schema and any(item not in BLOCKED_LIST_VALUES for item in blocked_list):
            errors.append(f"{ticker}: blocked list contains unknown or malformed fields")
            blocked_list = []
        blocked_rank = c.get("rank", {})
        if type(blocked_rank) is not dict or any(
            key not in BLOCKED_RANK_FIELDS or type(value) is not int or value <= 0
            for key, value in blocked_rank.items()
        ):
            errors.append(f"{ticker}: blocked rank contains unknown or malformed fields")
            blocked_rank = {}
        metrics = c.get("metrics", {})
        if type(metrics) is not dict or any(
            key not in METRIC_FIELDS or value != 0 for key, value in metrics.items()
        ):
            errors.append(f"{ticker}: blocked metrics contains unknown or malformed fields")
            metrics = {}
        for lane, empty_type in (("chart", dict), ("trend", list), ("pattern", dict), ("plan", dict), ("risk_reward", dict), ("news", list)):
            if lane in c and (type(c[lane]) is not empty_type or c[lane]):
                errors.append(f"{ticker}: blocked {lane} must use its empty sanitized structure")
        decision = c.get("decision", {})
        decision_fields = {"version", "verdict", "action", "one_sentence_verdict"}
        if type(decision) is not dict or any(
            key not in decision_fields or type(value) is not str for key, value in decision.items()
        ):
            errors.append(f"{ticker}: blocked decision contains unknown, malformed, or nested fields")
            decision = {}

        recursive_scope = {
            key: c[key] for key in unknown_top if key in c
        }
        recursive_scope.update({
            lane: c[lane] for lane in ("intraday", "event_risk", "catalyst_detail", "teamIdea", "watch")
            if lane in c
        })
        forbidden.extend(nested_actionable_prose(recursive_scope))
        friends = c.get("friends", [])
        if type(friends) is not list or friends:
            errors.append(f"{ticker}: blocked friends must be an empty list")
        if "source_health" in c:
            errors.extend(
                f"{ticker}: blocked {finding}"
                for finding in blocked_source_health_errors(c.get("source_health"))
            )
        forbidden.extend(key for key in ("score", "dayScore", "swingScore") if c.get(key) not in (0, None))
        if ACTIVE_TRADE_LISTS.intersection(blocked_list):
            forbidden.append("list")
        if ACTIVE_TRADE_LISTS.intersection(blocked_rank):
            forbidden.append("rank")
        if c.get("rec") != "WAIT" or c.get("recClass") != "wait":
            forbidden.append("recommendation")
        forbidden.extend(key for key in ("chart", "pattern", "plan", "risk_reward") if c.get(key))
        if any(metrics.get(key) not in (0, None) for key in METRIC_FIELDS):
            forbidden.append("metrics")
        intraday = c.get("intraday")
        if "intraday" in c and not isinstance(intraday, dict):
            errors.append(f"{ticker}: blocked candidate has malformed intraday structure")
            intraday = {}
        elif intraday is None:
            intraday = {}
        forbidden.extend(
            f"intraday.{key}" for key in blocked_intraday_forbidden_fields(intraday, research_ready=research_ready)
        )
        if "news" in c:
            raw_news, malformed_news = blocked_news_findings(c.get("news"))
            forbidden.extend(raw_news)
            if malformed_news:
                errors.append(
                    f"{ticker}: blocked candidate has malformed news structure: "
                    + ", ".join(sorted(set(malformed_news)))
                )
        forbidden.extend(f"decision.{key}" for key in BLOCKED_DECISION_ACTION_FIELDS if key in decision)
        forbidden.extend(key for key in BLOCKED_PROSE_FIELDS if prose_is_actionable(c.get(key)))
        forbidden.extend(
            f"decision.{key}" for key in BLOCKED_DECISION_PROSE_FIELDS
            if prose_is_actionable(decision.get(key))
        )
        for lane, fields in (("event_risk", {"label", "read"}), ("catalyst_detail", {"label", "plain_english"})):
            value = c.get(lane)
            if type(value) is dict:
                forbidden.extend(f"{lane}.{key}" for key in fields if key in value)
        if forbidden:
            errors.append(f"{ticker}: blocked candidate exposes actionable fields: {', '.join(sorted(set(forbidden)))}")
    elif not action_is_authorized(c):
        intraday = c.get("intraday")
        if type(intraday) is dict and neutralize_quality_blocked_intraday(intraday) != intraday:
            errors.append(f"{ticker}: quality-blocked intraday contains action-authority aliases")
        if c.get("rec") != "WAIT" or c.get("recClass") not in {"wait", "no"}:
            errors.append(f"{ticker}: quality-blocked candidate exposes an active recommendation")
        decision = c.get("decision")
        if type(decision) is dict and decision.get("action") not in {None, "WAIT"}:
            errors.append(f"{ticker}: quality-blocked decision exposes an active action")
    errors.extend(validate_plan_fields(ticker, c))
    return errors


SECTOR_MAP_PATH = ROOT / "sector_map.json"


def fetch_board_fund(symbol: str) -> dict[str, Any]:
    return fetch_yahoo_price_volume(symbol) if symbol == "^VIX" else fetch_verified_chart(symbol)


def load_sector_map() -> dict[str, Any]:
    """The committed ticker → sector/theme map, or {} with a one-line reason on stderr. {} makes the board
    publish `sectors_by_ticker: null` and `sector_map: "unavailable"` (final review I3), never a guess."""
    try:
        loaded = json.loads(SECTOR_MAP_PATH.read_text())
    except (OSError, ValueError) as exc:
        print(f"market_board: sector map unavailable ({type(exc).__name__})", file=sys.stderr)
        return {}
    if not isinstance(loaded, dict) or not isinstance(loaded.get("sectors"), dict) or not loaded["sectors"]:
        print("market_board: sector map unavailable (no sectors)", file=sys.stderr)
        return {}
    return loaded


# The plan book the refresh keeps (update_pattern_stats.PLAN_LATEST): this run reads the book as the last run
# left it, so a running plan whose stock is no longer in the feed still gets its sector (final review I4).
PLAN_BOOK_PATH = ROOT / "results" / "plan_book_next_open_v1_latest.json"


def active_plan_tickers() -> set[str]:
    """The tickers of the book's pending and open plans, or an empty set with a one-line reason on stderr."""
    try:
        book = json.loads(PLAN_BOOK_PATH.read_text())
    except (OSError, ValueError) as exc:
        print(f"market_board: plan book unreadable ({type(exc).__name__}); plan tickers left out", file=sys.stderr)
        return set()
    plans = book.get("plans") if isinstance(book, dict) else None
    if not isinstance(plans, dict):
        print("market_board: plan book has no plans object; plan tickers left out", file=sys.stderr)
        return set()
    return {plan["ticker"] for plan in plans.values()
            if isinstance(plan, dict) and plan.get("status") in ACTIVE_STATUSES
            and isinstance(plan.get("ticker"), str) and plan["ticker"]}


def board_tickers(data: dict[str, Any], seed_feed: dict[str, Any], plan_tickers: set[str]) -> list[str]:
    """Spec §3.2: every Core (analyzed or not), running-plan, followed and Watch ticker. Followed and Watch
    stocks are records in `data`; Core stocks the scan missed and plans whose stock left the feed are not."""
    roster = seed_feed.get("desk_roster") if isinstance(seed_feed, dict) else None
    core = roster.get("core") if isinstance(roster, dict) else None
    out = {t for t in data if isinstance(t, str) and t}
    out.update(t for t in (core if isinstance(core, list) else []) if isinstance(t, str) and t)
    out.update(plan_tickers)
    return sorted(out)


def validate_feed(feed: dict[str, Any]) -> None:
    errors: list[str] = []
    if "data" not in feed or not isinstance(feed["data"], dict):
        errors.append("feed missing data object")
    if "smartData" not in feed or not isinstance(feed["smartData"], dict):
        errors.append("feed missing smartData object")
    for ticker, candidate in feed.get("data", {}).items():
        errors.extend(validate_candidate(ticker, candidate))
        if ticker not in feed.get("smartData", {}):
            errors.append(f"{ticker}: missing smartData")
        elif publication_is_blocked(candidate):
            smart = feed.get("smartData", {}).get(ticker)
            if type(smart) is not dict or sanitize_blocked_smart_data(smart) != smart:
                errors.append(f"{ticker}: blocked smartData is malformed or exposes guidance")
    roster = feed.get("desk_roster")
    if str(feed.get("version", "")).endswith("persistent-roster") and not roster:
        errors.append("persistent-roster feed missing desk_roster")
    elif roster:
        core = roster.get("core")
        on_deck_limit = roster.get("on_deck_limit")
        if roster.get("version") != 1 or not isinstance(core, list) or not core:
            errors.append("desk_roster must contain a version-1 Core list")
        elif not isinstance(on_deck_limit, int) or isinstance(on_deck_limit, bool) or on_deck_limit < 0:
            errors.append("desk_roster has invalid on_deck_limit")
        else:
            data = feed.get("data", {})
            missing_core = roster.get("missing_core") or []
            analyzed_core = roster.get("analyzed_core") or []
            candidate_core = {ticker for ticker, candidate in data.items() if candidate.get("desk_lane") == "core"}
            expected_core = set(core) - set(missing_core)
            if not set(missing_core).issubset(core) or candidate_core != expected_core or set(analyzed_core) != expected_core:
                errors.append("desk_roster Core coverage does not match candidate lanes")
            on_deck_count = sum(1 for candidate in data.values() if candidate.get("desk_lane") == "on_deck")
            if on_deck_count > on_deck_limit:
                errors.append("desk_roster On Deck capacity exceeded")
    if errors:
        raise ValueError("Feed validation failed:\n- " + "\n- ".join(errors))


def load_seed_feed(path: Path) -> dict[str, Any]:
    with path.open() as f:
        return json.load(f)


def generate(
    seed_path: Path,
    *,
    live_prices: bool = False,
    live_regime: bool = False,
    price_snapshot: Path | None = None,
    regime_snapshot: Path | None = None,
) -> dict[str, Any]:
    seed_feed = load_seed_feed(seed_path)
    if live_prices:
        seed_feed = enrich_seeds_with_price_volume(seed_feed, price_snapshot)
    if live_regime:
        regime, snapshot = fetch_market_regime(regime_snapshot)
        seed_feed = apply_market_sector_context(seed_feed, regime)
    data: dict[str, Any] = {}
    for seed in seed_feed.get("candidates", []):
        ticker, candidate = build_candidate(seed)
        data[ticker] = candidate
    recalculate_ranks(data)

    smart_context = deepcopy(seed_feed.get("smart_context", {}))
    if live_prices:
        for ticker, sm in smart_context.items():
            d = data.get(ticker)
            if not d:
                continue
            sm["read"] = (
                f"Big-money/context clues are {str(sm.get('strength', 'context')).lower()} only. "
                f"The trade still depends on {d['recLine']} and the risk line: {d['plan'].get('Invalidation', 'risk not defined')}."
            )
    for ticker, candidate in data.items():
        if publication_is_blocked(candidate):
            smart_context[ticker] = sanitize_blocked_smart_data(smart_context.get(ticker))

    market_regime = deepcopy(seed_feed.get("market_regime", {}))
    default_list, default_ticker = choose_default_list_and_ticker(data, market_regime)
    market_regime["default_view"] = default_list.replace("_", " ")
    desk_note = build_desk_note(data, market_regime, default_list, default_ticker)

    board = None
    if live_regime:
        # The Market page's board never costs a refresh (final review I2): any failure leaves it out of the feed.
        try:
            board = market_board.build_market_board(snapshot.get("results", {}), fetch_board_fund, load_sector_map(),
                                                    board_tickers(data, seed_feed, active_plan_tickers()))
        except Exception as exc:  # noqa: BLE001
            print(f"market_board: left out of the feed ({type(exc).__name__}: {str(exc)[:200]})", file=sys.stderr)
            board = None

    scanner_seed = str(seed_feed.get("version", "")).startswith("scan-")
    feed = {
        "version": "1.18.0-persistent-roster" if scanner_seed and live_regime else "1.4.0" if live_regime else "1.2.0" if live_prices else "1.1.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": (
            "universe_scan.py scan-v1 + persistent-core-roster-v1 + intraday-chart-series-v1 + no-trade-desk-note-v1 + quality-gate-v1 + decision-v1 + catalyst-classification-v2 + event-risk-calendar + intraday-vwap-opening-range + support-resistance-rr + yahoo-price-volume + market-sector-regime"
            if scanner_seed and live_regime
            else
            "generate_signals.py seeded-v1 + yahoo-price-volume + market-sector-regime"
            if live_regime
            else "generate_signals.py seeded-v1 + yahoo-price-volume"
            if live_prices
            else "generate_signals.py seeded-v1"
        ),
        "market_regime": market_regime,
        **({"market_board": board} if board is not None else {}),
        "desk_note": desk_note,
        "default_list": default_list,
        "default_ticker": default_ticker,
        "data": data,
        "smartData": smart_context,
        "team_ideas": deepcopy(seed_feed.get("team_ideas", {})),
        "watch": deepcopy(seed_feed.get("watch", {})),
        "desk_roster": deepcopy(seed_feed.get("desk_roster", {})),
        "price_volume_snapshot": str(price_snapshot) if live_prices and price_snapshot else None,
        "market_regime_snapshot": str(regime_snapshot) if live_regime and regime_snapshot else None,
    }
    attach_plan_proposals(feed)
    validate_feed(feed)
    return feed


def write_json(path: Path, feed: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(feed, indent=2) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Signal Desk signals.json")
    parser.add_argument("--seed", type=Path, default=DEFAULT_SEED)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--sidecar", type=Path, default=DEFAULT_SIDECAR)
    parser.add_argument("--no-sidecar", action="store_true")
    parser.add_argument("--live-prices", action="store_true", help="Enrich seeded candidates with Yahoo chart price/volume data")
    parser.add_argument("--price-snapshot", type=Path, default=DEFAULT_PRICE_SNAPSHOT)
    parser.add_argument("--live-regime", action="store_true", help="Enrich market/sector regime from index and sector ETFs")
    parser.add_argument("--regime-snapshot", type=Path, default=DEFAULT_REGIME_SNAPSHOT)
    args = parser.parse_args()

    live_prices = args.live_prices or args.live_regime
    feed = generate(
        args.seed,
        live_prices=live_prices,
        live_regime=args.live_regime,
        price_snapshot=args.price_snapshot if live_prices else None,
        regime_snapshot=args.regime_snapshot if args.live_regime else None,
    )
    write_json(args.out, feed)
    if not args.no_sidecar:
        write_json(args.sidecar, feed)
    print(json.dumps({
        "ok": True,
        "version": feed["version"],
        "tickers": len(feed["data"]),
        "out": str(args.out),
        "sidecar": None if args.no_sidecar else str(args.sidecar),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
