"""Fund repository + funds CLI tests (offline)."""
from __future__ import annotations

import argparse

from fund_monitor.cli import (
    cmd_funds_add,
    cmd_funds_disable,
    cmd_funds_enable,
    cmd_funds_list,
    cmd_funds_remove,
)
from fund_monitor.config import Config, FundConfig
from fund_monitor.data.funds import FundRepository, load_funds_into_config
from fund_monitor.data.models import DailyBar


def _bar(date: int) -> DailyBar:
    return DailyBar(date, 10, 11, 9, 10, 10, 9, 100, 1000, 5)


def test_repository_crud(storage):
    repo = FundRepository(storage)
    assert repo.seed_from_config([FundConfig(symbol="A", ins_code="1", start_date="2025-01-01"), FundConfig(symbol="B", ins_code="2", start_date="2025-01-01")]) == 2
    assert repo.count() == 2
    assert {f.symbol for f in repo.list_all()} == {"A", "B"}

    repo.set_active("A", False)
    assert {f.symbol for f in repo.list_active()} == {"B"}

    repo.add(FundConfig(symbol="C", ins_code="3", start_date="2025-01-01"))
    assert repo.get("C") is not None
    assert repo.get("C").ins_code == "3"

    assert repo.remove("B") is True
    assert repo.get("B") is None  # tracking entry removed, history kept

    storage.upsert_prices("3", [_bar(20250101)])
    assert repo.remove("C", purge=True) is True
    assert repo.get("C") is None
    assert storage.count_prices("3") == 0


def test_load_funds_into_config(storage):
    config = Config.model_validate(
        {"funds": [{"symbol": "A", "ins_code": "1", "start_date": "2025-01-01"}]}
    )
    load_funds_into_config(config, storage)
    assert [f.symbol for f in config.funds] == ["A"]

    FundRepository(storage).set_active("A", False)
    load_funds_into_config(config, storage)
    assert config.funds == []


def _write_config(tmp_path):
    path = tmp_path / "config.yaml"
    db = str(tmp_path / "funds.db").replace("\\", "/")
    path.write_text(
        f"""
app:
  database_path: "{db}"
funds: []
alerts:
  notifiers: [console]
""",
        encoding="utf-8",
    )
    return path


def _add_args(path, symbol="TEST", ins_code="999"):
    return argparse.Namespace(
        config=str(path),
        symbol=symbol,
        start_date=None,
        up=20.0,
        down=-20.0,
        stop_pct=None,
        ins_code=ins_code,
    )


def test_cli_funds_add_list_toggle_remove(tmp_path):
    path = _write_config(tmp_path)
    assert cmd_funds_add(_add_args(path)) == 0
    # Duplicate add is rejected.
    assert cmd_funds_add(_add_args(path)) == 1
    assert cmd_funds_list(argparse.Namespace(config=str(path))) == 0
    assert cmd_funds_disable(argparse.Namespace(config=str(path), symbol="TEST")) == 0
    assert cmd_funds_enable(argparse.Namespace(config=str(path), symbol="TEST")) == 0
    assert cmd_funds_remove(argparse.Namespace(config=str(path), symbol="TEST", purge=False)) == 0
    assert cmd_funds_remove(argparse.Namespace(config=str(path), symbol="NOPE", purge=False)) == 1
