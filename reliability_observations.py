#!/usr/bin/env python3
"""Private immutable Phase 2 forward observations (never refresh-activated)."""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import math
import os
import re
import tempfile
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

import reliability_decisions
from market_event_calendar import normalize_split_ratio

SCHEMA_VERSION = 1
OBSERVER_MODEL_VERSION = "selection-forward-observer-v1"
OBSERVER_VERSION = OBSERVER_MODEL_VERSION
METRIC_MODEL_VERSION = "next-xnys-open-price-return-v1"
BENCHMARK_MODEL_VERSION = "spy-next-xnys-open-price-return-v1"
XNYS_CALENDAR_ID = "XNYS.core"
XNYS_CALENDAR_REVISION = "2026-2027-r1"
XNYS_CALENDAR_COVERAGE_START = date(2026,1,1)
XNYS_CALENDAR_COVERAGE_END = date(2027,12,31)
XNYS_CALENDAR_KNOWLEDGE_AS_OF = "2026-08-08"
CALENDAR_MODEL_VERSION = f"{XNYS_CALENDAR_ID}-{XNYS_CALENDAR_REVISION}"
CORPORATE_ACTION_POLICY_VERSION = "independent-split-reconciliation-block-v1"
SAMPLING_POLICY_VERSION = "one-run-per-xnys-decision-session-latest-v1"
RETURN_BASIS = "raw_ohlc_price_return_ex_distributions_v1"
ADJUSTMENT_BASIS = "raw_unadjusted_ohlc_v1"
BENCHMARK_SYMBOL = "SPY"
BENCHMARK = BENCHMARK_SYMBOL
HORIZONS = (1, 5, 20)
XNYS_CALENDAR_SOURCE_URLS = (
    "https://www.nyse.com/trade/hours-calendars",
    "https://www.nyse.com/publicdocs/nyse/ICE_NYSE_2026_Yearly_Trading_Calendar.pdf",
    "https://ir.theice.com/press/news-details/2024/NYSE-Group-Announces-2025-2026-and-2027-Holiday-and-Early-Closings-Calendar/default.aspx",
    "https://nyseguide.srorules.com/rules/52dd09f87d461000b753005056883b3a02",
)
NY = ZoneInfo("America/New_York")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,127}$")
IDENTITY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
DECISION_ID_RE = re.compile(r"^reliability-[0-9a-f]{24}:[A-Z][A-Z0-9.\-]{0,9}$")

TERMINAL_REASONS = {"confirmed_missing_entry_bar","confirmed_missing_ticker_window_bar",
    "confirmed_missing_benchmark_bar","confirmed_split_in_window",
    "unsupported_instrument","identity_unresolved","delisted_before_checkpoint","merger_or_cash_exit"}
PENDING_REASONS = {"not_due","pending_source_retry","pending_incomplete_ticker_coverage",
    "pending_incomplete_benchmark_coverage","pending_corporate_action_coverage",
    "pending_corporate_action_disagreement","pending_identity_resolution","ready_to_finalize"}
IDENTITY_STATES = {"matched","pending","unresolved","unsupported","delisted","merger_cash_exit"}
IDENTITY_TERMINAL = {"unresolved":"identity_unresolved","unsupported":"unsupported_instrument",
                     "delisted":"delisted_before_checkpoint","merger_cash_exit":"merger_or_cash_exit"}
COHORTS = {"selected_core","selected_on_deck","rejected_rank_capacity","selected_team_idea"} | {
    f"separate_{reason}" for reason in reliability_decisions.TERMINAL_CLASS if reason != "selected_team_idea"}
XNYS_CLOSURES = frozenset({
    "2026-01-01","2026-01-19","2026-02-16","2026-04-03","2026-05-25",
    "2026-06-19","2026-07-03","2026-09-07","2026-11-26","2026-12-25",
    "2027-01-01","2027-01-18","2027-02-15","2027-03-26","2027-05-31",
    "2027-06-18","2027-07-05","2027-09-06","2027-11-25","2027-12-24",
})
XNYS_EARLY_CLOSES = frozenset({"2026-11-27","2026-12-24","2027-11-26"})
XNYS_EXTRAORDINARY_OVERRIDES = MappingProxyType({})
XNYS_CALENDAR_REVISION_IDENTITY = (
    ("calendar_id",XNYS_CALENDAR_ID),("revision",XNYS_CALENDAR_REVISION),
    ("coverage_start",XNYS_CALENDAR_COVERAGE_START.isoformat()),
    ("coverage_end",XNYS_CALENDAR_COVERAGE_END.isoformat()),
    ("knowledge_as_of",XNYS_CALENDAR_KNOWLEDGE_AS_OF),("source_urls",XNYS_CALENDAR_SOURCE_URLS),
)

class ObservationPending(ValueError):
    """A bounded latest-only state which must never enter the ledger."""

EvidencePending = ObservationPending

class InvalidOHLC(ValueError):
    """Canonical bounded bars were received but contain impossible OHLC values."""

def _pairs(pairs):
    result={}
    for key,value in pairs:
        if key in result: raise ValueError(f"duplicate JSON object member: {key}")
        result[key]=value
    return result

def strict_json_loads(raw: str) -> Any:
    def reject(value): raise ValueError(f"non-finite JSON number: {value}")
    return json.loads(raw,object_pairs_hook=_pairs,parse_constant=reject)

def canonical_json(value: Any) -> bytes:
    return json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False).encode()

def canonical_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()

def payload_sha256(payload: dict[str,Any]) -> str:
    return canonical_sha256({k:v for k,v in payload.items() if k!="payload_sha256"})

def _timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value,str): raise ValueError(f"{field} must be an aware ISO timestamp")
    try: parsed=datetime.fromisoformat(value.replace("Z","+00:00"))
    except ValueError as exc: raise ValueError(f"{field} must be an aware ISO timestamp") from exc
    if parsed.tzinfo is None: raise ValueError(f"{field} must be an aware ISO timestamp")
    return parsed

def _session(value: Any, field: str) -> str:
    if not isinstance(value,str): raise ValueError(f"{field} must be an ISO date")
    try: parsed=date.fromisoformat(value)
    except ValueError as exc: raise ValueError(f"{field} must be an ISO date") from exc
    if parsed.isoformat()!=value: raise ValueError(f"{field} must be an ISO date")
    return value

def _number(value: Any, field: str, *, positive=False, integer=False):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(float(value)):
        raise ValueError(f"{field} must be finite")
    if positive and value<=0: raise ValueError(f"{field} must be positive")
    if integer and type(value) is not int: raise ValueError(f"{field} must be an integer")
    return value

def _hash(value: Any, field: str) -> str:
    if not isinstance(value,str) or not HASH_RE.fullmatch(value): raise ValueError(f"{field} must be lowercase SHA-256")
    return value

def _official_schedule_row(day: date) -> dict[str,str] | None:
    session=day.isoformat()
    if day<XNYS_CALENDAR_COVERAGE_START or day>XNYS_CALENDAR_COVERAGE_END:
        raise ValueError("XNYS calendar request is outside revision coverage")
    if day.weekday()>=5 or session in XNYS_CLOSURES: return None
    override=XNYS_EXTRAORDINARY_OVERRIDES.get(session)
    if override=="closed": return None
    early=session in XNYS_EARLY_CLOSES or override=="early_close"
    return {"session_date":day.isoformat(),"open_at":datetime.combine(day,time(9,30),NY).isoformat(),
            "close_at":datetime.combine(day,time(13 if early else 16),NY).isoformat()}

def build_xnys_schedule(start: date, end: date) -> list[dict[str,str]]:
    if not isinstance(start,date) or not isinstance(end,date) or start>end: raise ValueError("invalid schedule bounds")
    if start<XNYS_CALENDAR_COVERAGE_START or end>XNYS_CALENDAR_COVERAGE_END:
        raise ValueError("XNYS calendar request is outside revision coverage")
    rows=[]; cursor=start
    while cursor<=end:
        row=_official_schedule_row(cursor)
        if row: rows.append(row)
        cursor+=timedelta(days=1)
    return rows

def validate_schedule(schedule: list[dict[str,Any]]) -> list[dict[str,Any]]:
    if not isinstance(schedule,list) or not schedule: raise ValueError("XNYS schedule must be nonempty")
    prior=None
    for row in schedule:
        if not isinstance(row,dict) or set(row)!={"session_date","open_at","close_at"}: raise ValueError("invalid XNYS schedule row")
        session=_session(row["session_date"],"session_date")
        if prior is not None and session<=prior: raise ValueError("invalid XNYS schedule ordering")
        if row!=_official_schedule_row(date.fromisoformat(session)): raise ValueError(f"schedule row is not official for {session}")
        prior=session
    expected=build_xnys_schedule(date.fromisoformat(schedule[0]["session_date"]),date.fromisoformat(schedule[-1]["session_date"]))
    if schedule!=expected: raise ValueError("XNYS schedule must be complete between its bounds")
    return schedule

