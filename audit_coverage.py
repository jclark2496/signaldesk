#!/usr/bin/env python3
"""Field-coverage audit: which panels are backed by real feed data?

For every ticker and every tab, classify each panel as
  real      - rendering data from the feed
  partial   - rendering some fields, falling back on others
  fallback  - rendering only a "not loaded / not matched" placeholder
  sample    - inside an .isSample block, i.e. fabricated for layout

A design review that does not know this will praise panels that are empty.

Usage: python3 audit_coverage.py [--json]
Requires: python3 -m http.server 8771 --directory web
"""
import asyncio, json, sys
from collections import defaultdict
from playwright.async_api import async_playwright

URL = "http://127.0.0.1:8771/index.html?v=coverage"
TABS = ["decision", "chart", "smart", "tape", "history"]

# Strings the renderers emit when the feed has nothing to say.
FALLBACKS = [
    "not loaded", "not matched", "not checked", "not classified", "not computed",
    "not defined", "not connected", "no headlines", "no catalyst", "no sector read",
    "no corporate insider", "no public disclosures", "no team notes", "needs data",
    "pending", "no strong positives", "no major blocker", "setup pending",
    "not decisive", "no volume blocker", "no separate news",
]

PROBE = """(tabs) => {
  const txt = el => (el ? el.innerText.trim() : "");
  const FB = %s;
  const isFallback = s => { const l = s.toLowerCase(); return !s || s === "-" || FB.some(f => l.includes(f)); };
  const rate = els => {
    const vals = els.map(txt);
    const filled = vals.filter(v => v && !isFallback(v)).length;
    return { total: vals.length, filled };
  };
  // Hidden tabs stay in the DOM, so every probe must be scoped to the active
  // panel or it reads elements belonging to a different tab.
  const root = () => document.querySelector(".tabPanel.active");
  const q  = s => root() && root().querySelector(s);
  const qa = s => root() ? [...root().querySelectorAll(s)] : [];
  const out = {};

  // --- persistent rail (visible on every tab) ---
  out.rail_trade_map = document.querySelector(".vmap") ? { total: 1, filled: 1 } : { total: 1, filled: 0 };
  out.rail_trade_plan = rate([...document.querySelectorAll(".planBlock section p")]);

  const panel = () => q(".tabPanel.active");

  const per = {
    decision: () => ({
      score_breakdown: rate(qa(".cardGrid.metrics7 .metricCard b")),
      decision_callout: rate([q(".callout h2"), q(".callout p")]),
      trade_rules: rate(qa(".decisionRuleList .entryRule b, .decisionRuleList .confirmRule b,"
                          + ".decisionRuleList .avoidRule b, .decisionRuleList .invalidRule b,"
                          + ".decisionRuleList .manageRule b")),
      blockers: rate(qa(".sdCard .reasonList li")).total
                  ? rate(qa(".sdCard .reasonList li"))
                  : { total: 1, filled: 0 },
      manage_and_exit: rate(qa(".plainRules b")),
    }),
    chart: () => ({
      chart_verdict: rate([q(".callout h2"), q(".callout p")]),
      level_cards: rate(qa(".cardGrid.levels7 .metricCard b")),
      setup_checklist: (() => {
        const marks = qa(".techList .techMark");
        return { total: marks.length,
                 filled: marks.filter(m => m.classList.contains("pass")
                                        || m.classList.contains("fail")).length };
      })(),
      chart_instrument: (() => {
        const meta = txt(q(".chartMeta"));
        const bars = (meta.match(/(\\d+)\\s*bars/) || [0, 0])[1];
        return { total: 1, filled: Number(bars) > 0 ? 1 : 0, bars: Number(bars) };
      })(),
    }),
    smart: () => ({
      smart_verdict: rate([q(".callout h2"), q(".callout p")]),
      buy_sell_balance: q(".callout .tintBox b") ? { total: 1, filled: 1 } : { total: 1, filled: 0 },
      insiders: (() => { const r = qa(".corporateInsiders .dataTable tbody tr");
                         return { total: 1, filled: r.length ? 1 : 0, rows: r.length }; })(),
      political: (() => { const r = qa(".politicalDisclosures .discRow");
                          return { total: 1, filled: r.length ? 1 : 0, rows: r.length }; })(),
      whales_13f: (() => { const panel=q(".institutional13f"), r=qa(".institutional13f .dataTable tbody tr"), status=panel?.dataset.sourceStatus||"";
                           return {total:1,filled:panel&&status!=="source_unavailable"?1:0,rows:r.length,status}; })(),
    }),
    tape: () => ({
      catalyst_events: (() => { const r = qa(".timeline li");
                                return { total: 1, filled: r.length ? 1 : 0, rows: r.length }; })(),
      news_feed: (() => { const r = qa(".newsFeed article");
                          const filled = r.filter(a => {
                            const source = txt(a.querySelector(".newsPublisher"));
                            const time = txt(a.querySelector(".newsTime"));
                            return source && source !== "Source unavailable" && time && time !== "Time unavailable";
                          }).length;
                          return { total: r.length || 1, filled, rows: r.length, metadata_rows: filled }; })(),
      intraday_tape: { total: 1, filled: 0, sample: true },
      levels_volatility: rate(qa(".tapeLevels .metricCard b")),
    }),
    history: () => ({
      history_status: rate([q(".callout h2"), q(".callout p")]),
      tracked_buckets: rate(qa(".metricCard b")),
    }),
  };

  for (const t of tabs) {
    document.querySelector(`.tickerTab[data-tab="${t}"]`).click();
    out[t] = per[t]();
  }
  return out;
}""" % json.dumps(FALLBACKS)


