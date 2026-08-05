# SignalDesk Operator v1 Implementation Plan

> **For Hermes:** Use the `subagent-driven-development`, `hermes-agent`, and `software-development-lifecycle` skills to implement this plan task-by-task. Treat the official Hermes documentation as authoritative for installation and configuration commands.

**Goal:** Add a secured SignalDesk operating layer that detects pipeline/data problems, explains material desk changes, and drafts Core-roster analysis without allowing an LLM to compute market facts, mutate production state, deploy files, or execute roster swaps.

**Architecture:** Deterministic Python code reads existing SignalDesk artifacts and builds a compact, source-labeled operator context plus a data-quality report. An isolated Hermes process receives only that compact context and returns strict JSON for additive daily-brief and roster-analysis artifacts. A deterministic validator rejects malformed, stale, unsupported, or uncited output before atomically preserving a last-good artifact. On the VPS, Hermes runs as an unprivileged dedicated Unix user with the SignalDesk runtime mounted/readable but not writable; only an operator-owned artifact directory is writable.

**Tech Stack:** Python standard library, JSON/JSONL, atomic `os.replace`, existing SignalDesk ledgers, Hermes Agent profile/CLI, systemd oneshot service, Linux filesystem permissions.

---

## Current verified state

- Repository: `~/Documents/signal-desk-data`
- Branch: `main`
- Production/GitHub baseline at plan creation: `0858d330942ddd6b3c063a245e6dbc85ce44ea8b`
- Production: `https://signal.sandalsrocks.com/`
- Production runtime: `/opt/signal-desk-data`
- Current coverage: 15 persistent Core, five rotating On Deck, separate Team Ideas
- Phase 3 is live: v2 market-session evidence, deterministic `roster_swap.py`, and a hardened refresh timer at 4:45 PM New York time
- Current v2 evidence at plan creation: one distinct session; no swap audit and no roster mutation
- VPS: Ubuntu 26.04, Python 3.14.4
- Hermes is **not installed on the VPS** at plan creation
- Unrelated local `.impeccable/` is untracked and must remain untouched

Re-check every live fact before relying on it. Do not assume the baseline commit or evidence count is still current.

## Product lanes

Operator v1 has three jobs:

1. **Operations Watchdog** — deterministic data and pipeline health; quiet when healthy.
2. **Daily Change Brief** — LLM explanation of deterministic changes, priorities, blockers, and what can be ignored.
3. **Core Roster Analyst** — qualitative analysis tied to the exact deterministic roster-review proposal; never creates or applies a roster mutation.

Later work, explicitly outside Operator v1:

- Source-backed earnings/event-risk radar
- Broader research queue management
- Natural-language queries over desk history
- UI publication of operator artifacts
- Telegram or email delivery
- Automated Hermes schedules/cron
- Phase 5 approval/apply workflow

## Non-negotiable boundaries

- Market prices, indicators, scores, ranks, session dates, deltas, thresholds, and proposal IDs come only from deterministic SignalDesk code.
- Hermes may explain facts supplied in the validated context; it may not invent or recompute them.
- Hermes cannot write `/opt/signal-desk-data`, `/var/www`, `/etc/systemd`, the Core roster, ledgers, gateway files, or deployment directories.
- Hermes cannot invoke `roster_swap.py`, refresh scripts, deployment scripts, brokerage actions, or messaging actions.
- The first production version is manually invoked. Do not create a Hermes cron job, systemd timer, UI control, webhook, or notification without separate approval.
- Preserve last-good artifacts on model, validation, source, or publication failure.
- Do not copy root credentials, the dashboard access code, personal Hermes configuration, SSH keys, or unrelated profile memory to the VPS agent.
- Use Bitwarden Secrets Manager for a durable provider credential if available. Ask the owner before provisioning or selecting the credential/provider.
- Model preference: primary GPT-5.5/Codex when practical; Gemini or Qwen may be explicit fallbacks. Do not configure or silently route to DeepSeek without the owner's approval.
- Operator text is research support, not financial advice or autonomous trade execution.

## Artifact boundaries

### Read-only production inputs