def calendar_schedule_sha256(schedule):
    return canonical_sha256({"calendar_revision":XNYS_CALENDAR_REVISION_IDENTITY,
                             "rows":validate_schedule(schedule)})

def _calendar_cutoff(value,field):
    cutoff=_timestamp(value,field)
    local_day=cutoff.astimezone(NY).date()
    if local_day<XNYS_CALENDAR_COVERAGE_START or local_day>XNYS_CALENDAR_COVERAGE_END:
        raise ValueError("XNYS logical checkpoint request is outside revision coverage")
    return cutoff

def _official_entry_session(cutoff):
    cursor=cutoff.astimezone(NY).date()
    while cursor<=XNYS_CALENDAR_COVERAGE_END:
        row=_official_schedule_row(cursor)
        if row is not None and _timestamp(row["open_at"],"open_at")>cutoff:
            return row["session_date"]
        cursor+=timedelta(days=1)
    raise ObservationPending("pending_source_retry")

def _official_decision_session(cutoff):
    cursor=cutoff.astimezone(NY).date()
    while cursor<=XNYS_CALENDAR_COVERAGE_END:
        row=_official_schedule_row(cursor)
        if row is not None: return row["session_date"]
        cursor+=timedelta(days=1)
    raise ObservationPending("pending_source_retry")

def checkpoint_schedule_slice(schedule,decision_cutoff_at,horizon):
    rows=validate_schedule(schedule); cutoff=_calendar_cutoff(decision_cutoff_at,"decision_cutoff_at")
    authoritative_entry=_official_entry_session(cutoff)
    index=next((i for i,row in enumerate(rows) if row["session_date"]==authoritative_entry),None)
    if index is None or type(horizon) is not int or horizon not in HORIZONS or index+horizon>len(rows):
        raise ObservationPending("pending_source_retry")
    return rows[index:index+horizon]

def checkpoint_calendar_sha256(schedule,decision_cutoff_at,horizon):
    return canonical_sha256({"calendar_revision":XNYS_CALENDAR_REVISION_IDENTITY,
                             "rows":checkpoint_schedule_slice(schedule,decision_cutoff_at,horizon)})

def logical_checkpoints(schedule, decision_cutoff_at):
    rows=validate_schedule(schedule); cutoff=_calendar_cutoff(decision_cutoff_at,"decision_cutoff_at")
    authoritative_entry=_official_entry_session(cutoff)
    index=next((i for i,row in enumerate(rows) if row["session_date"]==authoritative_entry),None)
    if index is None: raise ObservationPending("pending_source_retry")
    windows={h:[r["session_date"] for r in rows[index:index+h]]
             for h in HORIZONS if index+h<=len(rows)}
    return rows[index]["session_date"],windows

def checkpoint_due(schedule, checkpoint_session, observer_captured_at):
    rows={r["session_date"]:r for r in validate_schedule(schedule)}; session=_session(checkpoint_session,"checkpoint_session")
    if session not in rows: raise ValueError("checkpoint session is not on schedule")
    captured=observer_captured_at if isinstance(observer_captured_at,datetime) else _timestamp(observer_captured_at,"observer_captured_at")
    if captured.tzinfo is None: raise ValueError("observer_captured_at must be aware")
    return captured>=_timestamp(rows[session]["close_at"],"close_at")+timedelta(minutes=30)

def decision_session_for_cutoff(scan_generated_at, schedule):
    rows=validate_schedule(schedule); cutoff=_calendar_cutoff(scan_generated_at,"scan_generated_at")
    day=_official_decision_session(cutoff)
    sessions={r["session_date"] for r in rows}
    if day not in sessions: raise ObservationPending("pending_source_retry")
    return day

def sample_runs_by_decision_session(runs, schedule):
    grouped={}
    for run in runs:
        session=decision_session_for_cutoff(run["scan_generated_at"],schedule)
        if session: grouped.setdefault(session,[]).append(run)
    return {session:max(group,key=lambda r:(_timestamp(r["scan_generated_at"],"scan_generated_at"),r["run_id"]))["run_id"] for session,group in grouped.items()}

def classify_cohort(terminal_reason, feature_coverage):
    if terminal_reason in {"selected_core","selected_on_deck","rejected_rank_capacity"} and feature_coverage=="independently_verified": return terminal_reason
    if terminal_reason=="selected_team_idea": return terminal_reason
    return f"separate_{terminal_reason}"

def primary_analysis_eligible(cohort, sampled, status="observed"):
    return type(sampled) is bool and sampled and status=="observed" and cohort in {"selected_core","selected_on_deck","rejected_rank_capacity"}

def observation_series_id(decision_id,parent_payload_sha256,parent_decision_sha256):
    identity={"decision_id":decision_id,"parent_payload_sha256":parent_payload_sha256,
              "parent_decision_sha256":parent_decision_sha256,"observer_model_version":OBSERVER_MODEL_VERSION}
    return "observation-series-"+canonical_sha256(identity)[:24]

def checkpoint_id(series_id,horizon):
    if not isinstance(series_id,str) or not re.fullmatch(r"observation-series-[0-9a-f]{24}",series_id):
        raise ValueError("invalid observation_series_id")
    if type(horizon) is not int or horizon not in HORIZONS: raise ValueError("unsupported horizon")
    identity={"observation_series_id":series_id,"horizon_sessions":horizon,
      "metric_model_version":METRIC_MODEL_VERSION,"benchmark_model_version":BENCHMARK_MODEL_VERSION,
      "benchmark_symbol":BENCHMARK_SYMBOL,"calendar_model_version":CALENDAR_MODEL_VERSION,
      "corporate_action_policy_version":CORPORATE_ACTION_POLICY_VERSION,"return_basis":RETURN_BASIS}
    return "observation-checkpoint-"+canonical_sha256(identity)[:24]

BAR_KEYS={"session_date","open","high","low","close","volume"}
MARKET_INPUT_KEYS={"provider","adapter_version","provider_symbol","issuer_identity_status","issuer_identity_id",
 "parent_symbol","symbol_resolution_status","symbol_resolution_effective_session","symbol_resolution_sha256","adjustment_basis",
 "fetched_at","requested_start_session","requested_end_session","successful_sessions","missing_sessions",
 "raw_response_sha256","canonical_bars_sha256","canonical_bars"}
MARKET_RECORD_KEYS=MARKET_INPUT_KEYS-{"canonical_bars"}
ACTION_SOURCE_KEYS={"provider","adapter_version","provider_symbol","issuer_identity_status","issuer_identity_id","fetched_at",
 "requested_start_session","requested_end_session","coverage_status","raw_response_sha256",
 "normalized_split_events","dividend_warnings"}
ACTION_INPUT_KEYS={"ticker_sources","benchmark_sources","fetched_at","requested_start_session",
 "requested_end_session","coverage_status","normalized_ticker_events","normalized_benchmark_events","dividend_warnings"}
ACTION_RECORD_KEYS=ACTION_INPUT_KEYS|{"evidence_sha256"}
SPLIT_KEYS={"session_date","ratio"}

def validate_bar_sequence(bars):
    if not isinstance(bars,list): raise ValueError("canonical_bars must be a list")
    result=[]; prior=None
    for raw in bars:
        if not isinstance(raw,dict) or set(raw)!=BAR_KEYS: raise ValueError("bar must contain exact OHLCV keys")
        session=_session(raw["session_date"],"bar session_date")
        if prior is not None and session<=prior: raise ValueError("bars must be unique and strictly ordered")
        row={"session_date":session}
        for field in ("open","high","low","close"): row[field]=_number(raw[field],field,positive=True)
        row["volume"]=_number(raw["volume"],"volume",integer=True)
        if row["volume"]<0 or not row["low"]<=row["open"]<=row["high"] or not row["low"]<=row["close"]<=row["high"]:
            raise InvalidOHLC(f"invalid OHLC on {session}")
        result.append(row); prior=session
    return result

def _string(value,field):
    if not isinstance(value,str) or not value or not VERSION_RE.fullmatch(value): raise ValueError(f"{field} is invalid")
    return value

def _identity_id(value,field):
    if not isinstance(value,str) or not IDENTITY_ID_RE.fullmatch(value): raise ValueError(f"{field} is invalid")
    return value

