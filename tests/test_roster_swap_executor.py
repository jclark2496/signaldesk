from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = [f"C{i:02d}" for i in range(15)]
sys.path.insert(0, str(ROOT))


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def proposal(review) -> dict:
    candidate = "O00"
    incumbent = "C00"
    source_run = "refresh-5"
    return {
        "schema_version": 1,
        "proposal_id": review.proposal_id(source_run, "review_swap", candidate, incumbent),
        "generated_at": "2026-08-05T20:30:00+00:00",
        "source_last_run_id": source_run,
        "status": "pending_approval",
        "recommendation": "review_swap",
        "current_roster": {"version": 1, "core": list(CORE), "on_deck_limit": 5},
        "history": {"distinct_sessions": 5, "minimum_distinct_sessions": 5},
        "candidate": {"ticker": candidate, "eligible": True, "current_on_deck": True},
        "incumbent": {"ticker": incumbent, "eligible": True},
        "comparison": {"priority_advantage": 12.5, "review_threshold": 8.0},
        "projected_core": [*CORE[1:], candidate],
        "rationale": ["Deterministic test proposal."],
    }


class RosterSwapExecutorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.review = load_module("roster_review_for_swap", ROOT / "roster_review.py")
        cls.swap = load_module("roster_swap_executor", ROOT / "roster_swap.py")

    def paths(self, temporary: str):
        base = Path(temporary)
        roster = base / "desk_roster.json"
        proposal_path = base / "roster_review.json"
        audit = base / "roster_changes_v1.jsonl"
        roster.write_text(json.dumps({"version": 1, "core": CORE, "on_deck_limit": 5}, indent=2) + "\n")
        proposal_path.write_text(json.dumps(proposal(self.review), indent=2) + "\n")
        return roster, proposal_path, audit

    def execute(self, roster: Path, proposal_path: Path, audit: Path, *, apply: bool = False):
        return self.swap.execute_swap(
            proposal_path=proposal_path,
            roster_path=roster,
            audit_path=audit,
            expected_proposal_id=proposal(self.review)["proposal_id"],
            expected_candidate="O00",
            expected_incumbent="C00",
            approved_by="jason",
            apply=apply,
            now="2026-08-05T21:00:00+00:00",
        )

    def test_dry_run_is_ready_and_does_not_mutate_or_audit(self):
        with tempfile.TemporaryDirectory() as temporary:
            roster, proposal_path, audit = self.paths(temporary)
            before = roster.read_bytes()

            result = self.execute(roster, proposal_path, audit)

            self.assertEqual(result["status"], "ready")
            self.assertEqual(result["core_after"][0], "O00")
            self.assertEqual(roster.read_bytes(), before)
            self.assertFalse(audit.exists())

    def test_rejects_wrong_approval_coordinates_and_tampered_proposal_id(self):
        with tempfile.TemporaryDirectory() as temporary:
            roster, proposal_path, audit = self.paths(temporary)
            kwargs = dict(proposal_path=proposal_path, roster_path=roster, audit_path=audit, approved_by="jason", apply=False, now="2026-08-05T21:00:00+00:00")
            valid_id = proposal(self.review)["proposal_id"]

            for field, values in {
                "proposal": ("roster-wrong", "O00", "C00"),
                "candidate": (valid_id, "O99", "C00"),
                "incumbent": (valid_id, "O00", "C01"),
            }.items():
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                    self.swap.execute_swap(expected_proposal_id=values[0], expected_candidate=values[1], expected_incumbent=values[2], **kwargs)

            payload = json.loads(proposal_path.read_text())
            payload["proposal_id"] = "roster-0000000000000000"
            proposal_path.write_text(json.dumps(payload))
            with self.assertRaisesRegex(ValueError, "proposal_id"):
                self.swap.execute_swap(expected_proposal_id=payload["proposal_id"], expected_candidate="O00", expected_incumbent="C00", **kwargs)

    def test_rejects_non_swap_and_stale_roster_proposals(self):
        with tempfile.TemporaryDirectory() as temporary:
            roster, proposal_path, audit = self.paths(temporary)
            payload = json.loads(proposal_path.read_text())
            payload.update({"recommendation": "keep_current_roster", "status": "watching", "projected_core": list(CORE)})
            proposal_path.write_text(json.dumps(payload))
            with self.assertRaisesRegex(ValueError, "review_swap"):
                self.execute(roster, proposal_path, audit)

        with tempfile.TemporaryDirectory() as temporary:
            roster, proposal_path, audit = self.paths(temporary)
            current = json.loads(roster.read_text())
            current["core"][1] = "DRIFT"
            roster.write_text(json.dumps(current))
            with self.assertRaisesRegex(ValueError, "current roster|drift"):
                self.execute(roster, proposal_path, audit)

    def test_rejects_tampered_evidence_eligibility_and_advantage(self):
        cases = [
            (lambda payload: payload["history"].update(distinct_sessions=4), "sufficient distinct-session"),
            (lambda payload: payload["candidate"].update(eligible=False), "eligible current On Deck"),
            (lambda payload: payload["incumbent"].update(eligible=False), "eligible for comparison"),
            (lambda payload: payload["comparison"].update(priority_advantage=7.9), "review threshold"),
            (lambda payload: payload["comparison"].update(review_threshold=1.0), "review threshold"),
        ]
        for tamper, message in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as temporary:
                roster, proposal_path, audit = self.paths(temporary)
                payload = proposal(self.review)
                tamper(payload)
                proposal_path.write_text(json.dumps(payload) + "\n")

                with self.assertRaisesRegex(ValueError, message):
                    self.execute(roster, proposal_path, audit)

    def test_apply_replaces_in_place_and_appends_planned_and_applied_events(self):
        with tempfile.TemporaryDirectory() as temporary:
            roster, proposal_path, audit = self.paths(temporary)

            result = self.execute(roster, proposal_path, audit, apply=True)
            changed = json.loads(roster.read_text())
            events = [json.loads(line) for line in audit.read_text().splitlines()]

            self.assertEqual(result["status"], "applied")
            self.assertEqual(changed["core"], ["O00", *CORE[1:]])
            self.assertEqual([event["event"] for event in events], ["planned", "applied"])
            self.assertEqual(events[0]["change_id"], events[1]["change_id"])
            self.assertEqual(events[1]["approved_by"], "jason")

    def test_replay_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temporary:
            roster, proposal_path, audit = self.paths(temporary)
            self.execute(roster, proposal_path, audit, apply=True)

            result = self.execute(roster, proposal_path, audit, apply=True)

            self.assertEqual(result["status"], "already_applied")
            self.assertEqual(len(audit.read_text().splitlines()), 2)

    def test_concurrent_apply_serializes_one_change(self):
        with tempfile.TemporaryDirectory() as temporary:
            roster, proposal_path, audit = self.paths(temporary)

            with ThreadPoolExecutor(max_workers=5) as executor:
                results = list(executor.map(lambda _index: self.execute(roster, proposal_path, audit, apply=True), range(5)))

            self.assertEqual(sum(result["status"] == "applied" for result in results), 1)
            self.assertEqual(sum(result["status"] == "already_applied" for result in results), 4)
            self.assertEqual(len(audit.read_text().splitlines()), 2)

    def test_recovers_planned_event_when_roster_already_changed(self):
        with tempfile.TemporaryDirectory() as temporary:
            roster, proposal_path, audit = self.paths(temporary)
            self.execute(roster, proposal_path, audit, apply=True)
            events = audit.read_text().splitlines()
            audit.write_text(events[0] + "\n")

            result = self.execute(roster, proposal_path, audit, apply=True)
            recovered = [json.loads(line) for line in audit.read_text().splitlines()]

            self.assertEqual(result["status"], "already_applied")
            self.assertEqual([event["event"] for event in recovered], ["planned", "applied"])
            self.assertTrue(recovered[-1]["recovered"])

    def test_rejects_duplicate_audit_events(self):
        with tempfile.TemporaryDirectory() as temporary:
            roster, proposal_path, audit = self.paths(temporary)
            self.execute(roster, proposal_path, audit, apply=True)
            events = audit.read_text().splitlines()
            audit.write_text("\n".join([*events, events[-1]]) + "\n")

            with self.assertRaisesRegex(ValueError, "duplicate"):
                self.execute(roster, proposal_path, audit, apply=True)

    def test_executor_has_no_network_subprocess_or_refresh_path(self):
        source = (ROOT / "roster_swap.py").read_text()
        self.assertNotIn("urllib", source)
        self.assertNotIn("requests", source)
        self.assertNotIn("subprocess", source)
        self.assertNotIn("run_signal_desk_refresh", source)


if __name__ == "__main__":
    unittest.main()
