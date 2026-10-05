"""Deterministic, read-only Signal Desk view for member-facing assistants."""

from __future__ import annotations

import json
import math
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.-]{0,9}$")
BOARD_SECTIONS = {"all", "core", "on_deck", "day", "swing", "avoid"}
ALLOWED_LISTS = {"core", "on_deck", "day", "swing", "avoid"}
ACTIVE_LISTS = {"day", "swing"}
VERIFIED_CANDIDATE_STATUSES = {"verified_cross_source", "verified_internal"}
AVAILABLE_FEED_INTEGRITY_STATUSES = {
    "available", "verified", "verified_cross_source", "verified_internal"
}
MAX_TEXT = 500
MAX_ITEMS = 25
MAX_SOURCE_BYTES = 25 * 1024 * 1024
BLOCKED_SMART_MONEY_SENTINEL = "Research only; smart-money guidance withheld."
BLOCKED_NEWS_SENTINEL = "Research only; raw news prose withheld."
BLOCKED_CATALYST_SENTINEL = "Research only; catalyst guidance withheld."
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


class MemberDataError(ValueError):
    """A bounded, user-safe data contract error."""


def _text(value: Any, limit: int = MAX_TEXT) -> str | None:
    if value is None:
        return None
    value = " ".join(str(value).split())
    return value[:limit] if value else None


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        try:
            value = float(value)
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def _bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _url(value: Any) -> str | None:
    candidate = _text(value, 500)
    if not candidate:
        return None
    parsed = urlparse(candidate)
    return candidate if parsed.scheme in {"http", "https"} and parsed.netloc else None


def _timestamp(value: Any) -> str | None:
    candidate = _text(value, 64)
    if not candidate:
        return None
    try:
        datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError:
        return None
    return candidate


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _validate_limit(limit: Any) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_ITEMS:
        raise MemberDataError("limit must be an integer from 1 through 25")
    return limit


def _safe_list(value: Any, limit: int = 10) -> list[Any]:
    return value[:limit] if isinstance(value, list) else []


def _safe_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _string_list(value: Any, *, limit: int = 12, text_limit: int = 240) -> list[str]:
    output: list[str] = []
    for item in _safe_list(value, limit):
        cleaned = _text(item, text_limit)
        if cleaned and cleaned not in output:
            output.append(cleaned)
    return output


def _plain_string_array(value: Any) -> bool:
    return type(value) is list and all(type(item) is str for item in value)


def _gate_schema_blockers(record: dict[str, Any]) -> list[str]:
    """Return fixed fail-closed reasons without echoing malformed gate content."""
    findings: list[str] = []
    for key, label, flag, required, optional in (
        ("data_integrity", "candidate integrity", "trade_ready", {"blockers"}, {"warnings", "providers"}),
        ("quality_gate", "quality gate", "active_buy_allowed", {"blockers"}, {"positives"}),
    ):
        raw = record.get(key)
        if type(raw) is not dict:
            findings.append(f"{label} schema is malformed")
            continue
        if type(raw.get(flag)) is not bool:
            findings.append(f"{label} authority flag is malformed")
        for field in required:
            if not _plain_string_array(raw.get(field)):
                findings.append(f"{label} {field} schema is malformed")
        for field in optional:
            if field in raw and not _plain_string_array(raw[field]):
                findings.append(f"{label} {field} schema is malformed")
        for field in ("critical", "critical_issues", "errors"):
            if field not in raw:
                continue
            if not _plain_string_array(raw[field]):
                findings.append(f"{label} {field} schema is malformed")
            elif raw[field]:
                findings.append(f"{label} reports critical findings")
    return findings


def _present(mapping: dict[str, Any]) -> dict[str, Any]:
    """Drop unavailable values while retaining meaningful false/zero values."""
    return {key: value for key, value in mapping.items() if value is not None}


def _candidate_integrity(value: Any) -> dict[str, Any]:
    raw = _safe_dict(value)
    return {
        "status": _text(raw.get("status"), 80) or "missing",
        "trade_ready": raw.get("trade_ready") is True,
        "blockers": _string_list(raw.get("blockers"), limit=12),
        "warnings": _string_list(raw.get("warnings"), limit=12),
        "providers": _string_list(raw.get("providers"), limit=8, text_limit=160),
    }


