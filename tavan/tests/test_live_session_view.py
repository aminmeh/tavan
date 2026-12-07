"""Market-open view (synthetic session 1405-08-23 09:04): queue state, V1 status with the
live price, live bubble with the NAV date, peer tag, sell-off banner, and on the detail
page a separate live block with sources (no live order book mixed into the daily block)."""
from __future__ import annotations

import datetime as dt
import json
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from fund_monitor.config import Config
from fund_monitor.data.models import DailyBar, NavInfo, Quote
from fund_monitor.data.storage import Storage
from fund_monitor.live import analysis as live_analysis
from fund_monitor.live.scheduler import run_live_refresh
from fund_monitor.live.strategy_view import (
    EMA_ALPHA,
    peer_tag,
    queue_state,
    v1_live_status,
)
from fund_monitor.web.app import create_app

TEHRAN = ZoneInfo("Asia/Tehran")
SESSION = dt.datetime(2026, 11, 14, 9, 4, tzinfo=TEHRAN)     # Saturday 1405-08-23 09:04
LAST_DAILY = 20261111                                          # Wednesday 1405-08-20
CODES = {"اهرم": "IC1", "توان": "IC2", "شتاب": "IC3", "نارنج اهرم": "IC4", "پیشران": "IC5"}
NAV = {"IC1": 1.0, "IC2": 1.02, "IC3": 0.98, "IC4": 1.0808, "IC5": 0.9122}   # NAV / last close


def _days(n: int) -> list[int]:
    out, d = [], dt.date(2026, 11, 11)
    while len(out) < n:
        if d.weekday() not in (3, 4):
            out.append(d.year * 10000 + d.month * 100 + d.day)
        d -= dt.timedelta(days=1)
    return sorted(out)


def _last_close(code: str) -> float:
    return 10000.0 + 100 * (int(code[-1]) - 1) + 79 * 50


class SellOff:
    """Every fund opens and trades at −6 %, sell queue at the lower limit (no bids)."""

    def __init__(self, *_a, **_k):
        pass

    def get_last_price(self, code):
        prev = _last_close(code)
        p = round(prev * 0.94)
        return Quote(code, 20261114, p, p, prev, p - prev, p, p, p, 1e6, 1e9, 100,
                     state_code="A ", state_title="مجاز", h_even=90400)

    def get_order_book(self, code):
        p = round(_last_close(code) * 0.94)
        return {"bestLimits": [{"number": 1, "pMeDem": 0, "qTitMeDem": 0, "zOrdMeDem": 0,
                                "pMeOf": p, "qTitMeOf": 5e6, "zOrdMeOf": 300}]}

    def close(self):
        pass


@pytest.fixture()
def session_db(tmp_path):
    funds = [{"symbol": s, "ins_code": c, "start_date": "1405-01-01"} for s, c in CODES.items()]
    cfg = Config.model_validate({"app": {"database_path": str(tmp_path / "s.db").replace("\\", "/")},
                                 "funds": funds})
    days = _days(80)
    with Storage(cfg.app.database_path) as st:
        for code in CODES.values():
            base = 10000.0 + 100 * (int(code[-1]) - 1)
            st.upsert_prices(code, [DailyBar(d, base + 50 * i - 20, base + 50 * i + 30, base + 50 * i - 40,
                                             base + 50 * i, base + 50 * i, base + 50 * i - 50, 1e6, 1e9, 100)
                                    for i, d in enumerate(days)])
            st.upsert_nav(code, NavInfo(code, LAST_DAILY, _last_close(code) * NAV[code], 0.0))
            # This morning's order book stored by update_all (09:00), with the 08-20 prices.
            st.upsert_market_state(code, d_even=20261114, h_even=90000, updated_at="2026-11-14T05:30:00+00:00",
                                   book_json=json.dumps({"bestLimits": [{"pMeDem": 1, "qTitMeDem": 9e6,
                                                                         "pMeOf": 2, "qTitMeOf": 1e6}]}))
    res = run_live_refresh(cfg, provider_factory=SellOff, now=SESSION)
    assert res["funds"] == 5, res
    return cfg


