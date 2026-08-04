#!/usr/bin/env python3
from __future__ import annotations

import copy
import http.client
import importlib.util
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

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
        selected, protected = self.scan.select_candidates([*normals, requested, second], [], 2)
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
            "SIGNAL_DESK_TEAM_IDEAS_LOCK": str(root / "team_ideas.lock"),
            "SIGNAL_DESK_REFRESH_RUNNER": str(root / "runner.py"),
            "SIGNAL_DESK_REFRESH_STATUS": str(root / "refresh_status.json"),
            "PORTAL_LOGIN_MAX_FAILURES": "2",
            "PORTAL_LOGIN_BACKOFF_BASE": "1",
            "PORTAL_LOGIN_BACKOFF_MAX": "8",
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

    def test_login_page_is_anonymous_and_minimal(self):
        with urllib.request.urlopen(self.base + "/login", timeout=3) as response:
            html = response.read().decode("utf-8")
        self.assertIn("<title>Access</title>", html)
        self.assertIn('aria-label="Private access"', html)
        self.assertIn('placeholder="Access code"', html)
        self.assertIn('<button type="submit">Submit</button>', html)
        for identifying_copy in [
            "Signal Desk",
            "Private trading desk preview",
            "Private preview for invited friends",
            "Research mockup only",
            "Open Signal Desk",
        ]:
            self.assertNotIn(identifying_copy, html)


class GatewaySecurityAndRefreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ.update({
            "PORTAL_ACCESS_CODE": "test-code",
            "PORTAL_SESSION_SECRET": "test-secret",
            "SITE_ROOT": str(root / "site"),
            "SIGNAL_DESK_TEAM_IDEAS": str(root / "team_ideas.json"),
            "SIGNAL_DESK_TEAM_IDEAS_LOCK": str(root / "team_ideas.lock"),
            "SIGNAL_DESK_REFRESH_RUNNER": str(root / "runner.py"),
            "SIGNAL_DESK_REFRESH_STATUS": str(root / "refresh_status.json"),
            "PORTAL_LOGIN_MAX_FAILURES": "2",
            "PORTAL_LOGIN_BACKOFF_BASE": "1",
            "PORTAL_LOGIN_BACKOFF_MAX": "8",
            "PORTAL_LOGIN_ATTEMPT_WINDOW": "60",
        })
        (root / "site").mkdir()
        (root / "runner.py").write_text("pass\n")
        self.gateway = load_module(f"gateway_security_test_{id(self)}", ROOT / "deploy/team-ideas/gateway.py")
        self.gateway.Handler.log_message = lambda *args: None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.gateway.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host = "127.0.0.1"
        self.port = self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def login(self, code: str, forwarded_for: str) -> int:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=3)
        body = urllib.parse.urlencode({"code": code})
        conn.request("POST", "/login", body=body, headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Forwarded-For": forwarded_for,
        })
        response = conn.getresponse()
        status = response.status
        response.read()
        conn.close()
        return status

    def test_login_backoff_is_progressive_and_not_permanent(self):
        self.assertEqual(self.login("wrong", "203.0.113.10"), 401)
        self.assertEqual(self.login("wrong", "203.0.113.10"), 401)
        self.assertEqual(self.login("wrong", "203.0.113.10"), 429)
        self.assertEqual(self.login("test-code", "203.0.113.11"), 302)

        self.gateway.clear_login_failures("203.0.113.10")
        self.assertEqual(self.login("test-code", "203.0.113.10"), 302)

    def test_forwarded_address_lists_cannot_rotate_the_throttle_key(self):
        self.assertEqual(self.login("wrong", "203.0.113.20, 198.51.100.1"), 401)
        self.assertEqual(self.login("wrong", "203.0.113.21, 198.51.100.1"), 401)
        self.assertEqual(self.login("wrong", "203.0.113.22, 198.51.100.1"), 429)

    def test_malformed_login_content_length_returns_400(self):
        sock = socket.create_connection((self.host, self.port), timeout=3)
        sock.sendall(b"POST /login HTTP/1.1\r\nHost: localhost\r\nContent-Length: nope\r\nConnection: close\r\n\r\n")
        response = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            response += chunk
        sock.close()
        self.assertIn(b" 400 ", response.split(b"\r\n", 1)[0])

    def test_fast_child_completion_is_not_overwritten(self):
        handler = object.__new__(self.gateway.Handler)

        class CompletedChild:
            pid = os.getpid()

        def immediate_child(*args, **kwargs):
            self.gateway.REFRESH_STATUS.write_text(json.dumps({"status": "ok", "source": "runner"}) + "\n")
            return CompletedChild()

        with mock.patch.object(self.gateway.subprocess, "Popen", immediate_child):
            payload, status = self.gateway.Handler.start_refresh(handler)

        self.assertEqual(status, 202)
        self.assertEqual(payload["status"], "running")
        final = json.loads(self.gateway.REFRESH_STATUS.read_text())
        self.assertEqual(final["status"], "ok")
        self.assertEqual(final["source"], "runner")

    def test_stale_gateway_start_is_recoverable(self):
        handler = object.__new__(self.gateway.Handler)
        self.gateway.REFRESH_STATUS.write_text(json.dumps({
            "run_id": "stale",
            "status": "running",
            "started_at": "1970-01-01T00:00:00Z",
            "pid": None,
            "source": "gateway",
        }) + "\n")
        payload = self.gateway.Handler.refresh_status_payload(handler)
        self.assertEqual(payload["status"], "error")
        self.assertIn("did not start", payload["error"])


