"""Single source of truth for Iranian market rules (TSE / leveraged funds).

Every other module (live analysis, agent guard, paper broker, simulation, AI
prompts) must use this module instead of hard-coding these numbers.

Values marked NOT VERIFIED are configurable defaults to reconcile with the
user's broker / TSETMC; the UI must present them as defaults, not facts.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class MarketRules:
    # Leveraged-fund daily band. Prefer the live static threshold when available.
    leveraged_limit_pct: float = 6.0
    # The band changed over time: (first Gregorian day it applies, band %).
    # ±3 % until 1404-04-16, ±4 % from 1404-04-17 (2025-07-08), ±6 % from 1405-08-16 (2026-11-07).
    band_schedule: tuple[tuple[int, float], ...] = ((0, 3.0), (20250708, 4.0), (20261107, 6.0))
    pre_open: str = "08:45"
    open: str = "09:00"
    close: str = "12:30"
    # Equity ETF fees (verify with the user's broker).
    fee_buy: float = 0.00232
    fee_sell: float = 0.002375
    sell_tax: float = 0.0  # ETF units are tax-exempt
    sale_proceeds_same_day: bool = True  # NOT VERIFIED
    # (min_price, tick) tiers; NOT VERIFIED.
    tick_size_tiers: tuple[tuple[float, float], ...] = ((0.0, 1.0),)
    max_fill_pct_of_day_volume: float = 5.0  # paper liquidity cap when book is empty
    max_order_value_pct: float = 15.0
    max_daily_loss_pct: float = 5.0
    cooldown_cycles: int = 3


def tick_for(price: float, rules: MarketRules) -> float:
    tick = 1.0
    for min_price, t in rules.tick_size_tiers:
        if price >= min_price:
            tick = t
    return tick


def round_to_tick(price: float, rules: MarketRules, side: str) -> float:
    """Round a limit price to the tick. BUY rounds down, SELL rounds up."""
    tick = tick_for(price, rules)
    if tick <= 0:
        return float(price)
    if side == "BUY":
        return math.floor(price / tick) * tick
    return math.ceil(price / tick) * tick


def limit_pct_on(date: int | None, rules: MarketRules) -> float:
    """Band % in force on Gregorian day ``date`` (None: today's band)."""
    if date is None or not rules.band_schedule:
        return rules.leveraged_limit_pct
    pct = rules.band_schedule[0][1]
    for start, value in rules.band_schedule:
        if int(date) >= int(start):
            pct = value
    return pct


def band(
    prev_close: float,
    rules: MarketRules,
    live_max: float | None = None,
    live_min: float | None = None,
    *,
    date: int | None = None,
) -> tuple[float, float]:
    """Return (min_allowed, max_allowed) for a session.

    The live static threshold wins if present; otherwise prev_close x (1 +- band %),
    with the band % in force on ``date`` (current band when ``date`` is None).
    """
    if live_max and live_min:
        return float(live_min), float(live_max)
    if not prev_close or prev_close <= 0:
        return 0.0, 0.0
    pct = limit_pct_on(date, rules) / 100.0
    hi = round_to_tick(prev_close * (1 + pct), rules, "BUY")
    lo = round_to_tick(prev_close * (1 - pct), rules, "SELL")
    return lo, hi


def in_band(price: float, lo: float, hi: float) -> bool:
    return lo - 1e-9 <= price <= hi + 1e-9


def valid_change_pct(last: float, prev_close: float, rules: MarketRules) -> float | None:
    """Change % from the previous close; None when impossible (data error)."""
    if not prev_close or prev_close <= 0 or not last:
        return None
    change = (last / prev_close - 1.0) * 100.0
    if abs(change) > rules.leveraged_limit_pct + 0.1:
        return None
    return change


def load_market_rules(config: Any = None) -> MarketRules:  # noqa: ANN001
    """Build MarketRules from ``config.market`` (dict) with safe fallbacks."""
    data = getattr(config, "market", None) or {}
    if not isinstance(data, dict):
        return MarketRules()
    fields = {f for f in MarketRules.__dataclass_fields__}
    kwargs = {k: v for k, v in data.items() if k in fields}
    if "tick_size_tiers" in kwargs and isinstance(kwargs["tick_size_tiers"], list):
        kwargs["tick_size_tiers"] = tuple(tuple(x) for x in kwargs["tick_size_tiers"])
    try:
        return MarketRules(**kwargs)
    except (TypeError, ValueError):
        return MarketRules()
