from __future__ import annotations

import copy
import fcntl
import importlib.util
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = [f"C{i:02d}" for i in range(15)]
ON_DECK = [f"O{i:02d}" for i in range(5)]


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def candidate(ticker: str, lane: str, *, score: int = 70, trap_score: int = 20, active: bool = False, r_to_target1: float = 1.2) -> dict:
    return {
        "company": f"{ticker} Corp",
        "desk_lane": lane,
        "price": "100.00",
        "day": "+2.5%",
        "rel": "1.5x",
        "sector": "software",
        "setup": "Structured test setup",
        "score": score,
        "dayScore": score - 2,
        "swingScore": score + 2,
        "trapScore": trap_score,
        "recClass": "buy" if active else "wait",
        "metrics": {"Trend": 15, "Volume": 12, "Technical": 13},
        "risk_reward": {
            "atr14": "2.50",
            "r_to_target1": r_to_target1,
            "quality": "Acceptable R/R" if r_to_target1 >= 1.0 else "Poor R/R; wait",
        },
        "quality_gate": {
            "verdict": "Active buy candidate" if active else "Close watch, not automatic",
            "active_buy_allowed": active,
        },
        "event_risk": {"severity": "low"},
    }


def feed_for(day: int, *, on_deck: list[str] | None = None) -> dict:
    generated = datetime(2026, 8, 1, 14, 30, tzinfo=timezone.utc) + timedelta(days=day)
    discoveries = on_deck or ON_DECK
    data = {}
    for ticker in CORE:
        kwargs = {"score": 40, "trap_score": 60, "r_to_target1": 0.6} if ticker == "C00" else {}
        data[ticker] = candidate(ticker, "core", **kwargs)
    for ticker in discoveries:
        kwargs = {"score": 92, "trap_score": 5, "active": True, "r_to_target1": 1.8} if ticker == "O00" else {"score": 55, "trap_score": 35, "r_to_target1": 0.8}
        data[ticker] = candidate(ticker, "on_deck", **kwargs)
    data["TEAM1"] = candidate("TEAM1", "team_idea", score=99, active=True, r_to_target1=2.0)
    price_results = {
        ticker: {
            "price": 100.0,
            "day_change_pct": 2.5,
            "latest_volume": 2_000_000,
            "avg_volume": 1_500_000,
            "rel_volume": 1.5,
        }
        for ticker in data
    }
    return {
        "version": "1.18.0-persistent-roster",
        "generated_at": generated.isoformat(),
        "desk_roster": {
            "version": 1,
            "core": CORE,
            "on_deck_limit": 5,
            "analyzed_core": CORE,
            "missing_core": [],
        },
        "price_volume_snapshot": {
            "generated_at": generated.isoformat(),
            "market_session_date": generated.date().isoformat(),
            "results": price_results,
        },
        "data": data,
    }


class ObservationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.review = load_module("roster_review_contract", ROOT / "roster_review.py")

    def test_builds_exact_roster_observations_and_excludes_team_ideas(self):
        run = self.review.build_observation_run(feed_for(0), "refresh-001", "2026-08-01T14:31:00+00:00")

        self.assertEqual(run["schema_version"], 2)
        self.assertEqual(run["run_id"], "refresh-001")
        self.assertEqual(run["market_session_date"], "2026-08-01")
        self.assertEqual(len(run["observations"]), 20)
        self.assertEqual(sum(row["lane"] == "core" for row in run["observations"]), 15)
        self.assertEqual(sum(row["lane"] == "on_deck" for row in run["observations"]), 5)
        self.assertNotIn("TEAM1", {row["ticker"] for row in run["observations"]})

        row = next(item for item in run["observations"] if item["ticker"] == "O00")
        self.assertEqual(row["price"], 100.0)
        self.assertEqual(row["day_change_pct"], 2.5)
        self.assertEqual(row["relative_volume"], 1.5)
        self.assertEqual(row["current_dollar_volume"], 200_000_000.0)
        self.assertEqual(row["average_dollar_volume"], 150_000_000.0)
        self.assertEqual(row["atr_pct"], 2.5)
        self.assertEqual(row["r_to_target1"], 1.8)
        self.assertTrue(row["active_buy_allowed"])

    def test_snapshot_zero_price_does_not_fall_back_to_row_price(self):
        feed = feed_for(0)
        feed["price_volume_snapshot"]["results"]["C00"]["price"] = 0.0
        feed["data"]["C00"]["price"] = "$123.45"

        run = self.review.build_observation_run(feed, "zero-price", "2026-08-01T14:31:00+00:00")
        observation = next(row for row in run["observations"] if row["ticker"] == "C00")

        self.assertEqual(observation["price"], 0.0)
        self.assertEqual(observation["current_dollar_volume"], 0.0)

    def test_rejects_incomplete_or_mislabeled_roster_coverage(self):
        missing = feed_for(0)
        del missing["data"]["C14"]
        with self.assertRaisesRegex(ValueError, "Core coverage"):
            self.review.build_observation_run(missing, "missing", "2026-08-01T14:31:00+00:00")

        mislabeled = feed_for(0)
        mislabeled["data"]["O00"]["desk_lane"] = "core"
        with self.assertRaisesRegex(ValueError, "On Deck coverage|Core coverage"):
            self.review.build_observation_run(mislabeled, "mislabeled", "2026-08-01T14:31:00+00:00")

    def test_rejects_stale_or_missing_market_session(self):
        stale = feed_for(2)
        stale["price_volume_snapshot"]["market_session_date"] = "2026-08-01"
        with self.assertRaisesRegex(ValueError, "market session"):
            self.review.build_observation_run(stale, "stale", "2026-08-03T14:31:00+00:00")

        missing = feed_for(2)
        del missing["price_volume_snapshot"]["market_session_date"]
        with self.assertRaisesRegex(ValueError, "market session"):
            self.review.build_observation_run(missing, "missing-session", "2026-08-03T14:31:00+00:00")

    def test_append_is_locked_and_idempotent_by_run_id(self):
        with tempfile.TemporaryDirectory() as temporary:
            ledger = Path(temporary) / "observations.jsonl"
            run = self.review.build_observation_run(feed_for(0), "same-run", "2026-08-01T14:31:00+00:00")

            self.assertTrue(self.review.append_observation_run(ledger, run))
            self.assertFalse(self.review.append_observation_run(ledger, run))
            loaded = self.review.load_observation_runs(ledger)

            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["run_id"], "same-run")
            self.assertEqual(len(loaded[0]["observations"]), 20)

    def test_duplicate_run_id_rejects_conflicting_observations(self):
        with tempfile.TemporaryDirectory() as temporary:
            ledger = Path(temporary) / "observations.jsonl"
            original = self.review.build_observation_run(feed_for(0), "same-run", "2026-08-01T14:31:00+00:00")
            conflicting_feed = feed_for(0)
            conflicting_feed["data"]["O00"]["score"] = 10
            conflicting = self.review.build_observation_run(conflicting_feed, "same-run", "2026-08-01T14:32:00+00:00")
            self.review.append_observation_run(ledger, original)

            with self.assertRaisesRegex(ValueError, "different observations"):
                self.review.append_observation_run(ledger, conflicting)

            self.assertEqual(self.review.load_observation_runs(ledger), [original])

    def test_load_feed_resolves_generated_snapshot_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            snapshot = feed_for(0)["price_volume_snapshot"]
            snapshot_path = base / "price_volume_snapshot.json"
            snapshot_path.write_text(json.dumps(snapshot))
            feed = feed_for(0)
            feed["price_volume_snapshot"] = str(snapshot_path)
            feed_path = base / "signals.json"
            feed_path.write_text(json.dumps(feed))

            loaded = self.review.load_feed(feed_path)

            self.assertIsInstance(loaded["price_volume_snapshot"], dict)
            self.assertEqual(loaded["price_volume_snapshot"]["results"]["O00"]["avg_volume"], 1_500_000)

    def test_concurrent_record_commands_append_one_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            feed_path = base / "signals.json"
            ledger = base / "observations.jsonl"
            feed_path.write_text(json.dumps(feed_for(0)))
            command = [
                sys.executable,
                str(ROOT / "roster_review.py"),
                "record",
                "--feed",
                str(feed_path),
                "--ledger",
                str(ledger),
                "--run-id",
                "concurrent-run",
            ]

            with ThreadPoolExecutor(max_workers=5) as executor:
                completed = list(executor.map(lambda _index: subprocess.run(command, capture_output=True, text=True), range(5)))

            self.assertTrue(all(result.returncode == 0 for result in completed))
            self.assertEqual(sum(json.loads(result.stdout)["appended"] for result in completed), 1)
            self.assertEqual(len(self.review.load_observation_runs(ledger)), 1)

    def test_locked_reader_waits_for_active_writer(self):
        with tempfile.TemporaryDirectory() as temporary:
            ledger = Path(temporary) / "observations.jsonl"
            self.review.append_observation_run(ledger, self.review.build_observation_run(feed_for(0), "locked-run", "2026-08-01T14:31:00+00:00"))
            lock_path = ledger.with_suffix(ledger.suffix + ".lock")
            started = threading.Event()

            def read_locked():
                started.set()
                return self.review.load_observation_runs_locked(ledger)

            executor = ThreadPoolExecutor(max_workers=1)
            with lock_path.open("a+") as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                future = executor.submit(read_locked)
                self.assertTrue(started.wait(1.0))
                time.sleep(0.05)
                self.assertFalse(future.done())
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            try:
                self.assertEqual(len(future.result(timeout=1.0)), 1)
            finally:
                executor.shutdown(wait=True)

    def test_incomplete_coverage_returns_skip_exit_code(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            feed = feed_for(0)
            del feed["data"]["C00"]
            feed["desk_roster"]["analyzed_core"] = CORE[1:]
            feed["desk_roster"]["missing_core"] = ["C00"]
            feed_path = base / "signals.json"
            ledger = base / "observations.jsonl"
            feed_path.write_text(json.dumps(feed))

            completed = subprocess.run([
                sys.executable,
                str(ROOT / "roster_review.py"),
                "record",
                "--feed",
                str(feed_path),
                "--ledger",
                str(ledger),
                "--run-id",
                "incomplete-run",
            ], capture_output=True, text=True)

            self.assertEqual(completed.returncode, 3)
            self.assertTrue(json.loads(completed.stderr)["skipped"])
            self.assertFalse(ledger.exists())


class ProposalContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.review = load_module("roster_review_proposals", ROOT / "roster_review.py")

    def runs(self, count: int) -> list[dict]:
        return [
            self.review.build_observation_run(feed_for(day), f"refresh-{day}", (datetime(2026, 8, 1, 14, 31, tzinfo=timezone.utc) + timedelta(days=day)).isoformat())
            for day in range(count)
        ]

    def test_reports_insufficient_evidence_before_five_distinct_sessions(self):
        proposal = self.review.build_roster_review(self.runs(4), {"version": 1, "core": CORE, "on_deck_limit": 5}, now="2026-08-05T15:00:00+00:00")

        self.assertEqual(proposal["status"], "watching")
        self.assertEqual(proposal["recommendation"], "insufficient_evidence")
        self.assertIsNone(proposal["candidate"])
        self.assertIsNone(proposal["incumbent"])
        self.review.validate_proposal(proposal, CORE)

    def test_distinct_sessions_come_from_market_session_date(self):
        first = self.review.build_observation_run(feed_for(0), "refresh-a", "2026-08-01T14:31:00+00:00")
        second_feed = feed_for(0)
        second_feed["generated_at"] = "2026-08-01T20:30:00+00:00"
        second = self.review.build_observation_run(second_feed, "refresh-b", "2026-08-01T20:31:00+00:00")

        proposal = self.review.build_roster_review([first, second], {"version": 1, "core": CORE, "on_deck_limit": 5})

        self.assertEqual(proposal["history"]["run_count"], 2)
        self.assertEqual(proposal["history"]["distinct_sessions"], 1)

    def test_latest_run_per_market_session_has_equal_weight(self):
        runs = self.runs(5)
        late_feed = feed_for(0)
        late_feed["generated_at"] = "2026-08-01T20:30:00+00:00"
        late_feed["data"]["O00"]["score"] = 0
        runs.append(self.review.build_observation_run(late_feed, "refresh-late", "2026-08-01T20:31:00+00:00"))

        proposal = self.review.build_roster_review(runs, {"version": 1, "core": CORE, "on_deck_limit": 5})

        self.assertEqual(proposal["history"]["run_count"], 6)
        self.assertEqual(proposal["candidate"]["ticker"], "O00")
        self.assertEqual(proposal["candidate"]["appearances"], 5)
        self.assertEqual(proposal["candidate"]["average_score"], 73.6)

    def test_proposes_one_for_one_review_after_sufficient_history(self):
        roster = {"version": 1, "core": list(CORE), "on_deck_limit": 5}
        original = copy.deepcopy(roster)

        proposal = self.review.build_roster_review(self.runs(5), roster, now="2026-08-06T15:00:00+00:00")

        self.assertEqual(roster, original)
        self.assertEqual(proposal["status"], "pending_approval")
        self.assertEqual(proposal["recommendation"], "review_swap")
        self.assertEqual(proposal["candidate"]["ticker"], "O00")
        self.assertEqual(proposal["incumbent"]["ticker"], "C00")
        self.assertGreater(proposal["comparison"]["priority_advantage"], 0)
        self.assertEqual(len(proposal["projected_core"]), 15)
        self.assertIn("O00", proposal["projected_core"])
        self.assertNotIn("C00", proposal["projected_core"])
        self.review.validate_proposal(proposal, CORE)

    def test_validation_rejects_candidate_already_in_core(self):
        proposal = self.review.build_roster_review(self.runs(5), {"version": 1, "core": CORE, "on_deck_limit": 5}, now="2026-08-06T15:00:00+00:00")
        proposal["candidate"]["ticker"] = "C01"
        with self.assertRaisesRegex(ValueError, "candidate"):
            self.review.validate_proposal(proposal, CORE)

    def test_review_swap_validation_does_not_require_projected_order(self):
        proposal = self.review.build_roster_review(self.runs(5), {"version": 1, "core": CORE, "on_deck_limit": 5}, now="2026-08-06T15:00:00+00:00")
        proposal["projected_core"] = list(reversed(proposal["projected_core"]))

        self.review.validate_proposal(proposal, CORE)

    def test_rotated_out_discovery_is_not_proposed(self):
        runs = self.runs(4)
        runs.append(self.review.build_observation_run(
            feed_for(4, on_deck=["O01", "O02", "O03", "O04", "O05"]),
            "refresh-4",
            "2026-08-05T14:31:00+00:00",
        ))

        proposal = self.review.build_roster_review(runs, {"version": 1, "core": CORE, "on_deck_limit": 5}, now="2026-08-06T15:00:00+00:00")

        self.assertNotEqual(proposal["candidate"]["ticker"], "O00")
        self.assertIn(proposal["candidate"]["ticker"], {"O01", "O02", "O03", "O04"})

    def test_refresh_runners_record_then_review_without_applying(self):
        for name in ["run_signal_desk_refresh.sh", "run_signal_desk_refresh_vps.sh"]:
            script = (ROOT / name).read_text()
            with self.subTest(name=name):
                self.assertIn('roster_review.py" record', script)
                self.assertIn('roster_review.py" review', script)
                self.assertNotIn('roster_review.py" apply', script)

    def test_review_command_writes_validated_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            ledger = base / "observations.jsonl"
            roster_path = base / "desk_roster.json"
            output_path = base / "review.json"
            self.review.append_observation_run(ledger, self.runs(1)[0])
            roster_path.write_text(json.dumps({"version": 1, "core": CORE, "on_deck_limit": 5}))

            completed = subprocess.run([
                sys.executable,
                str(ROOT / "roster_review.py"),
                "review",
                "--ledger",
                str(ledger),
                "--roster",
                str(roster_path),
                "--out",
                str(output_path),
            ], capture_output=True, text=True)

            self.assertEqual(completed.returncode, 0, completed.stderr)
            summary = json.loads(completed.stdout)
            proposal = json.loads(output_path.read_text())
            self.assertEqual(summary["recommendation"], "insufficient_evidence")
            self.assertEqual(proposal["proposal_id"], summary["proposal_id"])
            self.review.validate_proposal(proposal, CORE)


if __name__ == "__main__":
    unittest.main()
