#!/usr/bin/env bash
# Publish one already-built Signal Desk page.
# The only remote write is an in-place truncate of the existing docroot
# index.html, as the deploy user. No other path is written.
# Reads GitHub Actions secrets from the environment. Does not print secret values.
set -euo pipefail

DOCROOT=/var/www/signal.sandalsrocks.com
DEST=index.html
PUBLISH_PATH="${DOCROOT}/${DEST}"

# Replace bytes in an existing file. The open flags truncate that path and
# do not create a directory entry, so a missing path fails.
overwrite_py=$(cat <<'PY'
import os
import sys

path = sys.argv[1]
fd = os.open(path, os.O_WRONLY | os.O_TRUNC)
try:
    while True:
        chunk = sys.stdin.buffer.read(1024 * 1024)
        if not chunk:
            break
        view = memoryview(chunk)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]
finally:
    os.close(fd)
PY
)

overwrite_cmd() {
  printf 'python3 -c %q %q' "$overwrite_py" "$1"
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
      error "VPS_USER must be the dedicated deploy account, not root."
      exit 1
      ;;
  esac
  case "$VPS_USER" in
    [a-z][a-z0-9_-]*) ;;
    *)
      error "VPS_USER contains unexpected characters."
      exit 1
      ;;
  esac
  case "$VPS_HOST" in
    *[!A-Za-z0-9._-]*)
      error "VPS_HOST contains unexpected characters."
      exit 1
      ;;
  esac
  case "$VPS_SSH_KEY" in
    *"PRIVATE KEY"*) ;;
    *)
      error "VPS_SSH_KEY is not a PEM private key. The value was not printed."
      exit 1
      ;;
  esac
  if [ -n "${VPS_SSH_PORT:-}" ] && ! [[ "$VPS_SSH_PORT" =~ ^[0-9]+$ ]]; then
    error "VPS_SSH_PORT must be a number when it is set."
    exit 1
  fi
}

self_test() {
  local out status root_out root_status repo live inode
  repo=$(cd "$(dirname "$0")/.." && pwd)
  set +e
  out=$(env -u VPS_HOST -u VPS_USER -u VPS_SSH_KEY -u VPS_SSH_KNOWN_HOSTS -u VPS_SSH_PORT bash "$0" --check-secrets 2>&1)
  status=$?
  root_out=$(env VPS_HOST=203.0.113.10 VPS_USER=root VPS_SSH_KEY='-----BEGIN OPENSSH PRIVATE KEY-----' VPS_SSH_KNOWN_HOSTS='example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFake' bash "$0" --check-secrets 2>&1)
  root_status=$?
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
  if [ "$root_status" -eq 0 ] || ! grep -q 'not root' <<<"$root_out"; then
    echo "expected VPS_USER=root to be rejected" >&2
    printf '%s\n' "$root_out" >&2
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

  live=$(mktemp -d)
  printf 'old-bytes-that-are-longer\n' >"$live/index.html"
  inode=$(stat -c '%i' "$live/index.html")
  printf 'new\n' | bash -c "$(overwrite_cmd "$live/index.html")"
  [ "$(stat -c '%i' "$live/index.html")" = "$inode" ]
  [ "$(cat "$live/index.html")" = "new" ]
  [ "$(find "$live" -mindepth 1 -printf '%f\n')" = "index.html" ]
  if printf 'x\n' | bash -c "$(overwrite_cmd "$live/nope.html")" >/dev/null 2>&1; then
    echo "write to a missing path succeeded" >&2
    exit 1
  fi
  if [ -e "$live/nope.html" ]; then
    echo "write to a missing path created a new name" >&2
    exit 1
  fi
  rm -rf "$live"

  [ "$PUBLISH_PATH" = "/var/www/signal.sandalsrocks.com/index.html" ]
  grep -F -q 'os.O_WRONLY | os.O_TRUNC' "$0"
  grep -F -q 'branches: [main]' "$repo/.github/workflows/publish-page.yml"
  grep -F -q 'secrets.VPS_SSH_KNOWN_HOSTS' "$repo/.github/workflows/publish-page.yml"
  grep -F -q '6b4cbeca98b97061707f1a42789bf4d05871d319' "$repo/.github/workflows/publish-page.yml"
  grep -F -q '307c84edd7e1173923ae0f2f672249481438ea83' "$repo/.github/workflows/publish-page.yml"
  grep -F -q 'embed_signaldesk_data.py' "$repo/.github/workflows/publish-page.yml"
  grep -F -q '/var/www/signal.sandalsrocks.com/index.html' "$repo/.github/workflows/publish-page.yml"
  bash -n "$0"
  echo "publish-built-page self-test ok"
}