def _validate_symbol_resolution(envelope,historical_symbol,decision_cutoff_at,entry_session):
    _identity_id(envelope["issuer_identity_id"],"issuer_identity_id")
    if envelope["parent_symbol"]!=historical_symbol: raise ValueError("market evidence parent symbol mismatch")
    status=envelope["symbol_resolution_status"]
    if status=="same_symbol":
        if envelope["provider_symbol"]!=historical_symbol: raise ValueError("same-symbol evidence changed ticker")
        if envelope["symbol_resolution_effective_session"] is not None or envelope["symbol_resolution_sha256"] is not None:
            raise ValueError("same-symbol evidence must not carry alias provenance")
    elif status=="resolved_alias":
        if envelope["issuer_identity_status"]!="matched": raise ValueError("resolved alias identity must be matched")
        if envelope["provider_symbol"]==historical_symbol: raise ValueError("resolved alias must change ticker")
        effective=_session(envelope["symbol_resolution_effective_session"],"symbol_resolution_effective_session")
        effective_row=_official_schedule_row(date.fromisoformat(effective))
        cutoff=_timestamp(decision_cutoff_at,"decision_cutoff_at")
        if (effective_row is None or _timestamp(effective_row["open_at"],"open_at")<=cutoff or
                effective>entry_session):
            raise ValueError("alias effective session is outside allowed bounds")
        _hash(envelope["symbol_resolution_sha256"],"symbol_resolution_sha256")
    else: raise ValueError("invalid symbol resolution status")

def _validate_sessions(values,field):
    if not isinstance(values,list): raise ValueError(f"{field} must be a list")
    result=[_session(v,field) for v in values]
    if result!=sorted(set(result)): raise ValueError(f"{field} must be unique and ordered")
    return result

def validate_market_evidence(envelope,required_sessions,finalized_at,captured_at,*,record=False,
                             historical_symbol=None,decision_cutoff_at=None):
    keys=MARKET_RECORD_KEYS if record else MARKET_INPUT_KEYS
    if not isinstance(envelope,dict) or set(envelope)!=keys: raise ValueError("market evidence has unknown or missing fields")
    for field in ("provider","adapter_version","provider_symbol"): _string(envelope[field],field)
    if envelope["issuer_identity_status"] not in IDENTITY_STATES: raise ValueError("invalid issuer identity status")
    if historical_symbol is not None:
        _validate_symbol_resolution(envelope,historical_symbol,decision_cutoff_at,required_sessions[0])
    if envelope["adjustment_basis"]!=ADJUSTMENT_BASIS: raise ValueError("market evidence adjustment basis mismatch")
    if envelope["requested_start_session"]!=required_sessions[0] or envelope["requested_end_session"]!=required_sessions[-1]:
        raise ValueError("market evidence bounds must exactly equal checkpoint window")
    successful=_validate_sessions(envelope["successful_sessions"],"successful_sessions")
    missing=_validate_sessions(envelope["missing_sessions"],"missing_sessions")
    if set(successful)&set(missing) or sorted(successful+missing)!=required_sessions:
        raise ObservationPending("pending_incomplete_ticker_coverage")
    fetched=_timestamp(envelope["fetched_at"],"fetched_at")
    if fetched<_timestamp(finalized_at,"checkpoint_finalized_at") or fetched>_timestamp(captured_at,"observer_captured_at"):
        raise ValueError("evidence fetched_at is outside finalization/capture bounds")
    _hash(envelope["raw_response_sha256"],"raw_response_sha256"); _hash(envelope["canonical_bars_sha256"],"canonical_bars_sha256")
    bars=None
    if not record:
        if canonical_sha256(envelope["canonical_bars"])!=envelope["canonical_bars_sha256"]: raise ValueError("canonical bars hash mismatch")
        bars=validate_bar_sequence(envelope["canonical_bars"])
        if [b["session_date"] for b in bars]!=successful: raise ValueError("bars and successful sessions differ")
    return bars

def _normalize_splits(events,bounds):
    if not isinstance(events,list): raise ValueError("split events must be a list")
    normalized=[]
    for event in events:
        if not isinstance(event,dict) or set(event)!=SPLIT_KEYS: raise ValueError("split event fields are invalid")
        session=_session(event["session_date"],"split session")
        if not bounds[0]<=session<=bounds[-1]: raise ValueError("split event is outside requested bounds")
        ratio=normalize_split_ratio(event["ratio"])
        normalized.append({"session_date":session,"ratio":ratio})
    if normalized!=sorted(normalized,key=lambda e:(e["session_date"],e["ratio"])) or len({(e["session_date"],e["ratio"]) for e in normalized})!=len(normalized):
        raise ValueError("split events must be unique and ordered")
    return normalized

def _validate_warning_list(value):
    if not isinstance(value,list) or value!=sorted(set(value)) or any(v!="dividend_in_window" for v in value): raise ValueError("dividend warnings are invalid")
    return value

def _validate_action_source(source,bounds,finalized,captured):
    if not isinstance(source,dict) or set(source)!=ACTION_SOURCE_KEYS: raise ValueError("corporate action source fields are invalid")
    for field in ("provider","adapter_version","provider_symbol"): _string(source[field],field)
    _identity_id(source["issuer_identity_id"],"issuer_identity_id")
    if source["provider"] not in {"Yahoo","Nasdaq"}: raise ValueError("corporate action provider is unsupported")
    if source["issuer_identity_status"] not in IDENTITY_STATES: raise ValueError("invalid action identity status")
    if source["requested_start_session"]!=bounds[0] or source["requested_end_session"]!=bounds[-1]: raise ValueError("corporate action source bounds mismatch")
    fetched=_timestamp(source["fetched_at"],"action fetched_at")
    if fetched<_timestamp(finalized,"checkpoint_finalized_at") or fetched>_timestamp(captured,"observer_captured_at"): raise ValueError("action fetched_at outside bounds")
    _hash(source["raw_response_sha256"],"action raw_response_sha256")
    if source["coverage_status"] not in {"complete","unavailable","stale","malformed"}: raise ValueError("invalid action coverage status")
    splits=_normalize_splits(source["normalized_split_events"],bounds); warnings=_validate_warning_list(source["dividend_warnings"])
    return splits,warnings

def sanitize_corporate_action_evidence(envelope,bounds,finalized,captured,*,ticker_symbol=None,ticker_identity=None,
                                       ticker_identity_id=None,benchmark_identity_id=None):
    if not isinstance(envelope,dict) or set(envelope)!=ACTION_INPUT_KEYS: raise ValueError("corporate action evidence fields are invalid")
    if envelope["requested_start_session"]!=bounds[0] or envelope["requested_end_session"]!=bounds[-1]: raise ValueError("corporate action bounds mismatch")
    fetched=_timestamp(envelope["fetched_at"],"corporate fetched_at")
    if fetched<_timestamp(finalized,"checkpoint_finalized_at") or fetched>_timestamp(captured,"observer_captured_at"): raise ValueError("corporate fetched_at outside bounds")
    all_splits={}; warnings=[]
    for group,symbol in (("ticker_sources",None),("benchmark_sources",BENCHMARK_SYMBOL)):
        sources=envelope[group]
        if not isinstance(sources,list) or len(sources)!=2 or {s.get("provider") for s in sources}!={"Yahoo","Nasdaq"}: raise ValueError("Yahoo and Nasdaq action sources are required")
        sets=[]
        for source in sources:
            splits,source_warnings=_validate_action_source(source,bounds,finalized,captured); sets.append(splits); warnings.extend(source_warnings)
            if symbol and source["provider_symbol"]!=symbol: raise ValueError("benchmark action symbol mismatch")
            if ticker_symbol and group=="ticker_sources" and source["provider_symbol"]!=ticker_symbol: raise ValueError("ticker action symbol mismatch")
            expected_id=benchmark_identity_id if group=="benchmark_sources" else ticker_identity_id
            if expected_id is not None and source["issuer_identity_id"]!=expected_id: raise ValueError("corporate action issuer identity mismatch")
            if source["issuer_identity_status"]=="pending": raise ObservationPending("pending_identity_resolution")
            expected_identity="matched" if group=="benchmark_sources" else ticker_identity
            if expected_identity is not None and source["issuer_identity_status"]!=expected_identity:
                raise ObservationPending("pending_identity_resolution")
            if source["coverage_status"]!="complete": raise ObservationPending("pending_corporate_action_coverage")
        if sets[0]!=sets[1]: raise ObservationPending("pending_corporate_action_disagreement")
        all_splits[group]=sets[0]
    expected_coverage="confirmed_split_in_window" if all_splits["ticker_sources"] or all_splits["benchmark_sources"] else "clear"
    if envelope["coverage_status"] not in {"clear","confirmed_split_in_window"}: raise ObservationPending("pending_corporate_action_coverage")
    if envelope["coverage_status"]!=expected_coverage: raise ValueError("aggregate corporate action coverage does not match sources")
    claimed_ticker=_normalize_splits(envelope["normalized_ticker_events"],bounds)
    claimed_benchmark=_normalize_splits(envelope["normalized_benchmark_events"],bounds)
    if claimed_ticker!=all_splits["ticker_sources"] or claimed_benchmark!=all_splits["benchmark_sources"]:
        raise ValueError("aggregate split events do not match source evidence")
    warnings=sorted(set(warnings)); claimed_warnings=_validate_warning_list(envelope["dividend_warnings"])
    if claimed_warnings!=warnings: raise ValueError("aggregate dividend warnings do not match sources")
    result=copy.deepcopy(envelope)
    result["normalized_ticker_events"]=claimed_ticker
    result["normalized_benchmark_events"]=claimed_benchmark
    result["evidence_sha256"]=canonical_sha256(result)
    return result

