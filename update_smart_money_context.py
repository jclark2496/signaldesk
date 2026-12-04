#!/usr/bin/env python3
"""Build Signal Desk smart-money context for the current candidate universe.

Sources used now:
- OpenInsider ticker pages for corporate insider/Form 4 context.
- Kadoa Congress Trading Monitor public dataset for political/executive disclosures.
- SEC Form 13F bulk data for quarterly active-manager position changes.

Options flow remains an explicit pending-feed state until connected.
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import html as htmlmod
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DEFAULT_SEED = ROOT / "candidate_universe.json"
DEFAULT_OUT = ROOT / "smart_money_context.json"
DEFAULT_13F = ROOT / "institutional_13f_context.json"
CACHE = Path(os.environ.get("SIGNAL_SMART_CACHE", "/tmp/signal-desk-smart-money-cache"))
KADOA_REPO = CACHE / "congress-trading-monitor"
KADOA_URL = "https://github.com/kadoa-org/congress-trading-monitor"
UA = os.environ.get("SMART_MONEY_USER_AGENT", "Mozilla/5.0 Signal Desk Smart Money contact you@example.com")


def load_json(path: Path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text())


def save_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, sort_keys=False) + "\n")


def candidate_stocks(seed: dict[str, Any]) -> list[dict[str, str]]:
    stocks, seen = [], set()
    for c in seed.get("candidates", []):
        t = (c.get("ticker") or "").upper().strip()
        if not t or t in seen:
            continue
        seen.add(t)
        stocks.append({"ticker": t, "company": c.get("company") or t})
    return stocks


def ensure_kadoa() -> bool:
    CACHE.mkdir(parents=True, exist_ok=True)
    try:
        if not KADOA_REPO.exists():
            subprocess.run(["git", "clone", "--depth", "1", KADOA_URL, str(KADOA_REPO)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.run(["git", "-C", str(KADOA_REPO), "pull", "--ff-only"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def amount_midpoint(label: str) -> float:
    nums = [float(x.replace(",", "")) for x in re.findall(r"\$?([0-9][0-9,]*)", str(label or ""))]
    if not nums:
        return 0.0
    return nums[0] if len(nums) == 1 else (nums[0] + nums[1]) / 2


def is_purchase(tx: dict[str, Any]) -> bool:
    value = " ".join(str(tx.get(k, "")) for k in ("transaction_type", "type", "transaction", "transactionType")).lower().strip()
    return "purchase" in value or value in {"p", "buy"}


def is_sale(tx: dict[str, Any]) -> bool:
    value = " ".join(str(tx.get(k, "")) for k in ("transaction_type", "type", "transaction", "transactionType")).lower().strip()
    return "sale" in value or value in {"s", "sell"}


def norm_trade(raw: dict[str, Any], ticker: str) -> dict[str, Any]:
    amount_label = raw.get("amount_range_label") or raw.get("amount") or raw.get("amount_range") or raw.get("range") or ""
    return {
        "ticker": ticker,
        "person": raw.get("filer_name") or raw.get("representative") or raw.get("name") or raw.get("filer") or "Unknown filer",
        "role": raw.get("office") or raw.get("chamber") or raw.get("district") or raw.get("owner") or "Public filer",
        "transaction_type": raw.get("transaction_type") or raw.get("type") or raw.get("transaction") or "Trade",
        "transaction_date": raw.get("transaction_date") or raw.get("date") or raw.get("transactionDate") or raw.get("disclosure_date"),
        "filing_date": raw.get("filing_date") or raw.get("disclosure_date") or raw.get("filed"),
        "amount_range_label": amount_label,
        "amount_midpoint": amount_midpoint(amount_label),
        "source_url": raw.get("doc_url") or raw.get("source") or raw.get("url"),
    }


def gen_political(stocks: list[dict[str, str]]) -> dict[str, Any]:
    if not ensure_kadoa():
        return {s["ticker"]: {"status": "source_unavailable", "trade_count": 0, "purchases": 0, "sales": 0, "recent_trades": [], "top_filers": [], "signal_read": "Congress/public-disclosure source was unavailable during this refresh."} for s in stocks}
    ticker_dir = KADOA_REPO / "public" / "data" / "ticker"
    out = {}
    for s in stocks:
        t = s["ticker"]
        path = ticker_dir / f"{t}.json"
        raw = load_json(path, []) if path.exists() else []
        if isinstance(raw, dict):
            raw = raw.get("trades") or raw.get("transactions") or raw.get("data") or []
        if not isinstance(raw, list):
            raw = []
        trades = [norm_trade(x, t) for x in raw if isinstance(x, dict)]
        trades.sort(key=lambda x: x.get("transaction_date") or "", reverse=True)
        buys = [x for x in trades if is_purchase(x)]
        sales = [x for x in trades if is_sale(x)]
        by_filer: dict[str, dict[str, Any]] = {}
        for x in trades:
            f = by_filer.setdefault(x["person"], {"person": x["person"], "trade_count": 0, "purchases": 0, "sales": 0, "est_volume": 0.0})
            f["trade_count"] += 1
            f["purchases"] += int(is_purchase(x))
            f["sales"] += int(is_sale(x))
            f["est_volume"] += x.get("amount_midpoint") or 0
        if not trades:
            read = "No congressional/executive disclosure activity found in the public dataset."
        elif len(buys) > len(sales) * 1.5:
            read = "Buy-heavy public-disclosure tape; useful watchlist context, not an intraday trigger."
        elif len(sales) > len(buys) * 1.5:
            read = "Sale-heavy public-disclosure tape; treat as caution/noise until price confirms."
        else:
            read = "Mixed public-disclosure tape; context for who touched the name, not a direct signal."
        out[t] = {
            "status": "ok",
            "trade_count": len(trades),
            "purchases": len(buys),
            "sales": len(sales),
            "estimated_midpoint_volume": round(sum(x.get("amount_midpoint") or 0 for x in trades), 2),
            "latest_purchase": buys[0] if buys else None,
            "latest_sale": sales[0] if sales else None,
            "recent_trades": trades[:12],
            "top_filers": sorted(by_filer.values(), key=lambda x: (x["est_volume"], x["trade_count"]), reverse=True)[:6],
            "signal_read": read,
        }
    return out


def strip_tags(s: str) -> str:
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = htmlmod.unescape(s).replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def money_num(s):
    if not s:
        return None
    neg = "-" in str(s)
    clean = re.sub(r"[^0-9.]", "", str(s))
    if not clean:
        return None
    val = float(clean)
    return -val if neg else val


def int_num(s):
    if not s:
        return None
    neg = "-" in str(s)
    clean = re.sub(r"[^0-9]", "", str(s))
    if not clean:
        return None
    val = int(clean)
    return -val if neg else val


def pct_num(s):
    try:
        return float(str(s).replace("%", "").replace("+", "").strip())
    except Exception:
        return None


def parse_openinsider(ticker: str) -> list[dict[str, Any]]:
    url = f"http://openinsider.com/{ticker}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    page = urllib.request.urlopen(req, timeout=25).read()
    if page[:2] == b"\x1f\x8b":
        page = gzip.decompress(page)
    html = page.decode("utf-8", "ignore")
    tables = re.findall(r"<table\b[\s\S]*?</table>", html, flags=re.I)
    chosen = None
    for tb in tables:
        headers = [strip_tags(x) for x in re.findall(r"<th\b[^>]*>[\s\S]*?</th>", tb, flags=re.I)]
        if "Filing Date" in headers and "Trade Type" in headers and "Insider Name" in headers:
            chosen = (headers, tb)
            break
    if not chosen:
        return []
    headers, tb = chosen
    rows = []
    for tr in re.findall(r"<tr\b[^>]*>[\s\S]*?</tr>", tb, flags=re.I)[1:]:
        tds = re.findall(r"<td\b[^>]*>[\s\S]*?</td>", tr, flags=re.I)
        if len(tds) < 12:
            continue
        cells = [strip_tags(x) for x in tds]
        data = dict(zip(headers, cells))
        links = re.findall(r"<a\b[^>]*href=[\"']([^\"']+)[\"']", tr, flags=re.I)
        sec = next((x for x in links if "sec.gov" in x), None)
        insider_link = next((x for x in links if x.startswith("/insider/")), None)
        trade_type = data.get("Trade Type", "")
        code = trade_type.split("-")[0].strip() if trade_type else ""
        rows.append({
            "filing_date": data.get("Filing Date"),
            "trade_date": data.get("Trade Date"),
            "ticker": ticker.upper(),
            "person": data.get("Insider Name"),
            "role": data.get("Title"),
            "trade_type": trade_type,
            "code": code,
            "price": money_num(data.get("Price")),
            "shares": int_num(data.get("Qty")),
            "owned": int_num(data.get("Owned")),
            "ownership_change": data.get("ΔOwn"),
            "value": money_num(data.get("Value")),
            "return_1w": pct_num(data.get("1w")),
            "return_1m": pct_num(data.get("1m")),
            "sec_url": sec,
            "person_url": ("http://openinsider.com" + insider_link) if insider_link else None,
            "source_url": url,
        })
    return rows


def gen_corporate(stocks: list[dict[str, str]], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    previous = previous or {}
    out = {}
    for s in stocks:
        t = s["ticker"]
        try:
            rows = parse_openinsider(t)[:80]
            err = None
        except Exception as exc:
            rows, err = [], str(exc)[:180]
        if err:
            prior = (previous.get(t) or {}).get("corporate") or {}
            if prior.get("transaction_count", 0) > 0 and prior.get("status") in {"ok", "stale"}:
                cached = dict(prior)
                for key in ("latest_purchase", "latest_sale"):
                    if isinstance(cached.get(key), dict):
                        cached[key] = {**cached[key], "ticker": t}
                cached["recent_transactions"] = [
                    {**row, "ticker": t} if isinstance(row, dict) else row
                    for row in cached.get("recent_transactions", [])
                ]
                stale_note = " Last successful snapshot retained while OpenInsider is temporarily unavailable."
                prior_read = str(cached.get("signal_read") or "Corporate-insider snapshot retained.")
                cached.update({
                    "status": "stale",
                    "signal_read": prior_read if stale_note.strip() in prior_read else prior_read.rstrip() + stale_note,
                    "error": None,
                    "stale_reason": "OpenInsider temporarily unavailable",
                })
                out[t] = cached
                time.sleep(0.2)
                continue
        buys = [r for r in rows if r.get("code") == "P"]
        sales = [r for r in rows if r.get("code") == "S" or (r.get("value") or 0) < 0]
        admin = [r for r in rows if r.get("code") in {"A", "M", "F", "X", "G", "D"}]
        by_owner: dict[str, dict[str, Any]] = {}
        for r in rows:
            name = r.get("person") or "Unknown"
            rec = by_owner.setdefault(name, {"person": name, "role": r.get("role"), "transaction_count": 0, "open_market_purchases": 0, "sales": 0, "purchase_value": 0.0, "sale_value": 0.0, "latest_trade_date": None})
            rec["transaction_count"] += 1
            if r.get("code") == "P":
                rec["open_market_purchases"] += 1
                rec["purchase_value"] += abs(r.get("value") or 0)
            if r.get("code") == "S" or (r.get("value") or 0) < 0:
                rec["sales"] += 1
                rec["sale_value"] += abs(r.get("value") or 0)
            d = r.get("trade_date")
            if d and (not rec["latest_trade_date"] or d > rec["latest_trade_date"]):
                rec["latest_trade_date"] = d
        if not rows:
            read = "No recent OpenInsider transactions found for this ticker page." if not err else "Corporate-insider data is temporarily unavailable; no fresh snapshot was published."
        elif len(buys) >= 2:
            read = "Multiple open-market insider purchases found; strongest corporate-insider confirmation pattern in this feed."
        elif len(buys) == 1:
            read = "One open-market insider purchase found; check title, size, and whether it is isolated."
        elif sales:
            read = "Recent activity is sale-heavy with no open-market purchases; not corporate-insider confirmation."
        else:
            read = "Recent activity is mostly grants/options/admin rather than open-market buying."
        out[t] = {
            "status": "ok" if not err else "error",
            "source_url": f"http://openinsider.com/{t}",
            "transaction_count": len(rows),
            "open_market_purchases": len(buys),
            "sales": len(sales),
            "awards_or_option_related": len(admin),
            "estimated_purchase_value": round(sum(abs(r.get("value") or 0) for r in buys), 2),
            "estimated_sale_value": round(sum(abs(r.get("value") or 0) for r in sales), 2),
            "latest_purchase": buys[0] if buys else None,
            "latest_sale": sales[0] if sales else None,
            "recent_transactions": rows[:12],
            "top_people": sorted(by_owner.values(), key=lambda x: (x["purchase_value"], x["transaction_count"]), reverse=True)[:6],
            "signal_read": read,
            "error": None,
            "stale_reason": "OpenInsider temporarily unavailable" if err else None,
        }
        time.sleep(0.2)
    return out


def money_label(n: float | int | None) -> str:
    if not n:
        return "$0"
    n = abs(float(n))
    if n >= 1_000_000:
        return f"${n/1_000_000:.1f}M"
    if n >= 1_000:
        return f"${n/1_000:.0f}K"
    return f"${n:.0f}"


def build_read(corp: dict[str, Any], pol: dict[str, Any]) -> dict[str, str]:
    score = 0
    notes = []
    if corp.get("open_market_purchases", 0) >= 2:
        score += 3; notes.append("insider-buy cluster")
    elif corp.get("open_market_purchases", 0) == 1:
        score += 2; notes.append("one insider buy")
    elif corp.get("sales", 0) >= 3:
        score -= 1; notes.append("sale-heavy insider tape")
    if pol.get("purchases", 0) > pol.get("sales", 0) * 1.5 and pol.get("purchases", 0):
        score += 1; notes.append("buy-heavy public disclosures")
    elif pol.get("sales", 0) > pol.get("purchases", 0) * 1.5 and pol.get("sales", 0):
        score -= 1; notes.append("sale-heavy public disclosures")

    if score >= 3:
        strength = "Supportive, not a chase signal"
        verdict = "Supportive"
        tone = "good"
        impact = "Raises conviction only if the chart trigger confirms."
        action = "Do not buy just because insiders/public filers are active; use it to size confidence after the entry/risk line is clean."
    elif score == 2:
        strength = "Mild support"
        verdict = "Mild support"
        tone = "warn"
        impact = "Adds a small conviction boost, but still not enough to override blockers."
        action = "Keep it on watch; require price/VWAP confirmation before treating the smart-money tape as useful."
    elif score <= -1:
        strength = "Caution / no support"
        verdict = "Caution"
        tone = "bad"
        impact = "Does not improve the trade; may reinforce waiting or avoiding a chase."
        action = "If price is extended or event risk is present, let this push you toward patience rather than action."
    else:
        strength = "Neutral / thin"
        verdict = "Neutral"
        tone = "neutral"
        impact = "No meaningful change to the trade plan."
        action = "Ignore this lane for timing today; decision should come from chart, catalyst, and risk/reward."

    if notes:
        read = f"Smart-money tape shows {', '.join(notes)}. Context only: price trigger and risk line still decide the trade."
    else:
        read = "No strong smart-money signal in connected public feeds. Price/sector confirmation remains primary."
    return {"strength": strength, "read": read, "verdict": verdict, "tone": tone, "trade_impact": impact, "action_note": action}


def enrich_seed(seed: dict[str, Any], out_path: Path, institutional: dict[str, Any] | None = None) -> dict[str, Any]:
    stocks = candidate_stocks(seed)
    previous = load_json(out_path, {}) or {}
    corp_map = gen_corporate(stocks, previous.get("summaries", {}))
    pol_map = gen_political(stocks)
    institutional = institutional or {}
    fund_map = institutional.get("summaries", {})
    generated_at = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    smart_context = seed.setdefault("smart_context", {})
    summaries = {}
    for s in stocks:
        t = s["ticker"]
        corp = corp_map.get(t, {})
        pol = pol_map.get(t, {})
        funds = fund_map.get(t) or {
            "status": "source_unavailable",
            "source": "SEC Form 13F",
            "signal_read": "SEC 13F context was unavailable during this refresh.",
            "recent_filings": [],
        }
        options = {
            "status": "pending_feed",
            "signal_read": "Unusual options/sweep feed is not connected yet; this will be the most timing-relevant smart-money lane once available.",
            "recent_flow": [],
        }
        smart_read = build_read(corp, pol)
        ctx = {
            "schema_version": "smart-money-v3",
            "generated_at": generated_at,
            "strength": smart_read["strength"],
            "read": smart_read["read"],
            "verdict": smart_read["verdict"],
            "tone": smart_read["tone"],
            "trade_impact": smart_read["trade_impact"],
            "action_note": smart_read["action_note"],
            "corporate": corp,
            "political": pol,
            "funds": funds,
            "options_flow": options,
            # Legacy bullets for older UI/fallbacks.
            "insider": [
                f"{corp.get('open_market_purchases', 0)} open-market buys · {corp.get('sales', 0)} sales · {money_label(corp.get('estimated_purchase_value'))} buy value",
                corp.get("signal_read") or "No corporate-insider read.",
            ],
            "congress": [
                f"{pol.get('trade_count', 0)} public disclosures · {pol.get('purchases', 0)} buys · {pol.get('sales', 0)} sales",
                pol.get("signal_read") or "No public-disclosure read.",
            ],
            "whale": [f"{funds.get('manager_count', 0)} tracked managers reported current/prior positions", funds["signal_read"]],
            "options": ["Options-flow feed pending", options["signal_read"]],
        }
        smart_context[t] = ctx
        summaries[t] = ctx
    payload = {
        "version": "smart-money-v3",
        "generated_at": generated_at,
        "source": {
            "corporate": "OpenInsider ticker pages with SEC Form 4 links when exposed",
            "political": "Kadoa Congress Trading Monitor public dataset",
            "funds": "SEC Form 13F quarterly bulk data",
            "options": "pending options-flow feed",
            "note": "All smart-money lanes are context clues, not direct buy/sell triggers.",
        },
        "coverage": {
            "tracked": len(stocks),
            "corporate_with_transactions": sum(1 for x in corp_map.values() if x.get("transaction_count", 0) > 0),
            "corporate_with_open_market_buys": sum(1 for x in corp_map.values() if x.get("open_market_purchases", 0) > 0),
            "political_with_records": sum(1 for x in pol_map.values() if x.get("trade_count", 0) > 0),
            "funds_mapped": sum(1 for x in fund_map.values() if x.get("cusip")),
            "funds_with_positions": sum(1 for x in fund_map.values() if x.get("recent_filings")),
            "funds_latest_period": institutional.get("freshness", {}).get("latest_period"),
        },
        "summaries": summaries,
    }
    save_json(out_path, payload)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Enrich Signal Desk candidate seed with smart-money context")
    parser.add_argument("--seed", type=Path, default=DEFAULT_SEED)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--funds", type=Path, default=DEFAULT_13F)
    args = parser.parse_args()
    seed = load_json(args.seed, {}) or {}
    before = hashlib.sha256(json.dumps(seed.get("smart_context", {}), sort_keys=True, default=str).encode()).hexdigest()
    payload = enrich_seed(seed, args.out, load_json(args.funds, {}) or {})
    save_json(args.seed, seed)
    after = hashlib.sha256(json.dumps(seed.get("smart_context", {}), sort_keys=True, default=str).encode()).hexdigest()
    print(json.dumps({"ok": True, "changed": before != after, "out": str(args.out), "coverage": payload["coverage"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