def _strict_source_timestamp(value: Any) -> str | None:
    if type(value) is not str or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if parsed.tzinfo is not None else None


def _strict_source_date(value: Any) -> str | None:
    if type(value) is not str:
        return None
    try:
        parsed = datetime.fromisoformat(value).date()
    except ValueError:
        return None
    return value if value == parsed.isoformat() else None


def _strict_source_number(value: Any) -> int | float | None:
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return None


def _blocked_source_health_item(value: Any) -> dict[str, Any]:
    """Validate blocked legacy observations without trusting text or coercing types."""
    raw = value if type(value) is dict else {}
    clean: dict[str, Any] = {}
    enums = {
        "provider": KNOWN_SOURCE_PROVIDERS,
        "status": KNOWN_SOURCE_STATUSES,
        "session_state": KNOWN_SESSION_STATES,
        "agreement_status": KNOWN_AGREEMENT_STATUSES,
    }
    timestamps = {
        "fetched_at", "latest_bar_at", "latest_quote_at", "latest_history_bar_at",
        "regular_session_start_at", "regular_session_end_at",
    }
    dates = {"market_session_date", "history_session_date", "window_start", "window_end"}
    counts = {"bar_count", "required_bar_count", "sessions_since_latest_split"}
    booleans = {"history_limited", "review_required"}
    for key, item in raw.items():
        number = _strict_source_number(item)
        if key in enums and type(item) is str and item in enums[key]:
            clean[key] = item
        elif key == "price" and number is not None and number > 0:
            clean[key] = item
        elif key in counts and type(item) is int and item >= 0:
            clean[key] = item
        elif (
            key == "cross_source_price_divergence_pct"
            and number is not None
            and 0 <= number <= 100
        ):
            clean[key] = item
        elif key in booleans and type(item) is bool:
            clean[key] = item
        elif key in timestamps and _strict_source_timestamp(item) is not None:
            clean[key] = item
        elif key in dates and _strict_source_date(item) is not None:
            clean[key] = item
    return clean or {"status": "unavailable"}


def _source_health_item(value: Any) -> dict[str, Any]:
    """Return observation metadata only; source event payloads never cross the facade."""
    raw = _safe_dict(value)
    return _present({
        "provider": _text(raw.get("provider"), 160),
        "status": _text(raw.get("status"), 80),
        "fetched_at": _timestamp(raw.get("fetched_at")),
        "latest_bar_at": _timestamp(raw.get("latest_bar_at")),
        "latest_quote_at": _timestamp(raw.get("latest_quote_at")),
        "latest_history_bar_at": _timestamp(raw.get("latest_history_bar_at")),
        "market_session_date": _text(raw.get("market_session_date"), 32),
        "history_session_date": _text(raw.get("history_session_date"), 32),
        "session_state": _text(raw.get("session_state"), 80),
        "regular_session_start_at": _timestamp(raw.get("regular_session_start_at")),
        "regular_session_end_at": _timestamp(raw.get("regular_session_end_at")),
        "price": _number(raw.get("price")),
        "bar_count": _number(raw.get("bar_count")),
        "required_bar_count": _number(raw.get("required_bar_count")),
        "history_limited": _bool(raw.get("history_limited")),
        "cross_source_price_divergence_pct": _number(raw.get("cross_source_price_divergence_pct")),
        "requested_dates": _string_list(raw.get("requested_dates"), limit=10, text_limit=32),
        "successful_dates": _string_list(raw.get("successful_dates"), limit=10, text_limit=32),
        "failed_dates": _string_list(raw.get("failed_dates"), limit=10, text_limit=32),
        "window_start": _text(raw.get("window_start"), 32),
        "window_end": _text(raw.get("window_end"), 32),
        "agreement_status": _text(raw.get("agreement_status"), 80),
        "sessions_since_latest_split": _number(raw.get("sessions_since_latest_split")),
        "review_required": _bool(raw.get("review_required")),
        "review_reasons": _string_list(raw.get("review_reasons"), limit=8),
    })


