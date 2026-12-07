"""Adjusted-price and data-quality tests using real فولاد fixtures."""
from __future__ import annotations

import pandas as pd

from fund_monitor.data.models import Adjustment, ShareChange
from fund_monitor.data.provider import parse_adjustments, parse_daily, parse_share_changes
from fund_monitor.data.quality import (
    apply_adjustments,
    build_adjusted_frame,
    compute_adjustment_factors,
    quality_report,
)


def _frame(rows):
    return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume", "trades"])


def test_compute_factors_from_fixture(foolad_adjust_payload):
    adjustments = parse_adjustments(foolad_adjust_payload)
    factors = compute_adjustment_factors(adjustments)
    assert len(factors) == 23
    assert all(0 < f <= 1.5 for _, f in factors)
    dates = [d for d, _ in factors]
    assert dates == sorted(dates)


def test_share_change_factor():
    changes = [ShareChange(date=20260110, old_shares=100.0, new_shares=200.0)]
    factors = compute_adjustment_factors([], changes)
    assert factors == [(20260110, 0.5)]


def test_share_change_skipped_when_adjustment_covers_date():
    adj = [Adjustment(date=20260110, raw={"pClosing": 90.0, "pClosingNotAdjusted": 100.0})]
    changes = [ShareChange(date=20260110, old_shares=100.0, new_shares=200.0)]
    factors = compute_adjustment_factors(adj, changes)
    assert factors == [(20260110, 0.9)]


def test_apply_adjustments_continuity():
    # Event on 20260103 with factor 0.5: prior prices are halved.
    df = _frame(
        [
            [20260101, 100, 101, 99, 100, 10, 1],
            [20260102, 100, 101, 99, 100, 10, 1],
            [20260103, 50, 51, 49, 50, 10, 1],
            [20260104, 50, 51, 49, 50, 10, 1],
        ]
    )
    out = apply_adjustments(df, [(20260103, 0.5)])
    assert list(out["adj_close"]) == [50.0, 50.0, 50.0, 50.0]
    assert list(out["adj_factor"]) == [0.5, 0.5, 1.0, 1.0]


def test_apply_adjustments_no_events():
    df = _frame([[20260101, 10, 11, 9, 10, 5, 1]])
    out = apply_adjustments(df, [])
    assert out.iloc[0]["adj_close"] == 10.0
    assert out.iloc[0]["adj_factor"] == 1.0


def test_real_foolad_continuity(foolad_daily_payload, foolad_adjust_payload):
    bars = parse_daily(foolad_daily_payload)
    df = pd.DataFrame(
        [
            {
                "date": b.date,
                "open": b.open,
                "high": b.high,
                "low": b.low,
                "close": b.close,
                "volume": b.volume,
                "trades": b.trades,
            }
            for b in bars
        ]
    )
    adjustments = parse_adjustments(foolad_adjust_payload)
    out = build_adjusted_frame(df, adjustments)
    # The 2011-02-14 event should yield near-zero adjusted return across it.
    out = out.set_index("date")
    before = out.loc[:20110213].iloc[-1]
    on = out.loc[20110214:].iloc[0]
    adj_ret = on["adj_close"] / before["adj_close"] - 1
    raw_ret = on["close"] / before["close"] - 1
    assert abs(adj_ret) < abs(raw_ret)
    assert abs(adj_ret) < 0.02


def test_quality_report(foolad_daily_payload):
    bars = parse_daily(foolad_daily_payload)
    df = pd.DataFrame(
        [
            {"date": b.date, "close": b.close, "volume": b.volume, "trades": b.trades}
            for b in bars
        ]
    )
    report = quality_report(df)
    assert report["rows"] == len(bars)
    assert report["first_date"] < report["last_date"]
    assert 0.0 <= report["coverage_ratio"] <= 1.0
    assert report["non_positive_close"] == 0


def test_quality_report_empty():
    report = quality_report(pd.DataFrame(columns=["date", "close", "volume", "trades"]))
    assert report["rows"] == 0
    assert report["coverage_ratio"] == 0.0


def test_parse_share_changes(foolad_sharechange_payload):
    changes = parse_share_changes(foolad_sharechange_payload)
    assert len(changes) == 12
    assert [c.date for c in changes] == sorted(c.date for c in changes)
    latest = changes[-1]
    assert latest.date == 20260330
    assert latest.old_shares == 1500000000000.0
    assert latest.new_shares == 1935000000000.0
