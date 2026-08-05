# SignalDesk Operator v1 — local profile package

This package lets a no-tool Hermes process explain a compact, deterministic SignalDesk context. Deterministic Python remains the only source of prices, indicators, scores, ranks, thresholds, dates, deltas, and proposal identity. Model output is strict JSON and is validated before an atomic last-good artifact is replaced.

Operator v1 cannot execute trades, alter the Core roster, refresh data, deploy files, publish to the web, send messages, or schedule itself.

## Files

- `AGENTS.md` — project-level output and capability restrictions, loaded because Hermes is launched from this directory.
- `profile/SOUL.md` — isolated analyst identity template.
- `profile/config.yaml.example` — no-memory model allowlist with no credentials.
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

## Verification

```bash
python3 tests/test_signaldesk_operator.py
python3 -m compileall -q signaldesk_operator.py run_signaldesk_operator.py tests/test_signaldesk_operator.py
python3 -m unittest discover -s tests -p 'test_*.py' -v
git diff --check
```

The fixture/adversarial suite covers good JSON, malformed output, embedded source-field prompt injection, invented tickers, altered numeric facts, stale contexts, timeout, nonzero exit, and last-good preservation. Real provider output is intentionally kept outside Git.

## Production boundary

This local package does not install Hermes, create a service account/profile, provision a credential, install systemd, schedule work, read production data, publish UI artifacts, or send notifications. Those remain separate approval gates.
