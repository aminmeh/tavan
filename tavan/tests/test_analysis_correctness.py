"""Phase 19: bubble basis, no silent failures, flow z-score/divergence/legal."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from fund_monitor.analysis import signals
from fund_monitor.analysis.flow import analyze_flow
from fund_monitor.analysis.signals import analyze


def _frame(closes, adj=None):
    closes = np.asarray(closes, dtype=float)
    adj = closes if adj is None else np.asarray(adj, dtype=float)
    dates = pd.date_range("2025-01-01", periods=len(closes), freq="D")
    return pd.DataFrame(
        {
            "date": [d.year * 10000 + d.month * 100 + d.day for d in dates],
            "open": closes,
            "high": closes * 1.01,
            "low": closes * 0.99,
            "close": closes,
            "adj_close": adj,
            "adj_high": adj * 1.01,
            "adj_low": adj * 0.99,
            "volume": np.full(len(closes), 1000.0),
        }
    )


def _client_rows(net_values, start=20250101):
    rows = []
    for i, net in enumerate(net_values):
        buy = 100.0 + max(net, 0)
        sell = 100.0 + max(-net, 0)
        rows.append(
            {
                "date": start + i,
                "buy_i_volume": buy * 10,
                "buy_n_volume": 50.0,
                "buy_i_value": buy * 1000,
                "buy_n_value": 5000.0,
                "sell_i_volume": sell * 10,
                "sell_n_volume": 50.0,
                "sell_i_value": sell * 1000,
                "sell_n_value": 5000.0,
                "buy_i_count": 10.0,
                "buy_n_count": 2.0,
                "sell_i_count": 10.0,
                "sell_n_count": 2.0,
            }
        )
    return pd.DataFrame(rows)


def _price_rows(closes, start=20250101):
    closes = np.asarray(closes, dtype=float)
    return pd.DataFrame(
        {
            "date": [start + i for i in range(len(closes))],
            "high": closes * 1.01,
            "low": closes * 0.99,
            "close": closes,
            "volume": np.full(len(closes), 1000.0),
            "value": closes * 1000.0,
        }
    )


def test_bubble_uses_raw_close_not_adjusted():
    closes = np.full(120, 100.0)
    adj = np.full(120, 200.0)  # adjusted differs from raw
    df = _frame(closes, adj=adj)
    nav = pd.DataFrame({"date": df["date"], "redeem": np.full(120, 100.0)})
    result = analyze(df, nav_df=nav, weights={"bubble": 1.0})
    assert result.indicators["bubble"]["bubble"] == pytest.approx(0.0)
    assert result.indicators["bubble"]["nav_source"]


def test_bubble_drops_prices_before_first_nav():
    closes = np.linspace(100, 120, 60)
    df = _frame(closes)
    nav = pd.DataFrame({"date": df["date"].iloc[30:], "redeem": np.full(30, 100.0)})
    result = analyze(df, nav_df=nav, weights={"bubble": 1.0})
    bubble = result.indicators["bubble"]
    # Only price dates with a prior NAV (>= first NAV date) are used.
    assert bubble["bubble_window"] <= 30


def test_analyze_no_silent_failure(monkeypatch):
    df = _frame(np.linspace(100, 200, 120))

    def boom(*args, **kwargs):
        raise ValueError("boom")

    monkeypatch.setattr(signals.ind, "rsi", boom)
    result = analyze(df)
    assert "momentum" in result.skipped_reasons
    assert "boom" in result.skipped_reasons["momentum"]
    assert 0.0 <= result.confidence <= 1.0


def test_confidence_reduced_when_categories_missing():
    df = _frame(np.linspace(100, 200, 120))
    full = analyze(df)
    # No client/flow data -> flow skipped -> lower confidence.
    assert full.confidence < 1.0
    assert "flow" in full.skipped


def test_flow_zscore_excludes_today():
    prior = np.linspace(1.0, 2.0, 60)
    net = list(prior) + [100.0]
    df = _client_rows(net)
    result = analyze_flow(df)
    expected = (100.0 - float(np.mean(prior))) / float(np.std(prior, ddof=0))
    assert result.metrics["flow_zscore"] == pytest.approx(expected, rel=1e-6)


def test_accumulation_requires_small_price_band():
    flat = _price_rows(np.full(15, 100.0))
    net = [-5] * 5 + [10] * 10
    df = _client_rows(net)
    assert analyze_flow(df, flat, divergence_window=10).metrics["price_flow_divergence"] == "accumulation"

    # A big decline with positive flow is NOT accumulation.
    falling = _price_rows(np.linspace(100, 80, 15))
    assert analyze_flow(df, falling, divergence_window=10).metrics["price_flow_divergence"] is None


def test_legal_flow_discounted():
    df = _client_rows([10] * 10)
    # Make legal side clearly positive.
    df["buy_n_value"] = 20000.0
    df["sell_n_value"] = 5000.0
    no_discount = analyze_flow(df, market_maker_discount=0.0)
    discounted = analyze_flow(df, market_maker_discount=0.3)
    assert no_discount.metrics["components"].get("legal_flow", 0.0) == pytest.approx(0.0)
    assert discounted.metrics["components"]["legal_flow"] != 0.0
