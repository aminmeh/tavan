"""Agent core tests: money, store, calendar, market, skills, guard, decision, broker."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from fund_monitor.agent.broker import PaperBroker
from fund_monitor.agent.calendar import market_state
from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.decision import (
    Decision,
    DecisionParseError,
    parse_decision,
    rule_based_decision,
)
from fund_monitor.agent.guards import GuardContext, apply_guard
from fund_monitor.agent.market import (
    OrderBook,
    OrderBookLevel,
    order_book_features,
    parse_order_book,
)
from fund_monitor.agent.money import parse_amount_to_rial, rial_to_toman, toman_to_rial
from fund_monitor.agent.skills import build_skills_prompt, parse_skill, skills_hash
from fund_monitor.agent.store import AgentStore

TEHRAN = ZoneInfo("Asia/Tehran")


# -- money -------------------------------------------------------------------
def test_money_conversion():
    assert toman_to_rial(100) == 1000
    assert rial_to_toman(1000) == 100
    assert parse_amount_to_rial("۱,۰۰۰") == 10000
    assert parse_amount_to_rial("1,000") == 10000


# -- store -------------------------------------------------------------------
def test_store_wallet_and_positions(tmp_path):
    with AgentStore(tmp_path / "a.db") as store:
        sid = store.default_session_id
        store.set_cash(sid, 1000)
        store.add_transaction(sid, "initial", 1000)
        store.add_transaction(sid, "deposit", 500)
        store.add_transaction(sid, "withdraw", 200)
        assert store.net_contributions(sid) == 1300
        store.save_position(sid, "X", "X", quantity=10, avg_cost=100)
        assert store.get_position(sid, "X")["quantity"] == 10
        store.add_trade(sid, ins_code="X", symbol="X", side="BUY", quantity=10, price=100)
        assert len(store.list_trades(sid)) == 1


# -- calendar ----------------------------------------------------------------
def _cfg():
    return AgentConfig.model_validate({"market_open": "09:00", "market_close": "12:30", "pre_open_start": "08:45"})


def test_market_state_boundaries():
    cfg = _cfg()
    sat = dt.datetime(2026, 11, 14, tzinfo=TEHRAN)
    assert market_state(cfg, set(), sat.replace(hour=10)) == "open"
    assert market_state(cfg, set(), sat.replace(hour=8, minute=50)) == "pre_open"
    assert market_state(cfg, set(), sat.replace(hour=12, minute=31)) == "after_close"
    assert market_state(cfg, set(), sat.replace(hour=8)) == "closed"


def test_market_state_weekend_and_holiday():
    cfg = _cfg()
    thu = dt.datetime(2026, 11, 12, 10, tzinfo=TEHRAN)
    assert market_state(cfg, set(), thu) == "closed"
    sat = dt.datetime(2026, 11, 14, 10, tzinfo=TEHRAN)
    assert market_state(cfg, {20261114}, sat) == "closed"


# -- market / order book -----------------------------------------------------
def test_parse_order_book_fixture(fixtures_dir):
    import json

    payload = json.loads((fixtures_dir / "bestlimits_ahrom.json").read_text(encoding="utf-8"))
    book = parse_order_book(payload)
    assert book.bids and book.bids[0].price == 89297.0
    assert book.bids[0].volume == 205574.0


def test_order_book_features():
    book = OrderBook(
        bids=[OrderBookLevel(100, 10, 1)],
        asks=[OrderBookLevel(101, 100, 5), OrderBookLevel(102, 5, 1)],
    )
    features = order_book_features(book, 100.5)
    assert features["imbalance_1"] < 0
    assert features["thick_sell_wall"] is True
    assert features["spread_pct"] is not None


def test_buy_queue_at_limit_up():
    book = OrderBook(bids=[OrderBookLevel(100, 500, 3)], asks=[])
    features = order_book_features(book, 100, limit_up=100)
    assert features["buy_queue_at_limit_up"] is True


# -- skills ------------------------------------------------------------------
def test_parse_skill_and_prompt():
    text = """---
name: test-skill
description: d
enabled: true
rules:
  max_position_pct: 10
  forbid_buy_when: ["thick_sell_wall"]
