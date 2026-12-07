"""Simple strategy variants: signals, next-open execution, no look-ahead, default rule,
backfill / index parsing, live decisions and the live-only bubble guards."""
from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.decision import Decision
from fund_monitor.agent.guards import GuardContext, apply_guard
from fund_monitor.data.backfill import find_total_index, parse_index_history
from fund_monitor.market_rules import MarketRules
from fund_monitor.strategies.live import peer_bubble_warnings, variant_decisions
from fund_monitor.strategies.variants import (
    Universe,
    band_state,
    build_signals,
    choose_default,
    run_portfolio,
    target_weights,
    vol_scale,
)

RULES = MarketRules()


def _dates(n: int, start: dt.date = dt.date(2024, 1, 6)) -> list[int]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() not in (3, 4):
            out.append(d.year * 10000 + d.month * 100 + d.day)
        d += dt.timedelta(days=1)
    return out


def _frame(dates: list[int], closes: list[float], opens: list[float] | None = None) -> pd.DataFrame:
    opens = opens or closes
    df = pd.DataFrame({"date": dates, "open": opens, "high": np.maximum(opens, closes),
                       "low": np.minimum(opens, closes), "close": closes})
    prev = df["close"].shift(1).fillna(df["close"].iloc[0])
    df["lo"], df["hi"] = prev * 0.94, prev * 1.06
    return df


def _universe(frames: dict[str, pd.DataFrame]) -> Universe:
    return Universe(frames=frames, symbols={c: c for c in frames},
                    first_day={c: int(f["date"].iloc[0]) for c, f in frames.items()},
                    eligible_from={c: int(f["date"].iloc[60]) for c, f in frames.items()},
                    dates=sorted({int(d) for f in frames.values() for d in f["date"]}))


def test_band_state_has_hysteresis():
    close = pd.Series([100.0] * 60 + [103.0, 101.0, 99.5, 97.0, 104.0])
    v1 = band_state(close, 0.0).tolist()[60:]
    v2 = band_state(close, 0.02).tolist()[60:]
    assert v1 == [True, True, False, False, True]
    # Band: in above EMA×1.02, stays in until below EMA×0.98.
    assert v2 == [True, True, True, False, True]


def test_buy_and_hold_matches_price_path_after_fees():
    d = _dates(120)
    closes = list(np.linspace(100, 200, 120))
    u = _universe({"A": _frame(d, closes)})
    sig = build_signals(u, "V0")
    start = u.eligible_from["A"]
    r = run_portfolio(u, sig, start, d[-1], RULES, capital=1_000_000.0)
    i = d.index(start)
    # Eligible at the close of its 61st bar (= window start), bought at the NEXT open.
    expected = closes[-1] / closes[i + 1] * (1 / (1 + RULES.fee_buy)) - 1
    assert abs(r["return_pct"] / 100 - expected) < 1e-9
    assert r["curve"]["positions"].iloc[0] == 0
    assert r["trades"] == 1 and r["avg_invested_pct"] > 97   # day 1 is cash (fill at the next open)


def test_locked_open_is_not_filled_and_retried():
    d = _dates(100)
    closes = [100.0] * 100
    opens = list(closes)
    u0 = _universe({"A": _frame(d, closes, opens)})
    start = u0.eligible_from["A"]
    k = d.index(start)
    opens[k + 1] = 106.0                   # the first fill day opens locked at limit-up
    u = _universe({"A": _frame(d, closes, opens)})
    r = run_portfolio(u, build_signals(u, "V0"), start, d[-1], RULES, capital=1_000_000.0)
    assert r["curve"]["positions"].iloc[1] == 0          # not filled on the locked day
    assert r["curve"]["positions"].iloc[2] > 0           # filled on the next open
    assert r["trades"] == 1


def test_no_look_ahead_in_signals_and_execution():
    d = _dates(160)
    rng = np.random.default_rng(1)
    closes = list(100 * np.cumprod(1 + rng.normal(0, 0.03, 160)))
    altered = closes[:120] + [c * 3 for c in closes[120:]]
    u1, u2 = _universe({"A": _frame(d, closes)}), _universe({"A": _frame(d, altered)})
    for v in ("V1", "V2", "V3"):
        s1, s2 = build_signals(u1, v), build_signals(u2, v)
        assert (s1.on.iloc[:120] == s2.on.iloc[:120]).all().all()
        r1 = run_portfolio(u1, s1, u1.eligible_from["A"], d[119], RULES)
        r2 = run_portfolio(u2, s2, u2.eligible_from["A"], d[119], RULES)
        assert r1["return_pct"] == r2["return_pct"]


