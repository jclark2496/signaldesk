#!/usr/bin/env bash
#
# install-signaldesk-operator.sh
#
# VPS isolation package for the SignalDesk Operator v1.
#
# Verbs:
#   check                Non-destructive staging/check. Verifies a staged Hermes
#                        binary and home, exercises --help commands, checks the
#                        staged config resolves zero CLI toolsets, and confirms
#                        source file hygiene. Makes NO system changes and never
#                        provisions a credential.
#   install              Create the dedicated unprivileged service account +
#                        isolated Hermes home, install root-owned runner/prompt
#                        files and operator-owned writable dirs, and install a
#                        manually invoked systemd ONESHOT service. Installs NO
#                        timer, enables nothing, starts nothing, and runs NO
#                        production analysis.
#   uninstall            Back up non-secret managed state, then remove the
#                        service, code/policy, ACLs, and optional env file.
#                        Private Hermes state/account stay by default; explicit
#                        confirmed purge is irreversible.
#   grant-input-acls     Mutating ACL refresh.  Backs up current ACLs for the
#                        exact intended input files, re-asserts a named user
#                        read-only ACL on each, then verifies every input is
#                        readable.  Run before every manual context build to
#                        re-apply ACLs that production inode replacement may
#                        have orphaned.
#   verify-permissions   Non-destructive permission and integrity check.
#                        Verifies the installed account, the SHA256 manifest
#                        (hard gate), intended-input readability (hard gate),
#                        portal env concealment, and filesystem boundary
#                        invariants.  NEVER calls setfacl.  Read-only.
#   rollback <ID>        Restore a specific backup by timestamp/ID (e.g.
#                        "20260804T120000Z").  The ID is a mandatory positional
#                        argument; the command never silently chooses the
#                        latest backup.
#
# Every production-changing step is backed up first.  The script never runs the
# operator, never creates a timer, and never writes to /opt/signal-desk-data.
#
set -euo pipefail

# ---------------------------------------------------------------------------
# Portable SHA256 command
# ---------------------------------------------------------------------------
sha256_files() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$@"
  else
    shasum -a 256 "$@"
  fi
}

sha256_check() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c "$1"
  else
    shasum -a 256 -c "$1"
  fi
}

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SCRIPT_SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_SRC/../.." && pwd)"

SERVICE_NAME="signaldesk-operator"
SERVICE_UNIT_SRC="$SCRIPT_SRC/signaldesk-operator.service"
ENV_EXAMPLE_SRC="$SCRIPT_SRC/operator.env.example"

OPERATOR_RUNNER_SRC="$REPO_DIR/run_signaldesk_operator.py"
OPERATOR_LIB_SRC="$REPO_DIR/signaldesk_operator.py"
OPERATOR_PUBLISHER_SRC="$REPO_DIR/publish_signaldesk_operator_brief.py"
PROFILE_CONFIG_SRC="$REPO_DIR/operator/profile/config.yaml.example"
PROFILE_SOUL_SRC="$REPO_DIR/operator/profile/SOUL.md"
PROMPTS_SRC="$REPO_DIR/operator/prompts"

SERVICE_USER="signaldesk-agent"
SERVICE_GROUP="signaldesk-agent"
SERVICE_SHELL="/usr/sbin/nologin"

OP_HOME="/var/lib/signal-desk-operator"          # dedicated operator home
OP_HERMES_HOME="$OP_HOME/hermes"                 # isolated Hermes home (no .hermes nesting)
OP_ARTIFACTS="$OP_HOME/artifacts"                # validated last-good artifacts
OP_STAGING="$OP_HOME/staging"                    # temporary model output
OP_CONTEXT="$OP_HOME/context"                    # deterministic operator context
OP_STATUS="$OP_HOME/status"                      # operator run status records
OP_RUNNER_DIR="/opt/signal-desk-operator"        # root-owned runner/prompts
ENV_FILE="/etc/signal-desk-operator/operator.env"
SYSTEMD_UNIT="/etc/systemd/system/$SERVICE_NAME.service"

PROD_RUNTIME="/opt/signal-desk-data"             # read-only production input
WEB_ROOT="/var/www/signal.sandalsrocks.com"      # must never be writable
PORTAL_ENV="/opt/signal.sandalsrocks.com/portal.env"

BACKUP_ROOT="${SIGNALDESK_BACKUP_DIR:-/var/backups/signal-desk-operator}"
NOW="$(date -u +%Y%m%dT%H%M%SZ)"

# SHA256 manifest of installed files (absolute paths in the manifest,
# readable from any cwd).  Stored root:root 0444.
MANIFEST_FILE="$OP_RUNNER_DIR/.sha256_manifest"

# ---------------------------------------------------------------------------
# Read-only production paths the service user must NOT be able to write.
# ---------------------------------------------------------------------------
READONLY_PROD_PATHS=(
  "$PROD_RUNTIME/desk_roster.json"
  "$PROD_RUNTIME/results"
  "$PROD_RUNTIME/web"
  "$PROD_RUNTIME/team_ideas.json"
  "$PROD_RUNTIME/run_signal_desk_refresh_vps.sh"
  "$PROD_RUNTIME/refresh_api_runner.py"   # gateway
  "$PROD_RUNTIME/gateway.py"              # gateway
  "$WEB_ROOT"
  "$PORTAL_ENV"
  "/etc/systemd/system"
)

# ---------------------------------------------------------------------------
# Intended read-only inputs the service user MAY read (for context building).
# ---------------------------------------------------------------------------
INTENDED_READ_INPUTS=(
  "$PROD_RUNTIME/signals.json"
  "$PROD_RUNTIME/desk_roster.json"
  "$PROD_RUNTIME/results/roster_observations_v2.jsonl"
  "$PROD_RUNTIME/results/roster_observations_v2_latest.json"
  "$PROD_RUNTIME/results/roster_review_latest.json"
  "$PROD_RUNTIME/results/pattern_stats.json"
)

# Named ACL entry for the service user on intended-read files.
# Applied with setfacl -m, verified with getfacl, removed on uninstall.
# Use a named user entry (not a default directory ACL, not a supplementary
# root group) so that only the exact files gain read access.
ACL_USER="$SERVICE_USER"

# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------
say()  { printf '\033[1;32m[signaldesk-operator]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[signaldesk-operator]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[signaldesk-operator]\033[0m %s\n' "$*" >&2; exit 1; }

command_exists() { command -v "$1" >/dev/null 2>&1; }

require_root() {
  [ "$(id -u)" -eq 0 ] || die "install and uninstall require root. Run: sudo $0 $1"
}

