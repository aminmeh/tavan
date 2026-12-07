"""Simulation: ins-code resolution, no look-ahead, next-open fills, shared wallet, epochs."""
from __future__ import annotations

import datetime as dt
import math
import sqlite3

import pytest

from fund_monitor.agent.broker import PaperBroker
from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.reports import compute_metrics
from fund_monitor.agent.simulate import bar_ts, simulate
from fund_monitor.agent.store import AgentStore
from fund_monitor.config import Config, FundConfig
from fund_monitor.data.funds import FundRepository
from fund_monitor.data.models import ClientType, DailyBar, NavInfo
from fund_monitor.data.storage import Storage
from fund_monitor.market_rules import MarketRules, band

RULES = MarketRules()


def _dates(n: int, start: dt.date = dt.date(2026, 1, 3)) -> list[int]:
    out, day = [], start
    while len(out) < n:
        if day.weekday() not in (3, 4):  # Thu/Fri closed
            out.append(day.year * 10000 + day.month * 100 + day.day)
        day += dt.timedelta(days=1)
    return out


def _series(n: int, *, drift: float = 0.012, start: float = 10_000.0, phase: float = 0.0) -> list[DailyBar]:
    """Synthetic bars that respect the ±6 % band (open/high/low/close inside it)."""
    bars: list[DailyBar] = []
    prev = start
    for i, date in enumerate(_dates(n)):
        lo, hi = band(prev, RULES, date=date)  # the band in force on that day
        r = drift + 0.008 * math.sin(i / 3.0 + phase)
        close = float(min(max(round(prev * (1 + r)), lo + 1), hi - 1))
        open_ = float(min(max(round(prev * (1 + r / 3)), lo + 1), hi - 1))
        high = float(min(max(open_, close) + 30, hi))
        low = float(max(min(open_, close) - 30, lo))
        vol = 5_000_000.0 + 50_000.0 * i
        bars.append(DailyBar(date=date, open=open_, high=high, low=low, close=close, last=close,
                             prev_close=float(prev), volume=vol, value=vol * close, trades=500.0))
        prev = close
    return bars


def _config(tmp_path, symbols: list[str], *, with_ins_code: bool = True) -> Config:
    funds = [
        {"symbol": s, "start_date": "2026-01-03", **({"ins_code": f"IC{s}"} if with_ins_code else {})}
        for s in symbols
    ]
    return Config.model_validate(
        {"app": {"database_path": str(tmp_path / "sim.db").replace("\\", "/")}, "funds": funds}
    )


def _write(config: Config, data: dict[str, list[DailyBar]]) -> None:
    """Prices plus the NAV and money-flow history a real fund has stored.

    Without NAV/flow rows the analysis has low data coverage and every BUY is
    (correctly) held back, so the fixture provides them.
    """
    with Storage(config.app.database_path) as storage:
        for code, bars in data.items():
            storage.upsert_prices(code, bars)
            for b in bars:
                storage.upsert_nav(code, NavInfo(code, b.date, b.close * 0.99, b.close * 1.0))
            storage.upsert_client_type(code, [
                ClientType(code, b.date, buy_i_volume=b.volume * 0.7, buy_n_volume=b.volume * 0.3,
                           buy_i_value=b.value * 0.7, buy_n_value=b.value * 0.3,
                           sell_i_volume=b.volume * 0.5, sell_n_volume=b.volume * 0.5,
                           sell_i_value=b.value * 0.5, sell_n_value=b.value * 0.5,
                           buy_i_count=400.0, buy_n_count=5.0, sell_i_count=300.0, sell_n_count=8.0)
                for b in bars
            ])


def _cfg() -> AgentConfig:
    return AgentConfig()


def _orders(db: str, session_id: int) -> list[dict]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM paper_orders WHERE session_id = ? ORDER BY id", (session_id,))]
    finally:
        conn.close()


def _first_buy_order_date(result: dict, db: str) -> int:
    for order in _orders(db, result["session_id"]):
        if order["side"] == "BUY":
            return int(order["created_at"][:10].replace("-", ""))
    raise AssertionError(f"no BUY order placed; funnel={result['funnel']}")


