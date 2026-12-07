"""Candlestick patterns, support/resistance and Fibonacci levels.

Candlestick functions take an OHLC DataFrame (columns ``open``, ``high``,
``low``, ``close``) and return boolean Series aligned to its index.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _body(df: pd.DataFrame) -> pd.Series:
    return (df["close"] - df["open"]).abs()


def _range(df: pd.DataFrame) -> pd.Series:
    return (df["high"] - df["low"]).replace(0.0, np.nan)


def _upper_shadow(df: pd.DataFrame) -> pd.Series:
    return df["high"] - df[["open", "close"]].max(axis=1)


def _lower_shadow(df: pd.DataFrame) -> pd.Series:
    return df[["open", "close"]].min(axis=1) - df["low"]


def doji(df: pd.DataFrame, body_threshold: float = 0.1) -> pd.Series:
    """Small real body relative to the day's range."""
    return (_body(df) / _range(df) <= body_threshold).fillna(False)


def hammer(df: pd.DataFrame) -> pd.Series:
    """Long lower shadow, small upper shadow (bullish reversal)."""
    body = _body(df).replace(0.0, np.nan)
    return (
        (_lower_shadow(df) >= 2 * body)
        & (_upper_shadow(df) <= body)
        & (body > 0)
    ).fillna(False)


def shooting_star(df: pd.DataFrame) -> pd.Series:
    """Long upper shadow, small lower shadow (bearish reversal)."""
    body = _body(df).replace(0.0, np.nan)
    return (
        (_upper_shadow(df) >= 2 * body)
        & (_lower_shadow(df) <= body)
        & (body > 0)
    ).fillna(False)


def bullish_engulfing(df: pd.DataFrame) -> pd.Series:
    """Bearish candle fully engulfed by a bullish candle."""
    prev_open = df["open"].shift(1)
    prev_close = df["close"].shift(1)
    return (
        (prev_close < prev_open)
        & (df["close"] > df["open"])
        & (df["open"] <= prev_close)
        & (df["close"] >= prev_open)
    ).fillna(False)


def bearish_engulfing(df: pd.DataFrame) -> pd.Series:
    """Bullish candle fully engulfed by a bearish candle."""
    prev_open = df["open"].shift(1)
    prev_close = df["close"].shift(1)
    return (
        (prev_close > prev_open)
        & (df["close"] < df["open"])
        & (df["open"] >= prev_close)
        & (df["close"] <= prev_open)
    ).fillna(False)


def morning_star(df: pd.DataFrame) -> pd.Series:
    """Three-candle bullish reversal."""
    c1_open = df["open"].shift(2)
    c1_close = df["close"].shift(2)
    c1_bear = c1_close < c1_open
    c2_body = _body(df.shift(1))
    c1_body = _body(df.shift(2)).replace(0.0, np.nan)
    c2_small = c2_body < 0.5 * c1_body
    c3_bull = df["close"] > df["open"]
    close_above_mid = df["close"] > (c1_open + c1_close) / 2
    return (c1_bear & c2_small & c3_bull & close_above_mid).fillna(False)


def evening_star(df: pd.DataFrame) -> pd.Series:
    """Three-candle bearish reversal."""
    c1_open = df["open"].shift(2)
    c1_close = df["close"].shift(2)
    c1_bull = c1_close > c1_open
    c2_body = _body(df.shift(1))
    c1_body = _body(df.shift(2)).replace(0.0, np.nan)
    c2_small = c2_body < 0.5 * c1_body
    c3_bear = df["close"] < df["open"]
    close_below_mid = df["close"] < (c1_open + c1_close) / 2
    return (c1_bull & c2_small & c3_bear & close_below_mid).fillna(False)


def bullish_harami(df: pd.DataFrame) -> pd.Series:
    """Small bullish candle contained within a preceding large bearish candle."""
    prev_open = df["open"].shift(1)
    prev_close = df["close"].shift(1)
    prev_bear = prev_close < prev_open
    inside = (df["open"] >= prev_close) & (df["close"] <= prev_open) & (df["close"] > df["open"])
    return (prev_bear & inside).fillna(False)


def bearish_harami(df: pd.DataFrame) -> pd.Series:
    """Small bearish candle contained within a preceding large bullish candle."""
    prev_open = df["open"].shift(1)
    prev_close = df["close"].shift(1)
    prev_bull = prev_close > prev_open
    inside = (df["open"] <= prev_close) & (df["close"] >= prev_open) & (df["close"] < df["open"])
    return (prev_bull & inside).fillna(False)


def swing_points(
    df: pd.DataFrame, lookback: int = 5
) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    """Return ``(swing_highs, swing_lows)`` as ``(date, price)`` pairs.

    A swing high is a bar whose high is the maximum within ``lookback`` bars on
    each side; swing lows are analogous. Uses the ``date`` column when present.
    """
    highs: list[tuple[int, float]] = []
    lows: list[tuple[int, float]] = []
    if len(df) < 2 * lookback + 1:
        return highs, lows

    dates = df["date"].tolist() if "date" in df.columns else list(range(len(df)))
    h = df["high"].to_numpy(dtype=float)
    lo = df["low"].to_numpy(dtype=float)

    for i in range(lookback, len(df) - lookback):
        window_h = h[i - lookback : i + lookback + 1]
        window_l = lo[i - lookback : i + lookback + 1]
        if h[i] == window_h.max():
            highs.append((int(dates[i]), float(h[i])))
        if lo[i] == window_l.min():
            lows.append((int(dates[i]), float(lo[i])))
    return highs, lows


def support_resistance(
    df: pd.DataFrame, lookback: int = 5, n_levels: int = 3
) -> dict[str, list[float]]:
    """Recent support (from swing lows) and resistance (from swing highs)."""
    swing_highs, swing_lows = swing_points(df, lookback)
    supports = sorted({round(p, 4) for _, p in swing_lows}, reverse=True)[:n_levels]
    resistances = sorted({round(p, 4) for _, p in swing_highs})[:n_levels]
    return {"support": supports, "resistance": resistances}


def fibonacci_retracement(
    high: float, low: float, uptrend: bool = True
) -> dict[str, float]:
    """Fibonacci retracement levels between ``low`` and ``high``."""
    ratios = [0.0, 0.236, 0.382, 0.5, 0.618, 0.786, 1.0]
    span = high - low
    if uptrend:
        return {f"{r:.3f}": high - span * r for r in ratios}
    return {f"{r:.3f}": low + span * r for r in ratios}


def fibonacci_from_df(df: pd.DataFrame, lookback: int = 60) -> dict[str, float] | None:
    """Fibonacci levels from the highest high / lowest low of the last ``lookback`` bars."""
    if df.empty:
        return None
    window = df.tail(lookback)
    high = float(window["high"].max())
    low = float(window["low"].min())
    if high <= low:
        return None
    uptrend = float(window["close"].iloc[-1]) >= (high + low) / 2
    return fibonacci_retracement(high, low, uptrend=uptrend)
