#!/usr/bin/env bash
# Publish the four VPS2 refresh scripts and nothing else.
#
# A pull request runs the checks below and does not SSH.
# A push to main backs up the four live files, then installs those four paths
# under /opt/signal-desk-data. It does not write results, feeds, env files, or
# the web root, and it does not restart anything.
#
# Secrets (names only; values stay in GitHub), the same names as the page and
# gateway workflows:
#   VPS_HOST, VPS_USER, VPS_SSH_KEY, VPS_SSH_KNOWN_HOSTS
# Optional: VPS_SSH_PORT (unset means 22).
# VPS_USER=root is refused. The SSH account must be signaldesk-deploy.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
DEST_DIR=/opt/signal-desk-data
STAGE=/home/signaldesk-deploy/refresh-script-stage
BACKUP_ROOT=/home/signaldesk-deploy/refresh-script-backups
FILES=(
  run_signal_desk_refresh.sh
  run_signal_desk_refresh_vps.sh
  update_pattern_stats.py
  update_signal_outcomes.py
)
# SSH temp paths. These stay global and start empty. The EXIT trap runs after
# publish returns, where a function-local name is unset and `set -u` aborts the
# job even though the install already succeeded. Do not declare either local.
keyfile=
known=

cleanup_ssh_files() {
  # Skip a path this run never created. The if keeps this function at
  # status 0 when the names are empty, so the trap does not replace the
  # script's own exit status.
  if [ -n "${keyfile:-}" ]; then
    rm -f -- "$keyfile"
  fi
  if [ -n "${known:-}" ]; then
    rm -f -- "$known"
  fi
}
trap cleanup_ssh_files EXIT

create_ssh_temp_files() {
  keyfile=$(mktemp)
  known=$(mktemp)
}

error() {
  echo "::error::$*" >&2
}

require_secrets() {
  local missing=()
  [ -n "${VPS_HOST:-}" ] || missing+=(VPS_HOST)
  [ -n "${VPS_USER:-}" ] || missing+=(VPS_USER)
  [ -n "${VPS_SSH_KEY:-}" ] || missing+=(VPS_SSH_KEY)
  [ -n "${VPS_SSH_KNOWN_HOSTS:-}" ] || missing+=(VPS_SSH_KNOWN_HOSTS)
  if [ ${#missing[@]} -gt 0 ]; then
    error "Missing GitHub Actions secrets: ${missing[*]}. Optional secret: VPS_SSH_PORT (unset means 22)."
    exit 1
  fi
  case "$VPS_USER" in
    root)
      error "VPS_USER is root. Refusing to publish."
      exit 1
      ;;
    signaldesk-deploy)
      ;;
    *)
      error "VPS_USER must be signaldesk-deploy. Refusing to publish."
      exit 1
      ;;
  esac
  case "$VPS_HOST" in
    *[!A-Za-z0-9._-]*)
      error "VPS_HOST contains unexpected characters. Refusing to publish."
      exit 1
      ;;
  esac
  case "$VPS_SSH_KEY" in
    *"PRIVATE KEY"*) ;;
    *)
      error "VPS_SSH_KEY does not look like a private key. The value was not printed."
      exit 1
      ;;
  esac
  if ! printf '%s\n' "$VPS_SSH_KNOWN_HOSTS" | grep -Eqv '^[[:space:]]*(#|$)'; then
    error "VPS_SSH_KNOWN_HOSTS has no host key lines. The value was not printed."
    exit 1
  fi
  if [ -n "${VPS_SSH_PORT:-}" ] && ! [[ "$VPS_SSH_PORT" =~ ^[0-9]+$ ]]; then
    error "VPS_SSH_PORT must be a number when it is set."
    exit 1
  fi
}

sha256_file() {
  sha256sum -- "$1" | awk 'NR==1 { print $1 }'
}

sha256_git() {
  git -C "$ROOT" -c core.autocrlf=false show "HEAD:$1" | sha256sum | awk 'NR==1 { print $1 }'
}

