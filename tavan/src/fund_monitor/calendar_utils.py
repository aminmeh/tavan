"""Trading-calendar helpers: expected last trading day and staleness.

Uses Asia/Tehran explicitly and the Sat–Wed calendar with configured holidays.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from zoneinfo import ZoneInfo

from fund_monitor.alerts.base import Notifier
from fund_monitor.alerts.outbox import deliver_or_enqueue
from fund_monitor.config import Config, FundConfig
from fund_monitor.data.storage import Storage
from fund_monitor.dates import (
    date_to_gregorian_int,
    is_trading_weekday,
    parse_date_to_gregorian_int,
)
from fund_monitor.text import format_number
from fund_monitor.tracking.flow_alerts import should_fire_event


def _parse_hhmm(value: str) -> tuple[int, int]:
    hour, minute = value.strip().split(":")
    return int(hour), int(minute)


def holidays(config: Config) -> set[int]:
    return {parse_date_to_gregorian_int(h) for h in config.scheduler.holidays}


def _is_trading(day: dt.date, holiday_set: set[int]) -> bool:
    value = date_to_gregorian_int(day)
    return is_trading_weekday(value) and value not in holiday_set


def expected_last_trading_day(config: Config, now: dt.datetime | None = None) -> int:
    """The latest day whose close should be stored (Tehran time).

    Before the configured close time on a trading day, the previous trading day
    is expected (today's bar is not final yet).
    """
    zone = ZoneInfo(config.app.timezone)
    now = now or dt.datetime.now(zone)
    if now.tzinfo is None:
        now = now.replace(tzinfo=zone)
    holiday_set = holidays(config)
    close_h, close_m = _parse_hhmm(config.scheduler.close_time)
    day = now.date()
    if _is_trading(day, holiday_set) and (now.hour, now.minute) < (close_h, close_m):
        day -= dt.timedelta(days=1)
    while not _is_trading(day, holiday_set):
        day -= dt.timedelta(days=1)
    return date_to_gregorian_int(day)


def is_stale(
    storage: Storage, ins_code: str, config: Config, now: dt.datetime | None = None
) -> bool:
    """True if the latest stored price date is older than expected."""
    expected = expected_last_trading_day(config, now)
    latest = storage.get_max_price_date(ins_code)
    return latest is None or latest < expected


def notify_stale(
    storage: Storage,
    config: Config,
    fund: FundConfig,
    ins_code: str,
    notifiers: Iterable[Notifier],
    now: dt.datetime | None = None,
) -> bool:
    """Send one stale-data alert (deduped) and return whether data is stale."""
    if not is_stale(storage, ins_code, config, now):
        return False
    expected = expected_last_trading_day(config, now)
    if not should_fire_event(storage, ins_code, "stale_data", expected, 1):
        return True
    latest = storage.get_max_price_date(ins_code)
    message = (
        f"⚠️ {fund.label}: داده قدیمی است "
        f"(آخرین داده: {format_number(latest) if latest else '—'}، انتظار: {format_number(expected)})."
    )
    deliver_or_enqueue(
        storage,
        notifiers,
        message,
        kind="stale_data",
        ins_code=ins_code,
        dedupe_key=f"stale:{ins_code}:{expected}",
        payload={"ins_code": ins_code, "event": "stale_data", "date": expected},
    )
    return True
