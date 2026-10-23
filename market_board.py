"""The Market page's board (design docs/plans/2026-09-28-market-page-design.md §3). Pure apart from the injected
fetch. Never touches market_regime or scoring; a fund that can't be read is `unavailable`, never filled in."""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

BOARD_FUNDS = [
    ("SPY", "S&P 500", "index", "spy"), ("QQQ", "Nasdaq 100", "index", "qqq"),
    ("IWM", "Small caps", "index", "iwm"), ("^VIX", "Volatility", "index", "vix"),
    ("XLK", "Technology", "sector", "technology"), ("XLF", "Financials", "sector", "financials"),
    ("XLE", "Energy", "sector", "energy"), ("XLV", "Health care", "sector", "health_care"),
    ("XLI", "Industrials", "sector", "industrials"), ("XLY", "Consumer discretionary", "sector", "consumer_discretionary"),
    ("XLP", "Consumer staples", "sector", "consumer_staples"), ("XLU", "Utilities", "sector", "utilities"),
    ("XLB", "Materials", "sector", "materials"), ("XLRE", "Real estate", "sector", "real_estate"),
    ("XLC", "Communication", "sector", "communication"),
    ("SOXX", "Chips", "theme", "chips"), ("IGV", "Software", "theme", "software"),
    ("XBI", "Biotech", "theme", "biotech"), ("ITA", "Aerospace & defense", "theme", "aerospace_defense"),
    ("BLOK", "Crypto", "theme", "crypto"),
]
_META = {s: (n, k, key) for s, n, k, key in BOARD_FUNDS}


FETCH_PACE_SECONDS = 0.08  # the regime loop's pause between Yahoo requests


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def fund_entry(symbol: str, raw: Any) -> dict[str, Any]:
    name, kind, key = _META[symbol]
    head = {"symbol": symbol, "name": name, "kind": kind, "key": key}
    if not isinstance(raw, dict):
        return {**head, "status": "unavailable", "reason": "not fetched"}
    price = _num(raw.get("price"))
    prev = _num(raw.get("prev_close") if "prev_close" in raw else raw.get("previous_close"))
    if price is None or price <= 0 or prev is None or prev <= 0:
        return {**head, "status": "unavailable", "reason": "price or previous close missing"}
    five = _num(raw.get("change_5d_pct"))
    sma = _num(raw.get("sma20") if "sma20" in raw else raw.get("sma_20"))
    is_yahoo_shape = "source_health" not in raw
    if "source_health" in raw:  # fetch_verified_chart
        daily = _dict(raw.get("source_health")).get("market_session_date")
        quote = _dict(raw.get("quote_source_health")).get("market_session_date") or daily
    else:  # fetch_yahoo_price_volume (^VIX)
        daily = raw.get("history_session_date")
        quote = raw.get("market_session_date") or daily
    if not isinstance(quote, str) or not quote:
        return {**head, "status": "unavailable", "reason": "no session date"}
    # Ruling R5: VIX's change_5d_pct is from closes, not live price; don't derive a base for Yahoo shape
    # Ruling R6: treat five_day_pct <= -100 as unknown (guards against division by zero, e.g., -100% → 1 + (-100)/100 = 0)
    if is_yahoo_shape or five is not None and five <= -100:
        five = None
    five_day_base = price / (1 + five / 100.0) if five is not None else None
    return {**head, "status": "ok", "price": price, "prev_close": prev, "price_session": quote,
            "daily_session": daily if isinstance(daily, str) else None,
            "day_pct": (price - prev) / prev * 100.0,
            "five_day_pct": five, "five_day_base": five_day_base,
            "sma20": sma}


def sectors_by_ticker(sector_map: Any, tickers: Iterable[Any]) -> dict[str, dict[str, str | None]] | None:
    """Each ticker's sector and theme, or None when the map has no usable sectors (final review I3: a missing
    map must never read as "none of yours is in a weak sector"). None/non-string tickers are skipped."""
    sectors = _dict(sector_map).get("sectors")
    if not isinstance(sectors, dict) or not sectors:
        return None
    themes = _dict(_dict(sector_map).get("themes"))

    def name(v: Any) -> str | None:
        return v if isinstance(v, str) and v else None
    return {t: {"sector": name(sectors.get(t)), "theme": name(themes.get(t))}
            for t in sorted({t for t in tickers if isinstance(t, str) and t})}


def build_market_board(results: dict[str, Any], fetch: Callable[[str], Any], sector_map: Any,
                       tickers: Iterable[Any], *, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    funds = {}
    results = _dict(results)
    for symbol, *_ in BOARD_FUNDS:
        raw = results.get(symbol)
        if raw is None:
            try:
                raw = fetch(symbol)
            except Exception as exc:  # noqa: BLE001 — one fund failing never fails the board
                funds[symbol] = {**fund_entry(symbol, None), "reason": str(exc)[:200]}
                continue
            finally:
                sleep(FETCH_PACE_SECONDS)  # paced like the regime loop (final review M2)
        funds[symbol] = fund_entry(symbol, raw)
    spy = funds["SPY"]
    # Ruling R4: mark any fund (other than SPY) whose price_session differs from SPY's as unavailable
    if spy["status"] == "ok":
        spy_session = spy.get("price_session")
        for symbol, fund in funds.items():
            if symbol != "SPY" and fund["status"] == "ok" and fund.get("price_session") != spy_session:
                fund["status"] = "unavailable"
                fund["reason"] = f"off-session: {fund.get('price_session')} vs SPY {spy_session}"
    by_ticker = sectors_by_ticker(sector_map, tickers)
    return {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "session": spy.get("price_session") if spy["status"] == "ok" else None,
        "funds": funds,
        "order": [s for s, *_ in BOARD_FUNDS],
        "sectors_by_ticker": by_ticker,
        **({"sector_map": "unavailable"} if by_ticker is None else {}),
    }