def _source_health(value: Any, *, blocked: bool = False) -> dict[str, Any]:
    raw = _safe_dict(value)
    item = _blocked_source_health_item if blocked else _source_health_item
    # The generated feed calls the refreshed quote `final_price`; expose the
    # member-facing name without retaining the internal alias or any other lane.
    return {
        "daily": item(raw.get("daily")),
        "quote": item(raw.get("final_price") or raw.get("quote")),
        "intraday": item(raw.get("intraday")),
        "event_calendar": item(raw.get("event_calendar")),
        "corporate_actions": item(raw.get("corporate_actions")),
    }


def _event_risk(value: Any, calendar_health: dict[str, Any], actionable: bool) -> dict[str, Any]:
    raw = _safe_dict(value)
    dates = _string_list(raw.get("next_earnings_dates") or raw.get("earnings_dates"), limit=6, text_limit=32)
    nearest = _text(raw.get("nearest_earnings"), 32)
    if nearest and nearest not in dates:
        dates.insert(0, nearest)
        dates = dates[:6]
    return {
        "label": _text(raw.get("label"), 160) if actionable else None,
        "read": _text(raw.get("read")) if actionable else None,
        "severity": _text(raw.get("severity"), 80),
        "nearest_earnings": nearest,
        "days_to_earnings": _number(raw.get("days_to_earnings")),
        "next_earnings_dates": dates,
        "calendar_coverage": calendar_health,
    }


def _catalyst_detail(value: Any, actionable: bool) -> dict[str, Any]:
    raw = _safe_dict(value)
    return {
        "type": _text(raw.get("type"), 80),
        "label": _text(raw.get("label"), 160) if actionable else None,
        "plain_english": _text(raw.get("plain_english")) if actionable else None,
        "confidence": _text(raw.get("confidence"), 80),
        "durability": _text(raw.get("durability"), 80),
        "matched_keywords": _string_list(raw.get("matched_keywords"), limit=10, text_limit=80),
    }


def _intraday(value: Any, health: dict[str, Any], actionable: bool) -> dict[str, Any]:
    raw = _safe_dict(value)
    session = _present({
        "provider": health.get("provider"),
        "fetched_at": health.get("fetched_at"),
        "latest_bar_at": health.get("latest_bar_at"),
        "market_session_date": health.get("market_session_date"),
        "session_state": health.get("session_state"),
        "series_source": _text(raw.get("series_source"), 160),
    })
    return {
        "status": _text(raw.get("status"), 80) if actionable else "withheld",
        "label": _text(raw.get("label"), 160) if actionable else None,
        "read": _text(raw.get("read")) if actionable else None,
        "price": _number(raw.get("price")),
        "vwap": _number(raw.get("vwap")) if actionable else None,
        "opening_range_high": _number(raw.get("opening_range_high")) if actionable else None,
        "opening_range_low": _number(raw.get("opening_range_low")) if actionable else None,
        "session_change": _text(raw.get("session_change"), 80),
        "confirmation_line": _text(raw.get("confirmation_line"), 240) if actionable else None,
        "session": session,
    }


def _technical_scalar(value: Any) -> str | int | float | None:
    number = _number(value)
    return number if number is not None else _text(value)


def _technicals(record: dict[str, Any], actionable: bool) -> dict[str, Any]:
    chart = _safe_dict(record.get("chart"))
    pattern = _safe_dict(record.get("pattern"))
    metrics = _safe_dict(record.get("metrics"))
    return {
        "chart": {
            "primary": _technical_scalar(chart.get("primary")) if actionable else None,
            "signal": _technical_scalar(chart.get("signal")) if actionable else None,
            "entry": _technical_scalar(chart.get("entry")) if actionable else None,
            "stop": _technical_scalar(chart.get("stop")) if actionable else None,
            "rr": _technical_scalar(chart.get("rr")) if actionable else None,
            "timeframe": _technical_scalar(chart.get("timeframe")) if actionable else None,
        },
        "pattern": {
            "read": _technical_scalar(pattern.get("read")) if actionable else None,
            "sample": _technical_scalar(pattern.get("sample")) if actionable else None,
            "follow": _technical_scalar(pattern.get("follow")) if actionable else None,
            "best": _technical_scalar(pattern.get("best")) if actionable else None,
            "caution": _technical_scalar(pattern.get("caution")) if actionable else None,
            "quality": _technical_scalar(pattern.get("quality")) if actionable else None,
        },
        "metrics": {key: (_number(metrics.get(key)) if actionable else 0) for key in (
            "Trend", "Volume", "Catalyst", "Technical", "Risk/R", "Timing", "Market"
        )},
    }


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


