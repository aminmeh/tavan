"""Paper-trading data fixes: preview decisions are flagged, default stops are on the tick."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.decision import Decision
from fund_monitor.agent.engine import run_cycle
from fund_monitor.agent.guards import GuardContext, apply_guard
from fund_monitor.agent.store import AgentStore
from fund_monitor.config import Config


def test_default_stop_is_on_the_tick():
    snap = {
        "symbol": "X", "ins_code": "X", "price": 45_330.0, "close": 45_330.0,
        "limit_up": 48_000.0, "limit_down": 42_600.0, "features": {},
        "analysis": {"verdict": "خرید قوی", "score": 40, "data_coverage": 0.9, "signal_confidence": 80.0},
        # In a trend regime (the BUY gate); no ATR -> the 8 % fallback stop.
        "trend": {"close": 45_330.0, "ema20": 44_000.0, "ema50": 42_000.0, "adx": 30.0, "trend_ok": True},
    }
    result = apply_guard(Decision(fund="X", action="BUY", quantity=10, confidence=90),
                         snap, None, {"cash": 10_000_000, "equity": 10_000_000}, AgentConfig(), [],
                         GuardContext())
    stop = result.decision.stop_price
    assert stop is not None and float(stop).is_integer()  # 41703.6 before the fix
    assert stop >= 45_330.0 * 0.92


def test_old_db_gets_dry_run_column(tmp_path):
    with AgentStore(tmp_path / "d.db") as store:
        store.add_decision(store.default_session_id, ins_code="X", action="BUY", dry_run=1)
        store.add_decision(store.default_session_id, ins_code="X", action="BUY")
        rows = store.list_decisions(store.default_session_id)
        assert sorted(int(r["dry_run"]) for r in rows) == [0, 1]


class _NoFundsProvider:
    def close(self) -> None:  # pragma: no cover - nothing to close
        pass


def test_dry_run_cycle_records_preview_flag(tmp_path):
    config = Config.model_validate(
        {"app": {"database_path": str(tmp_path / "e.db").replace("\\", "/")}, "funds": []}
    )
    with AgentStore(config.app.database_path) as store:
        thursday = dt.datetime(2026, 11, 12, 10, 0, tzinfo=ZoneInfo("Asia/Tehran"))
        result = run_cycle(store, config, AgentConfig(), _NoFundsProvider(), now=thursday, dry_run=True)
        assert result["skipped"] is None  # previews run even when the market is closed


def test_migration_flags_old_off_hours_decisions_as_previews(tmp_path):
    import sqlite3

    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE agent_decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, "
        "ins_code TEXT, ts TEXT, action TEXT, quantity REAL, order_type TEXT, limit_price REAL, "
        "stop_price REAL, confidence REAL, horizon TEXT, reasons_json TEXT, risks_json TEXT, "
        "raw_response TEXT, prompt_hash TEXT, skills_used_json TEXT, skills_hash TEXT, "
        "veto_reason TEXT, executed INTEGER DEFAULT 0)"
    )
    rows = [
        ("2026-11-11T05:07:22+00:00", 0),  # Wed 08:37 Tehran, before the open -> preview
        ("2026-11-11T07:00:00+00:00", 0),  # Wed 10:30 Tehran, market hours -> real, unfilled
        ("2026-11-12T07:00:00+00:00", 0),  # Thursday -> preview
        ("2026-11-11T07:00:00+00:00", 1),  # executed -> real
    ]
    conn.executemany("INSERT INTO agent_decisions (session_id, ts, executed) VALUES (1, ?, ?)", rows)
    conn.commit()
    conn.close()
    with AgentStore(db) as store:
        flags = [int(r["dry_run"]) for r in store._conn.execute("SELECT dry_run FROM agent_decisions ORDER BY id")]
    assert flags == [1, 0, 1, 0]
