from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class RefreshTimerContractTests(unittest.TestCase):
    def test_timer_follows_new_york_market_close_and_is_persistent(self):
        timer = (ROOT / "deploy/systemd/signal-desk-refresh.timer").read_text()

        self.assertIn("OnCalendar=Mon..Fri *-*-* 16:45:00 America/New_York", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("Unit=signal-desk-refresh.service", timer)

    def test_service_uses_existing_pipeline_and_shared_lock_only(self):
        service = (ROOT / "deploy/systemd/signal-desk-refresh.service").read_text()

        self.assertIn("WorkingDirectory=/opt/signal-desk-data", service)
        self.assertIn("ConditionFileIsExecutable=/opt/signal-desk-data/run_signal_desk_refresh_vps.sh", service)
        self.assertIn("/usr/bin/flock -w 900 -E 75 /opt/signal.sandalsrocks.com/refresh.lock", service)
        self.assertIn("/opt/signal-desk-data/run_signal_desk_refresh_vps.sh 20", service)
        self.assertIn("Restart=on-failure", service)
        self.assertIn("RestartSec=15min", service)
        self.assertIn("StartLimitBurst=4", service)
        self.assertNotIn("flock -n", service)
        self.assertNotIn("roster_swap.py", service)
        self.assertNotIn("desk_roster.json", service)

    def test_refresh_runners_use_v2_observation_artifacts_without_swaps(self):
        for name in ["run_signal_desk_refresh.sh", "run_signal_desk_refresh_vps.sh"]:
            script = (ROOT / name).read_text()
            with self.subTest(name=name):
                self.assertIn("roster_observations_v2.jsonl", script)
                self.assertIn("roster_observations_v2_latest.json", script)
                self.assertNotIn("roster_observations_v1.jsonl", script)
                self.assertNotIn("roster_swap.py", script)

    def test_refresh_runners_compile_trust_layer_modules_before_fetching(self):
        for name in ["run_signal_desk_refresh.sh", "run_signal_desk_refresh_vps.sh"]:
            script = (ROOT / name).read_text()
            compile_line = next(line for line in script.splitlines() if "python3 -m py_compile" in line)
            with self.subTest(name=name):
                self.assertIn('"$ROOT/market_data_verification.py"', compile_line)
                self.assertIn('"$ROOT/market_event_calendar.py"', compile_line)

    def test_refresh_runners_validate_decision_contract_before_publication(self):
        for name in ["run_signal_desk_refresh.sh", "run_signal_desk_refresh_vps.sh"]:
            script = (ROOT / name).read_text()
            with self.subTest(name=name):
                self.assertIn('"decision"', script)
                self.assertIn('"one_sentence_verdict"', script)
                self.assertIn("missing decision", script)
                self.assertIn("decision missing", script)
                self.assertIn("decision copy is not plain-English enough", script)

    def test_refresh_runners_do_not_snapshot_limited_history_as_invalid_targets(self):
        for name in ["run_signal_desk_refresh.sh", "run_signal_desk_refresh_vps.sh"]:
            script = (ROOT / name).read_text()
            with self.subTest(name=name):
                self.assertIn('daily_health.get("history_limited")', script)
                self.assertIn('"reason": "limited verified daily history"', script)


if __name__ == "__main__":
    unittest.main()
