#!/usr/bin/env python3
"""Build per-ticker institutional-position context from SEC Form 13F bulk data."""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import html
import json
import os
import re
import urllib.parse
import urllib.request
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent
DEFAULT_SEED = ROOT / "candidate_universe.json"
DEFAULT_OUT = ROOT / "institutional_13f_context.json"
DEFAULT_CACHE = Path(os.environ.get("SIGNAL_13F_CACHE", "~/.cache/signal-desk/sec-13f")).expanduser()
SEC_DATASET_PAGE = "https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets"
SEC_USER_AGENT = os.environ.get("SEC_USER_AGENT", "SignalDesk/1.0 contact you@example.com")
PIPELINE_VERSION = "institutional-13f-v1.1"

MANAGERS = {
    "0001067983": "Berkshire Hathaway",
    "0001336528": "Pershing Square",
    "0001656456": "Appaloosa",
    "0001536411": "Duquesne Family Office",
    "0001040273": "Third Point",
    "0001167483": "Tiger Global",
    "0001135730": "Coatue Management",
    "0001103804": "Viking Global",
    "0001061165": "Lone Pine Capital",
    "0001517857": "Soroban Capital",
    "0001791786": "Elliott Investment Management",
    "0001061768": "Baupost Group",
    "0001747057": "D1 Capital Partners",
    "0001647251": "TCI Fund Management",
    "0001112520": "Akre Capital Management",
    "0001602189": "Dragoneer Investment Group",
    "0001798849": "Durable Capital Partners",
}

# Share-class mappings cannot be inferred from issuer names alone.
EXPLICIT_CUSIPS = {
    "GOOGL": "02079K305",
    "GOOG": "02079K107",
    "BRK-A": "084670108",
    "BRK-B": "084670702",
    "FOXA": "35137L105",
    "FOX": "35137L204",
    "NWSA": "65249B109",
    "NWS": "65249B208",
}

ISSUER_ALIASES = {
    "BAC": ["bank amer"],
    "GE": ["general electric"],
    "JPM": ["jpmorgan chase"],
    "LMT": ["lockheed martin"],
    "RTX": ["rtx", "raytheon technologies"],
    "XYZ": ["block"],
}

CORPORATE_WORDS = {
    "adr", "ads", "class", "cl", "co", "com", "common", "corp", "corporation",
    "inc", "incorporated", "limited", "ltd", "new", "plc", "sponsored", "stock",
}


def load_json(path: Path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text())


def save_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(obj, indent=2, sort_keys=False) + "\n")
    temporary.replace(path)


def request(url: str, timeout: int = 120, method: str | None = None):
    return urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": SEC_USER_AGENT, "Accept-Encoding": "identity"}, method=method),
        timeout=timeout,
    )


def discover_archive_urls() -> list[str]:
    with request(SEC_DATASET_PAGE, 30) as response:
        page = response.read().decode("utf-8", "replace")
    urls = []
    for href in re.findall(r'href=["\']([^"\']+form13f\.zip)["\']', page, flags=re.I):
        url = urllib.parse.urljoin(SEC_DATASET_PAGE, html.unescape(href))
        if url not in urls:
            urls.append(url)
    if len(urls) < 2:
        raise RuntimeError("SEC 13F dataset page did not expose two quarterly archives")
    return urls[:2]


def archive_period(path: Path) -> dt.date:
    match = re.search(r"(\d{2})([a-z]{3})(\d{4})", path.name.lower())
    if not match:
        return dt.date.min
    return dt.datetime.strptime("".join(match.groups()), "%d%b%Y").date()


def cached_archives(cache: Path) -> list[Path]:
    return sorted(cache.glob("*form13f.zip"), key=archive_period, reverse=True)


def remote_archive_metadata(url: str) -> dict[str, str | int | None]:
    with request(url, 30, "HEAD") as response:
        length = response.headers.get("Content-Length")
        return {
            "last_modified": response.headers.get("Last-Modified"),
            "content_length": int(length) if length and length.isdigit() else None,
        }