check_bytes() {
  local name work blob
  [ "${#FILES[@]}" -eq 4 ]
  for name in "${FILES[@]}"; do
    case "$name" in
      run_signal_desk_refresh.sh|run_signal_desk_refresh_vps.sh|update_pattern_stats.py|update_signal_outcomes.py)
        ;;
      *)
        error "refusing unexpected script name"
        exit 1
        ;;
    esac
    if [ -L "$ROOT/$name" ] || [ ! -f "$ROOT/$name" ]; then
      error "missing $name. Refusing to publish."
      exit 1
    fi
    work=$(sha256_file "$ROOT/$name")
    blob=$(sha256_git "$name")
    if [ "$work" != "$blob" ]; then
      error "$name does not match HEAD. Refusing to publish."
      exit 1
    fi
    if ! [[ "$work" =~ ^[0-9a-f]{64}$ ]]; then
      error "hash for $name is not 64 hex characters. Refusing to publish."
      exit 1
    fi
    printf '%s %s\n' "$work" "$name"
  done
}

remote_script() {
  cat <<'REMOTE'
#!/bin/bash
set -euo pipefail
if [ "$#" -ne 5 ]; then
  echo "refusing to publish: expected a timestamp and 4 hashes" >&2
  exit 1
fi
ts=$1
case "$ts" in
  20[0-9][0-9][01][0-9][0-3][0-9]T[0-2][0-9][0-5][0-9][0-5][0-9]Z) ;;
  *)
    echo "refusing to publish: bad timestamp" >&2
    exit 1
    ;;
esac
stage=/home/signaldesk-deploy/refresh-script-stage
backup=/home/signaldesk-deploy/refresh-script-backups/$ts
names=(
  run_signal_desk_refresh.sh
  run_signal_desk_refresh_vps.sh
  update_pattern_stats.py
  update_signal_outcomes.py
)
dests=(
  /opt/signal-desk-data/run_signal_desk_refresh.sh
  /opt/signal-desk-data/run_signal_desk_refresh_vps.sh
  /opt/signal-desk-data/update_pattern_stats.py
  /opt/signal-desk-data/update_signal_outcomes.py
)
hashes=("$2" "$3" "$4" "$5")
if [ "${#names[@]}" -ne 4 ] || [ "${#dests[@]}" -ne 4 ]; then
  echo "refusing to publish: expected 4 scripts" >&2
  exit 1
fi
if [ -e "$backup" ]; then
  echo "refusing to publish: backup already exists" >&2
  exit 1
fi
/usr/bin/mkdir -p -- "$stage" "$backup"
i=0
while [ "$i" -lt 4 ]; do
  name=${names[$i]}
  dest=${dests[$i]}
  staged=$stage/$name
  case "$name" in
    run_signal_desk_refresh.sh|run_signal_desk_refresh_vps.sh|update_pattern_stats.py|update_signal_outcomes.py) ;;
    *) echo "refusing unexpected script name" >&2; exit 1 ;;
  esac
  case "$dest" in
    /opt/signal-desk-data/run_signal_desk_refresh.sh|/opt/signal-desk-data/run_signal_desk_refresh_vps.sh|/opt/signal-desk-data/update_pattern_stats.py|/opt/signal-desk-data/update_signal_outcomes.py) ;;
    *) echo "refusing unexpected destination" >&2; exit 1 ;;
  esac
  hash=${hashes[$i]}
  if ! [[ "$hash" =~ ^[0-9a-f]{64}$ ]]; then
    echo "refusing a hash that is not 64 hex characters" >&2
    exit 1
  fi
  if [ -L "$staged" ] || [ ! -f "$staged" ]; then
    echo "refusing staged file $name" >&2
    exit 1
  fi
  if [ -L "$dest" ] || [ ! -f "$dest" ]; then
    echo "refusing live file $dest" >&2
    exit 1
  fi
  got=$(/usr/bin/sha256sum -- "$staged" | /usr/bin/awk 'NR==1 { print $1 }')
  if [ "$got" != "$hash" ]; then
    echo "staged hash mismatch for $name" >&2
    exit 1
  fi
  live=$(/usr/bin/sha256sum -- "$dest" | /usr/bin/awk 'NR==1 { print $1 }')
  /usr/bin/cp -- "$dest" "$backup/$name"
  bak=$(/usr/bin/sha256sum -- "$backup/$name" | /usr/bin/awk 'NR==1 { print $1 }')
  if [ "$bak" != "$live" ]; then
    echo "backup does not match the live file $name" >&2
    exit 1
  fi
  i=$((i + 1))
