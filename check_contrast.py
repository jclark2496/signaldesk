#!/usr/bin/env python3
"""Sample every rendered text node in SignalDesk and check it against WCAG AA.

Composites translucent backgrounds (the sticky header uses color-mix) down to
an opaque colour before measuring, and ignores backgrounds painted by boxes
shorter than the text sitting on them (the ladder rail is 2px tall).

Usage: python3 check_contrast.py
Requires the local server: python3 -m http.server 8771 --directory web
"""
import asyncio, sys
from playwright.async_api import async_playwright

URL = "http://127.0.0.1:8771/index.html?v=contrast"

# Walk ancestors, collect every painted background as premultiplied rgba,
# skipping any box that is shorter than the text it would sit behind, then
# composite front-to-back over the page background.
JS = """() => {
  const parse = c => {
    const m = c.match(/[\\d.]+/g);
    if (!m) return null;
    if (c.startsWith('color(')) {   // color(srgb r g b / a) - components are 0..1,
      return {r: m[0]*255, g: m[1]*255, b: m[2]*255,   // and 'srgb' contributes no digits
              a: m[3] === undefined ? 1 : +m[3]};
    }
    return {r: +m[0], g: +m[1], b: +m[2], a: m[3] === undefined ? 1 : +m[3]};
  };
  const over = (fg, bg) => ({
    r: fg.r * fg.a + bg.r * (1 - fg.a),
    g: fg.g * fg.a + bg.g * (1 - fg.a),
    b: fg.b * fg.a + bg.b * (1 - fg.a), a: 1});

  const out = [];
  document.querySelectorAll('body *').forEach(el => {
    if (!el.offsetParent && el.tagName !== 'BODY') return;
    const text = [...el.childNodes]
      .filter(n => n.nodeType === 3 && n.textContent.trim())
      .map(n => n.textContent.trim()).join(' ');
    if (!text) return;
    const s = getComputedStyle(el);
    const box = el.getBoundingClientRect();

    const layers = [];
    for (let n = el; n && n !== document.documentElement; n = n.parentElement) {
      const c = parse(getComputedStyle(n).backgroundColor);
      if (!c || c.a === 0) continue;
      // a background shorter than the text is not actually behind the glyphs
      if (n !== el && n.getBoundingClientRect().height < box.height * 0.6) continue;
      layers.push(c);
      if (c.a === 1) break;
    }
    layers.push(parse(getComputedStyle(document.body).backgroundColor) || {r:255,g:255,b:255,a:1});
    let bg = layers[layers.length - 1];
    for (let i = layers.length - 2; i >= 0; i--) bg = over(layers[i], bg);

    out.push({sel: (el.className && typeof el.className === 'string' ? el.className : el.tagName),
              txt: text.slice(0, 40), color: s.color, bg: [bg.r, bg.g, bg.b],
              size: parseFloat(s.fontSize), weight: parseInt(s.fontWeight)});
  });
  return out;
}"""


def lum(rgb):
    def f(c):
        c = c / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * f(rgb[0]) + 0.7152 * f(rgb[1]) + 0.0722 * f(rgb[2])


def ratio(a, b):
    l1, l2 = lum(a), lum(b)
    if l1 < l2:
        l1, l2 = l2, l1
    return (l1 + 0.05) / (l2 + 0.05)


def rgb(css):
    import re
    m = re.findall(r'[\d.]+', css)
    if css.startswith('color('):   # color(srgb r g b [/ a]) - 'srgb' has no digits
        return [float(m[0]) * 255, float(m[1]) * 255, float(m[2]) * 255]
    return [float(m[0]), float(m[1]), float(m[2])]


async def main():
    failures, total, smallest = [], 0, 99
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        p = await b.new_page(viewport={"width": 1440, "height": 1000})
        for view, label in (("", "board"), ("#AMZN", "ticker")):
            for tab in (None, "chart", "smart", "tape", "history"):
                if view == "" and tab:
                    continue
                for theme in ("light", "dark"):
                    await p.goto(URL + view)
                    await p.wait_for_timeout(350)
                    # the app persists theme, so set it rather than toggling it
                    await p.evaluate(
                        "t => document.body.setAttribute('data-theme', t)", theme)
                    await p.wait_for_timeout(120)
                    if tab:
                        await p.click(f'.tickerTab[data-tab="{tab}"]')
                        await p.wait_for_timeout(250)
                    for r in await p.evaluate(JS):
                        total += 1
                        smallest = min(smallest, r["size"])
                        cr = ratio(rgb(r["color"]), r["bg"])
                        large = r["size"] >= 18 or (r["weight"] >= 700 and r["size"] >= 14)
                        if cr < (3.0 if large else 4.5):
                            failures.append((theme, label, tab or "decision",
                                             round(cr, 2), r["sel"][:30], r["txt"][:34], r["size"]))
        await b.close()

    print(f"sampled {total} rendered text nodes across board + all five ticker tabs, light and dark")
    print(f"smallest rendered font size: {smallest}px")
    print(f"below WCAG AA: {len(failures)}")
    for f in failures:
        print("   ", f)
    return 1 if failures else 0


sys.exit(asyncio.run(main()))
