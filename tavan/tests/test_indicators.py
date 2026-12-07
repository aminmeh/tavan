"""Indicator tests against hand-calculated values and sanity ranges."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from fund_monitor.analysis import indicators as ind


def test_sma_known_values():
    s = pd.Series([1, 2, 3, 4, 5], dtype=float)
    out = ind.sma(s, 3)
    assert np.isnan(out.iloc[0]) and np.isnan(out.iloc[1])
    assert list(out.iloc[2:]) == [2.0, 3.0, 4.0]


def test_ema_constant_series():
    s = pd.Series([10.0] * 30)
    out = ind.ema(s, 10)
    assert out.iloc[-1] == pytest.approx(10.0)


def test_rsi_all_gains_is_100():
    s = pd.Series(np.arange(1, 40, dtype=float))
    out = ind.rsi(s, 14)
    assert out.iloc[-1] == pytest.approx(100.0)


def test_rsi_bounds():
    rng = np.random.default_rng(0)
    s = pd.Series(100 + np.cumsum(rng.normal(0, 1, 200)))
    out = ind.rsi(s, 14).dropna()
    assert (out >= 0).all() and (out <= 100).all()


def test_atr_positive():
    high = pd.Series([10, 11, 12, 13, 14, 15], dtype=float)
    low = pd.Series([9, 10, 11, 12, 13, 14], dtype=float)
    close = pd.Series([9.5, 10.5, 11.5, 12.5, 13.5, 14.5], dtype=float)
    out = ind.atr(high, low, close, 3).dropna()
    assert (out > 0).all()


def test_macd_columns():
    s = pd.Series(np.linspace(100, 200, 100))
    out = ind.macd(s)
    assert list(out.columns) == ["macd", "signal", "hist"]


def test_bollinger_constant():
    s = pd.Series([50.0] * 30)
    out = ind.bollinger(s, 20)
    assert out["mid"].iloc[-1] == pytest.approx(50.0)
    assert out["upper"].iloc[-1] == pytest.approx(50.0)
    assert out["bandwidth"].iloc[-1] == pytest.approx(0.0)


def test_stochastic_bounds():
    high = pd.Series(np.linspace(10, 20, 50))
    low = pd.Series(np.linspace(9, 19, 50))
    close = pd.Series(np.linspace(9.5, 19.5, 50))
    out = ind.stochastic(high, low, close).dropna()
    assert (out["k"] >= -1e-9).all() and (out["k"] <= 100 + 1e-9).all()


def test_williams_r_bounds():
    high = pd.Series(np.linspace(10, 20, 50))
    low = pd.Series(np.linspace(9, 19, 50))
    close = pd.Series(np.linspace(9.5, 19.5, 50))
    out = ind.williams_r(high, low, close).dropna()
    assert (out >= -100 - 1e-9).all() and (out <= 0 + 1e-9).all()


def test_roc_known():
    s = pd.Series([100, 101, 102, 110], dtype=float)
    out = ind.roc(s, 3)
    assert out.iloc[-1] == pytest.approx(10.0)


def test_obv_increasing():
    close = pd.Series([1, 2, 3, 4], dtype=float)
    volume = pd.Series([10, 10, 10, 10], dtype=float)
    out = ind.obv(close, volume)
    assert out.iloc[-1] == pytest.approx(30.0)


def test_max_drawdown():
    s = pd.Series([100, 120, 90, 110], dtype=float)
    assert ind.max_drawdown(s) == pytest.approx(-25.0)


def test_pivot_points_known():
    p = ind.pivot_points(high=110, low=90, close=100)
    assert p["pivot"] == pytest.approx(100.0)
    assert p["r1"] == pytest.approx(110.0)
    assert p["s1"] == pytest.approx(90.0)
    assert p["r2"] == pytest.approx(120.0)
    assert p["s2"] == pytest.approx(80.0)


def test_supertrend_uptrend():
    close = pd.Series(np.linspace(100, 200, 60))
    high = close + 1
    low = close - 1
    out = ind.supertrend(high, low, close)
    assert out["direction"].iloc[-1] == 1.0


def test_adx_bounds():
    rng = np.random.default_rng(1)
    close = pd.Series(100 + np.cumsum(rng.normal(0, 2, 120)))
    high = close + rng.uniform(0, 2, 120)
    low = close - rng.uniform(0, 2, 120)
    out = ind.adx(high, low, close).dropna()
    assert (out["adx"] >= 0).all() and (out["adx"] <= 100).all()


def test_ichimoku_columns():
    close = pd.Series(np.linspace(100, 200, 120))
    high = close + 1
    low = close - 1
    out = ind.ichimoku(high, low, close)
    assert set(out.columns) == {"tenkan", "kijun", "senkou_a", "senkou_b", "chikou"}


def test_rolling_volatility_nonnegative():
    rng = np.random.default_rng(2)
    close = pd.Series(100 + np.cumsum(rng.normal(0, 1, 100)))
    out = ind.rolling_volatility(close).dropna()
    assert (out >= 0).all()


def test_mfi_bounds():
    close = pd.Series(np.linspace(10, 20, 50))
    high = close + 1
    low = close - 1
    volume = pd.Series(np.linspace(1000, 2000, 50))
    out = ind.money_flow_index(high, low, close, volume).dropna()
    assert (out >= 0).all() and (out <= 100).all()
