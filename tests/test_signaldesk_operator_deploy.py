#!/usr/bin/env python3
"""Contract tests for the SignalDesk Operator VPS isolation package (Task 6)."""
from __future__ import annotations

import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_OP = ROOT / "deploy" / "operator"
SERVICE = DEPLOY_OP / "signaldesk-operator.service"
INSTALLER = DEPLOY_OP / "install-signaldesk-operator.sh"
ENV_EXAMPLE = DEPLOY_OP / "operator.env.example"


def regex(pattern: str, *flags: int) -> re.Pattern:
    """Compile with MULTILINE plus any extra flags so ^ anchors each line."""
    combined = re.MULTILINE
    for flag in flags:
        combined |= flag
    return re.compile(pattern, combined)


# ===========================================================================
# Systemd service unit contract tests
# ===========================================================================
class ServiceFileContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = SERVICE.read_text()

    # -- dedicated service user -------------------------------------------

    def test_dedicated_service_user(self):
        self.assertRegex(self.text, regex(r"^User=signaldesk-agent"))
        self.assertRegex(self.text, regex(r"^Group=signaldesk-agent"))

    # -- hardening lines --------------------------------------------------

    def test_no_new_privileges(self):
        self.assertIn("NoNewPrivileges=yes", self.text)

    def test_strict_filesystem_protection(self):
        self.assertIn("ProtectSystem=strict", self.text)
        self.assertIn("ProtectHome=yes", self.text)
        self.assertIn("PrivateTmp=yes", self.text)
        self.assertIn("ProtectControlGroups=yes", self.text)
        self.assertIn("ProtectKernelTunables=yes", self.text)
        self.assertIn("ProtectKernelModules=yes", self.text)
        self.assertIn("ProtectKernelLogs=yes", self.text)
        self.assertIn("ProtectClock=yes", self.text)
        self.assertIn("ProtectHostname=yes", self.text)
        self.assertIn("ProtectProc=invisible", self.text)
        self.assertIn("ProcSubset=pid", self.text)
        self.assertIn("RestrictNamespaces=yes", self.text)
        self.assertIn("LockPersonality=yes", self.text)
        self.assertIn("RestrictRealtime=yes", self.text)
        self.assertIn("RestrictSUIDSGID=yes", self.text)
        self.assertIn("RemoveIPC=yes", self.text)
        self.assertIn("PrivateDevices=yes", self.text)

    # -- read-only SignalDesk paths ---------------------------------------

    def test_signaldesk_input_read_only(self):
        self.assertRegex(self.text, regex(r"^ReadOnlyPaths=.*/opt/signal-desk-data"))

    def test_reviewed_profile_policy_is_read_only_in_service(self):
        self.assertIn(
            "ReadOnlyPaths=/var/lib/signal-desk-operator/hermes/config.yaml",
            self.text,
        )
        self.assertIn(
            "ReadOnlyPaths=/var/lib/signal-desk-operator/hermes/SOUL.md",
            self.text,
        )

    def test_single_operator_writable_path(self):
        # Exactly one ReadWritePaths line, pointing only to operator home.
        rw_line = re.search(r"^ReadWritePaths=.*$", self.text, re.MULTILINE)
        self.assertIsNotNone(rw_line, "ReadWritePaths must be set")
        self.assertIn("/var/lib/signal-desk-operator", rw_line.group(0))
        self.assertNotIn("/opt/signal-desk-data", rw_line.group(0))
        self.assertNotIn("/var/log", rw_line.group(0))
        # No other writable paths.
        self.assertEqual(
            len(re.findall(r"^ReadWritePaths=", self.text, re.MULTILINE)),
            1,
            "There should be exactly one ReadWritePaths directive",
        )

    # -- bounded resources -------------------------------------------------

    def test_bounded_resources(self):
        self.assertRegex(self.text, r"(?m)^MemoryMax=\S+")
        self.assertRegex(self.text, r"(?m)^CPUQuota=\S+")
        self.assertRegex(self.text, r"(?m)^TasksMax=\d+")
        self.assertRegex(self.text, r"(?m)^TimeoutStartSec=\S+")
        self.assertIn("TimeoutStartSec=10min", self.text)
        self.assertRegex(self.text, regex(r"^TimeoutStopSec=10s"))

    # -- capabilities / address families ----------------------------------

    def test_empty_capabilities(self):
        self.assertRegex(self.text, regex(r"^CapabilityBoundingSet=\s*$"))
        self.assertRegex(self.text, regex(r"^AmbientCapabilities=\s*$"))

    def test_restrict_address_families(self):
        self.assertRegex(
            self.text,
            regex(r"^RestrictAddressFamilies=.*AF_INET.*AF_INET6.*AF_UNIX"),
        )

    def test_syscall_architectures_and_filter(self):
        self.assertIn("SystemCallArchitectures=native", self.text)
        self.assertIn("SystemCallFilter=@system-service", self.text)

    # -- oneshot only, no timer, no auto-activation -----------------------

    def test_oneshot_type(self):
        self.assertIn("Type=oneshot", self.text)

    def test_no_timer(self):
        self.assertNotIn(".timer", self.text)
        self.assertNotIn("OnCalendar", self.text)
        self.assertNotIn("timers.target", self.text)
        self.assertNotIn("WantedBy=", self.text)

    def test_no_mutation_commands(self):
        self.assertNotIn("roster_swap.py", self.text)
        self.assertNotIn("run_signal_desk_refresh", self.text)
        self.assertNotIn("systemctl", self.text)

    # -- environment ------------------------------------------------------

    def test_isolated_hermes_home(self):
        """HERMES_HOME points to a dedicated subdirectory, not the operator root."""
        self.assertIn("HERMES_HOME=/var/lib/signal-desk-operator/hermes", self.text)
        self.assertIn("HOME=/var/lib/signal-desk-operator/hermes", self.text)
        # No Environment line references a .hermes subdirectory.
        for line in self.text.splitlines():
            if line.startswith("Environment="):
                self.assertNotIn(".hermes", line, f".hermes found in {line}")

    def test_home_equals_hermes_home(self):
        """HOME is set to the same isolated directory as HERMES_HOME."""
        self.assertIn("HOME=/var/lib/signal-desk-operator/hermes", self.text)

    def test_working_directory_loads_reviewed_operator_rules(self):
        self.assertIn("WorkingDirectory=/opt/signal-desk-operator", self.text)

    def test_optional_env_file(self):
        self.assertIn("EnvironmentFile=-/etc/signal-desk-operator/operator.env", self.text)

    # -- ExecStart references ---------------------------------------------

    def test_execstart_uses_absolute_hermes(self):
        """The Hermes executable is referenced by absolute path."""
        self.assertIn("ExecStart=", self.text)
        self.assertIn("/usr/local/bin/hermes", self.text)
        # Must not resolve via PATH.
        self.assertNotRegex(self.text, regex(r"^ExecStart=.*\bhermes\b(?!.*/)"))
        # The status path is inside the operator's writable subtree.
        self.assertIn("status/operator_run_status.json", self.text)

    def test_execstart_references_runner(self):
        self.assertIn("run_signaldesk_operator.py", self.text)
        self.assertIn("hermes chat", self.text)
        self.assertIn("openai-codex", self.text)
        self.assertIn("gpt-5.5", self.text)

    # -- UMask hardening --------------------------------------------------

    def test_umask(self):
        self.assertIn("UMask=0077", self.text)

    # -- Status path is inside the sole writable subtree -------------------

    def test_status_path_inside_writable_subtree(self):
        """Status output must be under /var/lib/signal-desk-operator, not /var/log."""
        self.assertIn("--status", self.text)
        self.assertIn("/var/lib/signal-desk-operator/status/", self.text)
        # No /var/log path anywhere in directives (comments may mention it).
        for line in self.text.splitlines():
            if line.startswith(("ExecStart=", "ReadWritePaths=", "ReadOnlyPaths=")):
                self.assertNotIn("/var/log", line, f"/var/log in {line}")


