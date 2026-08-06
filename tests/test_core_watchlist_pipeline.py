from __future__ import annotations

import copy
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def seed(ticker: str, score: int, *, team_idea: bool = False) -> dict:
    row = {
        "ticker": ticker,
        "lists": ["day"],
        "score_inputs": {"volume": score, "trend": 0, "technical": 0},
    }
    if team_idea:
        row["team_idea"] = {"ticker": ticker, "status": "queued"}
    return row


class RosterContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scan = load_module("core_roster_universe_scan", ROOT / "universe_scan.py")

    def write_roster(self, payload: dict) -> Path:
        temporary = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        with temporary:
            json.dump(payload, temporary)
        self.addCleanup(Path(temporary.name).unlink, missing_ok=True)
        return Path(temporary.name)

    def test_loads_and_normalizes_version_one_roster(self):
        roster = self.scan.load_desk_roster(self.write_roster({
            "version": 1,
            "core": [" nvda ", "AVGO"],
            "on_deck_limit": 5,
        }))
        self.assertEqual(roster, {"version": 1, "core": ["NVDA", "AVGO"], "on_deck_limit": 5})

    def test_rejects_invalid_duplicate_or_unsupported_rosters(self):
        bad_payloads = [
            {"version": 2, "core": ["NVDA"], "on_deck_limit": 5},
            {"version": 1, "core": ["NVDA", "nvda"], "on_deck_limit": 5},
            {"version": 1, "core": ["BAD TICKER"], "on_deck_limit": 5},
            {"version": 1, "core": [], "on_deck_limit": 5},
            {"version": 1, "core": [f"T{i}" for i in range(21)], "on_deck_limit": 5},
            {"version": 1, "core": ["NVDA"], "on_deck_limit": -1},
            {"version": 1, "core": ["NVDA"], "on_deck_limit": 21},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.scan.load_desk_roster(self.write_roster(payload))

    def test_core_on_deck_and_team_ideas_have_independent_capacity(self):
        rows = [
            seed("CORE2", 1),
            seed("DISC1", 10),
            seed("DISC2", 9),
            seed("DISC3", 8),
            seed("CORE1", 0),
            seed("TEAM1", 100, team_idea=True),
            seed("CORE1", 0, team_idea=True),
        ]
        selected, requested = self.scan.select_candidates(rows, ["CORE1", "CORE2"], 2)
        by_ticker = {row["ticker"]: row for row in selected}

        self.assertEqual(list(by_ticker), ["CORE1", "CORE2", "DISC1", "DISC2", "TEAM1"])
        self.assertEqual(by_ticker["CORE1"]["desk_lane"], "core")
        self.assertEqual(by_ticker["CORE2"]["desk_lane"], "core")
        self.assertEqual(by_ticker["DISC1"]["desk_lane"], "on_deck")
        self.assertEqual(by_ticker["TEAM1"]["desk_lane"], "team_idea")
        self.assertEqual({row["ticker"] for row in requested}, {"CORE1", "TEAM1"})

    def test_zero_on_deck_limit_selects_only_core_and_team_ideas(self):
        selected, _requested = self.scan.select_candidates([
            seed("CORE1", 1),
            seed("DISC1", 100),
            seed("TEAM1", 100, team_idea=True),
        ], ["CORE1"], 0)
        self.assertEqual([row["ticker"] for row in selected], ["CORE1", "TEAM1"])

    def test_verification_shortlist_respects_budget_and_priority(self):
        rows = [
            seed("DISC1", 100),
            seed("DISC2", 90),
            seed("CORE1", 1),
            seed("CORE2", 2),
            seed("TEAM1", 0, team_idea=True),
        ]

        selected, omitted = self.scan.verification_shortlist(rows, ["CORE1", "CORE2"], 2, budget=4)

        self.assertEqual([row["ticker"] for row in selected], ["CORE1", "CORE2", "TEAM1", "DISC1"])
        self.assertEqual([row["ticker"] for row in omitted], ["DISC2"])

    def test_verification_shortlist_never_exceeds_hard_budget(self):
        rows = [seed(f"T{i}", 100 - i, team_idea=i % 4 == 0) for i in range(40)]

        selected, omitted = self.scan.verification_shortlist(rows, ["T1", "T2", "T3"], 20, budget=12)

        self.assertEqual(len(selected), 12)
        self.assertGreater(len(omitted), 0)
        self.assertEqual([row["ticker"] for row in selected[:3]], ["T1", "T2", "T3"])

    def test_core_persists_while_on_deck_rotates_between_refreshes(self):
        core = ["CORE1", "CORE2"]
        first, _ = self.scan.select_candidates([
            seed("CORE1", 1), seed("CORE2", 2), seed("DISC1", 100), seed("DISC2", 90),
        ], core, 1)
        second, _ = self.scan.select_candidates([
            seed("CORE1", 100), seed("CORE2", 99), seed("DISC1", 1), seed("DISC2", 90),
        ], core, 1)

        self.assertEqual([row["ticker"] for row in first if row["desk_lane"] == "core"], core)
        self.assertEqual([row["ticker"] for row in second if row["desk_lane"] == "core"], core)
        self.assertEqual([row["ticker"] for row in first if row["desk_lane"] == "on_deck"], ["DISC1"])
        self.assertEqual([row["ticker"] for row in second if row["desk_lane"] == "on_deck"], ["DISC2"])

    def test_production_runner_defaults_to_twenty_total_names(self):
        runner = (ROOT / "deploy/team-ideas/refresh_api_runner.py").read_text()
        env_example = (ROOT / "deploy/team-ideas/portal.env.example").read_text()
        self.assertIn('SIGNAL_DESK_REFRESH_LIMIT", "20"', runner)
        self.assertIn("SIGNAL_DESK_REFRESH_LIMIT=20", env_example)


class GeneratedLaneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.signals = load_module("core_roster_generate_signals", ROOT / "generate_signals.py")

    def test_core_membership_survives_avoid_classification(self):
        feed = json.loads((ROOT / "seed_candidates.json").read_text())
        candidate = copy.deepcopy(feed["candidates"][0])
        candidate["desk_lane"] = "core"
        candidate["candidate_type"] = "trap"
        candidate["recClass_seed"] = "no"

        _ticker, generated = self.signals.build_candidate(candidate)

        self.assertEqual(generated["desk_lane"], "core")
        self.assertIn("core", generated["list"])
        self.assertIn("avoid", generated["list"])

    def test_on_deck_is_watch_only_even_when_the_trade_gate_passes(self):
        self.assertEqual(
            self.signals.finalize_list_memberships(["day", "swing"], "on_deck"),
            ["on_deck"],
        )

    def test_non_actionable_core_names_remain_trade_candidates(self):
        self.assertEqual(
            self.signals.finalize_list_memberships(["day", "swing"], "core"),
            ["day", "swing", "core"],
        )

    def test_on_deck_can_still_surface_as_a_trap_warning(self):
        self.assertEqual(
            self.signals.finalize_list_memberships(["avoid"], "on_deck"),
            ["avoid", "on_deck"],
        )

    def test_candidate_validation_rejects_on_deck_trade_membership(self):
        candidate = {
            "company": "Discovery",
            "score": 70,
            "recLine": "Wait",
            "recClass": "wait",
            "recText": "Watch only",
            "list": ["on_deck", "day"],
            "desk_lane": "on_deck",
            "why": "Discovery",
            "doNot": "Do not trade yet",
            "chart": {},
            "metrics": {},
            "plan": {"Invalidation": "100", "Buy trigger": "110"},
            "event_risk": {"severity": "low"},
            "catalyst_detail": {"type": "guidance", "label": "Guidance", "plain_english": "Guidance", "confidence": "medium"},
            "quality_gate": {"active_buy_allowed": True},
        }

        errors = self.signals.validate_candidate("DISC", candidate)

        self.assertTrue(any("On Deck names cannot belong to trade lists" in error for error in errors))

    def test_candidate_validation_allows_non_actionable_trade_candidates(self):
        candidate = {
            "company": "Core",
            "score": 70,
            "recLine": "Wait",
            "recClass": "wait",
            "recText": "Not ready",
            "list": ["core", "swing"],
            "desk_lane": "core",
            "why": "Core coverage",
            "doNot": "Wait",
            "chart": {},
            "metrics": {},
            "plan": {"Invalidation": "100", "Buy trigger": "110"},
            "event_risk": {"severity": "low"},
            "catalyst_detail": {"type": "guidance", "label": "Guidance", "plain_english": "Guidance", "confidence": "medium"},
            "quality_gate": {"active_buy_allowed": False},
        }

        errors = self.signals.validate_candidate("CORE", candidate)

        self.assertFalse(any("trade list membership requires" in error for error in errors))

    def test_core_lane_is_ranked_and_selected_as_default(self):
        data = {
            "AAA": {"list": ["core", "avoid"], "recClass": "no", "score": 90, "dayScore": 90, "trapScore": 50, "quality_gate": {"active_buy_allowed": False}},
            "BBB": {"list": ["core", "day"], "recClass": "wait", "score": 70, "dayScore": 70, "trapScore": 5, "quality_gate": {"active_buy_allowed": False}},
            "CCC": {"list": ["on_deck", "day"], "recClass": "buy", "score": 95, "dayScore": 95, "trapScore": 1, "quality_gate": {"active_buy_allowed": True}},
        }
        self.signals.recalculate_ranks(data)
        default_list, default_ticker = self.signals.choose_default_list_and_ticker(data, {"risk_level": "Moderate"})

        self.assertEqual(default_list, "core")
        self.assertEqual(default_ticker, "BBB")
        self.assertEqual(data["BBB"]["rank"]["core"], 1)
        self.assertEqual(data["CCC"]["rank"]["on_deck"], 1)

    def test_feed_validation_rejects_roster_coverage_mismatch(self):
        seed_feed = json.loads((ROOT / "seed_candidates.json").read_text())
        candidate_seed = copy.deepcopy(seed_feed["candidates"][0])
        candidate_seed["desk_lane"] = "core"
        ticker, candidate = self.signals.build_candidate(candidate_seed)
        feed = {
            "data": {ticker: candidate},
            "smartData": {ticker: {}},
            "desk_roster": {"version": 1, "core": [ticker], "on_deck_limit": 5, "missing_core": [ticker]},
        }

        with self.assertRaisesRegex(ValueError, "Core coverage"):
            self.signals.validate_feed(feed)

    def test_feed_validation_rejects_undeclared_core_lane(self):
        seed_feed = json.loads((ROOT / "seed_candidates.json").read_text())
        candidate_seed = copy.deepcopy(seed_feed["candidates"][0])
        candidate_seed["desk_lane"] = "core"
        ticker, candidate = self.signals.build_candidate(candidate_seed)
        rogue = copy.deepcopy(candidate)
        rogue["company"] = "Rogue"
        feed = {
            "data": {ticker: candidate, "ROGUE": rogue},
            "smartData": {ticker: {}, "ROGUE": {}},
            "desk_roster": {"version": 1, "core": [ticker], "on_deck_limit": 5, "analyzed_core": [ticker], "missing_core": []},
        }

        with self.assertRaisesRegex(ValueError, "Core coverage"):
            self.signals.validate_feed(feed)

    def test_persistent_feed_requires_roster_metadata(self):
        with self.assertRaisesRegex(ValueError, "missing desk_roster"):
            self.signals.validate_feed({"version": "1.18.0-persistent-roster", "data": {}, "smartData": {}})


if __name__ == "__main__":
    unittest.main()
