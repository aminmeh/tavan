"""Live (paper) execution of the simple variants V0-V5 with the backtest's own signals.

At each agent cycle the targets are computed from the stored daily closes (the same
``build_signals`` / ``target_weights`` as the backtest). The portfolio trades only when
the targets change (a switch at the last close), once per signal date, or when a fund's
holding disagrees with its target (on but not held / off but held).

Live-only guards (no NAV history, so they could not be backtested; labelled «بدون بک‌تست»):
the bubble veto on new buys (guards.py) and the bubble-vs-peers warning below.
"""
from __future__ import annotations

import math
import statistics
from typing import Any

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.decision import Decision
from fund_monitor.config import Config
from fund_monitor.data.storage import Storage
from fund_monitor.strategies.variants import (
    DESCRIPTIONS,
    build_signals,
    load_universe,
    target_weights,
)

APPLIED_KEY = "variant_applied_as_of"
PEER_GAP_POINTS = 10.0


def live_targets(config: Config, storage: Storage, cfg: AgentConfig) -> dict[str, Any]:
    u = load_universe(config, storage)
    if len(u.dates) < 2:
        return {"as_of": None, "targets": {}, "previous": {}, "switch": False, "error": "no data"}
    try:
        sig = build_signals(u, cfg.strategy_mode, v5_base=cfg.v5_base)
    except ValueError as exc:
        return {"as_of": u.dates[-1], "targets": {}, "previous": {}, "switch": False, "error": str(exc)}
    now = target_weights(sig, u.dates[-1])
    before = target_weights(sig, u.dates[-2])
    return {"as_of": u.dates[-1], "targets": now, "previous": before, "switch": now != before,
            "symbols": u.symbols, "error": None}


def variant_decisions(
    targets: dict[str, Any], positions: dict[str, dict[str, Any]], snapshots: dict[str, dict[str, Any]],
    equity: float, cfg: AgentConfig, applied_as_of: int | None,
) -> dict[str, Decision]:
    """One decision per fund: rebalance on a new switch, else fix on/off mismatches."""
    tgt: dict[str, float] = targets.get("targets") or {}
    rebalance_all = bool(targets.get("switch")) and targets.get("as_of") != applied_as_of
    label = f"{cfg.strategy_mode}: {DESCRIPTIONS[cfg.strategy_mode]}"
    out: dict[str, Decision] = {}
    for code, snap in snapshots.items():
        price = float(snap.get("price") or snap.get("close") or 0.0)
        qty = float((positions.get(code) or {}).get("quantity") or 0.0)
        w = tgt.get(code, 0.0)
        held, on = qty > 0, w > 0
        if price <= 0 or (not rebalance_all and held == on):
            out[code] = Decision(fund=snap.get("symbol") or code, action="HOLD", confidence=100.0,
                                 reasons=[f"{label} — {'روشن' if on else 'خاموش'}؛ بدون تغییر سیگنال"])
            continue
        diff_value = w * equity - qty * price
        if diff_value > 0:
            buy = math.floor(diff_value / price)
            action, q = ("BUY", buy) if buy > 0 else ("HOLD", 0)
        else:
            sell = qty if not on else min(qty, math.ceil(-diff_value / price))
            action, q = ("SELL", sell) if sell > 0 else ("HOLD", 0)
        why = ("سیگنال تغییر کرد؛ بازتنظیم به وزن برابر" if rebalance_all
               else ("سیگنال روشن است ولی موقعیتی نیست" if on else "سیگنال خاموش است ولی موقعیت باز است"))
        out[code] = Decision(fund=snap.get("symbol") or code, action=action, quantity=q or None,
                             order_type="MARKET", confidence=100.0, horizon="swing",
                             reasons=[f"{label} — {why}؛ وزن هدف {w * 100:.1f}٪"])
    return out


def peer_bubble_warnings(snapshots: dict[str, dict[str, Any]]) -> dict[str, str]:
    """A fund's raw bubble >= 10 points above the median bubble of the OTHER funds today."""
    bubbles = {c: float(s["bubble"]) * 100 for c, s in snapshots.items() if s.get("bubble") is not None}
    out: dict[str, str] = {}
    for code, b in bubbles.items():
        others = [v for c, v in bubbles.items() if c != code]
        if len(others) < 2:
            continue
        med = statistics.median(others)
        if b >= med + PEER_GAP_POINTS:
            out[code] = (f"هشدار حباب نسبت به همتایان: {b:+.1f}% در برابر میانه‌ی صندوق‌های دیگر "
                         f"{med:+.1f}% (≥ {PEER_GAP_POINTS:g} واحد بالاتر) — بدون بک‌تست")
    return out
