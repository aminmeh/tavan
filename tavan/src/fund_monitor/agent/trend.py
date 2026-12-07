"""Trend features shared by the live agent and the simulation (one definition).

Rules they feed (agent/decision.py, agent/guards.py):
  * trend regime ("eligible")  : close > EMA50 and ADX > 25
  * no_trend (buy filter token): close <= EMA50 or ADX < 20
  * trend break (exit)         : close < EMA20 on 2 consecutive days, or close < EMA50
  * trailing stop              : max(entry, highest close since entry) - 3 x ATR14, never lowered
All values come from the stored daily closes (no-trade days already dropped).
"""
from __future__ import annotations

from typing import Any

import pandas as pd

from fund_monitor.analysis import indicators as ind

TREND_ADX = 25.0
NO_TREND_ADX = 20.0


def _col(df: pd.DataFrame, name: str) -> pd.Series:
    return df[f"adj_{name}"] if f"adj_{name}" in df.columns else df[name]


def trend_features(df: pd.DataFrame) -> dict[str, Any]:
    """Latest-day trend features from a daily frame (empty dict if too short)."""
    if df is None or len(df) < 30:
        return {}
    close, high, low = _col(df, "close"), _col(df, "high"), _col(df, "low")
    ema20 = ind.ema(close, 20)
    ema50 = ind.ema(close, 50)
    adx = ind.adx(high, low, close)["adx"]
    atr = ind.atr(high, low, close)

    def last(series: pd.Series) -> float | None:
        value = series.iloc[-1]
        return None if pd.isna(value) else float(value)

    c, e20, e50, a, t = last(close), last(ema20), last(ema50), last(adx), last(atr)
    below = 0
    for cv, ev in zip(close.iloc[::-1], ema20.iloc[::-1], strict=False):
        if pd.isna(ev) or cv >= ev:
            break
        below += 1
    trend_ok = bool(c is not None and e50 is not None and a is not None and c > e50 and a > TREND_ADX)
    no_trend = bool(c is None or e50 is None or a is None or c <= e50 or a < NO_TREND_ADX)
    return {
        "date": int(df["date"].iloc[-1]) if "date" in df.columns else None,
        "close": c, "ema20": e20, "ema50": e50, "adx": a, "atr": t,
        "below_ema20_days": below, "trend_ok": trend_ok, "no_trend": no_trend,
    }


def trend_break(features: dict[str, Any]) -> str | None:
    """Exit reason when the trend broke, else None."""
    if not features:
        return None
    close, e50 = features.get("close"), features.get("ema50")
    if close is not None and e50 is not None and close < e50:
        return "شکست روند: بسته‌شدن زیر EMA50"
    if int(features.get("below_ema20_days") or 0) >= 2:
        return "شکست روند: دو روز متوالی بسته‌شدن زیر EMA20"
    return None


def trailing_stop(entry: float, highest_close: float, atr: float | None, current_stop: float | None,
                  mult: float = 3.0) -> float | None:
    """max(entry, highest close since entry) - mult x ATR, never below the current stop."""
    if not atr or atr <= 0:
        return current_stop
    candidate = max(entry, highest_close) - mult * atr
    if current_stop is not None and current_stop > candidate:
        return current_stop
    return candidate if candidate > 0 else current_stop
