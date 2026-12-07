"""Phase 34: live analysis groups, statuses, bubble percentile, order book."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from fund_monitor.config import Config, FundConfig
from fund_monitor.live.analysis import build_live_analysis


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


def _snapshot(price=100.0, bid=100.0, ask=101.0, bid_vol=10.0, ask_vol=20.0):
    return {
        "symbol": "X", "label": "X", "ins_code": "X", "price": price, "close": price,
        "high": price * 1.01, "low": price * 0.99, "ts": "2026-01-01T10:00:00+00:00",
        "book": {
            "bids": [{"price": bid, "volume": bid_vol, "orders": 1}],
            "asks": [{"price": ask, "volume": ask_vol, "orders": 1}],
        },
        "features": {
            "imbalance_1": (bid_vol - ask_vol) / (bid_vol + ask_vol),
            "imbalance_5": (bid_vol - ask_vol) / (bid_vol + ask_vol),
            "spread_pct": (ask - bid) / ((ask + bid) / 2) * 100,
            "thick_sell_wall": False, "buy_queue_at_limit_up": False,
            "sell_queue_at_limit_down": False, "low_confidence": False,
        },
    }


def test_groups_present():
    df = _frame(np.linspace(100, 200, 120))
    fund = FundConfig(symbol="X", ins_code="X", start_date="2025-01-01")
    config = Config.model_validate({})
    result = build_live_analysis(_snapshot(), df, None, None, fund, config)
    assert result["available"] is True
    for group in ("trend", "momentum", "volatility", "volume_flow", "market_specific", "combined"):
        assert group in result
    assert result["trend"]["ema20"] is not None
    assert result["momentum"]["rsi"] is not None
    assert result["volatility"]["atr"] is not None
    assert result["combined"]["verdict"]


def test_order_book_imbalance_and_spread():
    df = _frame(np.linspace(100, 120, 80))
    fund = FundConfig(symbol="X", ins_code="X", start_date="2025-01-01")
    config = Config.model_validate({})
    result = build_live_analysis(_snapshot(bid=100, ask=101, bid_vol=10, ask_vol=20), df, None, None, fund, config)
    market = result["market_specific"]
    assert market["imbalance_1"] == pytest.approx(-1 / 3, rel=1e-3)
    assert market["spread_pct"] == pytest.approx(1 / 100.5 * 100, rel=1e-3)


def test_bubble_percentile_label():
    closes = np.linspace(100, 130, 120)
    df = _frame(closes)
    nav = pd.DataFrame({"date": df["date"], "redeem": np.full(120, 100.0)})
    fund = FundConfig(symbol="X", ins_code="X", start_date="2025-01-01")
    config = Config.model_validate({})
    result = build_live_analysis(_snapshot(price=130), df, nav, None, fund, config)
    market = result["market_specific"]
    assert market["bubble"] == pytest.approx(0.3, rel=1e-2)
    assert market["bubble_label"] == "گران"
    assert market["bubble_percentile"] >= 0.8
    assert market["nav_source"]


def test_vwap_anchored_at_start():
    closes = np.concatenate([[1000.0] * 30, np.full(90, 100.0)])
    df = _frame(closes)
    anchor = int(df["date"].iloc[30])
    fund = FundConfig(symbol="X", ins_code="X", start_date=str(anchor))
    config = Config.model_validate({})
    result = build_live_analysis(_snapshot(price=100), df, None, None, fund, config)
    avwap = result["volume_flow"]["anchored_vwap"]
    assert avwap is not None and avwap < 200


def test_missing_data():
    fund = FundConfig(symbol="X", ins_code="X", start_date="2025-01-01")
    config = Config.model_validate({})
    result = build_live_analysis(_snapshot(), pd.DataFrame(), None, None, fund, config)
    assert result["available"] is False
    assert result["reason"]
