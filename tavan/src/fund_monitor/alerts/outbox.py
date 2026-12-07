"""Reliable alert delivery: dispatch now or enqueue to the SQLite outbox.

State is committed only after a successful delivery. A failed delivery is stored
in the ``outbox`` table and retried on later runs; when it finally succeeds the
associated state (threshold armed flag / flow event) is committed exactly once.
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from fund_monitor.alerts.base import Notifier, dispatch
from fund_monitor.data.storage import Storage
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)

_EVENT_KINDS = {"flow", "verdict_change", "stop_near", "stale_data"}


def apply_commit(storage: Storage, kind: str | None, payload: dict[str, Any] | None) -> None:
    """Apply the state change associated with a delivered alert."""
    if not payload or not kind:
        return
    if kind == "threshold":
        storage.set_alert_state(
            payload["ins_code"],
            payload["threshold"],
            armed=False,
            last_fired_date=payload.get("date"),
            last_value=payload.get("value"),
        )
    elif kind in _EVENT_KINDS:
        date = payload.get("date")
        if date is not None:
            storage.set_flow_alert_state(
                payload["ins_code"], payload.get("event", kind), int(date)
            )


def deliver_or_enqueue(
    storage: Storage,
    notifiers: Iterable[Notifier],
    message: str,
    *,
    kind: str,
    ins_code: str | None = None,
    dedupe_key: str | None = None,
    payload: dict[str, Any] | None = None,
) -> bool:
    """Deliver now; on failure enqueue. Returns True if delivered immediately.

    If an identical message is already pending in the outbox (same ``dedupe_key``)
    it is not enqueued again, preventing duplicates during an outage.
    """
    if dedupe_key and storage.has_pending_outbox(dedupe_key):
        return False
    if dispatch(notifiers, message):
        apply_commit(storage, kind, payload)
        return True
    storage.enqueue_outbox(
        message, kind=kind, ins_code=ins_code, dedupe_key=dedupe_key, payload=payload
    )
    logger.warning("Alert delivery failed; queued in outbox (kind=%s, key=%s).", kind, dedupe_key)
    return False


def flush_outbox(
    storage: Storage, notifiers: Iterable[Notifier], max_attempts: int = 5
) -> int:
    """Retry pending outbox messages; commit state on success. Returns count sent."""
    delivered = 0
    for row in storage.list_pending_outbox(max_attempts):
        if dispatch(notifiers, row["message"]):
            payload = json.loads(row["payload"]) if row.get("payload") else None
            apply_commit(storage, row.get("kind"), payload)
            storage.mark_outbox_delivered(int(row["id"]))
            delivered += 1
        else:
            storage.mark_outbox_failed(int(row["id"]), "delivery failed")
    if delivered:
        logger.info("Outbox flushed: %d message(s) delivered.", delivered)
    return delivered
