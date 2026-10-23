"""The refresh-script workflow tests on a pull request and publishes four paths on main."""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "publish-refresh-scripts.yml"
PUBLISH = ROOT / "deploy" / "publish_refresh_scripts.sh"
FILES = (
    "run_signal_desk_refresh.sh",
    "run_signal_desk_refresh_vps.sh",
    "update_pattern_stats.py",
    "update_signal_outcomes.py",
)


class PublishRefreshScriptsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = WORKFLOW.read_text()
        cls.publish = PUBLISH.read_text()

    def test_self_test_passes(self):
        completed = subprocess.run(
            ["bash", str(PUBLISH), "--self-test"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_workflow_tests_on_a_pull_request_and_publishes_only_on_main(self):
        self.assertIn("pull_request:", self.workflow)
        self.assertIn("branches: [main]", self.workflow)
        self.assertIn("needs: test", self.workflow)
        self.assertIn("github.event_name == 'push' && github.ref == 'refs/heads/main'", self.workflow)
        self.assertIn("bash deploy/publish_refresh_scripts.sh", self.workflow)
        self.assertIn("tests.test_result_archive_retention", self.workflow)
        self.assertIn("tests.test_publish_built_page", self.workflow)
        self.assertIn("bash deploy/publish_built_page.sh --self-test", self.workflow)
        for name in ("VPS_HOST", "VPS_USER", "VPS_SSH_KEY", "VPS_SSH_KNOWN_HOSTS", "VPS_SSH_PORT"):
            self.assertIn(f"secrets.{name}", self.workflow)
        self.assertNotIn("BEGIN OPENSSH PRIVATE KEY", self.workflow)
        self.assertNotIn("systemctl", self.workflow)
        pull_request = self.workflow.split("pull_request:", 1)[1].split("concurrency:", 1)[0]
        for name in (
            "corporate_action_integrity.py",
            "generate_signals.py",
            "market_board.py",
            "market_data_verification.py",
            "next_open_plans.py",
            "reliability_decisions.py",
            "reliability_observations.py",
            "universe_scan.py",
        ):
            self.assertIn(f"- {name}", pull_request)

    def test_publish_script_backs_up_then_installs_only_the_four_scripts(self):
        remote = self.publish.split("cat <<'REMOTE'", 1)[1].split("REMOTE", 1)[0]
        backup = remote.index("/usr/bin/cp --")
        install = remote.index("/usr/bin/sudo -n /usr/bin/install -o root -g root -m 755 --")
        self.assertLess(backup, install)
        self.assertNotIn("/opt/signal-desk-data/results", remote)
        self.assertNotIn("systemctl", remote)
        self.assertNotIn("signals.json", remote)
        self.assertNotIn("team_ideas", remote)
        self.assertNotIn("pattern_stats.json", remote)
        for name in FILES:
            self.assertIn(f"/opt/signal-desk-data/{name}", remote)
            self.assertIn(name, self.workflow)
        self.assertIn("signaldesk-deploy", self.publish)
        self.assertIn("VPS_USER is root", self.publish)
        self.assertIn('GITHUB_REF:-}" != "refs/heads/main"', self.publish)


if __name__ == "__main__":
    unittest.main()
