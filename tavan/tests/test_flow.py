"""Money-flow tests: parsing, metrics, edge cases, alerts, signals, storage."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from fund_monitor.analysis import indicators as ind
from fund_monitor.analysis.flow import (
    VERDICT_INFLOW,
    VERDICT_NEUTRAL,
    VERDICT_OUTFLOW,
    analyze_flow,
    rank_by_flow,
)
from fund_monitor.analysis.signals import analyze
from fund_monitor.data.models import ClientType
from fund_monitor.data.provider import parse_client_type_history
from fund_monitor.tracking.flow_alerts import evaluate_flow_alerts, mark_event_fired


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


def test_parse_client_type_fixture(fixtures_dir):
    import json

    payload = json.loads((fixtures_dir / "client_type_ahrom_20261109.json").read_text(encoding="utf-8"))
    ct = parse_client_type_history(payload, "17914401175772326")
    assert ct is not None
    assert ct.date == 20261109
    assert ct.buy_i_volume == 360097370.0
    assert ct.sell_i_volume == 311381308.0
    assert ct.buy_i_count == 7270.0
    assert ct.sell_i_count == 7217.0


def test_parse_client_type_missing():
    assert parse_client_type_history({}, "x") is None
    assert parse_client_type_history({"clientType": None}, "x") is None


def test_parse_client_type_malformed():
    # Missing recDate -> None.
    assert parse_client_type_history({"clientType": {"insCode": "x"}}, "x") is None
    # Non-dict clientType -> None.
    assert parse_client_type_history({"clientType": []}, "x") is None
    # Missing numeric fields default to 0.
    ct = parse_client_type_history({"clientType": {"recDate": 20250101}}, "x")
    assert ct is not None
    assert ct.buy_i_volume == 0.0
    assert ct.sell_n_count == 0.0


def test_net_real_flow_fixture(fixtures_dir):
    import json

    payload = json.loads((fixtures_dir / "client_type_ahrom_20261109.json").read_text(encoding="utf-8"))
    ct = parse_client_type_history(payload, "17914401175772326")
    df = pd.DataFrame([ct.__dict__])
    result = analyze_flow(df)
    assert result.available
    assert result.metrics["net_real_volume"] == pytest.approx(360097370.0 - 311381308.0)
    expected_value = 30313188711104.0 - 26170446230457.0
    assert result.metrics["net_real_value"] == pytest.approx(expected_value)
    expected_power = (360097370.0 / 7270.0) / (311381308.0 / 7217.0)
    assert result.metrics["buyer_power"] == pytest.approx(expected_power, rel=1e-6)
    assert result.verdict in {VERDICT_INFLOW, "ورود قوی پول حقیقی"}


def test_empty_flow_unavailable():
    result = analyze_flow(pd.DataFrame())
    assert result.available is False
    assert result.verdict == VERDICT_NEUTRAL
    assert result.reasons


def test_persistence_and_inflow():
    net = [-10] * 5 + [10] * 5
    df = _client_rows(net)
    result = analyze_flow(df)
    assert result.metrics["persistence_days"] == 5
    assert result.verdict in {VERDICT_INFLOW, "ورود قوی پول حقیقی"}


def test_outflow():
    net = [10] * 5 + [-10] * 5
    df = _client_rows(net)
    result = analyze_flow(df)
    assert result.metrics["persistence_days"] == -5
    assert result.verdict in {VERDICT_OUTFLOW, "خروج قوی پول حقیقی"}


def test_zero_buyers_no_crash():
    df = _client_rows([5, 5, 5])
    df["buy_i_count"] = 0.0
    result = analyze_flow(df)
    assert result.available
    assert result.metrics["buyer_power"] is None


def test_relative_flow_and_zscore_present():
    df = _client_rows([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
    result = analyze_flow(df)
    assert result.metrics["relative_flow"] is not None
    assert "flow_zscore" in result.metrics
    for horizon in (5, 10, 20):
        assert f"net_real_value_{horizon}d" in result.metrics


def test_price_flow_divergence_distribution():
    # Price rising while real flow is negative over the window.
    closes = np.linspace(100, 130, 15)
    price = _price_rows(closes)
    net = [5] * 5 + [-10] * 10
    df = _client_rows(net)
    result = analyze_flow(df, price, divergence_window=10)
    assert result.metrics["price_flow_divergence"] == "distribution"


def test_price_flow_divergence_accumulation():
    # Phase 19: accumulation requires price roughly flat (small band).
    price = _price_rows(np.full(15, 100.0))
    net = [-5] * 5 + [10] * 10
    df = _client_rows(net)
    result = analyze_flow(df, price, divergence_window=10)
    assert result.metrics["price_flow_divergence"] == "accumulation"

    # A large decline with positive flow is NOT accumulation.
    falling = _price_rows(np.linspace(130, 100, 15))
    assert analyze_flow(df, falling, divergence_window=10).metrics["price_flow_divergence"] is None


def test_rank_by_flow():
    df_in = _client_rows([10] * 10)
    df_out = _client_rows([-10] * 10)
    results = {
        "out": analyze_flow(df_out),
        "in": analyze_flow(df_in),
    }
    ranked = rank_by_flow(results)
    assert ranked[0][0] == "in"


def test_storage_client_type(storage):
    items = [
        ClientType("X", 20250101, 100, 10, 1000, 100, 80, 5, 800, 50, 5, 1, 4, 1),
        ClientType("X", 20250102, 120, 10, 1200, 100, 90, 5, 900, 50, 6, 1, 5, 1),
    ]
    assert storage.upsert_client_type("X", items) == 2
    assert storage.upsert_client_type("X", items) == 0
    assert storage.count_client_type("X") == 2
    df = storage.get_client_type_df("X")
    assert list(df["date"]) == [20250101, 20250102]


def test_flow_alerts_cooldown(storage):
    df = _client_rows([10] * 10)
    flow = analyze_flow(df)
    first = evaluate_flow_alerts(storage, "X", flow, 20250110, cooldown_days=3)
    assert first  # at least a streak alert (event, message) pairs
    # Caller commits state only after successful delivery.
    for event_name, _message in first:
        mark_event_fired(storage, "X", event_name, 20250110)
    second = evaluate_flow_alerts(storage, "X", flow, 20250111, cooldown_days=3)
    assert second == []  # cooldown prevents repeat


def test_flow_alerts_unavailable(storage):
    flow = analyze_flow(pd.DataFrame())
    assert evaluate_flow_alerts(storage, "X", flow, 20250110, 3) == []


def test_signals_include_flow_category():
    close = np.linspace(100, 200, 120)
    df = pd.DataFrame(
        {
            "date": np.arange(20250101, 20250101 + 120),
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": np.full(120, 1000.0),
        }
    )
    client = _client_rows([10] * 120)
    result = analyze(df, client_df=client)
    assert "flow" in result.components
    assert result.indicators["flow"]["flow_verdict"]


def test_signals_skip_flow_without_data():
    close = np.linspace(100, 200, 120)
    df = pd.DataFrame(
        {
            "date": np.arange(20250101, 20250101 + 120),
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": np.full(120, 1000.0),
        }
    )
    result = analyze(df)
    assert "flow" in result.skipped


def test_cmf_ad_force_indicators():
    close = pd.Series(np.linspace(10, 20, 60))
    high = close + 1
    low = close - 1
    volume = pd.Series(np.full(60, 1000.0))
    cmf = ind.chaikin_money_flow(high, low, close, volume).dropna()
    assert (cmf >= -1).all() and (cmf <= 1).all()
    ad = ind.accumulation_distribution(high, low, close, volume)
    assert ad.iloc[-1] > ad.iloc[0]  # rising close -> accumulation
    force = ind.force_index(close, volume).dropna()
    assert not force.empty
