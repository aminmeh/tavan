"""SQLite persistence for the live dashboard (same DB, separate connection)."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS live_analysis (
    fund TEXT PRIMARY KEY, ts TEXT, payload_json TEXT
);
CREATE TABLE IF NOT EXISTS live_ai_analysis (
    fund TEXT PRIMARY KEY, ts TEXT, text TEXT, model TEXT,
    skills_hash TEXT, prompt_hash TEXT, status TEXT, verdict TEXT
);
CREATE TABLE IF NOT EXISTS live_fund_state (
    fund TEXT PRIMARY KEY, last_success_ts TEXT, last_error TEXT,
    latency_ms REAL, stale INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS live_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, fund TEXT, ts TEXT,
    price REAL, score REAL, verdict TEXT
);
"""


DEFAULT_INTERVAL = 3  # minutes between live refreshes


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


class LiveStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL;")
        with self._conn:
            self._conn.executescript(_SCHEMA)
        self._migrate_interval_default()

    def _migrate_interval_default(self) -> None:
        """Default refresh interval is now 3 minutes. An interval of 1 stored by the old
        default is moved to 3 once; a value chosen later in the UI is never touched."""
        settings = self.get_settings()
        if settings.get("interval_default_v3"):
            return
        updates: dict[str, Any] = {"interval_default_v3": True}
        if int(settings.get("interval_minutes", DEFAULT_INTERVAL) or DEFAULT_INTERVAL) == 1:
            updates["interval_minutes"] = DEFAULT_INTERVAL
        self.set_settings(updates)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> LiveStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- settings ------------------------------------------------------------
    def get_settings(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for row in self._conn.execute("SELECT key, value FROM live_settings"):
            try:
                out[row["key"]] = json.loads(row["value"])
            except json.JSONDecodeError:
                out[row["key"]] = row["value"]
        return out

    def set_settings(self, data: dict[str, Any]) -> None:
        with self._conn:
            for key, value in data.items():
                self._conn.execute(
                    "INSERT INTO live_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(value, ensure_ascii=False)),
                )

    def interval_minutes(self, default: int = 3) -> int:
        value = self.get_settings().get("interval_minutes", default)
        try:
            return max(1, min(60, int(value)))
        except (TypeError, ValueError):
            return default

    # -- analysis cache ------------------------------------------------------
    def save_analysis(self, fund: str, payload: dict[str, Any], ts: str | None = None) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO live_analysis (fund, ts, payload_json) VALUES (?, ?, ?) "
                "ON CONFLICT(fund) DO UPDATE SET ts = excluded.ts, payload_json = excluded.payload_json",
                (fund, ts or _now(), json.dumps(payload, ensure_ascii=False)),
            )

    def get_analysis(self, fund: str) -> dict[str, Any] | None:
        cur = self._conn.execute("SELECT * FROM live_analysis WHERE fund = ?", (fund,))
        row = cur.fetchone()
        if not row:
            return None
        payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
        payload["_ts"] = row["ts"]
        return payload

    def all_analysis(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for row in self._conn.execute("SELECT * FROM live_analysis"):
            payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
            payload["_ts"] = row["ts"]
            out[row["fund"]] = payload
        return out

    # -- AI analysis ---------------------------------------------------------
    def save_ai(
        self, fund: str, text: str, *, model: str | None, skills_hash: str,
        prompt_hash: str, status: str, verdict: str | None, ts: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(live_ai_analysis)")}
        if "meta_json" not in cols:
            with self._conn:
                self._conn.execute("ALTER TABLE live_ai_analysis ADD COLUMN meta_json TEXT")
        with self._conn:
            self._conn.execute(
                "INSERT INTO live_ai_analysis "
                "(fund, ts, text, model, skills_hash, prompt_hash, status, verdict, meta_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(fund) DO UPDATE SET ts=excluded.ts, text=excluded.text, "
                "model=excluded.model, skills_hash=excluded.skills_hash, "
                "prompt_hash=excluded.prompt_hash, status=excluded.status, verdict=excluded.verdict, "
                "meta_json=excluded.meta_json",
                (fund, ts or _now(), text, model, skills_hash, prompt_hash, status, verdict,
                 json.dumps(meta, ensure_ascii=False) if meta else None),
            )

    def get_ai(self, fund: str) -> dict[str, Any] | None:
        cur = self._conn.execute("SELECT * FROM live_ai_analysis WHERE fund = ?", (fund,))
        row = cur.fetchone()
        if not row:
            return None
        out = dict(row)
        try:
            out["meta"] = json.loads(out.pop("meta_json", None) or "null")
        except ValueError:
            out["meta"] = None
        return out

    # -- fund state ----------------------------------------------------------
    def update_state(
        self, fund: str, *, last_success_ts: str | None = None,
        last_error: str | None = None, latency_ms: float | None = None, stale: bool = False,
    ) -> None:
        existing = self.get_state(fund) or {}
        merged = {
            "fund": fund,
            "last_success_ts": last_success_ts or existing.get("last_success_ts"),
            "last_error": last_error,
            "latency_ms": latency_ms if latency_ms is not None else existing.get("latency_ms"),
            "stale": int(stale),
        }
        with self._conn:
            self._conn.execute(
                "INSERT INTO live_fund_state (fund, last_success_ts, last_error, latency_ms, stale) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(fund) DO UPDATE SET last_success_ts=excluded.last_success_ts, "
                "last_error=excluded.last_error, latency_ms=excluded.latency_ms, stale=excluded.stale",
                (merged["fund"], merged["last_success_ts"], merged["last_error"],
                 merged["latency_ms"], merged["stale"]),
            )

    def set_stale(self, fund: str, stale: bool) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE live_fund_state SET stale = ? WHERE fund = ?", (int(stale), fund)
            )

    def get_state(self, fund: str) -> dict[str, Any] | None:
        cur = self._conn.execute("SELECT * FROM live_fund_state WHERE fund = ?", (fund,))
        row = cur.fetchone()
        return dict(row) if row else None

    def all_states(self) -> dict[str, dict[str, Any]]:
        return {r["fund"]: dict(r) for r in self._conn.execute("SELECT * FROM live_fund_state")}

    # -- verdict history -----------------------------------------------------
    def add_history(self, fund: str, ts: str, price: float | None, score: float | None, verdict: str | None) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO live_history (fund, ts, price, score, verdict) VALUES (?, ?, ?, ?, ?)",
                (fund, ts, price, score, verdict),
            )

    def list_history(self, fund: str, limit: int = 20) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM live_history WHERE fund = ? ORDER BY id DESC LIMIT ?",
                (fund, limit),
            )
        ]
