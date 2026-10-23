#!/usr/bin/env python3
"""Build a Signal Desk candidate seed feed from a broader starter universe.

Prototype scanner: Yahoo chart endpoint -> liquid/moving names -> plain-English
candidate seed records. generate_signals.py still owns final price/regime enrichment,
rank recalculation, validation, and UI feed output.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from pathlib import Path
from statistics import mean
from typing import Any
from zoneinfo import ZoneInfo

from corporate_action_integrity import reconcile_corporate_actions
from market_event_calendar import fetch_earnings_window, fetch_split_window, normalize_split_ratio, ticker_calendar
from market_data_verification import fetch_daily_history
from next_open_plans import is_session, last_completed_session, sessions_through
from reliability_decisions import build_decision_run, record_decision_run
from reliability_observations import XNYS_EARLY_CLOSES
from target_integrity import TARGET_MODEL_VERSION

ROOT = Path(__file__).resolve().parent
DEFAULT_OUT = ROOT / "candidate_universe.json"
DEFAULT_SNAPSHOT = ROOT / "universe_scan_snapshot.json"
DEFAULT_TEAM_IDEAS = ROOT / "team_ideas.json"
DEFAULT_DESK_ROSTER = ROOT / "desk_roster.json"
DEFAULT_RELIABILITY_LEDGER = ROOT / "results" / "reliability_decisions_v1.jsonl"
DEFAULT_RELIABILITY_LATEST = ROOT / "results" / "reliability_decisions_v1_latest.json"
# The locked VPS runner cannot pass a new argument, so the Watch list path comes from the environment.
DEFAULT_WATCH_LIST = Path(os.environ.get("SIGNAL_DESK_WATCH_LIST", str(ROOT / "watch_list.json")))
WATCH_STALE_SESSIONS = 3  # a list more than this many XNYS sessions behind the latest completed one is not used
WATCH_LIST_SIZE = 10
TEAM_IDEA_TICKER = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
# The main verification budget with no Team Ideas: 15 Core + 5 On Deck + 2 spares. The run itself uses
# verification_budget(), which grows by one per followed stock.
NASDAQ_CANDIDATE_VERIFICATION_BUDGET = 22
VERIFIED_DAILY_MIN_BARS = 50
RELIABILITY_FEATURE_KEYS = (
    "instrument_type", "price", "prev_close", "day_change_pct", "rel_volume",
    "volume", "avg_volume", "sma10", "sma20", "sma50", "atr14", "hi10",
    "lo10", "hi20", "lo20", "hi60", "change_5d_pct", "above_20d", "above_50d",
)

STARTER_UNIVERSE = [
    # Mega / liquid tech
    "NVDA", "AMD", "AVGO", "ARM", "SMCI", "TSM", "MU", "MRVL", "ASML", "AMAT", "LRCX", "KLAC",
    "AAPL", "MSFT", "META", "GOOGL", "AMZN", "NFLX", "CRM", "ORCL", "ADBE", "NOW", "SNOW", "DDOG", "NET", "PLTR", "CRWD", "PANW", "ZS",
    # High beta / retail attention
    "TSLA", "RIVN", "LCID", "COIN", "MSTR", "HOOD", "SOFI", "AFRM", "UPST", "XYZ", "PYPL", "SHOP", "ROKU", "UBER", "LYFT", "DKNG", "RBLX",
    # Broad liquid / event movers
    "JPM", "BAC", "GS", "XOM", "CVX", "OXY", "LLY", "UNH", "MRNA", "PFE", "BA", "CAT", "DE", "GE", "NKE", "WMT", "COST", "DIS",
    # ETFs / context-adjacent high-liquidity watches
    "QQQ", "SPY", "IWM", "SOXX", "XLK", "XLF", "XLE", "XBI",
]

SECTOR_MAP = {
    "NVDA":"semiconductors","AMD":"semiconductors","AVGO":"semiconductors","ARM":"semiconductors","SMCI":"semiconductors","TSM":"semiconductors","MU":"semiconductors","MRVL":"semiconductors","ASML":"semiconductors","AMAT":"semiconductors","LRCX":"semiconductors","KLAC":"semiconductors",
    "AAPL":"mega_cap_tech","MSFT":"mega_cap_tech","META":"mega_cap_tech","GOOGL":"mega_cap_tech","AMZN":"mega_cap_tech","NFLX":"mega_cap_tech",
    "CRM":"software","ORCL":"software","ADBE":"software","NOW":"software","SNOW":"software","DDOG":"software","NET":"software","PLTR":"software","CRWD":"software","PANW":"software","ZS":"software",
    "TSLA":"auto_ev","RIVN":"auto_ev","LCID":"auto_ev",
    "COIN":"crypto_beta","MSTR":"crypto_beta","HOOD":"fintech","SOFI":"fintech","AFRM":"fintech","UPST":"fintech","XYZ":"fintech","PYPL":"fintech",
    "SHOP":"software","ROKU":"software","UBER":"software","LYFT":"software","DKNG":"software","RBLX":"software",
    "JPM":"banks","BAC":"banks","GS":"banks","XOM":"energy","CVX":"energy","OXY":"energy","LLY":"healthcare","UNH":"healthcare","MRNA":"healthcare","PFE":"healthcare","BA":"industrials","CAT":"industrials","DE":"industrials","GE":"industrials","SPCX":"industrials","NKE":"consumer_discretionary","WMT":"consumer_staples","COST":"consumer_staples","DIS":"consumer_discretionary",
}

COMPANY = {
    "NVDA":"NVIDIA","AMD":"Advanced Micro Devices","AVGO":"Broadcom","ARM":"Arm Holdings","SMCI":"Super Micro Computer","TSM":"Taiwan Semiconductor","MU":"Micron","MRVL":"Marvell","ASML":"ASML","AMAT":"Applied Materials","LRCX":"Lam Research","KLAC":"KLA",
    "AAPL":"Apple","MSFT":"Microsoft","META":"Meta Platforms","GOOGL":"Alphabet","AMZN":"Amazon","NFLX":"Netflix","CRM":"Salesforce","ORCL":"Oracle","ADBE":"Adobe","NOW":"ServiceNow","SNOW":"Snowflake","DDOG":"Datadog","NET":"Cloudflare","PLTR":"Palantir","CRWD":"CrowdStrike","PANW":"Palo Alto Networks","ZS":"Zscaler",
    "TSLA":"Tesla","RIVN":"Rivian","LCID":"Lucid","COIN":"Coinbase","MSTR":"MicroStrategy","HOOD":"Robinhood","SOFI":"SoFi","AFRM":"Affirm","UPST":"Upstart","XYZ":"Block","PYPL":"PayPal","SHOP":"Shopify","ROKU":"Roku","UBER":"Uber","LYFT":"Lyft","DKNG":"DraftKings","RBLX":"Roblox",
    "JPM":"JPMorgan Chase","BAC":"Bank of America","GS":"Goldman Sachs","XOM":"Exxon Mobil","CVX":"Chevron","OXY":"Occidental Petroleum","LLY":"Eli Lilly","UNH":"UnitedHealth Group","MRNA":"Moderna","PFE":"Pfizer","BA":"Boeing","CAT":"Caterpillar","DE":"Deere","GE":"GE Aerospace","SPCX":"SpaceX","NKE":"Nike","WMT":"Walmart","COST":"Costco","DIS":"Walt Disney",
}

NEWS_TICKER_ALIASES = {
    "GOOGL": {"GOOG"},
    "GOOG": {"GOOGL"},
}

NEWS_NAME_ALIASES = {
    "GOOGL": ["Alphabet", "Google"],
    "META": ["Facebook"],
    "XOM": ["Exxon"],
}


def load_team_ideas(path: Path) -> dict[str, dict[str, Any]]:
    """Load active, validated requested tickers without trusting file contents."""
    if not path.exists():
        return {}
    payload = json.loads(path.read_text())
    rows = payload.get("ideas", []) if isinstance(payload, dict) else []
    if not isinstance(rows, list):
        raise ValueError("Team Ideas store must contain an ideas list")
    ideas: dict[str, dict[str, Any]] = {}
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        ticker = str(raw.get("ticker") or "").strip().upper()
        if not TEAM_IDEA_TICKER.fullmatch(ticker):
            continue
        ideas[ticker] = {
            "ticker": ticker,
            "setup": str(raw.get("setup") or "Momentum")[:40],
            "note": " ".join(str(raw.get("note") or "").split())[:180],
            "submitted_at": raw.get("submitted_at"),
            "updated_at": raw.get("updated_at"),
            "status": raw.get("status") or "queued",
        }
    return ideas


def load_desk_roster(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ValueError(f"Desk roster not found: {path}")
    payload = json.loads(path.read_text())
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("Desk roster must use version 1")
    raw_core = payload.get("core")
    if not isinstance(raw_core, list) or not 1 <= len(raw_core) <= 20:
        raise ValueError("Desk roster must contain 1 to 20 Core tickers")
    core = [str(ticker).strip().upper() for ticker in raw_core]
    if any(not TEAM_IDEA_TICKER.fullmatch(ticker) for ticker in core):
        raise ValueError("Desk roster contains an invalid Core ticker")
    if len(set(core)) != len(core):
        raise ValueError("Desk roster contains duplicate Core tickers")
    on_deck_limit = payload.get("on_deck_limit")
    if not isinstance(on_deck_limit, int) or isinstance(on_deck_limit, bool) or not 0 <= on_deck_limit <= 20:
        raise ValueError("Desk roster on_deck_limit must be an integer from 0 to 20")
    return {"version": 1, "core": core, "on_deck_limit": on_deck_limit}


def load_watch_list(path: Path, now: datetime) -> dict[str, Any]:
    """The nightly Watch list, or none: a missing, unreadable or stale list carries no names."""
    empty = {"state": "missing", "session_date": None, "stocks": [], "arrivals": []}
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError):
        return empty
    if not isinstance(payload, dict) or not isinstance(payload.get("stocks"), list):
        return empty
    stocks = [
        s for s in payload["stocks"]
        if isinstance(s, dict) and TEAM_IDEA_TICKER.fullmatch(str(s.get("ticker", "")))
    ]
    session = payload.get("session_date")
    try:
        listed = date.fromisoformat(session) if isinstance(session, str) else None
    except ValueError:
        listed = None
    # watch_scan always writes an XNYS session date; anything else is not our list.
    if listed is None or not is_session(listed):
        return empty
    raw_arrivals = payload.get("arrivals")
    latest = last_completed_session(now)
    # sessions_through includes both ends, so a list for the session before the latest is 1 behind.
    behind = len(sessions_through(listed, latest)) - 1 if latest and listed <= latest else 0
    if behind > WATCH_STALE_SESSIONS:
        return {"state": "stale", "session_date": session, "stocks": [], "arrivals": []}
    return {
        "state": "ok",
        "session_date": session,
        "stocks": stocks[:WATCH_LIST_SIZE],
        "arrivals": [t for t in raw_arrivals if isinstance(t, str)] if isinstance(raw_arrivals, list) else [],
    }


def verification_budget(core: list[str], ideas: dict[str, Any], on_deck_limit: int) -> int:
    """Main Nasdaq verification budget: every Core and followed name, the On Deck slots, and 2 spares."""
    return len(core) + len(ideas) + on_deck_limit + 2


def attach_team_idea(seed: dict[str, Any], idea: dict[str, Any]) -> dict[str, Any]:
    seed["team_idea"] = dict(idea)
    seed["lists"] = list(dict.fromkeys([*(seed.get("lists") or []), "friend"]))
    seed["friends"] = [["Team idea", idea.get("note") or "Submitted for team review"]]
    seed["why_seed"] = (
        f"Team request ({idea.get('setup') or 'Review'}): {idea.get('note') or 'Submitted for review'}. "
        f"{seed.get('why_seed') or ''}"
    ).strip()
    return seed


def select_candidates(seeds: list[dict[str, Any]], core_tickers: list[str], on_deck_limit: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_ticker: dict[str, dict[str, Any]] = {}
    for seed in seeds:
        ticker = seed["ticker"]
        existing = by_ticker.get(ticker)
        if existing is None or (seed.get("team_idea") and not existing.get("team_idea")):
            by_ticker[ticker] = seed
    ranked = sorted(
        by_ticker.values(),
        key=lambda seed: (
            -(seed["score_inputs"]["volume"] + seed["score_inputs"]["trend"] + seed["score_inputs"]["technical"]),
            seed["ticker"],
        ),
    )
    requested = [seed for seed in ranked if seed.get("team_idea")]
    core_set = set(core_tickers)
    core_by_ticker = {seed["ticker"]: seed for seed in ranked if seed["ticker"] in core_set}
    core = []
    for ticker in core_tickers:
        seed = core_by_ticker.get(ticker)
        if seed:
            seed["desk_lane"] = "core"
            core.append(seed)
    discovered = []
    if on_deck_limit:
        for seed in ranked:
            if seed["ticker"] in core_by_ticker or seed.get("team_idea"):
                continue
            seed["desk_lane"] = "on_deck"
            discovered.append(seed)
            if len(discovered) == on_deck_limit:
                break
    selected_by_ticker = {seed["ticker"]: seed for seed in [*core, *discovered]}
    for seed in requested:
        if seed["ticker"] not in selected_by_ticker:
            seed["desk_lane"] = "team_idea"
            selected_by_ticker[seed["ticker"]] = seed
    return list(selected_by_ticker.values()), requested


def verification_shortlist(
    seeds: list[dict[str, Any]],
    core_tickers: list[str],
    discovery_limit: int,
    *,
    budget: int = 30,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Prioritize Core, then Team Ideas, then discovery within a hard request budget."""
    if budget < 1:
        return [], list(seeds)
    preliminary, _requested = select_candidates(seeds, core_tickers, discovery_limit)
    core = [row for row in preliminary if row.get("desk_lane") == "core"]
    team = [row for row in preliminary if row.get("team_idea") and row.get("desk_lane") != "core"]
    discovery = [row for row in preliminary if row not in core and row not in team]
    ordered = [*core, *team, *discovery]
    return ordered[:budget], ordered[budget:]


