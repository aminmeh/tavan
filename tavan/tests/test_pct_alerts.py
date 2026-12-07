"""Percent-change and threshold-alert tests."""
from __future__ import annotations

import pandas as pd
import pytest

from fund_monitor.alerts.base import Notifier
from fund_monitor.config import FundConfig
from fund_monitor.tracking.pct_alerts import (
    build_alert_message,
    commit_threshold_events,
    compute_pct_change,
    evaluate_thresholds,
    resolve_thresholds,
    run_check,
)


def _df(rows):
    return pd.DataFrame(rows, columns=["date", "adj_close"])


class FakeNotifier(Notifier):
    name = "fake"

    def __init__(self):
        self.messages: list[str] = []

    def send(self, message: str) -> bool:
        self.messages.append(message)
        return True


def test_compute_exact_base():
    df = _df([[20260101, 90], [20260102, 100], [20260103, 110], [20260104, 121]])
    snap = compute_pct_change(df, "2026-01-02")
    assert snap is not None
    assert snap.base_date == 20260102
    assert snap.base_price == 100
    assert snap.latest_price == 121
    assert snap.pct_change == pytest.approx(21.0)
    assert snap.base_source == "exact"


def test_compute_first_after():
    df = _df([[20260101, 90], [20260103, 100], [20260104, 110]])
    snap = compute_pct_change(df, "2026-01-02")
    assert snap is not None
    assert snap.base_date == 20260103
    assert snap.base_source == "first_after"


def test_compute_first_available():
    df = _df([[20260101, 100], [20260102, 110]])
    snap = compute_pct_change(df, "2025-12-01")
    assert snap is not None
    assert snap.base_date == 20260101
    assert snap.base_source == "first_available"


def test_compute_none_when_start_after_data():
    df = _df([[20260101, 100]])
    assert compute_pct_change(df, "2027-01-01") is None


def test_compute_empty():
    assert compute_pct_change(pd.DataFrame(columns=["date", "adj_close"]), "2026-01-01") is None


def test_fires_once(storage):
    df = _df([[20260101, 100], [20260102, 121]])
    snap = compute_pct_change(df, "2026-01-01")
    snap.ins_code = "X"
    events = evaluate_thresholds(snap, [20.0], storage, rearm_margin_pct=2.0)
    assert len(events) == 1
    assert events[0].threshold == 20.0
    assert events[0].direction == "up"
    # State is committed only after successful delivery.
    commit_threshold_events(storage, "X", events)
    # Second evaluation while still above threshold: no new alert.
    assert evaluate_thresholds(snap, [20.0], storage, rearm_margin_pct=2.0) == []


def test_rearm_and_refire(storage):
    snap = compute_pct_change(_df([[20260101, 100], [20260102, 121]]), "2026-01-01")
    snap.ins_code = "X"
    first = evaluate_thresholds(snap, [20.0], storage, 2.0)
    assert len(first) == 1
    commit_threshold_events(storage, "X", first)

    # Drop back inside the band (below 20 - 2 = 18) -> re-arm, no alert.
    snap.pct_change = 15.0
    assert evaluate_thresholds(snap, [20.0], storage, 2.0) == []
    assert storage.get_alert_state("X", 20.0)["armed"] == 1

    # Cross again -> fire again.
    snap.pct_change = 25.0
    assert len(evaluate_thresholds(snap, [20.0], storage, 2.0)) == 1


def test_downside_threshold(storage):
    snap = compute_pct_change(_df([[20260101, 100], [20260102, 75]]), "2026-01-01")
    snap.ins_code = "X"
    events = evaluate_thresholds(snap, [-20.0], storage, 2.0)
    assert len(events) == 1
    assert events[0].direction == "down"


def test_multiple_thresholds(storage):
    snap = compute_pct_change(_df([[20260101, 100], [20260102, 145]]), "2026-01-01")
    snap.ins_code = "X"
    events = evaluate_thresholds(snap, [20.0, 40.0], storage, 2.0)
    assert {e.threshold for e in events} == {20.0, 40.0}


def test_resolve_thresholds_fallback():
    fund = FundConfig(symbol="X", start_date="2025-01-01", thresholds=[], up_threshold_pct=30, down_threshold_pct=-15)
    assert resolve_thresholds(fund) == [-15.0, 30.0]


def test_run_check_dispatches(storage):
    notifier = FakeNotifier()
    fund = FundConfig(symbol="X", start_date="2026-01-01", thresholds=[20.0])
    df = _df([[20260101, 100], [20260102, 125]])
    events = run_check(storage, fund, "X", df, [notifier], 2.0)
    assert len(events) == 1
    assert len(notifier.messages) == 1
    assert "X" in notifier.messages[0]
    assert "توصیه مالی نیست" in notifier.messages[0]


def test_build_alert_message_persian(storage):
    snap = compute_pct_change(_df([[20260101, 100], [20260102, 121]]), "2026-01-01")
    snap.ins_code = "X"
    event = evaluate_thresholds(snap, [20.0], storage, 2.0)[0]
    msg = build_alert_message("اهرم", snap, event)
    assert "اهرم" in msg
    assert "هشدار" in msg
    assert "۲۰.۰۰" in msg or "۲۰" in msg