def archive_is_current(destination: Path, cached: dict[str, Any], remote: dict[str, Any]) -> bool:
    if not destination.exists() or not zipfile.is_zipfile(destination):
        return False
    remote_length = remote.get("content_length")
    if remote_length is not None and destination.stat().st_size != remote_length:
        return False
    cached_modified = cached.get("last_modified")
    remote_modified = remote.get("last_modified")
    return not cached_modified or not remote_modified or cached_modified == remote_modified


def download_archive(url: str, cache: Path) -> Path:
    cache.mkdir(parents=True, exist_ok=True)
    destination = cache / urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
    metadata_path = cache / "archive_metadata.json"
    metadata = load_json(metadata_path, {}) or {}
    try:
        remote = remote_archive_metadata(url)
    except Exception:
        if destination.exists() and zipfile.is_zipfile(destination):
            return destination
        raise
    if archive_is_current(destination, metadata.get(url, {}), remote):
        if metadata.get(url) != remote:
            metadata[url] = remote
            save_json(metadata_path, metadata)
        return destination
    temporary = destination.with_suffix(destination.suffix + ".part")
    try:
        with request(url) as response, temporary.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                output.write(chunk)
        if not zipfile.is_zipfile(temporary):
            raise RuntimeError(f"Downloaded SEC archive is not a valid ZIP: {url}")
        temporary.replace(destination)
        metadata[url] = remote
        save_json(metadata_path, metadata)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def resolve_archives(cache: Path, supplied: list[Path] | None = None) -> tuple[list[Path], list[str], str | None]:
    if supplied:
        archives = supplied[:2]
        if len(archives) < 2 or any(not zipfile.is_zipfile(path) for path in archives):
            raise ValueError("Two valid --archive ZIP files are required")
        return archives, [path.as_uri() for path in archives], None
    try:
        urls = discover_archive_urls()
        return [download_archive(url, cache) for url in urls], urls, None
    except Exception as exc:
        archives = cached_archives(cache)[:2]
        if len(archives) < 2:
            raise
        return archives, [path.as_uri() for path in archives], str(exc)[:240]


def zip_rows(archive: Path, name: str) -> Iterable[dict[str, str]]:
    with zipfile.ZipFile(archive) as bundle, bundle.open(name) as raw:
        lines = (line.decode("utf-8-sig", "replace") for line in raw)
        yield from csv.DictReader(lines, delimiter="\t")


def parse_sec_date(value: str | None) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.datetime.strptime(value, "%d-%b-%Y").date()
    except ValueError:
        return None


def normalize_words(value: str) -> str:
    words = re.sub(r"[^a-z0-9]+", " ", value.lower()).split()
    aliases = {"hldgs": "holdings", "svcs": "services", "techs": "technologies", "amer": "america"}
    words = [aliases.get(word, word) for word in words]
    return " ".join(word for word in words if word not in CORPORATE_WORDS)


def candidate_stocks(seed: dict[str, Any]) -> list[dict[str, str]]:
    stocks, seen = [], set()
    for candidate in seed.get("candidates", []):
        ticker = str(candidate.get("ticker") or "").upper().strip()
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        stocks.append({"ticker": ticker, "company": str(candidate.get("company") or ticker)})
    return stocks


def is_equity_row(row: dict[str, str]) -> bool:
    if row.get("PUTCALL", "").strip():
        return False
    if row.get("SSHPRNAMTTYPE", "").upper().strip() != "SH":
        return False
    title = row.get("TITLEOFCLASS", "").upper()
    return not re.search(r"\b(NOTE|DEBT|BOND|PFD|PREFERRED|WARRANT)\b", title)


