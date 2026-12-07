"""Scheduler tests: trading days, holidays, job registration, catch-up."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from fund_monitor.config import Config
from fund_monitor.data.storage import Storage
from fund_monitor.dates import date_to_gregorian_int
from fund_monitor.scheduler import (
    CLOSE_META,
    MORNING_META,
    build_scheduler,
    is_trading_day,
    parse_hhmm,
    parse_holidays,
    run_catch_up,
)


def _config(tmp_path, holidays=None):
    return Config.model_validate(
        {
            "app": {"database_path": str(tmp_path / "sched.db")},
            "scheduler": {
                "morning_time": "09:00",
                "close_time": "12:45",
                "holidays": holidays or [],
            },
        }
    )


def test_parse_hhmm():
    assert parse_hhmm("09:00") == (9, 0)
    assert parse_hhmm("12:45") == (12, 45)


@pytest.mark.parametrize("bad", ["9", "25:00", "12:99", "abc"])
def test_parse_hhmm_invalid(bad):
    with pytest.raises(ValueError):
        parse_hhmm(bad)


def test_trading_days():
    # 2026-11-14 Saturday, 2026-11-15 Sunday, 2026-11-12 Thursday, 2026-11-13 Friday
    assert is_trading_day(dt.date(2026, 11, 14), set())
    assert is_trading_day(dt.date(2026, 11, 15), set())
    assert not is_trading_day(dt.date(2026, 11, 12), set())
    assert not is_trading_day(dt.date(2026, 11, 13), set())


def test_holiday_excluded():
    holidays = parse_holidays(_config(__import__("pathlib").Path("."), ["1405-08-18"]))
    assert date_to_gregorian_int(dt.date(2026, 11, 9)) in holidays
    assert not is_trading_day(dt.date(2026, 11, 9), holidays)


def test_build_scheduler_jobs(tmp_path):
    scheduler = build_scheduler(_config(tmp_path))
    ids = {job.id for job in scheduler.get_jobs()}
    assert ids == {"morning_report", "close_report", "weekly_report"}


def test_catch_up_runs_missed_jobs(tmp_path):
    cfg = _config(tmp_path)
    now = dt.datetime(2026, 11, 14, 13, 0, tzinfo=ZoneInfo("Asia/Tehran"))  # Saturday
    calls: list[str] = []

    def morning(config):
        calls.append("morning")
        with Storage(config.app.database_path) as s:
            s.set_meta(MORNING_META, str(date_to_gregorian_int(now.date())))
        return True

    def close(config):
        calls.append("close")
        with Storage(config.app.database_path) as s:
            s.set_meta(CLOSE_META, str(date_to_gregorian_int(now.date())))
        return True

    ran = run_catch_up(cfg, now=now, morning_fn=morning, close_fn=close)
    assert ran == ["morning", "close"]

    # Second call: both already ran today.
    ran_again = run_catch_up(cfg, now=now, morning_fn=morning, close_fn=close)
    assert ran_again == []


def test_catch_up_before_morning(tmp_path):
    cfg = _config(tmp_path)
    now = dt.datetime(2026, 11, 14, 8, 0, tzinfo=ZoneInfo("Asia/Tehran"))
    calls: list[str] = []

    def morning(config):
        calls.append("morning")
        return True

    def close(config):
        calls.append("close")
        return True

    assert run_catch_up(cfg, now=now, morning_fn=morning, close_fn=close) == []
    assert calls == []


def test_catch_up_skips_non_trading_day(tmp_path):
    cfg = _config(tmp_path)
    now = dt.datetime(2026, 11, 12, 13, 0, tzinfo=ZoneInfo("Asia/Tehran"))  # Thursday
    assert run_catch_up(cfg, now=now, morning_fn=lambda c: True, close_fn=lambda c: True) == []