def test_vol_scale_uses_only_past_values():
    rng = np.random.default_rng(2)
    level = pd.Series(np.cumprod(1 + rng.normal(0, 0.02, 200)))
    a = vol_scale(level)
    b = vol_scale(pd.concat([level.iloc[:150], level.iloc[150:] * np.cumprod(1 + rng.normal(0, 0.2, 50))]))
    assert (a.iloc[:150] == b.iloc[:150]).all()
    assert set(a.unique()) <= {0.5, 1.0}


def test_market_signal_holds_all_eligible_funds_equally():
    d = _dates(130)
    up = list(np.linspace(100, 160, 130))
    u = _universe({"A": _frame(d, up), "B": _frame(d, [x * 2 for x in up])})
    sig = build_signals(u, "V3")
    w = target_weights(sig, d[-1])
    assert w == {"A": 0.5, "B": 0.5}


def test_default_rule():
    def r(full, h1, h2):
        return {"full": {"ret_dd": full}, "first half": {"ret_dd": h1}, "second half": {"ret_dd": h2}}
    res = {"V1": r(5, 1, 2), "V2": r(9, 1.5, 1.9), "V3": r(7, 1.2, 2.5), "V0": r(10, 0.5, 4)}
    assert choose_default(res)[0] == "V3"            # V2 fails the 2nd half, V0 the 1st
    res = {"V1": r(5, 1, 2), "V2": r(9, 0.9, 2.5)}
    assert choose_default(res)[0] == "V1"


def test_index_payload_parsing_and_name_match():
    listing = {"indexB1": [
        {"insCode": "32097828799138957", "lVal30": "شاخص كل", "xDrNivJIdx004": 3100000.5},
        {"insCode": "67130298613737946", "lVal30": "شاخص كل (هم وزن)", "xDrNivJIdx004": 900000.0},
        {"insCode": "1", "lVal30": "شاخص صنعت"}]}
    cands = find_total_index(listing)
    assert [c["ins_code"] for c in cands] == ["32097828799138957"]
    hist = {"indexB2": [{"dEven": 20261110, "xNivInuClMresIbs": 3100000.5, "xNivInuPhMresIbs": 3110000,
                         "xNivInuPbMresIbs": 3050000},
                        {"dEven": 20261109, "xNivInuClMresIbs": 3080000.0},
                        {"dEven": 0, "xNivInuClMresIbs": 5}]}
    rows = parse_index_history(hist)
    assert [r[0] for r in rows] == [20261109, 20261110] and rows[1][1] == 3100000.5


def test_backfill_full_history_and_index(tmp_path):
    from fund_monitor.config import Config
    from fund_monitor.data.backfill import TOTAL_INDEX_KEY, backfill_since_inception
    from fund_monitor.data.models import DailyBar
    from fund_monitor.data.storage import Storage

    days = _dates(30, dt.date(2021, 12, 18))

    class Fake:
        def get_daily_history(self, code):
            return [DailyBar(dd, 100, 101, 99, 100, 100, 100, 0 if i == 0 else 10, 1e6, 5)
                    for i, dd in enumerate(days)]

        def get_adjustments(self, code):
            return []

        def get_index_list(self):
            return {"indexB1": [{"insCode": "32097828799138957", "lVal30": "شاخص كل", "xDrNivJIdx004": 2.0e6}]}

        def get_index_history(self, code):
            return {"indexB2": [{"dEven": dd, "xNivInuClMresIbs": 2.0e6} for dd in days]}

    cfg = Config.model_validate({"app": {"database_path": str(tmp_path / "b.db")},
                                 "funds": [{"symbol": "اهرم", "ins_code": "IC1", "start_date": "1404-06-01"}]})
    with Storage(cfg.app.database_path) as st:
        res = backfill_since_inception(cfg, Fake(), st)
        f = res["funds"][0]
        assert f["rows"] == 30 and f["first_date"] == days[0]
        assert f["first_trading_day"] == days[1]          # the first row had no trades
        assert res["index"]["rows"] == 30 and not res["index"]["problems"]
        assert st.get_meta(TOTAL_INDEX_KEY) == "32097828799138957"
        assert len(st.get_index_df("32097828799138957")) == 30


def _snap(code, price=100.0, bubble=None):
    return {"symbol": code, "ins_code": code, "price": price, "close": price, "bubble": bubble,
            "limit_up": price * 1.06, "limit_down": price * 0.94, "features": {},
            "analysis": {"verdict": "فروش", "score": -50, "data_coverage": 0.9, "signal_confidence": 5.0},
            "trend": {}}