class SignalDeskStore:
    """Read-only adapter over validated Signal Desk JSON snapshots."""

    def __init__(
        self,
        signals_path: str | Path,
        team_ideas_path: str | Path,
        *,
        now: Callable[[], str] | None = None,
        stale_after_hours: int = 72,
    ) -> None:
        self.signals_path = Path(signals_path)
        self.team_ideas_path = Path(team_ideas_path)
        self._now = now or (lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        self.stale_after_hours = stale_after_hours

    @staticmethod
    def _load(path: Path, label: str) -> dict[str, Any]:
        fd = -1
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(path, flags)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise MemberDataError(f"{label} must be a regular file")
            if info.st_size > MAX_SOURCE_BYTES:
                raise MemberDataError(f"{label} exceeds the size limit")
            raw = os.read(fd, info.st_size + 1)
            if len(raw) != info.st_size:
                raise MemberDataError(f"{label} changed while being read")
            payload = json.loads(
                raw.decode("utf-8"),
                parse_constant=_reject_constant,
                object_pairs_hook=_reject_duplicate_keys,
            )
        except MemberDataError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            raise MemberDataError(f"{label} is unavailable or malformed") from exc
        finally:
            if fd >= 0:
                os.close(fd)
        if not isinstance(payload, dict):
            raise MemberDataError(f"{label} must be a JSON object")
        return payload

    def _signals(self) -> dict[str, Any]:
        payload = self._load(self.signals_path, "signals feed")
        if not isinstance(payload.get("data"), dict):
            raise MemberDataError("signals feed is missing ticker data")
        return payload

    def _freshness(self, generated_at: Any) -> dict[str, Any]:
        generated = _timestamp(generated_at)
        now = _parse_datetime(_timestamp(self._now()))
        source_time = _parse_datetime(generated)
        if not now or not source_time:
            return {"status": "unknown", "generated_at": generated, "age_hours": None}
        age = (now - source_time).total_seconds() / 3600
        if age < -(5 / 60):
            status_value = "future"
        elif age > self.stale_after_hours:
            status_value = "stale"
        else:
            status_value = "fresh"
        return {
            "status": status_value,
            "generated_at": generated,
            "age_hours": round(age, 1),
            "stale_after_hours": self.stale_after_hours,
        }

    def _integrity(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw = _safe_dict(_safe_dict(payload.get("market_regime")).get("data_integrity"))
        if not raw:
            return {
                "status": "unknown",
                "note": "No feed-level integrity record is available.",
                "missing_symbols": [],
                "errors": [],
            }
        return {
            "status": _text(raw.get("status"), 80) or "unknown",
            "note": _text(raw.get("note") or raw.get("summary")),
            "missing_symbols": _string_list(raw.get("missing_symbols"), limit=20, text_limit=40),
            "errors": _string_list(raw.get("errors"), limit=20),
        }

    def _feed_blockers(self, payload: dict[str, Any]) -> list[str]:
        freshness = self._freshness(payload.get("generated_at"))
        integrity = self._integrity(payload)
        blockers: list[str] = []
        freshness_status = str(freshness.get("status") or "unknown")
        if freshness_status != "fresh":
            blockers.append(f"feed is {freshness_status}")
        integrity_status = str(integrity.get("status") or "unknown").lower()
        if integrity_status not in AVAILABLE_FEED_INTEGRITY_STATUSES:
            blockers.append(f"feed integrity is {integrity_status}")
        blockers.extend(f"missing feed symbol: {x}" for x in integrity["missing_symbols"])
        blockers.extend(integrity["errors"])
        return list(dict.fromkeys(blockers))

    def _actionability(self, payload: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
        candidate = _safe_dict(record.get("data_integrity"))
        quality = _safe_dict(record.get("quality_gate"))
        blockers = self._feed_blockers(payload)
        blockers.extend(_gate_schema_blockers(record))
        warnings: list[str] = []
        if not candidate:
            blockers.append("candidate integrity is missing")
        else:
            status_value = str(candidate.get("status") or "unknown").lower()
            if status_value not in VERIFIED_CANDIDATE_STATUSES:
                blockers.append(f"candidate integrity is {status_value}")
            if candidate.get("trade_ready") is not True:
                blockers.append("candidate is not trade ready")
            if _plain_string_array(candidate.get("blockers")):
                blockers.extend(_string_list(candidate.get("blockers")))
            if _plain_string_array(candidate.get("warnings")):
                warnings.extend(_string_list(candidate.get("warnings")))
        if quality.get("active_buy_allowed") is not True:
            blockers.append("quality gate does not allow an active buy")
        if _plain_string_array(quality.get("blockers")):
            blockers.extend(_string_list(quality.get("blockers")))
        blockers = list(dict.fromkeys(x for x in blockers if x))
        return {
            "actionable": not blockers,
            "blockers": blockers,
            "warnings": warnings,
            "candidate_integrity": {
                "status": _text(candidate.get("status"), 80) or "missing",
                "trade_ready": candidate.get("trade_ready") is True,
                "schema_version": _number(candidate.get("schema_version")),
            },
        }

    @staticmethod
    def _lists(record: dict[str, Any]) -> list[str]:
        values: list[str] = []
        for value in _safe_list(record.get("list"), 10):
            normalized = str(value).strip().lower()
            if normalized in ALLOWED_LISTS and normalized not in values:
                values.append(normalized)
        lane = str(record.get("desk_lane") or "").strip().lower()
        if lane in ALLOWED_LISTS and lane not in values:
            values.append(lane)
        return values

    @staticmethod
    def _effective_lists(source_lists: list[str], actionable: bool) -> list[str]:
        return source_lists if actionable else [item for item in source_lists if item not in ACTIVE_LISTS]

    def _board_item(self, payload: dict[str, Any], ticker: str, record: dict[str, Any]) -> dict[str, Any]:
        quality = _safe_dict(record.get("quality_gate"))
        decision = _safe_dict(record.get("decision"))
        actionability = self._actionability(payload, record)
        actionable = bool(actionability["actionable"])
        source_lists = self._lists(record)
        effective_lists = self._effective_lists(source_lists, actionable)
        return {
            "ticker": ticker,
            "company": _text(record.get("company"), 120),
            "lane": _text(record.get("desk_lane"), 40),
            "lists": effective_lists,
            "source_lists": effective_lists,
            "price": _number(record.get("price")),
            "day_move": _text(record.get("day"), 40),
            "relative_strength": _text(record.get("rel"), 120),
            "recommendation": _text(record.get("rec"), 40) if actionable else "WAIT",
            "source_recommendation": _text(record.get("rec"), 40) if actionable else "WAIT",
            "decision": _text(decision.get("verdict"), 160) if actionable else "Research only",
            "action": _text(decision.get("action"), 240) if actionable else "WAIT",
            "source_action": _text(decision.get("action"), 240) if actionable else "WAIT",
            "quality_verdict": _text(quality.get("verdict"), 160) if actionable else "Blocked",
            "active_buy_allowed": actionable,
            "actionability": actionability,
            "scores": {
                "overall": _number(record.get("score")) if actionable else 0,
                "day": _number(record.get("dayScore")) if actionable else 0,
                "swing": _number(record.get("swingScore")) if actionable else 0,
            },
        }

    def _meta(self, payload: dict[str, Any]) -> dict[str, Any]:
        regime = _safe_dict(payload.get("market_regime"))
        return {
            "feed_version": _text(payload.get("version"), 80),
            "source": _text(payload.get("source"), 160),
            "freshness": self._freshness(payload.get("generated_at")),
            "integrity": self._integrity(payload),
            "market_regime": {
                "label": _text(regime.get("label"), 120),
                "risk_level": _text(regime.get("risk_level"), 80),
                "summary": _text(regime.get("summary")),
            },
        }

    def list_board(self, section: str = "all", limit: int = 20) -> dict[str, Any]:
        if not isinstance(section, str) or section not in BOARD_SECTIONS:
            raise MemberDataError(f"section must be one of: {', '.join(sorted(BOARD_SECTIONS))}")
        limit = _validate_limit(limit)
        payload = self._signals()
        items = []
        for raw_ticker, raw_record in payload["data"].items():
            ticker = str(raw_ticker).strip().upper()
            if not TICKER_RE.fullmatch(ticker) or not isinstance(raw_record, dict):
                continue
            item = self._board_item(payload, ticker, raw_record)
            if section != "all" and section not in item["lists"]:
                continue
            items.append(item)
            if len(items) >= limit:
                break
        result = self._meta(payload)
        result.update({
            "status": "available" if not self._feed_blockers(payload) else "unavailable",
            "section": section,
            "classification": "decision_support_not_trade_execution",
            "count": len(items),
            "items": items,
        })
        return result

    def get_ticker(self, ticker: str) -> dict[str, Any]:
        if not isinstance(ticker, str):
            raise MemberDataError("ticker must be a string")
        ticker = ticker.strip().upper()
        if not TICKER_RE.fullmatch(ticker):
            raise MemberDataError("ticker must contain 1-10 letters, numbers, dots, or hyphens")
        payload = self._signals()
        record = payload["data"].get(ticker)
        if not isinstance(record, dict):
            result = self._meta(payload)
            result.update({"status": "unavailable", "reason": "ticker_not_in_current_feed", "ticker": ticker})
            return result

        plan = _safe_dict(record.get("plan"))
        quality = _safe_dict(record.get("quality_gate"))
        decision = _safe_dict(record.get("decision"))
        risk = _safe_dict(record.get("risk_reward"))
        smart = _safe_dict(_safe_dict(payload.get("smartData")).get(ticker))
        actionability = self._actionability(payload, record)
        actionable = bool(actionability["actionable"])
        feed_available = not self._feed_blockers(payload)
        source_lists = self._lists(record)
        effective_lists = self._effective_lists(source_lists, actionable)
        source_health = _source_health(record.get("source_health"), blocked=not actionable)

        sources = []
        if actionable:
            for item in _safe_list(record.get("news"), 5):
                if isinstance(item, dict):
                    sources.append({
                        "title": _text(item.get("title"), 240),
                        "source": _text(item.get("source"), 100),
                        "published_at": _timestamp(item.get("published_at")),
                        "url": _url(item.get("url")),
                    })

        result = self._meta(payload)
        result.update({
            "status": "available" if feed_available else "unavailable",
            "available": feed_available,
            "ticker": ticker,
            "company": _text(record.get("company"), 120),
            "classification": {
                "lane": _text(record.get("desk_lane"), 40),
                "lists": effective_lists,
                "source_lists": effective_lists,
                "team_idea": bool(record.get("teamIdea")),
            },
            "market": {
                "price": _number(record.get("price")),
                "day_move": _text(record.get("day"), 40),
                "relative_strength": _text(record.get("rel"), 120),
            },
            "recommendation": _text(record.get("rec"), 40) if actionable else "WAIT",
            "source_recommendation": _text(record.get("rec"), 40) if actionable else "WAIT",
            "decision": {
                "verdict": _text(decision.get("verdict"), 160) if actionable else "Research only",
                "action": _text(decision.get("action"), 240) if actionable else "WAIT",
                "source_action": _text(decision.get("action"), 240) if actionable else "WAIT",
                "entry_rule": _text(decision.get("entry_rule")) if actionable else None,
                "risk_rule": _text(decision.get("risk_rule")) if actionable else None,
                "target_rule": _text(decision.get("target_rule")) if actionable else None,
                "avoid_rule": _text(decision.get("avoid_rule")) if actionable else None,
                "summary": _text(decision.get("one_sentence_verdict")) if actionable else "Active trade guidance withheld.",
            },
            "quality_gate": {
                "verdict": _text(quality.get("verdict"), 160) if actionable else "Blocked",
                "active_buy_allowed": actionable,
                "target_integrity_valid": _bool(quality.get("target_integrity_valid")),
                "target_integrity_reason": _text(quality.get("target_integrity_reason")),
                "blockers": _string_list(quality.get("blockers"), limit=8) if _plain_string_array(quality.get("blockers")) else [],
            },
            "trade_plan": {
                "trigger": _text(plan.get("Buy trigger")) if actionable else None,
                "do_not_buy": _text(plan.get("Do not buy")) if actionable else None,
                "stop": _text(plan.get("Stop")) if actionable else None,
                "target_1": _text(plan.get("Target 1")) if actionable else None,
                "target_2": _text(plan.get("Target 2")) if actionable else None,
                "sell_or_trim": _text(plan.get("Sell/trim")) if actionable else None,
                "invalidation": _text(plan.get("Invalidation")) if actionable else None,
                "plain_english_action": _text(plan.get("Plain-English action")) if actionable else "Research only; active plan withheld.",
                "what_to_watch_next": _text(plan.get("What to watch next")) if actionable else None,
                "withheld": not actionable,
            },
            "risk_reward": {
                "entry": _number(risk.get("entry")) if actionable else None,
                "stop": _number(risk.get("stop")) if actionable else None,
                "target_1": _number(risk.get("target1")) if actionable else None,
                "target_2": _number(risk.get("target2")) if actionable else None,
                "target_1_source": _text(risk.get("target1_source"), 160) if actionable else None,
                "target_2_source": _text(risk.get("target2_source"), 160) if actionable else None,
                "quality": _text(risk.get("quality"), 160) if actionable else None,
                "r_to_target_1": _number(risk.get("rToT1")) if actionable else None,
            },
            "actionability": actionability,
            "data_integrity": _candidate_integrity(record.get("data_integrity")),
            "source_health": source_health,
            "event_risk": _event_risk(record.get("event_risk"), source_health["event_calendar"], actionable),
            "catalyst_detail": _catalyst_detail(record.get("catalyst_detail"), actionable),
            "intraday": _intraday(record.get("intraday"), source_health["intraday"], actionable),
            "technicals": _technicals(record, actionable),
            "context": {
                "why": _text(record.get("why")) if actionable else "Research candidate only.",
                "do_not": _text(record.get("doNot")) if actionable else "Active trade guidance withheld.",
                "catalyst": _text(record.get("catalyst"), 240) if actionable else BLOCKED_CATALYST_SENTINEL,
            },
            "smart_money": {
                "generated_at": _timestamp(smart.get("generated_at")),
                "strength": _text(smart.get("strength"), 80) if actionable else "withheld",
                "read": _text(smart.get("read")) if actionable else BLOCKED_SMART_MONEY_SENTINEL,
                "verdict": _text(smart.get("verdict"), 160) if actionable else BLOCKED_SMART_MONEY_SENTINEL,
                "trade_impact": _text(smart.get("trade_impact"), 240) if actionable else BLOCKED_SMART_MONEY_SENTINEL,
                "action_note": _text(smart.get("action_note"), 240) if actionable else BLOCKED_SMART_MONEY_SENTINEL,
            },
            "sources": sources,
            **({"news_guidance": BLOCKED_NEWS_SENTINEL} if not actionable else {}),
        })
        return result

    def list_team_ideas(self, limit: int = 20) -> dict[str, Any]:
        limit = _validate_limit(limit)
        payload = self._load(self.team_ideas_path, "team ideas feed")
        ideas = payload.get("ideas")
        if not isinstance(ideas, list):
            raise MemberDataError("team ideas feed is missing ideas")
        output = []
        for raw in ideas[:limit]:
            if not isinstance(raw, dict):
                continue
            ticker = str(raw.get("ticker") or "").strip().upper()
            if not TICKER_RE.fullmatch(ticker):
                continue
            analysis_raw = _safe_dict(raw.get("analysis"))
            analysis = None
            if analysis_raw:
                analysis = {
                    "score": _number(analysis_raw.get("score")),
                    "recommendation_class": _text(
                        analysis_raw.get("rec_class") or analysis_raw.get("recommendation_class"), 80
                    ),
                    "desk_call": _text(analysis_raw.get("desk_call"), 240),
                    "active_buy_allowed": analysis_raw.get("active_buy_allowed") is True,
                    "generated_at": _timestamp(analysis_raw.get("generated_at")),
                }
            output.append({
                "ticker": ticker,
                "setup": _text(raw.get("setup"), 80),
                "note": _text(raw.get("note"), 180),
                "submitted_at": _timestamp(raw.get("submitted_at")),
                "updated_at": _timestamp(raw.get("updated_at")),
                "status": _text(raw.get("status"), 80) or "unknown",
                "analysis": analysis,
                "error": _text(raw.get("error"), 240),
            })
        return {
            "status": "available",
            "classification": "review_queue_not_recommendations",
            "updated_at": _timestamp(payload.get("updated_at")),
            "count": len(output),
            "items": output,
        }
