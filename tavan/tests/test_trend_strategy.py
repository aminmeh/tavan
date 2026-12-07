"""Trend strategy: exits only on a trend break, ATR trailing stop, equal-weight sizing,
bubble / no_trend buy filters, cooldown from skills, one score source."""
from __future__ import annotations

import pandas as pd

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.decision import Decision, rule_based_decision
from fund_monitor.agent.guards import GuardContext, apply_guard, effective_limits
from fund_monitor.agent.skills import parse_skill
from fund_monitor.agent.trend import trailing_stop, trend_break, trend_features

UP = {"close": 100.0, "ema20": 95.0, "ema50": 90.0, "adx": 30.0, "atr": 2.0,
      "below_ema20_days": 0, "trend_ok": True, "no_trend": False}


def _snap(trend=None, flow_label="ورود", bubble=None, features=None):
    return {"symbol": "X", "ins_code": "X", "price": 100.0, "close": 100.0,
            "limit_up": 106.0, "limit_down": 94.0, "features": features or {},
            "analysis": {"verdict": "خرید", "score": 30, "data_coverage": 0.9, "signal_confidence": 80.0},
            "flow": {"label": flow_label}, "trend": UP if trend is None else trend, "bubble": bubble}


WALLET = {"cash": 10_000_000, "equity": 10_000_000, "positions_value": 0}
POS = {"quantity": 1000, "avg_cost": 80.0}


def test_winner_is_not_trimmed_on_money_outflow():
    # The old rule halved the position on every day with flow "خروج".
    d = rule_based_decision(_snap(flow_label="خروج"), POS, WALLET, AgentConfig())
    assert d.action == "HOLD"


def test_exit_on_trend_break_only():
    two_days_below = {**UP, "close": 94.0, "below_ema20_days": 2}
    d = rule_based_decision(_snap(trend=two_days_below), POS, WALLET, AgentConfig())
    assert d.action == "SELL" and d.quantity == 1000 and "EMA20" in d.reasons[0]
    one_day_below = {**UP, "close": 94.0, "below_ema20_days": 1}
    assert rule_based_decision(_snap(trend=one_day_below), POS, WALLET, AgentConfig()).action == "HOLD"
    below_ema50 = {**UP, "close": 89.0, "below_ema20_days": 1}
    d = rule_based_decision(_snap(trend=below_ema50), POS, WALLET, AgentConfig())
    assert d.action == "SELL" and "EMA50" in d.reasons[0]


def test_buy_only_in_trend_regime_with_equal_weight_and_atr_stop():
    no = {**UP, "adx": 18.0, "trend_ok": False, "no_trend": True}
    assert rule_based_decision(_snap(trend=no), None, WALLET, AgentConfig()).action == "HOLD"
    wallet = {**WALLET, "target_weight_pct": 12.0}
    d = rule_based_decision(_snap(), None, wallet, AgentConfig())
    assert d.action == "BUY"
    assert d.quantity * d.limit_price <= 10_000_000 * 0.12 + d.limit_price
    assert d.stop_price == d.limit_price - 3 * 2.0  # px - 3 x ATR, on the tick


def test_trailing_stop_never_lowers():
    assert trailing_stop(100.0, 120.0, 4.0, None) == 108.0
    assert trailing_stop(100.0, 110.0, 4.0, 108.0) == 108.0   # would be 98: kept at 108
    assert trailing_stop(100.0, 95.0, 2.0, None) == 94.0      # entry above highest close


def test_trend_features_and_break_on_real_series():
    close = pd.Series([100 + i for i in range(60)] + [150, 149, 148], dtype=float)
    df = pd.DataFrame({"date": range(len(close)), "adj_close": close, "adj_high": close + 1,
                       "adj_low": close - 1})
    f = trend_features(df)
    assert f["ema20"] is not None and f["ema50"] is not None and f["atr"] > 0
    assert trend_break({**f, "close": f["ema50"] - 1}) is not None


def _buy():
    return Decision(fund="X", action="BUY", quantity=1000, confidence=90, limit_price=100.0)


