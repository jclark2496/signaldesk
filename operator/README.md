# SignalDesk Operator v1 — local profile package

This package lets a no-tool Hermes process explain a compact, deterministic SignalDesk context. Deterministic Python remains the only source of prices, indicators, scores, ranks, thresholds, dates, deltas, and proposal identity. Model output is strict JSON and is validated before an atomic last-good artifact is replaced.

Operator v1 cannot execute trades, alter the Core roster, refresh data, deploy files, publish to the web, send messages, or schedule itself.

## Files

- `AGENTS.md` — project-level output and capability restrictions, loaded because Hermes is launched from this directory.
- `profile/SOUL.md` — isolated analyst identity template.
- `profile/config.yaml.example` — no-memory model allowlist with no credentials.
- `../publish_signaldesk_operator_brief.py` — root-invoked validator/publisher for the read-only web sidecar; it is never called by the operator service.
- `prompts/` — strict daily and optional proposal-bound roster contracts.
- `fixtures/` — synthetic, non-sensitive verification inputs.

## Isolation setup

Do not point the operator at a personal Hermes home and do not clone a personal profile. Create a private home outside Git, copy only the reviewed templates, and keep its generated state private:

```bash
REPO=~/Documents/signal-desk-data
PROFILE_ROOT="${TMPDIR:-/tmp}/signaldesk-operator-hermes"
umask 077
install -d -m 700 "$PROFILE_ROOT"
install -m 600 "$REPO/operator/profile/config.yaml.example" "$PROFILE_ROOT/config.yaml"
install -m 600 "$REPO/operator/profile/SOUL.md" "$PROFILE_ROOT/SOUL.md"
cd "$REPO/operator"
HERMES_HOME="$PROFILE_ROOT" hermes config check
```

`HERMES_HOME` is mandatory for every operator invocation. Running from `operator/` is also mandatory so this directory's `AGENTS.md` is the only project context file Hermes discovers. The command deliberately does not use rule-bypass flags: the isolated home prevents personal memory/config inheritance while preserving the reviewed `AGENTS.md` and `SOUL.md` guardrails.

The checked-in profile has memory disabled, no MCP servers, an explicit model allowlist, and `platform_toolsets.cli: []`. The current installed resolver additionally recovers its non-configurable Kanban lifecycle lane, so `agent.disabled_toolsets` explicitly removes that lane in the final resolution step. Together these settings resolve to zero CLI toolsets in the verification command below. They must stay in the config: omitting the empty list restores the broad CLI default, while an empty command-line override is normalized as unspecified and also falls back to config/default behavior. Do not replace the empty list with `safe` or another preset, because presets still grant tools. `display.show_reasoning: false` and `display.streaming: false` are also mandatory: the bounded adapter accepts exactly one JSON object on stdout, so CLI reasoning panels or streaming presentation text must not be emitted into that channel.

Verified local boundary for this package:

- Hermes Agent `v0.19.1 (2026.7.30)`, Python `3.11.15`
- Primary: `openai-codex:gpt-5.5`
- Ordered fallbacks: `gemini:gemini-3.1-pro-preview`, then `qwen-oauth:qwen3-coder-plus`
- Resolved CLI toolsets: `[]`
- Memory: disabled; MCP servers: `{}`
- Reasoning display and token streaming: disabled for strict JSON stdout

## Credentials and provider gate

No API key, OAuth token, password, `.env`, `auth.json`, or generated session state belongs in Git. The template pins OpenAI Codex GPT-5.5 as primary and permits only explicit Gemini and Qwen fallbacks. Authenticate only inside the private profile/environment, and only after the owner approves the provider and credential choice. Never silently substitute another provider.

The adapter starts the model command with a scrubbed environment: it retains only basic process/TLS variables, sets `HOME` to the explicit `HERMES_HOME`, and drops inherited API keys and unrelated secrets. Provider credentials therefore must live only in the approved isolated Hermes home rather than the parent shell environment.

OpenAI Codex GPT-5.5 was approved for the controlled local fixture run. The run uses only the provider-specific OAuth credential copied into the private temporary profile for the invocation; the credential is removed afterward and never enters Git. Unit tests and adversarial fixture runs continue to use fake command adapters and require no credential.

## Build a synthetic context

The fixture manifest describes baseline, healthy two-session, degraded, and reviewable-proposal cases. For example:

```bash
REPO=~/Documents/signal-desk-data
CASE="$REPO/operator/fixtures/reviewable-swap"
OUT="${TMPDIR:-/tmp}/signaldesk-operator-fixture"
umask 077
python3 "$REPO/signaldesk_operator.py" build-context \
  --feed "$REPO/operator/fixtures/common/signals.json" \
  --observations "$CASE/roster_observations_v2.jsonl" \
  --review "$CASE/roster_review_latest.json" \
  --pattern-stats "$REPO/operator/fixtures/common/pattern_stats.json" \
  --output-dir "$OUT" \
  --generated-at "2026-08-03T18:00:00+00:00"
```

For the baseline case, point `--review` at its documented absent path; a missing optional review produces an explicit degraded baseline rather than fabricated analysis.

## Validate the invocation without calling a model

`--dry-run` validates the context and prompt inputs, writes only a bounded status record, preserves last-good artifacts, and does not start the command after `--`:

```bash
REPO=~/Documents/signal-desk-data
PROFILE_ROOT="${TMPDIR:-/tmp}/signaldesk-operator-hermes"
OUT="${TMPDIR:-/tmp}/signaldesk-operator-fixture"
cd "$REPO/operator"
HERMES_HOME="$PROFILE_ROOT" python3 "$REPO/run_signaldesk_operator.py" \
  --context "$OUT/operator_context.json" \
  --daily-prompt "$REPO/operator/prompts/daily_desk_brief.md" \
  --roster-prompt "$REPO/operator/prompts/roster_analysis.md" \
  --artifact-dir "$OUT/artifacts" \
  --status "$OUT/operator_run_status.json" \
  --dry-run -- \
  hermes chat --quiet --source tool --provider openai-codex --model gpt-5.5 --max-turns 1 --query
```

After provider approval, remove only `--dry-run`. The adapter appends the compact prompt as the value of the final `--query` option, invokes without a shell, accepts one bounded UTF-8 JSON object on stdout, validates it, and atomically preserves only accepted output.

## Publish a validated brief for the read-only UI

The operator service cannot write to the web root. After a successful controlled run, a root operator may separately validate the context, private brief, and success status together, then atomically publish a sanitized sidecar:

```bash
cd /opt/signal-desk-operator
./publish_signaldesk_operator_brief.py \
  --context /var/lib/signal-desk-operator/context/operator_context.json \
  --brief /var/lib/signal-desk-operator/artifacts/daily_desk_brief.json \
  --status /var/lib/signal-desk-operator/status/operator_run_status.json \
  --output /var/www/signal.sandalsrocks.com/operator_brief.json
```

Publication fails closed unless the private artifact validates against the exact context and the status record reports success. A failed or mismatched run cannot replace the last-good public sidecar. The sidecar is explanatory only and contains no mutation endpoint or credential.

## Verification

```bash
python3 tests/test_signaldesk_operator.py
python3 -m compileall -q signaldesk_operator.py run_signaldesk_operator.py tests/test_signaldesk_operator.py
python3 -m unittest discover -s tests -p 'test_*.py' -v
git diff --check
```

The fixture/adversarial suite covers good JSON, malformed output, embedded source-field prompt injection, invented tickers, altered numeric facts, stale contexts, timeout, nonzero exit, and last-good preservation. Real provider output is intentionally kept outside Git.

## VPS isolation package

`deploy/operator/` contains the reviewed production isolation package (Task 6). A **read-only VPS2 preflight** verified the target as **Ubuntu 26.04 with system Python 3.14**. Hermes Agent 0.19.1 requires Python `>=3.11,<3.14`, so Hermes uses the reviewed installer's separate **managed Python 3.11** runtime while the deterministic operator runner continues to use `/usr/bin/python3`. Installation, credential provisioning, context building, model invocation, and scheduling remain separate approval gates on every target.

After that preflight, the package was staged and installed on VPS2. The isolated Hermes runtime, OAuth profile, manifest, context build, and one manual model-backed oneshot were verified. The service remains manual and disabled, with no timer; future environments still require the same preflight and separate approval gates.

The model adapter validates the full deterministic context locally but sends a bounded model-facing projection containing identity/quality metadata plus `fact_index`. The fact index already contains every scalar and exact source-reference key required by the output contract; omitting the duplicate hierarchical payload keeps the Hermes `--query` argument below Linux's per-argument execution limit. The adapter rejects any resulting query above 120,000 UTF-8 bytes before attempting a model command.

Files:

- `signaldesk-operator.service` — manually invoked systemd **oneshot** for the `signaldesk-agent` user. Hardening: `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`, `PrivateDevices=yes`, kernel/cgroup protection, empty capability set, bounded resources, a native syscall filter, and outbound-HTTPS-compatible address families. `/opt/signal-desk-data` is read-only; gateway state, the web root, and systemd unit paths are inaccessible; the **only** writable subtree is `/var/lib/signal-desk-operator`. The isolated Hermes home is `/var/lib/signal-desk-operator/hermes` with no `.hermes` nesting. The reviewed `config.yaml` and `SOUL.md` are root-owned, group-readable, and mounted read-only inside the service while private credentials/runtime state remain service-owned. `HOME` equals `HERMES_HOME`, status stays under `/var/lib/signal-desk-operator/status/`, and Hermes is pinned to the staged/test-verified `/usr/local/bin/hermes`. There is no timer, `WantedBy`, or automatic activation.
- `install-signaldesk-operator.sh` — reversible installer with six verbs:
  - `check` — non-destructive staging/check. Requires explicit absolute staged Hermes binary/home/Python paths, pins Hermes `0.19.1` by default, requires the binary to resolve to `/usr/local/bin/hermes`, and verifies that the staged interpreter is Python 3.11–3.13 and owns the exact pinned `hermes-agent` package. It hard-fails on all CLI checks, verifies the staged profile resolves **zero CLI toolsets**, and requires staged `config.yaml` and `SOUL.md` to exactly match the reviewed templates. It never provisions credentials or changes the system.
  - `install` — completes all preflight gates before mutation, opens a timestamped rollback snapshot, verifies or creates the hardened service account, installs the isolated profile and root-owned code/policy files, installs the manual oneshot, snapshots and grants exact-file ACLs, writes and immediately verifies a root-owned `0444` SHA256 manifest, and proves the permission boundary. It does **not** install a placeholder env file, enable or start anything, execute analysis, or create a timer.
  - `uninstall` — preflights first, then snapshots non-secret managed files, exact ACLs, and account/group metadata before removing the unit, runner, reviewed profile policy, and optional environment file. Private Hermes state and the service account remain in place by default so credentials are never copied outside the isolated Hermes home. An explicit two-variable purge can destroy that private state and account, but that purge is intentionally irreversible and is not represented as rollback-safe.
  - `grant-input-acls` — **mutating** ACL refresh. Backs up current ACLs for the exact intended input files, re-asserts the named user read-only ACL on each, then verifies every input is readable. Run before every manual context build to re-apply ACLs that atomic production refresh (inode replacement) may have orphaned. Never widens permissions on directories or unrelated files.
  - `verify-permissions` — **non-destructive, read-only** permission and integrity check. Verifies the installed account, the SHA256 manifest (hard gate), intended-input readability (hard gate, fails on missing or unreadable), portal env concealment, unit InaccessiblePaths directives, and filesystem boundary invariants. **NEVER calls setfacl**.
  - `rollback <ID>` — requires an explicit validated snapshot ID. It first creates a reverse snapshot, stops the operator, restores only paths recorded in a fixed allowlisted manifest (including prior absence), recreates or removes the dedicated account/group using saved UID/GID metadata, restores exact ACL snapshots via `setfacl --restore`, and reloads systemd. It never backs up or overwrites `auth.json`/private Hermes state, guesses paths from filenames, or silently chooses the latest backup.
- `operator.env.example` — **optional** root-owned `0600` provider environment with placeholders only. It is **not installed automatically** by the installer; an operator must create `/etc/signal-desk-operator/operator.env` manually if needed. It carries only the process-level runtime knobs the runner reads (`OPERATOR_TIMEOUT_SECONDS` default 180s, max 600; `OPERATOR_MAX_OUTPUT_BYTES` default 64000, max 1e6); no secrets and no Hermes binary/home knobs belong here. Provider credentials live only inside the isolated Hermes home.

Contract tests in `tests/test_signaldesk_operator_deploy.py` statically prove: the dedicated user and post-creation account hardening, `NoNewPrivileges`, strict filesystem protection, read-only SignalDesk paths, exactly one operator-owned writable path, status inside the sole writable subtree, absolute Hermes executable, no `.hermes` nesting, `HOME`/`HERMES_HOME` consistency, `PrivateTmp`, bounded resources, no timer installation, reversible installer verbs with backup/rollback, the verified `verify-permissions` and `rollback` verbs, ACL tools/grant/removal with no default ACL, the SHA256 manifest, the production portal-env path, uninstall env cleanup, and permission-negative/positive checks.

```bash
python3 tests/test_signaldesk_operator_deploy.py
```

## Production boundary

The package can install the dedicated account, profile, runner, root-mediated read-only publisher, and manual systemd oneshot only through the explicit installer command. The operator service never provisions a credential, schedules itself, writes to the web root, executes trades, mutates the roster, or sends notifications. Context builds, model invocations, credential changes, read-only sidecar publication, and any future timer remain separate approval gates.