- `/opt/signal-desk-data/signals.json`
- `/opt/signal-desk-data/desk_roster.json`
- `/opt/signal-desk-data/results/roster_observations_v2.jsonl`
- `/opt/signal-desk-data/results/roster_observations_v2_latest.json`
- `/opt/signal-desk-data/results/roster_review_latest.json`
- `/opt/signal-desk-data/results/pattern_stats.json`
- Relevant generated context files already consumed by `signals.json`

Do not give the agent direct access to secrets, gateway state, portal sessions, Team Ideas raw storage, or writable production paths.

### Operator-owned paths

Proposed production layout; confirm against the installed Hermes version and service account before deployment:

- `/opt/signal-desk-operator/` — exact-release runner/prompts, root-owned and read-only to the service user
- `/var/lib/signal-desk-operator/` — dedicated service-account home and Hermes profile
- `/var/lib/signal-desk-operator/staging/` — temporary model output
- `/var/lib/signal-desk-operator/artifacts/` — validated last-good artifacts
- `/var/log/signal-desk-operator/` — bounded operational logs without prompts, credentials, or full market payloads
- `/etc/signal-desk-operator/operator.env` — root-owned `0600` provider environment, only if required

### Initial artifacts

1. `operator_context.json` — deterministic, compact input with source timestamps and exact values.
2. `data_quality_report.json` — deterministic health status; no model required.
3. `daily_desk_brief.json` — validated model interpretation tied to the exact context ID.
4. `roster_analysis.json` — optional analysis tied to the exact deterministic proposal ID; absent or explicitly unavailable before a reviewable proposal exists.

No Operator v1 artifact is published to the web root.

---

### Task 1: Define strict operator contracts with failing tests

**Objective:** Establish the input/output schemas and reject unsupported or stale claims before any Hermes installation.

**Files:**
- Create: `signaldesk_operator.py`
- Create: `tests/test_signaldesk_operator.py`
- Create: `operator/prompts/daily_desk_brief.md`
- Create: `operator/prompts/roster_analysis.md`

**Steps:**
1. Write fixtures for a complete 15+5 feed, two market sessions, a current review, and incomplete/stale variants.
2. Add failing tests for deterministic context IDs, required source timestamps, exact Core/On Deck counts, stale/missing input rejection, and baseline behavior when only one session exists.
3. Define strict daily-brief validation: schema version, exact `context_id`, generated timestamp, bounded arrays, supported tickers only, supplied numeric facts only, explicit uncertainty, and no mutation/approval instructions.
4. Define strict roster-analysis validation: exact `context_id`, exact `proposal_id`, exact candidate/incumbent, source references, and recommendation limited to `hold`, `continue_watching`, or `review_swap`.
5. Reject markdown fences, trailing prose, NaN/Infinity, unknown fields where unsafe, unsupported tickers, stale context IDs, invented URLs, and output that tells the system to apply or deploy.
6. Run `python3 tests/test_signaldesk_operator.py`; confirm the tests fail before implementation.
7. Implement the minimum standard-library validation and canonical hashing required to pass.
8. Re-run the targeted tests.

**Acceptance:** Invalid model output cannot overwrite a last-good artifact or create a roster/deployment action.

### Task 2: Build deterministic watchdog and change context

**Objective:** Produce useful operator inputs without requiring an LLM and without duplicating market calculations.

**Files:**
- Modify: `signaldesk_operator.py`
- Modify: `tests/test_signaldesk_operator.py`

**Steps:**
1. Add failing tests for missing files, malformed JSON, schema drift, stale timestamps, incomplete Core coverage, On Deck count mismatch, duplicate tickers, non-unanimous market sessions, review/feed disagreement, and unavailable comparison history.
2. Read current facts from existing artifacts; do not call market APIs or recompute technical indicators.
3. Compare the two newest distinct market sessions from the v2 ledger. If fewer than two exist, return an explicit baseline state instead of invented changes.
4. Build deterministic change records for rank/priority movement, setup status, quality-gate state, trigger/stop proximity supplied by the feed, Core/On Deck membership, and review progress.
5. Emit a compact `data_quality_report` with `healthy`, `degraded`, or `blocked`; include actionable machine-readable issue codes.
6. Keep output ordering deterministic and canonical.
7. Run targeted tests.