def _sanitized_market(envelope): return {k:copy.deepcopy(envelope[k]) for k in MARKET_RECORD_KEYS}

def _validate_series_identity_continuity(observations):
    identities={}
    benchmark_identity=None
    for record in observations:
        identity=(record["ticker_evidence"]["issuer_identity_id"],
                  record["benchmark_evidence"]["issuer_identity_id"])
        prior=identities.setdefault(record["observation_series_id"],identity)
        if prior!=identity:
            raise ValueError("issuer identity changed within observation series")
        if benchmark_identity is None:
            benchmark_identity=identity[1]
        elif benchmark_identity!=identity[1]:
            raise ValueError("benchmark issuer identity changed across observation ledger")

OBSERVATION_KEYS={"schema_version","checkpoint_id","observation_series_id","decision_id","parent_run_id",
 "parent_payload_sha256","parent_decision_sha256","ticker","resolved_provider_symbol","issuer_identity_status",
 "terminal_reason","decision_class","feature_coverage","decision_cutoff_at","entry_session","checkpoint_session",
 "horizon_sessions","observer_captured_at","status","terminal_unobservable_reason","entry_feasibility",
 "observer_model_version","metric_model_version","benchmark_model_version","calendar_model_version",
 "calendar_schedule_sha256","corporate_action_policy_version","sampling_policy_version","return_basis",
 "benchmark_symbol","cohort","ticker_evidence","benchmark_evidence",
 "corporate_action_evidence","entry_price","checkpoint_close","window_high","window_low","forward_return",
 "mfe_return","mae_return","atr_compatibility_status","atr_at_decision","atr_normalized_return","atr_normalized_mfe","atr_normalized_mae",
 "benchmark_entry_price","benchmark_checkpoint_close","benchmark_return","excess_return","payload_sha256"}
PRICE_FIELDS={"entry_price","checkpoint_close","window_high","window_low","forward_return","mfe_return","mae_return",
 "atr_at_decision","atr_normalized_return","atr_normalized_mfe","atr_normalized_mae","benchmark_entry_price",
 "benchmark_checkpoint_close","benchmark_return","excess_return"}

def _parent_context(parent_run,parent_decision):
    reliability_decisions.validate_decision_run(parent_run)
    matches=[row for row in parent_run["decisions"] if row["decision_id"]==parent_decision.get("decision_id")]
    if len(matches)!=1 or matches[0]!=parent_decision:
        raise ValueError("decision is not the exact parent decision row")
    return matches[0]

def _finalized_at(schedule,checkpoint):
    row=next(r for r in validate_schedule(schedule) if r["session_date"]==checkpoint)
    return (_timestamp(row["close_at"],"close_at")+timedelta(minutes=30)).isoformat()

def _terminal(record,reason):
    if reason not in TERMINAL_REASONS: raise ValueError("invalid terminal reason")
    record.update({"status":"terminally_unobservable","terminal_unobservable_reason":reason,
                   "entry_feasibility":"terminally_unobservable"})
    for field in PRICE_FIELDS: record[field]=None
    record["payload_sha256"]=payload_sha256(record)
    return record

def _base_record(run,decision,horizon,schedule,window,captured,ticker_ev,benchmark_ev,actions):
    parent_hash=canonical_sha256(decision)
    series=observation_series_id(decision["decision_id"],run["payload_sha256"],parent_hash)
    cohort=classify_cohort(decision["terminal_reason"],decision["feature_coverage"])
    record={"schema_version":SCHEMA_VERSION,"checkpoint_id":checkpoint_id(series,horizon),
      "observation_series_id":series,"decision_id":decision["decision_id"],"parent_run_id":run["run_id"],
      "parent_payload_sha256":run["payload_sha256"],"parent_decision_sha256":parent_hash,
      "ticker":decision["ticker"],"resolved_provider_symbol":ticker_ev["provider_symbol"],
      "issuer_identity_status":ticker_ev["issuer_identity_status"],"terminal_reason":decision["terminal_reason"],
      "decision_class":decision["decision_class"],"feature_coverage":decision["feature_coverage"],
      "decision_cutoff_at":run["scan_generated_at"],"entry_session":window[0],"checkpoint_session":window[-1],
      "horizon_sessions":horizon,"observer_captured_at":captured,"status":"observed",
      "terminal_unobservable_reason":None,"entry_feasibility":"feasible_next_session_open",
      "observer_model_version":OBSERVER_MODEL_VERSION,"metric_model_version":METRIC_MODEL_VERSION,
      "benchmark_model_version":BENCHMARK_MODEL_VERSION,"calendar_model_version":CALENDAR_MODEL_VERSION,
      "calendar_schedule_sha256":checkpoint_calendar_sha256(schedule,run["scan_generated_at"],horizon),
      "corporate_action_policy_version":CORPORATE_ACTION_POLICY_VERSION,
      "sampling_policy_version":SAMPLING_POLICY_VERSION,"return_basis":RETURN_BASIS,
      "benchmark_symbol":BENCHMARK_SYMBOL,"cohort":cohort,
      "atr_compatibility_status":"unavailable_phase1_adjustment_basis","ticker_evidence":_sanitized_market(ticker_ev),
      "benchmark_evidence":_sanitized_market(benchmark_ev),"corporate_action_evidence":actions}
    record.update({field:None for field in PRICE_FIELDS})
    return record

def build_checkpoint(parent_run,parent_decision,horizon,schedule,evidence,observer_captured_at):
    decision=_parent_context(parent_run,parent_decision)
    if horizon not in HORIZONS: raise ValueError("unsupported horizon")

    captured_dt=_timestamp(observer_captured_at,"observer_captured_at")
    window=[row["session_date"] for row in checkpoint_schedule_slice(
        schedule,parent_run["scan_generated_at"],horizon)]
    entry=window[0]; checkpoint=window[-1]
    if not checkpoint_due(schedule,checkpoint,captured_dt): raise ObservationPending("not_due")
    if not isinstance(evidence,dict) or set(evidence)!={"ticker_evidence","benchmark_evidence","corporate_action_evidence"}:
        raise ValueError("checkpoint evidence must contain exact envelopes")
    finalized=_finalized_at(schedule,checkpoint)
    ticker_ev=evidence["ticker_evidence"]; benchmark_ev=evidence["benchmark_evidence"]
    identity=ticker_ev.get("issuer_identity_status") if isinstance(ticker_ev,dict) else None
    if identity=="pending": raise ObservationPending("pending_identity_resolution")
    if (isinstance(ticker_ev,dict) and ticker_ev.get("provider_symbol")!=decision["ticker"] and
            ticker_ev.get("symbol_resolution_status")!="resolved_alias"):
        raise ObservationPending("pending_identity_resolution")
    terminal_identity=IDENTITY_TERMINAL.get(identity)
    try: ticker_bars=validate_market_evidence(ticker_ev,window,finalized,observer_captured_at,
                                               historical_symbol=decision["ticker"],decision_cutoff_at=parent_run["scan_generated_at"])
    except ObservationPending as exc: raise ObservationPending("pending_incomplete_ticker_coverage") from exc
    except InvalidOHLC as exc: raise ObservationPending("pending_source_retry") from exc
    try: benchmark_bars=validate_market_evidence(benchmark_ev,window,finalized,observer_captured_at,
                                                  historical_symbol=BENCHMARK_SYMBOL,decision_cutoff_at=parent_run["scan_generated_at"])
    except ObservationPending as exc: raise ObservationPending("pending_incomplete_benchmark_coverage") from exc
    except InvalidOHLC as exc: raise ObservationPending("pending_source_retry") from exc
    if benchmark_ev["provider_symbol"]!=BENCHMARK_SYMBOL: raise ValueError("benchmark provider symbol must be SPY")
    if benchmark_ev["issuer_identity_status"]!="matched":
        raise ObservationPending("pending_identity_resolution" if benchmark_ev["issuer_identity_status"] in {"pending","unresolved"} else "pending_source_retry")
    if ticker_ev["adjustment_basis"]!=benchmark_ev["adjustment_basis"]: raise ValueError("adjustment bases differ")
    actions=sanitize_corporate_action_evidence(evidence["corporate_action_evidence"],window,finalized,observer_captured_at,
                                                ticker_symbol=ticker_ev["provider_symbol"],ticker_identity=ticker_ev["issuer_identity_status"],
                                                ticker_identity_id=ticker_ev["issuer_identity_id"],benchmark_identity_id=benchmark_ev["issuer_identity_id"])
    record=_base_record(parent_run,decision,horizon,schedule,window,observer_captured_at,
                        ticker_ev,benchmark_ev,actions)
    if terminal_identity: return _terminal(record,terminal_identity)
    if ticker_ev["missing_sessions"]:
        return _terminal(record,"confirmed_missing_entry_bar" if entry in ticker_ev["missing_sessions"] else "confirmed_missing_ticker_window_bar")
    if benchmark_ev["missing_sessions"]: return _terminal(record,"confirmed_missing_benchmark_bar")
    if actions["coverage_status"]=="confirmed_split_in_window": return _terminal(record,"confirmed_split_in_window")
    if [r["session_date"] for r in ticker_bars]!=window or [r["session_date"] for r in benchmark_bars]!=window:
        raise ValueError("bar windows do not equal exact schedule sessions")
    p0=float(ticker_bars[0]["open"]); close=float(ticker_bars[-1]["close"])
    high=float(max(r["high"] for r in ticker_bars)); low=float(min(r["low"] for r in ticker_bars))
    b0=float(benchmark_bars[0]["open"]); bclose=float(benchmark_bars[-1]["close"])
    atr=None
    record.update({"entry_price":p0,"checkpoint_close":close,"window_high":high,"window_low":low,
      "forward_return":close/p0-1,"mfe_return":high/p0-1,"mae_return":low/p0-1,
      "atr_at_decision":atr,"atr_normalized_return":None if atr is None else (close-p0)/atr,
      "atr_normalized_mfe":None if atr is None else (high-p0)/atr,
      "atr_normalized_mae":None if atr is None else (low-p0)/atr,
      "benchmark_entry_price":b0,"benchmark_checkpoint_close":bclose,
      "benchmark_return":bclose/b0-1,"excess_return":close/p0-1-(bclose/b0-1)})
    record["payload_sha256"]=payload_sha256(record)
    validate_observation(record,parent_run,decision,schedule)
    return record

