"""Phase 33: live refresh scheduler — market hours, per-fund failure, overlap."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from fund_monitor.config import Config
from fund_monitor.data.models import (
    DailyBar,
    NavInfo,
    Quote,
)
from fund_monitor.data.provider import MarketDataProvider
from fund_monitor.data.storage import Storage
from fund_monitor.live import scheduler as live_sched
from fund_monitor.live.scheduler import run_live_refresh
from fund_monitor.live.store import LiveStore

TEHRAN = ZoneInfo("Asia/Tehran")


class FakeProvider(MarketDataProvider):
    def __init__(self, fail_codes: set[str] | None = None):
        self.fail_codes = fail_codes or set()

    def search_instruments(self, term):
        return []

    def get_daily_history(self, ins_code):
        return []

    def get_last_price(self, ins_code):
        if ins_code in self.fail_codes:
            raise RuntimeError("boom")
        return Quote(ins_code, 20260101, 100.0, 100.0, 99.0, 1.0, 99.0, 101.0, 98.0, 1000.0, 100000.0, 10.0)

    def get_adjustments(self, ins_code):
        return []

    def get_share_changes(self, ins_code):
        return []

    def get_nav(self, ins_code):
        return NavInfo(ins_code, 20260101, 95.0, 96.0)

    def get_order_book(self, ins_code):
        return {"bestLimits": [
            {"pMeDem": 100.0, "qTitMeDem": 10, "zOrdMeDem": 1, "pMeOf": 101.0, "qTitMeOf": 20, "zOrdMeOf": 1}
        ]}


def _config(tmp_path):
    return Config.model_validate(
        {
            "app": {"database_path": str(tmp_path / "live.db").replace("\\", "/")},
            "funds": [
                {"symbol": "A", "ins_code": "111", "start_date": "2025-01-01"},
                {"symbol": "B", "ins_code": "222", "start_date": "2025-01-01"},
            ],
        }
    )


def _seed(config):
    with Storage(config.app.database_path) as storage:
        for ins in ("111", "222"):
            bars = []
            for i in range(120):
                day = dt.date(2025, 1, 1) + dt.timedelta(days=i)
                close = 100 + i
                bars.append(DailyBar(day.year * 10000 + day.month * 100 + day.day,
                                     close - 1, close + 1, close - 1, close, close, close - 1,
                                     1000.0, close * 1000, 10.0))
            storage.upsert_prices(ins, bars)
            storage.upsert_nav(ins, NavInfo(ins, bars[-1].date, 95.0, 96.0))


def test_market_closed_skip(tmp_path):
    config = _config(tmp_path)
    _seed(config)
    thursday = dt.datetime(2026, 11, 12, 10, 0, tzinfo=TEHRAN)
    result = run_live_refresh(config, provider_factory=lambda api: FakeProvider(), now=thursday)
    assert result["skipped"] == "market_closed"


def test_refresh_success(tmp_path):
    config = _config(tmp_path)
    _seed(config)
    saturday = dt.datetime(2026, 11, 14, 10, 0, tzinfo=TEHRAN)
    result = run_live_refresh(config, provider_factory=lambda api: FakeProvider(), now=saturday)
    assert result["skipped"] is None
    with LiveStore(config.app.database_path) as live_store:
        payload = live_store.get_analysis("A")
        assert payload is not None
        assert payload["combined"]["verdict"]
        state = live_store.get_state("A")
        assert state["last_success_ts"]
        assert not state["stale"]


def test_one_fund_failure_does_not_block(tmp_path):
    config = _config(tmp_path)
    _seed(config)
    saturday = dt.datetime(2026, 11, 14, 10, 0, tzinfo=TEHRAN)
    result = run_live_refresh(
        config, provider_factory=lambda api: FakeProvider(fail_codes={"222"}), now=saturday
    )
    assert result["skipped"] is None
    with LiveStore(config.app.database_path) as live_store:
        assert live_store.get_analysis("A") is not None
        assert live_store.get_analysis("B") is None
        assert live_store.get_state("B")["stale"] == 1
        assert live_store.get_state("B")["last_error"]


def test_overlap_lock(tmp_path):
    config = _config(tmp_path)
    _seed(config)
    saturday = dt.datetime(2026, 11, 14, 10, 0, tzinfo=TEHRAN)
    live_sched._LOCK.acquire()
    try:
        result = run_live_refresh(config, provider_factory=lambda api: FakeProvider(), now=saturday)
        assert result["skipped"] == "overlap"
    finally:
        live_sched._LOCK.release()


def test_reschedule_interval(tmp_path):
    config = _config(tmp_path)
    scheduler = live_sched.build_live_scheduler(config)
    live_sched.reschedule(scheduler, 2)
    job = scheduler.get_job("live_refresh")
    assert job is not None
    assert job.trigger.interval.total_seconds() == 120


def test_interval_clamped(tmp_path):
    config = _config(tmp_path)
    with LiveStore(config.app.database_path) as live_store:
        live_store.set_settings({"interval_minutes": 0})
        assert live_store.interval_minutes() == 1
        live_store.set_settings({"interval_minutes": 100})
        assert live_store.interval_minutes() == 60
        live_store.set_settings({"interval_minutes": 5})
        assert live_store.interval_minutes() == 5
