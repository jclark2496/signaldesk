# SignalDesk

Decision-first market research desk for ranking candidate setups, reviewing trade plans, and routing team-submitted tickers through a quality-gated analysis pipeline.

> **Research software only.** SignalDesk does not connect to a brokerage, place trades, or guarantee data completeness. It is not financial advice.

## What it does

SignalDesk turns market and public-disclosure data into a compact research workspace designed to answer practical questions:

- Is this a **buy, wait, avoid, or investigate** candidate?
- What exact trigger would make the setup actionable?
- Where are the stop, targets, and invalidation line?
- Does the expected reward justify the risk?
- What event, liquidity, or data-quality condition blocks the trade?
- Are corporate insiders, public officials, or institutions adding useful context?
- How have comparable tracked setups performed once enough outcomes close?

The current UI is a self-contained HTML application with five ticker tabs:

1. **Trade Plan** — plain-English decision, entry rule, risk rule, targets, blockers, and next confirmation
2. **Technicals** — chart, price structure, volume, levels, and setup checks
3. **Smart Money** — corporate-insider, public-disclosure, and SEC 13F context
4. **Data Tape** — catalysts, news, key levels, and a clearly labeled sample intraday-tape surface
5. **History** — tracked outcome buckets with explicit sample-size and completion disclosures

The home board contains ranked day-trade, swing, Team Ideas, and trap-warning lists. Light and dark themes share the same information hierarchy and accessibility requirements.

## Current status

- UI baseline: `1.49-persistent-core-desk`
- Coverage model: 15 persistent Core stocks, five rotating On Deck discoveries, and independently protected Team Ideas.
- Mobile is decision-first: compact regime context, three initial candidates, direct trigger/R/R/blocker rows, and deliberate disclosures for price/volume/levels, market depth, the level map, trade rules, and management.
- Desktop preserves the full ranked list and fully expanded ticker workspace.
- The ticker workspace has one authoritative command header for action, trigger condition, invalidation, Now, Stop, T1, reward/risk, and trigger distance; ranking evidence is collapsed by default.
- Data-health states explicitly distinguish current, stale, saved-fallback, partial pattern-history, and failed-refresh conditions.
- Production: `https://signal.sandalsrocks.com/` behind an authenticated gateway
- Runtime: Python standard library plus shell tooling; no application package install is required
- Browser QA: Playwright is used only for development verification
- Repository visibility: public, MIT licensed

### Data honesty

SignalDesk can influence real-money decisions, so incomplete data is treated as a product state rather than hidden behind optimistic copy.

| Surface | Current source/state |
|---|---|
| Daily and intraday price/volume | Yahoo public chart endpoints |
| News and event-calendar inputs | Yahoo public search/quote-summary endpoints |
| Corporate-insider context | OpenInsider with links back to public filings when available |
| Public-official disclosures | `kadoa-org/congress-trading-monitor` public dataset |
| Institutional context | SEC Form 13F datasets and filing links |
| Team Ideas | Authenticated shared queue, analyzed by the normal pipeline |
| Outcome history | Versioned `observed_resistance_v2` snapshot/outcome ledger with completed and pending counts |
| Intraday time-and-sales tape | **Sample layout data; visibly labeled `SAMPLE DATA`** |

These upstream interfaces can be delayed, incomplete, rate-limited, or changed without notice. The scanner preserves fallback/error states instead of silently converting missing data into a positive signal.

`observed_resistance_v2` evidence is accepted only when Target 1 carries the expected version and observed-resistance source, belongs to the recorded resistance set, satisfies `stop < entry < target1`, and has an R multiple that recomputes from those levels. The same contract is enforced before an active BUY, before snapshot append, and during outcome evaluation.

## Architecture

```text
Authenticated browser
        |
        v
Python gateway -----------------------------------------+
  | static UI/feed                                      |
  | /api/team-ideas                                     |
  | /api/refresh                                        |
  v                                                     |
web/index.html + generated JSON                         |
                                                        |
Team Ideas store -> refresh runner -> refresh pipeline -+
                                      |
                 +--------------------+--------------------+
                 |                    |                    |
            Yahoo endpoints      SEC 13F datasets   disclosure sources
                 |                    |                    |
                 +--------> quality gates + ranking <------+
                                      |
                            signals + outcome snapshots
```

### Team Ideas lifecycle