# ===========================================================================
# Installer script contract tests
# ===========================================================================
class InstallerContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = INSTALLER.read_text()

    def _function_body(self, name: str) -> str:
        match = re.search(
            rf"^{re.escape(name)}\(\) \{{\n(.*?)^\}}$",
            self.text,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(match, f"missing shell function {name}")
        return match.group(1)

    # -- verbs ------------------------------------------------------------

    def test_six_verbs(self):
        for verb in ("check", "install", "uninstall", "grant-input-acls", "verify-permissions", "rollback"):
            self.assertIn(f"cmd_{verb.replace('-', '_')}", self.text,
                          f"missing cmd_{verb} function")

    def test_usage_printed_on_no_args(self):
        header = self.text[:2200]
        self.assertIn("check", header)
        self.assertIn("install", header)
        self.assertIn("uninstall", header)
        self.assertIn("verify-permissions", header)
        self.assertIn("rollback", header)

    # -- dedicated system account hardening -------------------------------

    def test_creates_system_user(self):
        self.assertIn("useradd", self.text)
        self.assertIn("--system", self.text)
        self.assertIn("nologin", self.text)

    def test_no_ssh_keys(self):
        """Installer must verify no .ssh exists but never create one."""
        # The installer checks for .ssh as a verification (requirement 8).
        # It must never create authorized_keys or configure SSH.
        self.assertIn(".ssh", self.text.lower())
        self.assertNotIn("authorized_keys", self.text)

    def test_no_sudo_grants(self):
        self.assertNotIn("visudo", self.text)
        self.assertNotIn("usermod -aG", self.text)

    def test_no_password_set_on_account(self):
        # Account is created locked (useradd --system); the installer must
        # never assign or reset a password.
        self.assertNotIn("--password", self.text)
        self.assertNotIn("chpasswd", self.text)

    # -- account verification after creation ------------------------------

    def test_account_verification_present(self):
        self.assertIn("verify_account", self.text)
        self.assertIn("nologin", self.text.lower())
        self.assertIn("passwd -S", self.text)
        self.assertIn("sudoers", self.text.lower())
        self.assertIn("privileged", self.text.lower())

    # -- clean isolated profile, no cloning -------------------------------

    def test_clean_profile_no_cloning(self):
        self.assertIn("config.yaml.example", self.text)
        self.assertIn("SOUL.md", self.text)
        # Profile files are installed from reviewed templates, never copied
        # from a personal/root home.
        self.assertNotRegex(self.text, regex(r"cp -a.*\.hermes"), re.IGNORECASE)
        self.assertNotRegex(self.text, regex(r"rsync"), re.IGNORECASE)

    def test_no_dot_hermes_nesting(self):
        """Config files go directly under HERMES_HOME, never under .hermes/."""
        self.assertIn("OP_HERMES_HOME", self.text)
        # The installer should not create a .hermes subdirectory.
        self.assertNotIn("$OP_HOME/.hermes", self.text)
        self.assertNotIn('"$OP_HOME/.hermes"', self.text)
        self.assertNotIn("OP_HOME/.hermes", self.text)

    # -- explicit modes: root-owned runner/prompts ------------------------

    def test_runner_prompts_root_owned(self):
        self.assertIn("root", self.text.lower())
        self.assertIn("install -m 0644", self.text)

    def test_read_only_brief_publisher_is_installed_and_manifested(self):
        self.assertIn('OPERATOR_PUBLISHER_SRC="$REPO_DIR/publish_signaldesk_operator_brief.py"', self.text)
        self.assertIn('install -m 0755 -o root -g root "$OPERATOR_PUBLISHER_SRC"', self.text)
        self.assertIn('"$OP_RUNNER_DIR/publish_signaldesk_operator_brief.py"', self.text)

    def test_profile_policy_files_are_root_owned_not_service_writable(self):
        self.assertIn('install -m 0640 -o root -g "$SERVICE_GROUP"', self.text)

    def test_private_hermes_state_is_never_copied_to_rollback_backups(self):
        backup_body = self._function_body("backup_managed_state")
        self.assertNotIn('backup_path "$OP_HOME"', self.text)
        self.assertNotIn("auth.json", backup_body)
        self.assertNotIn("state.db", backup_body)
        self.assertIn('"$OP_HERMES_HOME/config.yaml"', backup_body)
        self.assertIn('"$OP_HERMES_HOME/SOUL.md"', backup_body)

    def test_private_state_purge_is_explicit_and_confirmed(self):
        uninstall_body = self._function_body("cmd_uninstall")
        self.assertIn("SIGNALDESK_PURGE_PRIVATE_STATE", uninstall_body)
        self.assertIn("SIGNALDESK_CONFIRM_PURGE", uninstall_body)
        self.assertIn("PURGE-SIGNALDESK-PRIVATE-STATE", uninstall_body)

    def test_restore_paths_are_allowlisted_and_manifest_driven(self):
        rollback_body = self._function_body("cmd_rollback")
        self.assertIn("restore_recorded_paths", rollback_body)
        self.assertIn("is_managed_backup_path", self.text)

    def test_operator_owned_artifact_dir_modes(self):
        self.assertIn("install -d -m 0700", self.text)
        self.assertIn("install -d -m 0750", self.text)

    # -- no timer, no auto-start/enable -----------------------------------

    def test_no_timer_install(self):
        self.assertNotIn(".timer", self.text)
        self.assertNotRegex(self.text, regex(r"^\s*systemctl\s+(enable|start)\b"))
        self.assertNotRegex(self.text, regex(r"^\s*systemctl\s+enable"))

    # -- permission-negative checks present --------------------------------

    def test_negative_write_checks(self):
        self.assertIn("test -w", self.text)
        self.assertIn("desk_roster.json", self.text)
        self.assertIn("results", self.text)
        self.assertIn("/etc/systemd", self.text)
        self.assertIn("portal.env", self.text)
        self.assertIn("FAIL", self.text.upper())

    def test_positive_write_check(self):
        self.assertIn("OP_ARTIFACTS", self.text)

    # -- intended readability checks --------------------------------------

    def test_intended_readability_checks(self):
        self.assertIn("service_user_can_read", self.text)
        self.assertIn("signals.json", self.text)
        self.assertIn("INTENDED_READ_INPUTS", self.text)

    def test_intended_reads_include_all_plan_inputs(self):
        """All plan inputs must be in intended-read checks."""
        required = [
            "signals.json",
            "desk_roster.json",
            "roster_observations_v2.jsonl",
            "roster_observations_v2_latest.json",
            "roster_review_latest.json",
            "pattern_stats.json",
        ]
        for item in required:
            self.assertIn(item, self.text, f"missing intended read input: {item}")

    # -- backup and rollback ----------------------------------------------

    def test_backup_present(self):
        self.assertIn("backup_path", self.text)
        self.assertIn("BACKUP_ROOT", self.text)

    def test_uninstall_verb_backs_up(self):
        self.assertIn("backup_path", self.text)

    # -- no credential in installer ---------------------------------------

    def test_no_credential_hardcoded(self):
        for bad_pattern in [r"sk-[A-Za-z0-9]{20,}", r"Bearer\s+\S+", r"api_key\s*=\s*['\"][A-Za-z0-9]"]:
            self.assertNotRegex(self.text, bad_pattern, re.IGNORECASE)

    # -- bash syntax is valid ---------------------------------------------

    def test_bash_syntax_valid(self):
        result = subprocess.run(
            ["bash", "-n", str(INSTALLER)],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            self.fail(f"bash -n failed:\n{result.stderr}")

    # -- ACL handling -----------------------------------------------------

    def test_acl_tools_preflight(self):
        self.assertIn("setfacl", self.text)
        self.assertIn("getfacl", self.text)
        self.assertIn("require_acl_tools", self.text)

    def test_acl_apply_function(self):
        self.assertIn("apply_intended_read_acl", self.text)
        self.assertIn("setfacl -m", self.text)
        self.assertIn("u:${ACL_USER}:r", self.text)

    def test_acl_remove_function(self):
        self.assertIn("remove_intended_read_acl", self.text)
        self.assertIn("setfacl -x", self.text)

    def test_no_default_directory_acl(self):
        """Only exact files get ACLs, not directories or default ACLs."""
        self.assertNotIn("d:u:", self.text)

    def test_no_supplementary_root_group(self):
        """ACL uses a named user entry, not a supplementary root group."""
        self.assertIn("ACL_USER", self.text)
        self.assertIn("u:${ACL_USER}:r", self.text)

    def test_acl_backup_present(self):
        """ACL state is saved in timestamped backup before modification."""
        self.assertIn("backup_intended_acls", self.text)
        self.assertIn("getfacl", self.text)

    # -- check hardening --------------------------------------------------

    def test_check_requires_absolute_staged_binary(self):
        self.assertIn("SIGNALDESK_STAGE_HERMES_BIN", self.text)
        self.assertIn("must be an absolute path", self.text)

    def test_check_requires_absolute_staged_home(self):
        self.assertIn("SIGNALDESK_STAGE_HERMES_HOME", self.text)
        self.assertIn("must be an absolute path", self.text)

    def test_check_verifies_help_commands(self):
        """Check must hard-fail (not just warn) on --help failures."""
        # The staged binary is referenced via $hermes_bin; the three help
        # commands must each be a hard failure (die), never a warning.
        for cmd in ("--help", "profile create --help", "chat --help"):
            self.assertIn(f'$hermes_bin {cmd}', self.text)
            # Each must be a die failure, not a warn.
            self.assertRegex(self.text, regex(
                rf"die\s+.*\$hermes_bin\s+{re.escape(cmd)}"
            ))
        self.assertIn("die", self.text.lower())

    def test_check_config_check(self):
        self.assertIn("config check", self.text)

    def test_check_zero_toolsets(self):
        self.assertIn("zero", self.text.lower())
        self.assertIn("toolsets", self.text.lower())
        self.assertIn("platform_toolsets", self.text)

    # -- SHA256 manifest --------------------------------------------------

    def test_sha256_manifest_generated(self):
        self.assertIn("generate_manifest", self.text)
        self.assertIn("sha256sum", self.text)
        self.assertIn("MANIFEST_FILE", self.text)

    def test_sha256_manifest_verified(self):
        self.assertIn("verify_manifest", self.text)
        self.assertIn("sha256sum -c", self.text)
        generate_body = self.text.split("generate_manifest()", 1)[1].split(
            "verify_manifest()", 1
        )[0]
        self.assertNotRegex(generate_body, r"sha256_files[^\n]+\|\|\s*true")
        install_body = self.text.split("cmd_install()", 1)[1].split(
            "cmd_uninstall()", 1
        )[0]
        self.assertRegex(install_body, r"generate_manifest[\s\S]+verify_manifest")

    def test_snapshot_begins_before_install_mutation(self):
        install_body = self.text.split("cmd_install()", 1)[1].split(
            "cmd_uninstall()", 1
        )[0]
        self.assertLess(install_body.index("begin_snapshot"), install_body.index("groupadd"))

    def test_staged_version_and_deployed_binary_are_pinned(self):
        self.assertIn("SIGNALDESK_EXPECTED_HERMES_VERSION", self.text)
        self.assertIn("0.19.1", self.text)
        self.assertIn('realpath "$hermes_bin"', self.text)
        self.assertIn("/usr/local/bin/hermes", self.text)

    def test_staged_profile_must_match_reviewed_templates(self):
        self.assertIn('cmp -s "$config_path" "$PROFILE_CONFIG_SRC"', self.text)
        self.assertIn('cmp -s "$hermes_home/SOUL.md" "$PROFILE_SOUL_SRC"', self.text)

    # -- status path ------------------------------------------------------

    def test_status_inside_writable_subtree(self):
        """Status output goes under OP_HOME, not /var/log."""
        self.assertIn("OP_STATUS", self.text)
        self.assertIn("$OP_HOME/status", self.text)
        # The service file has the full status path; the installer defines
        # the variable.  Verify the service file uses the correct path.
        service_text = SERVICE.read_text()
        self.assertIn("status/operator_run_status.json", service_text)
        # No /var/log path assignment anywhere in installer (comments may mention it).
        for line in self.text.splitlines():
            if re.match(r"^\s*[A-Z_]+=/", line):
                self.assertNotIn("/var/log", line, f"/var/log assignment: {line}")

    # -- portal env path --------------------------------------------------

    def test_portal_env_absolute_path(self):
        """Portal env path is /opt/signal.sandalsrocks.com/portal.env."""
        self.assertIn("/opt/signal.sandalsrocks.com/portal.env", self.text)
        self.assertNotIn("/etc/signal.sandalsrocks.com/portal.env", self.text)

    # -- no placeholder env install ---------------------------------------

    def test_no_placeholder_env_install(self):
        """Installer must NOT copy operator.env.example automatically."""
        self.assertIn("not installing placeholder", self.text.lower())
        self.assertIn("manually if needed", self.text.lower())

    # -- uninstall env cleanup --------------------------------------------

    def test_uninstall_removes_optional_env(self):
        """Uninstall must back up and remove optional env file."""
        self.assertIn("ENV_FILE", self.text)
        self.assertIn("rm -f", self.text)

    def test_uninstall_cleans_empty_config_dir(self):
        self.assertIn("rmdir", self.text)
        self.assertIn("empty config dir", self.text.lower())

    # -- verify-permissions verb ------------------------------------------

    def test_verify_permissions_verb(self):
        self.assertIn("cmd_verify_permissions", self.text)
        self.assertIn("verify-permissions", self.text.lower())

    def test_acl_grant_and_read_only_verification_are_separate(self):
        self.assertIn("cmd_grant_input_acls", self.text)
        verify_body = self.text.split("cmd_verify_permissions()", 1)[1].split(
            "validate_backup_id()", 1
        )[0]
        self.assertNotIn("setfacl -m", verify_body)
        self.assertNotIn("apply_intended_read_acl", verify_body)

    def test_readability_probe_opens_files_as_service_user(self):
        self.assertIn("service_user_can_read", self.text)
        helper_body = self.text.split("service_user_can_read()", 1)[1].split(
            "verify_fs_boundaries()", 1
        )[0]
        self.assertIn('open(sys.argv[1], "rb").close()', helper_body)
        verify_body = self.text.split("verify_fs_boundaries()", 1)[1].split(
            "verify_account()", 1
        )[0]
        self.assertNotIn('-- test -r "$p"', verify_body)
        self.assertNotIn('-- test -r "$PORTAL_ENV"', verify_body)

    # -- rollback verb ----------------------------------------------------

    def test_rollback_verb(self):
        self.assertIn("cmd_rollback", self.text)
        self.assertIn("rollback", self.text.lower())

    def test_rollback_restores_backup(self):
        self.assertIn("restoring", self.text.lower())
        self.assertIn("backup_dir", self.text)
        self.assertIn("restore_account_from_snapshot", self.text)
        self.assertIn("restore_path_from_snapshot", self.text)


# ===========================================================================
# operator.env.example contract tests
# ===========================================================================
class EnvExampleContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = ENV_EXAMPLE.read_text()

    def test_no_credentials(self):
        self.assertNotRegex(self.text, r"(sk-[A-Za-z0-9]{20,})", re.IGNORECASE)
        self.assertNotRegex(
            self.text,
            r"(api[_-]?key|token|secret|password)\s*=\s*['\"]?[A-Za-z0-9_]{16,}",
            re.IGNORECASE,
        )

    def test_no_hermes_bin(self):
        """HERMES_BIN is not in the env example (absolute path is in unit)."""
        self.assertNotIn("HERMES_BIN", self.text)

    def test_no_provider_model(self):
        """Provider/model are fixed in the unit, not in env."""
        self.assertNotIn("OPERATOR_PROVIDER", self.text)
        self.assertNotIn("OPERATOR_MODEL", self.text)
        self.assertNotIn("OPERATOR_MAX_TURNS", self.text)

    def test_no_signal_desk_paths(self):
        """Runtime paths are fixed in the unit, not in env."""
        self.assertNotIn("SIGNAL_DESK_RUNTIME", self.text)
        self.assertNotIn("SIGNAL_DESK_OPERATOR_HOME", self.text)

    def test_no_stage_profile(self):
        self.assertNotIn("SIGNALDESK_STAGE_PROFILE", self.text)

    def test_timeout_knob_present(self):
        self.assertIn("OPERATOR_TIMEOUT_SECONDS", self.text)

    def test_max_output_knob_present(self):
        self.assertIn("OPERATOR_MAX_OUTPUT_BYTES", self.text)

    def test_no_auth_material(self):
        self.assertNotIn("auth.json", self.text.lower())
        self.assertNotRegex(self.text, r"oauth", re.IGNORECASE)

    def test_documents_no_secrets(self):
        self.assertIn("no secrets", self.text.lower())
        self.assertIn("credentials", self.text.lower())


# ===========================================================================
# Cross-file contract tests
# ===========================================================================
class CrossFileContractTests(unittest.TestCase):
    """Tests that verify consistency across the deploy/operator files."""

    def test_all_files_exist(self):
        self.assertTrue(SERVICE.exists(), "signaldesk-operator.service missing")
        self.assertTrue(INSTALLER.exists(), "install-signaldesk-operator.sh missing")
        self.assertTrue(ENV_EXAMPLE.exists(), "operator.env.example missing")

    def test_service_user_consistent(self):
        """Both the service file and installer reference the same user."""
        service_text = SERVICE.read_text()
        installer_text = INSTALLER.read_text()
        self.assertIn("signaldesk-agent", service_text)
        self.assertIn("signaldesk-agent", installer_text)

    def test_hermes_home_path_consistent(self):
        """Service HERMES_HOME and installer OP_HERMES_HOME agree."""
        service_text = SERVICE.read_text()
        installer_text = INSTALLER.read_text()
        self.assertIn("HERMES_HOME=/var/lib/signal-desk-operator/hermes", service_text)
        self.assertIn('OP_HERMES_HOME="$OP_HOME/hermes"', installer_text)
        # The installer's OP_HOME expands to the service's operator home.
        self.assertIn('OP_HOME="/var/lib/signal-desk-operator"', installer_text)

    def test_operator_home_consistent(self):
        """Service ReadWritePaths and installer OP_HOME agree."""
        service_text = SERVICE.read_text()
        installer_text = INSTALLER.read_text()
        self.assertIn("/var/lib/signal-desk-operator", service_text)
        self.assertIn("/var/lib/signal-desk-operator", installer_text)

    def test_home_equals_hermes_home_consistent(self):
        """Service HOME=HERMES_HOME and installer use same path."""
        service_text = SERVICE.read_text()
        installer_text = INSTALLER.read_text()
        self.assertIn("HOME=/var/lib/signal-desk-operator/hermes", service_text)
        # The env scrub sets HOME to HERMES_HOME; installer creates the same dir.
        self.assertIn("OP_HERMES_HOME", installer_text)

    def test_status_path_consistent(self):
        """Service --status path and installer OP_STATUS agree."""
        service_text = SERVICE.read_text()
        installer_text = INSTALLER.read_text()
        self.assertIn("status/operator_run_status.json", service_text)
        self.assertIn("OP_STATUS", installer_text)
        self.assertIn("$OP_HOME/status", installer_text)

    def test_runner_dir_consistent(self):
        """Service ExecStart and installer OP_RUNNER_DIR agree."""
        service_text = SERVICE.read_text()
        installer_text = INSTALLER.read_text()
        self.assertIn("/opt/signal-desk-operator", service_text)
        self.assertIn("/opt/signal-desk-operator", installer_text)

    def test_portal_env_consistent(self):
        """Both installer and installer's READONLY_PROD_PATHS use correct portal path."""
        installer_text = INSTALLER.read_text()
        # Portal env should be /opt/signal.sandalsrocks.com/portal.env everywhere.
        self.assertIn("PORTAL_ENV=\"/opt/signal.sandalsrocks.com/portal.env\"", installer_text)
        # The old path must not appear.
        self.assertNotIn("/etc/signal.sandalsrocks.com/portal.env", installer_text)

    def test_no_placeholder_env_reference(self):
        """Installer must NOT mention installing the placeholder env automatically."""
        installer_text = INSTALLER.read_text()
        self.assertIn("not installing placeholder", installer_text.lower())

    def test_absolute_hermes_binary_consistent(self):
        """Service uses /usr/local/bin/hermes; installer not mentioning it in env."""
        service_text = SERVICE.read_text()
        self.assertIn("/usr/local/bin/hermes", service_text)

    def test_no_dot_hermes_anywhere(self):
        """No file in the deploy package uses .hermes as a path in directives."""
        for f in [SERVICE, INSTALLER, ENV_EXAMPLE]:
            text = f.read_text()
            for line in text.splitlines():
                # Skip comments — they may document the rule.
                if line.strip().startswith("#"):
                    continue
                self.assertNotIn("/.hermes", line, f".hermes path found in {f.name}: {line}")

    def test_home_env_consistent_with_hermes_home(self):
        """HOME must equal HERMES_HOME in the service file."""
        service_text = SERVICE.read_text()
        # Extract both values and check they match.
        home_match = re.search(r"^Environment=HOME=(\S+)", service_text, re.MULTILINE)
        hermes_home_match = re.search(r"^Environment=HERMES_HOME=(\S+)", service_text, re.MULTILINE)
        self.assertIsNotNone(home_match, "HOME not set in service")
        self.assertIsNotNone(hermes_home_match, "HERMES_HOME not set in service")
        self.assertEqual(home_match.group(1), hermes_home_match.group(1),
                         "HOME must equal HERMES_HOME for env scrub consistency")

    def test_verify_permissions_mentioned_in_usage(self):
        """verify-permissions verb is listed in the usage header."""
        header = INSTALLER.read_text()[:2200]
        self.assertIn("verify-permissions", header)


# ===========================================================================
# Operator README contract tests
# ===========================================================================
class OperatorReadmeContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.readme = (ROOT / "operator" / "README.md").read_text()

    def test_deployed_package_remains_manual_and_unscheduled(self):
        """README records the verified deploy without implying autonomy."""
        self.assertRegex(self.readme, regex(r"staged\s+and\s+installed\s+on\s+VPS2", re.IGNORECASE))
        self.assertRegex(self.readme, regex(r"service\s+remains\s+manual\s+and\s+disabled", re.IGNORECASE))
        self.assertRegex(self.readme, regex(r"no\s+timer", re.IGNORECASE))

    def test_production_target_matches_read_only_vps2_preflight(self):
        """README records the observed VPS2 OS and split Python runtimes."""
        self.assertIn("Ubuntu 26.04", self.readme)
        self.assertIn("Python 3.14", self.readme)
        self.assertIn("managed Python 3.11", self.readme)
        self.assertIn("VPS2", self.readme)

    def test_read_only_preflight_preceded_verified_staged_install(self):
        """README distinguishes the initial probe from later deployment."""
        self.assertRegex(
            self.readme,
            regex(r"read-only\s+VPS2\s+preflight", re.IGNORECASE),
        )
        self.assertRegex(self.readme, regex(r"After\s+that\s+preflight", re.IGNORECASE))
        self.assertIn("manual model-backed oneshot", self.readme)

    def test_vps_isolation_package_section_present(self):
        self.assertIn("VPS isolation package", self.readme)


# ===========================================================================
# Python syntax and compile tests
# ===========================================================================
class SyntaxAndCompileTests(unittest.TestCase):
    """Verify Python files compile and the installer has valid bash syntax."""

    def test_runner_compiles(self):
        result = subprocess.run(
            ["python3", "-m", "py_compile", str(ROOT / "run_signaldesk_operator.py")],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            self.fail(f"runner compile failed:\n{result.stderr}")

    def test_lib_compiles(self):
        result = subprocess.run(
            ["python3", "-m", "py_compile", str(ROOT / "signaldesk_operator.py")],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            self.fail(f"lib compile failed:\n{result.stderr}")

    def test_installer_bash_syntax(self):
        result = subprocess.run(
            ["bash", "-n", str(INSTALLER)],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            self.fail(f"bash -n failed:\n{result.stderr}")

    def test_deploy_test_compiles(self):
        result = subprocess.run(
            ["python3", "-m", "py_compile", str(__file__)],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            self.fail(f"deploy test compile failed:\n{result.stderr}")

    def test_operator_test_compiles(self):
        result = subprocess.run(
            ["python3", "-m", "py_compile",
             str(ROOT / "tests" / "test_signaldesk_operator.py")],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            self.fail(f"operator test compile failed:\n{result.stderr}")


class InstallerBehaviorTests(unittest.TestCase):
    """Exercise safety-critical shell helpers without requiring root."""

    def run_sourced(self, body: str) -> subprocess.CompletedProcess[str]:
        command = f"source {str(INSTALLER)!r}\n{body}"
        return subprocess.run(
            ["bash", "-c", command], capture_output=True, text=True
        )

    def test_manifest_verifies_then_detects_tamper(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            first = root / "runner.py"
            second = root / "config.yaml"
            manifest = root / "manifest.sha256"
            first.write_text("runner\n")
            second.write_text("tools: []\n")
            create = self.run_sourced(
                f'MANIFEST_FILE={str(manifest)!r}\n'
                f'generate_manifest "$MANIFEST_FILE" {str(first)!r} {str(second)!r}\n'
                'verify_manifest\n'
            )
            self.assertEqual(create.returncode, 0, create.stderr)
            self.assertTrue(manifest.exists())
            self.assertIn(str(first), manifest.read_text())

            first.write_text("tampered\n")
            verify = self.run_sourced(
                f'MANIFEST_FILE={str(manifest)!r}\nverify_manifest\n'
            )
            self.assertNotEqual(verify.returncode, 0)
            self.assertIn("manifest verification failed", verify.stderr.lower())

    def test_backup_path_preserves_full_directory_structure(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "source_with_underscores" / "nested" / "file.txt"
            source.parent.mkdir(parents=True)
            source.write_text("keep\n")
            backup = root / "backups"
            result = self.run_sourced(
                f'BACKUP_ROOT={str(backup)!r}\nNOW=20260804T120000Z\n'
                'is_managed_backup_path() { return 0; }\n'
                f'backup_path {str(source)!r}\n'
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            expected = backup / "20260804T120000Z" / "rootfs" / source.relative_to("/")
            self.assertEqual(expected.read_text(), "keep\n")

    def test_rollback_requires_explicit_valid_id(self):
        with tempfile.TemporaryDirectory() as raw:
            result = self.run_sourced(
                f'BACKUP_ROOT={raw!r}\nrequire_root() {{ :; }}\ncmd_rollback ""\n'
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("requires an explicit backup id", result.stderr.lower())

    def test_zero_tool_verifier_rejects_nonempty_result(self):
        with tempfile.TemporaryDirectory() as raw:
            fake = Path(raw) / "fake-python"
            fake.write_text('#!/bin/sh\nprintf \'%s\\n\' \'{"cli_toolsets":["terminal"],"count":1}\'\n')
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            result = self.run_sourced(
                f'verify_zero_cli_toolsets {str(fake)!r} {raw!r}\n'
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not empty", result.stderr.lower())

    def test_zero_tool_verifier_accepts_empty_result(self):
        with tempfile.TemporaryDirectory() as raw:
            fake = Path(raw) / "fake-python"
            fake.write_text('#!/bin/sh\nprintf \'%s\\n\' \'{"cli_toolsets":[],"count":0}\'\n')
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            result = self.run_sourced(
                f'verify_zero_cli_toolsets {str(fake)!r} {raw!r}\n'
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_staged_python_runtime_accepts_python313(self):
        with tempfile.TemporaryDirectory() as raw:
            fake = Path(raw) / "fake-python"
            fake.write_text("#!/bin/sh\nprintf '3.13.7|0.19.1\\n'\n")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            result = self.run_sourced(
                f'verify_staged_python_runtime {str(fake)!r} 0.19.1\n'
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_staged_python_runtime_rejects_system_python314(self):
        with tempfile.TemporaryDirectory() as raw:
            fake = Path(raw) / "fake-python"
            fake.write_text("#!/bin/sh\nprintf '3.14.4|0.19.1\\n'\n")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            result = self.run_sourced(
                f'verify_staged_python_runtime {str(fake)!r} 0.19.1\n'
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("requires python >=3.11,<3.14", result.stderr.lower())

    def test_staged_python_runtime_rejects_wrong_hermes_package(self):
        with tempfile.TemporaryDirectory() as raw:
            fake = Path(raw) / "fake-python"
            fake.write_text("#!/bin/sh\nprintf '3.13.7|0.20.0\\n'\n")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            result = self.run_sourced(
                f'verify_staged_python_runtime {str(fake)!r} 0.19.1\n'
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("unexpected hermes package version", result.stderr.lower())

    def test_installer_uses_real_hermes_toolset_resolver(self):
        text = INSTALLER.read_text()
        self.assertIn(
            "from hermes_cli.tools_config import _get_platform_tools", text
        )
        self.assertIn("include_default_mcp_servers=False", text)
        self.assertNotIn("hermes_sdk.config", text)

    def test_runtime_env_validator_rejects_credential_variable(self):
        with tempfile.TemporaryDirectory() as raw:
            env_file = Path(raw) / "operator.env"
            env_file.write_text("OPENAI_API_KEY=not-a-real-key\n")
            result = self.run_sourced(
                f'verify_runtime_env_file {str(env_file)!r}\n'
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("unsupported variable", result.stderr.lower())


if __name__ == "__main__":
    unittest.main()
