#!/usr/bin/env python3
"""SignalDesk data-preservation regression check.

Default mode records/checks the current raw feed shape. When a normalized
view-model JSON is available, pass it as the second argument and ensure each
ticker still carries a lossless `raw` object with all original top-level fields.

Usage:
  python3 check_signal_data_preservation.py /path/to/signals.json
  python3 check_signal_data_preservation.py /path/to/signals.json /path/to/view-model.json
"""
import json
import sys
from pathlib import Path

REQUIRED_TABS = {"day", "swing", "friend", "avoid"}
CRITICAL_TOP_LEVEL = {
    "company", "price", "day", "rel", "setup", "score", "dayScore", "swingScore", "trapScore",
    "rec", "recClass", "recLine", "recText", "catalyst", "catalyst_detail", "sector", "list",
    "rank", "why", "doNot", "chart", "trend", "pattern", "metrics", "plan", "friends", "news",
    "intraday", "risk_reward", "event_risk", "quality_gate", "decision",
}
CRITICAL_ROOT = {"version", "generated_at", "source", "market_regime", "desk_note", "default_list", "default_ticker", "data", "smartData", "price_volume_snapshot", "market_regime_snapshot"}


def load(path: Path):
    return json.loads(path.read_text())


def tickers_from_raw(feed):
    data = feed.get("data", {})
    if isinstance(data, dict):
        return {ticker: obj for ticker, obj in data.items() if isinstance(obj, dict)}
    if isinstance(data, list):
        return {obj.get("ticker", f"row_{i}"): obj for i, obj in enumerate(data) if isinstance(obj, dict)}
    return {}


def fail(msg):
    print(f"FAIL: {msg}")
    sys.exit(1)


def main():
    if len(sys.argv) not in (2, 3):
        print(__doc__)
        sys.exit(2)
    raw_path = Path(sys.argv[1])
    raw = load(raw_path)
    tickers = tickers_from_raw(raw)
    if not tickers:
        fail("no tickers found under raw feed `data`")

    missing_root = sorted(CRITICAL_ROOT - set(raw.keys()))
    if missing_root:
        fail(f"raw feed missing critical root keys: {missing_root}")

    issues = []
    for ticker, row in tickers.items():
        missing = sorted(CRITICAL_TOP_LEVEL - set(row.keys()))
        if missing:
            issues.append(f"{ticker}: missing {missing}")
        lists = row.get("list", [])
        if isinstance(lists, str):
            lists = [lists]
        if not set(lists) & REQUIRED_TABS:
            issues.append(f"{ticker}: no recognized workflow list in {lists!r}")
    if issues:
        fail("raw ticker preservation baseline failed:\n" + "\n".join(issues[:20]))

    if len(sys.argv) == 3:
        vm = load(Path(sys.argv[2]))
        stocks = vm.get("stocks") or vm.get("tickers") or vm.get("data")
        if isinstance(stocks, dict):
            vm_rows = list(stocks.values())
        elif isinstance(stocks, list):
            vm_rows = stocks
        else:
            fail("view model must expose `stocks`, `tickers`, or `data`")
        by_ticker = {r.get("ticker"): r for r in vm_rows if isinstance(r, dict)}
        for ticker, raw_row in tickers.items():
            if ticker not in by_ticker:
                issues.append(f"view model missing ticker {ticker}")
                continue
            raw_copy = by_ticker[ticker].get("raw")
            if not isinstance(raw_copy, dict):
                issues.append(f"{ticker}: view model missing lossless raw object")
                continue
            missing = sorted(set(raw_row.keys()) - set(raw_copy.keys()))
            if missing:
                issues.append(f"{ticker}: raw object dropped top-level keys {missing}")
        if issues:
            fail("view-model preservation failed:\n" + "\n".join(issues[:30]))

    print(f"PASS: {len(tickers)} tickers preserve required SignalDesk feed fields from {raw_path}")


if __name__ == "__main__":
    main()