def classify(m):
    if m.get("sample"):
        return "sample"
    total, filled = m.get("total", 0), m.get("filled", 0)
    if total == 0:
        return "absent"
    if filled == 0:
        return "fallback"
    if filled < total:
        return "partial"
    return "real"


async def main():
    agg = defaultdict(lambda: defaultdict(int))
    detail = {}
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        p = await b.new_page(viewport={"width": 1440, "height": 1000})
        await p.goto(URL)
        await p.wait_for_timeout(600)
        tickers = await p.evaluate("Object.keys(data)")
        for t in tickers:
            await p.goto(f"{URL}#{t}")
            await p.wait_for_timeout(280)
            res = await p.evaluate(PROBE, TABS)
            flat = {}
            for section, panels in res.items():
                if not isinstance(panels, dict):
                    continue
                if "total" in panels:                    # rail entries
                    flat[section] = panels
                    continue
                for name, m in panels.items():
                    flat[f"{section}.{name}"] = m
            detail[t] = flat
            for name, m in flat.items():
                agg[name][classify(m)] += 1
        await b.close()

    if "--json" in sys.argv:
        print(json.dumps({"detail": detail, "summary": {k: dict(v) for k, v in agg.items()}}, indent=1))
        return 0

    n = len(detail)
    print(f"Field coverage across {n} tickers x 5 tabs\n")
    print(f"{'panel':34s} {'real':>5s} {'partial':>8s} {'fallback':>9s} {'sample':>7s}   verdict")
    print("-" * 92)
    worst = []
    for name, counts in agg.items():
        r, pa, fb, sa = (counts.get(k, 0) for k in ("real", "partial", "fallback", "sample"))
        if sa == n:
            verdict = "SAMPLE - no feed behind it"
        elif fb == n:
            verdict = "EMPTY for every ticker"
        elif fb:
            verdict = f"falls back on {fb}/{n} tickers"
        elif pa == n:
            verdict = "always partial"
        elif pa:
            verdict = f"partial on {pa}/{n}"
        else:
            verdict = "real everywhere"
        if sa or fb or pa:
            worst.append((sa * 100 + fb * 10 + pa, name, verdict))
        print(f"{name:34s} {r:5d} {pa:8d} {fb:9d} {sa:7d}   {verdict}")

    print("\nNeeds attention, worst first:")
    for _, name, verdict in sorted(worst, reverse=True):
        print(f"  {name:32s} {verdict}")
    return 0


# ---------------------------------------------------------------------------
# A panel can render a real value and still say nothing. If a field shows the
# identical text for all 18 tickers it cannot inform a decision - it is
# decoration occupying decision space. This is the check that matters.
# ---------------------------------------------------------------------------
VARIANCE_PROBE = """(tabs) => {
  const root = () => document.querySelector(".tabPanel.active");
  const grab = sel => root() ? [...root().querySelectorAll(sel)].map(e => e.innerText.trim()) : [];
  const out = {};
  out["rail.plan"] = [...document.querySelectorAll(".planBlock section p")].map(e => e.innerText.trim());
  const per = {
    decision: () => ({
      "decision.scores":        grab(".cardGrid.metrics7 .metricCard b"),
      "decision.headline":      grab(".callout h2"),
      "decision.sub":           grab(".callout p"),
      "decision.rules":         grab(".decisionRuleList b"),
      "decision.blockers":      grab(".sdCard .reasonList li"),
    }),
    chart: () => ({
      "chart.verdict":          grab(".callout h2"),
      "chart.levels":           grab(".cardGrid.levels7 .metricCard b"),
      "chart.tally":            grab(".callout .tally"),
      "chart.checklist_notes":  grab(".techList span"),
    }),
    smart: () => ({
      "smart.verdict":          grab(".callout h2"),
      "smart.read":             grab(".callout p"),
      "smart.balance":          grab(".callout .tintBox b"),
    }),
    tape: () => ({
      "tape.timeline":          grab(".timeline b"),
      "tape.timeline_body":     grab(".timeline p"),
      "tape.levels":            grab(".tapeLevels .metricCard b"),
    }),
    history: () => ({
      "history.status":         grab(".callout h2"),
      "history.buckets":        grab(".metricCard b"),
      "history.bucket_counts":  grab(".metricCard .note2"),
    }),
  };
  for (const t of tabs) {
    document.querySelector(`.tickerTab[data-tab="${t}"]`).click();
    Object.assign(out, per[t]());
  }
  return out;
}"""


async def variance():
    seen = defaultdict(list)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        p = await b.new_page(viewport={"width": 1440, "height": 1000})
        await p.goto(URL); await p.wait_for_timeout(600)
        tickers = await p.evaluate("Object.keys(data)")
        for t in tickers:
            await p.goto(f"{URL}#{t}"); await p.wait_for_timeout(260)
            for field, vals in (await p.evaluate(VARIANCE_PROBE, TABS)).items():
                seen[field].append(" | ".join(vals))
        await b.close()

    n = len(tickers)
    print(f"\n\nHow much does each field actually vary across {n} tickers?\n")
    print(f"{'field':28s} {'distinct':>9s}   reading")
    print("-" * 92)
    dead = []
    for field, vals in seen.items():
        d = len(set(vals))
        if d == 1:
            reading = "IDENTICAL for every ticker - tells you nothing"
            dead.append((field, sorted(set(vals))[0][:150]))
        elif d <= 3:
            reading = f"only {d} states across {n} tickers - weak discriminator"
        else:
            reading = "varies"
        print(f"{field:28s} {d:9d}   {reading}")

    if dead:
        print("\nFields that say the same thing for every single ticker:")
        for f, v in dead:
            print(f"  {f}\n      \"{v}\"")
    return 0


if "--variance" in sys.argv:
    sys.exit(asyncio.run(variance()))
sys.exit(asyncio.run(main()))
