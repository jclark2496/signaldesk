"""The publish workflow builds one page and writes one docroot path."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "publish-page.yml"
BUILD = ROOT / "deploy" / "build_signaldesk_page.py"
PUBLISH = ROOT / "deploy" / "publish_built_page.sh"
PAGE_SOURCE = "6b4cbeca98b97061707f1a42789bf4d05871d319"
FEED_SOURCE = "307c84edd7e1173923ae0f2f672249481438ea83"
PUBLISH_PATH = "/var/www/signal.sandalsrocks.com/index.html"
GATEWAY_WORKFLOW = ROOT / ".github" / "workflows" / "publish-live-gateway.yml"
PUBLISH_CMD = "/usr/bin/sudo -n /usr/local/sbin/signaldesk-publish-page"

import deploy.build_signaldesk_page as build_mod  # noqa: E402


class PublishBuiltPageTests(unittest.TestCase):
    def setUp(self):
        self.workflow = WORKFLOW.read_text()
        self.publish = PUBLISH.read_text()
        self.build = BUILD.read_text()

    def test_workflow_pins_sources_and_publishes_one_path_on_main(self):
        self.assertIn("push:", self.workflow)
        self.assertIn("branches: [main]", self.workflow)
        self.assertIn("github.event_name == 'push' && github.ref == 'refs/heads/main'", self.workflow)
        self.assertIn(PAGE_SOURCE, self.workflow)
        self.assertIn(FEED_SOURCE, self.workflow)
        self.assertIn("page-source/embed_signaldesk_data.py", self.workflow)
        self.assertIn("page-source/web/index.html", self.workflow)
        self.assertIn("frozen-feed/web/index.html", self.workflow)
        self.assertIn(PUBLISH_PATH, self.workflow)
        self.assertIn('bash deploy/publish_built_page.sh "$RUNNER_TEMP/signaldesk-page/index.html"', self.workflow)
        self.assertNotIn("web/index.html'", self.workflow.split("publish_built_page.sh", 1)[1])

    def test_workflow_uses_existing_secret_names_and_does_not_widen_access(self):
        for name in ("VPS_HOST", "VPS_USER", "VPS_SSH_KEY", "VPS_SSH_KNOWN_HOSTS", "VPS_SSH_PORT"):
            self.assertIn(f"secrets.{name}", self.workflow)
        self.assertNotIn("BEGIN OPENSSH PRIVATE KEY", self.workflow)
        self.assertNotIn("root@", self.workflow)
        self.assertNotIn("sudo", self.workflow)
        # The one sudo call is the root-owned publish wrapper, with no arguments.
        sudo_lines = [
            line for line in self.publish.splitlines()
            if "sudo" in line and not line.lstrip().startswith("#")
        ]
        self.assertTrue(sudo_lines)
        for line in sudo_lines:
            self.assertIn(PUBLISH_CMD + '"', line)
        self.assertIn(f'PUBLISH_CMD="{PUBLISH_CMD}"', self.publish)
        self.assertIn('"$wrapper" "$target" "$PUBLISH_CMD" <"$built"', self.publish)
        for text, label in ((self.workflow, "workflow"), (self.publish, "publish script")):
            with self.subTest(label=label):
                self.assertNotIn("systemctl", text)
                self.assertNotIn("chown", text)
                self.assertNotIn("rsync", text)
                self.assertNotIn("scp", text)
                self.assertNotIn("sftp", text)
                self.assertNotIn("/opt/", text)
                self.assertNotIn("gateway.py", text)
                self.assertNotIn("member-tools", text)
                self.assertNotIn("signals.json", text)
                self.assertNotIn("pattern_stats.json", text)
                self.assertNotIn("roster_review.json", text)
        for text in ("O_CREAT", "O_TRUNC", "os.open", "install ", "publish-stage", "refresh.lock", " mv "):
            with self.subTest(text=text):
                self.assertNotIn(text, self.publish)
        self.assertIn("check_publish_output", self.publish)
        self.assertIn("stripped_sha256=", self.publish)
        self.assertIn("refusing to publish a file outside RUNNER_TEMP", self.publish)
        self.assertIn(PUBLISH_PATH, self.publish)
        self.assertIn("VPS_USER must be the dedicated deploy account, not root.", self.publish)

    def test_gateway_workflow_runs_only_when_its_inputs_change(self):
        gateway = GATEWAY_WORKFLOW.read_text()
        on_block = gateway.split("\non:\n", 1)[1].split("\nconcurrency:", 1)[0]
        for event in ("push", "pull_request"):
            with self.subTest(event=event):
                block = on_block.split(f"  {event}:\n", 1)[1].split("\n  pull_request:", 1)[0]
                self.assertIn("branches: [main]", block)
                self.assertIn("paths:", block)
                self.assertIn("- .github/workflows/publish-live-gateway.yml", block)
                self.assertIn("- deploy/live-member-tools/**", block)
                self.assertNotIn("deploy/publish_built_page.sh", block)
                self.assertNotIn("publish-page.yml", block)

    def test_embed_preserves_json_values_and_leaves_the_page_body(self):
        page = (
            '<html>\n'
            'const UI_VERSION = "2.33.4-week";\n'
            'const EMBEDDED_FEED = {"generated_at":"old","data":{}};\n'
            'const EMBEDDED_PATTERN_STATS = {"generated_at":"old"};\n'
            '<p>keep</p>\n'
            "</html>\n"
        )
        frozen_feed = {
            "generated_at": "2026-10-03T03:31:07.959437+00:00",
            "data": {"AAA": {"note": "a<b", "n": 1}},
        }
        frozen_stats = {"generated_at": "2026-10-03T03:31:19.633620+00:00", "sections": ["x"]}
        frozen = (
            'const UI_VERSION = "2.29.1-week";\n'
            f"const EMBEDDED_FEED = {json.dumps(frozen_feed, separators=(',', ':'))};\n"
            f"const EMBEDDED_PATTERN_STATS = {json.dumps(frozen_stats, separators=(',', ':'))};\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            page_path = root / "page.html"
            frozen_path = root / "frozen.html"
            out = root / "out" / "index.html"
            page_path.write_text(page, encoding="utf-8")
            frozen_path.write_text(frozen, encoding="utf-8")
            summary = build_mod.embed_frozen_payload(
                page_path, frozen_path, ROOT / "embed_signaldesk_data.py", out
            )
            built = out.read_text(encoding="utf-8")
        self.assertEqual(summary["ui_version"], "2.33.4-week")
        self.assertEqual(
            build_mod.assignment_value(built, "EMBEDDED_FEED"),
            frozen_feed,
        )
        self.assertEqual(
            build_mod.assignment_value(built, "EMBEDDED_PATTERN_STATS"),
            frozen_stats,
        )
        self.assertIn("a<b", json.dumps(build_mod.assignment_value(built, "EMBEDDED_FEED")))
        self.assertEqual(build_mod.without_embeds(built), build_mod.without_embeds(page))
        self.assertNotIn("2.29.1-week", built)

    def test_publish_self_test(self):
        result = subprocess.run(
            ["bash", str(PUBLISH), "--self-test"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("publish-built-page self-test ok", result.stdout)

    def test_pinned_feed_builds_when_the_commit_is_present(self):
        for sha in (PAGE_SOURCE, FEED_SOURCE):
            probe = subprocess.run(
                ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
                cwd=ROOT,
                check=False,
                capture_output=True,
            )
            if probe.returncode != 0:
                self.skipTest(f"{sha} is not in this clone")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            page = root / "page.html"
            frozen = root / "frozen.html"
            embed_script = root / "embed_signaldesk_data.py"
            out = root / "built" / "index.html"
            page.write_bytes(
                subprocess.check_output(["git", "show", f"{PAGE_SOURCE}:web/index.html"], cwd=ROOT)
            )
            frozen.write_bytes(
                subprocess.check_output(["git", "show", f"{FEED_SOURCE}:web/index.html"], cwd=ROOT)
            )
            embed_script.write_bytes(
                subprocess.check_output(
                    ["git", "show", f"{PAGE_SOURCE}:embed_signaldesk_data.py"], cwd=ROOT
                )
            )
            embed_script.chmod(0o755)
            summary = build_mod.build(page, frozen, embed_script, out)
            check = build_mod.check(page, frozen, out)
        self.assertEqual(summary["candidate_count"], 36)
        self.assertEqual(summary["feed_generated_at"], "2026-10-03T03:31:07.959437+00:00")
        self.assertEqual(summary["pattern_generated_at"], "2026-10-03T03:31:19.633620+00:00")
        self.assertEqual(summary["ui_version"], "2.33.4-week")
        self.assertEqual(summary["publish_path"], PUBLISH_PATH)
        self.assertEqual(check["feed_source"], FEED_SOURCE)
        self.assertEqual(check["page_source"], PAGE_SOURCE)


if __name__ == "__main__":
    unittest.main()