def _validate_action_record(actions,window,finalized,captured,*,ticker_symbol,ticker_identity,ticker_identity_id,benchmark_identity_id):
    if not isinstance(actions,dict) or set(actions)!=ACTION_RECORD_KEYS:
        raise ValueError("corporate action record fields invalid")
    claimed=actions["evidence_sha256"]; _hash(claimed,"evidence_sha256")
    payload={k:v for k,v in actions.items() if k!="evidence_sha256"}
    try:
        sanitized=sanitize_corporate_action_evidence(payload,window,finalized,captured,
            ticker_symbol=ticker_symbol,ticker_identity=ticker_identity,ticker_identity_id=ticker_identity_id,
            benchmark_identity_id=benchmark_identity_id)
    except ObservationPending as exc:
        raise ValueError("stored corporate action identity is invalid") from exc
    if sanitized!=actions or claimed!=canonical_sha256(payload):
        raise ValueError("corporate action evidence hash mismatch")

def validate_observation_structural(record):
    if not isinstance(record,dict) or set(record)!=OBSERVATION_KEYS:
        raise ValueError("observation must contain exact top-level schema")
    if record["schema_version"]!=SCHEMA_VERSION or record["status"] not in {"observed","terminally_unobservable"}:
        raise ValueError("invalid observation status/version")
    versions={"observer_model_version":OBSERVER_MODEL_VERSION,"metric_model_version":METRIC_MODEL_VERSION,
      "benchmark_model_version":BENCHMARK_MODEL_VERSION,"calendar_model_version":CALENDAR_MODEL_VERSION,
      "corporate_action_policy_version":CORPORATE_ACTION_POLICY_VERSION,
      "sampling_policy_version":SAMPLING_POLICY_VERSION,"return_basis":RETURN_BASIS,"benchmark_symbol":BENCHMARK_SYMBOL}
    if any(record[k]!=v for k,v in versions.items()): raise ValueError("observation model version mismatch")
    for field in ("parent_payload_sha256","parent_decision_sha256","calendar_schedule_sha256","payload_sha256"):
        _hash(record[field],field)
    if record["payload_sha256"]!=payload_sha256(record): raise ValueError("observation payload hash mismatch")
    if not isinstance(record["checkpoint_id"],str) or not re.fullmatch(r"observation-checkpoint-[0-9a-f]{24}",record["checkpoint_id"]): raise ValueError("invalid checkpoint_id")
    if not isinstance(record["observation_series_id"],str) or not re.fullmatch(r"observation-series-[0-9a-f]{24}",record["observation_series_id"]): raise ValueError("invalid observation_series_id")
    if not isinstance(record["decision_id"],str) or not record["decision_id"]: raise ValueError("invalid decision_id")
    if _number(record["horizon_sessions"],"horizon_sessions",integer=True) not in HORIZONS: raise ValueError("invalid horizon")

    if record["cohort"] not in COHORTS: raise ValueError("invalid cohort")
    if record["atr_compatibility_status"]!="unavailable_phase1_adjustment_basis": raise ValueError("invalid ATR compatibility status")
    _timestamp(record["observer_captured_at"],"observer_captured_at")
    _timestamp(record["decision_cutoff_at"],"decision_cutoff_at")
    _session(record["entry_session"],"entry_session"); _session(record["checkpoint_session"],"checkpoint_session")
    for field in ("ticker_evidence","benchmark_evidence"):
        envelope=record[field]
        if not isinstance(envelope,dict) or set(envelope)!=MARKET_RECORD_KEYS: raise ValueError(f"{field} has invalid fields")
        for name in ("provider","adapter_version","provider_symbol"): _string(envelope[name],f"{field}.{name}")
        if envelope["issuer_identity_status"] not in IDENTITY_STATES: raise ValueError(f"{field} has invalid identity")
        _identity_id(envelope["issuer_identity_id"],f"{field}.issuer_identity_id")
        _string(envelope["parent_symbol"],f"{field}.parent_symbol")
        if envelope["symbol_resolution_status"] not in {"same_symbol","resolved_alias"}: raise ValueError(f"{field} has invalid resolution")
        if envelope["symbol_resolution_effective_session"] is not None: _session(envelope["symbol_resolution_effective_session"],f"{field}.symbol_resolution_effective_session")
        if envelope["symbol_resolution_sha256"] is not None: _hash(envelope["symbol_resolution_sha256"],f"{field}.symbol_resolution_sha256")
        if envelope["adjustment_basis"]!=ADJUSTMENT_BASIS: raise ValueError(f"{field} adjustment basis mismatch")
        _timestamp(envelope["fetched_at"],f"{field}.fetched_at")
        start=_session(envelope["requested_start_session"],f"{field}.requested_start_session")
        end=_session(envelope["requested_end_session"],f"{field}.requested_end_session")
        if start>end: raise ValueError(f"{field} bounds are reversed")
        successful=_validate_sessions(envelope["successful_sessions"],f"{field}.successful_sessions")
        missing=_validate_sessions(envelope["missing_sessions"],f"{field}.missing_sessions")
        if set(successful)&set(missing): raise ValueError(f"{field} session partitions overlap")
        _hash(envelope["raw_response_sha256"],f"{field}.raw_response_sha256")
        _hash(envelope["canonical_bars_sha256"],f"{field}.canonical_bars_sha256")
    actions=record["corporate_action_evidence"]
    if not isinstance(actions,dict) or set(actions)!=ACTION_RECORD_KEYS: raise ValueError("corporate action record fields invalid")
    _hash(actions["evidence_sha256"],"evidence_sha256")
    for group in ("ticker_sources","benchmark_sources"):
        if not isinstance(actions[group],list) or len(actions[group])!=2 or any(not isinstance(source,dict) or set(source)!=ACTION_SOURCE_KEYS for source in actions[group]):
            raise ValueError("corporate action source fields invalid")
    if record["resolved_provider_symbol"]!=record["ticker_evidence"]["provider_symbol"] or record["issuer_identity_status"]!=record["ticker_evidence"]["issuer_identity_status"]:
        raise ValueError("top-level instrument identity differs from evidence")
    if record["benchmark_evidence"]["provider_symbol"]!=BENCHMARK_SYMBOL: raise ValueError("benchmark provider symbol must be SPY")
    if record["status"]=="terminally_unobservable":
        if record["terminal_unobservable_reason"] not in TERMINAL_REASONS or record["entry_feasibility"]!="terminally_unobservable" or any(record[f] is not None for f in PRICE_FIELDS):
            raise ValueError("terminal row carries metrics or invalid reason")
    else:
        if record["terminal_unobservable_reason"] is not None or record["entry_feasibility"]!="feasible_next_session_open":
            raise ValueError("observed terminal fields invalid")
        levels={"entry_price","checkpoint_close","window_high","window_low","benchmark_entry_price","benchmark_checkpoint_close"}
        for field in levels: _number(record[field],field,positive=True)
        for field in PRICE_FIELDS-levels-{"atr_at_decision","atr_normalized_return","atr_normalized_mfe","atr_normalized_mae"}: _number(record[field],field)
        if any(record[f] is not None for f in ("atr_at_decision","atr_normalized_return","atr_normalized_mfe","atr_normalized_mae")):
            raise ValueError("ATR metrics unavailable without Phase 1 adjustment basis")

