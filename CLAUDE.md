# SignalDesk project context

SignalDesk is the owner's private ranked trading desk. It scans a market universe, ranks candidate setups, and presents decision-first research with explicit triggers, stops, targets, invalidation, and data-quality gates. It is decision support, not a broker or execution terminal.

## Canonical repository

Repository root: `~/Documents/signal-desk-data`

- `web/index.html` — canonical self-contained UI source (current baseline: `1.49-persistent-core-desk`)
- `web/signals.json` — generated external feed; ignored by Git
- `web/pattern_stats.json` — generated outcome aggregates; ignored by Git
- `universe_scan.py` — candidate scan, chart/news/event inputs, and Team Ideas attachment
- `generate_signals.py` — scoring, decision, quality-gate, and feed generation
- `update_13f_context.py` — SEC Form 13F context
- `update_smart_money_context.py` — corporate-insider and public-disclosure context
- `update_signal_outcomes.py` / `update_pattern_stats.py` — outcome ledger and aggregates
- `deploy/team-ideas/` — authenticated gateway and asynchronous refresh runner
- `tests/` — pipeline and API tests

The old paths in `~/Documents/SignalDesk_FirstPass_v3.html`, `signals.json`, and `pattern_stats.json` are compatibility symlinks into `web/`. Do not move the canonical source back out of this repository.

## Safety and deployment

Production is `https://signal.sandalsrocks.com/`. Never deploy or touch production unless the owner explicitly asks. Back up the live files before every deployment and verify the authenticated application afterward.

Never commit:

- access codes, session secrets, tokens, `.env`, or populated `portal.env` files
- `team_ideas.json` or other user-submitted research state
- generated feeds, run logs, outcome ledgers, snapshots, caches, backups, or review screenshots

Use `deploy/team-ideas/portal.env.example` and `team_ideas.example.json` only as schemas.

## Local development

The UI has no build step. Serve the canonical web directory over HTTP:

```bash
python3 -m http.server 8771 --directory web
# http://127.0.0.1:8771/
```

A clean checkout can render the feed embedded in `web/index.html`. A local refresh writes fresh sidecars under `web/`:

```bash
./run_signal_desk_refresh.sh --limit 18
```

The refresh makes outbound requests to market/public-disclosure sources and can take time. The script is local-only; production publishes from GitHub Actions.

## Verification

Install browser tooling once:

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m playwright install chromium
```

Run syntax and unit checks:

```bash
python3 -m compileall -q .
python3 -m unittest discover -s tests -p 'test_*.py' -v
python3 test_update_13f_context.py
```

With the local server running, run UI and data-honesty checks:

```bash
python3 verify_fullview_foundation.py
python3 check_contrast.py
python3 audit_coverage.py
python3 audit_coverage.py --variance
```

After editing JavaScript in `web/index.html`, extract the final `<script>` and run `node --check` against it. If the DOM changes, update the selectors in `audit_coverage.py`; a stale probe can misreport an empty panel as invariant data.

## Interface and design contract

- Five workspace tabs: `decision`, `chart`, `smart`, `tape`, `history`
- Hash routes: `#ADBE`, `#ADBE/technicals`, and `#list=swing`
- Persistent left rail owns trade map and trade plan
- Green = cleared, amber = conditional, red = blocked, blue = interactive only
- Prose uses readable foreground color; muted color is for metadata
- Pills are small rounded rectangles, not capsules
- No decorative colored top rules on cards
- Preserve WCAG AA contrast, visible focus, reduced motion, and zero horizontal overflow at 390px

## Data-honesty contract

This application can influence real-money decisions. Never fabricate data or remove uncertainty labels.

- Yahoo public endpoints provide price, volume, intraday chart, event-calendar, and news inputs.
- SEC datasets provide 13F institutional context.
- OpenInsider and the public congress-trading dataset provide delayed disclosure context.
- Team Ideas are a review queue, not recommendations. Newly submitted tickers remain queued/analyzing until the full pipeline produces a data-backed record.
- The Intraday Tape panel remains sample/layout data and must retain a prominent `SAMPLE DATA` label until a real time-and-sales source exists.
- History rates must disclose sample size and pending/completed outcomes. Do not present pending observations as validated evidence.
- Let missing or invalid levels fail visibly; never guess a trade level the parser could not establish.
- Target 1 is the next observed resistance above entry. Modeled 2R is a separately labeled stretch target and is unavailable when no observed Target 1 exists.
- Outcome ledgers are target-model-versioned. Never mix legacy synthetic-target history into `observed_resistance_v2` statistics.

## Hard-won implementation notes

- Never delete JavaScript functions by byte or line-index range; adjacent top-level constants can disappear with them.
- Media-query source order still controls the cascade at overlapping breakpoints.
- Grid children that contain scrollable content need `min-width: 0`.
- Apply `color-scheme` to `<html>`, not only the themed body.
- Hidden tab panels remain in the DOM; scope browser probes to `.tabPanel.active`.
- Tests should set theme state explicitly because the app persists it.
- Keep Team Ideas API writes authenticated, validated, size-limited, and atomic under the gateway/runner shared file lock.