def discover_cusips(stocks: list[dict[str, str]], latest_archive: Path) -> dict[str, str]:
    counters = {stock["ticker"]: Counter() for stock in stocks}
    phrases = {}
    for stock in stocks:
        ticker = stock["ticker"]
        values = [stock["company"], *ISSUER_ALIASES.get(ticker, [])]
        phrases[ticker] = [value for value in {normalize_words(item) for item in values} if len(value) >= 3]
    for row in zip_rows(latest_archive, "INFOTABLE.tsv"):
        if not is_equity_row(row):
            continue
        issuer = normalize_words(row.get("NAMEOFISSUER", ""))
        cusip = row.get("CUSIP", "").upper().strip()
        if not cusip:
            continue
        for ticker, names in phrases.items():
            if any(name == issuer or (len(name) >= 4 and name in issuer) for name in names):
                counters[ticker][cusip] += 1
    resolved = {}
    for stock in stocks:
        ticker = stock["ticker"]
        if ticker in EXPLICIT_CUSIPS:
            resolved[ticker] = EXPLICIT_CUSIPS[ticker]
        elif counters[ticker]:
            resolved[ticker] = counters[ticker].most_common(1)[0][0]
    return resolved


def filing_key(row: dict[str, str]) -> tuple[dt.date, str]:
    return parse_sec_date(row.get("FILING_DATE")) or dt.date.min, row.get("ACCESSION_NUMBER", "")


def select_manager_filings(archives: list[Path]) -> dict[str, list[dict[str, str]]]:
    by_period: dict[tuple[str, str], dict[str, str]] = {}
    for archive in archives:
        for row in zip_rows(archive, "SUBMISSION.tsv"):
            cik = row.get("CIK", "").zfill(10)
            period = row.get("PERIODOFREPORT", "")
            if cik not in MANAGERS or not row.get("SUBMISSIONTYPE", "").startswith("13F-HR") or not period:
                continue
            key = cik, period
            if key not in by_period or filing_key(row) > filing_key(by_period[key]):
                by_period[key] = row
    selected: dict[str, list[dict[str, str]]] = {}
    for cik in MANAGERS:
        rows = [row for (manager_cik, _), row in by_period.items() if manager_cik == cik]
        rows.sort(key=lambda row: parse_sec_date(row.get("PERIODOFREPORT")) or dt.date.min, reverse=True)
        if rows:
            selected[cik] = rows[:2]
    return selected


def number(value: str | None) -> float:
    try:
        return float(value or 0)
    except ValueError:
        return 0.0


def filing_url(filing: dict[str, str]) -> str:
    accession = filing["ACCESSION_NUMBER"]
    cik = str(int(filing["CIK"]))
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{accession}-index.html"


def classify_change(current: float, prior: float) -> tuple[str, float | None]:
    if current and not prior:
        return "new", None
    if prior and not current:
        return "exited", -100.0
    if not prior:
        return "steady", 0.0
    change_pct = (current - prior) / prior * 100
    if abs(change_pct) < 1:
        return "steady", change_pct
    return ("added" if change_pct > 0 else "trimmed"), change_pct


def next_expected_date(latest_period: dt.date | None) -> dt.date | None:
    if not latest_period:
        return None
    month = latest_period.month + 3
    year = latest_period.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    next_quarter_end = dt.date(year, month, 30 if month in {6, 9} else 31)
    expected = next_quarter_end + dt.timedelta(days=45)
    while expected.weekday() >= 5:
        expected += dt.timedelta(days=1)
    return expected


