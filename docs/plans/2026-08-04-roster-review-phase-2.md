# Roster Review Phase 2: Read-only SignalDesk UX

## Goal

Expose the Phase 1 roster-review artifact inside SignalDesk without adding any roster mutation, approval, deployment, or agent authority.

## Product contract

- The board remains the default surface.
- A `Roster review` control in the existing header opens a native-dialog slide-over.
- The review file loads independently from `signals.json` and `pattern_stats.json`; an unavailable or invalid review must not block the desk.
- `insufficient_evidence` shows evidence collection progress and the generator rationale.
- `keep_current_roster` and `review_swap` show a side-by-side On Deck candidate versus Core incumbent comparison.
- `review_swap` is labeled as a read-only proposal and clearly states that no roster change has been made.
- There are no approve, apply, execute, deploy, or roster-edit controls in Phase 2.
- The dialog supports keyboard focus, Escape, backdrop dismissal, light/dark themes, and a full-width mobile layout without horizontal overflow.

## Data publication

1. After a successful complete 15+5 observation and review generation, copy `results/roster_review_latest.json` to `web/roster_review.json` locally.
2. VPS refreshes install the same artifact at `/var/www/signal.sandalsrocks.com/roster_review.json`.
3. Incomplete-coverage refreshes preserve the previous complete public review.
4. `web/roster_review.json` remains generated and git-ignored.
5. Local `--deploy` includes the review artifact when it exists.

## UI states

### Loading

The entry point is present while the review request is pending. Opening it shows a short loading state.

### Unavailable

A missing, failed, or unsupported review file produces a useful read-only empty state. The rest of SignalDesk remains operational.

### Collecting evidence

Show distinct sessions recorded, minimum sessions, required On Deck appearances, generated time, current Core count, and rationale.

### Keep current Core

Show the leading current On Deck candidate beside the lowest-priority Core incumbent, the measured priority difference, supporting metrics, and rationale. The current roster remains explicit.

### Review a Core swap

Show the same comparison plus the one-in/one-out projected Core roster. State clearly that this is a review recommendation only and no roster state changed.

## Verification

- Source tests cover publication wiring, read-only markup, and independent loading.
- Playwright covers evidence, swap, unavailable, keyboard close, dark mode, and 390px mobile overflow.
- Existing SignalDesk unit and browser tests remain green.
- Browser console and page errors are inspected on the real local feed.
- Desktop and mobile screenshots are reviewed before completion.