# ---------------------------------------------------------------------------
# The optional process env is intentionally non-secret. Validate names without
# sourcing/evaluating values before any backup could copy it.
# ---------------------------------------------------------------------------
verify_runtime_env_file() {
  local env_path="$1" line key
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line#"${line%%[![:space:]]*}"}"
    [ -z "$line" ] && continue
    [[ "$line" == \#* ]] && continue
    [[ "$line" =~ ^([A-Za-z_][A-Za-z0-9_]*)= ]] \
      || die "malformed runtime environment line in $env_path"
    key="${BASH_REMATCH[1]}"
    case "$key" in
      OPERATOR_TIMEOUT_SECONDS|OPERATOR_MAX_OUTPUT_BYTES) ;;
      *) die "unsupported variable '$key' in $env_path; credentials are forbidden here" ;;
    esac
  done < "$env_path"
}

# ---------------------------------------------------------------------------
# Back up a path (file or dir) into BACKUP_ROOT/NOW/rootfs/ preserving the
# absolute-relative directory structure.  Never flattens paths.
# ---------------------------------------------------------------------------
backup_path() {
  local src="$1"
  is_managed_backup_path "$src" \
    || die "refusing to back up unmanaged path: $src"
  if [ "$src" = "$ENV_FILE" ] && [ -f "$src" ]; then
    verify_runtime_env_file "$src"
  fi
  local snapshot="$BACKUP_ROOT/$NOW"
  mkdir -p "$snapshot/rootfs" "$snapshot/meta"
  local state="absent"
  if [ -e "$src" ]; then
    local rel="${src#/}"
    local dest="$snapshot/rootfs/$rel"
    mkdir -p "$(dirname "$dest")"
    cp -a "$src" "$dest"
    state="present"
    say "backed up $src -> $dest"
  fi
  printf '%s|%s\n' "$src" "$state" >> "$snapshot/meta/paths"
}

is_managed_backup_path() {
  case "$1" in
    "$SYSTEMD_UNIT"|"$OP_RUNNER_DIR"|"$ENV_FILE"|\
    "$OP_HERMES_HOME/config.yaml"|"$OP_HERMES_HOME/SOUL.md"|\
    "$OP_ARTIFACTS"|"$OP_STAGING"|"$OP_CONTEXT"|"$OP_STATUS") return 0 ;;
    *) return 1 ;;
  esac
}

backup_managed_state() {
  local p
  for p in \
    "$SYSTEMD_UNIT" "$OP_RUNNER_DIR" "$ENV_FILE" \
    "$OP_HERMES_HOME/config.yaml" "$OP_HERMES_HOME/SOUL.md" \
    "$OP_ARTIFACTS" "$OP_STAGING" "$OP_CONTEXT" "$OP_STATUS"; do
    backup_path "$p"
  done
}

begin_snapshot() {
  local snapshot="$BACKUP_ROOT/$NOW"
  [ ! -e "$snapshot" ] \
    || die "backup snapshot already exists: $snapshot (retry after the UTC second changes)"
  mkdir -p "$snapshot/rootfs" "$snapshot/acls" "$snapshot/meta"
  chmod 0700 "$snapshot" "$snapshot/meta"

  if getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
    local passwd_row
    passwd_row="$(getent passwd "$SERVICE_USER")"
    printf 'present|%s|%s|%s|%s\n' \
      "$(printf '%s' "$passwd_row" | cut -d: -f3)" \
      "$(printf '%s' "$passwd_row" | cut -d: -f4)" \
      "$(printf '%s' "$passwd_row" | cut -d: -f6)" \
      "$(printf '%s' "$passwd_row" | cut -d: -f7)" \
      > "$snapshot/meta/account"
  else
    printf 'absent\n' > "$snapshot/meta/account"
  fi
  if getent group "$SERVICE_GROUP" >/dev/null 2>&1; then
    printf 'present|%s\n' "$(getent group "$SERVICE_GROUP" | cut -d: -f3)" \
      > "$snapshot/meta/group"
  else
    printf 'absent\n' > "$snapshot/meta/group"
  fi
  chmod 0600 "$snapshot/meta/account" "$snapshot/meta/group"
  : > "$snapshot/meta/paths"
  chmod 0600 "$snapshot/meta/paths"
  say "opened rollback snapshot $snapshot"
}

restore_path_from_snapshot() {
  local rootfs="$1" target="$2"
  local saved="$rootfs/${target#/}"
  rm -rf "$target"
  if [ -e "$saved" ]; then
    mkdir -p "$(dirname "$target")"
    cp -a "$saved" "$target"
    say "restored: $target"
  else
    say "restored absence: $target"
  fi
}

restore_account_from_snapshot() {
  local backup_dir="$1"
  local account_file="$backup_dir/meta/account"
  local group_file="$backup_dir/meta/group"
  [ -f "$account_file" ] || die "backup lacks account metadata: $account_file"
  [ -f "$group_file" ] || die "backup lacks group metadata: $group_file"

  local account_state group_state
  account_state="$(cut -d'|' -f1 "$account_file")"
  group_state="$(cut -d'|' -f1 "$group_file")"

  # Never orphan a credential/state file that was provisioned after the
  # selected snapshot. Private Hermes state is outside rollback scope.
  local private_entry=""
  if [ -d "$OP_HERMES_HOME" ]; then
    private_entry="$(find "$OP_HERMES_HOME" -mindepth 1 -maxdepth 1 \
      ! -name config.yaml ! -name SOUL.md -print -quit)"
  fi
  if [ "$account_state" = "absent" ] && [ -n "$private_entry" ]; then
    warn "selected snapshot predates the account, but private Hermes state exists; preserving service account/group"
    return 0
  fi

  if [ "$account_state" = "present" ] && getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
    local current saved
    current="$(getent passwd "$SERVICE_USER" | cut -d: -f3,4,6,7 | tr ':' '|')"
    saved="$(cut -d'|' -f2- "$account_file")"
    if [ "$current" = "$saved" ]; then
      verify_account "$SERVICE_USER"
      return 0
    fi
  fi

  if getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
    userdel "$SERVICE_USER" || die "failed to remove current $SERVICE_USER during rollback"
  fi
  if getent group "$SERVICE_GROUP" >/dev/null 2>&1; then
    groupdel "$SERVICE_GROUP" || die "failed to remove current $SERVICE_GROUP during rollback"
  fi

  if [ "$group_state" = "present" ]; then
    local saved_group_gid
    saved_group_gid="$(cut -d'|' -f2 "$group_file")"
    groupadd --system --gid "$saved_group_gid" "$SERVICE_GROUP"
  fi
  if [ "$account_state" = "present" ]; then
    local saved_uid saved_gid saved_home saved_shell
    IFS='|' read -r _ saved_uid saved_gid saved_home saved_shell < "$account_file"
    getent group "$SERVICE_GROUP" >/dev/null 2>&1 \
      || groupadd --system --gid "$saved_gid" "$SERVICE_GROUP"
    useradd --system --uid "$saved_uid" --gid "$saved_gid" \
      --home-dir "$saved_home" --shell "$saved_shell" "$SERVICE_USER"
    passwd -l "$SERVICE_USER" >/dev/null 2>&1 || true
    verify_account "$SERVICE_USER"
  fi
}

