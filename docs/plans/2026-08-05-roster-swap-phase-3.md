# Deterministic Core Roster Swaps — Phase 3 Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Add a deterministic, auditable, manually approved one-for-one Core roster swap executor and a safe VPS-native after-market observation schedule.

**Architecture:** Yahoo daily bars provide an explicit New York market-session date. Roster observations move to schema/ledger v2 and reject a refresh whose market-session date differs from the feed's New York calendar date, preventing weekends and market holidays from counting stale evidence. A separate `roster_swap.py` validates the latest proposal and explicit human approval coordinates, defaults to dry-run, and performs an atomic roster replacement under an append-only audit lock only with `--apply`.

**Tech Stack:** Python standard library, JSON/JSONL, `fcntl`, atomic `os.replace`, systemd timer/service, existing shell refresh pipeline.

---

### Task 1: Version observations around real market sessions

**Objective:** Record exchange-session dates rather than refresh calendar dates.

**Files:**
- Modify: `generate_signals.py`
- Modify: `roster_review.py`
- Modify: `tests/test_roster_review_pipeline.py`
- Create: `tests/test_market_session_safety.py`

**Steps:**
1. Add failing tests for Yahoo timestamp normalization, unanimous snapshot dates, stale/holiday rejection, v2 observation schema, and distinct-session aggregation.
2. Run the targeted tests and confirm failures.
3. Add `market_session_date` to each normalized quote and to complete unanimous price snapshots.
4. Require the snapshot session to match `feed.generated_at` in `America/New_York` before recording.
5. Set observation schema to v2 and aggregate review history from `run.market_session_date`.
6. Run targeted tests and confirm they pass.

### Task 2: Add deterministic swap validation and dry-run

**Objective:** Prove an exact proposal can safely produce exactly one Core replacement without mutation by default.

**Files:**
- Create: `roster_swap.py`
- Create: `tests/test_roster_swap_executor.py`

**Steps:**
1. Add failing tests for valid readiness, dry-run non-mutation, stale roster, wrong proposal ID/candidate/incumbent, keep-current proposals, malformed projected Core, and tampered proposal IDs.
2. Run tests and confirm failure because the module does not exist.
3. Implement proposal and approval-coordinate validation using existing roster/proposal contracts.
4. Construct the new Core list by replacing the incumbent at its current index; never trust proposal order.
5. Emit a JSON dry-run summary and leave roster/audit files untouched.
6. Run targeted tests.

### Task 3: Add atomic apply and append-only audit events

**Objective:** Apply an approved swap exactly once with recoverable audit evidence.

**Files:**
- Modify: `roster_swap.py`
- Modify: `tests/test_roster_swap_executor.py`

**Steps:**
1. Add failing tests for explicit `--apply`, planned/applied audit events, atomic roster output, replay idempotency, and recovery from a planned-only event.
2. Lock the audit transaction with `fcntl`.
3. Append and fsync `planned`, atomically replace the roster, then append and fsync `applied`.
4. Treat an already-applied matching change as success without duplicate mutation.
5. Reject unexplained roster drift.
6. Run targeted tests.

### Task 4: Version the refresh pipeline and define the VPS schedule

**Objective:** Generate v2 evidence automatically after the US market closes without coupling the timer to swaps.

**Files:**
- Modify: `run_signal_desk_refresh.sh`
- Modify: `run_signal_desk_refresh_vps.sh`
- Create: `deploy/systemd/signal-desk-refresh.service`
- Create: `deploy/systemd/signal-desk-refresh.timer`
- Create: `tests/test_signaldesk_refresh_timer.py`
- Modify: `README.md`

**Steps:**
1. Add static contract tests for v2 ledger names, timer timezone, shared refresh lock, and absence of swap execution.
2. Change observation artifact names from v1 to v2 while preserving v1 files.
3. Define a oneshot service using the existing VPS script and shared refresh lock.
4. Define `Mon..Fri *-*-* 16:20:00 America/New_York` with persistent catch-up.
5. Document dry-run/apply commands, audit location, ledger versioning, and timer behavior.
6. Run targeted tests and shell/unit syntax checks.

### Task 5: Review, deploy the scheduler, and verify

**Objective:** Prove the executor locally and safely install only the observation/scheduler portion in production.

**Files:**
- Production runtime: `/opt/signal-desk-data/`
- Production units: `/etc/systemd/system/signal-desk-refresh.{service,timer}`

**Steps:**
1. Run all repository tests, standalone 13F tests, Python compilation, shell syntax, JS syntax, `git diff --check`, and secret scan.
2. Review the complete diff; confirm `roster_swap.py` has no network/subprocess/UI/deploy path.
3. Commit and push the exact release.
4. Back up production runtime, results, web root, and any existing timer units.
5. Deploy exact-commit backend files; do not connect the executor to the gateway or UI.
6. Run one locked production refresh to create v2 evidence and verify it reports the actual exchange session.
7. Install/enable the timer and verify its next elapse in New York time.
8. Confirm local/GitHub/production commit parity, active services, available refresh lock, v1 ledger preservation, v2 ledger validity, and unchanged authenticated UI behavior.