1. An authenticated user submits a ticker, setup type, and short reason.
2. The gateway validates and atomically upserts the shared `team_ideas.json` store under a cross-process lock.
3. The refresh runner marks queued items as analyzing and starts the normal scanner.
4. Team-submitted tickers are protected from the ordinary ranking limit while being evaluated.
5. The generated feed either contains a complete, quality-gated ticker record or reports a data-unavailable/error state.
6. The UI polls until analysis is complete. Submission alone never creates a buy recommendation.

## Repository layout

```text
.
├── web/
│   └── index.html                  # canonical self-contained UI
├── deploy/team-ideas/
│   ├── gateway.py                  # authentication, static server, refresh + Team Ideas API
│   ├── refresh_api_runner.py       # serialized/retried refresh orchestration
│   └── portal.env.example          # non-secret environment schema
├── tests/
│   ├── test_score_component_scales.py
│   ├── test_smart_money_resilience.py
│   ├── test_team_ideas_pipeline.py
│   ├── test_roster_review_pipeline.py
│   ├── test_risk_reward_integrity.py
│   ├── test_web_command_header.py
│   ├── test_web_data_provenance.py
│   └── test_web_link_safety.py
├── universe_scan.py                # candidate scan and raw market context
├── generate_signals.py             # scoring, decisions, quality gates, final feed
├── desk_roster.json                # durable Core membership and On Deck capacity
├── roster_review.py                 # locked observation ledger + read-only swap review
├── roster_swap.py                   # deterministic dry-run/apply swap executor
├── update_13f_context.py           # SEC institutional context
├── update_smart_money_context.py   # insider and public-disclosure context
├── update_signal_outcomes.py       # snapshot outcome evaluation
├── update_pattern_stats.py         # aggregate history buckets
├── embed_signaldesk_data.py        # embeds feed fallback into the standalone UI
├── run_signal_desk_refresh.sh      # local-only refresh
├── run_signal_desk_refresh_vps.sh  # production-host refresh pipeline
├── verify_signaldesk_deploy.py     # static deployment integrity checks
├── verify_fullview_foundation.py   # responsive interaction and content checks
├── check_contrast.py               # rendered WCAG contrast audit
├── audit_coverage.py               # real/fallback/sample and variance audit
├── seed_candidates.json            # curated starter universe
├── team_ideas.example.json         # empty private-state schema
├── PRODUCT.md                      # product and design principles
└── CLAUDE.md                       # agent-facing engineering contract
```

Generated feeds, user submissions, snapshots, caches, backups, review artifacts, and credentials are deliberately excluded by `.gitignore`.

## Requirements

### Runtime

- Python 3.11 or newer
- Bash
- Network access to the configured market/public-disclosure sources
- `git` for the congressional-disclosure dataset cache
- `flock`, `systemd`, and a reverse proxy such as Caddy for the current production deployment

The scanner and gateway use the Python standard library. No runtime `pip install` is required.

### Development verification

- Node.js for JavaScript syntax checking
- Playwright with Chromium for browser tests

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements-dev.txt
python3 -m playwright install chromium
```

## What you can run

Two parts run on your own machine with no accounts or keys:

- **The page.** Serve `web/` and open it (step 1 below). It renders from the feed embedded in `web/index.html`.
- **The daily refresh.** `./run_signal_desk_refresh.sh` (step 2) pulls public market and disclosure data and rebuilds the feed. Set `SEC_USER_AGENT` and `SMART_MONEY_USER_AGENT` to a User-Agent with your own contact address first; SEC asks for one.

The rest depends on private services and is published for reading, not for running as is: the gateway in `deploy/team-ideas/` (it expects a sign-in proxy in front), the member tools in `deploy/live-member-tools/` and the operator in `deploy/operator/` (they need an agent runtime, model accounts and a chat bridge), and the workflows in `.github/workflows/` (they publish to the owner's server and need its secrets).

Yahoo and OpenInsider are public pages, not contractual APIs. Respect their terms and keep request rates low.

## Quick start

### 1. Serve the checked-in UI

```bash
python3 -m http.server 8771 --directory web
```

Open `http://127.0.0.1:8771/`.

`web/index.html` contains an embedded feed fallback, so the interface renders in a clean checkout even before a local refresh. Generated `web/signals.json` and `web/pattern_stats.json` sidecars take precedence when present.

### 2. Generate a fresh local feed

```bash
./run_signal_desk_refresh.sh
```

The default is intentionally **local-only**. It:

1. compiles the pipeline modules
2. analyzes all configured Core stocks, ranks five On Deck discoveries, and includes active Team Ideas
3. updates cached SEC 13F context
4. updates insider/public-disclosure context
5. generates and validates `signals.json`
6. appends research snapshots, one locked 15+5 roster observation, and a read-only roster review
7. refreshes outcome statistics and embeds the current feed and pattern statistics into `web/index.html`