def input_fingerprint(stocks: list[dict[str, str]], archives: list[Path]) -> str:
    archive_state = []
    for archive in archives:
        with zipfile.ZipFile(archive) as bundle:
            members = [(item.filename, item.CRC, item.file_size, item.compress_size) for item in bundle.infolist()]
        archive_state.append({"name": archive.name, "size": archive.stat().st_size, "members": members})
    inputs = {
        "pipeline_version": PIPELINE_VERSION,
        "stocks": stocks,
        "managers": MANAGERS,
        "explicit_cusips": EXPLICIT_CUSIPS,
        "issuer_aliases": ISSUER_ALIASES,
        "archives": archive_state,
    }
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def refresh_cached_payload(payload: dict[str, Any], archive_urls: list[str], checked_at: dt.datetime, index_error: str | None) -> None:
    latest_period_text = payload.get("freshness", {}).get("latest_period")
    latest_period = dt.date.fromisoformat(latest_period_text) if latest_period_text else None
    expected = next_expected_date(latest_period)
    freshness = "current" if expected and checked_at.date() <= expected + dt.timedelta(days=7) else "stale"
    checked_text = checked_at.isoformat().replace("+00:00", "Z")
    payload["source"].update({"archives": archive_urls, "index_error": index_error, "cache_reused": True})
    payload["freshness"].update({
        "status": freshness,
        "next_expected_by": expected.isoformat() if expected else None,
        "checked_at": checked_text,
    })
    for summary in payload.get("summaries", {}).values():
        summary["freshness"] = freshness
        summary["next_expected_by"] = expected.isoformat() if expected else None


