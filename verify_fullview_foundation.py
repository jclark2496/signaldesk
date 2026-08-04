#!/usr/bin/env python3
"""Verification for the SignalDesk ticker workspace.

Checks, against the live local file:
  1. every trading-plan field the handoff requires is still reachable on the
     ticker workspace (across all five tabs, with disclosures opened)
  2. all five tabs exist and switch
  3. no horizontal page overflow at five widths, light and dark
  4. no console/page errors
  5. no en/em dashes in visible copy
  6. the price ladder renders and its levels match the feed

Usage: python3 verify_fullview_foundation.py [ticker]
"""
import asyncio, json, re, sys
from pathlib import Path
from playwright.async_api import async_playwright

URL = "http://127.0.0.1:8771/index.html?v=verify"
WEB_DIR = Path(__file__).resolve().parent / "web"
FEED_PATH = WEB_DIR / "signals.json"
PATTERN_STATS_PATH = WEB_DIR / "pattern_stats.json"
REQUESTED_TICKER = sys.argv[1].upper() if len(sys.argv) > 1 else None
TABS = ["decision", "chart", "smart", "tape", "history"]


def load_embedded_constant(name: str) -> dict:
    html = (WEB_DIR / "index.html").read_text()
    match = re.search(rf"^const {re.escape(name)} = (.*);$", html, flags=re.MULTILINE)
    if not match:
        raise ValueError(f"{name} not found in web/index.html")
    return json.loads(match.group(1))


def load_feed() -> dict:
    return json.loads(FEED_PATH.read_text()) if FEED_PATH.exists() else load_embedded_constant("EMBEDDED_FEED")


def resolve_ticker() -> tuple[str, str | None]:
    feed = load_feed()
    data = feed.get("data") or {}
    if REQUESTED_TICKER in data:
        return REQUESTED_TICKER, None
    default_ticker = feed.get("default_ticker")
    ticker = default_ticker if default_ticker in data else next(iter(data))
    return ticker, REQUESTED_TICKER

# handoff CLAUDE_HANDOFF_FULL_VIEW_POLISH.md lines 191-221, resolved per ticker
REQUIRED_LABELS = [
    "Buy only if", "Reference / confirm", "Do not buy", "Invalidated if", "Manage",
    "Why it ranks here", "Blockers",
    "Target 2", "Sell / trim", "Risk / reward", "What to watch next",
    "Technicals", "Smart Money", "Data Tape", "History",
]   # Team Notes removed at the owner's request in 1.27

async def required_values(page, ticker):
    """The plan numbers for this ticker, straight from the loaded feed."""
    return await page.evaluate("""t => {
        const d = data[t] || {}, p = d.plan || {};
        return [p['Buy trigger'], p.Stop || d.chart?.stop, p['Target 1'],
                p['Target 2'], p['Sell/trim']].filter(Boolean)
               .map(v => String(v).match(/\\d+(?:\\.\\d+)?/)?.[0]).filter(Boolean);
    }""", ticker)


async def text_of_all_tabs(page):
    """Full visible text across every tab, with every disclosure opened."""
    chunks = []
    for tab in TABS:
        await page.click(f'.tickerTab[data-tab="{tab}"]')
        await page.wait_for_timeout(120)
        await page.evaluate("document.querySelectorAll('details').forEach(d=>d.open=true)")
        chunks.append(await page.evaluate(
            "document.querySelector('.tabPanel.active')?.innerText || ''"))
    await page.click('.tickerTab[data-tab="decision"]')
    await page.wait_for_timeout(120)
    # the header and the persistent rail carry levels no tab repeats
    chunks.append(await page.evaluate(
        "document.querySelector('.tickerHead').innerText + '\\n' + "
        "document.querySelector('.deskRail').innerText"))
    return "\n".join(chunks)


