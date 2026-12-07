"""AgentStore transactions must be atomic and nestable (SAVEPOINT based)."""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from fund_monitor.agent.store import AgentStore


def _trade_count(store: AgentStore, sid: int) -> int:
    return int(store._conn.execute(
        "SELECT COUNT(*) FROM paper_trades WHERE session_id = ?", (sid,)).fetchone()[0])


def test_tx_rollback_leaves_nothing(tmp_path):
    with AgentStore(tmp_path / "a.db") as store:
        sid = store.default_session_id
        store.set_cash(sid, 1_000_000)
        with pytest.raises(RuntimeError), store.transaction():
            store.set_cash(sid, 1)
            store.save_position(sid, "X", "X", quantity=10, avg_cost=100.0)
            raise RuntimeError("crash between steps")
        assert store.get_cash(sid) == 1_000_000
        assert store.get_position(sid, "X") is None
        assert _trade_count(store, sid) == 0


def test_tx_nested_commit_and_inner_rollback(tmp_path):
    with AgentStore(tmp_path / "b.db") as store:
        sid = store.default_session_id
        with store.transaction():
            store.set_cash(sid, 500)
            with pytest.raises(ValueError), store.transaction():
                store.set_cash(sid, 7)
                raise ValueError("inner")
            # the inner failure is rolled back, the outer block continues
            assert store.get_cash(sid) == 500
            store.set_cash(sid, 600)
        assert store.get_cash(sid) == 600
        assert store._tx_depth == 0
        assert not store._conn.in_transaction


def test_tx_committed_data_visible_to_other_connection(tmp_path):
    db = tmp_path / "c.db"
    with AgentStore(db) as store:
        sid = store.default_session_id
        with store.transaction():
            store.set_cash(sid, 42)
        other = sqlite3.connect(db)
        try:
            row = other.execute("SELECT cash_rial FROM paper_wallet WHERE session_id = ?", (sid,)).fetchone()
        finally:
            other.close()
        assert row[0] == 42


def test_schema_init_twice_on_existing_db(tmp_path):
    src = Path(__file__).resolve().parents[1] / "data" / "fund_monitor.db"
    db = tmp_path / "copy.db"
    if src.exists():
        shutil.copy(src, db)
    for _ in range(2):
        with AgentStore(db) as store:
            assert store.default_session_id > 0
            assert not store._conn.in_transaction
