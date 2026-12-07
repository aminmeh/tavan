"""Backtest tests: no look-ahead, costs, open fills, walk-forward status."""
from __future__ import annotations

import numpy as np
import pandas as pd

from fund_monitor.backtest import (
    DISCLAIMER,
    _is_locked,
    backtest,
    format_backtest_report,
    walk_forward,
)

WEIGHTS = {"trend": 1.0, "momentum": 1.0, "volume": 0.5, "bubble": 0.5}


def _ohlc(close: np.ndarray, open_scale: float = 1.0) -> pd.DataFrame:
    close = np.asarray(close, dtype=float)
    open_ = np.concatenate([[close[0]], close[:-1]]) * open_scale
    return pd.DataFrame(
        {
            "date": np.arange(20250101, 20250101 + len(close)),
            "open": open_,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "adj_close": close,
            "adj_open": open_,
            "adj_high": close * 1.01,
            "adj_low": close * 0.99,
            "volume": np.full(len(close), 1000.0),
        }
    )


def test_uptrend_backtest_runs():
    result = backtest(_ohlc(np.linspace(100, 250, 160)), weights=WEIGHTS, min_bars=60, step=5)
    assert result.bars == 160
    assert result.buy_hold_return_pct > 0
    assert 0.0 <= result.win_rate <= 100.0
    assert 0.0 <= result.exposure_pct <= 100.0
    assert result.disclaimer == DISCLAIMER


def test_downtrend_avoids_losses():
    result = backtest(_ohlc(np.linspace(250, 100, 160)), weights=WEIGHTS, min_bars=60, step=5)
    assert result.buy_hold_return_pct < 0
    assert result.strategy_return_pct >= result.buy_hold_return_pct


def test_short_history_no_trades():
    result = backtest(_ohlc(np.linspace(100, 110, 30)), min_bars=60)
    assert result.bars == 30
    assert result.trades == []


def test_empty_frame():
    result = backtest(pd.DataFrame())
    assert result.bars == 0
    assert result.trades == []


def test_format_report():
    result = backtest(_ohlc(np.linspace(100, 200, 160)), weights=WEIGHTS, min_bars=60, step=10)
    text = format_backtest_report("اهرم", result)
    assert "اهرم" in text
    assert "نرخ برد" in text
    assert "مواجهه" in text
    assert "خرید و نگهداری" in text
    assert DISCLAIMER in text


def test_no_lookahead_shift():
    df = _ohlc(np.linspace(100, 220, 170))
    r1 = backtest(df, weights=WEIGHTS, min_bars=60, step=5)

    extra = df.iloc[[-1]].copy()
    extra["date"] = int(df["date"].iloc[-1]) + 1
    for col in ("open", "high", "low", "close", "adj_open", "adj_high", "adj_low", "adj_close"):
        extra[col] = extra[col] * 1.5
    df2 = pd.concat([df, extra], ignore_index=True)
    r2 = backtest(df2, weights=WEIGHTS, min_bars=60, step=5)

    last_date = int(df["date"].iloc[-1])
    c1 = [(d, round(e, 10)) for d, e in r1.equity_curve if d <= last_date]
    c2 = [(d, round(e, 10)) for d, e in r2.equity_curve if d <= last_date]
    assert c1 == c2

    t1 = [(t.entry_date, t.exit_date, round(t.return_pct, 8)) for t in r1.trades if t.exit_date < last_date]
    t2 = [(t.entry_date, t.exit_date, round(t.return_pct, 8)) for t in r2.trades if t.exit_date < last_date]
    assert t1 == t2


def test_costs_reduce_return():
    df = _ohlc(np.linspace(100, 250, 180))
    free = backtest(df, weights=WEIGHTS, min_bars=60, step=5, round_trip_cost_pct=0.0, slippage_pct=0.0)
    costly = backtest(df, weights=WEIGHTS, min_bars=60, step=5, round_trip_cost_pct=1.0, slippage_pct=0.2)
    assert costly.round_trip_cost_pct == 1.0
    assert costly.slippage_pct == 0.2
    assert costly.strategy_return_pct <= free.strategy_return_pct


def test_open_fill_uses_next_open():
    close = np.linspace(100, 250, 180)
    normal = backtest(_ohlc(close, open_scale=1.0), weights=WEIGHTS, min_bars=60, step=5)
    higher_open = backtest(_ohlc(close, open_scale=1.2), weights=WEIGHTS, min_bars=60, step=5)
    assert normal.trades and higher_open.trades
    # Same closes/signals, but fills use the (higher) open.
    assert higher_open.trades[0].entry_price > normal.trades[0].entry_price


def test_locked_day_detection():
    assert _is_locked(100.0, 100.0) is True
    assert _is_locked(100.0, 99.0) is False


def test_walk_forward_split():
    wf = walk_forward(_ohlc(np.linspace(100, 300, 280)), weights=WEIGHTS, min_bars=60, step=10, train_ratio=0.7)
    assert wf.status == "ok"
    assert wf.split_date is not None
    assert wf.chosen_profile == "live"
    assert wf.in_sample.bars > 0
    assert wf.out_of_sample.bars > 0


def test_walk_forward_insufficient_data():
    wf = walk_forward(_ohlc(np.linspace(100, 120, 100)), weights=WEIGHTS, min_bars=60, step=10, train_ratio=0.7)
    assert wf.status == "insufficient_data"
    assert wf.split_date is None
    assert wf.out_of_sample.bars == 0