done
i=0
while [ "$i" -lt 4 ]; do
  /usr/bin/sudo -n /usr/bin/install -o root -g root -m 755 -- "$stage/${names[$i]}" "${dests[$i]}"
  i=$((i + 1))
done
i=0
while [ "$i" -lt 4 ]; do
  got=$(/usr/bin/sha256sum -- "${dests[$i]}" | /usr/bin/awk 'NR==1 { print $1 }')
  if [ "$got" != "${hashes[$i]}" ]; then
    echo "installed hash mismatch for ${names[$i]}" >&2
    exit 1
  fi
  i=$((i + 1))
done
echo "backed up 4 scripts to $backup"
echo "published 4 scripts to /opt/signal-desk-data"
REMOTE
}

publish() {
  set +x
  if [ "${GITHUB_EVENT_NAME:-}" != "push" ] || [ "${GITHUB_REF:-}" != "refs/heads/main" ]; then
    error "This publish runs only for a push to main. A pull request does not SSH."
    exit 1
  fi
  require_secrets
  local hashes=() line hash name
  while IFS= read -r line; do
    hashes+=("${line%% *}")
  done < <(check_bytes)
  if [ "${#hashes[@]}" -ne 4 ]; then
    error "expected 4 hashes. Refusing to publish."
    exit 1
  fi

  local port=${VPS_SSH_PORT:-22}
  create_ssh_temp_files
  umask 077
  printf '%s\n' "$VPS_SSH_KEY" | sed 's/\r$//' >"$keyfile"
  if ! grep -q 'PRIVATE KEY' "$keyfile"; then
    printf '%b\n' "$VPS_SSH_KEY" | sed 's/\r$//' >"$keyfile"
  fi
  chmod 600 "$keyfile"
  if ! grep -q 'PRIVATE KEY' "$keyfile"; then
    error "VPS_SSH_KEY does not look like a private key. The value was not printed."
    exit 1
  fi
  printf '%s\n' "$VPS_SSH_KNOWN_HOSTS" | sed 's/\r$//' >"$known"
  chmod 600 "$known"

  local ssh_opts=(
    -i "$keyfile"
    -p "$port"
    -o IdentitiesOnly=yes
    -o BatchMode=yes
    -o StrictHostKeyChecking=yes
    -o "UserKnownHostsFile=${known}"
    -o ConnectTimeout=20
    -o ServerAliveInterval=30
    -o ServerAliveCountMax=40
    -o PreferredAuthentications=publickey
    -o NumberOfPasswordPrompts=0
  )
  local scp_opts=(
    -i "$keyfile"
    -P "$port"
    -o IdentitiesOnly=yes
    -o BatchMode=yes
    -o StrictHostKeyChecking=yes
    -o "UserKnownHostsFile=${known}"
    -o ConnectTimeout=20
    -o PreferredAuthentications=publickey
    -o NumberOfPasswordPrompts=0
  )
  local target="${VPS_USER}@${VPS_HOST}"
  local ts
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  case "$ts" in
    20[0-9][0-9][01][0-9][0-3][0-9]T[0-2][0-9][0-5][0-9][0-5][0-9]Z) ;;
    *)
      error "refusing to publish: bad timestamp"
      exit 1
      ;;
  esac

  echo "Uploading 4 refresh scripts to the stage directory."
  /usr/bin/ssh "${ssh_opts[@]}" -- "$target" "/usr/bin/mkdir -p -- ${STAGE}"
  local i=0
  while [ "$i" -lt 4 ]; do
    name=${FILES[$i]}
    /usr/bin/scp "${scp_opts[@]}" -- "$ROOT/$name" "${target}:${STAGE}/$name"
    i=$((i + 1))
  done

  echo "Backing up the live scripts, then installing the 4 paths."
  local quoted
  quoted=$(printf '%q ' "$ts" "${hashes[@]}")
  remote_script | /usr/bin/ssh "${ssh_opts[@]}" -- "$target" "bash -s -- $quoted"
}