---
Body text here.
"""
    skill = parse_skill(text)
    assert skill.name == "test-skill"
    assert skill.rules["max_position_pct"] == 10
    prompt = build_skills_prompt([skill])
    assert "test-skill" in prompt
    assert "mandatory" in prompt.lower()
    assert skills_hash([skill]) == skills_hash([skill])


# -- guard -------------------------------------------------------------------
def _snap(verdict="خرید قوی", score=40, confidence=0.9, features=None, signal_confidence=80.0):
    return {
        "symbol": "X", "ins_code": "X", "price": 100.0, "close": 100.0,
        "limit_up": 104.0, "limit_down": 96.0,
        "features": features or {},
        "analysis": {
            "verdict": verdict, "score": score, "confidence": confidence,
            "data_coverage": confidence, "signal_confidence": signal_confidence,
        },
        "flow": {"label": "ورود"},
        # Trend inputs the rule-based strategy now requires (an established uptrend).
        "trend": {"close": 100.0, "ema20": 95.0, "ema50": 90.0, "adx": 30.0, "atr": 2.0,
                  "below_ema20_days": 0, "trend_ok": True, "no_trend": False},
    }


def _wallet(cash=10_000_000):
    return {"cash": cash, "equity": cash, "positions_value": 0}


def test_guard_veto_market_closed():
    cfg = AgentConfig()
    result = apply_guard(
        Decision(fund="X", action="BUY", quantity=10, confidence=90),
        _snap(), None, _wallet(), cfg, [], GuardContext(market_open=False),
    )
    assert result.vetoed


def test_guard_veto_stale_and_low_confidence():
    cfg = AgentConfig()
    stale = apply_guard(Decision(fund="X", action="BUY", quantity=10, confidence=90),
                        _snap(), None, _wallet(), cfg, [], GuardContext(stale=True))
    assert stale.vetoed
    # The composite-confidence veto exists only in composite entry mode; trend entries
    # are gated by the trend conditions (see test_trend_strategy).
    low = apply_guard(Decision(fund="X", action="BUY", quantity=10, confidence=90),
                      _snap(signal_confidence=10), None, _wallet(),
                      AgentConfig(entry_mode="composite"), [], GuardContext())
    assert low.vetoed


def test_guard_veto_low_data_coverage():
    cfg = AgentConfig()
    low = apply_guard(Decision(fund="X", action="BUY", quantity=10, confidence=90),
                      _snap(confidence=0.1), None, _wallet(), cfg, [], GuardContext())
    assert low.vetoed


def test_guard_exit_not_blocked_by_low_confidence():
    cfg = AgentConfig()
    wallet = _wallet()
    position = {"quantity": 50, "avg_cost": 100.0}
    res = apply_guard(Decision(fund="X", action="SELL", quantity=50, confidence=5),
                      _snap(signal_confidence=1), position, wallet, cfg, [],
                      GuardContext(trades_today=999))
    assert not res.vetoed


def test_guard_no_shorting():
    cfg = AgentConfig()
    result = apply_guard(Decision(fund="X", action="SELL", quantity=10, confidence=90),
                         _snap(), None, _wallet(), cfg, [], GuardContext())
    assert result.vetoed


def test_guard_shrinks_buy_and_adds_stop():
    cfg = AgentConfig.model_validate({"max_order_value_pct": 10, "max_position_pct": 20})
    result = apply_guard(
        Decision(fund="X", action="BUY", quantity=100000, confidence=90),
        _snap(), None, _wallet(10_000_000), cfg, [], GuardContext(),
    )
    assert not result.vetoed
    # 10% of 10,000,000 = 1,000,000 / 100 = 10,000 units max.
    assert result.decision.quantity == 10_000
    assert result.decision.stop_price is not None


def test_guard_skill_forbids_buy():
    cfg = AgentConfig.model_validate({})
    skill = parse_skill(
        "---\nname: s\ndescription: d\nrules:\n  forbid_buy_when: [\"thick_sell_wall\"]\n---\nx"
    )
    result = apply_guard(
        Decision(fund="X", action="BUY", quantity=10, confidence=90),
        _snap(features={"thick_sell_wall": True}), None, _wallet(), cfg, [skill], GuardContext(),
    )
    assert result.vetoed
    assert "s" in result.skills_applied


def test_guard_skill_cannot_loosen():
    cfg = AgentConfig.model_validate({"max_position_pct": 20, "max_order_value_pct": 100})
    skill = parse_skill("---\nname: loose\ndescription: d\nrules:\n  max_position_pct: 90\n---\nx")
    result = apply_guard(
        Decision(fund="X", action="BUY", quantity=100000, confidence=90),
        _snap(), None, _wallet(10_000_000), cfg, [skill], GuardContext(),
    )
    # Effective max position stays 20% -> 20,000 units at price 100.
    assert result.decision.quantity <= 20_000


def test_guard_ta_disagreement():
    cfg = AgentConfig.model_validate({"require_ta_agreement": True})
    result = apply_guard(
        Decision(fund="X", action="BUY", quantity=10, confidence=90),
        _snap(verdict="فروش قوی", score=-40), None, _wallet(), cfg, [], GuardContext(),
    )
    assert result.vetoed


# -- decision ----------------------------------------------------------------
def test_parse_decision_with_fences():
    text = '```json\n{"fund":"X","action":"BUY","quantity":5,"confidence":70}\n```'
    d = parse_decision(text, "X")
    assert d.action == "BUY" and d.quantity == 5


def test_parse_decision_invalid():
    with pytest.raises(DecisionParseError):
        parse_decision("not json", "X")


def test_rule_based_buy():
    cfg = AgentConfig.model_validate({"min_confidence": 50, "max_order_value_pct": 10})
    d = rule_based_decision(_snap(), None, _wallet(), cfg)
    assert d.action == "BUY"
    assert d.quantity and d.quantity > 0
    assert d.stop_price is not None


def test_rule_based_hold_on_wall():
    cfg = AgentConfig()
    d = rule_based_decision(_snap(features={"thick_sell_wall": True}), None, _wallet(), cfg)
    assert d.action == "HOLD"


# -- broker ------------------------------------------------------------------
def _book_snap(asks=None, bids=None, price=100.0, low=None):
    return {
        "ins_code": "X", "symbol": "X", "price": price, "close": price,
        "low": low if low is not None else price,
        "limit_up": price * 1.04, "limit_down": price * 0.96,
        "book": {
            "asks": [{"price": p, "volume": v, "orders": 1} for p, v in (asks or [])],
            "bids": [{"price": p, "volume": v, "orders": 1} for p, v in (bids or [])],
        },
    }


def test_broker_market_buy_walks_levels(tmp_path):
    cfg = AgentConfig.model_validate({"fee_buy_pct": 0.0, "fee_sell_pct": 0.0, "sell_tax_pct": 0.0})
    with AgentStore(tmp_path / "b.db") as store:
        broker = PaperBroker(store, cfg)
        broker.set_initial_capital(1_000_000)
        trades = broker.submit(_book_snap(asks=[(100, 10), (101, 10)]), "BUY", "MARKET", 15, None)["trades"]
        assert trades and trades[0]["quantity"] == 15
        assert trades[0]["price"] == pytest.approx((10 * 100 + 5 * 101) / 15)
        pos = store.get_position(store.default_session_id, "X")
        assert pos["quantity"] == 15


def test_broker_fees_and_realized_pnl(tmp_path):
    cfg = AgentConfig.model_validate({"fee_buy_pct": 0.001, "fee_sell_pct": 0.001, "sell_tax_pct": 0.0})
    with AgentStore(tmp_path / "c.db") as store:
        broker = PaperBroker(store, cfg)
        broker.set_initial_capital(1_000_000)
        broker.submit(_book_snap(asks=[(100, 10)]), "BUY", "MARKET", 10, None)
        trades = broker.submit(_book_snap(bids=[(110, 10)], price=110), "SELL", "MARKET", 10, None)["trades"]
        assert trades and trades[0]["realized_pnl"] > 0


def test_broker_never_negative_cash(tmp_path):
    cfg = AgentConfig()
    with AgentStore(tmp_path / "d.db") as store:
        broker = PaperBroker(store, cfg)
        broker.set_initial_capital(1000)
        trades = broker.submit(_book_snap(asks=[(100, 1000)]), "BUY", "MARKET", 1000, None)["trades"]
        assert broker.cash() >= 0
        assert sum(t["quantity"] for t in trades) <= 10


def test_broker_limit_order_rests_then_fills(tmp_path):
    cfg = AgentConfig()
    with AgentStore(tmp_path / "e.db") as store:
        broker = PaperBroker(store, cfg)
        broker.set_initial_capital(1_000_000)
        # Limit 99, asks at 100 -> no fill, order rests.
        result = broker.submit(_book_snap(asks=[(100, 10)]), "BUY", "LIMIT", 5, 99)
        assert result["trades"] == []
        assert result["status"] == "NONE"
        assert len(store.list_open_orders(store.default_session_id)) == 1
        # Next snapshot asks at 98 -> fills.
        filled = broker.process_open_orders({"X": _book_snap(asks=[(98, 10)])})
        assert filled and filled[0]["quantity"] == 5


def test_broker_stop_trigger(tmp_path):
    cfg = AgentConfig()
    with AgentStore(tmp_path / "f.db") as store:
        broker = PaperBroker(store, cfg)
        broker.set_initial_capital(1_000_000)
        broker.submit(_book_snap(asks=[(100, 10)]), "BUY", "MARKET", 10, None, stop_price=95)
        snap = _book_snap(bids=[(90, 10)], price=90, low=90)
        trades = broker.check_stops({"X": snap})
        assert trades
        assert store.get_position(store.default_session_id, "X") is None


def test_broker_withdraw_rejected(tmp_path):
    cfg = AgentConfig()
    with AgentStore(tmp_path / "g.db") as store:
        broker = PaperBroker(store, cfg)
        broker.set_initial_capital(1000)
        assert broker.withdraw(5000) is False
        assert broker.withdraw(500) is True