def validate_observation(record,parent_run=None,parent_decision=None,schedule=None):
    validate_observation_structural(record)
    if schedule is not None:
        window=[row["session_date"] for row in checkpoint_schedule_slice(
            schedule,record["decision_cutoff_at"],record["horizon_sessions"])]
        entry=window[0]
        if record["entry_session"]!=entry or record["checkpoint_session"]!=window[-1]: raise ValueError("checkpoint schedule mismatch")
        if record["calendar_schedule_sha256"]!=checkpoint_calendar_sha256(schedule,record["decision_cutoff_at"],record["horizon_sessions"]): raise ValueError("calendar hash mismatch")
        finalized=_finalized_at(schedule,window[-1])
        try: validate_market_evidence(record["ticker_evidence"],window,finalized,record["observer_captured_at"],record=True,
                                      historical_symbol=record["ticker"],decision_cutoff_at=record["decision_cutoff_at"])
        except ObservationPending as exc: raise ValueError("stored ticker partition incomplete") from exc
        try: validate_market_evidence(record["benchmark_evidence"],window,finalized,record["observer_captured_at"],record=True,
                                      historical_symbol=BENCHMARK_SYMBOL,decision_cutoff_at=record["decision_cutoff_at"])
        except ObservationPending as exc: raise ValueError("stored benchmark partition incomplete") from exc
        _validate_action_record(record["corporate_action_evidence"],window,finalized,record["observer_captured_at"],
            ticker_symbol=record["resolved_provider_symbol"],ticker_identity=record["issuer_identity_status"],
            ticker_identity_id=record["ticker_evidence"]["issuer_identity_id"],
            benchmark_identity_id=record["benchmark_evidence"]["issuer_identity_id"])
        ticker_missing=record["ticker_evidence"]["missing_sessions"]
        benchmark_missing=record["benchmark_evidence"]["missing_sessions"]
        action_status=record["corporate_action_evidence"]["coverage_status"]
        identity_reason=IDENTITY_TERMINAL.get(record["issuer_identity_status"])
        evidenced_reason=(identity_reason or
          ("confirmed_missing_entry_bar" if window[0] in ticker_missing else None) or
          ("confirmed_missing_ticker_window_bar" if ticker_missing else None) or
          ("confirmed_missing_benchmark_bar" if benchmark_missing else None) or
          ("confirmed_split_in_window" if action_status=="confirmed_split_in_window" else None))
        if record["status"]=="observed" and (evidenced_reason or record["issuer_identity_status"]!="matched" or action_status!="clear"):
            raise ValueError("observed row conflicts with bounded evidence")
        if record["status"]=="terminally_unobservable" and record["terminal_unobservable_reason"]!=evidenced_reason:
            raise ValueError("terminal reason conflicts with bounded evidence")
    if parent_run is not None or parent_decision is not None:
        if parent_run is None or parent_decision is None or schedule is None:
            raise ValueError("parent-aware validation requires run, decision, and schedule")
        decision=_parent_context(parent_run,parent_decision); parent_hash=canonical_sha256(decision)
        series=observation_series_id(decision["decision_id"],parent_run["payload_sha256"],parent_hash)
        expected={"decision_id":decision["decision_id"],"parent_run_id":parent_run["run_id"],
          "parent_payload_sha256":parent_run["payload_sha256"],"parent_decision_sha256":parent_hash,
          "ticker":decision["ticker"],"terminal_reason":decision["terminal_reason"],
          "decision_class":decision["decision_class"],"feature_coverage":decision["feature_coverage"],
          "decision_cutoff_at":parent_run["scan_generated_at"],"observation_series_id":series,
          "checkpoint_id":checkpoint_id(series,record["horizon_sessions"]),
          "cohort":classify_cohort(decision["terminal_reason"],decision["feature_coverage"])}
        if any(record[k]!=v for k,v in expected.items()): raise ValueError("observation parent provenance mismatch")
        _validate_symbol_resolution(record["ticker_evidence"],decision["ticker"],parent_run["scan_generated_at"],record["entry_session"])
        if record["atr_at_decision"] is not None: raise ValueError("ATR provenance mismatch")
    if record["status"]=="observed":
        p0=record["entry_price"]; close=record["checkpoint_close"]; high=record["window_high"]; low=record["window_low"]
        b0=record["benchmark_entry_price"]; bclose=record["benchmark_checkpoint_close"]
        if not low<=min(p0,close)<=max(p0,close)<=high: raise ValueError("observation price extrema are invalid")
        expected_metrics={"forward_return":close/p0-1,"mfe_return":high/p0-1,"mae_return":low/p0-1,
          "benchmark_return":bclose/b0-1,"excess_return":close/p0-1-(bclose/b0-1)}
        expected_metrics.update({"atr_normalized_return":None,"atr_normalized_mfe":None,"atr_normalized_mae":None})
        if any(record[field]!=value for field,value in expected_metrics.items()):
            raise ValueError("observation metric arithmetic mismatch")


PENDING_KEYS={"decision_id","horizon_sessions","reason"}
SUMMARY_KEYS={"schema_version","observer_model_version","sampling_policy_version","generated_at",
 "expected_checkpoint_count","immutable_checkpoint_count","observed_count","terminally_unobservable_count",
 "transient_count","status_counts","terminal_reason_counts","transient_reason_counts","cohort_counts",
 "analysis_eligible_count","sampling_policy","sampled_run_ids","pending_checkpoints"}

def pending_checkpoint(decision_id,horizon,reason):
    if (not isinstance(decision_id,str) or not DECISION_ID_RE.fullmatch(decision_id) or
        type(horizon) is not int or horizon not in HORIZONS or
        not isinstance(reason,str) or reason not in PENDING_REASONS):
        raise ValueError("invalid pending checkpoint")
    return {"decision_id":decision_id,"horizon_sessions":horizon,"reason":reason}

def collect_observations(runs,schedule,evidence_by_checkpoint,observer_captured_at,existing_observations=()):
    """Build every due checkpoint and retain transient states only in latest output."""
    _timestamp(observer_captured_at,"observer_captured_at"); validate_schedule(schedule)
    if not isinstance(runs,list) or not isinstance(evidence_by_checkpoint,dict) or not isinstance(existing_observations,(list,tuple)):
        raise ValueError("collector inputs are invalid")
    parent_map={}
    for run in runs:
        reliability_decisions.validate_decision_run(run)
        for decision in run["decisions"]:
            if decision["decision_id"] in parent_map: raise ValueError("duplicate parent decision_id")
            parent_map[decision["decision_id"]]=(run,decision)
    completed={}; completed_ids=set()
    for record in existing_observations:
        parent=parent_map.get(record.get("decision_id") if isinstance(record,dict) else None)
        if parent is None: raise ValueError("existing observation has foreign parent")
        validate_observation(record,*parent,schedule)
        key=(record["decision_id"],record["horizon_sessions"])
        if key in completed: raise ValueError("duplicate or conflicting existing logical checkpoint")
        if record["checkpoint_id"] in completed_ids: raise ValueError("duplicate existing checkpoint_id")
        completed[key]=record; completed_ids.add(record["checkpoint_id"])
    records=[]; pending=[]
    for run in runs:
        reliability_decisions.validate_decision_run(run)
        for decision in run["decisions"]:
            _parent_context(run,decision)
            series=observation_series_id(decision["decision_id"],run["payload_sha256"],canonical_sha256(decision))
            for horizon in HORIZONS:
                if (decision["decision_id"],horizon) in completed: continue
                try:
                    window=[row["session_date"] for row in checkpoint_schedule_slice(
                        schedule,run["scan_generated_at"],horizon)]
                except ObservationPending as exc:
                    pending.append(pending_checkpoint(decision["decision_id"],horizon,str(exc))); continue
                checkpoint=checkpoint_id(series,horizon)
                if not checkpoint_due(schedule,window[-1],observer_captured_at):
                    pending.append(pending_checkpoint(decision["decision_id"],horizon,"not_due")); continue
                supplied=evidence_by_checkpoint.get(checkpoint)
                if supplied is None:
                    pending.append(pending_checkpoint(decision["decision_id"],horizon,"pending_source_retry")); continue
                if isinstance(supplied,str):
                    pending.append(pending_checkpoint(decision["decision_id"],horizon,supplied)); continue
                try:
                    records.append(build_checkpoint(run,decision,horizon,schedule,supplied,observer_captured_at))
                except ObservationPending as exc:
                    pending.append(pending_checkpoint(decision["decision_id"],horizon,str(exc)))
    _validate_series_identity_continuity(list(existing_observations)+records)
    summary=build_latest_summary(list(existing_observations)+records,pending,runs,schedule,generated_at=observer_captured_at)
    return records,pending,summary

