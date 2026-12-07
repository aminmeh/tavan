"""Percent-change tracking from a start date and threshold-crossing alerts.

Base price = adjusted close on the configured start date, or the first trading
day after it (``base_source`` records which was used). Alerts fire once per
threshold until re-armed: a fired threshold re-arms when the percent change
returns inside the band by ``rearm_margin_pct``.
"""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from fund_monitor.alerts.base import Notifier
from fund_monitor.alerts.outbox import deliver_or_enqueue
from fund_monitor.config import FundConfig
from fund_monitor.data.storage import Storage
from fund_monitor.dates import gregorian_int_to_jalali, parse_date_to_gregorian_int
from fund_monitor.logging_setup import get_logger
from fund_monitor.text import format_pct, format_price

logger = get_logger(__name__)


@dataclass
class PctSnapshot:
    """Percent change of a fund from its base date to the latest close."""

    ins_code: str
    start_date: int
    base_date: int
    base_price: float
    latest_date: int
    latest_price: float
    pct_change: float
    base_source: str  # "exact" | "first_after" | "first_available"


@dataclass
class ThresholdEvent:
    """A threshold that has just been crossed."""

    ins_code: str
    threshold: float
    pct_change: float
    latest_date: int
    direction: str  # "up" | "down"


def compute_pct_change(df: pd.DataFrame, start_date: str | int) -> PctSnapshot | None:
    """Compute percent change from ``start_date`` to the latest close.

    ``df`` must contain ``date`` and ``adj_close`` (falls back to ``close``).
    Returns ``None`` if there is no usable data.
    """
    if df is None or df.empty:
        return None
    price_col = "adj_close" if "adj_close" in df.columns else "close"
    frame = df.dropna(subset=[price_col]).sort_values("date").reset_index(drop=True)
    if frame.empty:
        return None

    start = parse_date_to_gregorian_int(start_date)
    eligible = frame[frame["date"] >= start]
    if eligible.empty:
        return None

    base_row = eligible.iloc[0]
    base_date = int(base_row["date"])
    if base_date == start:
        source = "exact"
    elif int(frame["date"].iloc[0]) > start:
        source = "first_available"
    else:
        source = "first_after"

    latest_row = frame.iloc[-1]
    base_price = float(base_row[price_col])
    latest_price = float(latest_row[price_col])
    if base_price <= 0:
        return None
    pct = (latest_price / base_price - 1.0) * 100.0

    return PctSnapshot(
        ins_code="",
        start_date=start,
        base_date=base_date,
        base_price=base_price,
        latest_date=int(latest_row["date"]),
        latest_price=latest_price,
        pct_change=pct,
        base_source=source,
    )


def record_base_price(storage: Storage, snapshot: PctSnapshot) -> None:
    """Persist the base price once; log (and update) if adjustments changed it."""
    existing = storage.get_base_price(snapshot.ins_code)
    if existing is None:
        storage.save_base_price(
            snapshot.ins_code, snapshot.start_date, snapshot.base_date, snapshot.base_price
        )
        return
    changed = (
        existing.get("base_date") != snapshot.base_date
        or abs(float(existing.get("base_price") or 0.0) - snapshot.base_price) > 1e-6
    )
    if changed:
        logger.warning(
            "Adjusted base price changed for %s: %s@%s -> %s@%s (recomputing).",
            snapshot.ins_code,
            existing.get("base_price"),
            existing.get("base_date"),
            snapshot.base_price,
            snapshot.base_date,
        )
        storage.save_base_price(
            snapshot.ins_code, snapshot.start_date, snapshot.base_date, snapshot.base_price
        )


def _crossed(pct: float, threshold: float) -> bool:
    return pct >= threshold if threshold >= 0 else pct <= threshold


def _back_inside(pct: float, threshold: float, margin: float) -> bool:
    if threshold >= 0:
        return pct < threshold - margin
    return pct > threshold + margin


