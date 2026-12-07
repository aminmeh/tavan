"""Stop-loss tests (Round 3 semantics): fixed/monotonic, entry-anchored."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from fund_monitor.risk.stoploss import (
    PositionState,
    atr_stop_level,
    build_stop_report,
    initial_stop_at_entry,
    manual_stop_level,
    percent_stop_level,
    position_size,
    swing_low_stop_level,
    trailing_stop_from_entry,
    trailing_stop_series,
)


def _frame(closes, band=1.0, start="2025-01-01"):
    closes = np.asarray(closes, dtype=float)
    dates = pd.date_range(start, periods=len(closes), freq="D")
    return pd.DataFrame(
        {
            "date": [d.year * 10000 + d.month * 100 + d.day for d in dates],
            "open": closes,
            "high": closes + band,
            "low": closes - band,
            "close": closes,
            "adj_close": closes,
            "adj_high": closes + band,
            "adj_low": closes - band,
            "volume": np.full(len(closes), 1000.0),
        }
    )


def test_manual_price_stop():
    level = manual_stop_level(100.0, manual_stop=90.0)
    assert level is not None
    assert level.price == 90.0
    assert level.distance_pct == pytest.approx(10.0)


def test_manual_pct_below_entry():
    level = manual_stop_level(100.0, manual_stop_pct=8.0, entry_price=120.0)
    assert level is not None
    assert level.price == pytest.approx(110.4)


def test_manual_none():
    assert manual_stop_level(100.0) is None


def test_atr_stop_known():
    df = _frame([100.0] * 40, band=1.0)
    level = atr_stop_level(df, current_price=100.0, entry_price=100.0, multiplier=2.0)
    assert level is not None
    assert level.price == pytest.approx(96.0)
    assert level.informational is False


def test_percent_stop_informational_without_entry():
    level = percent_stop_level(200.0, percent=10.0)
    assert level is not None
    assert level.price == pytest.approx(180.0)
    assert level.informational is True


def test_swing_low_stop():
    df = _frame([100.0] * 40, band=1.0)
    df.loc[df.index[-5], "low"] = 90.0
    df.loc[df.index[-5], "adj_low"] = 90.0
    level = swing_low_stop_level(df, current_price=100.0, lookback=20)
    assert level is not None
    assert level.price == pytest.approx(90.0)


def test_trailing_series_monotonic():
    close = np.concatenate([np.linspace(100, 150, 40), np.linspace(150, 120, 40)])
    df = _frame(close)
    trailing = trailing_stop_series(df, multiplier=2.0).dropna()
    assert (trailing.diff().dropna() >= -1e-9).all()


def test_position_size_known():
    assert position_size(10000, 2.0, 100, 90) == 20
    assert position_size(10000, 2.0, 100, 110) == 0


def test_no_entry_has_no_active_stop():
    df = _frame([100.0] * 40)
    report = build_stop_report(df, current_price=100.0)
    assert report.active_stop is None
    assert report.triggered is False
    assert all(level.informational for level in report.suggested)


def test_manual_stop_without_entry_is_active():
    df = _frame([100.0] * 40)
    report = build_stop_report(df, current_price=100.0, manual_stop=90.0)
    assert report.active_stop == 90.0
    assert report.triggered is False


def test_no_entry_never_triggered_even_below_suggested():
    df = _frame([100.0] * 40)
    report = build_stop_report(df, current_price=50.0)
    assert report.active_stop is None
    assert report.triggered is False


def test_entry_initial_and_trailing():
    closes = np.concatenate([np.linspace(100, 150, 40), np.linspace(150, 140, 20)])
    df = _frame(closes)
    entry_date = int(df["date"].iloc[20])
    position = PositionState(ins_code="X", entry_date=entry_date, entry_price=100.0)
    report = build_stop_report(df, position=position, stop_method="atr", atr_multiplier=2.0)
    assert report.position is not None
    assert report.position.initial_stop is not None
    assert report.position.initial_stop < 100.0
    assert report.trailing_stop is not None
    assert report.active_stop == max(
        report.position.initial_stop, report.trailing_stop or -1e9
    )


def test_trailing_ignores_history_before_entry():
    closes = np.concatenate([[1000.0] * 10, np.linspace(100, 120, 40)])
    df = _frame(closes, band=1.0)
    entry_date = int(df["date"].iloc[10])
    trailing, highest = trailing_stop_from_entry(df, entry_date, multiplier=2.0)
    assert highest is not None and highest < 200  # pre-entry high (1000) ignored
    assert trailing is not None and trailing < 200


def test_trailing_never_moves_down_with_falling_price():
    closes = np.concatenate([np.linspace(100, 160, 40), np.linspace(160, 90, 40)])
    df = _frame(closes)
    entry_date = int(df["date"].iloc[5])
    position = PositionState(ins_code="X", entry_date=entry_date, entry_price=100.0)
    prev = None
    for end in range(20, len(df)):
        report = build_stop_report(df.iloc[:end], position=position, atr_multiplier=2.0)
        position = report.position
        if prev is not None and report.trailing_stop is not None:
            assert report.trailing_stop >= prev - 1e-9
        if report.trailing_stop is not None:
            prev = report.trailing_stop


def test_rising_then_falling_triggers():
    closes = np.concatenate([np.linspace(100, 160, 40), np.linspace(160, 80, 40)])
    df = _frame(closes)
    entry_date = int(df["date"].iloc[5])
    position = PositionState(ins_code="X", entry_date=entry_date, entry_price=100.0)
    report = build_stop_report(df, position=position, atr_multiplier=2.0)
    assert report.active_stop is not None
    assert report.triggered is True


def test_trigger_on_close_vs_low():
    closes = [100.0] * 30 + [95.0]
    df = _frame(closes, band=1.0)
    df.loc[df.index[-1], "low"] = 80.0
    df.loc[df.index[-1], "adj_low"] = 80.0
    # Manual stop without an entry: active stop = 90, no trailing interference.
    position = PositionState(ins_code="X", manual_stop=90.0)
    by_close = build_stop_report(df, position=position, trigger_on="close")
    by_low = build_stop_report(df, position=position, trigger_on="low")
    assert by_close.triggered is False  # close 95 > 90
    assert by_low.triggered is True  # low 80 <= 90


def test_initial_stop_at_entry_swing():
    closes = [100.0] * 30
    df = _frame(closes, band=1.0)
    df.loc[df.index[5], "low"] = 85.0
    df.loc[df.index[5], "adj_low"] = 85.0
    entry_date = int(df["date"].iloc[20])
    stop = initial_stop_at_entry(df, entry_date, 100.0, method="swing", swing_lookback=20)
    assert stop == pytest.approx(85.0)
