"""Money-flow alerts with a per-event cooldown so they do not spam.

Events: flow regime change, large flow z-score (|z| >= 2), price-flow divergence,
and 3+ consecutive inflow/outflow days.
"""
from __future__ import annotations

from fund_monitor.analysis.flow import FlowResult
from fund_monitor.data.storage import Storage


def _can_fire(storage: Storage, ins_code: str, event: str, date: int, cooldown: int) -> bool:
    state = storage.get_flow_alert_state(ins_code, event)
    if not state or not state.get("last_fired_date"):
        return True
    return (date - int(state["last_fired_date"])) >= cooldown


def should_fire_event(
    storage: Storage, ins_code: str, event: str, date: int, cooldown: int
) -> bool:
    """True if ``event`` has not fired within ``cooldown`` days."""
    return _can_fire(storage, ins_code, event, date, cooldown)


def mark_event_fired(storage: Storage, ins_code: str, event: str, date: int) -> None:
    storage.set_flow_alert_state(ins_code, event, date)


def evaluate_flow_alerts(
    storage: Storage,
    ins_code: str,
    flow: FlowResult,
    date: int,
    cooldown_days: int = 3,
) -> list[tuple[str, str]]:
    """Return pending ``(event, message)`` pairs without marking them fired.

    The caller must commit state (``mark_event_fired``) only after successful
    delivery (see ``alerts.outbox.deliver_or_enqueue``).
    """
    if not flow.available:
        return []

    pending: list[tuple[str, str]] = []

    def fire(event: str, message: str) -> None:
        if _can_fire(storage, ins_code, event, date, cooldown_days):
            pending.append((event, message))

    # Regime change (neutral <-> inflow/outflow).
    prev_label = storage.get_meta(f"flow_label:{ins_code}")
    current_label = flow.label
    if prev_label and prev_label != current_label and current_label in {"ورود", "خروج"}:
        fire("regime_change", f"تغییر رژیم جریان پول به «{current_label}».")
    storage.set_meta(f"flow_label:{ins_code}", current_label)

    zscore = flow.metrics.get("flow_zscore")
    if zscore is not None and abs(zscore) >= 2:
        fire("zscore", f"جریان پول حقیقی غیرعادی است (z={zscore:.1f}).")

    divergence = flow.metrics.get("price_flow_divergence")
    if divergence == "distribution":
        fire("divergence", "واگرایی منفی: قیمت بالا می‌رود اما پول حقیقی خارج می‌شود.")
    elif divergence == "accumulation":
        fire("divergence", "واگرایی مثبت: قیمت بالا نمی‌رود اما پول حقیقی وارد می‌شود.")

    streak = int(flow.metrics.get("persistence_days", 0) or 0)
    if abs(streak) >= 3:
        direction = "ورود" if streak > 0 else "خروج"
        fire("streak", f"{abs(streak)} روز متوالی {direction} پول حقیقی.")

    return pending