**Acceptance:** The watchdog is independently useful and remains deterministic even if Hermes is unavailable.

### Task 3: Add a safe model-output adapter and last-good publisher

**Objective:** Invoke a replaceable command adapter, validate its output, and atomically preserve only accepted artifacts.

**Files:**
- Modify: `signaldesk_operator.py`
- Create: `run_signaldesk_operator.py`
- Modify: `tests/test_signaldesk_operator.py`

**Steps:**
1. Add failing tests using a fake command executable; do not call a real provider in unit tests.
2. Pass the compact context to the command adapter without exposing arbitrary filesystem paths or shell interpolation.
3. Require a single JSON object on stdout; treat banners, markdown, mixed prose, timeout, nonzero exit, and oversized output as failures.
4. Validate against the strict contract from Task 1.
5. Write accepted artifacts through a same-directory temporary file, `fsync`, `os.replace`, and parent-directory `fsync`.
6. On failure, retain the prior artifact and write only a bounded operational status record without raw prompts or secrets.
7. Add `--dry-run`, explicit input/output paths, command timeout, and maximum output size.
8. Confirm the runner contains no roster swap, refresh, deploy, web publication, or messaging path.
9. Run targeted tests.

**Acceptance:** A malicious, malformed, stale, or failed model response cannot affect SignalDesk state or erase the last good brief.

### Task 4: Create the isolated Hermes prompt/profile package locally

**Objective:** Define the smallest Hermes capability set necessary to produce JSON analysis.

**Files:**
- Create: `operator/AGENTS.md`
- Create: `operator/profile/config.yaml.example`
- Create: `operator/profile/SOUL.md`
- Create: `operator/README.md`
- Modify: `tests/test_signaldesk_operator.py`

**Steps:**
1. Check the current official Hermes docs and installed CLI help before finalizing commands or configuration keys.
2. Define an analyst identity that is concise, source-bound, uncertainty-aware, and prohibited from giving autonomous trade or mutation instructions.
3. Configure no memory, messaging, browser, Home Assistant, delegation, cron, or broad terminal access for Operator v1.
4. Prefer invoking Hermes with no tools; if the installed version requires a toolset, use the smallest read-only/safe set and prove it cannot write or execute.
5. Pin the primary provider/model and explicit allowed fallbacks. Ensure DeepSeek is absent.
6. Keep credentials out of the repository; provide environment/key names only in examples.
7. Add static tests for prohibited tools/actions, required model restrictions, and prompt contract markers.
8. Run targeted tests.

**Acceptance:** The local package is self-contained, contains no secret, and cannot silently gain broad tools through inherited personal configuration.

### Task 5: Verify with fixtures and one controlled real-model dry run

**Objective:** Prove useful, grounded output before touching production.

**Files:**
- Create: `operator/fixtures/` with synthetic, non-sensitive market fixtures
- Modify: `tests/test_signaldesk_operator.py`
- Modify: `operator/README.md`

**Steps:**
1. Run baseline, healthy-two-session, degraded-data, and reviewable-swap fixtures through the deterministic context builder.
2. Run fake-agent cases for good JSON, malformed JSON, prompt-injection text embedded in source fields, invented ticker, altered numeric fact, stale context, timeout, and nonzero exit.
3. After the owner approves the provider/credential choice, run one controlled real-model fixture invocation locally or in an isolated temporary environment.
4. Inspect the artifact for factual grounding, usefulness, verbosity, uncertainty, and absence of action overreach.
5. Keep the real run out of Git; commit only synthetic fixtures and tests.
6. Run the full repository suite, standalone tests, Python compilation, `git diff --check`, and secret scan.

**Acceptance:** The model produces a concise, valid brief from synthetic input, while every adversarial case fails closed.

### Task 6: Prepare the VPS isolation package

**Objective:** Make production installation reversible and prove the service account cannot mutate SignalDesk.

**Files:**
- Create: `deploy/operator/signaldesk-operator.service`
- Create: `deploy/operator/install-signaldesk-operator.sh`
- Create: `deploy/operator/operator.env.example`
- Create: `tests/test_signaldesk_operator_deploy.py`
- Modify: `operator/README.md`

