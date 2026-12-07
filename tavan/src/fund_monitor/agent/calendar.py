"""Market-hours guard for the agent (Asia/Tehran, Sat–Wed)."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from fund_monitor.agent.config import AgentConfig
from fund_monitor.dates import date_to_gregorian_int, is_trading_weekday

TEHRAN = ZoneInfo("Asia/Tehran")


def _hhmm(value: str) -> tuple[int, int]:
    hour, minute = value.strip().split(":")
    return int(hour), int(minute)


def market_state(
    cfg: AgentConfig, holidays: set[int] | None = None, now: dt.datetime | None = None
) -> str:
    """Return one of: closed, pre_open, open, after_close."""
    holidays = holidays or set()
    now = now or dt.datetime.now(TEHRAN)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TEHRAN)
    else:
        now = now.astimezone(TEHRAN)
    day = date_to_gregorian_int(now.date())
    if not is_trading_weekday(day) or day in holidays:
        return "closed"
    current = (now.hour, now.minute)
    pre = _hhmm(cfg.pre_open_start)
    open_ = _hhmm(cfg.market_open)
    close = _hhmm(cfg.market_close)
    if current < pre:
        return "closed"
    if current < open_:
        return "pre_open"
    if current <= close:
        return "open"
    return "after_close"


def is_market_open(
    cfg: AgentConfig, holidays: set[int] | None = None, now: dt.datetime | None = None
) -> bool:
    return market_state(cfg, holidays, now) == "open"