def scanner_rank_score(seed: dict[str, Any]) -> float:
    score_inputs = seed.get("score_inputs") or {}
    total = 0.0
    for key in ("volume", "trend", "technical"):
        value = score_inputs.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError(f"{seed.get('ticker', 'candidate')}: scanner rank inputs are unavailable")
        total += float(value)
    return total


def reliability_features(candidate: dict[str, Any]) -> dict[str, Any]:
    """Retain bounded point-in-time scanner inputs, never news or private Team Idea prose."""
    features = {key: candidate.get(key) for key in RELIABILITY_FEATURE_KEYS if key in candidate}
    if "instrument_type" in features and features["instrument_type"] not in {"EQUITY", "ETF"}:
        features["instrument_type"] = "UNKNOWN"
    return features


def new_reliability_traces(scan_universe: list[str], core_tickers: list[str], team_idea_tickers: list[str]) -> dict[str, dict[str, Any]]:
    core = set(core_tickers)
    team = set(team_idea_tickers)
    traces: dict[str, dict[str, Any]] = {}
    for ticker in scan_universe:
        bypass = "core" if ticker in core else "team_idea" if ticker in team else None
        traces[ticker] = {
            "source_fetched": False,
            "discovery_pipeline_completed": False,
            "context_excluded": False,
            "prefilter_qualified": None,
            "prefilter_bypass_reason": bypass,
            "verification_shortlisted": False,
            "verification_omitted": False,
            "verification_passed": None,
            "verification_coverage": None,
            "selected_lane": None,
            "source_error_code": None,
            "verification_error_code": None,
            "discovery_source_health": {},
            "discovery_features": {},
            "verification_source_health": {},
            "verification_features": {},
            "prefilter_score": None,
            "verification_score": None,
        }
    return traces


def record_reliability_source(trace: dict[str, Any], candidate: dict[str, Any]) -> None:
    trace["source_fetched"] = True
    trace["discovery_source_health"] = dict(candidate.get("source_health") or {})
    trace["discovery_features"] = reliability_features(candidate)


def record_reliability_verification(trace: dict[str, Any], payload: dict[str, Any], candidate: dict[str, Any] | None = None) -> None:
    bars = payload.get("bars") or []
    latest = bars[-1] if bars and isinstance(bars[-1], dict) else {}
    health = {
        "status": payload.get("status") or "available",
        "provider": payload.get("provider") or "Nasdaq public historical endpoint",
        "fetched_at": payload.get("fetched_at"),
        "market_session_date": latest.get("session_date") or latest.get("date"),
    }
    if candidate is not None:
        health.update(dict(candidate.get("source_health") or {}))
        trace["verification_features"] = reliability_features(candidate)
    trace["verification_source_health"] = health


def categorize_verification_error(error: Exception) -> str:
    message = str(error).lower()
    if ("at least" in message and "bars" in message) or ("insufficient" in message and "history" in message):
        return "insufficient_verified_history"
    if "session" in message or "market date" in message:
        return "session_mismatch"
    if "price disagreement" in message or "prices are unavailable" in message or "price mismatch" in message:
        return "price_mismatch"
    if "split" in message or "corporate action" in message:
        return "corporate_action_review"
    if any(marker in message for marker in ("http", "url", "timeout", "timed out", "no data", "unavailable")):
        return "daily_history_unavailable"
    return "verification_failed_other"


def fmt_price(x: float | None) -> str:
    return "-" if x is None or not math.isfinite(x) else f"{x:.2f}"


def fmt_pct(x: float | None) -> str:
    return "-" if x is None or not math.isfinite(x) else f"{x:+.1f}%"


def fmt_rel(x: float | None) -> str:
    return "-" if x is None or not math.isfinite(x) else f"{x:.1f}x"


# A modeled, typical U-shaped intraday profile: the cumulative share of a full regular day's
# volume traded by each number of minutes after the 09:30 ET open. It describes a typical day,
# not any ticker, and only paces partial-day volume against a full-day average.
TYPICAL_CUMULATIVE_VOLUME_SHARE = (
    (0, 0.0), (30, 0.12), (60, 0.20), (90, 0.27), (120, 0.33), (150, 0.38), (180, 0.43),
    (210, 0.48), (240, 0.53), (270, 0.58), (300, 0.64), (330, 0.70), (360, 0.80), (390, 1.0),
)
MIN_EXPECTED_VOLUME_SHARE = 0.12  # the first half hour is too noisy to extrapolate further


def expected_volume_share(at: datetime | None) -> float | None:
    """Typical share of a regular day's volume traded by `at`; None outside the regular session."""
    if at is None:
        return None
    local = at.astimezone(ZoneInfo("America/New_York"))
    if local.weekday() >= 5:
        return None
    session_minutes = 210 if local.date().isoformat() in XNYS_EARLY_CLOSES else 390
    elapsed = local.hour * 60 + local.minute + local.second / 60 - (9 * 60 + 30)
    if elapsed <= 0 or elapsed >= session_minutes:
        return None
    position = elapsed * 390 / session_minutes
    curve = TYPICAL_CUMULATIVE_VOLUME_SHARE
    for (left_minute, left_share), (right_minute, right_share) in zip(curve, curve[1:]):
        if position <= right_minute:
            share = left_share + (position - left_minute) / (right_minute - left_minute) * (right_share - left_share)
            return max(MIN_EXPECTED_VOLUME_SHARE, share)
    return None


def paced_rel_volume(rel_volume: Any, at: datetime | None) -> float | None:
    """Partial-day relative volume divided by the typical share of a day's volume traded by `at`."""
    if isinstance(rel_volume, bool) or not isinstance(rel_volume, (int, float)) or not math.isfinite(rel_volume):
        return None
    share = expected_volume_share(at)
    return rel_volume / share if share else None


def volume_score_for(c: dict[str, Any]) -> int:
    """Volume score input; during the session the pace keeps a partial day from reading as weak."""
    pace = c.get("rel_volume_pace")
    rel = pace if isinstance(pace, (int, float)) and math.isfinite(pace) else c.get("rel_volume")
    return clamp(7 + (rel or 1) * 3.4)


def volume_ratio_for(c: dict[str, Any]) -> float | None:
    """Volume ratio for setup classification; prefers the pace so a partial day isn't read as quiet."""
    pace = c.get("rel_volume_pace")
    return pace if isinstance(pace, (int, float)) and math.isfinite(pace) else c.get("rel_volume")