restore_recorded_paths() {
  local backup_dir="$1"
  local path_manifest="$backup_dir/meta/paths"
  [ -f "$path_manifest" ] || die "backup lacks managed-path manifest: $path_manifest"
  local target state
  while IFS='|' read -r target state; do
    [ -n "$target" ] || continue
    is_managed_backup_path "$target" \
      || die "backup requests unmanaged restore path: $target"
    [ "$state" = "present" ] || [ "$state" = "absent" ] \
      || die "invalid path state for $target: $state"
    restore_path_from_snapshot "$backup_dir/rootfs" "$target"
    if [ "$state" = "present" ] && [ ! -e "$target" ]; then
      die "expected restored path is absent: $target"
    fi
  done < "$path_manifest"
}

# ---------------------------------------------------------------------------
# Generate SHA256 manifest for installed files.
# Entries use absolute paths so `sha256sum -c` works reliably from any cwd.
# ---------------------------------------------------------------------------
generate_manifest() {
  local manifest="$1"; shift
  mkdir -p "$(dirname "$manifest")"
  local f
  for f in "$@"; do
    [ -f "$f" ] || die "cannot create manifest — installed file missing: $f"
  done
  sha256_files "$@" > "$manifest"
  if [ "$(id -u)" -eq 0 ]; then
    chown root:root "$manifest" || die "failed to set root ownership on manifest"
  fi
  chmod 0444 "$manifest"
  say "SHA256 manifest written: $manifest (0444, absolute paths)"
}

# ---------------------------------------------------------------------------
# Verify installed SHA256 manifest.  Hard gate — dies on any failure.
# ---------------------------------------------------------------------------
verify_manifest() {
  if [ ! -f "$MANIFEST_FILE" ]; then
    die "no SHA256 manifest found at $MANIFEST_FILE — run install first"
  fi
  if ! sha256_check "$MANIFEST_FILE" >/dev/null 2>&1; then
    warn "SHA256 manifest verification FAILED — some installed files have been modified"
    sha256_check "$MANIFEST_FILE" 2>&1 | grep -v ': OK$' || true
    die "manifest verification failed (hard gate)"
  fi
  say "SHA256 manifest verified: all installed files match"
}

usage() {
  # Dynamically derives the header from the comment block.
  sed -n '2,28p' "$0" | sed 's/^# \?//'
  exit 0
}

# ---------------------------------------------------------------------------
# Confirm setfacl and getfacl are available (preflight).
# ---------------------------------------------------------------------------
require_acl_tools() {
  command_exists setfacl || die "setfacl is required but not installed. Install acl package."
  command_exists getfacl || die "getfacl is required but not installed. Install acl package."
  say "ACL tools (setfacl/getfacl) available."
}

# ---------------------------------------------------------------------------
# Save exact-file ACLs before any ACL mutation. getfacl -p stores the absolute
# source path inside each snapshot, so rollback never reconstructs paths.
# ---------------------------------------------------------------------------
backup_intended_acls() {
  local p
  require_acl_tools
  for p in "${INTENDED_READ_INPUTS[@]}"; do
    [ -e "$p" ] || die "cannot back up ACL — intended input missing: $p"
    local acl_snapshot="$BACKUP_ROOT/$NOW/acls/$(echo "$p" | tr '/' '_').acl"
    mkdir -p "$(dirname "$acl_snapshot")"
    getfacl -p "$p" > "$acl_snapshot" \
      || die "failed to back up ACL for $p"
  done
}

# ---------------------------------------------------------------------------
# Apply a named read-only ACL for the service user to exact intended files.
# No default ACL, no supplementary root group.  Fails hard on missing inputs.
# Caller must invoke backup_intended_acls first.
# ---------------------------------------------------------------------------
apply_intended_read_acl() {
  local p
  require_acl_tools
  for p in "${INTENDED_READ_INPUTS[@]}"; do
    [ -e "$p" ] || die "cannot apply ACL — intended input missing: $p"
    # Apply named user read-only ACL (no execute, no inheritance).
    setfacl -m "u:${ACL_USER}:r" "$p"
    say "ACL granted: u:${ACL_USER}:r on $p"
  done
}

# ---------------------------------------------------------------------------
# Remove the named ACL entry from exact existing intended-read files.
# ---------------------------------------------------------------------------
remove_intended_read_acl() {
  local p
  for p in "${INTENDED_READ_INPUTS[@]}"; do
    [ -e "$p" ] || die "cannot remove ACL — intended input missing: $p"
    setfacl -x "u:${ACL_USER}" "$p" \
      || die "failed to remove ACL u:${ACL_USER} from $p"
    say "ACL removed: u:${ACL_USER} from $p"
  done
}

# ---------------------------------------------------------------------------
# Verify that the staged interpreter is compatible with the pinned Hermes
# release and actually owns that exact installed package.  VPS2's system
# Python is 3.14, while Hermes 0.19.1 declares Python >=3.11,<3.14, so the
# staged runtime must remain separate from /usr/bin/python3.
# ---------------------------------------------------------------------------
verify_staged_python_runtime() {
  local hermes_python="$1" expected_version="$2"
  [ -x "$hermes_python" ] \
    || die "SIGNALDESK_STAGE_HERMES_PYTHON not found or not executable: $hermes_python"

  local runtime_info python_version package_version
  runtime_info=$("$hermes_python" -c '
import sys
from importlib.metadata import version
package_version = version("hermes-agent")
print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}|{package_version}")
' 2>&1) || die "failed to inspect staged Hermes Python/package: $runtime_info"
  [[ "$runtime_info" == *"|"* ]] \
    || die "unexpected staged Hermes Python inspection output: $runtime_info"
  python_version="${runtime_info%%|*}"
  package_version="${runtime_info#*|}"

  case "$python_version" in
    3.11.*|3.12.*|3.13.*) ;;
    *) die "Hermes 0.19.1 requires Python >=3.11,<3.14; staged interpreter reported $python_version" ;;
  esac
  [ "$package_version" = "$expected_version" ] \
    || die "unexpected Hermes package version in staged Python: $package_version (expected $expected_version)"
  say "staged Hermes runtime: Python $python_version, hermes-agent $package_version"
}

