"""Phase 12 indicator tests: anchored VWAP, Donchian, drawdown, limits, weekly."""
from __future__ import annotations

import numpy as np
import pandas as pd

from fund_monitor.analysis import indicators as ind
from fund_monitor.analysis.signals import analyze


def _daily(closes, start="2024-01-01"):
    dates = pd.date_range(start, periods=len(closes), freq="D")
    return pd.DataFrame(
        {
            "date": [d.year * 10000 + d.month * 100 + d.day for d in dates],
            "open": closes,
            "high": np.asarray(closes) * 1.01,
            "low": np.asarray(closes) * 0.99,
            "close": closes,
            "volume": np.full(len(closes), 1000.0),
        }
    )


def test_anchored_vwap_constant():
    close = pd.Series([10.0] * 10)
    avwap = ind.anchored_vwap(close + 0.5, close - 0.5, close, pd.Series([100.0] * 10))
    assert avwap.iloc[-1] == 10.0


def test_anchored_vwap_from_index():
    close = pd.Series([10.0, 10.0, 20.0, 20.0])
    avwap = ind.anchored_vwap(close, close, close, pd.Series([1.0] * 4), start_index=2)
    assert np.isnan(avwap.iloc[0])
    assert avwap.iloc[-1] == 20.0


def test_donchian_known():
    high = pd.Series([1, 2, 3, 4, 5], dtype=float)
    low = pd.Series([0, 1, 2, 3, 4], dtype=float)
    out = ind.donchian(high, low, period=3)
    assert out["upper"].iloc[-1] == 5
    assert out["lower"].iloc[-1] == 2


def test_drawdown_stats():
    close = pd.Series([100, 120, 90, 110], dtype=float)
    stats = ind.drawdown_stats(close)
    assert stats["current_drawdown_pct"] == (110 / 120 - 1) * 100
    assert stats["max_drawdown_pct"] == -25.0
    assert stats["days_since_high"] == 2


def test_price_limit_flags():
    close = pd.Series([100, 105, 99, 103], dtype=float)
    prev = pd.Series([100, 100, 105, 99], dtype=float)
    flags = ind.price_limit_flags(close, prev, limit_pct=4.0)
    assert bool(flags["limit_up"].iloc[1])
    assert bool(flags["limit_down"].iloc[2])


def test_consecutive_limit_days():
    flags = pd.Series([False, True, True, True])
    assert ind.consecutive_limit_days(flags) == 3
    assert ind.consecutive_limit_days(pd.Series([True, False])) == 0


def test_market_regime():
    assert ind.market_regime(30) == "trending"
    assert ind.market_regime(15) == "ranging"
    assert ind.market_regime(22) == "neutral"
    assert ind.market_regime(None) == "neutral"


def test_weekly_confirmation_uptrend():
    df = _daily(np.linspace(100, 300, 260))
    assert ind.weekly_confirmation(df) == 1


def test_weekly_confirmation_downtrend():
    df = _daily(np.linspace(300, 100, 260))
    assert ind.weekly_confirmation(df) == -1


def test_analyze_reports_regime_and_drawdown():
    df = _daily(np.linspace(100, 200, 120))
    result = analyze(df)
    regime = result.indicators["regime"]
    assert regime["regime"] in {"trending", "ranging", "neutral"}
    assert "drawdown" in regime
    assert "weekly_confirmation" in regime


def test_price_limit_component():
    closes = list(np.linspace(100, 150, 59)) + [150 * 1.05]
    df = _daily(closes)
    result = analyze(df, weights={"price_limit": 1.0})
    assert "price_limit" in result.components


def test_relative_strength_component():
    closes = np.linspace(100, 200, 120)
    df = _daily(closes)
    bench = pd.DataFrame({"date": df["date"], "close": np.full(120, 100.0)})
    result = analyze(df, benchmark_df=bench, weights={"relative_strength": 1.0})
    assert "relative_strength" in result.components
    assert result.components["relative_strength"] > 0


def test_weight_zero_disables_category():
    df = _daily(np.linspace(100, 200, 120))
    result = analyze(df, weights={"trend": 1.0, "momentum": 0.0})
    assert "momentum" not in result.components
