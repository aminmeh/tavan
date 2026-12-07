"""Live board and daily dashboard agree after update_all; freshness is decided at read time."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from fund_monitor.config import Config
from fund_monitor.data.models import ClientType, DailyBar, NavInfo, Quote
from fund_monitor.data.provider import MarketDataProvider
from fund_monitor.data.storage import Storage
from fund_monitor.data.update import update_all
from fund_monitor.live.store import LiveStore
from fund_monitor.live.web import freshness
from fund_monitor.web.app import create_app

TEHRAN = ZoneInfo("Asia/Tehran")
AFTER_CLOSE = dt.datetime(2026, 11, 11, 15, 0, tzinfo=TEHRAN)  # Wednesday 1405-08-20, market closed


def _days(n: int, last: dt.date = dt.date(2026, 11, 11)) -> list[int]:
    out, day = [], last
    while len(out) < n:
        if day.weekday() not in (3, 4):
            out.append(day.year * 10000 + day.month * 100 + day.day)
        day -= dt.timedelta(days=1)
    return sorted(out)


class ClosedMarketProvider(MarketDataProvider):
    """TSETMC after the close: daily list, closing info (pClosing != pDrCotVal), NAV, flow."""

    def __init__(self, start: dict[str, float]):
        self.start = start
        self.request_count = 0
        self.days = _days(80)

    def _bars(self, ins_code: str) -> list[DailyBar]:
        prev = self.start[ins_code]
        bars = []
        for i, d in enumerate(self.days):
            close = round(prev * (1.012 if i % 3 else 0.993))
            bars.append(DailyBar(d, prev, max(prev, close) + 20, min(prev, close) - 20,
                                 close, close + 7, prev, 1e6 + i, 1e9, 100))
            prev = close
        return bars

    def search_instruments(self, term):
        return []

    def get_daily_history(self, ins_code):
        self.request_count += 1
        return self._bars(ins_code)

    def get_last_price(self, ins_code):
        self.request_count += 1
        last = self._bars(ins_code)[-1]
        # pClosing = official close, pDrCotVal = last trade (deliberately different).
        return Quote(ins_code, last.date, last.last, last.close, last.prev_close, last.close - last.prev_close,
                     last.open, last.high, last.low, last.volume, last.value, last.trades,
                     state_code="A ", state_title="مجاز", h_even=150000)

    def get_adjustments(self, ins_code):
        self.request_count += 1
        return []

    def get_share_changes(self, ins_code):
        self.request_count += 1
        return []

    def get_nav(self, ins_code):
        self.request_count += 1
        return NavInfo(ins_code, self.days[-1], self._bars(ins_code)[-1].close * 1.1, 0.0)

    def get_client_type_history(self, ins_code, date):
        self.request_count += 1
        return ClientType(ins_code, date, 7, 3, 7e9, 3e9, 5, 5, 5e9, 5e9, 400, 5, 300, 8)

    def get_order_book(self, ins_code):
        return {"bestLimits": [{"number": 1, "pMeDem": 100.0, "qTitMeDem": 10, "zOrdMeDem": 1,
                                "pMeOf": 101.0, "qTitMeOf": 5, "zOrdMeOf": 1}]}  # the closing book


def test_live_board_matches_dashboard_after_update(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    funds = [
        {"symbol": "اهرم", "ins_code": "IC1", "start_date": "1404-06-01"},
        {"symbol": "نارنج اهرم", "ins_code": "IC2", "start_date": "1404-06-01"},
        {"symbol": "پیشران", "ins_code": "IC3", "start_date": "1404-06-01"},
    ]
    config = Config.model_validate({"app": {"database_path": str(tmp_path / "s.db").replace("\\", "/")},
                                    "funds": funds})
    provider = ClosedMarketProvider({"IC1": 40000.0, "IC2": 36000.0, "IC3": 20000.0})
    with Storage(config.app.database_path) as storage:
        summary = update_all(config, provider, storage, now=AFTER_CLOSE, force=True)
    assert all(not f["errors"] for f in summary["funds"]), summary

    # The run stamped every live payload and state with the run time.
    run_ts = AFTER_CLOSE.astimezone(dt.UTC).isoformat(timespec="seconds")
    with LiveStore(config.app.database_path) as live:
        rows = live._conn.execute("SELECT fund, ts FROM live_analysis").fetchall()
        assert {r["fund"] for r in rows} == {f["symbol"] for f in funds}
        assert all(r["ts"] == run_ts for r in rows)
        assert all(s["last_success_ts"] == run_ts for s in live.all_states().values())

    client = TestClient(create_app(config, config_path=str(tmp_path / "c.yaml"), start_schedulers=False))
    board = {r["fund"]: r for r in client.get("/api/live").json()["rows"]}
    daily = {f["symbol"]: f for f in client.get("/api/funds").json()}
    for symbol in daily:
        live_row, day_row = board[symbol], daily[symbol]
        assert live_row["data_kind"] == "closing"
        assert live_row["price"] == day_row["last_price"]            # pClosing on both pages
        assert live_row["price"] != live_row["last_trade"]           # not the last trade
        assert round(live_row["change_pct"], 6) == round(day_row["daily_change_pct"], 6)
        assert live_row["as_of"] == day_row["as_of"] == "1405-08-20"
        assert live_row["freshness_label"] == "پایانی 1405-08-20"


def test_freshness_is_decided_at_read_time():
    now = dt.datetime(2026, 11, 11, 7, 0, tzinfo=dt.UTC)  # 10:30 Tehran
    recent = {"last_success_ts": (now - dt.timedelta(minutes=2)).isoformat()}
    old = {"last_success_ts": (now - dt.timedelta(minutes=30)).isoformat()}
    live_payload = {"data_kind": "live", "as_of": "1405-08-20"}
    closing_payload = {"data_kind": "closing", "as_of": "1405-08-20"}
    assert freshness(live_payload, recent, "open", 3, now) == ("fresh", "تازه")
    assert freshness(live_payload, old, "open", 3, now) == ("stale", "قدیمی")
    # The bug: a mid-session payload kept saying "تازه" after the close.
    assert freshness(live_payload, recent, "after_close", 3, now) == ("stale", "قدیمی")
    assert freshness(closing_payload, recent, "after_close", 3, now) == ("closing", "پایانی 1405-08-20")
    legacy = {"data_ts": "1405-08-19"}  # payloads saved before this change have no data_kind
    assert freshness(legacy, recent, "closed", 3, now)[0] == "stale"


def test_interval_default_moves_from_1_to_3_once(tmp_path):
    db = tmp_path / "l.db"
    with LiveStore(db) as live:
        live.set_settings({"interval_minutes": 1, "interval_default_v3": False})
    with LiveStore(db) as live:
        assert live.interval_minutes() == 3          # old default migrated
        live.set_settings({"interval_minutes": 1})   # the user chooses 1 on purpose
    with LiveStore(db) as live:
        assert live.interval_minutes() == 1          # never overridden again
    with LiveStore(tmp_path / "new.db") as live:
        assert live.interval_minutes() == 3