def build_context(stocks: list[dict[str, str]], archives: list[Path], archive_urls: list[str], checked_at: dt.datetime | None = None, index_error: str | None = None) -> dict[str, Any]:
    checked_at = checked_at or dt.datetime.now(dt.UTC).replace(microsecond=0)
    cusips = discover_cusips(stocks, archives[0])
    ticker_by_cusip = {cusip: ticker for ticker, cusip in cusips.items()}
    filings = select_manager_filings(archives)
    accession_meta = {}
    for cik, rows in filings.items():
        for position, row in enumerate(rows):
            accession_meta[row["ACCESSION_NUMBER"]] = (cik, position, row)

    holdings: dict[tuple[str, str], dict[str, float]] = defaultdict(lambda: {"shares": 0.0, "value": 0.0})
    for archive in archives:
        for row in zip_rows(archive, "INFOTABLE.tsv"):
            accession = row.get("ACCESSION_NUMBER", "")
            cusip = row.get("CUSIP", "").upper().strip()
            if accession not in accession_meta or cusip not in ticker_by_cusip or not is_equity_row(row):
                continue
            holding = holdings[accession, cusip]
            holding["shares"] += number(row.get("SSHPRNAMT"))
            holding["value"] += number(row.get("VALUE"))

    summaries: dict[str, Any] = {}
    all_current_filings = [rows[0] for rows in filings.values() if rows]
    global_period = max((parse_sec_date(row.get("PERIODOFREPORT")) for row in all_current_filings), default=None)
    global_filing_date = max((parse_sec_date(row.get("FILING_DATE")) for row in all_current_filings), default=None)
    expected = next_expected_date(global_period)
    today = checked_at.date()
    freshness = "current" if expected and today <= expected + dt.timedelta(days=7) else "stale"

    for stock in stocks:
        ticker = stock["ticker"]
        cusip = cusips.get(ticker)
        records = []
        if cusip:
            for cik, manager_filings in filings.items():
                current_filing = manager_filings[0]
                prior_filing = manager_filings[1] if len(manager_filings) > 1 else None
                current = holdings[current_filing["ACCESSION_NUMBER"], cusip]
                prior = holdings[prior_filing["ACCESSION_NUMBER"], cusip] if prior_filing else {"shares": 0.0, "value": 0.0}
                if not current["shares"] and not prior["shares"]:
                    continue
                change_type, change_pct = classify_change(current["shares"], prior["shares"])
                records.append({
                    "manager": MANAGERS[cik],
                    "manager_cik": cik,
                    "change_type": change_type,
                    "shares": round(current["shares"]),
                    "prior_shares": round(prior["shares"]),
                    "share_change": round(current["shares"] - prior["shares"]),
                    "change_pct": round(change_pct, 1) if change_pct is not None else None,
                    "reported_value": round(current["value"]),
                    "period_of_report": (parse_sec_date(current_filing.get("PERIODOFREPORT")) or dt.date.min).isoformat(),
                    "filing_date": (parse_sec_date(current_filing.get("FILING_DATE")) or dt.date.min).isoformat(),
                    "source_url": filing_url(current_filing),
                })
        priority = {"new": 4, "added": 3, "trimmed": 2, "exited": 1, "steady": 0}
        records.sort(key=lambda row: (priority[row["change_type"]], abs(row["share_change"])), reverse=True)
        positive = sum(row["change_type"] in {"new", "added"} for row in records)
        negative = sum(row["change_type"] in {"trimmed", "exited"} for row in records)
        if not cusip:
            status = "mapping_unavailable"
            signal_read = "No SEC security mapping was found for this ticker in the latest 13F dataset."
        elif not records:
            status = "no_positions"
            signal_read = "No position was reported by the tracked active managers in their latest available 13F filings."
        elif positive > negative:
            status = "ok"
            signal_read = f"{positive} tracked active manager{'s' if positive != 1 else ''} added or opened positions; {negative} trimmed or exited. Quarterly context only."
        elif negative > positive:
            status = "ok"
            signal_read = f"{negative} tracked active manager{'s' if negative != 1 else ''} trimmed or exited; {positive} added or opened positions. Quarterly context only."
        else:
            status = "ok"
            signal_read = "Tracked active-manager changes were mixed or steady. Quarterly context only."
        summaries[ticker] = {
            "status": status,
            "source": "SEC Form 13F",
            "cusip": cusip,
            "as_of": global_period.isoformat() if global_period else None,
            "latest_filing_date": global_filing_date.isoformat() if global_filing_date else None,
            "next_expected_by": expected.isoformat() if expected else None,
            "freshness": freshness,
            "tracked_manager_count": len(MANAGERS),
            "manager_count": len(records),
            "signal_read": signal_read,
            "recent_filings": records,
        }

    return {
        "version": PIPELINE_VERSION,
        "generated_at": checked_at.isoformat().replace("+00:00", "Z"),
        "source": {
            "name": "SEC Form 13F Data Sets",
            "url": SEC_DATASET_PAGE,
            "archives": archive_urls,
            "index_error": index_error,
            "cache_reused": False,
            "note": "Quarterly long-position disclosures; filings may arrive up to 45 days after quarter-end and do not include short positions.",
        },
        "freshness": {
            "status": freshness,
            "latest_period": global_period.isoformat() if global_period else None,
            "latest_filing_date": global_filing_date.isoformat() if global_filing_date else None,
            "next_expected_by": expected.isoformat() if expected else None,
            "checked_at": checked_at.isoformat().replace("+00:00", "Z"),
        },
        "coverage": {
            "tracked_tickers": len(stocks),
            "mapped_tickers": len(cusips),
            "tickers_with_positions": sum(bool(summary["recent_filings"]) for summary in summaries.values()),
            "tracked_managers": len(MANAGERS),
            "managers_with_two_periods": sum(len(rows) >= 2 for rows in filings.values()),
        },
        "summaries": summaries,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Signal Desk institutional-position context from SEC Form 13F data")
    parser.add_argument("--seed", type=Path, default=DEFAULT_SEED)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--archive", action="append", type=Path, help="Use two supplied SEC 13F ZIP archives instead of network discovery")
    args = parser.parse_args()
    seed = load_json(args.seed, {}) or {}
    stocks = candidate_stocks(seed)
    archives, urls, index_error = resolve_archives(args.cache, args.archive)
    fingerprint = input_fingerprint(stocks, archives)
    checked_at = dt.datetime.now(dt.UTC).replace(microsecond=0)
    existing = load_json(args.out, {}) or {}
    reused = existing.get("source", {}).get("input_fingerprint") == fingerprint
    if reused:
        payload = existing
        refresh_cached_payload(payload, urls, checked_at, index_error)
    else:
        payload = build_context(stocks, archives, urls, checked_at=checked_at, index_error=index_error)
        payload["source"]["input_fingerprint"] = fingerprint
    save_json(args.out, payload)
    print(json.dumps({"ok": True, "out": str(args.out), "reused": reused, "archives": [str(path) for path in archives], "freshness": payload["freshness"], "coverage": payload["coverage"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