def evaluate_thresholds(
    snapshot: PctSnapshot,
    thresholds: list[float],
    storage: Storage,
    rearm_margin_pct: float,
) -> list[ThresholdEvent]:
    """Fire newly crossed thresholds and persist alert state.

    Updates the ``alert_state`` table for each threshold. Returns the events
    that fired this call.
    """
    events: list[ThresholdEvent] = []
    pct = snapshot.pct_change
    ins_code = snapshot.ins_code

    for threshold in thresholds:
        state = storage.get_alert_state(ins_code, threshold)
        armed = bool(state["armed"]) if state else True
        crossed = _crossed(pct, threshold)

        if crossed and armed:
            # Do NOT persist armed=False here: the caller commits only after the
            # alert is actually delivered (see commit_threshold_events).
            events.append(
                ThresholdEvent(
                    ins_code=ins_code,
                    threshold=threshold,
                    pct_change=pct,
                    latest_date=snapshot.latest_date,
                    direction="up" if threshold >= 0 else "down",
                )
            )
        elif not crossed and not armed:
            if _back_inside(pct, threshold, rearm_margin_pct):
                storage.set_alert_state(ins_code, threshold, armed=True, last_value=pct)
        elif crossed and not armed:
            # Still beyond the threshold but already alerted; keep the state fresh.
            storage.set_alert_state(ins_code, threshold, armed=False, last_value=pct)

    return events


def commit_threshold_events(
    storage: Storage, ins_code: str, events: list[ThresholdEvent]
) -> None:
    """Persist fired state after successful delivery."""
    for event in events:
        storage.set_alert_state(
            ins_code,
            event.threshold,
            armed=False,
            last_fired_date=event.latest_date,
            last_value=event.pct_change,
        )


def resolve_thresholds(fund: FundConfig) -> list[float]:
    """Return the fund's thresholds, falling back to up/down config values."""
    if fund.thresholds:
        return sorted(set(fund.thresholds))
    return sorted({fund.down_threshold_pct, fund.up_threshold_pct})


def run_check(
    storage: Storage,
    fund: FundConfig,
    ins_code: str,
    df: pd.DataFrame,
    notifiers: list[Notifier],
    rearm_margin_pct: float,
) -> list[ThresholdEvent]:
    """Compute percent change, fire alerts and dispatch them to notifiers."""
    snapshot = compute_pct_change(df, fund.start_date)
    if snapshot is None:
        logger.warning("No percent-change data for %s (%s).", fund.label, ins_code)
        return []
    snapshot.ins_code = ins_code
    record_base_price(storage, snapshot)

    events = evaluate_thresholds(
        snapshot, resolve_thresholds(fund), storage, rearm_margin_pct
    )
    for event in events:
        message = build_alert_message(fund.label, snapshot, event)
        deliver_or_enqueue(
            storage,
            notifiers,
            message,
            kind="threshold",
            ins_code=ins_code,
            dedupe_key=f"threshold:{ins_code}:{event.threshold}:{event.latest_date}",
            payload={
                "ins_code": ins_code,
                "threshold": event.threshold,
                "date": event.latest_date,
                "value": event.pct_change,
            },
        )
    return events


def build_alert_message(
    label: str,
    snapshot: PctSnapshot,
    event: ThresholdEvent,
) -> str:
    """Build a Persian alert message for a threshold crossing."""
    direction = "افزایش" if event.direction == "up" else "کاهش"
    base_jalali = gregorian_int_to_jalali(snapshot.base_date)
    latest_jalali = gregorian_int_to_jalali(snapshot.latest_date)
    source_note = {
        "exact": "تاریخ شروع",
        "first_after": "اولین روز معاملاتی پس از تاریخ شروع",
        "first_available": "اولین روز موجود (تاریخ شروع قدیمی‌تر از داده‌ها)",
    }.get(snapshot.base_source, snapshot.base_source)
    return (
        f"🔔 هشدار {direction} درصدی — {label}\n"
        f"آستانه: {format_pct(event.threshold)}\n"
        f"تغییر از مبنا: {format_pct(event.pct_change)}\n"
        f"قیمت پایه ({base_jalali}، {source_note}): {format_price(snapshot.base_price)}\n"
        f"قیمت فعلی ({latest_jalali}): {format_price(snapshot.latest_price)}\n"
        "⚠️ این پیام صرفاً اطلاع‌رسانی است و توصیه مالی نیست."
    )