The command makes real network requests and may take several minutes. It never deploys; production publishes from GitHub Actions.

`--limit N` overrides the total Core + On Deck target for a diagnostic run. It must be at least the configured Core count. With the default 15-stock roster, `--limit 18` means 15 Core + three On Deck; it no longer means 18 rotating discoveries. Non-20 diagnostic runs are deliberately excluded from persistent roster-review history so the 15+5 contract cannot be contaminated.

### Persistent desk membership

`desk_roster.json` is configuration, not generated output. Refreshes never rewrite it. Core stocks remain covered when their recommendation changes to Wait or Avoid; only their rank and current setup classification change. On Deck is the rotating discovery lane. Team Ideas are appended without consuming either lane's capacity.

Each successful default refresh with complete 15+5 coverage and a fresh, unanimous Yahoo daily-bar date appends one run to `results/roster_observations_v2.jsonl`, with exactly 15 Core and five On Deck observations. `results/roster_observations_v2_latest.json` mirrors the newest run, while `results/roster_review_latest.json` contains the current read-only review. Version 1 ledgers remain untouched as historical artifacts; v2 uses the actual New York market-session date instead of the refresh timestamp. Weekend, holiday, stale, incomplete, or inconsistent sessions skip roster recording and preserve the previous complete review. The reviewer requires at least five distinct market sessions and three On Deck appearances before it can return `review_swap`; otherwise it returns `insufficient_evidence` or `keep_current_roster`. Ledger reads and writes share one cross-process lock. The reviewer never writes `desk_roster.json`, starts a refresh, or deploys.

Complete reviews are published to the generated `web/roster_review.json` sidecar. The `Roster review` control in the SignalDesk header opens a read-only drawer with evidence progress, candidate/incumbent comparison, rationale, and the projected Core roster when a swap warrants review. Missing or invalid review data produces an unavailable state without blocking market data. Phase 2 has no approve, apply, roster-edit, or deployment control.

### Deterministic roster swaps

`roster_swap.py` is separate from refresh and review generation. It requires the exact proposal ID, promotion ticker, removal ticker, and human approver. The default is a read-only dry-run:

```bash
python3 roster_swap.py \
  --proposal results/roster_review_latest.json \
  --roster desk_roster.json \
  --audit results/roster_changes_v1.jsonl \
  --proposal-id roster-... \
  --candidate TICKER_TO_PROMOTE \
  --incumbent TICKER_TO_REMOVE \
  --approved-by jason
```

After reviewing that output, repeat the exact command with `--apply`. Apply mode writes append-only `planned` and `applied` audit events around an atomic one-for-one roster replacement. Replaying the same audited change is idempotent. The executor does not refresh data, deploy, make network requests, or expose a web approval action.

Production refresh scheduling is defined in `deploy/systemd/signal-desk-refresh.{service,timer}`. It runs at 4:45 PM New York time Monday through Friday, waits up to 15 minutes for the same refresh lock used by the gateway, and retries failures at 15-minute intervals with a bounded four-start limit. It never invokes the swap executor.

### 3. Use an isolated Team Ideas store locally

```bash
cp team_ideas.example.json team_ideas.json
```

`team_ideas.json` is ignored by Git. Never replace the example with real submissions.

## Testing

### Python syntax and unit tests

```bash
python3 -m compileall -q .
python3 -m unittest discover -s tests -p 'test_*.py' -v
python3 test_update_13f_context.py
```

### JavaScript syntax

The UI is intentionally a single deployable file. Extract its final `<script>` and check it with Node:

```bash
python3 - <<'PY'
from pathlib import Path
import re

html = Path("web/index.html").read_text()
scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
Path("/tmp/signaldesk-check.js").write_text("\n".join(scripts))
PY
node --check /tmp/signaldesk-check.js
```

### Browser and data-honesty checks

Start the local server in another terminal:

```bash
python3 -m http.server 8771 --directory web
```

Then run:

```bash
python3 verify_fullview_foundation.py
python3 check_contrast.py
python3 audit_coverage.py
python3 audit_coverage.py --variance
```

These checks cover required trade-plan fields, tab interaction, theme behavior, responsive overflow, page errors, rendered WCAG AA contrast, sample/fallback labeling, and fields that fail to vary across tickers.

### Deployment artifact check