self_test() {
  local out status other_out other_status root_out root_status remote
  set +e
  out=$(env -u VPS_HOST -u VPS_USER -u VPS_SSH_KEY -u VPS_SSH_KNOWN_HOSTS -u VPS_SSH_PORT bash "$0" --check-secrets 2>&1)
  status=$?
  root_out=$(env VPS_HOST=203.0.113.10 VPS_USER=root VPS_SSH_KEY='-----BEGIN OPENSSH PRIVATE KEY-----' VPS_SSH_KNOWN_HOSTS='example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFake' bash "$0" --check-secrets 2>&1)
  root_status=$?
  other_out=$(env VPS_HOST=203.0.113.10 VPS_USER=other VPS_SSH_KEY='-----BEGIN OPENSSH PRIVATE KEY-----' VPS_SSH_KNOWN_HOSTS='example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFake' bash "$0" --check-secrets 2>&1)
  other_status=$?
  set -e
  if [ "$status" -eq 0 ]; then
    echo "expected missing secrets to fail" >&2
    exit 1
  fi
  local name
  for name in VPS_HOST VPS_USER VPS_SSH_KEY VPS_SSH_KNOWN_HOSTS; do
    if ! grep -q "$name" <<<"$out"; then
      echo "missing-secret error did not name $name" >&2
      printf '%s\n' "$out" >&2
      exit 1
    fi
  done
  if [ "$root_status" -eq 0 ] || ! grep -q 'VPS_USER is root' <<<"$root_out"; then
    echo "expected VPS_USER=root to be rejected" >&2
    printf '%s\n' "$root_out" >&2
    exit 1
  fi
  if [ "$other_status" -eq 0 ] || ! grep -q 'signaldesk-deploy' <<<"$other_out"; then
    echo "expected a non-deploy user to be rejected" >&2
    printf '%s\n' "$other_out" >&2
    exit 1
  fi
  if env VPS_HOST=203.0.113.10 VPS_USER=signaldesk-deploy \
      VPS_SSH_KEY='-----BEGIN OPENSSH PRIVATE KEY-----' \
      VPS_SSH_KNOWN_HOSTS='example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFake' \
      VPS_SSH_PORT=abc \
      bash "$0" --check-secrets >/dev/null 2>&1; then
    echo "expected a non-numeric port to fail" >&2
    exit 1
  fi
  env VPS_HOST=203.0.113.10 VPS_USER=signaldesk-deploy \
    VPS_SSH_KEY='-----BEGIN OPENSSH PRIVATE KEY-----' \
    VPS_SSH_KNOWN_HOSTS='example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFake' \
    bash "$0" --check-secrets

  remote=$(remote_script)
  bash -n <<<"$remote"
  if ! grep -q "stage=${STAGE}" <<<"$remote"; then
    echo "remote stage path drifted from ${STAGE}" >&2
    exit 1
  fi
  if ! grep -F -q "backup=${BACKUP_ROOT}/\$ts" <<<"$remote"; then
    echo "remote backup path drifted from ${BACKUP_ROOT}" >&2
    exit 1
  fi
  if ! grep -q "${DEST_DIR}/update_signal_outcomes.py" <<<"$remote"; then
    echo "remote destination drifted from ${DEST_DIR}" >&2
    exit 1
  fi
  local cp_at install_at
  cp_at=$(grep -n '/usr/bin/cp --' <<<"$remote" | head -n 1 | cut -d: -f1)
  install_at=$(grep -n '/usr/bin/sudo -n /usr/bin/install' <<<"$remote" | head -n 1 | cut -d: -f1)
  if [ -z "$cp_at" ] || [ -z "$install_at" ] || [ "$cp_at" -ge "$install_at" ]; then
    echo "backup copy must run before install" >&2
    exit 1
  fi
  if grep -q '/opt/signal-desk-data/results' <<<"$remote"; then
    echo "remote script mentions the results directory" >&2
    exit 1
  fi
  if grep -Eq 'systemctl|signals\.json|team_ideas|pattern_stats\.json|daemon-reload' <<<"$remote"; then
    echo "remote script mentions a path it must not publish" >&2
    exit 1
  fi
  local count
  count=$(grep -c '/usr/bin/sudo -n /usr/bin/install -o root -g root -m 755 --' <<<"$remote")
  if [ "$count" -ne 1 ]; then
    echo "expected one install command inside the backup loop's following loop" >&2
    exit 1
  fi
  for name in "${FILES[@]}"; do
    if ! grep -q "/opt/signal-desk-data/$name" <<<"$remote"; then
      echo "remote script is missing $name" >&2
      exit 1
    fi
  done

  # The failing deploy set the trap on function-local names, returned from
  # publish, then died at EXIT with "keyfile: unbound variable". Recreate that
  # return-then-exit path under this script's own `set -u`.
  if grep -Eq 'local[[:space:]]+([^;#]*[[:space:]])?(keyfile|known)\b' "$0"; then
    echo "keyfile and known must stay global so the EXIT trap can see them" >&2
    exit 1
  fi
  if grep -Eq 'trap .*["'"'"']\$\{?keyfile' "$0"; then
    echo "the EXIT trap must call cleanup_ssh_files, not expand keyfile itself" >&2
    exit 1
  fi
  local trap_dir trap_out trap_err trap_status key_path known_path
  trap_dir=$(mktemp -d)
  trap_err=$trap_dir/err
  set +e
  trap_out=$(bash "$0" --check-trap 2>"$trap_err")
  trap_status=$?
  set -e
  key_path=$(printf '%s\n' "$trap_out" | sed -n '1p')
  known_path=$(printf '%s\n' "$trap_out" | sed -n '2p')
  if [ "$trap_status" -ne 0 ] || grep -q 'unbound variable' "$trap_err"; then
    echo "cleanup trap failed under set -u after the function returned" >&2
    printf '%s\n' "$trap_err" >&2
    rm -rf -- "$trap_dir"
    exit 1
  fi
  case "$key_path" in
    /tmp/*) ;;
    *)
      echo "trap probe did not report a temp key file" >&2
      rm -rf -- "$trap_dir"
      exit 1
      ;;
  esac
  case "$known_path" in
    /tmp/*) ;;
    *)
      echo "trap probe did not report a temp known-hosts file" >&2
      rm -rf -- "$trap_dir"
      exit 1
      ;;
  esac
  if [ "$key_path" = "$known_path" ] || [ -e "$key_path" ] || [ -e "$known_path" ]; then
    echo "cleanup trap left SSH temp files behind" >&2
    rm -rf -- "$trap_dir"
    exit 1
  fi
  rm -rf -- "$trap_dir"
  check_bytes >/dev/null
  echo "publish refresh scripts self-test passed"
}

case "${1:-}" in
  --check-secrets)
    require_secrets
    ;;
  --check-bytes)
    check_bytes
    ;;
  --self-test)
    self_test
    ;;
  --check-trap)
    # Create the same temp files publish uses, print them, and return.
    # The top-level EXIT trap has to remove them after this function is gone.
    create_ssh_temp_files
    printf '%s\n' "$keyfile" "$known"
    ;;
  "")
    publish
    ;;
  *)
    error "unknown argument"
    exit 2
    ;;
esac