def chart_company_name(meta: dict[str, Any]) -> str | None:
    """Yahoo's own name for the listing (longName, else shortName), or None."""
    for key in ("longName", "shortName"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def fetch_chart(ticker: str, timeout: float = 8.0) -> dict[str, Any]:
    sym = urllib.parse.quote(ticker)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=3mo&interval=1d&events=div%2Csplits"
    req = urllib.request.Request(url, headers={"User-Agent": "SignalDeskPrototype/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        payload = json.loads(res.read().decode("utf-8"))
    result = (payload.get("chart", {}).get("result") or [None])[0]
    if not result:
        raise ValueError("no chart result")
    meta = result.get("meta", {})
    q = (result.get("indicators", {}).get("quote") or [{}])[0]
    timestamps = result.get("timestamp", []) or []
    closes = [float(x) if isinstance(x, (int, float)) else None for x in q.get("close", [])]
    highs = [float(x) if isinstance(x, (int, float)) else None for x in q.get("high", [])]
    lows = [float(x) if isinstance(x, (int, float)) else None for x in q.get("low", [])]
    volumes = [float(x) if isinstance(x, (int, float)) else None for x in q.get("volume", [])]
    rows = [(int(ts), c, h, l, v) for ts, c, h, l, v in zip(timestamps, closes, highs, lows, volumes) if isinstance(ts, (int, float)) and c and h and l and v]
    if len(rows) < 25:
        raise ValueError("not enough daily bars")
    # Every session Yahoo lists in its last five daily bars, complete or not, and — only when one of those bars has
    # no close (Yahoo left Sep 22 2026's bar empty for a day) — the previous session's close from a one-day chart's
    # meta, which Yahoo fills even when the daily bar is empty. `reconcile_verified_daily` uses it as the witness for
    # the last completed session while a live session is open.
    raw_tail = [(ts, c) for ts, c in zip(timestamps, closes) if isinstance(ts, (int, float))][-5:]
    raw_sessions = [datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(ZoneInfo("America/New_York")).date().isoformat() for ts, _c in raw_tail]
    previous_close_quote = None
    if any(c is None for _ts, c in raw_tail):
        try:
            one_day = urllib.request.Request(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=1d&interval=5m&includePrePost=false",
                headers={"User-Agent": "SignalDeskPrototype/1.0"},
            )
            with urllib.request.urlopen(one_day, timeout=timeout) as res:
                one_day_meta = ((json.loads(res.read().decode("utf-8")).get("chart", {}).get("result") or [{}])[0] or {}).get("meta", {})
            candidate_prev = one_day_meta.get("previousClose")
            if isinstance(candidate_prev, (int, float)) and math.isfinite(float(candidate_prev)) and float(candidate_prev) > 0:
                previous_close_quote = float(candidate_prev)
        except (urllib.error.URLError, OSError, ValueError, TimeoutError):
            previous_close_quote = None
    latest_bar_at = datetime.fromtimestamp(rows[-1][0], tz=timezone.utc)
    quote_timestamp = meta.get("regularMarketTime")
    quote_at = datetime.fromtimestamp(int(quote_timestamp), tz=timezone.utc) if isinstance(quote_timestamp, (int, float)) else latest_bar_at
    closes = [r[1] for r in rows]
    highs = [r[2] for r in rows]
    lows = [r[3] for r in rows]
    volumes = [r[4] for r in rows]
    price = float(meta.get("regularMarketPrice") or closes[-1])
    prev = closes[-2]
    avg_vol = mean(volumes[-21:-1]) if len(volumes) >= 22 else mean(volumes[:-1])
    rel_vol = volumes[-1] / avg_vol if avg_vol else None
    sma10 = mean(closes[-10:])
    sma20 = mean(closes[-20:])
    sma50 = mean(closes[-50:]) if len(closes) >= 50 else mean(closes)
    true_ranges = []
    for idx in range(1, len(closes)):
        true_ranges.append(max(highs[idx] - lows[idx], abs(highs[idx] - closes[idx - 1]), abs(lows[idx] - closes[idx - 1])))
    atr14 = mean(true_ranges[-14:]) if len(true_ranges) >= 14 else mean(true_ranges) if true_ranges else None
    hi10 = max(highs[-10:])
    lo10 = min(lows[-10:])
    hi20 = max(highs[-20:])
    lo20 = min(lows[-20:])
    hi60 = max(highs[-60:]) if len(highs) >= 60 else max(highs)
    fetched_at = datetime.now(timezone.utc)
    raw_events = result.get("events") or {}
    splits = [
        {
            "date": datetime.fromtimestamp(int(event["date"]), tz=timezone.utc).astimezone(ZoneInfo("America/New_York")).date().isoformat(),
            "ratio": normalize_split_ratio(event.get("splitRatio") or f"{event.get('numerator')}:{event.get('denominator')}"),
        }
        for event in (raw_events.get("splits") or {}).values()
        if isinstance(event, dict) and isinstance(event.get("date"), (int, float))
    ]
    dividends = [
        {
            "date": datetime.fromtimestamp(int(event["date"]), tz=timezone.utc).astimezone(ZoneInfo("America/New_York")).date().isoformat(),
            "amount": event.get("amount"),
        }
        for event in (raw_events.get("dividends") or {}).values()
        if isinstance(event, dict) and isinstance(event.get("date"), (int, float))
    ]
    return {
        "ticker": ticker,
        "instrument_type": str(meta.get("instrumentType") or "").upper(),
        "company_name": chart_company_name(meta),
        "daily_history": [
            {
                "session_date": datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(ZoneInfo("America/New_York")).date().isoformat(),
                "close": close,
            }
            for ts, close, _high, _low, _volume in rows[-5:]
        ],
        "price": price,
        "prev_close": prev,
        "raw_sessions": raw_sessions,
        "previous_close_quote": previous_close_quote,
        "day_change_pct": (price - prev) / prev * 100,
        "rel_volume": rel_vol,
        "rel_volume_pace": paced_rel_volume(rel_vol, quote_at),
        "volume": volumes[-1],
        "avg_volume": avg_vol,
        "sma10": sma10,
        "sma20": sma20,
        "sma50": sma50,
        "atr14": atr14,
        "hi10": hi10,
        "lo10": lo10,
        "hi20": hi20,
        "lo20": lo20,
        "hi60": hi60,
        "low_today": lows[-1],
        "high_today": highs[-1],
        "change_5d_pct": (price - closes[-6]) / closes[-6] * 100 if len(closes) >= 6 and closes[-6] else None,
        "above_20d": price >= sma20,
        "above_50d": price >= sma50,
        "corporate_actions": {"splits": splits, "dividends": dividends},
        "source_health": {
            "status": "available",
            "provider": "Yahoo chart endpoint",
            "fetched_at": fetched_at.isoformat(),
            "latest_quote_at": quote_at.isoformat(),
            "latest_history_bar_at": latest_bar_at.isoformat(),
            "market_session_date": quote_at.astimezone(ZoneInfo("America/New_York")).date().isoformat(),
            "history_session_date": latest_bar_at.astimezone(ZoneInfo("America/New_York")).date().isoformat(),
            "price": price,
        },
    }


def reconcile_verified_daily(
    yahoo: dict[str, Any],
    verified: dict[str, Any],
    split_calendar: dict[str, Any] | None = None,
) -> dict[str, Any]:
    bars = verified.get("bars") if isinstance(verified, dict) else None
    if not isinstance(bars, list) or len(bars) < VERIFIED_DAILY_MIN_BARS:
        raise ValueError(f"verified daily history needs at least {VERIFIED_DAILY_MIN_BARS} bars")
    raw_yahoo_health = yahoo.get("source_health")
    yahoo_health: dict[str, Any] = raw_yahoo_health if isinstance(raw_yahoo_health, dict) else {}
    yahoo_price = yahoo.get("price")
    verified_price = verified.get("price")
    verified_session = str(verified.get("market_session_date") or bars[-1]["session_date"])
    raw_yahoo_history = yahoo.get("daily_history")
    yahoo_history = raw_yahoo_history if isinstance(raw_yahoo_history, list) else []
    matching_yahoo_bar = next(
        (row for row in yahoo_history if isinstance(row, dict) and row.get("session_date") == verified_session),
        None,
    )
    close_witness = "bar"
    if matching_yahoo_bar is None:
        # Second witness (Sep 23 2026): Yahoo can leave a just-closed session's daily bar empty for hours after
        # the close while its closing quote is already dated that session (every ticker on Sep 22 2026, still
        # empty at 7 am the next day). The quote is Yahoo's own word for the same session, so it stands in for
        # the bar; the price tolerance below applies to it exactly as to a bar. A quote dated another session
        # is no witness, and the disagreement stands.
        quote_session = str(yahoo_health.get("market_session_date") or "")
        previous_close_quote = yahoo.get("previous_close_quote")
        raw_sessions = [str(s) for s in (yahoo.get("raw_sessions") or [])]
        # While a live session is open, Yahoo's one-day meta names the previous session's close. It witnesses
        # Nasdaq's session only when Yahoo's own timeline agrees that session was the last one before the live
        # one: the session appears among Yahoo's listed bars (its close merely empty) and nothing complete or
        # listed sits between it and the quote's session.
        previous_session_witnessed = (
            quote_session > verified_session
            and verified_session in raw_sessions
            and not any(verified_session < s < quote_session for s in raw_sessions)
            and not any(isinstance(row, dict) and verified_session < str(row.get("session_date") or "") < quote_session for row in yahoo_history)
            and isinstance(previous_close_quote, (int, float)) and math.isfinite(float(previous_close_quote)) and float(previous_close_quote) > 0
        )
        if (quote_session == verified_session and isinstance(yahoo_price, (int, float))
                and math.isfinite(float(yahoo_price)) and float(yahoo_price) > 0):
            matching_yahoo_bar = {"session_date": verified_session, "close": float(yahoo_price)}
            close_witness = "quote"
        elif previous_session_witnessed:
            matching_yahoo_bar = {"session_date": verified_session, "close": float(previous_close_quote)}
            close_witness = "previous_close"
        else:
            raise ValueError("cross-source daily session disagreement")
    yahoo_history_price = matching_yahoo_bar.get("close")
    if not isinstance(yahoo_history_price, (int, float)) or not isinstance(verified_price, (int, float)) or verified_price <= 0:
        raise ValueError("cross-source prices are unavailable")
    divergence = abs(float(yahoo_history_price) - float(verified_price)) / float(verified_price) * 100.0
    if divergence > 1.0:
        raise ValueError(f"cross-source price disagreement is {divergence:.3f}%")
    if not isinstance(yahoo_price, (int, float)) or not math.isfinite(float(yahoo_price)) or float(yahoo_price) <= 0:
        raise ValueError("current Yahoo quote is unavailable")
    yahoo_session = str(yahoo_health.get("market_session_date") or "")
    try:
        yahoo_session_date = datetime.fromisoformat(yahoo_session).date()
        verified_session_date = datetime.fromisoformat(verified_session).date()
    except ValueError as exc:
        raise ValueError("cross-source market session is invalid") from exc
    if yahoo_session_date < verified_session_date:
        raise ValueError("Yahoo quote session predates verified daily history")
    live_session = yahoo_session_date > verified_session_date

    closes = [float(row["close"]) for row in bars]
    highs = [float(row["high"]) for row in bars]
    lows = [float(row["low"]) for row in bars]
    volumes = [float(row["volume"]) for row in bars]
    price = float(yahoo_price)
    previous_close = float(verified_price) if live_session else closes[-2]
    avg_volume = mean(volumes[-21:-1])
    true_ranges = [
        max(highs[index] - lows[index], abs(highs[index] - closes[index - 1]), abs(lows[index] - closes[index - 1]))
        for index in range(1, len(closes))
    ]
    session_date = verified_session
    session_close = datetime.combine(
        datetime.fromisoformat(session_date).date(),
        datetime_time(16, 0),
        tzinfo=ZoneInfo("America/New_York"),
    ).astimezone(timezone.utc)
    sma20 = mean(closes[-20:])
    sma50 = mean(closes[-50:])
    corporate_action_health = reconcile_corporate_actions(yahoo, split_calendar, bars)
    rel_volume = yahoo.get("rel_volume") if live_session else volumes[-1] / avg_volume if avg_volume else None
    rel_volume_pace = yahoo.get("rel_volume_pace") if live_session else None
    volume = yahoo.get("volume") if live_session else volumes[-1]
    display_avg_volume = yahoo.get("avg_volume") if live_session else avg_volume
    low_today = yahoo.get("low_today") if live_session else lows[-1]
    high_today = yahoo.get("high_today") if live_session else highs[-1]
    change_5d_base = closes[-5] if live_session else closes[-6]
    reconciled = dict(yahoo)
    reconciled.pop("daily_history", None)
    reconciled.update({
        "price": price,
        "prev_close": previous_close,
        "day_change_pct": (price - previous_close) / previous_close * 100.0,
        "rel_volume": rel_volume,
        "rel_volume_pace": rel_volume_pace,
        "volume": volume,
        "avg_volume": display_avg_volume,
        "sma10": mean(closes[-10:]),
        "sma20": sma20,
        "sma50": sma50,
        "atr14": mean(true_ranges[-14:]),
        "hi10": max(highs[-10:]),
        "lo10": min(lows[-10:]),
        "hi20": max(highs[-20:]),
        "lo20": min(lows[-20:]),
        "hi60": max(highs[-60:]),
        "low_today": low_today,
        "high_today": high_today,
        "change_5d_pct": (price - change_5d_base) / change_5d_base * 100.0,
        "above_20d": price >= sma20,
        "above_50d": price >= sma50,
        "source_health": {
            "status": "available",
            "provider": verified.get("provider", "Nasdaq public historical endpoint"),
            "fetched_at": verified.get("fetched_at"),
            "latest_bar_at": session_close.isoformat(),
            "market_session_date": session_date,
            "price": float(verified_price),
            "bar_count": len(bars),
            "cross_source_price_divergence_pct": round(divergence, 4),
            "daily_close_witness": close_witness,
        },
        "quote_source_health": dict(yahoo.get("source_health") or {}),
        "corporate_action_health": corporate_action_health,
    })
    return reconciled


def reconcile_limited_history_team_idea(
    yahoo: dict[str, Any],
    verified: dict[str, Any],
    split_calendar: dict[str, Any] | None = None,
) -> dict[str, Any]:
    bars = verified.get("bars") if isinstance(verified, dict) else None
    if not isinstance(bars, list) or len(bars) < 2:
        raise ValueError("limited-history Team Idea needs at least 2 verified daily bars")
    raw_yahoo_health = yahoo.get("source_health")
    yahoo_health: dict[str, Any] = raw_yahoo_health if isinstance(raw_yahoo_health, dict) else {}
    yahoo_price = yahoo.get("price")
    verified_price = verified.get("price")
    verified_session = str(verified.get("market_session_date") or bars[-1]["session_date"])
    raw_yahoo_history = yahoo.get("daily_history")
    yahoo_history = raw_yahoo_history if isinstance(raw_yahoo_history, list) else []
    matching_yahoo_bar = next(
        (row for row in yahoo_history if isinstance(row, dict) and row.get("session_date") == verified_session),
        None,
    )
    close_witness = "bar"
    if matching_yahoo_bar is None:
        # Second witness (Sep 23 2026): Yahoo can leave a just-closed session's daily bar empty for hours after
        # the close while its closing quote is already dated that session (every ticker on Sep 22 2026, still
        # empty at 7 am the next day). The quote is Yahoo's own word for the same session, so it stands in for
        # the bar; the price tolerance below applies to it exactly as to a bar. A quote dated another session
        # is no witness, and the disagreement stands.
        quote_session = str(yahoo_health.get("market_session_date") or "")
        previous_close_quote = yahoo.get("previous_close_quote")
        raw_sessions = [str(s) for s in (yahoo.get("raw_sessions") or [])]
        # While a live session is open, Yahoo's one-day meta names the previous session's close. It witnesses
        # Nasdaq's session only when Yahoo's own timeline agrees that session was the last one before the live
        # one: the session appears among Yahoo's listed bars (its close merely empty) and nothing complete or
        # listed sits between it and the quote's session.
        previous_session_witnessed = (
            quote_session > verified_session
            and verified_session in raw_sessions
            and not any(verified_session < s < quote_session for s in raw_sessions)
            and not any(isinstance(row, dict) and verified_session < str(row.get("session_date") or "") < quote_session for row in yahoo_history)
            and isinstance(previous_close_quote, (int, float)) and math.isfinite(float(previous_close_quote)) and float(previous_close_quote) > 0
        )
        if (quote_session == verified_session and isinstance(yahoo_price, (int, float))
                and math.isfinite(float(yahoo_price)) and float(yahoo_price) > 0):
            matching_yahoo_bar = {"session_date": verified_session, "close": float(yahoo_price)}
            close_witness = "quote"
        elif previous_session_witnessed:
            matching_yahoo_bar = {"session_date": verified_session, "close": float(previous_close_quote)}
            close_witness = "previous_close"
        else:
            raise ValueError("cross-source daily session disagreement")
    yahoo_history_price = matching_yahoo_bar.get("close")
    if not isinstance(yahoo_history_price, (int, float)) or not isinstance(verified_price, (int, float)) or verified_price <= 0:
        raise ValueError("cross-source prices are unavailable")
    divergence = abs(float(yahoo_history_price) - float(verified_price)) / float(verified_price) * 100.0
    if divergence > 1.0:
        raise ValueError(f"cross-source price disagreement is {divergence:.3f}%")
    if not isinstance(yahoo_price, (int, float)) or not math.isfinite(float(yahoo_price)) or float(yahoo_price) <= 0:
        raise ValueError("current Yahoo quote is unavailable")
    yahoo_session = str(yahoo_health.get("market_session_date") or "")
    try:
        yahoo_session_date = datetime.fromisoformat(yahoo_session).date()
        verified_session_date = datetime.fromisoformat(verified_session).date()
    except ValueError as exc:
        raise ValueError("cross-source market session is invalid") from exc
    if yahoo_session_date < verified_session_date:
        raise ValueError("Yahoo quote session predates verified daily history")
    live_session = yahoo_session_date > verified_session_date

    closes = [float(row["close"]) for row in bars]
    highs = [float(row["high"]) for row in bars]
    lows = [float(row["low"]) for row in bars]
    volumes = [float(row["volume"]) for row in bars]
    price = float(yahoo_price)
    previous_close = float(verified_price) if live_session else closes[-2]
    prior_volumes = volumes[-21:-1]
    avg_volume = mean(prior_volumes) if prior_volumes else volumes[-1]
    true_ranges = [
        max(highs[index] - lows[index], abs(highs[index] - closes[index - 1]), abs(lows[index] - closes[index - 1]))
        for index in range(1, len(closes))
    ]
    session_close = datetime.combine(
        verified_session_date,
        datetime_time(16, 0),
        tzinfo=ZoneInfo("America/New_York"),
    ).astimezone(timezone.utc)
    rel_volume = yahoo.get("rel_volume") if live_session else volumes[-1] / avg_volume if avg_volume else None
    rel_volume_pace = yahoo.get("rel_volume_pace") if live_session else None
    volume = yahoo.get("volume") if live_session else volumes[-1]
    limited = dict(yahoo)
    limited.pop("daily_history", None)
    limited.update({
        "price": price,
        "prev_close": previous_close,
        "day_change_pct": (price - previous_close) / previous_close * 100.0,
        "rel_volume": rel_volume,
        "rel_volume_pace": rel_volume_pace,
        "volume": volume,
        "avg_volume": yahoo.get("avg_volume") if live_session else avg_volume,
        "sma10": None,
        "sma20": None,
        "sma50": None,
        "atr14": None,
        "hi10": None,
        "lo10": None,
        "hi20": None,
        "lo20": None,
        "hi60": None,
        "low_today": yahoo.get("low_today") if live_session else lows[-1],
        "high_today": yahoo.get("high_today") if live_session else highs[-1],
        "change_5d_pct": None,
        "above_20d": None,
        "above_50d": None,
        "source_health": {
            "status": "available",
            "provider": verified.get("provider", "Nasdaq public historical endpoint"),
            "fetched_at": verified.get("fetched_at"),
            "latest_bar_at": session_close.isoformat(),
            "market_session_date": verified_session,
            "price": float(verified_price),
            "bar_count": len(bars),
            "required_bar_count": VERIFIED_DAILY_MIN_BARS,
            "history_limited": True,
            "cross_source_price_divergence_pct": round(divergence, 4),
            "daily_close_witness": close_witness,
        },
        "quote_source_health": dict(yahoo_health),
        "corporate_action_health": reconcile_corporate_actions(yahoo, split_calendar, bars),
    })
    return limited


def nasdaq_asset_class(candidate: dict[str, Any]) -> str:
    return "etf" if str(candidate.get("instrument_type") or "").upper() == "ETF" else "stocks"


def fetch_verified_chart(ticker: str, timeout: float = 12.0) -> dict[str, Any]:
    yahoo = fetch_chart(ticker, timeout=min(timeout, 8.0))
    today = datetime.now(ZoneInfo("America/New_York")).date()
    verified = fetch_daily_history(
        ticker,
        today - timedelta(days=120),
        today,
        timeout=timeout,
        asset_class=nasdaq_asset_class(yahoo),
    )
    return reconcile_verified_daily(yahoo, verified)


def fetch_intraday(ticker: str, timeout: float = 8.0) -> dict[str, Any]:
    sym = urllib.parse.quote(ticker)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=1d&interval=5m&includePrePost=false"
    req = urllib.request.Request(url, headers={"User-Agent": "SignalDeskPrototype/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        payload = json.loads(res.read().decode("utf-8"))
    result = (payload.get("chart", {}).get("result") or [None])[0]
    if not result:
        raise ValueError("no intraday result")
    q = (result.get("indicators", {}).get("quote") or [{}])[0]
    meta = result.get("meta", {})
    timestamps = result.get("timestamp", []) or []
    rows = []
    cumulative_vwap_num = 0.0
    cumulative_vwap_den = 0.0
    for ts, o, c, h, l, v in zip(timestamps, q.get("open", []), q.get("close", []), q.get("high", []), q.get("low", []), q.get("volume", [])):
        if isinstance(c, (int, float)) and isinstance(h, (int, float)) and isinstance(l, (int, float)) and isinstance(v, (int, float)):
            open_px = float(o) if isinstance(o, (int, float)) else float(c)
            close_px = float(c)
            high_px = float(h)
            low_px = float(l)
            volume = float(v)
            if volume > 0:
                typical = (high_px + low_px + close_px) / 3
                cumulative_vwap_num += typical * volume
                cumulative_vwap_den += volume
            bar_vwap = cumulative_vwap_num / cumulative_vwap_den if cumulative_vwap_den else None
            rows.append((int(ts) if isinstance(ts, (int, float)) else None, open_px, close_px, high_px, low_px, volume, bar_vwap))
    if len(rows) < 6:
        raise ValueError("not enough intraday bars")
    vwap = rows[-1][6]
    open_rows = rows[:6]
    or_high = max(h for _ts, _o, _c, h, _l, _v, _vw in open_rows)
    or_low = min(l for _ts, _o, _c, _h, l, _v, _vw in open_rows)
    price = rows[-1][2]
    first = rows[0][2]
    high_since_open = max(h for _ts, _o, _c, h, _l, _v, _vw in rows)
    low_since_open = min(l for _ts, _o, _c, _h, l, _v, _vw in rows)
    if vwap and price > vwap and price > or_high:
        status = "confirmed"
        read = f"Above VWAP and breaking the opening range; actionable if it holds above {fmt_price(or_high)}."
        bias = "Actionable above VWAP / opening range"
        timing_delta, trap_delta = 2, -3
    elif vwap and price > vwap and price >= or_low:
        status = "constructive"
        read = f"Above VWAP, but not cleanly through the opening range yet. Needs {fmt_price(or_high)} confirmation."
        bias = "Constructive, wait for opening-range confirmation"
        timing_delta, trap_delta = 1, -1
    elif high_since_open > or_high and vwap and price < vwap:
        status = "failed_breakout"
        read = f"Poked above the opening range but fell back under VWAP. That is a chase-risk signal."
        bias = "Failed breakout; no fresh buy until VWAP reclaim"
        timing_delta, trap_delta = -3, 7
    elif vwap and price < vwap and price < or_low:
        status = "weak"
        read = f"Below VWAP and below the opening range; intraday tape is weak."
        bias = "Weak intraday tape"
        timing_delta, trap_delta = -4, 8
    else:
        status = "neutral"
        read = "Inside the opening range / near VWAP. Wait for a cleaner side to win."
        bias = "Neutral; wait for direction"
        timing_delta, trap_delta = -1, 2
    # Keep the feed small but useful: enough 5-minute bars for a real line/candle
    # chart, plus cumulative VWAP per point. Values are rounded for UI rendering,
    # not for execution-grade trading.
    series = [
        {
            "t": ts,
            "o": round(o, 2),
            "h": round(h, 2),
            "l": round(l, 2),
            "c": round(c, 2),
            "vwap": round(vw, 2) if vw else None,
        }
        for ts, o, c, h, l, _v, vw in rows[-96:]
    ]
    fetched_at = datetime.now(timezone.utc)
    regular_period = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    regular_start = datetime.fromtimestamp(regular_period["start"], tz=timezone.utc) if isinstance(regular_period.get("start"), (int, float)) else None
    regular_end = datetime.fromtimestamp(regular_period["end"], tz=timezone.utc) if isinstance(regular_period.get("end"), (int, float)) else None
    latest_bar_at = datetime.fromtimestamp(rows[-1][0], tz=timezone.utc)
    if regular_start and regular_end and regular_start <= fetched_at < regular_end:
        session_state = "regular_open"
    elif regular_start and latest_bar_at.astimezone(ZoneInfo("America/New_York")).date() < regular_start.astimezone(ZoneInfo("America/New_York")).date():
        session_state = "closed_after_session"
    else:
        session_state = "regular_closed"
    return {
        "status": status,
        "label": bias,
        "read": read,
        "price": fmt_price(price),
        "vwap": fmt_price(vwap),
        "opening_range_high": fmt_price(or_high),
        "opening_range_low": fmt_price(or_low),
        "session_change": fmt_pct((price - first) / first * 100 if first else None),
        "confirmation_line": fmt_price(or_high if status in {"constructive", "neutral"} else vwap or or_high),
        "timing_delta": timing_delta,
        "trap_delta": trap_delta,
        "bars": len(rows),
        "series": series,
        "series_source": "Yahoo 5m intraday bars",
        "source_health": {
            "status": "available",
            "provider": "Yahoo chart endpoint",
            "fetched_at": fetched_at.isoformat(),
            "latest_bar_at": latest_bar_at.isoformat(),
            "market_session_date": latest_bar_at.astimezone(ZoneInfo("America/New_York")).date().isoformat(),
            "session_state": session_state,
            "regular_session_start_at": regular_start.isoformat() if regular_start else None,
            "regular_session_end_at": regular_end.isoformat() if regular_end else None,
            "price": price,
        },
    }


def normalize_news_item(item: dict[str, Any]) -> dict[str, Any] | None:
    title = str(item.get("title") or "").strip()
    if not title:
        return None
    published_at = None
    raw_time = item.get("providerPublishTime")
    if isinstance(raw_time, (int, float)):
        published_at = datetime.fromtimestamp(raw_time, tz=timezone.utc).isoformat()
    return {
        "title": title,
        "source": str(item.get("publisher") or "Yahoo Finance").strip(),
        "published_at": published_at,
        "url": item.get("link"),
        "related_tickers": [str(t) for t in item.get("relatedTickers", []) if t],
    }


def classify_news_relevance(ticker: str, item: dict[str, Any]) -> tuple[str, str]:
    ticker = ticker.upper()
    title = item["title"]
    ticker_names = {ticker, *NEWS_TICKER_ALIASES.get(ticker, set())}
    if any(re.search(rf"\b{re.escape(symbol)}\b", title) for symbol in ticker_names):
        return "text_match", "Ticker or alias appears in headline"

    company_names = [COMPANY.get(ticker, ticker), *NEWS_NAME_ALIASES.get(ticker, [])]
    if any(re.search(rf"\b{re.escape(name)}\b", title, re.IGNORECASE) for name in company_names):
        return "text_match", "Company name appears in headline"

    related = {str(symbol).upper() for symbol in item.get("related_tickers", [])}
    company_symbols = {symbol for symbol in related if not symbol.startswith("^") and "=" not in symbol}
    if ticker_names & related and len(company_symbols) == 1:
        return "direct", "Only company ticker attached to article"
    return "broad", "Yahoo market or sector context"


def fetch_news(ticker: str, count: int = 3, timeout: float = 8.0) -> list[dict[str, Any]]:
    pool_size = max(9, count * 3)
    url = "https://query2.finance.yahoo.com/v1/finance/search?" + urllib.parse.urlencode({"q": ticker, "quotesCount": 0, "newsCount": pool_size})
    req = urllib.request.Request(url, headers={"User-Agent": "SignalDeskPrototype/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        payload = json.loads(res.read().decode("utf-8"))
    normalized = [normalize_news_item(item) for item in payload.get("news", [])[:pool_size]]
    articles = []
    for item in normalized:
        if not item:
            continue
        relevance, reason = classify_news_relevance(ticker, item)
        item["relevance"] = relevance
        item["relevance_reason"] = reason
        articles.append(item)
    relevant = [item for item in articles if item["relevance"] != "broad"]
    return (relevant or articles)[:count]


def fetch_calendar_events(ticker: str, timeout: float = 8.0) -> dict[str, Any]:
    """Best-effort Yahoo calendar lookup.

    Yahoo's public quoteSummary endpoint is not guaranteed, so this is an
    opportunistic enrichment. The scanner still emits an event-risk object even
    if this endpoint is unavailable.
    """
    url = f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{urllib.parse.quote(ticker)}?" + urllib.parse.urlencode({"modules": "calendarEvents"})
    req = urllib.request.Request(url, headers={"User-Agent": "SignalDeskPrototype/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        payload = json.loads(res.read().decode("utf-8"))
    result = (((payload.get("quoteSummary") or {}).get("result") or [{}])[0] or {}).get("calendarEvents") or {}
    earnings = result.get("earnings") or {}
    dates = earnings.get("earningsDate") or []
    parsed_dates = []
    for item in dates:
        raw = item.get("raw") if isinstance(item, dict) else None
        if raw:
            parsed_dates.append(datetime.fromtimestamp(int(raw), tz=timezone.utc).date().isoformat())
    return {
        "earnings_dates": parsed_dates,
        "ex_dividend_date": datetime.fromtimestamp(int(result["exDividendDate"]["raw"]), tz=timezone.utc).date().isoformat() if isinstance(result.get("exDividendDate"), dict) and result["exDividendDate"].get("raw") else None,
    }


# Keywords are matched whole-word (keyword_matches), so plural and inflected forms are listed
# explicitly after their stem ("probe", "probes", "probed", "probing"). There is deliberately no
# blanket suffix rule: "stake" must not match "Stakes", and a derived word with a different
# meaning is not an inflection.
CATALYST_RULES = [
    {
        "type": "earnings",
        "label": "Earnings/results",
        "plain": "Company results are driving attention.",
        "keywords": ["earnings", "results", "eps", "profit", "profits", "quarterly", "quarter", "quarters", "q1", "q2", "q3", "q4", "beats", "misses"],
        "score": 11,
        "risk": 6,
        "durability": "short-term / volatile",
    },
    {
        "type": "guidance",
        "label": "Guidance / outlook",
        "plain": "Forward guidance is changing expectations.",
        "keywords": ["guidance", "outlook", "forecast", "forecasts", "forecasted", "raises forecast", "raises forecasts", "cuts forecast", "cuts forecasts", "raises guidance", "lowers guidance", "sees fy", "full-year"],
        "score": 12,
        "risk": 6,
        "durability": "potentially durable, but event-driven",
    },
    {
        "type": "analyst_upgrade",
        "label": "Analyst upgrade / target raise",
        "plain": "Wall Street is raising expectations; tradable only if price confirms.",
        "keywords": ["upgrade", "upgrades", "upgraded", "raises price target", "raises price targets", "price target raised", "initiates at buy", "initiated at buy", "outperform", "overweight"],
        "score": 10,
        "risk": 3,
        "durability": "one-to-three day attention",
    },
    {
        "type": "analyst_downgrade",
        "label": "Analyst downgrade / target cut",
        "plain": "Wall Street is lowering expectations; avoid long setups unless price repairs.",
        "keywords": ["downgrade", "downgrades", "downgraded", "cuts price target", "cuts price targets", "cut price target", "price target cut", "price targets cut", "underperform", "sell rating", "sell ratings", "neutral from buy"],
        "score": 6,
        "risk": 6,
        "durability": "negative headline pressure",
    },
    {
        "type": "ai_sector_sympathy",
        "label": "AI / sector sympathy",
        "plain": "The move may be tied to AI/sector strength rather than company-specific news.",
        "keywords": ["ai", "artificial intelligence", "data center", "data centers", "gpu", "gpus", "semiconductor", "semiconductors", "chip", "chips", "cloud", "server", "servers", "infrastructure"],
        "score": 10,
        "risk": 3,
        "durability": "sector-driven",
    },
    {
        "type": "crypto_sympathy",
        "label": "Crypto sympathy",
        "plain": "This is moving with Bitcoin/crypto beta; confirm crypto and QQQ first.",
        "keywords": ["bitcoin", "crypto", "cryptocurrency", "cryptocurrencies", "ethereum", "blockchain", "btc", "coinbase"],
        "score": 9,
        "risk": 5,
        "durability": "macro/beta-sensitive",
    },
    {
        "type": "contract_customer_win",
        "label": "Contract / customer win",
        "plain": "A customer win or contract is the likely attention driver.",
        "keywords": ["contract", "contracts", "deal", "deals", "customer", "customers", "partnership", "partnerships", "partner", "partners", "partnered", "agreement", "agreements", "selected by", "wins order", "wins orders", "order from"],
        "score": 9,
        "risk": 4,
        "durability": "company-specific",
    },
    {
        "type": "product_launch",
        "label": "Product launch / roadmap",
        "plain": "Product news is creating interest; still needs volume and price confirmation.",
        "keywords": ["launch", "launches", "launched", "launching", "unveils", "introduces", "new product", "new products", "release", "releases", "released", "roadmap", "platform", "platforms", "chips unveiled"],
        "score": 8,
        "risk": 4,
        "durability": "attention catalyst",
    },
    {
        "type": "ma_strategic",
        "label": "M&A / strategic action",
        "plain": "Merger, acquisition, stake, or strategic action creates headline risk.",
        "keywords": ["acquisition", "acquisitions", "acquire", "acquires", "acquired", "acquiring", "merger", "mergers", "takeover", "takeovers", "buyout", "buyouts", "stake", "strategic review", "strategic reviews", "activist", "activists", "13d", "13g"],
        "score": 10,
        "risk": 7,
        "durability": "binary / headline-sensitive",
    },
    {
        "type": "insider_ownership",
        "label": "Insider / ownership",
        "plain": "Ownership or insider-related news is context, not an intraday entry trigger.",
        "keywords": ["insider", "insiders", "bought", "sold", "share sale", "share sales", "share purchase", "share purchases", "co-founder", "co-founders", "ceo buys", "cfo buys", "13f"],
        "score": 7,
        "risk": 5,
        "durability": "supporting context only",
    },
    {
        "type": "regulatory_legal",
        "label": "Regulatory / legal",
        "plain": "Binary legal/regulatory headline risk is present; size smaller or avoid.",
        "keywords": ["fda", "regulatory", "lawsuit", "lawsuits", "sues", "sued", "probe", "probes", "probed", "probing", "investigation", "investigations", "investigate", "investigates", "investigated", "investigating", "antitrust", "doj", "ftc", "sec investigation", "sec investigations", "sec probe", "sec probes", "approval", "approvals", "rejects application", "rejected application"],
        "score": 6,
        "risk": 8,
        "durability": "binary risk",
    },
    {
        "type": "labor_supply_chain",
        "label": "Labor / supply chain",
        "plain": "Labor or supply-chain news can move price but often creates chop.",
        "keywords": ["strike", "strikes", "union", "unions", "labor", "layoff", "layoffs", "supply chain", "supply chains", "shortage", "shortages", "production halt", "production halts", "plant closure", "plant closures"],
        "score": 7,
        "risk": 6,
        "durability": "headline-sensitive",
    },
    {
        "type": "macro_sector",
        "label": "Macro / sector news",
        "plain": "The driver looks macro or sector-wide, so index/sector confirmation matters.",
        "keywords": ["fed", "rates", "inflation", "cpi", "jobs report", "tariff", "tariffs", "oil prices", "yields", "sector", "sectors", "stocks move"],
        "score": 7,
        "risk": 5,
        "durability": "market-dependent",
    },
]


# Headline keywords for classify_event_risk, listed with their explicit plural and inflected forms
# (see the CATALYST_RULES note above).
REGULATORY_EVENT_KEYWORDS = (
    "lawsuit", "lawsuits",
    "probe", "probes", "probed", "probing",
    "investigation", "investigations", "investigate", "investigates", "investigated", "investigating",
    "fda", "regulatory",
    "sec investigation", "sec investigations", "sec probe", "sec probes",
)
ANALYST_EVENT_KEYWORDS = (
    "downgrade", "downgrades", "downgraded",
    "upgrade", "upgrades", "upgraded",
    "price target", "price targets",
    "analyst", "analysts",
)


def keyword_matches(text: str, keyword: str) -> bool:
    """Case-insensitive whole-word/phrase match.

    `keyword` matches only when it sits between non-alphanumeric characters or string
    boundaries, so short keywords ("ai", "stake") don't fire on substrings inside longer
    words ("against", "Stakes"). Multi-word keywords and keywords containing punctuation
    are matched as a single unit; only the boundaries at either end of the whole keyword
    are checked.
    """
    if not keyword:
        return False
    pattern = r"(?<![A-Za-z0-9])" + re.escape(keyword) + r"(?![A-Za-z0-9])"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _keyword_hits(text: str, keywords: list[str]) -> list[str]:
    return [kw for kw in keywords if keyword_matches(text, kw)]


def classify_catalyst(ticker: str, news: list[dict[str, Any]]) -> dict[str, Any]:
    text = " ".join(str(n.get("title", "")) for n in news).lower()
    headlines = [str(n.get("title", "")) for n in news if n.get("title")]
    if not text:
        return {
            "type": "none",
            "label": "No obvious catalyst",
            "plain_english": "No clear headline driver found in the free news pass.",
            "score": 5,
            "risk": 2,
            "durability": "unknown",
            "confidence": "low",
            "matched_keywords": [],
            "secondary": [],
            "headlines": headlines,
        }

    matches: list[dict[str, Any]] = []
    for rule in CATALYST_RULES:
        hits = _keyword_hits(text, rule["keywords"])
        if hits:
            matches.append({**rule, "matched_keywords": hits})

    if not matches:
        return {
            "type": "general_news",
            "label": "General market/news interest",
            "plain_english": "There is attention, but the free headline scan did not find a specific catalyst bucket.",
            "score": 6,
            "risk": 3,
            "durability": "unclear",
            "confidence": "low",
            "matched_keywords": [],
            "secondary": [],
            "headlines": headlines,
        }

    # Prioritize high-specificity/durable catalysts; keep risk as max across all matched catalysts.
    primary = sorted(matches, key=lambda x: (-int(x["score"]), -len(x["matched_keywords"]), -int(x["risk"]), str(x["type"])))[0]
    secondary = [
        {
            "type": m["type"],
            "label": m["label"],
            "risk": m["risk"],
            "matched_keywords": m["matched_keywords"][:4],
        }
        for m in matches
        if m is not primary
    ][:4]
    confidence = "high" if len(primary["matched_keywords"]) >= 2 or len(matches) >= 2 else "medium"
    return {
        "type": primary["type"],
        "label": primary["label"],
        "plain_english": primary["plain"],
        "score": primary["score"],
        "risk": max(int(m["risk"]) for m in matches),
        "durability": primary["durability"],
        "confidence": confidence,
        "matched_keywords": primary["matched_keywords"][:6],
        "secondary": secondary,
        "headlines": headlines,
    }


def unavailable_catalyst() -> dict[str, Any]:
    """Return a schema-complete, fail-closed catalyst for a news-source outage."""
    return {
        "type": "unknown",
        "label": "News unavailable",
        "plain_english": "The news source could not be checked, so catalyst evidence is unavailable.",
        "score": 5,
        "risk": 2,
        "durability": "unknown",
        "confidence": "low",
        "matched_keywords": [],
        "secondary": [],
        "headlines": [],
        "source_status": "unavailable",
        "source_fetched_at": None,
    }


def classify_event_risk(
    ticker: str,
    catalyst: dict[str, Any],
    calendar: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    calendar = calendar or {}
    headlines = catalyst.get("headlines", []) or []
    text = " ".join(headlines).lower()
    now = now or datetime.now(ZoneInfo("America/New_York"))
    now_et = now.astimezone(ZoneInfo("America/New_York")) if now.tzinfo is not None else now
    today = now_et.date()
    earnings_dates = calendar.get("earnings_dates") or []
    earnings_events = calendar.get("earnings_events") or []
    nearest_earnings = None
    days_to_earnings = None
    for ds in earnings_dates:
        try:
            d = datetime.fromisoformat(ds).date()
        except ValueError:
            continue
        delta = (d - today).days
        if nearest_earnings is None or abs(delta) < abs(days_to_earnings):
            nearest_earnings = ds
            days_to_earnings = delta

    event_type = "none"
    severity = "low"
    score_delta = 0
    trap_delta = 0
    swing_allowed = True
    day_allowed = True
    label = "No known near-term event"
    read = "No earnings/calendar red flag found from the current free data pass."

    if days_to_earnings is not None:
        # A same-day pre-market report has already printed once the open passes; treat it
        # as a post-report reaction (the recent-earnings branch below) instead of upcoming.
        # After-hours and timing-not-supplied reports dated today stay upcoming.
        nearest_timing = next(
            (event.get("timing") for event in earnings_events if str(event.get("date")) == str(nearest_earnings)),
            None,
        )
        already_reported_today = (
            days_to_earnings == 0
            and nearest_timing == "time-pre-market"
            and now_et.time() >= datetime_time(9, 30)
        )
        effective_days = -1 if already_reported_today else days_to_earnings
        if 0 <= effective_days <= 2:
            event_type = "earnings_upcoming"
            severity = "high"
            label = "Earnings within 48 hours"
            read = "Do not carry this as a normal swing unless you explicitly want earnings risk."
            score_delta = -4
            trap_delta = 8
            swing_allowed = False
        elif 3 <= effective_days <= 7:
            event_type = "earnings_upcoming"
            severity = "medium"
            label = f"Earnings in {effective_days} days"
            read = "Swing window is short; require extra confirmation and avoid oversized positions."
            score_delta = -2
            trap_delta = 4
        elif -3 <= effective_days < 0:
            event_type = "earnings_recent"
            severity = "medium"
            label = "Fresh earnings reaction"
            read = "Treat mainly as day-trade/news-reaction tape until the post-earnings range settles."
            score_delta = -1
            trap_delta = 3
    elif any(keyword_matches(text, w) for w in REGULATORY_EVENT_KEYWORDS):
        event_type = "regulatory_legal"
        severity = "high"
        label = "Regulatory/legal headline risk"
        read = "Binary headline risk is elevated; require cleaner confirmation and smaller size."
        score_delta = -3
        trap_delta = 7
        swing_allowed = False
    elif any(keyword_matches(text, w) for w in ANALYST_EVENT_KEYWORDS):
        event_type = "analyst"
        severity = "low"
        label = "Analyst/rating headline"
        read = "Usually tradable if price confirms; do not treat it as durable by itself."
        score_delta = 0
        trap_delta = 1

    return {
        "type": event_type,
        "severity": severity,
        "label": label,
        "read": read,
        "nearest_earnings": nearest_earnings,
        "days_to_earnings": days_to_earnings,
        "ex_dividend_date": calendar.get("ex_dividend_date"),
        "swing_allowed": swing_allowed,
        "day_allowed": day_allowed,
        "score_delta": score_delta,
        "trap_delta": trap_delta,
        "source": "Yahoo calendarEvents + headline heuristic" if calendar else "headline heuristic / no calendar response",
    }


def clamp(v: float, lo: int = 0, hi: int = 20) -> int:
    return max(lo, min(hi, int(round(v))))


def classify_pattern(c: dict[str, Any]) -> dict[str, Any]:
    price = c["price"]
    day = c["day_change_pct"]
    rel = volume_ratio_for(c) or 0
    near_hi20 = price >= c["hi20"] * 0.985
    extended = price > c["sma20"] * 1.08 or (day > 5 and rel > 1.8)
    reclaim = c["prev_close"] < c["sma20"] and price > c["sma20"]
    failed_spike = day < 0 and rel > 1.4 and c["high_today"] > c["prev_close"] * 1.02
    weak = price < c["sma20"] and day < 0
    gap_hold = day > 2.0 and rel > 1.4 and price > c["sma10"]

    if failed_spike or (weak and rel > 1.2):
        setup = "Failed spike / weak tape"
        rec = "no" if failed_spike else "wait"
        candidate_type = "trap"
        lists = ["avoid"]
        trap = 35 if failed_spike else 24
        reason = "Tempting activity, but the structure is weak and the move lacks a clean risk line."
    elif extended:
        setup = "Extended momentum"
        rec = "wait"
        candidate_type = "day"
        lists = ["day"]
        trap = 22
        reason = "Strong attention, but it is already extended. Better to wait for a controlled pullback than chase new highs."
    elif near_hi20 and day > 0.5 and rel > 1.1:
        setup = "Breakout / high-tight setup"
        rec = "buy"
        candidate_type = "day"
        lists = ["day", "swing"]
        trap = 12
        reason = "Clean momentum near recent highs with above-normal interest."
    elif reclaim or gap_hold:
        setup = "Reclaim / gap-and-hold"
        rec = "wait"
        candidate_type = "day"
        lists = ["day", "swing"] if c["above_50d"] else ["day"]
        trap = 16
        reason = "Useful setup if it confirms instead of fading back under support."
    elif c["above_20d"] and c["above_50d"] and rel > 0.9:
        setup = "Swing trend watch"
        rec = "wait"
        candidate_type = "swing"
        lists = ["swing"]
        trap = 14
        reason = "Trend is intact, but it still needs a clean trigger before action."
    else:
        setup = "No clean setup yet"
        rec = "wait"
        candidate_type = "trap" if rel > 1.5 else "swing"
        lists = ["avoid"] if candidate_type == "trap" else ["swing"]
        trap = 24 if candidate_type == "trap" else 18
        reason = "Not enough structure for a confident entry yet."
    return {"setup": setup, "rec": rec, "candidate_type": candidate_type, "lists": lists, "trap": trap, "reason": reason}


def calculate_risk_reward(c: dict[str, Any], rec: str, setup: str, intraday: dict[str, Any]) -> dict[str, Any]:
    """Prototype support/resistance and R-multiple map.

    Uses daily bars plus intraday VWAP/opening range. This is still not execution-grade,
    but it is better than generic percentage targets because it rejects setups with no
    room before resistance or unclear support.
    """
    price = float(c["price"])
    atr = float(c.get("atr14") or max(price * 0.025, 0.05))
    setup_l = setup.lower()
    vwap = float(intraday.get("vwap", price) if str(intraday.get("vwap", "-")).replace(".", "", 1).isdigit() else price)
    or_high = float(intraday.get("opening_range_high", price) if str(intraday.get("opening_range_high", "-")).replace(".", "", 1).isdigit() else price)
    or_low = float(intraday.get("opening_range_low", price) if str(intraday.get("opening_range_low", "-")).replace(".", "", 1).isdigit() else price)

    support_candidates = [c["lo10"], c["lo20"], c["sma20"], vwap, or_low, price - atr]
    support_candidates = [x for x in support_candidates if isinstance(x, (int, float)) and x < price]
    nearest_support = max(support_candidates) if support_candidates else price - atr

    resistance_candidates = [c["hi10"], c["hi20"], c["hi60"], or_high]
    resistance_candidates = [x for x in resistance_candidates if isinstance(x, (int, float)) and x > price]
    nearest_resistance = min(resistance_candidates) if resistance_candidates else None

    if "extended" in setup_l:
        entry = min(price * 0.995, max(nearest_support, price - 0.7 * atr))
    elif rec == "buy":
        breakout_level = nearest_resistance if nearest_resistance is not None and nearest_resistance < price * 1.015 else price * 1.006
        entry = max(price * 1.006, or_high, breakout_level)
    elif rec == "no":
        entry = None
    elif "reclaim" in setup_l or "gap" in setup_l:
        entry = max(price * 1.006, c["sma20"], or_high)
    else:
        entry = max(price * 1.006, vwap, or_high)

    if entry is None:
        stop = None
        target1 = None
        target2 = None
        r1 = 0.0
        quality = "No clean R/R"
    else:
        stop = min(nearest_support, entry - 0.65 * atr)
        if stop >= entry:
            stop = entry - 0.75 * atr
        risk = max(entry - stop, 0.01)
        observed_targets = sorted(set(x for x in resistance_candidates if x > entry))
        target1 = observed_targets[0] if observed_targets else None
        modeled_2r = entry + 2.0 * risk
        target2 = modeled_2r if target1 is not None and modeled_2r > target1 else None
        r1 = (target1 - entry) / risk if target1 is not None else 0.0
        if target1 is None:
            quality = "No observed resistance target; wait"
        elif r1 >= 1.8:
            quality = "Good R/R"
        elif r1 >= 1.15:
            quality = "Acceptable R/R"
        else:
            quality = "Poor R/R; wait"

    risk_delta = 2 if r1 >= 1.8 else 0 if r1 >= 1.15 else -4
    trap_delta = 0 if r1 >= 1.15 else 6
    return {
        "nearest_support": fmt_price(nearest_support),
        "nearest_resistance": fmt_price(nearest_resistance),
        "atr14": fmt_price(atr),
        "entry": fmt_price(entry),
        "stop": fmt_price(stop),
        "target1": fmt_price(target1) if target1 is not None else None,
        "target2": fmt_price(target2) if target2 is not None else None,
        "target1_source": "observed_resistance" if target1 is not None else None,
        "target2_source": "modeled_2r" if target2 is not None else None,
        "target_model_version": TARGET_MODEL_VERSION,
        "observed_resistance_levels": [fmt_price(x) for x in sorted(set(resistance_candidates))],
        "r_to_target1": round(r1, 2),
        "quality": quality,
        "risk_delta": risk_delta,
        "trap_delta": trap_delta,
        "read": f"Support near {fmt_price(nearest_support)}; next observed target {fmt_price(target1) if target1 is not None else 'not available'}; first-target R ≈ {r1:.1f}R.",
    }


def build_seed_candidate(c: dict[str, Any], catalyst: dict[str, Any] | None = None, intraday: dict[str, Any] | None = None, event_risk: dict[str, Any] | None = None, news: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    t = c["ticker"]
    catalyst = catalyst or {"type": "unknown", "label": "Needs catalyst/news classification", "plain_english": "No catalyst scan was available.", "score": 6, "risk": 2, "durability": "unknown", "confidence": "low", "matched_keywords": [], "secondary": [], "headlines": []}
    intraday = intraday or {"status": "unavailable", "label": "Intraday unavailable", "read": "No 5-minute intraday data available yet.", "timing_delta": -1, "trap_delta": 2}
    event_risk = event_risk or {"type": "unknown", "severity": "unknown", "label": "Event risk not checked", "read": "No calendar/event scan was available.", "swing_allowed": True, "day_allowed": True, "score_delta": 0, "trap_delta": 2}
    raw_source_health = c.get("source_health")
    source_health: dict[str, Any] = raw_source_health if isinstance(raw_source_health, dict) else {}
    if source_health.get("history_limited"):
        bar_count = source_health.get("bar_count")
        required_bar_count = source_health.get("required_bar_count")
        coverage = f"{bar_count} verified daily bars available; {required_bar_count} required for technical analysis"
        raw_intraday_health = intraday.get("source_health")
        intraday_health: dict[str, Any] = raw_intraday_health if isinstance(raw_intraday_health, dict) else {"status": "unavailable", "provider": "Yahoo chart endpoint"}
        raw_corporate_action_health = c.get("corporate_action_health")
        corporate_action_health: dict[str, Any] = raw_corporate_action_health if isinstance(raw_corporate_action_health, dict) else {"status": "unavailable", "provider": "Yahoo chart events"}
        return {
            "ticker": t,
            "company": COMPANY.get(t) or c.get("company_name") or t,
            "sector": SECTOR_MAP.get(t, "market"),
            "price": fmt_price(c["price"]),
            "day": fmt_pct(c["day_change_pct"]),
            "rel": fmt_rel(c.get("rel_volume")),
            "rel_volume_pace": c.get("rel_volume_pace"),
            "setup": "Limited history — newly listed",
            "candidate_type": "limited_history",
            "lists": [],
            "ranks": {},
            "recLine_seed": "Wait for sufficient verified history",
            "recClass_seed": "wait",
            "recText_seed": f"Research only: {coverage}. Quote, news, and intraday context are available, but no technical trade plan is computed.",
            "catalyst": catalyst.get("label", "Needs catalyst/news classification"),
            "catalyst_detail": catalyst,
            "why_seed": f"Newly listed Team Idea with limited history. {coverage}. Catalyst: {catalyst.get('label', 'not classified')}. Intraday: {intraday.get('label', 'not checked')}.",
            "main_trap": "Do not infer moving averages, support, resistance, or targets from an incomplete history window.",
            "chart": {
                "primary": "Limited history — no technical setup classified",
                "signal": intraday.get("read", "Intraday context is available for observation only."),
                "entry": "N/A",
                "stop": "N/A",
                "rr": "Not computed — insufficient daily history",
                "timeframe": "Research only; not a day/swing trade candidate",
            },
            "trend": [["Today", fmt_pct(c["day_change_pct"]), fmt_rel(c.get("rel_volume"))]],
            "pattern": {
                "read": f"Technical pattern classification is unavailable because {coverage}.",
                "sample": f"{bar_count} verified sessions",
                "follow": f"Re-evaluate after {required_bar_count} verified sessions",
                "best": intraday.get("label", "Observe intraday behavior"),
                "caution": "No daily support, resistance, moving-average, ATR, or target inference is valid yet.",
            },
            "plan": {
                "Buy trigger": "None — insufficient verified history",
                "Do not buy": f"Until at least {required_bar_count} verified daily bars are available and the full integrity gate passes",
                "Stop": "N/A",
                "Target 1": "Not defined",
                "Target 2": "Not defined",
                "Sell/trim": "No trade plan",
                "Invalidation": "Not applicable — research-only candidate",
                "Risk/reward": "Not computed — insufficient daily history",
                "Support/resistance": "Not computed — insufficient daily history",
                "Event risk": f"{event_risk.get('label', 'Not checked')} — {event_risk.get('read', '')}",
            },
            "friends": [],
            "score_inputs": {
                "trend": 0,
                "volume": 0,
                "catalyst": 0,
                "technical": 0,
                "risk_reward": 0,
                "timing": 0,
                "market_fit": 0,
                "smart_context": 0,
                "trap_risk": 0,
            },
            "news": news or [],
            "intraday": intraday,
            "risk_reward": {
                "entry": None,
                "stop": None,
                "target1": None,
                "target2": None,
                "r_to_target1": 0.0,
                "quality": "Not computed — insufficient daily history",
            },
            "event_risk": event_risk,
            "source_health": {
                "daily": dict(source_health),
                "intraday": dict(intraday_health),
                "final_price": {"status": "unavailable", "provider": "Yahoo chart endpoint"},
                "news": {
                    "status": catalyst.get("source_status", "unavailable"),
                    "provider": "Yahoo search endpoint",
                    "fetched_at": catalyst.get("source_fetched_at"),
                },
                "event_calendar": {
                    "status": event_risk.get("source_status", "unavailable"),
                    "provider": event_risk.get("source_provider", "Nasdaq public earnings calendar"),
                    "fetched_at": event_risk.get("source_fetched_at"),
                    "requested_dates": list(event_risk.get("source_requested_dates") or []),
                    "successful_dates": list(event_risk.get("source_successful_dates") or []),
                    "failed_dates": list(event_risk.get("source_failed_dates") or []),
                },
                "corporate_actions": dict(corporate_action_health),
            },
        }
    pattern = classify_pattern(c)
    price = c["price"]
    rec = pattern["rec"]
    if rec == "buy" and intraday.get("status") not in {"confirmed", "constructive"}:
        rec = "wait"
    if rec == "buy" and not event_risk.get("day_allowed", True):
        rec = "wait"
    if not event_risk.get("swing_allowed", True) and "swing" in pattern["lists"]:
        pattern["lists"] = [x for x in pattern["lists"] if x != "swing"] or ["day"]
    risk_reward = calculate_risk_reward(c, rec, pattern["setup"], intraday)
    if risk_reward.get("r_to_target1", 0) < 1.0 and rec in {"buy", "wait"}:
        rec = "wait"
    if rec == "buy":
        line = f"Buy above {risk_reward['entry']}"
    elif rec == "trim":
        line = f"Hold; trim near {price * 1.025:.2f}"
    elif rec == "no":
        line = "No trade until base forms"
    else:
        word = "reclaim" if "reclaim" in pattern["setup"].lower() else "hold"
        line = "Wait for better R/R" if risk_reward.get("r_to_target1", 0) < 1.0 else f"Wait for {risk_reward['entry']} {word}"
    trend_score = clamp(10 + (4 if c["above_20d"] else -3) + (3 if c["above_50d"] else -2) + ((c.get("change_5d_pct") or 0) / 2))
    volume_score = volume_score_for(c)
    technical_score = {
        "Breakout / high-tight setup": 17,
        "Reclaim / gap-and-hold": 14,
        "Swing trend watch": 13,
        "Extended momentum": 9,
        "No clean setup yet": 8,
        "Failed spike / weak tape": 5,
    }.get(pattern["setup"], 8)
    risk_reward_score = clamp((13 if rec in ["buy", "wait"] else 9 if rec == "trim" else 6) + int(risk_reward.get("risk_delta", 0)))
    timing_score = clamp((7 if rec == "buy" else 5 if rec == "wait" else 3) + int(intraday.get("timing_delta", 0)), 0, 10)
    catalyst_score = clamp(int(catalyst.get("score", 6)) + int(event_risk.get("score_delta", 0)))
    trap_risk = min(40, int(pattern["trap"]) + int(catalyst.get("risk", 0)) + int(intraday.get("trap_delta", 0)) + int(risk_reward.get("trap_delta", 0)) + int(event_risk.get("trap_delta", 0)))
    # The event score_delta/trap_delta above are already folded into catalyst_score/trap_risk.
    # Flag it so the generator's live-price event step (refresh_trade_levels_from_price) does
    # not add them again.
    event_risk["score_adjustments_applied"] = True
    return {
        "ticker": t,
        "company": COMPANY.get(t) or c.get("company_name") or t,
        "sector": SECTOR_MAP.get(t, "market"),
        "price": fmt_price(price),
        "day": fmt_pct(c["day_change_pct"]),
        "rel": fmt_rel(c.get("rel_volume")),
        "rel_volume_pace": c.get("rel_volume_pace"),
        "setup": pattern["setup"],
        "candidate_type": pattern["candidate_type"],
        "lists": pattern["lists"],
        "ranks": {},
        "recLine_seed": line,
        "recClass_seed": rec,
        "recText_seed": f"Best effort: {line.lower()}. Intraday read: {intraday.get('label', 'needs confirmation')}. Event risk: {event_risk.get('label', 'not checked')}. Use defined risk; do not chase if it extends.",
        "catalyst": catalyst.get("label", "Needs catalyst/news classification"),
        "catalyst_detail": catalyst,
        "why_seed": f"{pattern['reason']} Catalyst read: {catalyst.get('label', 'no catalyst classified')} — {catalyst.get('plain_english', 'no plain-English catalyst read')} Event risk: {event_risk.get('label', 'not checked')}. Intraday: {intraday.get('label', 'not checked')}. {risk_reward.get('read', '')}",
        "main_trap": "Do not chase without confirmation and a clean stop.",
        "chart": {
            "primary": pattern["setup"],
            "signal": intraday.get("read", "Generated from daily price/volume structure; intraday VWAP still needed."),
            "entry": risk_reward["entry"] if rec != "no" else "N/A",
            "stop": risk_reward["stop"] if rec != "no" else "N/A",
            "rr": f"{risk_reward['r_to_target1']}R to T1 · {risk_reward['quality']}",
            "timeframe": "Day-trade only around event risk" if not event_risk.get("swing_allowed", True) else "Day/swing candidate; scanner-generated",
        },
        "trend": [["D-5", fmt_pct(c.get("change_5d_pct")), "-"], ["D-1", "-", "-"], ["Today", fmt_pct(c["day_change_pct"]), fmt_rel(c.get("rel_volume"))]],
        "pattern": {
            "read": f"{pattern['setup']} detected from daily trend, range, volume, and catalyst context. Catalyst: {catalyst.get('label', 'unclassified')} ({catalyst.get('confidence', 'low')} confidence).",
            "sample": "scanner v1 rule",
            "follow": "Needs backtest",
            "best": intraday.get("label", "Wait for intraday confirmation"),
            "caution": f"VWAP {intraday.get('vwap', '-')}; opening range {intraday.get('opening_range_low', '-')}-{intraday.get('opening_range_high', '-')}.",
        },
        "plan": {
            "Buy trigger": line if rec != "no" else "None today",
            "Do not buy": f"If it is below VWAP/opening range or market/sector is weak. Intraday: {intraday.get('label', 'unavailable')}",
            "Stop": risk_reward["stop"] if rec != "no" else "N/A",
            "Target 1": risk_reward["target1"] if rec != "no" and risk_reward["target1"] else "Not defined",
            "Target 2": f"{risk_reward['target2']} (modeled 2R)" if rec != "no" and risk_reward["target2"] else "Not defined",
            "Sell/trim": "Trim at observed T1; stop rest at entry if momentum fades" if rec != "no" and risk_reward["target1"] else "No fresh trade until observed resistance provides enough room",
            "Invalidation": f"Loses {risk_reward['stop']} or market/sector rolls over" if rec != "no" else "Chasing first bounce without a base",
            "Risk/reward": f"{risk_reward['r_to_target1']}R to first target — {risk_reward['quality']}",
            "Support/resistance": f"Support {risk_reward['nearest_support']} · Resistance {risk_reward['nearest_resistance']} · ATR {risk_reward['atr14']}",
            "Event risk": f"{event_risk.get('label', 'Not checked')} — {event_risk.get('read', '')}",
        },
        "friends": [],
        "score_inputs": {
            "trend": trend_score,
            "volume": volume_score,
            "catalyst": catalyst_score,
            "technical": technical_score,
            "risk_reward": risk_reward_score,
            "timing": timing_score,
            "market_fit": 5,
            "smart_context": 1,
            "trap_risk": trap_risk,
        },
        "news": news or [],
        "intraday": intraday,
        "risk_reward": risk_reward,
        "risk_reward_input": {
            key: c.get(key)
            for key in ["price", "atr14", "lo10", "lo20", "sma20", "hi10", "hi20", "hi60"]
        },
        "event_risk": event_risk,
        "source_health": {
            "daily": dict(c.get("source_health") or {"status": "unavailable", "provider": "Yahoo chart endpoint"}),
            "intraday": dict(intraday.get("source_health") or {"status": "unavailable", "provider": "Yahoo chart endpoint"}),
            "final_price": {"status": "unavailable", "provider": "Yahoo chart endpoint"},
            "news": {
                "status": catalyst.get("source_status", "unavailable"),
                "provider": "Yahoo search endpoint",
                "fetched_at": catalyst.get("source_fetched_at"),
            },
            "event_calendar": {
                "status": event_risk.get("source_status", "unavailable"),
                "provider": event_risk.get("source_provider", "Nasdaq public earnings calendar"),
                "fetched_at": event_risk.get("source_fetched_at"),
                "requested_dates": list(event_risk.get("source_requested_dates") or []),
                "successful_dates": list(event_risk.get("source_successful_dates") or []),
                "failed_dates": list(event_risk.get("source_failed_dates") or []),
            },
            "corporate_actions": dict(c.get("corporate_action_health") or {"status": "unavailable", "provider": "Yahoo chart events"}),
        },
    }


def build_smart_context(ticker: str) -> dict[str, Any]:
    return {
        "insider": ["Needs Form 4 scan", "No insider module connected yet"],
        "congress": ["Needs disclosure scan", "Congress data is delayed/context only"],
        "whale": ["Needs 13F/13D scan", "Institutional data not connected yet"],
        "options": ["Needs options-flow feed", "No sweep/premium feed connected yet"],
        "read": "Scanner-selected candidate. Smart-money context is not connected yet; price/sector confirmation remains primary.",
        "strength": "Needs data",
    }


def event_risk_for(ticker: str, catalyst: dict[str, Any], calendar: dict[str, Any], earnings_calendar: dict[str, Any]) -> dict[str, Any]:
    """Event risk for one ticker, stamped with the earnings calendar it was read from."""
    event_risk = classify_event_risk(ticker, catalyst, calendar)
    event_risk["source_status"] = earnings_calendar.get("status", "unavailable")
    event_risk["source_provider"] = earnings_calendar.get("provider", "Nasdaq public earnings calendar")
    event_risk["source_fetched_at"] = earnings_calendar.get("fetched_at")
    event_risk["source_requested_dates"] = earnings_calendar.get("requested_dates", [])
    event_risk["source_successful_dates"] = earnings_calendar.get("successful_dates", [])
    event_risk["source_failed_dates"] = earnings_calendar.get("failed_dates", [])
    return event_risk


def unavailable_intraday() -> dict[str, Any]:
    return {"status": "unavailable", "label": "Intraday unavailable", "read": "No 5-minute intraday data available yet.", "timing_delta": -1, "trap_delta": 2, "source_health": {"status": "unavailable", "provider": "Yahoo chart endpoint"}}


def analyze_watch(
    ticker: str,
    earnings_calendar: dict[str, Any],
    split_calendar: dict[str, Any],
    verification_today: date,
    errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """One Watch name through the discovery and verification steps, with no reliability trace.

    Watch names skip the prefilter (like Core) but must pass the Nasdaq check; any failure raises and the
    name is left out of the run. A news or intraday outage keeps the name (fail-closed defaults, as in the
    discovery loop) and is noted in `errors` as "TICKER:news" / "TICKER:intraday".
    """
    notes = errors if errors is not None else {}
    chart = fetch_chart(ticker)
    news: list[dict[str, Any]] = []
    try:
        news = fetch_news(ticker)
        catalyst = classify_catalyst(ticker, [item for item in news if item.get("relevance") != "broad"])
        catalyst["source_status"] = "available"
        catalyst["source_fetched_at"] = datetime.now(timezone.utc).isoformat()
    except Exception as news_exc:  # noqa: BLE001 - same fail-closed catalyst as the discovery loop.
        catalyst = unavailable_catalyst()
        notes[f"{ticker}:news"] = str(news_exc)
    event_risk = event_risk_for(ticker, catalyst, ticker_calendar(earnings_calendar, ticker), earnings_calendar)
    try:
        intraday = fetch_intraday(ticker)
    except Exception as intraday_exc:  # noqa: BLE001
        intraday = unavailable_intraday()
        notes[f"{ticker}:intraday"] = str(intraday_exc)
    history = fetch_daily_history(
        ticker,
        verification_today - timedelta(days=120),
        verification_today,
        asset_class=nasdaq_asset_class(chart),
    )
    verified = reconcile_verified_daily(chart, history, split_calendar)
    return build_seed_candidate(verified, catalyst, intraday, event_risk, news)


def earnings_window_bounds(today: date) -> tuple[date, date]:
    """Earnings calendar request window: 3 days back (to catch recent reports) through 14 ahead."""
    return today - timedelta(days=3), today + timedelta(days=14)


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan a starter universe into Signal Desk seed candidates")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT)
    parser.add_argument("--limit", type=int, help="Total Core + On Deck target; defaults to the roster configuration")
    parser.add_argument("--universe", nargs="*", default=STARTER_UNIVERSE)
    parser.add_argument("--team-ideas", type=Path, default=DEFAULT_TEAM_IDEAS)
    parser.add_argument("--roster", type=Path, default=DEFAULT_DESK_ROSTER)
    parser.add_argument("--reliability-ledger", type=Path, default=DEFAULT_RELIABILITY_LEDGER)
    parser.add_argument("--reliability-latest", type=Path, default=DEFAULT_RELIABILITY_LATEST)
    args = parser.parse_args()

    roster = load_desk_roster(args.roster)
    core_tickers = roster["core"]
    total_limit = args.limit if args.limit is not None else len(core_tickers) + roster["on_deck_limit"]
    if total_limit < len(core_tickers):
        parser.error(f"--limit must be at least the {len(core_tickers)} configured Core tickers")
    on_deck_limit = total_limit - len(core_tickers)
    team_ideas = load_team_ideas(args.team_ideas)
    starter_tickers: list[str] = []
    for raw_ticker in args.universe:
        ticker = str(raw_ticker).strip().upper()
        if not TEAM_IDEA_TICKER.fullmatch(ticker):
            parser.error(f"--universe contains invalid ticker: {raw_ticker}")
        if ticker not in starter_tickers:
            starter_tickers.append(ticker)
    scan_universe = list(dict.fromkeys([*starter_tickers, *core_tickers, *team_ideas.keys()]))
    reliability_traces = new_reliability_traces(scan_universe, core_tickers, list(team_ideas))
    results: dict[str, Any] = {}
    news_results: dict[str, Any] = {}
    intraday_results: dict[str, Any] = {}
    calendar_results: dict[str, Any] = {}
    calendar_errors: dict[str, str] = {}
    errors: dict[str, str] = {}
    today_new_york = datetime.now(ZoneInfo("America/New_York")).date()
    earnings_window_start, earnings_window_end = earnings_window_bounds(today_new_york)
    try:
        earnings_calendar = fetch_earnings_window(earnings_window_start, earnings_window_end)
    except Exception as calendar_exc:  # noqa: BLE001 - source failure must fail closed per candidate.
        earnings_calendar = {
            "status": "unavailable",
            "provider": "Nasdaq public earnings calendar",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "events_by_ticker": {},
        }
        calendar_errors["earnings_window"] = str(calendar_exc)
    calendar_errors.update(earnings_calendar.get("errors") or {})
    try:
        split_calendar = fetch_split_window(today_new_york - timedelta(days=14), today_new_york)
    except Exception as split_calendar_exc:  # noqa: BLE001 - unavailable coverage must block action readiness, not roster publication.
        split_calendar = {
            "status": "unavailable",
            "provider": "Nasdaq public splits calendar",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "window_start": (today_new_york - timedelta(days=14)).isoformat(),
            "window_end": today_new_york.isoformat(),
            "events_by_ticker": {},
        }
        calendar_errors["splits_window"] = str(split_calendar_exc)
    seeds = []
    for ticker in scan_universe:
        if ticker.startswith("^"):
            continue
        idea = team_ideas.get(ticker)
        reliability_trace = reliability_traces[ticker]
        try:
            c = fetch_chart(ticker)
            results[ticker] = c
            record_reliability_source(reliability_trace, c)
            news = []
            try:
                news = fetch_news(ticker)
                news_results[ticker] = news
                catalyst = classify_catalyst(ticker, [item for item in news if item.get("relevance") != "broad"])
                catalyst["source_status"] = "available"
                catalyst["source_fetched_at"] = datetime.now(timezone.utc).isoformat()
            except Exception as news_exc:  # noqa: BLE001
                catalyst = unavailable_catalyst()
                errors[f"{ticker}:news"] = str(news_exc)
            calendar = ticker_calendar(earnings_calendar, ticker)
            calendar_results[ticker] = calendar
            event_risk = event_risk_for(ticker, catalyst, calendar, earnings_calendar)
            try:
                intraday = fetch_intraday(ticker)
                intraday_results[ticker] = intraday
            except Exception as intraday_exc:  # noqa: BLE001
                intraday = unavailable_intraday()
                errors[f"{ticker}:intraday"] = str(intraday_exc)
            # Keep broad liquid candidates that are moving, trading above avg volume, or structurally interesting.
            # Team Ideas are protected requests: analyze them even when they miss the broad discovery filter.
            if ticker in {"SPY", "QQQ", "IWM", "SOXX", "XLK", "XLF", "XLE", "XBI"} and not idea and ticker not in core_tickers:
                reliability_trace["context_excluded"] = True
                reliability_trace["discovery_pipeline_completed"] = True
                continue
            qualifies = abs(c["day_change_pct"]) >= 0.7 or (volume_ratio_for(c) or 0) >= 1.1 or c["above_20d"]
            reliability_trace["prefilter_qualified"] = bool(qualifies)
            if qualifies or idea or ticker in core_tickers:
                seed = build_seed_candidate(c, catalyst, intraday, event_risk, news)
                seed = attach_team_idea(seed, idea) if idea else seed
                if qualifies:
                    reliability_trace["prefilter_score"] = scanner_rank_score(seed)
                seeds.append(seed)
            reliability_trace["discovery_pipeline_completed"] = True
        except Exception as exc:  # noqa: BLE001
            errors[ticker] = str(exc)
            reliability_trace["source_error_code"] = "discovery_pipeline_failed" if reliability_trace["source_fetched"] else "chart_fetch_failed"
            reliability_trace["context_excluded"] = False
            reliability_trace["prefilter_qualified"] = None
            reliability_trace["prefilter_score"] = None
        time.sleep(0.08)

    # Broad discovery stays cheap. Verify a wider shortlist with the independent
    # completed-session source, rebuild its technicals, then choose final On Deck.
    preliminary_limit = max(15, on_deck_limit * 3)
    all_prefilter_seeds = list(seeds)
    preliminary, _omitted_from_verification = verification_shortlist(
        all_prefilter_seeds,
        core_tickers,
        preliminary_limit,
        budget=verification_budget(core_tickers, team_ideas, on_deck_limit),
    )
    shortlisted_tickers = {seed["ticker"] for seed in preliminary}
    for seed in all_prefilter_seeds:
        trace = reliability_traces[seed["ticker"]]
        if seed["ticker"] in shortlisted_tickers:
            trace["verification_shortlisted"] = True
        else:
            trace["verification_omitted"] = True
    verification_omitted = sorted(seed["ticker"] for seed in all_prefilter_seeds if seed["ticker"] not in shortlisted_tickers)
    verified_seeds: list[dict[str, Any]] = []
    verification_today = datetime.now(ZoneInfo("America/New_York")).date()
    for seed in preliminary:
        ticker = seed["ticker"].upper()
        yahoo_candidate = results.get(ticker)
        if not yahoo_candidate:
            errors[ticker] = "Yahoo discovery candidate missing before verification"
            continue
        verified_history: dict[str, Any] = {}
        try:
            verified_history = fetch_daily_history(
                ticker,
                verification_today - timedelta(days=120),
                verification_today,
                asset_class=nasdaq_asset_class(yahoo_candidate),
            )
            record_reliability_verification(reliability_traces[ticker], verified_history)
            verified_candidate = reconcile_verified_daily(yahoo_candidate, verified_history, split_calendar)
            results[ticker] = verified_candidate
            rebuilt = build_seed_candidate(
                verified_candidate,
                seed.get("catalyst_detail"),
                seed.get("intraday"),
                seed.get("event_risk"),
                seed.get("news"),
            )
            if seed.get("team_idea"):
                rebuilt = attach_team_idea(rebuilt, seed["team_idea"])
            trace = reliability_traces[ticker]
            verification_score = scanner_rank_score(rebuilt)
            record_reliability_verification(trace, verified_history, verified_candidate)
            trace["verification_passed"] = True
            trace["verification_coverage"] = "full"
            trace["verification_score"] = verification_score
            verified_seeds.append(rebuilt)
        except Exception as verification_exc:  # noqa: BLE001 - failed verification removes the candidate.
            if seed.get("team_idea") and str(verification_exc) == f"verified daily history needs at least {VERIFIED_DAILY_MIN_BARS} bars":
                try:
                    limited_candidate = reconcile_limited_history_team_idea(yahoo_candidate, verified_history, split_calendar)
                    rebuilt = build_seed_candidate(
                        limited_candidate,
                        seed.get("catalyst_detail"),
                        seed.get("intraday"),
                        seed.get("event_risk"),
                        seed.get("news"),
                    )
                    rebuilt = attach_team_idea(rebuilt, seed["team_idea"])
                    trace = reliability_traces[ticker]
                    record_reliability_verification(trace, verified_history, limited_candidate)
                    trace["verification_source_health"]["status"] = "history_limited"
                    trace["verification_passed"] = True
                    trace["verification_coverage"] = "limited"
                    trace["verification_score"] = None
                    verified_seeds.append(rebuilt)
                except Exception as limited_exc:  # noqa: BLE001 - invalid limited data still fails closed.
                    errors[ticker] = str(limited_exc)
                    reliability_traces[ticker]["verification_passed"] = False
                    reliability_traces[ticker]["verification_error_code"] = categorize_verification_error(limited_exc)
            else:
                errors[ticker] = str(verification_exc)
                reliability_traces[ticker]["verification_passed"] = False
                reliability_traces[ticker]["verification_error_code"] = categorize_verification_error(verification_exc)
        time.sleep(0.08)

    # Keep every verified configured Core name, fill only the verified On Deck lane,
    # then append verified Team Ideas.
    seeds, requested = select_candidates(verified_seeds, core_tickers, on_deck_limit)
    for seed in seeds:
        reliability_traces[seed["ticker"]]["selected_lane"] = seed.get("desk_lane")
    selected_tickers = {seed["ticker"] for seed in seeds}

    # Watch names run after selection as their own lane. They never enter scan_universe or the reliability
    # traces (the locked ledger's lanes are core/on_deck/team_idea only), and a followed name is never Watch.
    watch_list = load_watch_list(DEFAULT_WATCH_LIST, datetime.now(timezone.utc))
    watch_errors: dict[str, str] = {}
    watch_seeds: list[dict[str, Any]] = []
    followed = {*core_tickers, *team_ideas, *selected_tickers}
    for stock in watch_list["stocks"]:
        ticker = stock["ticker"].upper()
        if ticker in followed or ticker in {s["ticker"] for s in watch_seeds}:
            continue
        try:
            seed = analyze_watch(ticker, earnings_calendar, split_calendar, verification_today, watch_errors)
        except Exception as exc:  # noqa: BLE001 - a Watch name that fails its checks is left out, never guessed
            watch_errors[ticker] = str(exc)
            time.sleep(0.08)
            continue
        seed["desk_lane"] = "watch"
        facts = stock.get("facts")
        seed["watch"] = {
            "arrived_session": stock.get("arrived_session"),
            "facts": facts if isinstance(facts, dict) else {},
            "as_of": stock.get("as_of"),
        }
        watch_seeds.append(seed)
        time.sleep(0.08)
    watch_tickers = [s["ticker"] for s in watch_seeds]
    seeds = [*seeds, *watch_seeds]
    feed = {
        "version": "scan-v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "market_regime": {
            "label": "Generated from scanner",
            "summary": "Candidate pool was produced from price/volume filters; final regime comes from generate_signals.py --live-regime.",
            "risk_level": "Unknown",
            "default_view": "core desk",
        },
        "candidates": seeds,
        "desk_roster": {
            "version": roster["version"],
            "core": core_tickers,
            "on_deck_limit": on_deck_limit,
            "analyzed_core": [ticker for ticker in core_tickers if ticker in selected_tickers],
            "missing_core": [ticker for ticker in core_tickers if ticker not in selected_tickers],
        },
        "smart_context": {s["ticker"]: build_smart_context(s["ticker"]) for s in seeds},
        "team_ideas": {
            "requested": list(team_ideas),
            "analyzed": [s["ticker"] for s in requested],
            "errors": {ticker: errors[ticker] for ticker in team_ideas if ticker in errors},
        },
        "watch": {
            "state": watch_list["state"],
            "session_date": watch_list["session_date"],
            "arrivals": [t for t in watch_list["arrivals"] if t in watch_tickers],
            "tickers": watch_tickers,
            "errors": watch_errors,
        },
    }
    reliability_run = build_decision_run(
        scan_generated_at=feed["generated_at"],
        captured_at=datetime.now(timezone.utc).isoformat(),
        scan_universe=scan_universe,
        starter_tickers=starter_tickers,
        core_tickers=core_tickers,
        team_idea_tickers=list(team_ideas),
        traces=reliability_traces,
        scanner_version=feed["version"],
        selection_model_version="selection-funnel-v1",
        verification_model_version="nasdaq-shortlist-v1",
    )
    reliability_appended = record_decision_run(args.reliability_ledger, args.reliability_latest, reliability_run)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(feed, indent=2) + "\n")
    args.snapshot.parent.mkdir(parents=True, exist_ok=True)
    args.snapshot.write_text(json.dumps({"generated_at": feed["generated_at"], "fetched": len(results), "errors": errors, "verification_omitted": verification_omitted, "calendar_errors": calendar_errors, "requested": list(team_ideas), "selected": [s["ticker"] for s in seeds], "reliability_run_id": reliability_run["run_id"], "reliability_terminal_counts": reliability_run["terminal_counts"], "news": news_results, "calendar": calendar_results, "split_calendar": split_calendar, "intraday": intraday_results, "results": results}, indent=2) + "\n")
    print(json.dumps({"ok": True, "fetched": len(results), "selected": len(seeds), "out": str(args.out), "tickers": [s["ticker"] for s in seeds], "watch": len(watch_seeds), "errors": len(errors), "verification_omitted": len(verification_omitted), "calendar_fallbacks": len(calendar_errors), "reliability_run_id": reliability_run["run_id"], "reliability_appended": reliability_appended, "reliability_decisions": reliability_run["requested_count"], "reliability_terminal_counts": reliability_run["terminal_counts"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
