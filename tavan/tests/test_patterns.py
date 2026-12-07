"""Candlestick pattern, support/resistance and Fibonacci tests."""
from __future__ import annotations

import pandas as pd

from fund_monitor.analysis import patterns as pat


def _df(rows):
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"])


def test_doji():
    df = _df([[100, 101, 99, 100]])
    assert bool(pat.doji(df).iloc[-1])


def test_hammer():
    df = _df([[100, 101.2, 95, 101]])
    assert bool(pat.hammer(df).iloc[-1])


def test_shooting_star():
    df = _df([[100, 106, 99.8, 99]])
    assert bool(pat.shooting_star(df).iloc[-1])


def test_bullish_engulfing():
    df = _df([[105, 106, 99, 100], [99, 107, 98, 106]])
    assert bool(pat.bullish_engulfing(df).iloc[-1])


def test_bearish_engulfing():
    df = _df([[100, 106, 99, 105], [106, 107, 98, 99]])
    assert bool(pat.bearish_engulfing(df).iloc[-1])


def test_morning_star():
    df = _df(
        [
            [110, 111, 99, 100],   # bearish big
            [99, 100, 97, 98],     # small body
            [99, 112, 98, 109],    # bullish closing above midpoint (105)
        ]
    )
    assert bool(pat.morning_star(df).iloc[-1])


def test_evening_star():
    df = _df(
        [
            [100, 111, 99, 110],   # bullish big
            [111, 113, 110, 112],  # small body
            [111, 112, 98, 101],   # bearish closing below midpoint (105)
        ]
    )
    assert bool(pat.evening_star(df).iloc[-1])


def test_bullish_harami():
    df = _df([[110, 111, 99, 100], [102, 104, 100, 103]])
    assert bool(pat.bullish_harami(df).iloc[-1])


def test_bearish_harami():
    df = _df([[100, 111, 99, 110], [108, 109, 106, 107]])
    assert bool(pat.bearish_harami(df).iloc[-1])


def test_fibonacci_retracement():
    levels = pat.fibonacci_retracement(high=100, low=0, uptrend=True)
    assert levels["0.000"] == 100
    assert levels["1.000"] == 0
    assert levels["0.500"] == 50


def test_fibonacci_downtrend():
    levels = pat.fibonacci_retracement(high=100, low=0, uptrend=False)
    assert levels["0.000"] == 0
    assert levels["1.000"] == 100


def test_swing_points_and_levels():
    # A zigzag with clear peaks/troughs.
    rows = []
    prices = [10, 12, 14, 12, 10, 8, 10, 12, 14, 12, 10, 8, 10, 12, 14, 12, 10]
    for p in prices:
        rows.append([p, p + 0.5, p - 0.5, p])
    df = _df(rows)
    df["date"] = range(len(df))
    highs, lows = pat.swing_points(df, lookback=1)
    assert highs
    assert lows
    levels = pat.support_resistance(df, lookback=1)
    assert levels["support"]
    assert levels["resistance"]