# -- tests -------------------------------------------------------------------
def test_sim_resolves_ins_codes(tmp_path):
    config = _config(tmp_path, ["AAA"], with_ins_code=False)
    assert config.funds[0].ins_code is None
    _write(config, {"ICAAA": _series(100)})
    with Storage(config.app.database_path) as storage:
        FundRepository(storage).add(FundConfig(symbol="AAA", ins_code="ICAAA", start_date="2026-01-03"))
    dates = _dates(100)
    result = simulate(config, _cfg(), date_from=dates[40], date_to=dates[-1])
    assert result["funds"] == ["AAA"]
    assert result["trades"] > 0, result["funnel"]


def test_sim_no_lookahead(tmp_path):
    base = _series(90)
    dates = _dates(90)
    d = 70  # decision day under test
    spiked = list(base)
    nxt = base[d + 1]
    lo, hi = band(base[d].close, RULES, date=nxt.date)
    spiked[d + 1] = DailyBar(date=nxt.date, open=hi, high=hi, low=hi, close=hi, last=hi,
                             prev_close=base[d].close, volume=nxt.volume * 50, value=0.0, trades=1.0)

    placed = []
    for name, bars in (("a", base), ("b", spiked)):
        cfg_dir = tmp_path / name
        cfg_dir.mkdir()
        config = _config(cfg_dir, ["AAA"])
        _write(config, {"ICAAA": bars})
        result = simulate(config, _cfg(), date_from=dates[40], date_to=dates[d + 1])
        on_d = [
            (o["side"], o["quantity"], o["limit_price"], o["stop_price"])
            for o in _orders(config.app.database_path, result["session_id"])
            if o["created_at"] <= bar_ts(dates[d])
        ]
        placed.append(on_d)
    assert placed[0], "expected at least one order up to day d"
    assert placed[0] == placed[1]


def test_sim_next_open_fill(tmp_path):
    bars = _series(90)
    dates = _dates(90)
    (tmp_path / "x").mkdir()
    config = _config(tmp_path / "x", ["AAA"])
    _write(config, {"ICAAA": bars})
    result = simulate(config, _cfg(), date_from=dates[40], date_to=dates[-1])
    d0 = _first_buy_order_date(result, config.app.database_path)
    i0 = dates.index(d0)
    first_buy = next(t for t in result["trade_list"] if t["side"] == "BUY")
    # Ordered at the close of d0, filled at the OPEN of the next trading day.
    assert first_buy["ts"] == bar_ts(dates[i0 + 1], "09:00")
    assert first_buy["price"] == bars[i0 + 1].open

    # Same history, but the next day opens (and stays) locked at limit-up.
    locked = list(bars)
    nxt = bars[i0 + 1]
    _, hi = band(bars[i0].close, RULES, date=nxt.date)
    locked[i0 + 1] = DailyBar(date=nxt.date, open=hi, high=hi, low=hi, close=hi, last=hi,
                              prev_close=bars[i0].close, volume=nxt.volume, value=0.0, trades=1.0)
    (tmp_path / "y").mkdir()
    config2 = _config(tmp_path / "y", ["AAA"])
    _write(config2, {"ICAAA": locked})
    result2 = simulate(config2, _cfg(), date_from=dates[40], date_to=dates[i0 + 1])
    assert result2["funnel"].get("no_fill_locked_open", 0) >= 1
    assert not any(t["ts"].startswith(bar_ts(dates[i0 + 1])[:10]) for t in result2["trade_list"])
    assert any(n["event"] == "no_fill_locked_open" and n["date"] == dates[i0 + 1] for n in result2["notes"])