def test_bubble_guard_and_tokens():
    res = apply_guard(_buy(), _snap(bubble=0.07), None, WALLET, AgentConfig(), [], GuardContext())
    assert res.vetoed and "حباب" in res.reasons[-1]
    skill = parse_skill('---\nname: r\ndescription: d\nrules:\n  forbid_buy_when: ["no_trend"]\n---\nx')
    no = {**UP, "adx": 15.0, "trend_ok": False, "no_trend": True}
    # The token itself (composite entry mode, e.g. an LLM decision): the skill vetoes.
    composite = AgentConfig(entry_mode="composite", min_confidence=0)
    res = apply_guard(_buy(), _snap(trend=no), None, WALLET, composite, [skill], GuardContext())
    assert res.vetoed and "no_trend" in res.reasons[-1]
    # Trend entry mode (default): the trend gate vetoes before any token.
    res = apply_guard(_buy(), _snap(trend=no), None, WALLET, AgentConfig(), [skill], GuardContext())
    assert res.vetoed and "رژیم روند نیست" in res.reasons[-1]
    assert not effective_limits(AgentConfig(), [skill])["warnings"]  # both tokens are known


def test_total_exposure_cap():
    wallet = {"cash": 2_000_000, "equity": 10_000_000, "positions_value": 8_500_000}
    res = apply_guard(_buy(), _snap(), None, wallet, AgentConfig(), [], GuardContext())
    assert not res.vetoed and res.decision.quantity * 100.0 <= 10_000_000 * 0.90 - 8_500_000


def test_cooldown_from_skill_is_applied():
    skill = parse_skill("---\nname: r\ndescription: d\nrules:\n  cooldown_cycles: 6\n---\nx")
    assert effective_limits(AgentConfig(stop_cooldown_cycles=3), [skill])["cooldown_cycles"] == 6
    shorter = parse_skill("---\nname: s\ndescription: d\nrules:\n  cooldown_cycles: 1\n---\nx")
    assert effective_limits(AgentConfig(stop_cooldown_cycles=3), [shorter])["cooldown_cycles"] == 3


def _low_conf_snap(trend=None):
    snap = _snap(trend=trend)
    snap["analysis"] = {**snap["analysis"], "signal_confidence": 13.0}
    return snap


def test_trend_entry_ignores_composite_confidence_but_keeps_coverage():
    # signal_confidence 13 < 60 used to veto a trend entry ("اطمینان سیگنال 13 < 60").
    res = apply_guard(_buy(), _low_conf_snap(), None, WALLET, AgentConfig(min_confidence=60), [], GuardContext())
    assert not res.vetoed
    old = AgentConfig(entry_mode="composite", min_confidence=60)
    assert apply_guard(_buy(), _low_conf_snap(), None, WALLET, old, [], GuardContext()).vetoed
    thin = _low_conf_snap()
    thin["analysis"]["data_coverage"] = 0.2
    res = apply_guard(_buy(), thin, None, WALLET, AgentConfig(), [], GuardContext())
    assert res.vetoed and "پوشش داده" in res.reasons[-1]


def test_trend_entry_gate_conditions():
    below_ema20 = {**UP, "close": 94.0}
    res = apply_guard(_buy(), _low_conf_snap(trend=below_ema20), None, WALLET, AgentConfig(), [], GuardContext())
    assert res.vetoed and "EMA20" in res.reasons[-1]
    res = apply_guard(_buy(), _snap(trend={}), None, WALLET, AgentConfig(), [], GuardContext())
    assert res.vetoed


def test_live_cooldown_is_two_trading_days():
    import datetime as dt

    from fund_monitor.agent.engine import trading_days_since

    # Stop on Saturday 2026-11-07; Thu/Fri are not trading days.
    assert trading_days_since(20261107, 20261107) == 0
    assert trading_days_since(20261107, 20261109) == 2   # Mon: still in cooldown (<= 2)
    assert trading_days_since(20261107, 20261110) == 3   # Tue: re-entry allowed
    assert trading_days_since(20261111, 20261114) == 1   # Wed -> Sat skips Thu/Fri
    assert AgentConfig().stop_cooldown_cycles == 2
    assert dt  # imported for symmetry with other tests
