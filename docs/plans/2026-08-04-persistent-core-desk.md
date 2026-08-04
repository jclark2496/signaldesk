# Persistent Core Desk Implementation Plan

> **For Hermes:** Implement task-by-task with tests before each behavior change.

**Goal:** Replace SignalDesk's fully rotating top-18 candidate pool with 15 persistent Core stocks, five rotating On Deck discoveries, and independently protected Team Ideas.

**Architecture:** A tracked `desk_roster.json` owns persistent membership. `universe_scan.py` always analyzes Core names, fills only the On Deck lane from ranked discoveries, and appends Team Ideas. `generate_signals.py` preserves lane membership independently from Day/Swing/Avoid recommendations, and the UI exposes Core Desk as the default board.

**Tech Stack:** Python standard library, JSON, existing single-file HTML/JavaScript UI, unittest, Playwright.

---

### Task 1: Define and validate the roster contract

**Files:**
- Create: `desk_roster.json`
- Create: `tests/test_core_watchlist_pipeline.py`
- Modify: `universe_scan.py`

**Steps:**
1. Add failing tests for normalization, invalid symbols, duplicates, unsupported versions, and invalid On Deck limits.
2. Run `python3 -m unittest discover -s tests -p 'test_core_watchlist_pipeline.py' -v` and confirm failure.
3. Implement `load_desk_roster(path)` with a strict version-1 JSON contract.
4. Rerun the tests and confirm they pass.

### Task 2: Replace global top-N selection with lane-aware selection

**Files:**
- Modify: `universe_scan.py:108-121,911-990`
- Test: `tests/test_core_watchlist_pipeline.py`

**Steps:**
1. Add failing tests proving low-ranked Core names survive, discovery is capped, Team Ideas do not consume a rotating slot, and duplicate Core/Team membership emits one candidate.
2. Change `select_candidates` to accept Core membership and an On Deck limit.
3. Scan the union of starter universe, Core names, and Team Ideas.
4. Let Core names bypass the broad daily-mover qualification filter.
5. Emit roster coverage metadata, including missing Core names.
6. Run the focused scanner tests.

### Task 3: Preserve membership independently from recommendations

**Files:**
- Modify: `generate_signals.py:950-1034,1168-1225`
- Test: `tests/test_core_watchlist_pipeline.py`

**Steps:**
1. Add a failing test showing a Core candidate can be classified Avoid without losing Core membership.
2. Carry `desk_lane` into each generated candidate and append `core` or `on_deck` to the candidate list after recommendation scoring.
3. Rank Core and On Deck lanes by current action quality, then generated score.
4. Make Core the default list whenever covered Core candidates exist.
5. Copy roster coverage metadata to the final feed and bump the feed source/version.
6. Run focused risk/reward and feed-generation tests.

### Task 4: Add Core Desk and On Deck UI lanes

**Files:**
- Modify: `web/index.html`
- Create: `tests/test_web_persistent_roster.py`

**Steps:**
1. Add failing source/runtime tests for Core default selection, lane counts, mobile top-three expansion, and Core/Avoid dual membership.
2. Add Core Desk and On Deck tabs ahead of the existing setup filters.
3. Add restrained membership labels to rows without duplicating action state.
4. Use lane-specific empty-state copy and roster coverage warnings.
5. Keep the current mobile priority and full ticker workspace behavior.
6. Run Playwright at 390, 720, 1024, and 1440 pixels and inspect screenshots.

### Task 5: Select the initial Core 15

**Files:**
- Modify: `desk_roster.json`
- Create: `reports/core-roster-candidate-scorecard.json`

**Steps:**
1. Score all 72 starter names using current price/volume structure plus available v2 appearance history.
2. Treat the scorecard as decision support, not an automatic roster mutation.
3. Select 15 liquid, consistently tradable names with useful sector coverage.
4. Confirm five rotating slots remain and record the final proposed roster for review.

### Task 6: Full verification and staged release

**Files:**
- Modify: `README.md`
- Modify: `run_signal_desk_refresh.sh`
- Modify: `run_signal_desk_refresh_vps.sh`

**Steps:**
1. Run the full unit and Playwright suite.
2. Run a local refresh and verify Core membership remains stable across a second refresh while On Deck may change.
3. Run syntax, diff, secret, contrast, coverage, and foundation checks.
4. Obtain a read-only external review focused on membership persistence, quality-gate separation, and Team Ideas.
5. Back up production, stage the exact release with the current live feed, promote data dependencies first and HTML last, restart only the gateway if required, and verify authenticated desktop/mobile behavior.

## Acceptance criteria

- The configured 15 Core tickers remain on the desk across refreshes when market data is available.
- Core recommendation and rank can change without changing membership.
- At most five non-Core discoveries receive `desk_lane: on_deck`.
- Team Ideas are analyzed without consuming Core or On Deck capacity.
- A Core ticker can simultaneously belong to Day, Swing, or Avoid.
- Core Desk is the default board and mobile shows three rows before expansion.
- Missing Core coverage is explicit; stale data is never silently substituted.