# ---------------------------------------------------------------------------
# Verify a staged Hermes binary, its home, and its config.
# Returns 0 on success, dies on failure.
# ---------------------------------------------------------------------------
verify_staged_hermes() {
  local hermes_bin="$1" hermes_home="$2" hermes_python="$3"
  local expected_version="${SIGNALDESK_EXPECTED_HERMES_VERSION:-0.19.1}"

  verify_staged_python_runtime "$hermes_python" "$expected_version"

  [ -x "$hermes_bin" ] || die "staged Hermes binary not found or not executable: $hermes_bin"
  [ "$(realpath "$hermes_bin")" = "/usr/local/bin/hermes" ] \
    || die "staged Hermes binary must resolve to /usr/local/bin/hermes because the unit pins that path"
  say "staged Hermes binary: $hermes_bin"

  local version
  version="$("$hermes_bin" --version 2>/dev/null)" || die "'$hermes_bin --version' failed."
  local version_line="${version%%$'\n'*}"
  { [ "$version_line" = "Hermes Agent v$expected_version" ] || \
    [[ "$version_line" == "Hermes Agent v$expected_version "* ]]; } \
    || die "unexpected Hermes version: $version_line (expected $expected_version)"
  say "Hermes version: $version_line"

  "$hermes_bin" --help >/dev/null 2>&1 || die "'$hermes_bin --help' failed."
  say "'$hermes_bin --help' ok"

  "$hermes_bin" profile create --help >/dev/null 2>&1 || die "'$hermes_bin profile create --help' failed."
  say "'$hermes_bin profile create --help' ok"

  "$hermes_bin" chat --help >/dev/null 2>&1 || die "'$hermes_bin chat --help' failed."
  say "'$hermes_bin chat --help' ok"

  # Verify config exists and passes hermes config check.
  local config_path="$hermes_home/config.yaml"
  [ -f "$config_path" ] || die "staged config not found: $config_path"
  say "staged config: $config_path"

  HERMES_HOME="$hermes_home" "$hermes_bin" config check >/dev/null 2>&1 \
    || die "'hermes config check' failed for staged config at $hermes_home"
  say "'hermes config check' ok for staged config"

  # Verify resolved CLI toolsets are exactly zero.
  verify_zero_cli_toolsets "$hermes_python" "$hermes_home"

  # The staged profile must be byte-for-byte identical to the reviewed files
  # that install will deploy; otherwise check could validate one profile and
  # install another.
  cmp -s "$config_path" "$PROFILE_CONFIG_SRC" \
    || die "staged config does not exactly match reviewed template $PROFILE_CONFIG_SRC"
  [ -f "$hermes_home/SOUL.md" ] \
    || die "staged SOUL.md not found: $hermes_home/SOUL.md"
  cmp -s "$hermes_home/SOUL.md" "$PROFILE_SOUL_SRC" \
    || die "staged SOUL.md does not exactly match reviewed template $PROFILE_SOUL_SRC"
}

# ---------------------------------------------------------------------------
# Use the staged Hermes Python to load config.yaml and require
# _get_platform_tools(config, 'cli') sorted result is exactly [].
# Prints a single machine-checkable integer count.
# ---------------------------------------------------------------------------
verify_zero_cli_toolsets() {
  local hermes_python="$1" hermes_home="$2"
  [ -x "$hermes_python" ] || die "SIGNALDESK_STAGE_HERMES_PYTHON not found or not executable: $hermes_python"
  say "staged Hermes Python: $hermes_python"

  local output rc
  output=$(HERMES_HOME="$hermes_home" "$hermes_python" -c "
import json, os, sys
try:
    import yaml
    from hermes_cli.tools_config import _get_platform_tools
except Exception as exc:
    json.dump({'error': f'{type(exc).__name__}: {exc}'}, sys.stdout)
    sys.exit(1)
try:
    config_path = os.path.join(os.environ['HERMES_HOME'], 'config.yaml')
    with open(config_path, 'r', encoding='utf-8') as handle:
        config = yaml.safe_load(handle) or {}
    toolsets = sorted(_get_platform_tools(config, 'cli', include_default_mcp_servers=False))
    json.dump({'cli_toolsets': toolsets, 'count': len(toolsets)}, sys.stdout)
except Exception as exc:
    json.dump({'error': f'{type(exc).__name__}: {exc}'}, sys.stdout)
    sys.exit(1)
" 2>&1) && rc=0 || rc=$?

  if [ "$rc" -ne 0 ]; then
    die "zero-tool verification FAILED for staged config at $hermes_home — output: $output"
  fi

  local count
  count=$(printf '%s' "$output" | python3 -c "
import json, sys
d = json.load(sys.stdin)
if 'cli_toolsets' not in d:
    sys.exit(2)
if d['cli_toolsets'] != []:
    sys.exit(3)
print(d.get('count', 0))
" 2>/dev/null) || case $? in
    2) die "zero-tool verification produced unexpected JSON: $output" ;;
    3) die "resolved CLI toolsets are not empty — check config's platform_toolsets.cli: [] — output: $output" ;;
    *) die "zero-tool verification parsing failed — output: $output" ;;
  esac

  say "resolved CLI toolsets: $count (verified via $hermes_python resolver)"
}