Given a prepared directory containing `index.html`, `signals.json`, and optionally `pattern_stats.json`:

```bash
python3 verify_signaldesk_deploy.py /path/to/web-root
```

## Gateway configuration

The production gateway requires secrets supplied outside the repository. Start from `deploy/team-ideas/portal.env.example` and store the populated file with restricted permissions.

Important variables:

| Variable | Purpose |
|---|---|
| `PORTAL_ACCESS_CODE` | Shared portal login code |
| `PORTAL_SESSION_SECRET` | HMAC secret for signed session cookies |
| `PORTAL_LOGIN_MAX_FAILURES` / `PORTAL_LOGIN_BACKOFF_*` | Capped progressive login throttling |
| `SITE_ROOT` | Directory containing deployed web artifacts |
| `SIGNAL_DESK_REFRESH_RUNNER` | Asynchronous refresh-runner path |
| `SIGNAL_DESK_REFRESH_STATUS` | Shared refresh status JSON path |
| `SIGNAL_DESK_REFRESH_START_LOCK` | Cross-process refresh-start/status ownership lock |
| `SIGNAL_DESK_REFRESH_START_TIMEOUT` | Seconds before an orphaned provisional refresh is recoverable |
| `SIGNAL_DESK_TEAM_IDEAS` | Private Team Ideas state path |
| `SIGNAL_DESK_TEAM_IDEAS_LOCK` | Shared gateway/runner transaction lock path |
| `SIGNAL_DESK_REFRESH_SCRIPT` | VPS refresh pipeline path |
| `SIGNAL_DESK_REFRESH_LIMIT` | Total Core + On Deck target before protected Team Ideas are added; defaults to 20 |

The gateway binds to localhost by default and is intended to sit behind TLS termination. Authentication is enforced before static content and API access, and failed logins receive capped progressive backoff. Session cookies are `HttpOnly`, `Secure`, and `SameSite=Lax`.

Production relies on Caddy's default reverse-proxy behavior, which ignores incoming `X-Forwarded-*` values before setting them for the upstream. The gateway consumes a forwarded client address only from a localhost peer and only when it is one valid IP; lists and malformed values collapse to the direct peer key. Do not enable Caddy `trusted_proxies` or place another proxy/CDN in front without reviewing this throttle trust boundary.

## Deployment model

The current production design separates code, generated state, and served artifacts:

- `/opt/signal-desk-data` — scanner and refresh pipeline
- `/opt/signal.sandalsrocks.com` — gateway runner/status/log state
- `/var/www/signal.sandalsrocks.com` — deployed `index.html`, `signals.json`, and `pattern_stats.json`

A production release should always:

1. create a timestamped backup of the live web root and changed service files
2. stage files outside the live path
3. run syntax/unit/static verification on the staged release
4. promote files atomically where practical
5. verify gateway and reverse-proxy service health
6. authenticate through the public URL and exercise the changed workflow
7. compare deployed and local hashes

Do not commit populated environment files, Team Ideas state, refresh logs, or production snapshots. Do not enable public hosting or remove the authentication gateway without explicit approval.

## Design and accessibility contract

- Decision and trade-plan utility take priority over decorative fintech chrome.
- Green means cleared, amber means conditional, red means blocked, and blue is reserved for interaction.
- Prose must remain readable; muted colors are for labels, counts, timestamps, and sources.
- Preserve visible focus, reduced-motion support, WCAG AA contrast, and zero horizontal overflow at 390px.
- Cards do not use decorative colored top rules.
- Pills are small rounded rectangles, not capsules.
- Team Ideas remain a review queue, never an endorsement lane.

See `PRODUCT.md` and `CLAUDE.md` before changing UI structure or data semantics.

## Known limitations

- Yahoo and third-party public endpoints are not contractual market-data APIs and can be delayed or unavailable.
- Public insider, congressional, and 13F disclosures are delayed context—not intraday trade triggers.
- The Intraday Tape surface is sample data and is not a real time-and-sales feed.
- Outcome percentages are only meaningful with their displayed completed-sample count.
- The UI remains a large single HTML artifact. This keeps deployment simple, but future modularization should preserve the verified no-build fallback or add an equally reliable build/release process.

## Security and privacy

The running desk is private and sits behind sign-in; this repository is its public source. When you change it:

- never commit credentials or cookies
- never commit user-submitted Team Ideas
- never commit raw private research history, logs, or backups
- rotate any secret that appears in Git history rather than merely deleting the current file
- review staged content and run a secret scan before every push

## License

MIT. See `LICENSE`.