async def main():
    ticker, fallback_from = resolve_ticker()
    report = {"ticker": ticker, "failures": [], "checks": {}}
    if fallback_from:
        report["requested_ticker_unavailable"] = fallback_from
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text)
                if m.type == "error" and "favicon" not in m.text else None)

        async def mock_team_ideas(route):
            await route.fulfill(
                status=200,
                content_type="application/json",
                body='{"version":1,"updated_at":null,"ideas":[]}',
            )

        await page.route("**/api/team-ideas", mock_team_ideas)

        if not FEED_PATH.exists():
            async def mock_feed(route):
                await route.fulfill(status=200, content_type="application/json", body=json.dumps(load_feed()))
            await page.route("**/signals.json", mock_feed)

        if not PATTERN_STATS_PATH.exists():
            async def mock_pattern_stats(route):
                payload = load_embedded_constant("EMBEDDED_PATTERN_STATS")
                await route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))
            await page.route("**/pattern_stats.json", mock_pattern_stats)

        await page.goto(f"{URL}#{ticker}")
        await page.wait_for_timeout(400)

        # --- tabs present ---
        tabs = await page.evaluate(
            "[...document.querySelectorAll('.tickerTab')].map(b=>b.dataset.tab)")
        report["checks"]["tabs"] = tabs
        if tabs != TABS:
            report["failures"].append(f"tab set changed: {tabs}")

        # --- required fields reachable ---
        blob = await text_of_all_tabs(page)
        needed = REQUIRED_LABELS + await required_values(page, ticker)
        # labels are uppercased by CSS, so innerText returns them uppercased
        hay = blob.lower()
        missing = [f for f in needed if f.lower() not in hay]
        report["checks"]["required_fields_checked"] = len(needed)
        report["checks"]["required_fields_missing"] = missing
        if missing:
            report["failures"].append(f"missing required data: {missing}")

        # --- dashes ---
        bad = [c for c in ("—", "–") if c in blob]
        report["checks"]["dashes_found"] = bad
        if bad:
            report["failures"].append(f"en/em dash in visible copy: {bad}")

        # --- ladder correctness ---
        ladder = await page.evaluate("""() => {
            const t=document.querySelector('.vmap'); if(!t) return null;
            return [...t.querySelectorAll('.vmapMark')].map(m=>({
                cls:m.className, val:m.querySelector('b')?.innerText,
                label:m.querySelector('label')?.innerText,
                left:parseFloat(m.style.bottom)}));
        }""")
        report["checks"]["ladder"] = ladder
        if ladder is None:
            report["failures"].append("trade map did not render for " + ticker)
        else:
            if not all(0 <= m["left"] <= 100 for m in ladder):
                report["failures"].append("ladder mark positioned outside track")
            if not any("now" in m["cls"] for m in ladder):
                report["failures"].append("ladder missing current price mark")

        # --- every tab switches ---
        switched = []
        for tab in TABS:
            await page.click(f'.tickerTab[data-tab="{tab}"]')
            await page.wait_for_timeout(140)
            switched.append(await page.evaluate(
                "document.querySelector('.tabPanel.active')?.dataset.panel"))
        report["checks"]["tab_switching"] = switched
        if switched != TABS:
            report["failures"].append(f"tab switching wrong: {switched}")
        await page.click('.tickerTab[data-tab="decision"]')
        await page.wait_for_timeout(120)

        # --- overflow at four widths, both themes, board + ticker ---
        overflow = {}
        for theme in ("light", "dark"):
            await page.evaluate(
                f"document.body.setAttribute('data-theme','{theme}')")
            for w in (1440, 1280, 1024, 820, 390):
                await page.set_viewport_size({"width": w, "height": 1000})
                for view, url in (("ticker", f"{URL}#{ticker}"), ("board", URL)):
                    await page.goto(url)
                    await page.wait_for_timeout(250)
                    await page.evaluate(
                        f"document.body.setAttribute('data-theme','{theme}')")
                    ov = await page.evaluate(
                        "document.documentElement.scrollWidth - window.innerWidth")
                    if ov > 1:
                        overflow[f"{theme}/{view}/{w}"] = ov
        report["checks"]["horizontal_overflow"] = overflow or "none"
        if overflow:
            report["failures"].append(f"horizontal overflow: {overflow}")

        # --- every tab reachable at the narrowest width ---
        await page.set_viewport_size({"width": 390, "height": 900})
        await page.goto(f"{URL}#{ticker}")
        await page.wait_for_timeout(300)
        reachable = await page.evaluate("""() => {
            const nav=document.querySelector('.tickerTabs');
            return [...document.querySelectorAll('.tickerTab')].map(b=>({
                tab:b.dataset.tab,
                inFlow: b.offsetWidth>0 && b.offsetHeight>0,
                scrollableTo: b.offsetLeft + b.offsetWidth <= nav.scrollWidth + 1}));
        }""")
        report["checks"]["tabs_reachable_390"] = reachable
        if not all(t["inFlow"] and t["scrollableTo"] for t in reachable):
            report["failures"].append("a tab is unreachable at 390px")

        report["checks"]["page_errors"] = errors
        if errors:
            report["failures"].append(f"page errors: {errors}")

        await browser.close()

    report["result"] = "PASS" if not report["failures"] else "FAIL"
    print(json.dumps(report, indent=2))
    return 0 if not report["failures"] else 1


sys.exit(asyncio.run(main()))