# ===========================================================================
# check — non-destructive staging/verification.
# ===========================================================================
cmd_check() {
  say "staging/check mode (non-destructive)."

  # 1. Source files present and reviewed.
  for f in "$SERVICE_UNIT_SRC" "$ENV_EXAMPLE_SRC" "$OPERATOR_RUNNER_SRC" \
           "$OPERATOR_LIB_SRC" "$PROFILE_CONFIG_SRC" "$PROFILE_SOUL_SRC"; do
    [ -f "$f" ] || die "missing source file: $f"
    say "source present: $f"
  done
  [ -d "$PROMPTS_SRC" ] || die "missing prompts dir: $PROMPTS_SRC"
  local prompt
  for prompt in "$PROMPTS_SRC"/*.md; do
    [ -f "$prompt" ] || die "missing prompt file: $prompt"
  done

  # 2. Require explicit absolute staged Hermes binary, home, and python.
  local hermes_bin="${SIGNALDESK_STAGE_HERMES_BIN:-}"
  local hermes_home="${SIGNALDESK_STAGE_HERMES_HOME:-}"
  local hermes_python="${SIGNALDESK_STAGE_HERMES_PYTHON:-}"
  for var in SIGNALDESK_STAGE_HERMES_BIN SIGNALDESK_STAGE_HERMES_HOME SIGNALDESK_STAGE_HERMES_PYTHON; do
    [ -n "${!var:-}" ] || die "$var is required — set it to the absolute path of a staged resource"
  done
  for var in SIGNALDESK_STAGE_HERMES_BIN SIGNALDESK_STAGE_HERMES_HOME SIGNALDESK_STAGE_HERMES_PYTHON; do
    [[ "${!var}" == /* ]] || die "$var must be an absolute path: ${!var}"
  done

  verify_staged_hermes "$hermes_bin" "$hermes_home" "$hermes_python"

  # 3. Target paths must not already be installed (unless re-running).
  if [ -e "$SYSTEMD_UNIT" ]; then
    warn "$SYSTEMD_UNIT already exists — install will back up and replace it."
  fi
  if getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
    warn "user $SERVICE_USER already exists — install will verify it."
  fi

  # 4. No credentials may be committed in the example env.
  if grep -qE '(sk-[A-Za-z0-9]{20,}|api[_-]?key[^=]*=[A-Za-z0-9]{16,})' "$ENV_EXAMPLE_SRC"; then
    die "operator.env.example looks like it contains a real credential."
  fi

  # 5. Verify installed SHA256 manifest if present (hard gate only if exists).
  if [ -f "$MANIFEST_FILE" ]; then
    verify_manifest
  else
    say "no manifest yet (fresh check) — install will create one."
  fi

  # 6. ACL tools preflight.
  require_acl_tools

  say "check passed — no system changes made."
}

# ===========================================================================
# Operating-system permission boundary proof.
# ===========================================================================
service_user_can_read() {
  runuser -u "$SERVICE_USER" -- python3 -c \
    'import sys; open(sys.argv[1], "rb").close()' "$1"
}

verify_fs_boundaries() {
  say "proving the service user cannot mutate SignalDesk production state..."

  local p d

  # Negative (not writable by service user) — DAC-level checks.
  for p in "${READONLY_PROD_PATHS[@]}"; do
    if [ -e "$p" ]; then
      if runuser -u "$SERVICE_USER" -- test -w "$p"; then
        die "FAIL: service user can WRITE protected path $p"
      fi
      say "negative check ok (not writable): $p"
    else
      warn "skip write-check (absent): $p"
    fi
  done

  # Positive: only the operator writable dirs.
  for d in "$OP_ARTIFACTS" "$OP_STAGING" "$OP_CONTEXT" "$OP_STATUS"; do
    runuser -u "$SERVICE_USER" -- test -w "$d" \
      || die "FAIL: service user cannot write the operator dir $d"
    say "positive check ok (writable): $d"
  done

  # Intended read-only inputs are readable.
  for p in "${INTENDED_READ_INPUTS[@]}"; do
    [ -e "$p" ] || die "FAIL: intended input is absent: $p"
    service_user_can_read "$p" \
      || die "FAIL: service user cannot READ intended input $p"
    say "read check ok: $p"
  done

  # The portal env must NOT be readable by the service user.
  if [ -e "$PORTAL_ENV" ]; then
    if service_user_can_read "$PORTAL_ENV" 2>/dev/null; then
      die "FAIL: service user can READ portal env $PORTAL_ENV"
    fi
    say "negative read check ok (not readable): $PORTAL_ENV"
  fi

  # Read containment for gateway state dir, web root, and systemd is enforced
  # by the unit's InaccessiblePaths directives, not by runuser read probes on
  # world-readable directories.  Verify the installed unit has the directives.
  for d in "/opt/signal.sandalsrocks.com" "$WEB_ROOT" "/etc/systemd/system"; do
    if [ -e "$d" ] && runuser -u "$SERVICE_USER" -- test -w "$d"; then
      die "FAIL: service user can WRITE $d"
    fi
    say "negative write check ok (DAC): $d"
  done
  if [ -f "$SYSTEMD_UNIT" ]; then
    grep -q "InaccessiblePaths=-/opt/signal.sandalsrocks.com" "$SYSTEMD_UNIT" \
      || die "unit file lacks InaccessiblePaths for /opt/signal.sandalsrocks.com"
    grep -q "InaccessiblePaths=-$WEB_ROOT" "$SYSTEMD_UNIT" \
      || die "unit file lacks InaccessiblePaths for $WEB_ROOT"
    grep -q "InaccessiblePaths=-/etc/systemd/system" "$SYSTEMD_UNIT" \
      || die "unit file lacks InaccessiblePaths for /etc/systemd/system"
    say "unit InaccessiblePaths directives verified"
  fi

  # The root-owned runner dir must not be writable.
  if [ -e "$OP_RUNNER_DIR" ]; then
    if runuser -u "$SERVICE_USER" -- test -w "$OP_RUNNER_DIR"; then
      die "FAIL: service user can WRITE root-owned runner dir $OP_RUNNER_DIR"
    fi
    say "negative check ok (not writable by service user): $OP_RUNNER_DIR"
  fi

  # The systemd dir must not be writable (DAC).
  if [ -e "/etc/systemd/system" ]; then
    if runuser -u "$SERVICE_USER" -- test -w "/etc/systemd/system"; then
      die "FAIL: service user can WRITE systemd dir /etc/systemd/system"
    fi
    say "negative check ok (not writable by service user): /etc/systemd/system"
  fi

  # The production runtime/roster/results/team ideas/refresh script must not be writable.
  for p in "$PROD_RUNTIME/desk_roster.json" "$PROD_RUNTIME/results" \
           "$PROD_RUNTIME/team_ideas.json" "$PROD_RUNTIME/run_signal_desk_refresh_vps.sh"; do
    if [ -e "$p" ]; then
      if runuser -u "$SERVICE_USER" -- test -w "$p"; then
        die "FAIL: service user can WRITE $p"
      fi
      say "negative check ok (not writable): $p"
    fi
  done

  say "filesystem boundary proof complete."
}

# ===========================================================================
# Verify an existing service account is properly hardened.
# ===========================================================================
verify_account() {
  local user="$1"
  say "verifying service account $user..."

  # Home must equal OP_HOME.
  local home_dir
  home_dir=$(getent passwd "$user" 2>/dev/null | cut -d: -f6)
  [ -n "$home_dir" ] || die "account $user has no home directory"
  [ "$home_dir" = "$OP_HOME" ] \
    || die "account $user home is '$home_dir' (expected $OP_HOME)"
  say "home dir ok: $home_dir"

  # UID must be in system range (< 1000).
  local uid
  uid=$(getent passwd "$user" 2>/dev/null | cut -d: -f3)
  [ -n "$uid" ] || die "account $user has no UID"
  if [ "$uid" -ge 1000 ] 2>/dev/null; then
    die "account $user UID $uid is not in the system range (< 1000)"
  fi
  say "UID ok: $uid (system range)"

  # Primary group must equal SERVICE_GROUP and the dedicated group must not
  # contain explicit supplementary members.
  local primary_group
  primary_group=$(id -gn "$user" 2>/dev/null)
  [ "$primary_group" = "$SERVICE_GROUP" ] \
    || die "account $user primary group is '$primary_group' (expected $SERVICE_GROUP)"
  local group_members
  group_members="$(getent group "$SERVICE_GROUP" 2>/dev/null | cut -d: -f4)"
  [ -z "$group_members" ] \
    || die "dedicated group $SERVICE_GROUP has explicit members: $group_members"
  say "primary group ok and dedicated: $primary_group"

  # No extra supplementary groups.
  local extra
  extra=$(id -nG "$user" 2>/dev/null | tr ' ' '\n' | grep -vx "$SERVICE_GROUP" || true)
  if [ -n "$extra" ]; then
    die "account $user has extra groups: $extra"
  fi
  say "no extra groups"

  # Shell is nologin.
  local shell
  shell=$(getent passwd "$user" 2>/dev/null | cut -d: -f7)
  if [ "$shell" != "/usr/sbin/nologin" ]; then
    die "account $user has shell '$shell' (expected /usr/sbin/nologin)"
  fi
  say "shell check ok: $shell"

  # Password is locked.
  local passwd_status
  passwd_status=$(passwd -S "$user" 2>/dev/null | awk '{print $2}' || echo "unknown")
  if [ "$passwd_status" != "L" ] && [ "$passwd_status" != "LK" ]; then
    die "account $user password is not locked (status: $passwd_status)"
  fi
  say "password locked: $passwd_status"

  # No .ssh directory.
  if [ -n "$home_dir" ] && [ -d "$home_dir/.ssh" ]; then
    die "account $user has .ssh directory at $home_dir/.ssh"
  fi
  say "no .ssh directory"

  # No direct user or dedicated-group sudoers grant in the main file or any
  # sudoers.d fragment.
  local sudo_file
  for sudo_file in /etc/sudoers /etc/sudoers.d/*; do
    [ -f "$sudo_file" ] || continue
    if awk -v u="$user" -v g="%$SERVICE_GROUP" \
      '$1 == u || $1 == g {found=1} END{exit !found}' \
      "$sudo_file" 2>/dev/null; then
      die "account $user or group $SERVICE_GROUP has a sudoers grant in $sudo_file"
    fi
  done
  say "no direct user/group sudoers grant"

  say "account verification complete for $user"
}

# ===========================================================================
# install
# ===========================================================================
cmd_install() {
  require_root install

  # Gate 1: staged Hermes binary/home/python — all mandatory absolute paths.
  local hermes_bin="${SIGNALDESK_STAGE_HERMES_BIN:-}"
  local hermes_home="${SIGNALDESK_STAGE_HERMES_HOME:-}"
  local hermes_python="${SIGNALDESK_STAGE_HERMES_PYTHON:-}"
  for var in SIGNALDESK_STAGE_HERMES_BIN SIGNALDESK_STAGE_HERMES_HOME SIGNALDESK_STAGE_HERMES_PYTHON; do
    [ -n "${!var:-}" ] || die "$var is required for install — set it to the absolute path of a staged resource"
  done
  for var in SIGNALDESK_STAGE_HERMES_BIN SIGNALDESK_STAGE_HERMES_HOME SIGNALDESK_STAGE_HERMES_PYTHON; do
    [[ "${!var}" == /* ]] || die "$var must be an absolute path: ${!var}"
  done

  # Gate 2: verify the staged Hermes (binary, home, zero toolsets).
  verify_staged_hermes "$hermes_bin" "$hermes_home" "$hermes_python"

  # Gate 3: ACL tools available before any mutation.
  require_acl_tools

  # Gate 4: all source files exist.
  for f in "$SERVICE_UNIT_SRC" "$ENV_EXAMPLE_SRC" "$OPERATOR_RUNNER_SRC" \
           "$OPERATOR_LIB_SRC" "$PROFILE_CONFIG_SRC" "$PROFILE_SOUL_SRC"; do
    [ -f "$f" ] || die "missing source file: $f"
    say "source present: $f"
  done
  [ -d "$PROMPTS_SRC" ] || die "missing prompts dir: $PROMPTS_SRC"
  for prompt in "$PROMPTS_SRC"/*.md; do
    [ -f "$prompt" ] || die "missing prompt file: $prompt"
  done

  # Gate 5: every intended production input exists (fail, never warn/skip).
  for p in "${INTENDED_READ_INPUTS[@]}"; do
    [ -e "$p" ] || die "intended production input missing: $p"
    say "production input present: $p"
  done

  say "all preflight gates passed — proceeding with system changes."

  # Pre-mutation backup.
  begin_snapshot
  say "pre-flight backup of anything that may be replaced."
  backup_managed_state

  # 1. Dedicated Unix account: system, no password, no login shell, no sudo,
  #    no SSH authorized keys, isolated home.
  if ! getent group "$SERVICE_GROUP" >/dev/null 2>&1; then
    groupadd --system "$SERVICE_GROUP"
    say "created system group $SERVICE_GROUP"
  fi
  if ! getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --gid "$SERVICE_GROUP" \
      --home-dir "$OP_HOME" --shell "$SERVICE_SHELL" \
      "$SERVICE_USER"
    # Lock the password (useradd --system already does this, but be explicit).
    passwd -l "$SERVICE_USER" 2>/dev/null || true
    say "created system user $SERVICE_USER (no password, nologin, no sudo, no SSH keys)"
    # Verify the newly created account immediately (not only at the end).
    verify_account "$SERVICE_USER"
  else
    # Verify existing account is still properly hardened.
    verify_account "$SERVICE_USER"
  fi

  # 2. Isolated Hermes home — config.yaml, SOUL.md, auth.json, state.db etc.
  #    belong DIRECTLY under this directory, never under $HERMES_HOME/.hermes.
  #    HOME is set to the same directory so the adapter's env scrub sees the
  #    same isolated home.
  install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$OP_HERMES_HOME"
  # The service can read but not edit the reviewed policy/config files. The
  # systemd unit also bind-mounts them read-only beneath the writable Hermes
  # state directory.
  install -m 0640 -o root -g "$SERVICE_GROUP" \
    "$PROFILE_CONFIG_SRC" "$OP_HERMES_HOME/config.yaml"
  install -m 0640 -o root -g "$SERVICE_GROUP" \
    "$PROFILE_SOUL_SRC" "$OP_HERMES_HOME/SOUL.md"
  say "installed clean isolated Hermes home at $OP_HERMES_HOME (no personal/root state cloned, no .hermes nesting)"

  # 3. Root-owned runner/prompt files, read-only to the service user.
  install -d -m 0755 -o root -g root "$OP_RUNNER_DIR"
  install -d -m 0755 -o root -g root "$OP_RUNNER_DIR/prompts"
  install -m 0755 -o root -g root "$OPERATOR_RUNNER_SRC" "$OP_RUNNER_DIR/run_signaldesk_operator.py"
  install -m 0644 -o root -g root "$OPERATOR_LIB_SRC" "$OP_RUNNER_DIR/signaldesk_operator.py"
  install -m 0755 -o root -g root "$OPERATOR_PUBLISHER_SRC" "$OP_RUNNER_DIR/publish_signaldesk_operator_brief.py"
  install -m 0644 -o root -g root "$PROMPTS_SRC"/*.md "$OP_RUNNER_DIR/prompts/"
  say "installed root-owned runner/prompts at $OP_RUNNER_DIR"

  # 4. Operator-owned writable dirs with explicit modes.
  install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$OP_ARTIFACTS"
  install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$OP_STAGING"
  install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$OP_CONTEXT"
  install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$OP_STATUS"
  say "installed operator-owned writable dirs (artifacts/staging/context/status)"

  # 5. Do NOT install a placeholder env file automatically.
  say "not installing placeholder env file — operator must create $ENV_FILE manually if needed"

  # 6. Manually invoked systemd ONESHOT service. NO timer, NO enable, NO start.
  install -m 0644 -o root -g root "$SERVICE_UNIT_SRC" "$SYSTEMD_UNIT"
  systemctl daemon-reload
  say "installed $SYSTEMD_UNIT ($SERVICE_NAME) as a oneshot — NOT enabled, NOT started, NO timer."

  # 7. Apply ACLs for intended read-only inputs.
  backup_intended_acls
  apply_intended_read_acl

  # 8. Generate SHA256 manifest for installed files using absolute paths.
  generate_manifest "$MANIFEST_FILE" \
    "$OP_RUNNER_DIR/run_signaldesk_operator.py" \
    "$OP_RUNNER_DIR/signaldesk_operator.py" \
    "$OP_RUNNER_DIR/publish_signaldesk_operator_brief.py" \
    "$OP_RUNNER_DIR/prompts/daily_desk_brief.md" \
    "$OP_RUNNER_DIR/prompts/roster_analysis.md" \
    "$SYSTEMD_UNIT" \
    "$OP_HERMES_HOME/config.yaml" \
    "$OP_HERMES_HOME/SOUL.md"
  verify_manifest

  # 9. Prove the OS permission boundary.
  verify_fs_boundaries

  # 10. Verify the installed account (belt and suspenders after all mutations).
  verify_account "$SERVICE_USER"

  say "install complete. Manually invoke with: systemctl start $SERVICE_NAME"
  say "rollback: run '$0 rollback <BACKUP_ID>' using the timestamp from $BACKUP_ROOT/$NOW."
}

# ===========================================================================
# uninstall
# ===========================================================================
cmd_uninstall() {
  require_root uninstall

  # 0. Preflight ACL tools and all exact inputs before removing anything.
  require_acl_tools
  if [ "${SIGNALDESK_PURGE_PRIVATE_STATE:-0}" = "1" ]; then
    [ "${SIGNALDESK_CONFIRM_PURGE:-}" = "PURGE-SIGNALDESK-PRIVATE-STATE" ] \
      || die "private-state purge requires SIGNALDESK_CONFIRM_PURGE=PURGE-SIGNALDESK-PRIVATE-STATE"
  fi
  for p in "${INTENDED_READ_INPUTS[@]}"; do
    [ -e "$p" ] || die "intended production input missing: $p"
  done

  begin_snapshot
  say "backing up current state before removal."
  backup_managed_state
  backup_intended_acls

  remove_intended_read_acl

  if [ -f "$SYSTEMD_UNIT" ]; then
    systemctl stop "$SERVICE_NAME" 2>/dev/null || true
    systemctl disable "$SERVICE_NAME" 2>/dev/null || true
    rm -f "$SYSTEMD_UNIT"
    systemctl daemon-reload
    say "removed $SYSTEMD_UNIT"
  else
    say "no service unit present — nothing to remove."
  fi

  rm -rf "$OP_RUNNER_DIR"
  say "removed $OP_RUNNER_DIR"

  # Remove installer-managed policy files, but keep private Hermes state
  # (including auth.json/state.db) in its one approved location by default.
  rm -f "$OP_HERMES_HOME/config.yaml" "$OP_HERMES_HOME/SOUL.md"
  say "removed reviewed profile policy files; preserved private Hermes state"

  # Private state is never copied into /var/backups. Purging it is therefore
  # deliberately explicit and irreversible.
  if [ "${SIGNALDESK_PURGE_PRIVATE_STATE:-0}" = "1" ]; then
    rm -rf "$OP_HOME"
    if getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
      userdel "$SERVICE_USER" || die "failed to remove user $SERVICE_USER"
    fi
    if getent group "$SERVICE_GROUP" >/dev/null 2>&1; then
      groupdel "$SERVICE_GROUP" || die "failed to remove group $SERVICE_GROUP"
    fi
    warn "purged private Hermes/operator state and service account; this data is not in rollback backups"
  else
    say "kept private state and service account at $OP_HOME (default safe uninstall)"
  fi

  # Remove optional env file, then clean up its empty config dir.
  if [ -f "$ENV_FILE" ]; then
    rm -f "$ENV_FILE"
    say "removed optional env file $ENV_FILE"
  fi
  local env_dir
  env_dir="$(dirname "$ENV_FILE")"
  if [ -d "$env_dir" ] && [ -z "$(ls -A "$env_dir" 2>/dev/null)" ]; then
    rmdir "$env_dir" 2>/dev/null || true
    say "removed empty config dir $env_dir"
  fi

  say "uninstall complete. Restore managed files/ACLs from $BACKUP_ROOT if needed."
  say "Rollback: run '$0 rollback <BACKUP_ID>'."
}

# ===========================================================================
# grant-input-acls — mutating ACL refresh (narrow scope).
# ===========================================================================
cmd_grant_input_acls() {
  require_root grant-input-acls

  # 1. Verify account still exists.
  if ! getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
    die "service account $SERVICE_USER does not exist — install first"
  fi

  # 2. Back up current ACLs (to timestamped acls/), then re-apply.
  begin_snapshot
  say "backing up current ACL snapshots and re-applying..."
  backup_intended_acls
  apply_intended_read_acl

  # 3. Verify every intended input is now readable.
  for p in "${INTENDED_READ_INPUTS[@]}"; do
    if [ -e "$p" ]; then
      if service_user_can_read "$p"; then
        say "read check ok: $p"
      else
        die "FAIL: $p is NOT readable by $SERVICE_USER after ACL grant"
      fi
    else
      die "cannot verify ACL — intended input missing: $p"
    fi
  done

  say "grant-input-acls complete — all intended inputs readable."
}

# ===========================================================================
# verify-permissions — non-destructive permission and integrity check.
# NEVER calls setfacl.  Read-only.
# ===========================================================================
cmd_verify_permissions() {
  require_root verify-permissions

  say "verify-permissions mode (non-destructive, no ACL mutation)."

  # 1. Verify the service account is still properly hardened.
  if getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
    verify_account "$SERVICE_USER"
  else
    die "service account $SERVICE_USER does not exist — install first"
  fi

  # 2. SHA256 manifest — hard gate.
  verify_manifest

  # 3. Verify every intended input is readable; fail closed if any is absent
  #    or unreadable.  NEVER calls setfacl.
  for p in "${INTENDED_READ_INPUTS[@]}"; do
    if [ -e "$p" ]; then
      if service_user_can_read "$p"; then
        say "read check ok: $p"
      else
        die "FAIL: $p is NOT readable by $SERVICE_USER (inode ACL may need re-grant via 'grant-input-acls')"
      fi
    else
      die "intended input missing: $p"
    fi
  done

  # 4. Verify the portal env is still NOT readable.
  if [ -e "$PORTAL_ENV" ]; then
    if service_user_can_read "$PORTAL_ENV" 2>/dev/null; then
      die "FAIL: service user can READ portal env $PORTAL_ENV"
    fi
    say "negative read check ok (not readable): $PORTAL_ENV"
  fi

  # 5. Verify unit InaccessiblePaths directives are present.
  if [ -f "$SYSTEMD_UNIT" ]; then
    grep -q "InaccessiblePaths=-/opt/signal.sandalsrocks.com" "$SYSTEMD_UNIT" \
      || die "unit file lacks InaccessiblePaths for /opt/signal.sandalsrocks.com"
    grep -q "InaccessiblePaths=-$WEB_ROOT" "$SYSTEMD_UNIT" \
      || die "unit file lacks InaccessiblePaths for $WEB_ROOT"
    grep -q "InaccessiblePaths=-/etc/systemd/system" "$SYSTEMD_UNIT" \
      || die "unit file lacks InaccessiblePaths for /etc/systemd/system"
    say "unit InaccessiblePaths directives verified"
  fi

  # 6. Filesystem boundary proof (read-only, runuser-based).
  verify_fs_boundaries

  say "verify-permissions complete — all invariants hold."
}

# ===========================================================================
# Validate a rollback backup ID.
# ===========================================================================
validate_backup_id() {
  local snapshot="$1"
  if [ -z "$snapshot" ]; then
    die "rollback requires an explicit backup ID (timestamp directory), e.g. $0 rollback 20260804T120000Z"
  fi
  if [[ ! "$snapshot" =~ ^[0-9]{8}T[0-9]{6}Z$ ]]; then
    die "invalid backup ID '$snapshot' — expected YYYYMMDDTHHMMSSZ"
  fi
  if [ ! -d "$BACKUP_ROOT/$snapshot" ]; then
    die "no backup directory found: $BACKUP_ROOT/$snapshot"
  fi
}

# ===========================================================================
# rollback — restore a specific backup by explicit timestamp/ID argument.
# ===========================================================================
cmd_rollback() {
  require_root rollback

  local snapshot="${1:-}"
  validate_backup_id "$snapshot"
  local backup_dir="$BACKUP_ROOT/$snapshot"

  if [ -d "$backup_dir/acls" ]; then
    require_acl_tools
  fi

  # Back up the current state before rollback so the rollback itself is
  # reversible. This invocation's NOW is distinct from the selected ID.
  begin_snapshot
  backup_managed_state
  backup_intended_acls

  say "restoring from backup: $backup_dir"
  systemctl stop "$SERVICE_NAME" 2>/dev/null || true

  # Restore only paths explicitly recorded by this package. The manifest is
  # constrained to a fixed allowlist; private auth/state files are never
  # copied to backups or touched by rollback.
  restore_recorded_paths "$backup_dir"

  restore_account_from_snapshot "$backup_dir"

  # Restore ACL snapshots via setfacl --restore (self-describing paths).
  if [ -d "$backup_dir/acls" ]; then
    for acl in "$backup_dir"/acls/*.acl; do
      [ -e "$acl" ] || continue
      setfacl --restore "$acl" || die "failed to restore ACL snapshot: $acl"
      say "restored ACL snapshot: $acl"
    done
  fi

  systemctl daemon-reload 2>/dev/null || true
  say "rollback complete from $backup_dir"
  say "After rollback, re-run: '$0 verify-permissions' to check permissions and integrity."
}

# ===========================================================================
# main
# ===========================================================================
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  VERB="${1:-}"
  case "$VERB" in
    check)    cmd_check ;;
    install)  cmd_install ;;
    uninstall) cmd_uninstall ;;
    grant-input-acls) cmd_grant_input_acls ;;
    verify-permissions) cmd_verify_permissions ;;
    rollback) shift; cmd_rollback "$@" ;;
    ""|-h|--help|help) usage ;;
    *) die "unknown verb '$VERB'. Use: check | install | uninstall | grant-input-acls | verify-permissions | rollback <ID>" ;;
  esac
fi
