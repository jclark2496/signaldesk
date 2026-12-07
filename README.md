<h1 id="signaldesk">
  <picture>
    <source media="(max-width: 650px) and (prefers-color-scheme: dark)" srcset="docs/readme/cover-mobile-dark.jpg">
    <source media="(max-width: 650px)" srcset="docs/readme/cover-mobile-light.jpg">
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/cover-dark.jpg">
    <img src="docs/readme/cover-light.jpg" alt="SignalDesk: a stock research desk that gives each stock a call after the close, beside its research page for TSLA with the plan, the stop and today’s session">
  </picture>
</h1>

**SignalDesk is a stock research desk that ranks candidate setups, writes a trade plan for each, and shows the checks behind every call.** The running desk is private and sits behind sign-in for a small group; this repository is its public source.

Market and public-disclosure data are easy to find and hard to turn into a decision. SignalDesk answers the practical questions for each stock: buy, wait, avoid or investigate; what trigger would make the setup actionable; where the stop, targets and invalidation line sit; whether the reward justifies the risk; and what event, liquidity or data-quality condition blocks the trade. Incomplete data is treated as a product state, not hidden behind optimistic copy.

> **Research software only.** SignalDesk does not connect to a brokerage, place trades, or guarantee data completeness. It is not financial advice.

| Stage | Runs on | Tested | License |
| --- | --- | --- | --- |
| Live, behind sign-in, refreshed 4:45 PM New York time on weekdays | Python 3.11+ standard library, Bash, one self-contained HTML page | Python unit tests, Playwright browser checks, a rendered WCAG contrast audit | MIT |