def build_latest_summary(observations,pending,runs,schedule,*,generated_at):
    generated=_timestamp(generated_at,"generated_at")
    parent_map={}
    for run in runs:
        reliability_decisions.validate_decision_run(run)
        for decision in run["decisions"]:
            if decision["decision_id"] in parent_map: raise ValueError("duplicate parent decision_id")
            parent_map[decision["decision_id"]]=(run,decision)
    if any(generated<_timestamp(run[field],field) for run in runs for field in ("scan_generated_at","captured_at")):
        raise ValueError("generated_at predates a parent run")
    sampled=sample_runs_by_decision_session(runs,schedule); sampled_ids=set(sampled.values())
    logical=set(); seen=set()
    for decision_id in parent_map:
        logical.update((decision_id,horizon) for horizon in HORIZONS)
    for record in observations:
        parent=parent_map.get(record.get("decision_id"))
        if parent is None: raise ValueError("observation parent is absent from latest summary inputs")
        validate_observation(record,*parent,schedule)
        if generated<_timestamp(record["observer_captured_at"],"observer_captured_at"):
            raise ValueError("generated_at predates an immutable observation")
        key=(record["decision_id"],record["horizon_sessions"])
        if key in seen: raise ValueError("duplicate logical checkpoint in latest summary")
        seen.add(key)
    _validate_series_identity_continuity(observations)
    for item in pending:
        if (not isinstance(item,dict) or set(item)!=PENDING_KEYS or
            not isinstance(item["decision_id"],str) or not DECISION_ID_RE.fullmatch(item["decision_id"]) or
            type(item["horizon_sessions"]) is not int or item["horizon_sessions"] not in HORIZONS or
            not isinstance(item["reason"],str) or item["reason"] not in PENDING_REASONS):
            raise ValueError("invalid pending summary item")
        key=(item["decision_id"],item["horizon_sessions"])
        if key not in logical or key in seen: raise ValueError("pending checkpoint is duplicate or has no parent")
        seen.add(key)
    if seen!=logical: raise ValueError("latest summary must account for every logical checkpoint")
    pending_rows=sorted(copy.deepcopy(pending),key=lambda item:(item["decision_id"],item["horizon_sessions"]))
    statuses=Counter(r["status"] for r in observations)
    summary={"schema_version":SCHEMA_VERSION,"observer_model_version":OBSERVER_MODEL_VERSION,
      "sampling_policy_version":SAMPLING_POLICY_VERSION,"generated_at":generated_at,
      "expected_checkpoint_count":sum(len(r["decisions"])*len(HORIZONS) for r in runs),
      "immutable_checkpoint_count":len(observations),"observed_count":statuses["observed"],
      "terminally_unobservable_count":statuses["terminally_unobservable"],"transient_count":len(pending_rows),
      "status_counts":{key:statuses[key] for key in ("observed","terminally_unobservable")},
      "terminal_reason_counts":{key:sum(r["terminal_unobservable_reason"]==key for r in observations) for key in sorted(TERMINAL_REASONS)},
      "transient_reason_counts":{key:sum(p["reason"]==key for p in pending_rows) for key in sorted(PENDING_REASONS)},
      "cohort_counts":{key:sum(r["cohort"]==key for r in observations) for key in sorted(COHORTS)},
      "analysis_eligible_count":sum(primary_analysis_eligible(
          r["cohort"],r["parent_run_id"] in sampled_ids,r["status"]) for r in observations),
      "sampling_policy":"latest scan_generated_at per XNYS decision session; run_id tie-break",
      "sampled_run_ids":sorted(sampled.values()),"pending_checkpoints":pending_rows}
    validate_latest_summary(summary)
    return summary

def validate_latest_summary(summary):
    if not isinstance(summary,dict) or set(summary)!=SUMMARY_KEYS: raise ValueError("latest summary must contain exact keys")
    if summary["schema_version"]!=SCHEMA_VERSION or summary["observer_model_version"]!=OBSERVER_MODEL_VERSION or summary["sampling_policy_version"]!=SAMPLING_POLICY_VERSION:
        raise ValueError("latest summary version mismatch")
    _timestamp(summary["generated_at"],"generated_at")
    pending=summary["pending_checkpoints"]
    if not isinstance(pending,list): raise ValueError("pending checkpoints must be a list")
    pending_keys=[]
    for item in pending:
        if not isinstance(item,dict) or set(item)!=PENDING_KEYS:
            raise ValueError("pending checkpoint row is invalid")
        if not isinstance(item["decision_id"],str) or not DECISION_ID_RE.fullmatch(item["decision_id"]):
            raise ValueError("pending checkpoint row is invalid")
        if type(item["horizon_sessions"]) is not int or item["horizon_sessions"] not in HORIZONS:
            raise ValueError("pending checkpoint row is invalid")
        if not isinstance(item["reason"],str) or item["reason"] not in PENDING_REASONS:
            raise ValueError("pending checkpoint row is invalid")
        pending_keys.append((item["decision_id"],item["horizon_sessions"]))
    if pending_keys!=sorted(pending_keys) or len(pending_keys)!=len(set(pending_keys)):
        raise ValueError("pending checkpoints must be sorted and unique")
    for field in ("expected_checkpoint_count","immutable_checkpoint_count","observed_count","terminally_unobservable_count","transient_count","analysis_eligible_count"):
        if type(summary[field]) is not int or summary[field]<0: raise ValueError("latest counts must be nonnegative integers")
    exact=(("status_counts",{"observed","terminally_unobservable"}),
           ("terminal_reason_counts",TERMINAL_REASONS),("transient_reason_counts",PENDING_REASONS),("cohort_counts",COHORTS))
    for field,keys in exact:
        value=summary[field]
        if not isinstance(value,dict) or set(value)!=set(keys) or any(type(v) is not int or v<0 for v in value.values()):
            raise ValueError(f"{field} is invalid")
    if not isinstance(summary["sampled_run_ids"],list) or summary["sampled_run_ids"]!=sorted(set(summary["sampled_run_ids"])):
        raise ValueError("sampled run IDs invalid")
    if summary["sampling_policy"]!="latest scan_generated_at per XNYS decision session; run_id tie-break": raise ValueError("sampling policy text invalid")
    if summary["immutable_checkpoint_count"]!=summary["observed_count"]+summary["terminally_unobservable_count"]:
        raise ValueError("immutable checkpoint denominator mismatch")
    if summary["expected_checkpoint_count"]!=summary["immutable_checkpoint_count"]+summary["transient_count"]:
        raise ValueError("expected checkpoint denominator mismatch")
    if summary["status_counts"]["observed"]!=summary["observed_count"] or summary["status_counts"]["terminally_unobservable"]!=summary["terminally_unobservable_count"]:
        raise ValueError("status counts mismatch")
    if sum(summary["terminal_reason_counts"].values())!=summary["terminally_unobservable_count"] or sum(summary["transient_reason_counts"].values())!=summary["transient_count"]:
        raise ValueError("reason counts mismatch")
    pending_reasons=Counter(item["reason"] for item in pending)
    expected_pending_reasons={key:pending_reasons[key] for key in sorted(PENDING_REASONS)}
    if summary["transient_count"]!=len(pending) or summary["transient_reason_counts"]!=expected_pending_reasons:
        raise ValueError("pending checkpoint reason counts mismatch")
    if sum(summary["cohort_counts"].values())!=summary["immutable_checkpoint_count"] or summary["analysis_eligible_count"]>summary["observed_count"]:
        raise ValueError("cohort counts mismatch")

def _complete_parent_universe(parents):
    if not isinstance(parents,list): raise ValueError("parents must be a list")
    parent_map={}; runs={}; supplied=[]
    for run,decision in parents:
        _parent_context(run,decision)
        decision_id=decision["decision_id"]
        if decision_id in parent_map: raise ValueError("duplicate parent decision_id")
        parent_map[decision_id]=(run,decision); supplied.append(decision_id)
        prior=runs.setdefault(run["run_id"],run)
        if prior!=run: raise ValueError("conflicting parent run payload")
    expected=[decision["decision_id"] for run in runs.values() for decision in run["decisions"]]
    if sorted(supplied)!=sorted(expected): raise ValueError("parents must contain every decision of each complete parent run exactly once")
    return parent_map,list(runs.values())

