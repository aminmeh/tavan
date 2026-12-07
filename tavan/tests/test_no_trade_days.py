"""No-trade days (closures / halts, stored with volume 0) are excluded from analysis."""
from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from fund_monitor.analysis import indicators as ind
from fund_monitor.data.models import DailyBar
from fund_monitor.data.quality import quality_report
from fund_monitor.data.storage import Storage
from fund_monitor.service import adjusted_frame


def _bars() -> tuple[list[DailyBar], set[int]]:
    """60 trading days with 8 closure days stored like TSETMC does (volume 0, OHL 0)."""
    bars, closed = [], set()
    day, prev = dt.date(2026, 1, 3), 1000.0
    for i in range(68):
        date = day.year * 10000 + day.month * 100 + day.day
        day += dt.timedelta(days=1)
        if i % 8 == 5:
            closed.add(date)
            bars.append(DailyBar(date=date, open=0.0, high=0.0, low=0.0, close=prev, last=prev,
                                 prev_close=prev, volume=0.0, value=0.0, trades=0.0))
            continue
        close = round(prev * (1.01 if i % 3 else 0.985), 0)
        bars.append(DailyBar(date=date, open=prev, high=max(prev, close) + 5, low=min(prev, close) - 5,
                             close=close, last=close, prev_close=prev, volume=1e6 + i, value=1e9, trades=100.0))
        prev = close
    return bars, closed


def test_zero_volume_days_do_not_change_indicators(tmp_path):
    bars, closed = _bars()
    with Storage(tmp_path / "a.db") as with_gaps, Storage(tmp_path / "b.db") as clean:
        with_gaps.upsert_prices("X", bars)
        clean.upsert_prices("X", [b for b in bars if b.date not in closed])
        a = adjusted_frame(with_gaps, "X")
        b = adjusted_frame(clean, "X")
    assert not set(a["date"]) & closed
    pd.testing.assert_series_equal(a["date"], b["date"])
    for name, fn in (("rsi", lambda f: ind.rsi(f["adj_close"])),
                     ("ema20", lambda f: ind.ema(f["adj_close"], 20)),
                     ("atr", lambda f: ind.atr(f["adj_high"], f["adj_low"], f["adj_close"]))):
        pd.testing.assert_series_equal(fn(a), fn(b), check_names=False, obj=name)


def test_raw_rows_kept_and_quality_still_counts_them(tmp_path):
    bars, closed = _bars()
    with Storage(tmp_path / "q.db") as storage:
        storage.upsert_prices("X", bars)
        raw = storage.get_prices_df("X")
        assert len(raw) == len(bars)  # nothing deleted from storage
        assert quality_report(raw)["zero_volume_days"] == len(closed)
        full = adjusted_frame(storage, "X", drop_no_trade=False)
        assert len(full) == len(bars)
        assert len(adjusted_frame(storage, "X")) == len(bars) - len(closed)


@pytest.mark.parametrize("col", ["adj_open", "adj_high", "adj_low"])
def test_no_zero_prices_reach_charts(tmp_path, col):
    bars, _ = _bars()
    with Storage(tmp_path / "c.db") as storage:
        storage.upsert_prices("X", bars)
        df = adjusted_frame(storage, "X")
    assert (df[col] > 0).all()