**Steps:**
1. Add contract tests for a dedicated `signaldesk-agent` user, `NoNewPrivileges`, strict filesystem protection, read-only SignalDesk paths, a single operator-owned writable path, private temp, bounded resources, and no timer installation.
2. Install Hermes to a staged/test location first; record the exact version and verify `hermes --help`, `hermes profile create --help`, `hermes chat --help`, and profile/config paths.
3. Do not run the remote install or provision a credential until the owner explicitly approves the reviewed package and provider choice.
4. Create the dedicated Unix account with no password, no sudo, no SSH authorized keys, and an isolated home.
5. Create the `signaldesk` Hermes profile as that user; do not clone personal/root profiles or memories.
6. Install root-owned runner/prompt files and operator-owned artifact directories with explicit modes.
7. Install a manually invoked systemd oneshot service only. Do not enable a timer.
8. Prove the service user cannot write the roster, results ledger, runtime, web root, systemd directory, gateway state, or portal env; prove it can write only the operator artifact directory.
9. Verify the service can read only the intended SignalDesk artifacts and reach only the configured model provider through ordinary outbound HTTPS.
10. Back up before every production change and preserve an uninstall/rollback path.

**Acceptance:** The operator can analyze supplied context but has no operating-system permission to mutate SignalDesk production state.

### Task 7: Run one manual production analysis and stop

**Objective:** Validate the isolated operator against current read-only production data without publishing or scheduling it.

**Files:**
- Production read-only inputs: `/opt/signal-desk-data/`
- Production outputs: `/var/lib/signal-desk-operator/artifacts/`

**Steps:**
1. Re-run the SignalDesk deployment verifier and confirm the refresh lock is free.
2. Back up the operator profile/config and any prior operator artifacts.
3. Run the deterministic watchdog/context builder as the dedicated service user.
4. Confirm the context reflects the current exact Core, On Deck, market session, and review evidence count.
5. Invoke the oneshot operator once.
6. Validate the artifact independently and inspect it manually.
7. Confirm all SignalDesk runtime, roster, ledger, web-root, gateway, and systemd hashes remain unchanged except the explicitly installed operator service/package.
8. Confirm no message was sent, no timer exists, no UI artifact was published, and no swap audit was written.
9. Record the Hermes version, model/provider, context ID, artifact ID, validation result, and rollback path without recording secrets.
10. Stop. Present the artifact and operational evidence to the owner before proposing scheduling, notifications, UI publication, event research, or Phase 5 work.

**Acceptance:** One grounded production brief exists in the isolated artifact directory, and production SignalDesk behavior/state is otherwise unchanged.

---

## Verification gate

Before reporting Operator v1 complete:

```bash
python3 -m compileall -q .
python3 -m unittest discover -s tests -p 'test_*.py' -v
python3 test_update_13f_context.py
git diff --check
```

Also require:

- Secret scan passes.
- Independent spec-compliance and adversarial reviews pass.
- Hermes version/config/tool list is captured without secret values.
- Dedicated-user negative permission tests pass.
- Real-model output passes deterministic validation.
- Last-good preservation is exercised.
- Local, GitHub, staged release, and production hashes match for deployed files.
- Existing authenticated SignalDesk browser verification still passes.
- Core roster, v1/v2 ledgers, swap audit, Team Ideas, and web root remain unchanged by operator execution.

## Decision gates for the owner

The implementation session may complete local Tasks 1–5 without further production authorization. It must ask before:

1. Installing Hermes or creating a Unix user/profile on the VPS.
2. Provisioning or selecting a provider credential.
3. Installing the systemd oneshot service.
4. Running against real production data.
5. Adding any schedule, notification, UI surface, external research source, or mutation capability.

## Definition of done for Operator v1

Operator v1 is done when a manually invoked, isolated Hermes process can turn a deterministic, validated SignalDesk context into a useful daily brief and optional proposal-bound roster analysis; malformed output fails closed; the watchdog works without a model; and operating-system permissions make production mutation impossible. No timer, message delivery, UI publication, or automatic roster action is part of this version.