def test_helpers():
    assert queue_state({"sell_queue_at_limit_down": True}) == "صف فروش"
    assert queue_state({"buy_queue_at_limit_up": True}) == "صف خرید"
    assert queue_state({"imbalance_1": 0.2, "best_bid": 1.0}) == "عادی"
    v = v1_live_status(94.0, 90.0, 2.0, provisional=True)
    level = 90.0 + EMA_ALPHA * (94.0 - 90.0)
    assert v["level"] == round(level) and v["state"] == "نگه‌دار"
    assert v["text"] == f"نگه‌دار · تا خروج −{abs(level / 94.0 - 1) * 100:.1f}%"
    assert v1_live_status(89.0, 90.0, 2.0, provisional=False)["text"] == "زیر سطح خروج (فروش در صورت پایانی)"
    assert v1_live_status(91.0, 90.0, 2.0, provisional=False)["state"] == "نزدیک خروج"
    assert peer_tag(-13.6, [-8.0, -7.5, -9.0])[0] == "ارزان‌تر از هم‌گروه‌ها"
    assert peer_tag(6.5, [-8.0, -7.5, -9.0])[0] == "گران‌تر از هم‌گروه‌ها"


def test_board_during_a_sell_off(session_db):
    client = TestClient(create_app(session_db, config_path="c.yaml", start_schedulers=False))
    d = client.get("/api/live").json()
    rows = {r["fund"]: r for r in d["rows"]}
    assert d["selloff"]["show"] and d["selloff"]["count"] == 5
    for sym, code in CODES.items():
        r = rows[sym]
        price = round(_last_close(code) * 0.94)
        assert r["queue_state"] == "صف فروش"
        assert r["signal_as_of"] == "1405-08-20"
        # Live bubble: live price / NAV of 08-20 − 1, not the 08-20 bubble.
        nav = _last_close(code) * NAV[code]
        assert abs(r["bubble"] - (price / nav - 1)) < 1e-9 and r["nav_date"] == "1405-08-20"
        assert r["bubble_tag"] in ("گران‌تر از هم‌گروه‌ها", "هم‌سطح", "ارزان‌تر از هم‌گروه‌ها")
        assert "میانهٔ" in r["bubble_tooltip"]
        assert r["v1"]["provisional"] is True and r["v1"]["text"]
    # نارنج (NAV above price) is cheaper than its peers, پیشران (positive bubble) dearer.
    assert rows["نارنج اهرم"]["bubble_tag"] == "ارزان‌تر از هم‌گروه‌ها"
    assert rows["پیشران"]["bubble_tag"] == "گران‌تر از هم‌گروه‌ها"


def test_detail_has_live_block_and_never_mixes_sources(session_db, monkeypatch):
    monkeypatch.setattr(live_analysis, "_utcnow", lambda: SESSION.astimezone(dt.UTC) + dt.timedelta(minutes=1))
    client = TestClient(create_app(session_db, config_path="c.yaml", start_schedulers=False))
    a = client.get("/api/funds/اهرم/analysis").json()["analysis"]
    assert a["sources"]["daily"] == "پایانی 1405-08-20"
    assert a["sources"]["live"] == "زنده 09:04"
    assert a["sources"]["order_book"] == "دفتر سفارش زنده 09:04"
    live = a["live"]
    assert live["queue_state"] == "صف فروش" and round(live["change_pct"], 1) == -6.0
    assert live["last_trade"] == round(_last_close("IC1") * 0.94)
    assert live["v1"]["text"]
    # The daily block does not carry this morning's book with the 08-20 prices.
    m = a["market_specific"]
    assert m["imbalance_1"] is None and not m["bids"] and "هم‌منبع نیست" in m["book_note"]
    assert all(a[k]["source"] == "پایانی 1405-08-20" for k in ("trend", "momentum", "combined"))
    assert a["current"]["live_price"] == live["last_trade"] and a["current"]["live_time"] == "09:04"


def test_no_live_price_means_no_live_book(session_db, monkeypatch):
    # After the session (market closed): no live block, so no live order book anywhere.
    monkeypatch.setattr(live_analysis, "_utcnow", lambda: dt.datetime(2026, 11, 14, 13, 0, tzinfo=TEHRAN).astimezone(dt.UTC))
    client = TestClient(create_app(session_db, config_path="c.yaml", start_schedulers=False))
    a = client.get("/api/funds/اهرم/analysis").json()["analysis"]
    assert a["live"] is None and a["sources"]["live"] is None and a["sources"]["order_book"] is None
    assert a["market_specific"]["imbalance_1"] is None
