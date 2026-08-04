#!/usr/bin/env python3
from __future__ import annotations

import copy
import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


class ScannerLaneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scan = load_module("team_ideas_universe_scan", ROOT / "universe_scan.py")

    def test_load_attach_and_protected_selection(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "team_ideas.json"
            path.write_text(json.dumps({"ideas": [
                {"ticker": "zzzz", "setup": "Momentum", "note": "  investigate   move ", "status": "queued", "updated_at": "u1"},
                {"ticker": "bad ticker", "setup": "Swing", "note": "ignored"},
            ]}))
            ideas = self.scan.load_team_ideas(path)
        self.assertEqual(list(ideas), ["ZZZZ"])
        self.assertEqual(ideas["ZZZZ"]["note"], "investigate move")
        base = {"ticker": "ZZZZ", "lists": ["swing"], "friends": [], "why_seed": "Base read", "score_inputs": {"volume": 1, "trend": 1, "technical": 1}}
        requested = self.scan.attach_team_idea(copy.deepcopy(base), ideas["ZZZZ"])
        self.assertEqual(requested["lists"], ["swing", "friend"])
        normals = [
            {"ticker": ticker, "score_inputs": {"volume": score, "trend": 0, "technical": 0}}
            for ticker, score in [("AAA", 9), ("BBB", 8), ("CCC", 7)]
        ]
        second = copy.deepcopy(requested)
        second["ticker"] = "YYYY"
        second["team_idea"] = {**second["team_idea"], "ticker": "YYYY"}
        selected, protected = self.scan.select_candidates([*normals, requested, second], 2)
        self.assertEqual({row["ticker"] for row in selected}, {"AAA", "BBB", "ZZZZ", "YYYY"})
        self.assertEqual({row["ticker"] for row in protected}, {"ZZZZ", "YYYY"})


class GatewayApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ.update({
            "PORTAL_ACCESS_CODE": "test-code",
            "PORTAL_SESSION_SECRET": "test-secret",
            "SITE_ROOT": str(root / "site"),
            "SIGNAL_DESK_TEAM_IDEAS": str(root / "team_ideas.json"),
            "SIGNAL_DESK_REFRESH_RUNNER": str(root / "runner.py"),
            "SIGNAL_DESK_REFRESH_STATUS": str(root / "refresh_status.json"),
        })
        (root / "site").mkdir()
        (root / "runner.py").write_text("pass\n")
        self.gateway = load_module(f"gateway_test_{id(self)}", ROOT / "deploy/team-ideas/gateway.py")
        self.gateway.Handler.log_message = lambda *args: None
        self.gateway.Handler.start_refresh = lambda _handler: ({"status": "running", "source": "test"}, 202)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.gateway.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.cookie = f"{self.gateway.COOKIE_NAME}={self.gateway.make_token()}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def request(self, path, method="GET", payload=None, authed=True):
        data = None if payload is None else json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
        if authed:
            headers["Cookie"] = self.cookie
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=3) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read())
            finally:
                exc.close()

    def test_auth_validation_upsert_and_delete(self):
        status, _ = self.request("/api/team-ideas", authed=False)
        self.assertEqual(status, 401)
        status, body = self.request("/api/team-ideas", "POST", {"ticker": "hims", "setup": "Momentum", "note": "  Review   the move  "})
        self.assertEqual(status, 202)
        self.assertEqual(body["idea"]["ticker"], "HIMS")
        self.assertEqual(body["idea"]["note"], "Review the move")
        status, body = self.request("/api/team-ideas")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["ideas"]), 1)
        status, body = self.request("/api/team-ideas", "POST", {"ticker": "HIMS", "setup": "Swing", "note": "Updated note"})
        self.assertEqual(status, 202)
        self.assertEqual(body["idea"]["setup"], "Swing")
        self.assertEqual(len(self.gateway.read_team_ideas()["ideas"]), 1)
        status, _ = self.request("/api/team-ideas", "POST", {"ticker": "BAD TICKER", "setup": "Swing", "note": "No"})
        self.assertEqual(status, 400)
        status, body = self.request("/api/team-ideas/HIMS", "DELETE")
        self.assertEqual(status, 202)
        self.assertEqual(body["status"], "deleted")
        self.assertEqual(self.gateway.read_team_ideas()["ideas"], [])


class RunnerStateTests(unittest.TestCase):
    def test_pending_and_status_sync(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            team_path = root / "team_ideas.json"
            web = root / "web"
            web.mkdir()
            os.environ.update({
                "SIGNAL_DESK_GATEWAY_DIR": str(root),
                "SIGNAL_DESK_TEAM_IDEAS": str(team_path),
                "SIGNAL_DESK_WEB_DIR": str(web),
            })
            runner = load_module(f"runner_test_{id(self)}", ROOT / "deploy/team-ideas/refresh_api_runner.py")
            idea = {"ticker": "HIMS", "setup": "Momentum", "note": "Review", "status": "analyzing", "updated_at": "u1"}
            team_path.write_text(json.dumps({"version": 1, "ideas": [idea]}))
            stale = {"data": {"HIMS": {"teamIdea": {"ticker": "HIMS", "updated_at": "old"}}}}
            self.assertEqual(runner.pending_tickers(stale), ["HIMS"])
            fresh = {"generated_at": "g1", "data": {"HIMS": {"score": 62, "recClass": "wait", "recLine": "Wait for reclaim", "quality_gate": {"active_buy_allowed": False}, "teamIdea": {"ticker": "HIMS", "updated_at": "u1"}}}}
            self.assertEqual(runner.pending_tickers(fresh), [])
            counts = runner.sync_team_idea_results(fresh, True)
            self.assertEqual(counts["analyzed"], 1)
            stored = json.loads(team_path.read_text())["ideas"][0]
            self.assertEqual(stored["status"], "analyzed")
            self.assertEqual(stored["analysis"]["score"], 62)
            team_path.write_text(json.dumps({"version": 1, "ideas": []}))
            self.assertEqual(runner.pending_tickers(fresh), ["HIMS"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
