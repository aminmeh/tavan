"""Phase 9 CLI tests: check-nav and test-alert (offline)."""
from __future__ import annotations

import argparse
import datetime as dt

from fund_monitor.cli import cmd_check_nav, cmd_test_alert
from fund_monitor.data.models import DailyBar, NavInfo
from fund_monitor.data.storage import Storage

INS_CODE = "17914401175772326"


def _write_config(tmp_path, notifiers="[console]"):
    db = tmp_path / "cli9.db"
    db_posix = str(db).replace("\\", "/")
    path = tmp_path / "config.yaml"
    path.write_text(
        f"""
app:
  database_path: "{db_posix}"
funds:
  - symbol: اهرم
    display_name: اهرم
    ins_code: "{INS_CODE}"
    start_date: "2025-08-01"
alerts:
  notifiers: {notifiers}
""",
        encoding="utf-8",
    )
    return path, db


def _seed(db):
    base = dt.date(2025, 8, 1)
    bars = []
    for i in range(10):
        d = base + dt.timedelta(days=i)
        bars.append(
            DailyBar(
                date=d.year * 10000 + d.month * 100 + d.day,
                open=100,
                high=101,
                low=99,
                close=100 + i,
                last=100 + i,
                prev_close=99 + i,
                volume=1000,
                value=100000,
                trades=10,
            )
        )
    with Storage(db) as storage:
        storage.upsert_prices(INS_CODE, bars)
        storage.upsert_nav(INS_CODE, NavInfo(INS_CODE, bars[-1].date, 90.0, 91.0))


def test_check_nav_runs(tmp_path):
    path, db = _write_config(tmp_path)
    _seed(db)
    assert cmd_check_nav(argparse.Namespace(config=str(path))) == 0


def test_test_alert_console_success(tmp_path):
    path, _ = _write_config(tmp_path)
    assert cmd_test_alert(argparse.Namespace(config=str(path))) == 0


def test_test_alert_no_notifiers(tmp_path):
    path, _ = _write_config(tmp_path, notifiers="[unknown]")
    assert cmd_test_alert(argparse.Namespace(config=str(path))) == 1
