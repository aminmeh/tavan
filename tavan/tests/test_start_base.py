"""Phase 17: required start_date, VWAP anchoring, base-price persistence."""
from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from fund_monitor.analysis.signals import analyze
from fund_monitor.config import Config, FundConfig
from fund_monitor.dates import (
    date_to_gregorian_int,
    gregorian_int_to_jalali,
    tehran_today,
)
from fund_monitor.tracking.pct_alerts import PctSnapshot, record_base_price


def _frame(closes, start="2025-01-01"):
    closes = np.asarray(closes, dtype=float)
    dates = pd.date_range(start, periods=len(closes), freq="D")
    return pd.DataFrame(
        {
            "date": [d.year * 10000 + d.month * 100 + d.day for d in dates],
            "open": closes,
            "high": closes * 1.01,
            "low": closes * 0.99,
            "close": closes,
            "adj_close": closes,
            "adj_high": closes * 1.01,
            "adj_low": closes * 0.99,
            "volume": np.full(len(closes), 1000.0),
        }
    )


def test_start_date_required():
    with pytest.raises(ValidationError):
        Config.model_validate({"funds": [{"symbol": "X"}]})


def test_future_start_date_rejected():
    future = tehran_today() + dt.timedelta(days=30)
    jalali = gregorian_int_to_jalali(date_to_gregorian_int(future))
    with pytest.raises(ValidationError):
        FundConfig(symbol="X", start_date=jalali)


def test_past_start_date_ok():
    fund = FundConfig(symbol="X", start_date="2025-01-01")
    assert fund.start_date == "2025-01-01"


def test_vwap_anchored_at_start_date():
    # First 40 days are very expensive; after the anchor the price is ~100.
    closes = np.concatenate([[1000.0] * 40, np.full(80, 100.0)])
    df = _frame(closes)
    anchor = int(df["date"].iloc[40])
    result = analyze(df, weights={"levels": 1.0}, start_date=anchor)
    avwap = result.indicators["levels"]["anchored_vwap"]
    assert avwap is not None
    assert avwap < 200  # pre-anchor 1000 prices excluded


def test_base_price_recorded_and_updated(storage):
    snap = PctSnapshot(
        ins_code="X",
        start_date=20250101,
        base_date=20250101,
        base_price=100.0,
        latest_date=20250110,
        latest_price=120.0,
        pct_change=20.0,
        base_source="exact",
    )
    record_base_price(storage, snap)
    stored = storage.get_base_price("X")
    assert stored is not None
    assert stored["base_price"] == 100.0

    snap.base_price = 110.0  # simulate an adjustment change
    record_base_price(storage, snap)
    assert storage.get_base_price("X")["base_price"] == 110.0
