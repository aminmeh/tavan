"""Combined-signal tests: direction, short history, weights, bubble."""
from __future__ import annotations

import numpy as np
import pandas as pd

from fund_monitor.analysis.signals import (
    VERDICT_BUY,
    VERDICT_HOLD,
    VERDICT_SELL,
    VERDICT_STRONG_BUY,
    VERDICT_STRONG_SELL,
    analyze,
)


def _ohlc_from_close(close: np.ndarray, volume: np.ndarray | None = None) -> pd.DataFrame:
    close = np.asarray(close, dtype=float)
    high = close * 1.01
    low = close * 0.99
    open_ = np.concatenate([[close[0]], close[:-1]])
    if volume is None:
        volume = np.full(len(close), 1000.0)
    return pd.DataFrame(
        {
            "date": np.arange(20250101, 20250101 + len(close)),
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        }
    )


def test_uptrend_positive():
    close = np.linspace(100, 300, 150)
    result = analyze(_ohlc_from_close(close))
    assert result.score > 0
    assert result.verdict in {VERDICT_BUY, VERDICT_STRONG_BUY}
    assert result.reasons


def test_downtrend_negative():
    close = np.linspace(300, 100, 150)
    result = analyze(_ohlc_from_close(close))
    assert result.score < 0
    assert result.verdict in {VERDICT_SELL, VERDICT_STRONG_SELL}


def test_short_history_is_hold():
    close = np.linspace(100, 110, 10)
    result = analyze(_ohlc_from_close(close))
    assert result.score == 0
    assert result.verdict == VERDICT_HOLD
    assert result.skipped


def test_empty_frame():
    result = analyze(pd.DataFrame())
    assert result.verdict == VERDICT_HOLD


def test_weights_restrict_components():
    close = np.linspace(100, 300, 150)
    result = analyze(_ohlc_from_close(close), weights={"trend": 1.0})
    assert set(result.components) <= {"trend"}


def test_bubble_penalises_premium():
    close = np.linspace(100, 130, 120)
    df = _ohlc_from_close(close)
    nav_df = pd.DataFrame({"date": df["date"], "redeem": np.full(len(df), 100.0)})
    with_nav = analyze(df, nav_df=nav_df, weights={"bubble": 1.0})
    assert "bubble" in with_nav.components
    assert with_nav.components["bubble"] < 0


def test_bubble_discount_is_positive():
    close = np.linspace(100, 70, 120)
    df = _ohlc_from_close(close)
    nav_df = pd.DataFrame({"date": df["date"], "redeem": np.full(len(df), 100.0)})
    result = analyze(df, nav_df=nav_df, weights={"bubble": 1.0})
    assert result.components["bubble"] > 0


def test_bubble_relative_label():
    close = np.linspace(100, 130, 120)
    df = _ohlc_from_close(close)
    nav_df = pd.DataFrame({"date": df["date"], "redeem": np.full(len(df), 100.0)})
    result = analyze(df, nav_df=nav_df, weights={"bubble": 1.0})
    metrics = result.indicators["bubble"]
    assert metrics["bubble_label"] in {"ارزان", "معمولی", "گران"}
    assert 0.0 <= metrics["bubble_percentile"] <= 1.0
    assert "bubble_zscore" in metrics


def test_uses_adjusted_columns_when_present():
    close = np.linspace(100, 300, 150)
    df = _ohlc_from_close(close)
    df["adj_open"] = df["open"]
    df["adj_high"] = df["high"]
    df["adj_low"] = df["low"]
    df["adj_close"] = df["close"]
    result = analyze(df)
    assert result.score > 0
