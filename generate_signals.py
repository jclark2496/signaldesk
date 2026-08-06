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
import time
import urllib.parse
import urllib.request
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from target_integrity import validate_observed_target
from universe_scan import calculate_risk_reward, fetch_verified_chart

ROOT = Path(__file__).resolve().parent
DEFAULT_SEED = ROOT / "seed_candidates.json"
DEFAULT_OUT = ROOT / "signals.json"
DEFAULT_SIDECAR = ROOT / "web" / "signals.json"
DEFAULT_PRICE_SNAPSHOT = ROOT / "price_volume_snapshot.json"
DEFAULT_REGIME_SNAPSHOT = ROOT / "market_regime_snapshot.json"

SECTOR_ETFS = {
    "semiconductors": "SOXX",
    "software": "IGV",
    "mega_cap_tech": "QQQ",
    "crypto_beta": "BLOK",
    "fintech": "FINX",
    "auto_ev": "CARZ",
    "market": "SPY",
}

MAX_INTRADAY_AGE_MINUTES = 90.0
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
                if completed_session_age < 1 or completed_session_age > 4:
                    blockers.append("daily session is not the recent completed session for the open market")
    else:
        sessions = {daily_session, intraday_session, final_price_session} - {""}
        if len(sessions) == 1:
            market_session_date = next(iter(sessions))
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
        comparable_prices = [prices["intraday"], prices["final_price"]] if intraday_session_state == "regular_open" else list(prices.values())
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
    return {
        "schema_version": 1,
        "status": verified_status if not blockers else "blocked",
        "trade_ready": not blockers,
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

TICKER_SECTOR = {
    "NVDA": "semiconductors",
    "AMD": "semiconductors",
    "AVGO": "semiconductors",
    "ARM": "semiconductors",
    "SMCI": "semiconductors",
    "PLTR": "software",
    "META": "mega_cap_tech",
    "COIN": "crypto_beta",
    "SOFI": "fintech",
    "TSLA": "auto_ev",
}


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
        if severity in {"high", "medium"}:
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
                vol_score = volume_component_from_rel(pv["rel_volume"])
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

    sectors: dict[str, Any] = {}
    for sector, symbol in SECTOR_ETFS.items():
        if sector == "market":
            continue
        snap = results.get(symbol, {})
        bucket = regime_bucket(snap)
        title, text = sector_label_from_bucket(bucket)
        sectors[sector] = {
            "etf": symbol,
            "bucket": bucket,
            "label": title,
            "summary": text,
            "price": fmt_price(snap.get("price")) if snap else "-",
            "day": fmt_pct(snap.get("day_change_pct")) if snap else "-",
            "five_day": fmt_pct(snap.get("change_5d_pct")) if snap else "-",
            "above_20d": bool(snap.get("above_20d")),
            "market_score": sector_score_from_bucket(bucket),
        }

    required_verified_symbols = {"SPY", "QQQ", "IWM", *SECTOR_ETFS.values()}
    verified_sessions = {
        str(results[symbol].get("source_health", {}).get("market_session_date"))
        for symbol in required_verified_symbols
        if results.get(symbol, {}).get("source_health", {}).get("market_session_date")
    }
    market_sources_ready = (
        required_verified_symbols.issubset(results)
        and "^VIX" in results
        and len(verified_sessions) == 1
    )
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
            "market_session_date": next(iter(verified_sessions)) if len(verified_sessions) == 1 else None,
            "required_symbols": sorted(required_verified_symbols),
            "missing_symbols": sorted(required_verified_symbols - set(results)),
            "errors": sorted(errors),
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
        seed.setdefault("source_health", {})["market_regime"] = deepcopy(regime.get("data_integrity", {}))
        context = sectors.get(sector, {})
        market_score = int(context.get("market_score", seed.get("score_inputs", {}).get("market_fit", 5)))
        seed.setdefault("score_inputs", {})["market_fit"] = market_score
        sector_label = context.get("label", "Market context mixed")
        sector_etf = context.get("etf", "SPY")
        prefix = f"{sector_etf} backdrop: {sector_label}."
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

    positives: list[str] = []
    blockers: list[str] = list(integrity.get("blockers") or [])
    if integrity.get("trade_ready"):
        positives.append("required market inputs passed internal integrity checks")

    if market_fit >= 7:
        positives.append("market/sector backdrop supports selective longs")
    elif market_fit <= 4:
        blockers.append("market or sector backdrop is fighting the setup")

    if volume >= 13:
        positives.append("volume shows real interest")
    else:
        blockers.append("volume is not strong enough yet")

    if technical >= 13:
        positives.append("price structure is usable")
    else:
        blockers.append("price structure needs repair")

    intraday_status = intraday.get("status")
    if intraday_status in {"confirmed", "constructive"}:
        positives.append("intraday tape is confirming")
    elif intraday_status in {"weak", "failed_breakout"}:
        blockers.append("intraday tape is weak or failed the opening move")
    else:
        blockers.append("intraday confirmation is not strong enough")

    rr_quality = str(rr.get("quality") or "R/R unknown")
    if not target_valid:
        blockers.append(f"target integrity failed: {target_integrity_reason}")
    elif r_to_t1 >= 1.35:
        positives.append(f"reward/risk is acceptable ({r_to_t1:.2f}R to first target)")
    else:
        blockers.append(f"reward/risk is not clean enough ({r_to_t1:.2f}R to first target)")

    ctype = catalyst.get("type") or "unknown"
    weak_catalysts = {"none", "general_news", "unknown"}
    risky_catalysts = {"regulatory_legal", "ma_strategic", "labor_supply_chain", "analyst_downgrade"}
    if ctype in risky_catalysts:
        blockers.append(f"catalyst is binary/risky: {catalyst.get('label', ctype)}")
    elif ctype in weak_catalysts or catalyst_score < 8:
        blockers.append("catalyst is not specific enough yet")
    else:
        positives.append(f"catalyst is identifiable: {catalyst.get('label', ctype)}")

    if event.get("severity") == "high":
        blockers.append(f"high event risk: {event.get('label', 'event risk')}")
    elif event.get("severity") == "medium":
        blockers.append(f"event risk needs caution: {event.get('label', 'event risk')}")

    if trap_risk >= 30:
        blockers.append("trap risk is too high for a fresh action")
    elif trap_risk <= 16:
        positives.append("trap risk is controlled")

    active_buy_allowed = (
        rec_class == "buy"
        and bool(integrity.get("trade_ready"))
        and target_valid
        and market_fit >= 6
        and volume >= 12
        and technical >= 12
        and intraday_status in {"confirmed", "constructive"}
        and r_to_t1 >= 1.25
        and ctype not in weak_catalysts | risky_catalysts
        and event.get("severity") != "high"
        and trap_risk < 28
    )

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
    elif positives and len(blockers) <= 2:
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
    if desk_lane == "on_deck":
        lists = [kind for kind in lists if kind not in {"day", "swing"}]
    if desk_lane in {"core", "on_deck"} and desk_lane not in lists:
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
    if not c.get("list"):
        errors.append(f"{ticker}: must belong to at least one list")
    desk_lane = c.get("desk_lane")
    if desk_lane not in {None, "core", "on_deck", "team_idea"}:
        errors.append(f"{ticker}: invalid desk_lane")
    if desk_lane in {"core", "on_deck"} and desk_lane not in c.get("list", []):
        errors.append(f"{ticker}: {desk_lane} membership missing from lists")
    trade_lists = {"day", "swing"}.intersection(c.get("list", []))
    if desk_lane == "on_deck" and trade_lists:
        errors.append(f"{ticker}: On Deck names cannot belong to trade lists")
    if not isinstance(c.get("score"), int) or not 0 <= c["score"] <= 100:
        errors.append(f"{ticker}: score must be 0-100 int")
    if "Invalidation" not in c.get("plan", {}):
        errors.append(f"{ticker}: plan needs Invalidation risk line")
    if "Buy trigger" not in c.get("plan", {}):
        errors.append(f"{ticker}: plan needs Buy trigger")
    if not c.get("event_risk"):
        errors.append(f"{ticker}: missing event_risk")
    catalyst_detail = c.get("catalyst_detail") or {}
    if not catalyst_detail:
        errors.append(f"{ticker}: missing catalyst_detail")
    else:
        for key in ["type", "label", "plain_english", "confidence"]:
            if not catalyst_detail.get(key):
                errors.append(f"{ticker}: catalyst_detail missing {key}")
    return errors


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
        regime, _snapshot = fetch_market_regime(regime_snapshot)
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

    market_regime = deepcopy(seed_feed.get("market_regime", {}))
    default_list, default_ticker = choose_default_list_and_ticker(data, market_regime)
    market_regime["default_view"] = default_list.replace("_", " ")
    desk_note = build_desk_note(data, market_regime, default_list, default_ticker)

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
        "desk_note": desk_note,
        "default_list": default_list,
        "default_ticker": default_ticker,
        "data": data,
        "smartData": smart_context,
        "team_ideas": deepcopy(seed_feed.get("team_ideas", {})),
        "desk_roster": deepcopy(seed_feed.get("desk_roster", {})),
        "price_volume_snapshot": str(price_snapshot) if live_prices and price_snapshot else None,
        "market_regime_snapshot": str(regime_snapshot) if live_regime and regime_snapshot else None,
    }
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
