"""Stop-alert delivery: fires once, respects cooldown, survives outage via outbox."""
from __future__ import annotations

import numpy as np
import pandas as pd

from fund_monitor.alerts.base import Notifier
from fund_monitor.alerts.outbox import flush_outbox
from fund_monitor.config import Config, FundConfig
from fund_monitor.tracking.stop_alerts import check_stop_alerts


def _frame(closes):
    closes = np.asarray(closes, dtype=float)
    dates = pd.date_range("2025-01-01", periods=len(closes), freq="D")
    return pd.DataFrame(
        {
            "date": [d.year * 10000 + d.month * 100 + d.day for d in dates],
            "open": closes,
            "high": closes + 1,
            "low": closes - 1,
            "close": closes,
            "adj_close": closes,
            "adj_high": closes + 1,
            "adj_low": closes - 1,
            "volume": np.full(len(closes), 1000.0),
        }
    )


class WorkingNotifier(Notifier):
    name = "work"

    def __init__(self):
        self.messages: list[str] = []

    def send(self, message: str) -> bool:
        self.messages.append(message)
        return True


class FailingNotifier(Notifier):
    name = "fail"

    def send(self, message: str) -> bool:
        return False


def _setup(storage):
    df = _frame(np.linspace(160, 100, 40))
    entry_date = int(df["date"].iloc[0])
    storage.save_position("X", entry_date=entry_date, entry_price=100.0, initial_stop=130.0)
    config = Config.model_validate({"risk": {"alert_cooldown_days": 3}})
    fund = FundConfig(symbol="X", ins_code="X", start_date="2025-01-01")
    return config, fund, df


def test_stop_alert_fires_once(storage):
    config, fund, df = _setup(storage)
    notifier = WorkingNotifier()
    assert check_stop_alerts(storage, config, fund, "X", df, [notifier]) == 1
    assert check_stop_alerts(storage, config, fund, "X", df, [notifier]) == 0
    assert len(notifier.messages) == 1


def test_stop_alert_outbox_on_failure(storage):
    config, fund, df = _setup(storage)
    assert check_stop_alerts(storage, config, fund, "X", df, [FailingNotifier()]) == 1
    assert storage.outbox_pending_count() == 1
    worker = WorkingNotifier()
    assert flush_outbox(storage, [worker]) == 1
    assert storage.outbox_pending_count() == 0
    assert len(worker.messages) == 1