def _validate_summary_against_universe(summary,observations,runs,schedule,*,label="summary",complete=True):
    validate_latest_summary(summary)
    _validate_series_identity_continuity(observations)
    parent_by_decision={decision["decision_id"]:run for run in runs for decision in run["decisions"]}
    immutable_keys=[(row["decision_id"],row["horizon_sessions"]) for row in observations]
    if len(immutable_keys)!=len(set(immutable_keys)):
        raise ValueError(f"{label} has duplicate immutable logical checkpoints")
    pending_keys=[(row["decision_id"],row["horizon_sessions"]) for row in summary["pending_checkpoints"]]
    immutable_set,pending_set=set(immutable_keys),set(pending_keys)
    if immutable_set&pending_set:
        raise ValueError(f"{label} overlaps immutable and pending logical checkpoints")
    represented={decision_id for decision_id,_horizon in immutable_set|pending_set}
    if any(decision_id not in parent_by_decision for decision_id in represented):
        raise ValueError(f"{label} contains a checkpoint outside the parent universe")
    expected_decisions=set(parent_by_decision) if complete else represented
    expected_keys={(decision_id,horizon) for decision_id in expected_decisions for horizon in HORIZONS}
    if immutable_set|pending_set!=expected_keys:
        raise ValueError(f"{label} has missing or extra logical checkpoints")
    represented_runs={parent_by_decision[decision_id]["run_id"] for decision_id in represented}
    complete_run_decisions={decision["decision_id"] for run in runs if run["run_id"] in represented_runs for decision in run["decisions"]}
    if complete_run_decisions!=represented:
        raise ValueError(f"{label} does not represent complete parent runs")
    relevant_runs=[run for run in runs if run["run_id"] in represented_runs]
    generated=_timestamp(summary["generated_at"],"generated_at")
    if any(generated<_timestamp(row["observer_captured_at"],"observer_captured_at") for row in observations):
        raise ValueError(f"{label} generated_at predates an immutable observation")
    if any(generated<_timestamp(run[field],field) for run in relevant_runs for field in ("scan_generated_at","captured_at")):
        raise ValueError(f"{label} generated_at predates a parent run")
    statuses=Counter(row["status"] for row in observations)
    sampled=sorted(sample_runs_by_decision_session(relevant_runs,schedule).values())
    checks={"expected_checkpoint_count":len(expected_keys),"immutable_checkpoint_count":len(observations),
      "observed_count":statuses["observed"],"terminally_unobservable_count":statuses["terminally_unobservable"],
      "transient_count":len(pending_keys),"analysis_eligible_count":sum(primary_analysis_eligible(
          row["cohort"],row["parent_run_id"] in set(sampled),row["status"]) for row in observations),
      "sampled_run_ids":sampled,
      "status_counts":{key:statuses[key] for key in ("observed","terminally_unobservable")},
      "terminal_reason_counts":{key:sum(row["terminal_unobservable_reason"]==key for row in observations) for key in sorted(TERMINAL_REASONS)},
      "transient_reason_counts":{key:sum(row["reason"]==key for row in summary["pending_checkpoints"]) for key in sorted(PENDING_REASONS)},
      "cohort_counts":{key:sum(row["cohort"]==key for row in observations) for key in sorted(COHORTS)}}
    if any(summary[key]!=value for key,value in checks.items()):
        raise ValueError(f"{label} does not match ledger and parent universe")

def assert_private_path(path):
    public_roots={"web","www","public","public_html","htdocs"}
    if public_roots & {part.lower() for part in Path(path).resolve(strict=False).parts}:
        raise ValueError("Phase 2 artifacts must remain private")

def paths_alias(first,second):
    first,second=Path(first),Path(second)
    if first.resolve(strict=False)==second.resolve(strict=False): return True
    try: return os.path.samefile(first,second)
    except FileNotFoundError: return False

def _fsync_directory(directory):
    descriptor=os.open(directory,os.O_RDONLY)
    try: os.fsync(descriptor)
    finally: os.close(descriptor)

def load_observations(path):
    path=Path(path)
    if not path.exists(): return []
    records=[]; seen=set()
    for line_number,raw in enumerate(path.read_text().splitlines(),1):
        if not raw.strip(): continue
        try: record=strict_json_loads(raw); validate_observation_structural(record)
        except (json.JSONDecodeError,ValueError) as exc:
            raise ValueError(f"invalid observation JSON on line {line_number}") from exc
        if record["checkpoint_id"] in seen: raise ValueError("duplicate checkpoint in ledger")
        seen.add(record["checkpoint_id"]); records.append(record)
    _validate_series_identity_continuity(records)
    return records

def _write_latest(path,summary):
    validate_latest_summary(summary); path=Path(path)
    handle=tempfile.NamedTemporaryFile("w",dir=path.parent,prefix=f".{path.name}.",delete=False)
    temporary=Path(handle.name)
    try:
        with handle:
            json.dump(summary,handle,sort_keys=True,separators=(",",":")); handle.write("\n")
            handle.flush(); os.fsync(handle.fileno())
        os.chmod(temporary,0o640); os.replace(temporary,path); os.chmod(path,0o640)
        _fsync_directory(path.parent)
    finally: temporary.unlink(missing_ok=True)

def _restore_file(path,existed,content,mode):
    path=Path(path)
    if not existed:
        path.unlink(missing_ok=True); return
    handle=tempfile.NamedTemporaryFile("wb",dir=path.parent,prefix=f".{path.name}.rollback.",delete=False)
    temporary=Path(handle.name)
    try:
        with handle:
            handle.write(content); handle.flush(); os.fsync(handle.fileno())
        os.chmod(temporary,mode); os.replace(temporary,path)
        try: _fsync_directory(path.parent)
        except OSError: pass
    finally: temporary.unlink(missing_ok=True)

def record_observations(ledger_path,latest_path,records,summary,parents,schedule):
    ledger_path,latest_path=Path(ledger_path),Path(latest_path)
    lock_path=ledger_path.with_suffix(ledger_path.suffix+".lock")
    for path in (ledger_path,latest_path,lock_path): assert_private_path(path)
    destinations=[ledger_path,latest_path,lock_path]
    if any(paths_alias(destinations[i],destinations[j]) for i in range(3) for j in range(i+1,3)):
        raise ValueError("ledger, latest, and lock paths must be distinct")
    validate_latest_summary(summary); validate_schedule(schedule)
    parent_map,parent_runs=_complete_parent_universe(parents)
    for record in records:
        if record["decision_id"] not in parent_map: raise ValueError("parent required for every new checkpoint")
        validate_observation(record,*parent_map[record["decision_id"]],schedule)
    ledger_path.parent.mkdir(parents=True,exist_ok=True)
    if latest_path.parent!=ledger_path.parent: latest_path.parent.mkdir(parents=True,exist_ok=True)
    with lock_path.open("a+") as lock_file:
        os.fchmod(lock_file.fileno(),0o640); fcntl.flock(lock_file.fileno(),fcntl.LOCK_EX)
        try:
            existing=load_observations(ledger_path); by_id={r["checkpoint_id"]:r for r in existing}
            for record in existing:
                if record["decision_id"] not in parent_map: raise ValueError("parent required for every existing checkpoint")
                validate_observation(record,*parent_map[record["decision_id"]],schedule)
            additions=[]
            for record in records:
                old=by_id.get(record["checkpoint_id"])
                if old is not None:
                    if old!=record: raise ValueError("conflicting retry for checkpoint_id")
                else: additions.append(record); by_id[record["checkpoint_id"]]=record
            merged=list(by_id.values())
            _validate_summary_against_universe(summary,merged,parent_runs,schedule)
            latest_existed=latest_path.exists(); latest_bytes=latest_path.read_bytes() if latest_existed else b""
            latest_mode=(latest_path.stat().st_mode&0o777) if latest_existed else 0o640
            if latest_existed:
                try: old_summary=strict_json_loads(latest_bytes.decode()); validate_latest_summary(old_summary)
                except (UnicodeDecodeError,json.JSONDecodeError,ValueError) as exc: raise ValueError("existing latest summary is corrupt") from exc
                _validate_summary_against_universe(old_summary,existing,parent_runs,schedule,label="existing latest summary",complete=False)
                if _timestamp(old_summary["generated_at"],"generated_at")>_timestamp(summary["generated_at"],"generated_at"):
                    if additions: raise ValueError("existing latest summary is newer; refusing stale additions")
                    os.chmod(latest_path,0o640)
                    if ledger_path.exists(): os.chmod(ledger_path,0o640)
                    return False
            ledger_existed=ledger_path.exists(); original_size=ledger_path.stat().st_size if ledger_existed else 0
            try:
                if additions:
                    descriptor=os.open(ledger_path,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o640)
                    with os.fdopen(descriptor,"a") as ledger:
                        os.fchmod(ledger.fileno(),0o640)
                        for record in additions: ledger.write(json.dumps(record,sort_keys=True,separators=(",",":"))+"\n")
                        ledger.flush(); os.fsync(ledger.fileno())
                    if not ledger_existed: _fsync_directory(ledger_path.parent)
                elif ledger_path.exists(): os.chmod(ledger_path,0o640)
                _write_latest(latest_path,summary)
                return bool(additions)
            except Exception:
                if ledger_path.exists() and ledger_path.stat().st_size>original_size:
                    with ledger_path.open("r+b") as ledger:
                        ledger.truncate(original_size); ledger.flush(); os.fsync(ledger.fileno())
                if not ledger_existed: ledger_path.unlink(missing_ok=True)
                _restore_file(latest_path,latest_existed,latest_bytes,latest_mode)
                try: _fsync_directory(ledger_path.parent)
                except OSError: pass
                raise
        finally: fcntl.flock(lock_file.fileno(),fcntl.LOCK_UN)