if [ "${1:-}" = "--check-secrets" ]; then
  require_secrets
  exit 0
fi

if [ "${1:-}" = "--self-test" ]; then
  self_test
  exit 0
fi

if [ "${GITHUB_EVENT_NAME:-}" != "push" ] || [ "${GITHUB_REF:-}" != "refs/heads/main" ]; then
  error "This publish runs only for a push to main."
  exit 1
fi

require_secrets

if [ "$#" -ne 1 ]; then
  error "usage: publish_built_page.sh /path/to/built/index.html"
  exit 1
fi

built=$(readlink -f "$1")
root=$(cd "$(dirname "$0")/.." && pwd)
if [ ! -f "$built" ]; then
  error "built page is missing"
  exit 1
fi
temp_root=$(readlink -f "${RUNNER_TEMP:-}")
if [ -z "${RUNNER_TEMP:-}" ] || [ ! -d "$temp_root" ]; then
  error "RUNNER_TEMP is required. Refusing to publish a checkout file."
  exit 1
fi
case "$built" in
  "$temp_root"/*) ;;
  *)
    error "refusing to publish a file outside RUNNER_TEMP"
    exit 1
    ;;
esac
if [ -z "${PAGE_HTML:-}" ] || [ -z "${FROZEN_HTML:-}" ]; then
  error "PAGE_HTML and FROZEN_HTML are required so the built page can be checked before publish."
  exit 1
fi

python3 "$root/deploy/build_signaldesk_page.py" check \
  --page-html "$PAGE_HTML" \
  --frozen-html "$FROZEN_HTML" \
  --built "$built"

port="${VPS_SSH_PORT:-22}"
keyfile=$(mktemp)
known=$(mktemp)
wrapper=$(mktemp)
trap 'rm -f "$keyfile" "$known" "$wrapper"' EXIT

umask 077
printf '%s\n' "$VPS_SSH_KEY" | sed 's/\r$//' >"$keyfile"
if ! grep -q 'PRIVATE KEY' "$keyfile"; then
  printf '%b\n' "$VPS_SSH_KEY" | sed 's/\r$//' >"$keyfile"
fi
chmod 600 "$keyfile"
if ! grep -q 'PRIVATE KEY' "$keyfile"; then
  error "VPS_SSH_KEY does not look like a private key (missing a PRIVATE KEY header). Paste the whole key, including the BEGIN and END lines. The value was not printed."
  exit 1
fi

printf '%s\n' "$VPS_SSH_KNOWN_HOSTS" | sed 's/\r$//' >"$known"
if ! grep -Eqv '^[[:space:]]*(#|$)' "$known"; then
  error "VPS_SSH_KNOWN_HOSTS has no host key lines. Paste the output of ssh-keyscan for VPS_HOST."
  exit 1
fi
chmod 600 "$known"

cat >"$wrapper" <<EOF
#!/bin/sh
exec ssh -i $(printf '%q' "$keyfile") -p $(printf '%q' "$port") \\
  -o IdentitiesOnly=yes \\
  -o BatchMode=yes \\
  -o StrictHostKeyChecking=yes \\
  -o UserKnownHostsFile=$(printf '%q' "$known") \\
  -o ConnectTimeout=20 \\
  -o ServerAliveInterval=30 \\
  -o ServerAliveCountMax=40 \\
  "\$@"
EOF
chmod 700 "$wrapper"

target="${VPS_USER}@${VPS_HOST}"
remote_path="$PUBLISH_PATH"

echo "Publishing the built page to ${PUBLISH_PATH}"
if ! "$wrapper" "$target" "test -f $(printf '%q' "$remote_path")"; then
  error "${DEST} is not an existing file in ${DOCROOT}. Refusing to create a new name."
  exit 1
fi
"$wrapper" "$target" "$(overwrite_cmd "$remote_path")" <"$built"
local_hash=$(sha256sum -- "$built" | awk 'NR==1 { print $1 }')
remote_out=$("$wrapper" "$target" "sha256sum -- $(printf '%q' "$remote_path")")
remote_hash=${remote_out%% *}
if ! [[ "$local_hash" =~ ^[0-9a-f]{64}$ && "$remote_hash" == "$local_hash" ]]; then
  error "hash mismatch after copying ${DEST}"
  exit 1
fi

echo "Published ${PUBLISH_PATH}"