def test_sim_trades_on_uptrend(tmp_path):
    bars = _series(100)
    dates = _dates(100)
    config = _config(tmp_path, ["AAA"])
    _write(config, {"ICAAA": bars})
    result = simulate(config, _cfg(), date_from=dates[40], date_to=dates[-1], capital_toman=100_000_000)
    assert result["trades"] > 0, result["funnel"]
    assert result["funnel"]["bars"] == 60

    # Equity reconciles: cash from the trade list, positions at the last close.
    cash = 100_000_000 * 10.0
    qty = 0.0
    for t in result["trade_list"]:
        value = t["quantity"] * t["price"]
        if t["side"] == "BUY":
            cash -= value + t["fee"]
            qty += t["quantity"]
        else:
            cash += value - t["fee"]
            qty -= t["quantity"]
        assert cash >= -1e-6 and qty >= -1e-9
    equity = cash + qty * bars[-1].close
    assert result["cash_rial"] == pytest.approx(cash)
    assert result["equity_rial"] == pytest.approx(equity)
    assert result["equity_curve"][-1]["equity"] == pytest.approx(equity)
    assert result["equity_curve"][-1]["ts"] == bar_ts(dates[-1])
    assert result["fees"] == pytest.approx(sum(t["fee"] for t in result["trade_list"]))


def test_sim_chronological_wallet(tmp_path):
    config = _config(tmp_path, ["AAA", "BBB"])
    _write(config, {"ICAAA": _series(100), "ICBBB": _series(100, drift=0.014, start=7_000.0, phase=1.0)})
    dates = _dates(100)
    # Small capital so the two funds really compete for cash.
    result = simulate(config, _cfg(), date_from=dates[40], date_to=dates[-1], capital_toman=2_000_000)
    assert result["trades"] > 0, result["funnel"]
    assert {t["symbol"] for t in result["trade_list"]} == {"AAA", "BBB"}
    stamps = [t["ts"] for t in result["trade_list"]]
    assert stamps == sorted(stamps), "trades must be in date order across funds"
    curve = result["equity_curve"]
    assert [r["ts"] for r in curve] == [bar_ts(d) for d in dates[40:]]
    assert all(r["cash"] >= -1e-6 for r in curve)


def test_metrics_epoch_only(tmp_path):
    with AgentStore(tmp_path / "m.db") as store:
        sid = store.default_session_id
        broker = PaperBroker(store, AgentConfig(), sid)
        broker.reset(1_000_000)
        store.add_trade(sid, ins_code="X", symbol="X", side="BUY", quantity=10, price=100, fee=1)
        store.add_trade(sid, ins_code="X", symbol="X", side="SELL", quantity=10, price=50,
                        fee=1, realized_pnl=-502)
        store.add_equity(sid, 999_000, 0, 999_000)
        broker.reset(2_000_000)
        store.add_trade(sid, ins_code="Y", symbol="Y", side="BUY", quantity=10, price=100, fee=1)
        store.add_trade(sid, ins_code="Y", symbol="Y", side="SELL", quantity=10, price=150,
                        fee=1, realized_pnl=498)
        m = compute_metrics(store, sid)
        assert m["trades"] == 2
        assert m["win_rate_pct"] == pytest.approx(100.0)
        assert m["realized_pnl_rial"] == pytest.approx(498)
        assert m["net_contributions_rial"] == pytest.approx(2_000_000)


def test_stop_does_not_fill_when_locked_limit_down(tmp_path):
    with AgentStore(tmp_path / "s.db") as store:
        sid = store.default_session_id
        broker = PaperBroker(store, AgentConfig(), sid)
        broker.reset(1_000_000)
        store.save_position(sid, "X", "X", quantity=10, avg_cost=100.0, stop_price=95.0)
        lo, hi = band(100.0, RULES)
        # Whole day locked at limit-down: no buyers, the stop cannot fill.
        assert broker.check_stops_bar("X", lo, open_price=lo, high=lo, lo=lo, hi=hi) == []
        assert broker.last_stop_reason == "stop_locked"
        assert store.get_position(sid, "X")["quantity"] == 10
        # Gap below the stop on a normal day fills at the open, not at the stop.
        trades = broker.check_stops_bar("X", 93.0, open_price=94.0, high=99.0, lo=lo, hi=hi)
        assert trades and trades[0]["price"] == 94.0
