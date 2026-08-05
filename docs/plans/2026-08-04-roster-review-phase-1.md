# Read-Only Core Roster Review Phase 1 Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Record one deduplicated roster-observation run after every successful SignalDesk refresh and generate a validated, read-only Core swap review from accumulated history.

**Architecture:** Add one dependency-free `roster_review.py` module/CLI. Each JSONL line owns a full successful refresh with exactly 15 Core and 5 On Deck observations; Team Ideas remain separate. The same module aggregates history into one proposal document but never writes `desk_roster.json`, invokes refresh, or deploys.

**Tech Stack:** Python standard library, JSON/JSONL, POSIX `fcntl` locks, existing shell refresh runners, `unittest`.

---

### Task 1: Specify the observation and proposal contracts

**Objective:** Make roster history and review-state invariants executable before implementation.

**Files:**
- Create: `tests/test_roster_review_pipeline.py`

**Steps:**
1. Add fixture feeds containing 15 Core, 5 On Deck, and an independent Team Idea.
2. Add a failing test requiring exactly 20 roster observations and preserving price, volume, volatility, score, quality, and risk/reward metrics.
3. Add failing tests for duplicate run suppression and malformed lane/roster coverage.
4. Add failing proposal tests for insufficient history, a review-ready one-for-one swap, and invalid projected Core membership.
5. Run `python3 tests/test_roster_review_pipeline.py -v`; expect file failure because `roster_review.py` does not exist.

### Task 2: Implement the append-only observation ledger

**Objective:** Persist each validated refresh exactly once without changing existing outcome history.

**Files:**
- Create: `roster_review.py`
- Modify: `run_signal_desk_refresh.sh`
- Modify: `run_signal_desk_refresh_vps.sh`

**Steps:**
1. Implement `build_observation_run(feed, run_id, captured_at)` with schema version 1.
2. Require 15 unique declared/analyzed Core names, 5 unique On Deck names, no overlap, and no Team Ideas in observations.
3. Derive numeric price, day move, relative volume, current/average dollar volume, ATR percentage, scores, quality state, and first-target R from the existing feed and price-volume snapshot.
4. Implement `append_observation_run(path, run)` under a sibling lock file; reject malformed existing lines and conflicting duplicate run IDs, return `False` for an idempotent retry, and fsync successful appends.
5. Add the `record` CLI and atomically write a latest-run JSON document.
6. Invoke `record` only after the refresh's feed validation succeeds.
7. Preserve the valid refresh and prior review when transient data failure leaves 15+5 coverage incomplete; propagate every other recorder failure.
8. Re-run the observation tests.

### Task 3: Implement the read-only reviewer

**Objective:** Produce an explainable review document without production mutation authority.

**Files:**
- Modify: `roster_review.py`

**Steps:**
1. Implement strict JSONL loading and schema validation under the ledger's shared read lock.
2. Aggregate ticker history by lane across distinct trading dates.
3. Require at least five distinct dates and three On Deck appearances before considering a swap.
4. Calculate an explainable review-priority score from average desk score, quality-pass rate, acceptable-R/R rate, and trap-score penalty.
5. Compare the highest-priority eligible On Deck name with the lowest-priority Core name.
6. Emit only `insufficient_evidence`, `keep_current_roster`, or `review_swap`; never emit an applied state.
7. Validate candidate/incumbent membership and the projected 15-name Core before writing output atomically.
8. Add the `review` CLI and run it after a successful ledger append.
9. Re-run the proposal tests.

### Task 4: Verify integration and non-mutation

**Objective:** Prove Phase 1 is safe and regression-free.

**Files:**
- Modify: `README.md`

**Steps:**
1. Document generated files under `results/` and their read-only status.
2. Run `python3 -m py_compile roster_review.py`.
3. Run `python3 tests/test_roster_review_pipeline.py -v` and `PYTHONPATH=. python3 tests/test_core_watchlist_pipeline.py -v`.
4. Run `python3 -m unittest discover -s tests -p 'test_*.py' -v`.
5. Run `python3 test_update_13f_context.py`.
6. Generate a temporary observation ledger/review from the current local feed and confirm the current roster file hash is unchanged.
7. Inspect `git diff --check`, `git diff --stat`, and the full diff.
8. Do not install Hermes, deploy, commit, or push in Phase 1.
