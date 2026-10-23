"""Behavior of the live fills_v2, next-open, and structural-blocker scripts.

These tests import the real helper modules. PlanDouble records the calls
update_signal_outcomes makes into next_open_plans, then tearDown reloads that
module so the next test sees the real functions again.
"""
from __future__ import annotations

import importlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, time, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

NEW_YORK = ZoneInfo("America/New_York")
TARGET_MODEL_VERSION = "observed_resistance_v2"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def snapshot(**overrides) -> dict:
    row = {
        "snapshot_id": "test:ABC",
        "ticker": "ABC",
        "generated_at": "2026-08-01T15:00:00+00:00",
        "target_model_version": TARGET_MODEL_VERSION,
        "target1_source": "observed_resistance",
        "observed_resistance_levels": ["110"],
        "lists": ["swing"],
        "entry": "100",
        "stop": "95",
        "target1": "110",
        "target2": "120",
        "r_to_target1": 2.0,
    }
    row.update(overrides)
    return row


class PlanDouble:
    """Records the calls the outcome script makes into next_open_plans."""

    RULE_VERSION = "next_open_v1"
    ACTIVE_STATUSES = frozenset({"pending", "working"})
    FINISHED_STATUSES = frozenset({"target", "stopped", "expired"})

    def __init__(self):
        self.torn = False
        self.events: list[dict] = []
        self.advanced: list[tuple] = []
        self.committed: list[list] = []
        self.appended: list[dict] = []
        self.scored: list[str] = []
        self.order: list[str] = []

    def install(self, module) -> None:
        module.RULE_VERSION = self.RULE_VERSION
        module.ACTIVE_STATUSES = self.ACTIVE_STATUSES
        module.FINISHED_STATUSES = self.FINISHED_STATUSES
        for name in (
            "parse_day",
            "session_open_utc",
            "session_close_utc",
            "has_torn_tail",
            "read_events",
            "apply_events",
            "advance_plan",
            "commit_proposals",
            "score_plan",
            "append_events",
            "book_started_at",
            "plans_section",
            "scoreboard",
        ):
            setattr(module, name, getattr(self, name))

    def parse_day(self, value):
        if not isinstance(value, str):
            return None
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None

    def session_open_utc(self, day: date) -> datetime:
        return datetime.combine(day, time(9, 30), tzinfo=NEW_YORK).astimezone(timezone.utc)

    def session_close_utc(self, day: date) -> datetime:
        return datetime.combine(day, time(16, 0), tzinfo=NEW_YORK).astimezone(timezone.utc)

    def has_torn_tail(self, _path) -> bool:
        return self.torn

    def read_events(self, _path) -> list[dict]:
        return list(self.events)

    def apply_events(self, state, events):
        merged = dict(state)
        for event in events:
            plan = event.get("plan") if isinstance(event, dict) else None
            if isinstance(plan, dict) and plan.get("plan_id"):
                merged[plan["plan_id"]] = plan
        return merged

    def advance_plan(self, plan, bars, at):
        self.order.append("advance")
        self.advanced.append((plan["plan_id"], bars, at))
        return []

    def commit_proposals(self, _state, proposals, at):
        self.order.append("commit")
        copied = [dict(item) for item in proposals]
        self.committed.append(copied)
        made = []
        for proposal in copied:
            plan = dict(proposal)
            plan.setdefault("plan_id", f"made-{proposal.get('ticker')}")
            plan.setdefault("status", "pending")
            made.append({"plan": plan})
        return made, ["LMT"] if copied else []

    def score_plan(self, plan, _spy):
        self.scored.append(plan["plan_id"])
        return {"plan_id": plan["plan_id"], "spy_return_pct": 0.1}

    def append_events(self, _path, events):
        self.appended.append(list(events))

    def book_started_at(self, _events):
        return "2026-08-01T00:00:00+00:00"

    def plans_section(self, _plan_latest):
        return {"marker": "plans"}

    def scoreboard(self, _plans, _outcomes):
        return {"marker": "scoreboard"}


class LiveOutcomeModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.outcomes = load_module("live_outcomes", ROOT / "update_signal_outcomes.py")
        cls.stats = load_module("live_stats", ROOT / "update_pattern_stats.py")

    def tearDown(self):
        import generate_signals
        import next_open_plans
        import reliability_observations

        importlib.reload(next_open_plans)
        self.outcomes.nop = next_open_plans
        self.stats.nop = next_open_plans
        self.stats.STRUCTURAL_BUY_NOTES = generate_signals.STRUCTURAL_BUY_NOTES
        self.outcomes.XNYS_EARLY_CLOSES = reliability_observations.XNYS_EARLY_CLOSES

    def test_fresh_checkout_imports_the_live_scripts(self):
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        script = (
            "import update_signal_outcomes as outcomes\n"
            "import update_pattern_stats as stats\n"
            "assert '2026-11-27' in outcomes.XNYS_EARLY_CLOSES\n"
            "assert stats.STRUCTURAL_BUY_NOTES\n"
            "assert outcomes.nop.RULE_VERSION == stats.nop.RULE_VERSION == 'next_open_atr2_sellby5_v1'\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout, "")
        self.assertEqual(completed.stderr, "")

    def test_fills_v2_breakout_target_stop_gap_and_time_exit(self):
        now = datetime(2026, 8, 10, tzinfo=timezone.utc)
        bars = [
            {"date": "2026-08-02", "open": 99, "high": 101, "low": 98, "close": 100},
            {"date": "2026-08-03", "open": 100, "high": 111, "low": 99, "close": 110},
            {"date": "2026-08-04", "open": 110, "high": 112, "low": 109, "close": 111},
        ]
        hit = self.outcomes.outcome_from_bars(snapshot(), bars, now)
        self.assertEqual(hit["outcome_label"], "target1_hit")
        self.assertEqual(hit["outcome_model_version"], "fills_v2")
        self.assertEqual((hit["fill_price"], hit["exit_price"], hit["realized_r"]), (100.0, 110.0, 2.0))

        stopped = self.outcomes.outcome_from_bars(
            snapshot(snapshot_id="test:STOP"),
            [
                {"date": "2026-08-02", "open": 100, "high": 101, "low": 94, "close": 95},
                {"date": "2026-08-03", "open": 95, "high": 96, "low": 93, "close": 94},
                {"date": "2026-08-04", "open": 94, "high": 97, "low": 92, "close": 93},
            ],
            now,
        )
        self.assertEqual(stopped["outcome_label"], "stopped_out")
        self.assertEqual(stopped["realized_r"], -1.0)

        ambiguous = self.outcomes.outcome_from_bars(
            snapshot(snapshot_id="test:AMB"),
            [
                {"date": "2026-08-02", "open": 99, "high": 111, "low": 94, "close": 100},
                {"date": "2026-08-03", "open": 100, "high": 100, "low": 99, "close": 99},
                {"date": "2026-08-04", "open": 99, "high": 100, "low": 98, "close": 99},
            ],
            now,
        )
        self.assertEqual(ambiguous["outcome_label"], "ambiguous_same_day_touch")
        self.assertIsNone(ambiguous["realized_r"])

        intrabar_stop = [
            {"date": "2026-08-02", "open": 99, "high": 101, "low": 94, "close": 100},
            {"date": "2026-08-03", "open": 100, "high": 100, "low": 99, "close": 99},
            {"date": "2026-08-04", "open": 99, "high": 100, "low": 98, "close": 99},
        ]
        self.assertEqual(
            self.outcomes.outcome_from_bars(snapshot(snapshot_id="test:INTRA"), intrabar_stop, now)["outcome_label"],
            "ambiguous_same_day_touch",
        )

        never = self.outcomes.outcome_from_bars(
            snapshot(snapshot_id="test:NT"),
            [
                {"date": "2026-08-02", "open": 90, "high": 99, "low": 89, "close": 95},
                {"date": "2026-08-03", "open": 95, "high": 99, "low": 93, "close": 98},
                {"date": "2026-08-04", "open": 98, "high": 99, "low": 95, "close": 96},
            ],
            now,
        )
        self.assertEqual(never["outcome_label"], "never_triggered")

        time_exit = self.outcomes.outcome_from_bars(
            snapshot(snapshot_id="test:TIME"),
            [
                {"date": "2026-08-02", "open": 99, "high": 101, "low": 98, "close": 100},
                {"date": "2026-08-03", "open": 100, "high": 103, "low": 99, "close": 102},
                {"date": "2026-08-04", "open": 102, "high": 104, "low": 101, "close": 103},
            ],
            now,
        )
        self.assertEqual((time_exit["outcome_label"], time_exit["exit_price"], time_exit["realized_r"]), ("time_exit", 103.0, 0.6))

        gap_hit = self.outcomes.outcome_from_bars(
            snapshot(snapshot_id="test:GAP", target1="101", observed_resistance_levels=["101"], r_to_target1=0.2),
            [
                {"date": "2026-08-02", "open": 102, "high": 103, "low": 101.5, "close": 102.5},
                {"date": "2026-08-03", "open": 100, "high": 103, "low": 99, "close": 102},
                {"date": "2026-08-04", "open": 102, "high": 104, "low": 101, "close": 103},
            ],
            now,
        )
        self.assertEqual((gap_hit["outcome_label"], gap_hit["exit_price"], gap_hit["realized_r"]), ("target1_hit", 102.0, 0.0))

    def test_extended_pullback_fills_at_the_limit_or_not_at_all(self):
        now = datetime(2026, 8, 10, tzinfo=timezone.utc)
        pullback = snapshot(snapshot_id="test:PULL", setup="Extended momentum", entry="95", stop="90", r_to_target1=3.0)
        above = [
            {"date": "2026-08-02", "open": 99, "high": 101, "low": 98, "close": 100},
            {"date": "2026-08-03", "open": 100, "high": 111, "low": 99, "close": 110},
            {"date": "2026-08-04", "open": 110, "high": 112, "low": 109, "close": 111},
        ]
        self.assertEqual(self.outcomes.outcome_from_bars(pullback, above, now)["outcome_label"], "never_triggered")
        gapped = [
            {"date": "2026-08-02", "open": 89, "high": 96, "low": 88, "close": 95},
            {"date": "2026-08-03", "open": 100, "high": 103, "low": 99, "close": 102},
            {"date": "2026-08-04", "open": 102, "high": 104, "low": 101, "close": 103},
        ]
        self.assertEqual(self.outcomes.outcome_from_bars(pullback, gapped, now)["outcome_label"], "gap_below_stop_no_trade")
        self.assertEqual(self.outcomes.plan_entry_type(pullback), "pullback_limit")
        self.assertEqual(self.outcomes.plan_entry_type(snapshot()), "breakout_stop")

    def test_same_session_signal_stays_pending(self):
        generated = datetime(2026, 8, 3, 15, tzinfo=timezone.utc)
        now = datetime(2026, 8, 3, 19, tzinfo=timezone.utc)
        result = self.outcomes.outcome_from_bars(
            snapshot(generated_at=generated.isoformat()),
            [{"date": "2026-08-03", "open": 100, "high": 111, "low": 94, "close": 110}],
            now,
        )
        self.assertEqual(result["outcome_label"], "open_pending")
        self.assertIn("same-day", result["reason"])

    def test_today_bar_waits_for_the_early_close_settle(self):
        session = date(2026, 11, 27)
        bars = [{"date": session.isoformat(), "open": 1, "high": 2, "low": 1, "close": 2}]
        self.outcomes.XNYS_EARLY_CLOSES = frozenset({session.isoformat()})
        before = datetime.combine(session, time(13, 29), tzinfo=NEW_YORK)
        at_settle = datetime.combine(session, time(13, 30), tzinfo=NEW_YORK)
        self.assertEqual(self.outcomes.completed_bars(bars, before), [])
        self.assertEqual(len(self.outcomes.completed_bars(bars, at_settle)), 1)
        self.outcomes.XNYS_EARLY_CLOSES = frozenset()
        self.assertEqual(self.outcomes.completed_bars(bars, at_settle), [])
        regular = datetime.combine(session, time(16, 30), tzinfo=NEW_YORK)
        self.assertEqual(len(self.outcomes.completed_bars(bars, regular)), 1)

    def test_spy_fields_stay_null_when_a_benchmark_session_is_missing(self):
        now = datetime(2026, 8, 10, tzinfo=timezone.utc)
        bars = [
            {"date": "2026-08-02", "open": 99, "high": 101, "low": 98, "close": 100},
            {"date": "2026-08-03", "open": 100, "high": 111, "low": 99, "close": 110},
            {"date": "2026-08-04", "open": 110, "high": 112, "low": 109, "close": 111},
        ]
        spy = [
            {"date": "2026-08-02", "open": 500, "high": 502, "low": 499, "close": 501},
            {"date": "2026-08-03", "open": 501, "high": 503, "low": 500, "close": 502},
            {"date": "2026-08-04", "open": 502, "high": 504, "low": 501, "close": 503},
        ]
        benchmarked = self.outcomes.outcome_from_bars(snapshot(), bars, now, spy_bars=spy)
        self.assertEqual(benchmarked["window_return_pct"], 12.121)
        self.assertEqual(benchmarked["spy_window_return_pct"], 0.6)
        self.assertEqual(benchmarked["trade_return_pct"], 10.0)
        self.assertEqual(benchmarked["spy_trade_return_pct"], 0.4)
        self.assertEqual(benchmarked["excess_return_pct"], 9.6)
        missing = self.outcomes.outcome_from_bars(snapshot(), bars, now, spy_bars=spy[1:])
        self.assertEqual(missing["window_return_pct"], 12.121)
        self.assertIsNone(missing["spy_window_return_pct"])
        self.assertIsNone(missing["spy_trade_return_pct"])
        self.assertIsNone(missing["excess_return_pct"])

    def test_watch_snapshots_are_not_fetched(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            snapshots = root / "snapshots.jsonl"
            rows = [
                snapshot(snapshot_id="core:ABC", ticker="ABC", lists=["swing"]),
                snapshot(snapshot_id="watch:ZZ", ticker="ZZ", lists=["Watch"]),
            ]
            snapshots.write_text("".join(json.dumps(row) + "\n" for row in rows))
            args = SimpleNamespace(
                now="2026-08-10T00:00:00+00:00",
                snapshots=snapshots,
                outcomes=root / "outcomes.jsonl",
                latest=root / "latest.json",
                results_dir=root,
                limit=0,
                dry_run=False,
            )
            with mock.patch.object(self.outcomes, "fetch_daily_bars", return_value=[]) as fetch:
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(self.outcomes.run(args), 0)
            tickers = [call.args[0] for call in fetch.call_args_list]
            self.assertIn("ABC", tickers)
            self.assertIn("SPY", tickers)
            self.assertNotIn("ZZ", tickers)

    def test_pre_fills_rows_do_not_enter_realized_r_and_triggered_open_window_stays_pending(self):
        legacy = self.stats.bucket_summary("legacy", [
            {"outcome_label": "target1_hit", "r_to_target1": 2.0, "realized_r": 2.0},
            {"outcome_label": "triggered_open_window", "realized_r": 1.0},
        ])
        self.assertEqual(legacy["r_sample_size"], 0)
        self.assertEqual(legacy["pending_sample_size"], 1)
        self.assertEqual(legacy["completed_sample_size"], 1)
        current = self.stats.bucket_summary("current", [
            {"outcome_label": "time_exit", "outcome_model_version": "fills_v2", "realized_r": 0.6},
        ])
        self.assertEqual((current["completed_sample_size"], current["time_exit"], current["avg_realized_r"]), (1, 1, 0.6))

    def test_structural_notes_are_not_a_repairable_single_blocker(self):
        structural = "No BUY recommendation from the setup yet"
        repair = "volume is not strong enough yet"
        self.stats.STRUCTURAL_BUY_NOTES = frozenset({structural})
        stats = self.stats.build_stats([
            {"outcome_label": "open_pending", "quality_blockers": [structural, repair]},
            {"outcome_label": "open_pending", "quality_blockers": [structural]},
            {"outcome_label": "open_pending", "quality_blockers": [repair, "price structure needs repair"]},
            {"outcome_label": "open_pending", "quality_blockers": [f"{repair} (0.80R to first target)"]},
        ])
        buckets = {item["bucket"]: item["sample_size"] for item in stats["sections"]["by_single_blocker"]}
        self.assertEqual(buckets, {repair: 2})

    def test_old_rule_rows_freeze_once_a_next_open_book_starts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            early = snapshot(snapshot_id="early:ABC", ticker="ABC", generated_at="2026-08-04T20:00:00+00:00")
            late = snapshot(snapshot_id="late:DEF", ticker="DEF", generated_at="2026-08-06T20:00:00+00:00")
            (root / "snapshots.jsonl").write_text(json.dumps(early) + "\n" + json.dumps(late) + "\n")
            outcomes = []
            for row in (early, late):
                outcomes.append({
                    "snapshot_id": row["snapshot_id"],
                    "ticker": row["ticker"],
                    "generated_at": row["generated_at"],
                    "target_model_version": TARGET_MODEL_VERSION,
                    "outcome_label": "open_pending",
                    "lists": ["swing"],
                    "horizon_days": 3,
                })
            (root / "outcomes.json").write_text(json.dumps({"outcomes": outcomes}))
            (root / "plans.json").write_text(json.dumps({"book_started_at": "2026-08-05T00:00:00+00:00", "plans": {}}))
            (root / "plan_outcomes.json").write_text(json.dumps({"outcomes": []}))
            out = root / "pattern_stats.json"
            with redirect_stdout(io.StringIO()) as captured:
                code = self.stats.run(SimpleNamespace(
                    snapshots=root / "snapshots.jsonl",
                    outcomes_latest=root / "outcomes.json",
                    plan_latest=root / "plans.json",
                    plan_outcomes=root / "plan_outcomes.json",
                    out=out,
                ))
            self.assertEqual(code, 0)
            payload = json.loads(out.read_text())
            report = json.loads(captured.getvalue())
            self.assertEqual(report["deduped_observation_count"], 2)
            self.assertEqual(payload["overall"]["sample_size"], 1)
            self.assertEqual(payload["old_rules"]["frozen_at"], "2026-08-05T00:00:00+00:00")
            self.assertEqual(payload["plans"]["rule_version"], "next_open_atr2_sellby5_v1")
            self.assertEqual(payload["plans"]["book_started_at"], "2026-08-05T00:00:00+00:00")
            self.assertEqual(payload["plans"]["active"], [])
            self.assertEqual(payload["plans"]["recent"], [])
            self.assertEqual(payload["scoreboard"]["rule_version"], "next_open_atr2_sellby5_v1")
            self.assertEqual(payload["scoreboard"]["verdict"], "too_few_to_judge")
            self.assertEqual(payload["scoreboard"]["finished_count"], 0)

    def test_due_plan_advances_before_a_later_proposal_is_committed(self):
        engine = PlanDouble()
        engine.install(self.outcomes.nop)
        engine.events = [{
            "plan": {
                "plan_id": "p1",
                "status": "pending",
                "ticker": "ABC",
                "buy_day": "2026-08-03",
                "signal_session": "2026-08-02",
            }
        }]
        now = datetime(2026, 8, 4, 1, 0, tzinfo=timezone.utc)
        calls = []

        def fetch(ticker, start, end, asset_class="stocks"):
            calls.append((ticker, start, end, asset_class))
            return {"bars": [{
                "session_date": "2026-08-03",
                "open": 10.0,
                "high": 11.0,
                "low": 9.0,
                "close": 10.5,
            }]}

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            feed = root / "signals.json"
            feed.write_text(json.dumps({"data": {
                "LATE": {"next_open_plan_proposal": {"ticker": "LATE", "buy_day": "2026-08-03", "plan_id": "late"}},
                "NEXT": {"next_open_plan_proposal": {"ticker": "NEXT", "buy_day": "2026-08-05", "plan_id": "next"}},
            }}))
            summary = self.outcomes.update_plan_book(
                feed,
                root / "events.jsonl",
                root / "latest.json",
                root / "outcomes.json",
                now,
                fetch=fetch,
                write=False,
            )
        self.assertEqual(engine.order, ["advance", "commit"])
        self.assertEqual(engine.advanced[0][0], "p1")
        self.assertEqual(calls[0][0], "ABC")
        self.assertEqual(calls[0][1], date(2026, 8, 2))
        self.assertEqual([item["ticker"] for item in engine.committed[0]], ["NEXT"])
        self.assertEqual(summary["errors"]["LATE"], "Buy day already open; plan not made")
        self.assertEqual(summary["made_plan_ids"], ["next"])
        self.assertEqual(engine.appended, [])

    def test_plan_before_its_buy_day_settles_is_not_fetched(self):
        engine = PlanDouble()
        engine.install(self.outcomes.nop)
        engine.events = [{
            "plan": {
                "plan_id": "p1",
                "status": "pending",
                "ticker": "ABC",
                "buy_day": "2026-08-03",
                "signal_session": "2026-08-03",
            }
        }]
        now = datetime.combine(date(2026, 8, 3), time(16, 0), tzinfo=NEW_YORK)

        def fetch(*_args, **_kwargs):
            raise AssertionError("fetched before the buy day settled")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            feed = root / "signals.json"
            feed.write_text(json.dumps({"data": {}}))
            summary = self.outcomes.update_plan_book(
                feed, root / "events.jsonl", root / "latest.json", root / "outcomes.json",
                now, fetch=fetch, write=False,
            )
        self.assertEqual(engine.advanced, [])
        self.assertEqual(summary["active"], 1)
        self.assertNotIn("ABC", summary["errors"])

    def test_torn_tail_is_reported_and_a_finished_plan_is_scored(self):
        engine = PlanDouble()
        engine.install(self.outcomes.nop)
        engine.torn = True
        engine.events = [{
            "plan": {
                "plan_id": "done",
                "status": "target",
                "ticker": "ABC",
                "buy_day": "2026-08-03",
                "fill_session": "2026-08-03",
            }
        }]
        now = datetime(2026, 8, 10, tzinfo=timezone.utc)

        def fetch(ticker, start, end, asset_class="stocks"):
            return {"bars": [{
                "session_date": start.isoformat(),
                "open": 1.0,
                "high": 1.0,
                "low": 1.0,
                "close": 1.0,
            }]}

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "signals.json").write_text(json.dumps({"data": {}}))
            summary = self.outcomes.update_plan_book(
                root / "signals.json",
                root / "events.jsonl",
                root / "latest.json",
                root / "outcomes.json",
                now,
                fetch=fetch,
                write=True,
            )
        self.assertEqual(summary["errors"]["plan_events"], "incomplete last line ignored")
        self.assertEqual(engine.scored, ["done"])
        self.assertEqual(summary["finished"], 1)
        self.assertEqual(len(engine.appended), 1)

    def test_plan_book_error_still_writes_the_outcome_ledger(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            row = snapshot()
            (root / "snapshots.jsonl").write_text(json.dumps(row) + "\n")
            latest = root / "latest.json"
            args = SimpleNamespace(
                now="2026-08-10T00:00:00+00:00",
                snapshots=root / "snapshots.jsonl",
                outcomes=root / "outcomes.jsonl",
                latest=latest,
                results_dir=root,
                limit=0,
                dry_run=False,
                feed=root / "signals.json",
                plan_events=root / "events.jsonl",
                plan_latest=root / "plans.json",
                plan_outcomes=root / "plan_outcomes.json",
            )

            def broken(*_args, **_kwargs):
                raise RuntimeError("disk")

            with mock.patch.object(self.outcomes, "update_plan_book", broken):
                with mock.patch.object(self.outcomes, "fetch_daily_bars", return_value=[]):
                    with redirect_stdout(io.StringIO()) as captured:
                        with redirect_stderr(io.StringIO()) as errors:
                            self.assertEqual(self.outcomes.run(args), 0)
            payload = json.loads(latest.read_text())
            report = json.loads(captured.getvalue())
            self.assertEqual(payload["outcomes"][0]["snapshot_id"], row["snapshot_id"])
            self.assertIn("RuntimeError: disk", errors.getvalue())
            self.assertEqual(report["next_open_plans"]["error"], "RuntimeError: disk")


if __name__ == "__main__":
    unittest.main()
