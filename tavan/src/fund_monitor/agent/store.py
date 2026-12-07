"""SQLite persistence for the paper-trading agent (separate connection, same DB)."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS agent_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, created_at TEXT, is_active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS paper_wallet (
    session_id INTEGER PRIMARY KEY, cash_rial REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS wallet_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, type TEXT, amount_rial REAL,
    created_at TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS paper_positions (
    session_id INTEGER, ins_code TEXT, symbol TEXT, quantity REAL DEFAULT 0,
    avg_cost REAL DEFAULT 0, realized_pnl REAL DEFAULT 0, fees_paid REAL DEFAULT 0,
    stop_price REAL, opened_at TEXT, updated_at TEXT, PRIMARY KEY (session_id, ins_code)
);
CREATE TABLE IF NOT EXISTS paper_stops (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, ins_code TEXT,
    ts TEXT, price REAL
);
CREATE TABLE IF NOT EXISTS paper_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, ins_code TEXT, symbol TEXT,
    side TEXT, order_type TEXT, quantity REAL, limit_price REAL, status TEXT,
    filled_qty REAL DEFAULT 0, avg_fill_price REAL DEFAULT 0, created_at TEXT,
    updated_at TEXT, ttl_cycles INTEGER DEFAULT 3, low_confidence INTEGER DEFAULT 0, note TEXT
);
CREATE TABLE IF NOT EXISTS paper_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, ins_code TEXT, symbol TEXT,
    side TEXT, quantity REAL, price REAL, fee REAL, realized_pnl REAL,
    created_at TEXT, low_confidence INTEGER DEFAULT 0, reason TEXT
);
CREATE TABLE IF NOT EXISTS paper_equity (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, ts TEXT,
    cash REAL, positions_value REAL, equity REAL
);
CREATE TABLE IF NOT EXISTS agent_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ins_code TEXT, ts TEXT, price REAL, close REAL,
    high REAL, low REAL, volume REAL, value REAL, nav REAL, bubble REAL,
    book_json TEXT, features_json TEXT, flow_json TEXT
);
CREATE TABLE IF NOT EXISTS agent_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, ins_code TEXT, ts TEXT,
    action TEXT, quantity REAL, order_type TEXT, limit_price REAL, stop_price REAL,
    confidence REAL, horizon TEXT, reasons_json TEXT, risks_json TEXT, raw_response TEXT,
    prompt_hash TEXT, skills_used_json TEXT, skills_hash TEXT, veto_reason TEXT,
    executed INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS agent_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, created_at TEXT,
    from_date TEXT, to_date TEXT, numbers_json TEXT, analysis_text TEXT, model TEXT, status TEXT
);
CREATE TABLE IF NOT EXISTS agent_skills (
    name TEXT NOT NULL, description TEXT, enabled INTEGER DEFAULT 1, body TEXT,
    rules_json TEXT, updated_at TEXT, scope TEXT NOT NULL DEFAULT 'agent',
    PRIMARY KEY (name, scope)
);
CREATE TABLE IF NOT EXISTS skill_files (
    name TEXT NOT NULL, scope TEXT NOT NULL, sha256 TEXT, imported_at TEXT,
    PRIMARY KEY (name, scope)
);
CREATE INDEX IF NOT EXISTS idx_agent_snap_ts ON agent_snapshots (ins_code, ts);
CREATE INDEX IF NOT EXISTS idx_agent_trades_ts ON paper_trades (session_id, created_at);
"""


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


class AgentStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = OFF;")
        self._tx_depth = 0
        self._conn.execute("PRAGMA journal_mode = WAL;")
        # DDL runs outside any transaction; executescript commits implicitly.
        self._conn.executescript(_SCHEMA)
        # Migration: add the skills scope column on older databases.
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(agent_skills)")}
        if "scope" not in cols:
            self._conn.execute("ALTER TABLE agent_skills ADD COLUMN scope TEXT DEFAULT 'agent'")
        self._migrate_skills_key()
        # Migration: accounting-epoch tags (id of the reset/initial transaction a row
        # belongs to) and the protective stop carried by an order to its position.
        for table, column, decl in (
            ("paper_trades", "epoch", "INTEGER"),
            ("paper_equity", "epoch", "INTEGER"),
            ("paper_orders", "stop_price", "REAL"),
            # 1 = decision from a preview (dry run): never meant to be executed.
            ("agent_decisions", "dry_run", "INTEGER DEFAULT 0"),
            # What a decision was based on: the score (same function as the detail page),
            # the as_of day of that score, and the price used with its basis.
            ("agent_decisions", "score", "REAL"),
            ("agent_decisions", "score_as_of", "INTEGER"),
            ("agent_decisions", "ref_price", "REAL"),
            ("agent_decisions", "price_basis", "TEXT"),
        ):
            existing = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
                if (table, column) == ("agent_decisions", "dry_run"):
                    self._flag_old_previews()
        self.default_session_id = self.ensure_session("default")
        self._drop_duplicate_resets()

    def _drop_duplicate_resets(self) -> None:
        """Remove no-op duplicates written before reset became idempotent.

        Two consecutive 'reset' rows of the same session with the same amount less than
        60 s apart, nothing in between and no trade / order / equity row in between:
        the EARLIER row is the duplicate (the later one is the epoch that later rows
        reference). Idempotent; touches nothing else.
        """
        rows = [dict(r) for r in self._conn.execute(
            "SELECT id, session_id, type, amount_rial, created_at FROM wallet_transactions ORDER BY session_id, id")]
        drop: list[int] = []
        for a, b in zip(rows, rows[1:], strict=False):
            if a["session_id"] != b["session_id"] or a["type"] != "reset" or b["type"] != "reset":
                continue
            if abs(float(a["amount_rial"]) - float(b["amount_rial"])) >= 0.5:
                continue
            try:
                ta = dt.datetime.fromisoformat(str(a["created_at"]))
                tb = dt.datetime.fromisoformat(str(b["created_at"]))
                if ta.tzinfo is None:
                    ta = ta.replace(tzinfo=dt.UTC)
                if tb.tzinfo is None:
                    tb = tb.replace(tzinfo=dt.UTC)
            except ValueError:
                continue
            if not 0 <= (tb - ta).total_seconds() < 60:
                continue
            between = 0
            for table, col in (("paper_trades", "created_at"), ("paper_orders", "created_at"),
                               ("paper_equity", "ts")):
                cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
                if col not in cols:
                    continue
                between += self._conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE session_id = ? AND {col} > ? AND {col} < ?",
                    (a["session_id"], a["created_at"], b["created_at"])).fetchone()[0]
                if "epoch" in cols:
                    between += self._conn.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE epoch = ?", (a["id"],)).fetchone()[0]
            if between == 0:
                drop.append(int(a["id"]))
        if drop:
            with self.transaction():
                self._conn.executemany("DELETE FROM wallet_transactions WHERE id = ?", [(i,) for i in drop])

    def _flag_old_previews(self) -> None:
        """One-off, when the dry_run column is added: a real cycle never runs while the
        market is closed, so an unexecuted decision stored outside Sat-Wed 09:00-12:30
        Tehran time can only have come from the preview button."""
        tehran = "datetime(ts, '+3 hours', '+30 minutes')"
        self._conn.execute(
            "UPDATE agent_decisions SET dry_run = 1 WHERE COALESCE(executed, 0) = 0 AND ("
            f"time({tehran}) < '09:00:00' OR time({tehran}) >= '12:30:00' "
            f"OR strftime('%w', {tehran}) IN ('4', '5'))"
        )

    def _migrate_skills_key(self) -> None:
        """Old DBs keyed skills by name only, so the same name in the 'agent' and
        'analysis' scopes overwrote each other. Rebuild with key (name, scope)."""
        pk = [r["name"] for r in self._conn.execute("PRAGMA table_info(agent_skills)") if r["pk"]]
        if pk != ["name"]:
            return
        with self.transaction():
            self._conn.execute("ALTER TABLE agent_skills RENAME TO agent_skills_old")
            self._conn.execute(
                "CREATE TABLE agent_skills ("
                "name TEXT NOT NULL, description TEXT, enabled INTEGER DEFAULT 1, body TEXT, "
                "rules_json TEXT, updated_at TEXT, scope TEXT NOT NULL DEFAULT 'agent', "
                "PRIMARY KEY (name, scope))"
            )
            self._conn.execute(
                "INSERT INTO agent_skills (name, description, enabled, body, rules_json, "
                "updated_at, scope) SELECT name, description, enabled, body, rules_json, "
                "updated_at, COALESCE(scope, 'agent') FROM agent_skills_old"
            )
            self._conn.execute("DROP TABLE agent_skills_old")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> AgentStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Atomic block. Nested calls use SAVEPOINTs; the outermost RELEASE commits.

        The connection runs with ``isolation_level=None`` (autocommit), so nothing is
        committed implicitly in the middle of a block. Never call ``executescript`` or
        ``self._conn.commit()`` inside a transaction: both commit early.
        """
        name = f"sp{self._tx_depth}"
        self._conn.execute(f"SAVEPOINT {name}")
        self._tx_depth += 1
        try:
            yield
        except BaseException:
            self._conn.execute(f"ROLLBACK TO {name}")
            self._conn.execute(f"RELEASE {name}")
            raise
        else:
            self._conn.execute(f"RELEASE {name}")
        finally:
            self._tx_depth -= 1

    # -- settings ------------------------------------------------------------
    def get_settings(self) -> dict[str, Any]:
        cur = self._conn.execute("SELECT key, value FROM agent_settings")
        out: dict[str, Any] = {}
        for row in cur.fetchall():
            try:
                out[row["key"]] = json.loads(row["value"])
            except json.JSONDecodeError:
                out[row["key"]] = row["value"]
        return out

    def set_settings(self, data: dict[str, Any]) -> None:
        with self.transaction():
            for key, value in data.items():
                self._conn.execute(
                    "INSERT INTO agent_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(value, ensure_ascii=False)),
                )

    # -- sessions & wallet ---------------------------------------------------
    def ensure_session(self, name: str) -> int:
        cur = self._conn.execute("SELECT id FROM agent_sessions WHERE name = ?", (name,))
        row = cur.fetchone()
        if row:
            return int(row["id"])
        with self.transaction():
            cur = self._conn.execute(
                "INSERT INTO agent_sessions (name, created_at) VALUES (?, ?)", (name, _now())
            )
            sid = int(cur.lastrowid or 0)
            self._conn.execute(
                "INSERT INTO paper_wallet (session_id, cash_rial) VALUES (?, 0)", (sid,)
            )
        return sid

    def list_sessions(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute("SELECT * FROM agent_sessions ORDER BY id")]

    def get_cash(self, session_id: int) -> float:
        cur = self._conn.execute(
            "SELECT cash_rial FROM paper_wallet WHERE session_id = ?", (session_id,)
        )
        row = cur.fetchone()
        return float(row["cash_rial"]) if row else 0.0

    def set_cash(self, session_id: int, cash: float) -> None:
        with self.transaction():
            self._conn.execute(
                "INSERT INTO paper_wallet (session_id, cash_rial) VALUES (?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET cash_rial = excluded.cash_rial",
                (session_id, cash),
            )

    def add_transaction(
        self, session_id: int, type_: str, amount_rial: float, note: str = "", ts: str | None = None
    ) -> None:
        with self.transaction():
            self._conn.execute(
                "INSERT INTO wallet_transactions (session_id, type, amount_rial, created_at, note) "
                "VALUES (?, ?, ?, ?, ?)",
                (session_id, type_, amount_rial, ts or _now(), note),
            )

    def list_transactions(self, session_id: int) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM wallet_transactions WHERE session_id = ? ORDER BY id", (session_id,)
            )
        ]

    def epoch_id(self, session_id: int) -> int | None:
        """Id of the latest reset/initial row (start of the accounting epoch)."""
        row = self._conn.execute(
            "SELECT id FROM wallet_transactions WHERE session_id = ? "
            "AND type IN ('reset', 'initial') ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return int(row["id"]) if row else None

    def _epoch_start(self, session_id: int) -> tuple[int | None, str | None]:
        """(epoch transaction id, its timestamp) for the current accounting epoch."""
        row = self._conn.execute(
            "SELECT id, created_at FROM wallet_transactions WHERE session_id = ? "
            "AND type IN ('reset', 'initial') ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return (int(row["id"]), row["created_at"]) if row else (None, None)

    def _epoch_rows(self, table: str, ts_col: str, session_id: int) -> list[dict[str, Any]]:
        epoch, epoch_ts = self._epoch_start(session_id)
        if epoch is None:
            query, params = f"SELECT * FROM {table} WHERE session_id = ?", [session_id]
        else:
            # Rows written since the epoch column exists carry it; older rows fall
            # back to their timestamp.
            query = (
                f"SELECT * FROM {table} WHERE session_id = ? AND "
                f"(epoch = ? OR (epoch IS NULL AND {ts_col} >= ?))"
            )
            params = [session_id, epoch, epoch_ts]
        return [dict(r) for r in self._conn.execute(query + " ORDER BY id", params)]

    def epoch_trades(self, session_id: int) -> list[dict[str, Any]]:
        """Trades of the current accounting epoch only."""
        return self._epoch_rows("paper_trades", "created_at", session_id)

    def epoch_equity(self, session_id: int) -> list[dict[str, Any]]:
        """Equity rows of the current accounting epoch only."""
        return self._epoch_rows("paper_equity", "ts", session_id)

    def epoch_transactions(self, session_id: int) -> list[dict[str, Any]]:
        """Wallet transactions from the epoch start (the reset/initial row included)."""
        epoch = self.epoch_id(session_id)
        return [
            tx for tx in self.list_transactions(session_id)
            if epoch is None or int(tx["id"]) >= epoch
        ]

    def net_contributions(self, session_id: int) -> float:
        """Contributions in the current epoch (since the last reset/initial)."""
        epoch = self.epoch_id(session_id)
        total = 0.0
        for tx in self.list_transactions(session_id):
            if epoch is not None and int(tx["id"]) < epoch:
                continue
            if tx["type"] in {"initial", "reset", "deposit"}:
                total += float(tx["amount_rial"])
            elif tx["type"] == "withdraw":
                total -= float(tx["amount_rial"])
        return total

    # -- positions -----------------------------------------------------------
    def list_positions(self, session_id: int) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM paper_positions WHERE session_id = ? AND quantity > 0", (session_id,)
            )
        ]

    def positions(self, session_id: int) -> list[dict[str, Any]]:
        return self.list_positions(session_id)

    def get_position(self, session_id: int, ins_code: str) -> dict[str, Any] | None:
        cur = self._conn.execute(
            "SELECT * FROM paper_positions WHERE session_id = ? AND ins_code = ?",
            (session_id, ins_code),
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def save_position(
        self, session_id: int, ins_code: str, symbol: str, ts: str | None = None, **fields: Any
    ) -> None:
        existing = self.get_position(session_id, ins_code) or {}
        merged = {**existing, **fields, "session_id": session_id, "ins_code": ins_code, "symbol": symbol}
        merged["updated_at"] = ts or _now()
        if "opened_at" not in merged or merged["opened_at"] is None:
            merged["opened_at"] = ts or _now()
        cols = [
            "session_id", "ins_code", "symbol", "quantity", "avg_cost",
            "realized_pnl", "fees_paid", "stop_price", "opened_at", "updated_at",
        ]
        values = [merged.get(c, 0 if c in {"quantity", "avg_cost", "realized_pnl", "fees_paid"} else None) for c in cols]
        with self.transaction():
            self._conn.execute(
                f"INSERT INTO paper_positions ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
                f"ON CONFLICT(session_id, ins_code) DO UPDATE SET "
                + ", ".join(f"{c}=excluded.{c}" for c in cols if c not in {"session_id", "ins_code"}),
                values,
            )

    def add_stop(self, session_id: int, ins_code: str, price: float, ts: str | None = None) -> None:
        with self.transaction():
            self._conn.execute(
                "INSERT INTO paper_stops (session_id, ins_code, ts, price) VALUES (?, ?, ?, ?)",
                (session_id, ins_code, ts or _now(), price),
            )

    def last_stop(self, session_id: int, ins_code: str) -> dict[str, Any] | None:
        cur = self._conn.execute(
            "SELECT * FROM paper_stops WHERE session_id = ? AND ins_code = ? ORDER BY id DESC LIMIT 1",
            (session_id, ins_code),
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def delete_position(self, session_id: int, ins_code: str) -> None:
        with self.transaction():
            self._conn.execute(
                "DELETE FROM paper_positions WHERE session_id = ? AND ins_code = ?",
                (session_id, ins_code),
            )

    # -- orders --------------------------------------------------------------
    def add_order(self, session_id: int, **fields: Any) -> int:
        cols = [
            "session_id", "ins_code", "symbol", "side", "order_type", "quantity",
            "limit_price", "status", "filled_qty", "avg_fill_price", "created_at",
            "updated_at", "ttl_cycles", "low_confidence", "note", "stop_price",
        ]
        fields["session_id"] = session_id
        fields.setdefault("status", "OPEN")
        fields.setdefault("filled_qty", 0)
        fields.setdefault("avg_fill_price", 0)
        fields.setdefault("ttl_cycles", 3)
        fields.setdefault("low_confidence", 0)
        ts = fields.pop("ts", None)
        fields["created_at"] = ts or _now()
        fields["updated_at"] = ts or _now()
        values = [fields.get(c) for c in cols]
        with self.transaction():
            cur = self._conn.execute(
                f"INSERT INTO paper_orders ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                values,
            )
            return int(cur.lastrowid or 0)

    def list_open_orders(self, session_id: int) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM paper_orders WHERE session_id = ? AND status = 'OPEN' ORDER BY id",
                (session_id,),
            )
        ]

    def update_order(self, order_id: int, ts: str | None = None, **fields: Any) -> None:
        fields["updated_at"] = ts or _now()
        with self.transaction():
            self._conn.execute(
                f"UPDATE paper_orders SET {', '.join(f'{k}=?' for k in fields)} WHERE id = ?",
                (*fields.values(), order_id),
            )

    def cancel_open_orders(self, session_id: int, ts: str | None = None) -> int:
        with self.transaction():
            cur = self._conn.execute(
                "UPDATE paper_orders SET status = 'CANCELLED', updated_at = ? "
                "WHERE session_id = ? AND status = 'OPEN'",
                (ts or _now(), session_id),
            )
            return int(cur.rowcount or 0)

    def expire_day_orders(self, session_id: int, ts: str | None = None) -> int:
        with self.transaction():
            cur = self._conn.execute(
                "UPDATE paper_orders SET status = 'EXPIRED', updated_at = ? "
                "WHERE session_id = ? AND status = 'OPEN'",
                (ts or _now(), session_id),
            )
            return int(cur.rowcount or 0)

    # -- trades --------------------------------------------------------------
    def add_trade(self, session_id: int, **fields: Any) -> None:
        cols = [
            "session_id", "ins_code", "symbol", "side", "quantity", "price", "fee",
            "realized_pnl", "created_at", "low_confidence", "reason", "epoch",
        ]
        fields["created_at"] = fields.pop("ts", None) or _now()
        fields["session_id"] = session_id
        fields["epoch"] = self.epoch_id(session_id)
        fields.setdefault("fee", 0)
        fields.setdefault("realized_pnl", 0)
        fields.setdefault("low_confidence", 0)
        fields.setdefault("reason", "")
        with self.transaction():
            self._conn.execute(
                f"INSERT INTO paper_trades ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [fields.get(c) for c in cols],
            )

    def list_trades(self, session_id: int, from_ts: str | None = None, to_ts: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM paper_trades WHERE session_id = ?"
        params: list[Any] = [session_id]
        if from_ts:
            query += " AND created_at >= ?"
            params.append(from_ts)
        if to_ts:
            query += " AND created_at <= ?"
            params.append(to_ts)
        query += " ORDER BY id"
        return [dict(r) for r in self._conn.execute(query, params)]

    # -- equity --------------------------------------------------------------
    def add_equity(
        self, session_id: int, cash: float, positions_value: float, equity: float,
        ts: str | None = None,
    ) -> None:
        with self.transaction():
            self._conn.execute(
                "INSERT INTO paper_equity (session_id, ts, cash, positions_value, equity, epoch) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, ts or _now(), cash, positions_value, equity, self.epoch_id(session_id)),
            )

    def list_equity(self, session_id: int) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM paper_equity WHERE session_id = ? ORDER BY id", (session_id,)
            )
        ]

    # -- snapshots -----------------------------------------------------------
    def add_snapshot(self, ins_code: str, **fields: Any) -> None:
        cols = [
            "ins_code", "ts", "price", "close", "high", "low", "volume", "value",
            "nav", "bubble", "book_json", "features_json", "flow_json",
        ]
        fields["ts"] = _now()
        fields["ins_code"] = ins_code
        with self.transaction():
            self._conn.execute(
                f"INSERT INTO agent_snapshots ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [fields.get(c) for c in cols],
            )

    def list_snapshots(self, ins_code: str, from_ts: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        query = "SELECT * FROM agent_snapshots WHERE ins_code = ?"
        params: list[Any] = [ins_code]
        if from_ts:
            query += " AND ts >= ?"
            params.append(from_ts)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self._conn.execute(query, params)]

    # -- decisions -----------------------------------------------------------
    def add_decision(self, session_id: int, **fields: Any) -> None:
        cols = [
            "session_id", "ins_code", "ts", "action", "quantity", "order_type",
            "limit_price", "stop_price", "confidence", "horizon", "reasons_json",
            "risks_json", "raw_response", "prompt_hash", "skills_used_json",
            "skills_hash", "veto_reason", "executed", "dry_run",
            "score", "score_as_of", "ref_price", "price_basis",
        ]
        fields["ts"] = _now()
        fields.setdefault("dry_run", 0)
        fields["session_id"] = session_id
        fields.setdefault("executed", 0)
        with self.transaction():
            self._conn.execute(
                f"INSERT INTO agent_decisions ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [fields.get(c) for c in cols],
            )

    def list_decisions(self, session_id: int, limit: int = 100) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM agent_decisions WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session_id, limit),
            )
        ]

    # -- reports -------------------------------------------------------------
    def add_report(self, session_id: int, **fields: Any) -> int:
        cols = ["session_id", "created_at", "from_date", "to_date", "numbers_json", "analysis_text", "model", "status"]
        fields["created_at"] = _now()
        fields["session_id"] = session_id
        with self.transaction():
            cur = self._conn.execute(
                f"INSERT INTO agent_reports ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [fields.get(c) for c in cols],
            )
            return int(cur.lastrowid or 0)

    def list_reports(self, session_id: int, limit: int = 50) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM agent_reports WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session_id, limit),
            )
        ]

    def get_report(self, report_id: int) -> dict[str, Any] | None:
        cur = self._conn.execute("SELECT * FROM agent_reports WHERE id = ?", (report_id,))
        row = cur.fetchone()
        return dict(row) if row else None

    # -- skills --------------------------------------------------------------
    def list_skills(self, scope: str | None = None) -> list[dict[str, Any]]:
        if scope:
            cur = self._conn.execute(
                "SELECT * FROM agent_skills WHERE scope = ? ORDER BY name", (scope,)
            )
        else:
            cur = self._conn.execute("SELECT * FROM agent_skills ORDER BY name")
        return [dict(r) for r in cur.fetchall()]

    def get_skill(self, name: str, scope: str = "agent") -> dict[str, Any] | None:
        cur = self._conn.execute(
            "SELECT * FROM agent_skills WHERE name = ? AND scope = ?", (name, scope)
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def save_skill(
        self,
        name: str,
        description: str,
        enabled: bool,
        body: str,
        rules: dict[str, Any],
        scope: str = "agent",
    ) -> None:
        with self.transaction():
            self._conn.execute(
                "INSERT INTO agent_skills "
                "(name, description, enabled, body, rules_json, updated_at, scope) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(name, scope) DO UPDATE SET description=excluded.description, "
                "enabled=excluded.enabled, body=excluded.body, rules_json=excluded.rules_json, "
                "updated_at=excluded.updated_at",
                (
                    name, description, int(enabled), body,
                    json.dumps(rules, ensure_ascii=False), _now(), scope,
                ),
            )

    def get_skill_file_hash(self, name: str, scope: str) -> str | None:
        row = self._conn.execute(
            "SELECT sha256 FROM skill_files WHERE name = ? AND scope = ?", (name, scope)
        ).fetchone()
        return row["sha256"] if row else None

    def set_skill_file_hash(self, name: str, scope: str, digest: str) -> None:
        with self.transaction():
            self._conn.execute(
                "INSERT INTO skill_files (name, scope, sha256, imported_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(name, scope) DO UPDATE SET sha256 = excluded.sha256, "
                "imported_at = excluded.imported_at",
                (name, scope, digest, _now()),
            )

    def delete_skill(self, name: str, scope: str = "agent") -> None:
        with self.transaction():
            self._conn.execute(
                "DELETE FROM agent_skills WHERE name = ? AND scope = ?", (name, scope)
            )
