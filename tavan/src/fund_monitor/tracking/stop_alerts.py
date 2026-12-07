"""Stop-loss evaluation, persistence and delivery for one fund.

Loads the persisted position, updates the monotonic trailing stop, persists it,
and fires a stop alert (with its own cooldown) only when an active stop exists.
"""
from __future__ import annotations

import pandas as pd

from fund_monitor.alerts.base import Notifier
from fund_monitor.alerts.outbox import deliver_or_enqueue
from fund_monitor.config import Config, FundConfig
from fund_monitor.data.storage import Storage
from fund_monitor.logging_setup import get_logger
from fund_monitor.risk.stoploss import PositionState, build_stop_report
from fund_monitor.text import format_pct, format_price
from fund_monitor.tracking.flow_alerts import should_fire_event

logger = get_logger(__name__)


def _position_from_row(row: dict | None, ins_code: str) -> PositionState:
    if not row:
        return PositionState(ins_code=ins_code)
    return PositionState(
        ins_code=ins_code,
        entry_date=row.get("entry_date"),
        entry_price=row.get("entry_price"),
        initial_stop=row.get("initial_stop"),
        manual_stop=row.get("manual_stop"),
        manual_stop_pct=row.get("manual_stop_pct"),
        highest_since_entry=row.get("highest_since_entry"),
        trailing_stop=row.get("trailing_stop"),
        status=row.get("status") or "open",
    )


def persist_position(storage: Storage, position: PositionState) -> None:
    if position.entry_date is None and position.entry_price is None and position.manual_stop is None:
        return
    storage.save_position(
        position.ins_code,
        entry_date=position.entry_date,
        entry_price=position.entry_price,
        initial_stop=position.initial_stop,
        manual_stop=position.manual_stop,
        manual_stop_pct=position.manual_stop_pct,
        highest_since_entry=position.highest_since_entry,
        trailing_stop=position.trailing_stop,
        status=position.status,
    )


def check_stop_alerts(
    storage: Storage,
    config: Config,
    fund: FundConfig,
    ins_code: str,
    df: pd.DataFrame,
    notifiers: list[Notifier],
) -> int:
    """Evaluate stops for one fund; return the number of alerts dispatched/queued."""
    if df.empty:
        return 0
    position = _position_from_row(storage.get_position(ins_code), ins_code)
    report = build_stop_report(
        df,
        position=position,
        entry_price=fund.entry_price,
        manual_stop=fund.manual_stop,
        manual_stop_pct=fund.manual_stop_pct,
        atr_multiplier=config.risk.atr_multiplier,
        swing_lookback=config.risk.swing_lookback,
        percent_stop=config.risk.percent_stop,
        stop_method=config.risk.stop_method,
        trigger_on=config.risk.trigger_on,
        capital=config.risk.capital,
        risk_per_trade_pct=config.risk.risk_per_trade_pct,
    )
    if report.position is not None:
        persist_position(storage, report.position)

    if report.active_stop is None:
        return 0

    last_date = int(df["date"].iloc[-1])
    distance = (report.current_price - report.active_stop) / report.current_price * 100
    if not (report.triggered or distance <= config.risk.stop_alert_pct):
        return 0
    if not should_fire_event(
        storage, ins_code, "stop_near", last_date, config.risk.alert_cooldown_days
    ):
        return 0

    if report.triggered:
        message = (
            f"⛔ {fund.label}: قیمت به حد ضرر رسیده است "
            f"(حد ضرر {format_price(report.active_stop)}، "
            f"قیمت {format_price(report.trigger_price or report.current_price)})."
        )
    else:
        message = (
            f"⚠️ {fund.label}: قیمت به حد ضرر نزدیک است "
            f"(فاصله {format_pct(distance)}، حد ضرر {format_price(report.active_stop)})."
        )
    deliver_or_enqueue(
        storage,
        notifiers,
        message,
        kind="stop_near",
        ins_code=ins_code,
        dedupe_key=f"stop_near:{ins_code}:{last_date}",
        payload={"ins_code": ins_code, "event": "stop_near", "date": last_date},
    )
    return 1
