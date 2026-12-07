"""Phase 18: expected last trading day, staleness and stale alerts (fake clock)."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from fund_monitor.alerts.base import Notifier
from fund_monitor.calendar_utils import expected_last_trading_day, is_stale, notify_stale
from fund_monitor.config import Config, FundConfig
from fund_monitor.data.models import DailyBar

TEHRAN = ZoneInfo("Asia/Tehran")


def _config(holidays=None):
    return Config.model_validate(
        {
            "app": {"timezone": "Asia/Tehran"},
            "scheduler": {"close_time": "12:45", "holidays": holidays or []},
        }
    )


class WorkingNotifier(Notifier):
    name = "work"

    def __init__(self):
        self.messages: list[str] = []

    def send(self, message: str) -> bool:
        self.messages.append(message)
        return True


def _bar(date: int) -> DailyBar:
    return DailyBar(date, 10, 11, 9, 10, 10, 9, 100, 1000, 5)


def test_expected_before_close_uses_previous_day():
    # Saturday 2026-11-14 10:00 (before 12:45) -> previous trading day Wed 11th.
    now = dt.datetime(2026, 11, 14, 10, 0, tzinfo=TEHRAN)
    assert expected_last_trading_day(_config(), now) == 20261111


def test_expected_after_close_uses_today():
    now = dt.datetime(2026, 11, 14, 13, 0, tzinfo=TEHRAN)
    assert expected_last_trading_day(_config(), now) == 20261114


def test_expected_skips_weekend():
    # Thursday -> previous trading day is Wednesday.
    now = dt.datetime(2026, 11, 12, 13, 0, tzinfo=TEHRAN)
    assert expected_last_trading_day(_config(), now) == 20261111


def test_expected_skips_holiday():
    # Holiday on Wed 11th -> expected becomes Tue 10th.
    cfg = _config(holidays=["2026-11-11"])
    now = dt.datetime(2026, 11, 12, 13, 0, tzinfo=TEHRAN)
    assert expected_last_trading_day(cfg, now) == 20261110


def test_is_stale(storage):
    cfg = _config()
    now = dt.datetime(2026, 11, 14, 13, 0, tzinfo=TEHRAN)  # expected 20261114
    storage.upsert_prices("X", [_bar(20261109)])
    assert is_stale(storage, "X", cfg, now) is True
    storage.upsert_prices("X", [_bar(20261114)])
    assert is_stale(storage, "X", cfg, now) is False


def test_notify_stale_dedupes(storage):
    cfg = _config()
    fund = FundConfig(symbol="X", ins_code="X", start_date="2025-01-01")
    now = dt.datetime(2026, 11, 14, 13, 0, tzinfo=TEHRAN)
    storage.upsert_prices("X", [_bar(20261109)])
    notifier = WorkingNotifier()
    assert notify_stale(storage, cfg, fund, "X", [notifier], now) is True
    assert notify_stale(storage, cfg, fund, "X", [notifier], now) is True
    # Only one message despite two checks (dedupe key by expected date).
    assert len(notifier.messages) == 1