class CrossProcessStateTests(unittest.TestCase):
    def test_refresh_start_uses_cross_process_transaction_lock(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            site = root / "site"
            site.mkdir()
            runner_path = root / "runner.py"
            runner_path.write_text("pass\n")
            os.environ.update({
                "PORTAL_ACCESS_CODE": "test-code",
                "PORTAL_SESSION_SECRET": "test-secret",
                "SITE_ROOT": str(site),
                "SIGNAL_DESK_GATEWAY_DIR": str(root),
                "SIGNAL_DESK_REFRESH_RUNNER": str(runner_path),
                "SIGNAL_DESK_REFRESH_STATUS": str(root / "refresh_status.json"),
                "SIGNAL_DESK_REFRESH_START_LOCK": str(root / "refresh_status.start.lock"),
            })
            gateway_a = load_module(f"gateway_start_a_{id(self)}", ROOT / "deploy/team-ideas/gateway.py")
            gateway_b = load_module(f"gateway_start_b_{id(self)}", ROOT / "deploy/team-ideas/gateway.py")
            started = threading.Event()
            finished = threading.Event()

            def take_second_lock():
                started.set()
                with gateway_b.refresh_start_transaction():
                    finished.set()

            with gateway_a.refresh_start_transaction():
                thread = threading.Thread(target=take_second_lock)
                thread.start()
                self.assertTrue(started.wait(1))
                time.sleep(0.05)
                self.assertFalse(finished.is_set())

            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertTrue(finished.is_set())

    def test_gateway_and_runner_share_one_transaction_lock(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            site = root / "site"
            site.mkdir()
            runner_path = root / "runner.py"
            runner_path.write_text("pass\n")
            team_path = root / "team_ideas.json"
            os.environ.update({
                "PORTAL_ACCESS_CODE": "test-code",
                "PORTAL_SESSION_SECRET": "test-secret",
                "SITE_ROOT": str(site),
                "SIGNAL_DESK_GATEWAY_DIR": str(root),
                "SIGNAL_DESK_TEAM_IDEAS": str(team_path),
                "SIGNAL_DESK_TEAM_IDEAS_LOCK": str(root / "team_ideas.lock"),
                "SIGNAL_DESK_REFRESH_RUNNER": str(runner_path),
                "SIGNAL_DESK_REFRESH_STATUS": str(root / "refresh_status.json"),
                "SIGNAL_DESK_WEB_DIR": str(site),
            })
            gateway = load_module(f"gateway_lock_test_{id(self)}", ROOT / "deploy/team-ideas/gateway.py")
            runner = load_module(f"runner_lock_test_{id(self)}", ROOT / "deploy/team-ideas/refresh_api_runner.py")
            gateway.write_team_ideas({"version": 1, "updated_at": None, "ideas": [{"ticker": "AAPL", "status": "queued"}]})

            started = threading.Event()
            finished = threading.Event()

            def update_runner_state():
                started.set()
                runner.mark_queued_as_analyzing()
                finished.set()

            with gateway.team_ideas_transaction():
                thread = threading.Thread(target=update_runner_state)
                thread.start()
                self.assertTrue(started.wait(1))
                time.sleep(0.05)
                self.assertFalse(finished.is_set())
                store = gateway.read_team_ideas()
                store["ideas"].append({"ticker": "TSLA", "status": "queued"})
                gateway.write_team_ideas(store)

            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            stored = runner.read_team_ideas()["ideas"]
            self.assertEqual({idea["ticker"] for idea in stored}, {"AAPL", "TSLA"})
            self.assertTrue(all(idea["status"] == "analyzing" for idea in stored))

    def test_result_sync_does_not_consume_newly_queued_idea(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            web = root / "web"
            web.mkdir()
            team_path = root / "team_ideas.json"
            os.environ.update({
                "SIGNAL_DESK_GATEWAY_DIR": str(root),
                "SIGNAL_DESK_TEAM_IDEAS": str(team_path),
                "SIGNAL_DESK_TEAM_IDEAS_LOCK": str(root / "team_ideas.lock"),
                "SIGNAL_DESK_WEB_DIR": str(web),
            })
            runner = load_module(f"runner_sync_test_{id(self)}", ROOT / "deploy/team-ideas/refresh_api_runner.py")
            aapl = {"ticker": "AAPL", "status": "analyzing", "updated_at": "u1"}
            tsla = {"ticker": "TSLA", "status": "queued", "updated_at": "u2"}
            team_path.write_text(json.dumps({"version": 1, "ideas": [aapl, tsla]}))
            feed = {"generated_at": "g1", "data": {"AAPL": {"score": 70, "recClass": "wait", "recLine": "Wait", "quality_gate": {}, "teamIdea": {"ticker": "AAPL", "updated_at": "u1"}}}}

            runner.sync_team_idea_results(feed, True)

            stored = {idea["ticker"]: idea for idea in json.loads(team_path.read_text())["ideas"]}
            self.assertEqual(stored["AAPL"]["status"], "analyzed")
            self.assertEqual(stored["TSLA"]["status"], "queued")


class RunnerStateTests(unittest.TestCase):
    def test_stale_runner_cannot_overwrite_current_run_status(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            os.environ.update({
                "SIGNAL_DESK_GATEWAY_DIR": str(root),
                "SIGNAL_DESK_REFRESH_STATUS": str(root / "refresh_status.json"),
                "SIGNAL_DESK_REFRESH_START_LOCK": str(root / "refresh_status.start.lock"),
            })
            runner = load_module(f"runner_owner_test_{id(self)}", ROOT / "deploy/team-ideas/refresh_api_runner.py")
            winner = {"run_id": "winner", "status": "running"}
            runner.write_status(winner)

            wrote = runner.write_status({"run_id": "loser", "status": "error"}, "loser")

            self.assertFalse(wrote)
            self.assertEqual(json.loads(runner.STATUS_PATH.read_text()), winner)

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
