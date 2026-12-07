"""Idempotent wallet reset (5 s dedupe) and the next session's band («دامنه جلسه بعد»)."""
from __future__ import annotations

from fund_monitor.agent.broker import PaperBroker
from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.store import AgentStore
from fund_monitor.data.storage import Storage
from fund_monitor.web.app import _trading_state


def _resets(store: AgentStore) -> int:
    return sum(1 for t in store.list_transactions(store.default_session_id) if t["type"] == "reset")


def test_double_reset_within_5s_is_ignored(tmp_path):
    with AgentStore(tmp_path / "a.db") as store:
        broker = PaperBroker(store, AgentConfig())
        assert broker.reset(50_000_000, ts="2026-11-11T08:00:00+00:00") is True
        assert broker.reset(50_000_000, ts="2026-11-11T08:00:03+00:00") is False   # double click
        assert _resets(store) == 1
        broker.deposit(1_000_000)                                                 # the wallet changed
        assert broker.reset(50_000_000, ts="2026-11-11T08:00:06+00:00") is True    # a later, deliberate reset
        assert broker.reset(70_000_000, ts="2026-11-11T08:00:07+00:00") is True    # a different amount
        assert _resets(store) == 3
        assert broker.cash() == 70_000_000


def test_next_session_band_from_latest_close(tmp_path):
    with Storage(tmp_path / "s.db") as storage:
        storage.upsert_market_state("IC3", close_price=45669.0, last_price=45700.0, prev_close=44000.0,
                                    updated_at="2026-11-12T12:00:00+00:00")
        ts = _trading_state(storage, "IC3")
    assert ts is not None
    assert ts["band_pct"] == 6.0
    # Inside the band after tick rounding (lower bound up, upper bound down): پیشران 42,929–48,409.
    assert (ts["next_band_lo"], ts["next_band_hi"]) == (42929.0, 48409.0)


def test_reset_of_an_untouched_wallet_is_a_no_op(tmp_path):
    with AgentStore(tmp_path / "u.db") as store:
        broker = PaperBroker(store, AgentConfig())
        assert broker.reset(20_000_000, ts="2026-11-11T05:00:00+00:00") is True
        # Minutes later, nothing happened in between: "set capital" then "reset" adds no row.
        assert broker.reset(20_000_000, ts="2026-11-11T05:10:00+00:00") is False
        assert _resets(store) == 1


def test_concurrent_double_click_writes_one_reset(tmp_path):
    import threading

    db = tmp_path / "c.db"
    with AgentStore(db) as store:
        PaperBroker(store, AgentConfig()).deposit(5_000_000)
    results: list[bool] = []

    def click() -> None:
        with AgentStore(db) as s:
            results.append(PaperBroker(s, AgentConfig()).reset(30_000_000))

    threads = [threading.Thread(target=click) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False, True]
    with AgentStore(db) as store:
        assert _resets(store) == 1


def test_existing_duplicate_reset_rows_are_removed_once(tmp_path):
    db = tmp_path / "d.db"
    with AgentStore(db) as store:
        sid = store.default_session_id
        store.add_transaction(sid, "initial", 1e9, ts="2026-11-11T04:51:34+00:00")
        store.add_transaction(sid, "reset", 2e9, ts="2026-11-11T05:00:56+00:00")
        store.add_transaction(sid, "reset", 2e9, ts="2026-11-11T05:00:58+00:00")   # the 08:30 duplicate
        store.add_transaction(sid, "reset", 2e9, ts="2026-11-12T05:00:00+00:00")   # a day later: kept
    with AgentStore(db) as store:
        rows = store.list_transactions(store.default_session_id)
        assert [r["created_at"] for r in rows if r["type"] == "reset"] == [
            "2026-11-11T05:00:58+00:00", "2026-11-12T05:00:00+00:00"]