**[Run the page and the refresh](#quickstart)** · [Reference: testing, gateway, roster, deployment](docs/reference.md) · [Build note on forkthis](https://forkthis.ai/signaldesk/)

## What it can do

- **Read a call for each stock.** The ticker workspace has one command header with the action, trigger condition, invalidation, Now, Stop, T1, reward/risk and trigger distance. Ranking evidence is collapsed by default.
- **Work through five tabs per ticker.** **Trade Plan** (plain-English decision, entry rule, risk rule, targets, blockers and next confirmation), **Technicals** (chart, price structure, volume, levels and setup checks), **Smart Money** (corporate-insider, public-disclosure and SEC 13F context), **Data Tape** (catalysts, news, key levels and a clearly labeled sample intraday-tape surface) and **History** (tracked outcome buckets with explicit sample-size and completion disclosures).
- **Scan the home board.** Ranked day-trade, swing, Team Ideas and trap-warning lists. Coverage is 15 persistent Core stocks, five rotating On Deck discoveries, and independently protected Team Ideas.
- **Submit a Team Idea.** A ticker, a setup type and a short reason. It runs through the normal pipeline and quality gates; submission alone never creates a buy recommendation.
- **See how fresh the data is.** Data-health states distinguish current, stale, saved-fallback, partial pattern-history and failed-refresh conditions.
- **Review the roster, read-only.** The `Roster review` drawer shows evidence progress, candidate and incumbent comparison, rationale, and the projected Core roster when a swap warrants review. Swaps themselves need a named human approver at the command line.
- **Use it on a phone or a desk.** Mobile is decision-first: compact regime context, three initial candidates, and direct trigger, R/R and blocker rows. Desktop keeps the full ranked list and fully expanded workspace. Light and dark themes share the same information hierarchy.

## See it

<p align="center">
  <img src="docs/screenshots/stock.jpg" width="820" alt="The TSLA page: a running plan to hold above the stop and sell by Monday’s close, the checks behind the call, today’s session with the stop drawn, and who’s trading it among insiders, members of Congress and funds">
</p>

The only names on screen are public filers.

## Quickstart

### What you can run

Two parts run on your own machine with no accounts or keys:

- **The page.** Serve `web/` and open it (step 1 below). It renders from the feed embedded in `web/index.html`.
- **The daily refresh.** `./run_signal_desk_refresh.sh` (step 2) pulls public market and disclosure data and rebuilds the feed. Set `SEC_USER_AGENT` and `SMART_MONEY_USER_AGENT` to a User-Agent with your own contact address first; SEC asks for one.

The rest depends on private services and is published for reading, not for running as is: the gateway in `deploy/team-ideas/` (it expects a sign-in proxy in front), the member tools in `deploy/live-member-tools/` and the operator in `deploy/operator/` (they need an agent runtime, model accounts and a chat bridge), and the workflows in `.github/workflows/` (they publish to the owner's server and need its secrets).

Yahoo and OpenInsider are public pages, not contractual APIs. Respect their terms and keep request rates low.

### Requirements

- Python 3.11 or newer, and Bash
- Network access to the market and public-disclosure sources
- `git`, for the congressional-disclosure dataset cache

The scanner and gateway use the Python standard library; no runtime `pip install` is required. Playwright with Chromium and Node.js are needed only for the development checks in [docs/reference.md](docs/reference.md#testing).

### 1. Serve the checked-in page

On your machine, from the repository root:

```bash
python3 -m http.server 8771 --directory web
```

Open `http://127.0.0.1:8771/`. `web/index.html` contains an embedded feed fallback, so the page renders in a clean checkout before any refresh. Generated `web/signals.json` and `web/pattern_stats.json` take precedence when present.

### 2. Generate a fresh local feed

Same machine, with your own contact address in both User-Agents:

```bash
export SEC_USER_AGENT="SignalDesk/1.0 contact you@example.com"
export SMART_MONEY_USER_AGENT="SignalDesk/1.0 contact you@example.com"
./run_signal_desk_refresh.sh
```

The default is local-only. It compiles the pipeline, analyzes the Core stocks, ranks five On Deck discoveries and includes active Team Ideas, updates SEC 13F and insider/public-disclosure context, generates and validates `signals.json`, appends research snapshots and one roster observation, then refreshes outcome statistics and embeds the feed into `web/index.html`. It makes real network requests, may take several minutes, and never deploys.

### 3. Use an isolated Team Ideas store

```bash
cp team_ideas.example.json team_ideas.json
```

`team_ideas.json` is ignored by Git. Never replace the example with real submissions.

## How it’s built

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

- **`web/index.html`.** The canonical, self-contained UI. One deployable file keeps releases simple.
- **`universe_scan.py` and `generate_signals.py`.** The candidate scan and raw market context, then scoring, decisions, quality gates and the final feed.
- **`update_13f_context.py`, `update_smart_money_context.py`.** SEC institutional context, and insider and public-disclosure context.
- **`update_signal_outcomes.py`, `update_pattern_stats.py`.** Snapshot outcome evaluation and the aggregate history buckets.
- **`desk_roster.json`, `roster_review.py`, `roster_swap.py`.** Durable Core membership and On Deck capacity, a locked observation ledger with a read-only swap review, and a deterministic dry-run/apply swap executor.
- **`deploy/team-ideas/`.** The gateway (authentication, static server, refresh and Team Ideas API), the serialized refresh runner, and a non-secret environment schema.
- **`verify_*.py`, `check_contrast.py`, `audit_coverage.py`.** Deployment integrity, responsive interaction, rendered WCAG contrast, and a real/fallback/sample and variance audit.
- **`PRODUCT.md`, `CLAUDE.md`.** Product and design principles, and the engineering contract. Read both before changing UI structure or data semantics.

Where each surface's data comes from:

| Surface | Current source/state |
|---|---|
| Daily and intraday price/volume | Yahoo public chart endpoints |
| News and event-calendar inputs | Yahoo public search/quote-summary endpoints |
| Corporate-insider context | OpenInsider with links back to public filings when available |
| Public-official disclosures | `kadoa-org/congress-trading-monitor` public dataset |
| Institutional context | SEC Form 13F datasets and filing links |
| Team Ideas | Authenticated shared queue, analyzed by the normal pipeline |
| Outcome history | Versioned `observed_resistance_v2` snapshot/outcome ledger with completed and pending counts |
| Intraday time-and-sales tape | Sample layout data, visibly labeled `SAMPLE DATA` |

These upstream interfaces can be delayed, incomplete, rate-limited, or changed without notice. The scanner preserves fallback and error states instead of silently converting missing data into a positive signal. Generated feeds, user submissions, snapshots, caches, backups, review artifacts and credentials are excluded by `.gitignore`. The full file tree, the Team Ideas lifecycle and the `observed_resistance_v2` contract are in [docs/reference.md](docs/reference.md).

## One design decision

**Missing data is a state the page shows, never a reason to say buy.** SignalDesk can influence real-money decisions, so a failed source stays a visible fallback or error, a sample surface is labeled `SAMPLE DATA`, and an outcome percentage always travels with its completed-sample count. Green means cleared, amber conditional, red blocked, and blue is reserved for interaction. Team Ideas stay a review queue, never an endorsement lane.

## Make it yours

- **Coverage.** `desk_roster.json` is configuration, not generated output; refreshes never rewrite it. `seed_candidates.json` is the curated starter universe. `--limit N` on the refresh overrides the total Core + On Deck target for a diagnostic run.
- **Contact address.** `SEC_USER_AGENT` and `SMART_MONEY_USER_AGENT` must carry your own contact address.
- **Gateway.** Start from `deploy/team-ideas/portal.env.example`, store the populated file outside the repository with restricted permissions, and see the variable table in [docs/reference.md](docs/reference.md#gateway-configuration).
- **Member tools.** The audit in `deploy/live-member-tools/` reads the chat group it allows from `SIGNALDESK_WHATSAPP_GROUP_JID`; the repository ships only a placeholder.
- **Roster swaps.** `roster_swap.py` takes the exact proposal ID, promotion ticker, removal ticker and human approver, runs as a read-only dry run by default, and writes append-only audit events with `--apply`. The full command is in [docs/reference.md](docs/reference.md#deterministic-roster-swaps).

## Known limits

- Yahoo and third-party public endpoints are not contractual market-data APIs and can be delayed or unavailable.
- Public insider, congressional and 13F disclosures are delayed context, not intraday trade triggers.
- The Intraday Tape surface is sample data and is not a real time-and-sales feed.
- Outcome percentages are only meaningful with their displayed completed-sample count.
- The UI is a large single HTML file. That keeps deployment simple; any future modularization should keep the verified no-build fallback or an equally reliable release process.
- When you change it: never commit credentials, cookies, user-submitted Team Ideas, raw private research history, logs or backups; rotate any secret that appears in Git history rather than only deleting the file; and run a secret scan before every push.

## Credits and license

[MIT License](LICENSE). Public-official disclosures come from the [kadoa-org/congress-trading-monitor](https://github.com/kadoa-org/congress-trading-monitor) dataset; institutional context from SEC Form 13F data.

---

<p><img src="docs/readme/fork.svg" width="18" height="18" alt=""> <b>Part of <a href="https://forkthis.ai/">forkthis</a></b> · projects and proofs of concept · <a href="https://forkthis.ai/signaldesk/">SignalDesk’s build note</a></p>
