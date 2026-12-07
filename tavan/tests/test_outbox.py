"""Phase 15: reliable delivery — outbox, no lost alerts, no duplicates."""
from __future__ import annotations

import pandas as pd

from fund_monitor.alerts.base import Notifier, dispatch
from fund_monitor.alerts.outbox import deliver_or_enqueue, flush_outbox
from fund_monitor.config import FundConfig
from fund_monitor.tracking.pct_alerts import run_check


class FailingNotifier(Notifier):
    name = "fail"

    def send(self, message: str) -> bool:
        return False


class WorkingNotifier(Notifier):
    name = "work"

    def __init__(self):
        self.messages: list[str] = []

    def send(self, message: str) -> bool:
        self.messages.append(message)
        return True


class RaisingNotifier(Notifier):
    name = "boom"

    def send(self, message: str) -> bool:
        raise RuntimeError("boom")


def _df():
    return pd.DataFrame([[20260101, 100.0], [20260102, 121.0]], columns=["date", "adj_close"])


def test_dispatch_handles_failures():
    assert dispatch([FailingNotifier()], "x") is False
    assert dispatch([FailingNotifier(), WorkingNotifier()], "x") is True
    # A raising notifier must not propagate.
    assert dispatch([RaisingNotifier()], "x") is False


def test_failed_delivery_keeps_armed_and_enqueues(storage):
    fund = FundConfig(symbol="X", start_date="2026-01-01", thresholds=[20.0])
    events = run_check(storage, fund, "X", _df(), [FailingNotifier()], 2.0)
    assert len(events) == 1
    # Not committed: still armed (no state row, or armed=1).
    state = storage.get_alert_state("X", 20.0)
    assert state is None or state["armed"] == 1
    assert storage.outbox_pending_count() == 1


def test_outage_then_recovery_delivers_once(storage):
    fund = FundConfig(symbol="X", start_date="2026-01-01", thresholds=[20.0])
    # Two failed runs must not enqueue duplicates.
    run_check(storage, fund, "X", _df(), [FailingNotifier()], 2.0)
    run_check(storage, fund, "X", _df(), [FailingNotifier()], 2.0)
    assert storage.outbox_pending_count() == 1

    worker = WorkingNotifier()
    assert flush_outbox(storage, [worker]) == 1
    assert storage.outbox_pending_count() == 0
    assert storage.get_alert_state("X", 20.0)["armed"] == 0
    assert len(worker.messages) == 1

    # Next run must not duplicate the alert.
    events = run_check(storage, fund, "X", _df(), [worker], 2.0)
    assert events == []
    assert len(worker.messages) == 1


def test_deliver_or_enqueue_dedupes(storage):
    worker = WorkingNotifier()
    assert deliver_or_enqueue(
        storage, [worker], "m", kind="flow", ins_code="X",
        dedupe_key="k1", payload={"ins_code": "X", "event": "zscore", "date": 20260101},
    ) is True
    assert storage.outbox_pending_count() == 0

    assert deliver_or_enqueue(
        storage, [FailingNotifier()], "m2", kind="flow", ins_code="X",
        dedupe_key="k2", payload={"ins_code": "X", "event": "zscore", "date": 20260101},
    ) is False
    # Same dedupe key again -> not enqueued twice.
    deliver_or_enqueue(
        storage, [FailingNotifier()], "m2", kind="flow", ins_code="X",
        dedupe_key="k2", payload={"ins_code": "X", "event": "zscore", "date": 20260101},
    )
    assert storage.outbox_pending_count() == 1