def test_variant_decisions_rebalance_once_and_fix_mismatches():
    cfg = AgentConfig(strategy_mode="V3")
    snaps = {"A": _snap("A"), "B": _snap("B")}
    t = {"as_of": 20261110, "targets": {"A": 0.5, "B": 0.5}, "previous": {}, "switch": True}
    dec = variant_decisions(t, {}, snaps, 1_000_000.0, cfg, applied_as_of=None)
    assert dec["A"].action == "BUY" and dec["A"].quantity == 5000
    # Same signal day already applied and holdings agree: hold.
    pos = {"A": {"quantity": 5000}, "B": {"quantity": 5000}}
    dec = variant_decisions(t, pos, snaps, 1_000_000.0, cfg, applied_as_of=20261110)
    assert dec["A"].action == "HOLD" and dec["B"].action == "HOLD"
    # Signal off but still held (e.g. a locked open yesterday): sell all.
    off = {"as_of": 20261111, "targets": {}, "previous": {}, "switch": False}
    dec = variant_decisions(off, pos, snaps, 1_000_000.0, cfg, applied_as_of=20261110)
    assert dec["A"].action == "SELL" and dec["A"].quantity == 5000


def test_variant_guard_skips_trend_and_composite_gates_keeps_bubble_veto():
    cfg = AgentConfig(strategy_mode="V1")
    buy = Decision(fund="A", action="BUY", quantity=100, limit_price=100.0, order_type="MARKET")
    wallet = {"cash": 1e9, "equity": 1e9, "positions_value": 0}
    res = apply_guard(buy, _snap("A"), None, wallet, cfg, [], GuardContext())
    assert not res.vetoed and res.decision.stop_price is None     # signal is the only entry/exit rule
    res = apply_guard(buy.model_copy(), _snap("A", bubble=0.08), None, wallet, cfg, [], GuardContext())
    assert res.vetoed and "بدون بک‌تست" in res.reasons[-1]
    # Adding to an existing position is not a NEW buy: no bubble veto.
    res = apply_guard(buy.model_copy(), _snap("A", bubble=0.08), {"quantity": 10, "avg_cost": 100.0},
                      wallet, cfg, [], GuardContext())
    assert not res.vetoed
    # V6 keeps its gates.
    assert apply_guard(buy.model_copy(), _snap("A"), None, wallet, AgentConfig(), [], GuardContext()).vetoed


def test_peer_bubble_warning():
    snaps = {c: _snap(c, bubble=b) for c, b in (("A", 0.02), ("B", 0.03), ("C", 0.01), ("D", 0.15))}
    w = peer_bubble_warnings(snaps)
    assert list(w) == ["D"] and "بدون بک‌تست" in w["D"]


def test_live_cycle_in_variant_mode_buys_equal_weight_without_stops(tmp_path):
    from zoneinfo import ZoneInfo

    from fund_monitor.agent.engine import run_cycle
    from fund_monitor.agent.store import AgentStore
    from fund_monitor.config import Config
    from fund_monitor.data.models import DailyBar, Quote
    from fund_monitor.data.storage import Storage

    days = [d for d in _dates(200, dt.date(2026, 4, 1)) if d <= 20261110][-90:]
    assert days[-1] == 20261110
    cfg = Config.model_validate({"app": {"database_path": str(tmp_path / "v.db").replace("\\", "/")},
                                 "funds": [{"symbol": "A", "ins_code": "A", "start_date": "1405-01-01"},
                                           {"symbol": "B", "ins_code": "B", "start_date": "1405-01-01"}]})
    with Storage(cfg.app.database_path) as st:
        for code in ("A", "B"):
            st.upsert_prices(code, [DailyBar(dd, 100 + i, 101 + i, 99 + i, 100 + i, 100 + i, 99 + i, 1e6, 1e9, 50)
                                    for i, dd in enumerate(days)])

    class Market:
        def get_last_price(self, code):
            p = 100.0 + len(days)
            return Quote(code, 20261111, p, p, p - 1, 1.0, p, p, p, 1e6, 1e9, 50,
                         state_code="A ", state_title="مجاز", h_even=100000)

        def get_order_book(self, code):
            p = 100.0 + len(days)
            return {"bestLimits": [{"number": 1, "pMeDem": p - 1, "qTitMeDem": 1e7, "zOrdMeDem": 3,
                                    "pMeOf": p, "qTitMeOf": 1e7, "zOrdMeOf": 3}]}

    agent_cfg = AgentConfig(strategy_mode="V0", max_order_value_pct=100.0, max_position_pct=100.0,
                            max_total_exposure_pct=100.0)
    now = dt.datetime(2026, 11, 11, 10, 0, tzinfo=ZoneInfo("Asia/Tehran"))
    with AgentStore(cfg.app.database_path) as store:
        res = run_cycle(store, cfg, agent_cfg, Market(), now=now)
        buys = [t for t in res["trades"] if t["side"] == "BUY"]
        assert {t["symbol"] for t in buys} == {"A", "B"}, res
        positions = store.list_positions(store.default_session_id)
        assert all(p.get("stop_price") in (None, 0) for p in positions)     # exits by signal only
        # A second cycle the same day trades nothing more.
        res2 = run_cycle(store, cfg, agent_cfg, Market(), now=now + dt.timedelta(minutes=5))
        assert not [t for t in res2["trades"] if t["side"] == "BUY"]
