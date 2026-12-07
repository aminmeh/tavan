"""Text tables, a Markdown copy and a log-scale SVG equity chart for the variant backtest."""
from __future__ import annotations

import html
import math
from typing import Any

from fund_monitor.strategies.variants import DESCRIPTIONS

COLUMNS = ("return %", "CAGR %", "max DD %", "ret/DD", "worst month", "avg inv %",
           "switches", "trades", "fees (toman)", "in mkt %")


def _row(label: str, m: dict[str, Any]) -> list[str]:
    if m.get("error"):
        return [label, f"n/a: {m['error']}"]
    rd = m["ret_dd"]
    return [
        label, f"{m['return_pct']:.1f}", f"{m['cagr_pct']:.1f}", f"{m['max_dd_pct']:.1f}",
        "inf" if rd == math.inf else f"{rd:.2f}",
        f"{m['worst_month']} {m['worst_month_pct']:.1f}%", f"{m['avg_invested_pct']:.1f}",
        "-" if m.get("switches") is None else str(m["switches"]), str(m["trades"]),
        f"{m['fees_rial'] / 10:,.0f}", f"{m['time_in_market_pct']:.1f}",
    ]


def tables(res: dict[str, Any]) -> str:
    """Plain-text tables, one per window (main variants, then the band-robustness rows)."""
    from fund_monitor.dates import gregorian_int_to_jalali as j

    out: list[str] = []
    order = [v for v in ("V0", "V1", "V2", "V3", "V4", "V5", "V6") if v in res["results"]]
    robust = [v for v in res["results"] if "@" in v]
    widths = (10, 10, 9, 10, 8, 20, 11, 10, 8, 15, 10)
    head = ("variant",) + COLUMNS
    for w, (a, b) in res["windows"].items():
        out.append(f"== {w}: {j(a)} .. {j(b)} ==")
        out.append("".join(h.rjust(n) if i else h.ljust(n) for i, (h, n) in enumerate(zip(head, widths, strict=False))))
        for group in (order, robust):
            if group is robust and robust:
                out.append("  robustness only (never used to choose):")
            for v in group:
                cells = _row(v, res["results"][v][w])
                if len(cells) == 2:
                    out.append(cells[0].ljust(widths[0]) + cells[1])
                else:
                    out.append("".join(c.rjust(n) if i else c.ljust(n)
                                       for i, (c, n) in enumerate(zip(cells, widths, strict=False))))
        out.append("")
    return "\n".join(out)


def markdown(res: dict[str, Any]) -> str:
    from fund_monitor.dates import gregorian_int_to_jalali as j

    lines = ["# Strategy variants", ""]
    for v, d in DESCRIPTIONS.items():
        extra = f" (base: {res['v5_base']})" if v == "V5" else ""
        lines.append(f"- **{v}** {d}{extra}")
    lines += ["", f"**Chosen default: {res['chosen']}** — {res['reason']}", ""]
    for w, (a, b) in res["windows"].items():
        lines += [f"## {w}: {j(a)} .. {j(b)}", "",
                  "| variant | " + " | ".join(COLUMNS) + " |", "|" + "---|" * (len(COLUMNS) + 1)]
        for v, ws in res["results"].items():
            cells = _row(v, ws[w])
            if len(cells) == 2:
                cells = cells + [""] * (len(COLUMNS) - 1)
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
    return "\n".join(lines)


def svg_chart(res: dict[str, Any], variants: list[str], window: str = "full",
              width: int = 960, height: int = 520) -> str:
    """Equity curves (log scale), growth of 1, one line per variant; dependency-free SVG."""
    from fund_monitor.dates import gregorian_int_to_jalali as j

    series = {}
    for v in variants:
        m = res["results"].get(v, {}).get(window) or {}
        if m.get("error") or "curve" not in m:
            continue
        cur = m["curve"]
        base = float(cur["equity"].iloc[0]) or 1.0
        series[v] = [(int(d), float(e) / base) for d, e in zip(cur["date"], cur["equity"], strict=False) if e > 0]
    if not series:
        return "<svg xmlns='http://www.w3.org/2000/svg'/>"
    dates = sorted({d for s in series.values() for d, _ in s})
    pos = {d: i for i, d in enumerate(dates)}
    vals = [v for s in series.values() for _, v in s]
    lo, hi = math.log10(min(vals)), math.log10(max(vals))
    if hi - lo < 1e-9:
        hi = lo + 1
    ml, mr, mt, mb = 70, 20, 40, 50
    pw, ph = width - ml - mr, height - mt - mb

    def x(d: int) -> float:
        return ml + pw * pos[d] / max(1, len(dates) - 1)

    def y(v: float) -> float:
        return mt + ph * (1 - (math.log10(v) - lo) / (hi - lo))

    colors = ["#2563eb", "#dc2626", "#059669", "#d97706", "#7c3aed"]
    parts = [f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {width} {height}' "
             f"font-family='sans-serif' font-size='12'>",
             f"<rect width='{width}' height='{height}' fill='white'/>",
             f"<text x='{ml}' y='22' font-size='14' font-weight='bold'>Equity, log scale (growth of 1) — "
             f"{window}: {j(dates[0])} .. {j(dates[-1])}</text>"]
    # Horizontal grid at 1-2-5 steps.
    for exp in range(math.floor(lo) - 1, math.ceil(hi) + 1):
        for k in (1, 2, 5):
            v = k * 10 ** exp
            if lo <= math.log10(v) <= hi:
                yy = y(v)
                parts.append(f"<line x1='{ml}' x2='{ml + pw}' y1='{yy:.1f}' y2='{yy:.1f}' stroke='#e5e7eb'/>")
                parts.append(f"<text x='{ml - 6}' y='{yy + 4:.1f}' text-anchor='end' fill='#374151'>{v:g}×</text>")
    # Vertical grid at each Jalali new year.
    seen = set()
    for d in dates:
        yr = j(d)[:4]
        if yr not in seen:
            seen.add(yr)
            xx = x(d)
            parts.append(f"<line x1='{xx:.1f}' x2='{xx:.1f}' y1='{mt}' y2='{mt + ph}' stroke='#f3f4f6'/>")
            parts.append(f"<text x='{xx:.1f}' y='{mt + ph + 18}' text-anchor='middle' fill='#374151'>{yr}</text>")
    parts.append(f"<rect x='{ml}' y='{mt}' width='{pw}' height='{ph}' fill='none' stroke='#9ca3af'/>")
    for i, (v, pts) in enumerate(series.items()):
        c = colors[i % len(colors)]
        path = " ".join(f"{'M' if k == 0 else 'L'}{x(d):.1f},{y(val):.1f}" for k, (d, val) in enumerate(pts))
        parts.append(f"<path d='{path}' fill='none' stroke='{c}' stroke-width='1.6'/>")
        ly = mt + 16 + 18 * i
        parts.append(f"<line x1='{ml + 12}' x2='{ml + 36}' y1='{ly}' y2='{ly}' stroke='{c}' stroke-width='3'/>")
        final = pts[-1][1]
        label = html.escape(f"{v}: {DESCRIPTIONS.get(v, v)} — {final:.2f}×")
        parts.append(f"<text x='{ml + 42}' y='{ly + 4}'>{label}</text>")
    parts.append("</svg>")
    return "\n".join(parts)
