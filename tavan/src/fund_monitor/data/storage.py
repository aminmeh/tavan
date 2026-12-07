"""SQLite repository: price history, NAV history, alert state, analysis results.

Design notes:
- One row per ``(ins_code, date)`` so re-fetching the same day never duplicates.
- ``upsert_prices`` reports how many *new* rows were inserted, which lets the
  fetch pipeline skip already-stored history.
- Dates are stored as TSETMC ``YYYYMMDD`` integers.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pandas as pd

from fund_monitor.data.models import (
    Adjustment,
    ClientType,
    DailyBar,
    NavInfo,
    ResolutionResult,
    SearchResult,
    ShareChange,
)


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS funds (
    symbol            TEXT PRIMARY KEY,
    display_name      TEXT,
    ins_code          TEXT,
    start_date        TEXT,
    thresholds        TEXT,
    up_threshold_pct  REAL,
    down_threshold_pct REAL,
    manual_stop       REAL,
    manual_stop_pct   REAL,
    entry_price       REAL,
    active            INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT,
    updated_at        TEXT
);

CREATE TABLE IF NOT EXISTS instruments (
    ins_code    TEXT PRIMARY KEY,
    ticker      TEXT,
    name        TEXT,
    flow        INTEGER,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS symbol_cache (
    term_key    TEXT PRIMARY KEY,
    ins_code    TEXT,
    ticker      TEXT,
    name        TEXT,
    ambiguous   INTEGER DEFAULT 0,
    found       INTEGER DEFAULT 1,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS index_prices (
    ins_code   TEXT NOT NULL,
    date       INTEGER NOT NULL,
    close      REAL,
    high       REAL,
    low        REAL,
    PRIMARY KEY (ins_code, date)
);

CREATE TABLE IF NOT EXISTS prices (
    ins_code   TEXT NOT NULL,
    date       INTEGER NOT NULL,
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL,
    last       REAL,
    prev_close REAL,
    volume     REAL,
    value      REAL,
    trades     REAL,
    PRIMARY KEY (ins_code, date)
);

CREATE TABLE IF NOT EXISTS nav (
    ins_code  TEXT NOT NULL,
    date      INTEGER NOT NULL,
    redeem    REAL,
    subscribe REAL,
    PRIMARY KEY (ins_code, date)
);

CREATE TABLE IF NOT EXISTS adjustments (
    ins_code TEXT NOT NULL,
    date     INTEGER NOT NULL,
    raw      TEXT,
    PRIMARY KEY (ins_code, date)
);

CREATE TABLE IF NOT EXISTS share_changes (
    ins_code   TEXT NOT NULL,
    date       INTEGER NOT NULL,
    old_shares REAL,
    new_shares REAL,
    raw        TEXT,
    PRIMARY KEY (ins_code, date)
);

CREATE TABLE IF NOT EXISTS client_type (
    ins_code    TEXT NOT NULL,
    date        INTEGER NOT NULL,
    buy_i_volume REAL, buy_n_volume REAL, buy_i_value REAL, buy_n_value REAL,
    sell_i_volume REAL, sell_n_volume REAL, sell_i_value REAL, sell_n_value REAL,
    buy_i_count REAL, buy_n_count REAL, sell_i_count REAL, sell_n_count REAL,
    PRIMARY KEY (ins_code, date)
);

CREATE TABLE IF NOT EXISTS alert_state (
    ins_code        TEXT NOT NULL,
    threshold       REAL NOT NULL,
    armed           INTEGER NOT NULL DEFAULT 1,
    last_fired_date INTEGER,
    last_value      REAL,
    PRIMARY KEY (ins_code, threshold)
);

CREATE TABLE IF NOT EXISTS flow_alert_state (
    ins_code        TEXT NOT NULL,
    event           TEXT NOT NULL,
    last_fired_date INTEGER,
    PRIMARY KEY (ins_code, event)
);

CREATE TABLE IF NOT EXISTS base_prices (
    ins_code   TEXT PRIMARY KEY,
    start_date INTEGER,
    base_date  INTEGER,
    base_price REAL,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS positions (
    ins_code            TEXT PRIMARY KEY,
    entry_date          INTEGER,
    entry_price         REAL,
    initial_stop        REAL,
    manual_stop         REAL,
    manual_stop_pct     REAL,
    highest_since_entry REAL,
    trailing_stop       REAL,
    status              TEXT NOT NULL DEFAULT 'open',
    updated_at          TEXT
);

CREATE TABLE IF NOT EXISTS outbox (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   TEXT,
    message      TEXT NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT,
    delivered_at TEXT,
    kind         TEXT,
    ins_code     TEXT,
    dedupe_key   TEXT,
    payload      TEXT
);

CREATE INDEX IF NOT EXISTS idx_outbox_pending ON outbox (delivered_at, attempts);

CREATE TABLE IF NOT EXISTS snapshots (
    ins_code   TEXT NOT NULL,
    date       INTEGER NOT NULL,
    verdict    TEXT,
    flow_label TEXT,
    regime     TEXT,
    score      REAL,
    PRIMARY KEY (ins_code, date)
);

CREATE TABLE IF NOT EXISTS analysis_results (
    ins_code TEXT NOT NULL,
    date     INTEGER NOT NULL,
    verdict  TEXT,
    score    REAL,
    payload  TEXT,
    PRIMARY KEY (ins_code, date)
);

-- Latest live state per fund (update_all): trading status, prices and the allowed band.
CREATE TABLE IF NOT EXISTS market_state (
    ins_code     TEXT PRIMARY KEY,
    updated_at   TEXT,
    d_even       INTEGER,          -- Gregorian yyyymmdd of the quote
    h_even       INTEGER,          -- Tehran local HHMMSS of the quote (not UTC)
    state_code   TEXT,             -- instrumentState.cEtaval ("A " = tradable)
    state_title  TEXT,
    tradable     INTEGER,          -- 1 / 0 / NULL (unknown)
    last_price   REAL,             -- pDrCotVal (last trade)
    close_price  REAL,             -- pClosing (official close; tomorrow's band base)
    prev_close   REAL,             -- priceYesterday (base of today's band and change %)
    volume       REAL,
    band_lo      REAL,
    band_hi      REAL,
    band_source  TEXT,             -- "exchange" (verified endpoint) or "prev_close ±6%"
    book_json    TEXT,             -- latest BestLimits (market hours only)
    flow_live_json TEXT            -- intraday real/legal flow (if the endpoint is verified)
);

CREATE INDEX IF NOT EXISTS idx_prices_code_date ON prices (ins_code, date);
CREATE INDEX IF NOT EXISTS idx_nav_code_date ON nav (ins_code, date);
"""


class Storage:
    """Thin repository around a SQLite database file."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self.init_schema()

    # -- lifecycle -----------------------------------------------------------
    def init_schema(self) -> None:
        """Create all tables and indexes if they do not exist."""
        with self._conn:
            self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Storage:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _cursor(self) -> Iterator[sqlite3.Cursor]:
        cur = self._conn.cursor()
        try:
            yield cur
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        finally:
            cur.close()

    def purge_fund_data(self, ins_code: str) -> None:
        """Delete all stored market data and state for one instrument."""
        tables = [
            "prices",
            "nav",
            "adjustments",
            "share_changes",
            "client_type",
            "alert_state",
            "analysis_results",
            "flow_alert_state",
        ]
        with self._cursor() as cur:
            for table in tables:
                cur.execute(f"DELETE FROM {table} WHERE ins_code = ?", (ins_code,))

    # -- live market state -----------------------------------------------------
    def upsert_market_state(self, ins_code: str, **fields: Any) -> None:
        """Insert/update the latest live state of one fund (only the given columns)."""
        allowed = {
            "updated_at", "d_even", "h_even", "state_code", "state_title", "tradable",
            "last_price", "close_price", "prev_close", "volume", "band_lo", "band_hi",
            "band_source", "book_json", "flow_live_json",
        }
        data = {k: v for k, v in fields.items() if k in allowed}
        cols = ["ins_code", *data]
        updates = ", ".join(f"{k}=excluded.{k}" for k in data) or "ins_code=ins_code"
        with self._cursor() as cur:
            cur.execute(
                f"INSERT INTO market_state ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
                f"ON CONFLICT(ins_code) DO UPDATE SET {updates}",
                [ins_code, *data.values()],
            )

    def get_market_state(self, ins_code: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM market_state WHERE ins_code = ?", (ins_code,)).fetchone()
        return dict(row) if row else None

    # -- meta ----------------------------------------------------------------
    def set_meta(self, key: str, value: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_meta(self, key: str) -> str | None:
        cur = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,))
        row = cur.fetchone()
        return row["value"] if row else None

    # -- instruments & symbol cache -----------------------------------------
    def upsert_instrument(self, result: SearchResult, resolved_at: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO instruments (ins_code, ticker, name, flow, resolved_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(ins_code) DO UPDATE SET "
                "ticker = excluded.ticker, name = excluded.name, "
                "flow = excluded.flow, resolved_at = excluded.resolved_at",
                (result.ins_code, result.ticker, result.name, result.flow, resolved_at),
            )

    def get_instrument(self, ins_code: str) -> dict[str, Any] | None:
        cur = self._conn.execute(
            "SELECT * FROM instruments WHERE ins_code = ?", (ins_code,)
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def cache_symbol(self, term_key: str, res: ResolutionResult, resolved_at: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO symbol_cache "
                "(term_key, ins_code, ticker, name, ambiguous, found, resolved_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(term_key) DO UPDATE SET "
                "ins_code = excluded.ins_code, ticker = excluded.ticker, "
                "name = excluded.name, ambiguous = excluded.ambiguous, "
                "found = excluded.found, resolved_at = excluded.resolved_at",
                (
                    term_key,
                    res.ins_code,
                    res.ticker,
                    res.name,
                    int(res.ambiguous),
                    int(res.found),
                    resolved_at,
                ),
            )

    def get_cached_symbol(self, term_key: str) -> ResolutionResult | None:
        cur = self._conn.execute(
            "SELECT * FROM symbol_cache WHERE term_key = ?", (term_key,)
        )
        row = cur.fetchone()
        if not row:
            return None
        return ResolutionResult(
            term=term_key,
            ins_code=row["ins_code"],
            ticker=row["ticker"],
            name=row["name"],
            ambiguous=bool(row["ambiguous"]),
            found=bool(row["found"]),
        )

    # -- prices --------------------------------------------------------------
    def upsert_prices(self, ins_code: str, bars: Iterable[DailyBar]) -> int:
        """Insert/update daily bars. Returns the number of newly inserted rows."""
        bars = list(bars)
        if not bars:
            return 0
        existing = {
            r["date"]
            for r in self._conn.execute(
                "SELECT date FROM prices WHERE ins_code = ?", (ins_code,)
            )
        }
        new_count = 0
        with self._cursor() as cur:
            for b in bars:
                if b.date not in existing:
                    new_count += 1
                cur.execute(
                    "INSERT INTO prices "
                    "(ins_code, date, open, high, low, close, last, prev_close, "
                    " volume, value, trades) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(ins_code, date) DO UPDATE SET "
                    "open = excluded.open, high = excluded.high, low = excluded.low, "
                    "close = excluded.close, last = excluded.last, "
                    "prev_close = excluded.prev_close, volume = excluded.volume, "
                    "value = excluded.value, trades = excluded.trades",
                    (
                        ins_code,
                        b.date,
                        b.open,
                        b.high,
                        b.low,
                        b.close,
                        b.last,
                        b.prev_close,
                        b.volume,
                        b.value,
                        b.trades,
                    ),
                )
        return new_count

    # -- market index (e.g. the TSE total index) ------------------------------
    def upsert_index(self, ins_code: str, rows: Iterable[tuple[int, float, float | None, float | None]]) -> int:
        """Insert/update (date, close, high, low) rows of an index. Returns rows written."""
        rows = [r for r in rows if r[1] is not None and r[1] > 0]
        with self._cursor() as cur:
            cur.executemany(
                "INSERT INTO index_prices (ins_code, date, close, high, low) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(ins_code, date) DO UPDATE SET close = excluded.close, "
                "high = excluded.high, low = excluded.low",
                [(ins_code, int(d), float(c), h, lo) for d, c, h, lo in rows],
            )
        return len(rows)

    def get_index_df(self, ins_code: str) -> pd.DataFrame:
        return pd.read_sql_query(
            "SELECT date, close, high, low FROM index_prices WHERE ins_code = ? ORDER BY date",
            self._conn, params=[ins_code],
        )

    def get_max_price_date(self, ins_code: str) -> int | None:
        cur = self._conn.execute(
            "SELECT MAX(date) AS d FROM prices WHERE ins_code = ?", (ins_code,)
        )
        row = cur.fetchone()
        return row["d"] if row and row["d"] is not None else None

    def get_prices_df(self, ins_code: str, start_date: int | None = None) -> pd.DataFrame:
        """Return price history as a DataFrame sorted ascending by date."""
        query = "SELECT * FROM prices WHERE ins_code = ?"
        params: list[Any] = [ins_code]
        if start_date is not None:
            query += " AND date >= ?"
            params.append(start_date)
        query += " ORDER BY date ASC"
        df = pd.read_sql_query(query, self._conn, params=params)
        if not df.empty:
            df = df.drop(columns=["ins_code"], errors="ignore")
        return df

    def count_prices(self, ins_code: str) -> int:
        cur = self._conn.execute(
            "SELECT COUNT(*) AS c FROM prices WHERE ins_code = ?", (ins_code,)
        )
        return int(cur.fetchone()["c"])

    # -- NAV -----------------------------------------------------------------
    def upsert_nav(self, ins_code: str, nav: NavInfo) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO nav (ins_code, date, redeem, subscribe) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(ins_code, date) DO UPDATE SET "
                "redeem = excluded.redeem, subscribe = excluded.subscribe",
                (ins_code, nav.date, nav.redeem, nav.subscribe),
            )

    def get_latest_nav(self, ins_code: str, on_or_before: int | None = None) -> NavInfo | None:
        """Latest NAV; with ``on_or_before`` the NAV valid on that day (same as_of as a price)."""
        if on_or_before is None:
            cur = self._conn.execute(
                "SELECT * FROM nav WHERE ins_code = ? AND redeem > 0 ORDER BY date DESC LIMIT 1",
                (ins_code,),
            )
        else:
            cur = self._conn.execute(
                "SELECT * FROM nav WHERE ins_code = ? AND redeem > 0 AND date <= ? "
                "ORDER BY date DESC LIMIT 1",
                (ins_code, on_or_before),
            )
        row = cur.fetchone()
        if not row:
            return None
        return NavInfo(
            ins_code=row["ins_code"],
            date=row["date"],
            redeem=row["redeem"],
            subscribe=row["subscribe"],
        )

    def get_nav_df(self, ins_code: str) -> pd.DataFrame:
        df = pd.read_sql_query(
            "SELECT date, redeem, subscribe FROM nav WHERE ins_code = ? ORDER BY date ASC",
            self._conn,
            params=[ins_code],
        )
        return df

    # -- adjustments ---------------------------------------------------------
    def upsert_adjustments(self, ins_code: str, adjustments: Iterable[Adjustment]) -> int:
        items = list(adjustments)
        if not items:
            return 0
        existing = {
            r["date"]
            for r in self._conn.execute(
                "SELECT date FROM adjustments WHERE ins_code = ?", (ins_code,)
            )
        }
        new_count = 0
        with self._cursor() as cur:
            for adj in items:
                if adj.date not in existing:
                    new_count += 1
                cur.execute(
                    "INSERT INTO adjustments (ins_code, date, raw) VALUES (?, ?, ?) "
                    "ON CONFLICT(ins_code, date) DO UPDATE SET raw = excluded.raw",
                    (ins_code, adj.date, json.dumps(adj.raw, ensure_ascii=False)),
                )
        return new_count

    def get_adjustments(self, ins_code: str) -> list[Adjustment]:
        cur = self._conn.execute(
            "SELECT date, raw FROM adjustments WHERE ins_code = ? ORDER BY date ASC",
            (ins_code,),
        )
        return [
            Adjustment(date=row["date"], raw=json.loads(row["raw"]) if row["raw"] else {})
            for row in cur.fetchall()
        ]

    # -- share changes -------------------------------------------------------
    def upsert_share_changes(self, ins_code: str, changes: Iterable[ShareChange]) -> int:
        items = list(changes)
        if not items:
            return 0
        existing = {
            r["date"]
            for r in self._conn.execute(
                "SELECT date FROM share_changes WHERE ins_code = ?", (ins_code,)
            )
        }
        new_count = 0
        with self._cursor() as cur:
            for ch in items:
                if ch.date not in existing:
                    new_count += 1
                cur.execute(
                    "INSERT INTO share_changes "
                    "(ins_code, date, old_shares, new_shares, raw) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(ins_code, date) DO UPDATE SET "
                    "old_shares = excluded.old_shares, new_shares = excluded.new_shares, "
                    "raw = excluded.raw",
                    (
                        ins_code,
                        ch.date,
                        ch.old_shares,
                        ch.new_shares,
                        json.dumps(ch.raw, ensure_ascii=False),
                    ),
                )
        return new_count

    def get_share_changes(self, ins_code: str) -> list[ShareChange]:
        cur = self._conn.execute(
            "SELECT date, old_shares, new_shares, raw FROM share_changes "
            "WHERE ins_code = ? ORDER BY date ASC",
            (ins_code,),
        )
        return [
            ShareChange(
                date=row["date"],
                old_shares=row["old_shares"] or 0.0,
                new_shares=row["new_shares"] or 0.0,
                raw=json.loads(row["raw"]) if row["raw"] else {},
            )
            for row in cur.fetchall()
        ]

    # -- client type (real vs legal) ----------------------------------------
    def upsert_client_type(self, ins_code: str, items: Iterable[ClientType]) -> int:
        items = list(items)
        if not items:
            return 0
        existing = self.get_client_type_dates(ins_code)
        new_count = 0
        with self._cursor() as cur:
            for it in items:
                if it.date not in existing:
                    new_count += 1
                cur.execute(
                    "INSERT INTO client_type (ins_code, date, buy_i_volume, buy_n_volume, "
                    "buy_i_value, buy_n_value, sell_i_volume, sell_n_volume, sell_i_value, "
                    "sell_n_value, buy_i_count, buy_n_count, sell_i_count, sell_n_count) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(ins_code, date) DO UPDATE SET "
                    "buy_i_volume=excluded.buy_i_volume, buy_n_volume=excluded.buy_n_volume, "
                    "buy_i_value=excluded.buy_i_value, buy_n_value=excluded.buy_n_value, "
                    "sell_i_volume=excluded.sell_i_volume, sell_n_volume=excluded.sell_n_volume, "
                    "sell_i_value=excluded.sell_i_value, sell_n_value=excluded.sell_n_value, "
                    "buy_i_count=excluded.buy_i_count, buy_n_count=excluded.buy_n_count, "
                    "sell_i_count=excluded.sell_i_count, sell_n_count=excluded.sell_n_count",
                    (
                        ins_code, it.date, it.buy_i_volume, it.buy_n_volume,
                        it.buy_i_value, it.buy_n_value, it.sell_i_volume, it.sell_n_volume,
                        it.sell_i_value, it.sell_n_value, it.buy_i_count, it.buy_n_count,
                        it.sell_i_count, it.sell_n_count,
                    ),
                )
        return new_count

    def get_client_type_dates(self, ins_code: str) -> set[int]:
        cur = self._conn.execute(
            "SELECT date FROM client_type WHERE ins_code = ?", (ins_code,)
        )
        return {row["date"] for row in cur.fetchall()}

    def get_client_type_df(self, ins_code: str) -> pd.DataFrame:
        df = pd.read_sql_query(
            "SELECT * FROM client_type WHERE ins_code = ? ORDER BY date ASC",
            self._conn,
            params=[ins_code],
        )
        return df.drop(columns=["ins_code"], errors="ignore")

    def count_client_type(self, ins_code: str) -> int:
        cur = self._conn.execute(
            "SELECT COUNT(*) AS c FROM client_type WHERE ins_code = ?", (ins_code,)
        )
        return int(cur.fetchone()["c"])

    # -- alert state ---------------------------------------------------------
    def get_alert_state(self, ins_code: str, threshold: float) -> dict[str, Any] | None:
        cur = self._conn.execute(
            "SELECT * FROM alert_state WHERE ins_code = ? AND threshold = ?",
            (ins_code, threshold),
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def set_alert_state(
        self,
        ins_code: str,
        threshold: float,
        *,
        armed: bool,
        last_fired_date: int | None = None,
        last_value: float | None = None,
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO alert_state "
                "(ins_code, threshold, armed, last_fired_date, last_value) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(ins_code, threshold) DO UPDATE SET "
                "armed = excluded.armed, "
                "last_fired_date = COALESCE(excluded.last_fired_date, alert_state.last_fired_date), "
                "last_value = excluded.last_value",
                (ins_code, threshold, int(armed), last_fired_date, last_value),
            )

    def get_all_alert_states(self) -> list[dict[str, Any]]:
        """Return every persisted alert-state row (for the web alert log)."""
        cur = self._conn.execute(
            "SELECT * FROM alert_state ORDER BY ins_code ASC, threshold ASC"
        )
        return [dict(row) for row in cur.fetchall()]

    # -- fund settings overrides --------------------------------------------
    def set_fund_setting(self, symbol: str, data: dict[str, Any]) -> None:
        self.set_meta(f"fund_setting:{symbol}", json.dumps(data, ensure_ascii=False))

    def get_fund_settings(self) -> dict[str, dict[str, Any]]:
        cur = self._conn.execute(
            "SELECT key, value FROM meta WHERE key LIKE 'fund_setting:%'"
        )
        out: dict[str, dict[str, Any]] = {}
        for row in cur.fetchall():
            symbol = row["key"].split(":", 1)[1]
            try:
                out[symbol] = json.loads(row["value"]) if row["value"] else {}
            except json.JSONDecodeError:
                out[symbol] = {}
        return out

    # -- flow alert state ----------------------------------------------------
    def get_flow_alert_state(self, ins_code: str, event: str) -> dict[str, Any] | None:
        cur = self._conn.execute(
            "SELECT * FROM flow_alert_state WHERE ins_code = ? AND event = ?",
            (ins_code, event),
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def set_flow_alert_state(self, ins_code: str, event: str, last_fired_date: int) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO flow_alert_state (ins_code, event, last_fired_date) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(ins_code, event) DO UPDATE SET "
                "last_fired_date = excluded.last_fired_date",
                (ins_code, event, last_fired_date),
            )

    # -- base price (percent-change anchor) ---------------------------------
    def get_base_price(self, ins_code: str) -> dict[str, Any] | None:
        cur = self._conn.execute(
            "SELECT * FROM base_prices WHERE ins_code = ?", (ins_code,)
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def save_base_price(
        self, ins_code: str, start_date: int, base_date: int, base_price: float
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO base_prices (ins_code, start_date, base_date, base_price, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(ins_code) DO UPDATE SET "
                "start_date=excluded.start_date, base_date=excluded.base_date, "
                "base_price=excluded.base_price, updated_at=excluded.updated_at",
                (ins_code, start_date, base_date, base_price, _now_iso()),
            )

    # -- positions / stops ---------------------------------------------------
    _POSITION_FIELDS = (
        "entry_date",
        "entry_price",
        "initial_stop",
        "manual_stop",
        "manual_stop_pct",
        "highest_since_entry",
        "trailing_stop",
        "status",
    )

    def get_position(self, ins_code: str) -> dict[str, Any] | None:
        cur = self._conn.execute(
            "SELECT * FROM positions WHERE ins_code = ?", (ins_code,)
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def save_position(self, ins_code: str, **fields: Any) -> None:
        existing = self.get_position(ins_code) or {}
        merged = {**existing, **fields, "ins_code": ins_code}
        if merged.get("status") is None:
            merged["status"] = "open"
        merged["updated_at"] = _now_iso()
        columns = ["ins_code", *self._POSITION_FIELDS, "updated_at"]
        values = [merged.get(col) for col in columns]
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{col}=excluded.{col}" for col in columns if col != "ins_code")
        with self._cursor() as cur:
            cur.execute(
                f"INSERT INTO positions ({', '.join(columns)}) VALUES ({placeholders}) "
                f"ON CONFLICT(ins_code) DO UPDATE SET {updates}",
                values,
            )

    def clear_position(self, ins_code: str) -> None:
        with self._cursor() as cur:
            cur.execute("DELETE FROM positions WHERE ins_code = ?", (ins_code,))

    # -- outbox (reliable alert delivery) -----------------------------------
    def enqueue_outbox(
        self,
        message: str,
        *,
        kind: str | None = None,
        ins_code: str | None = None,
        dedupe_key: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO outbox (created_at, message, attempts, kind, ins_code, "
                "dedupe_key, payload) VALUES (?, ?, 0, ?, ?, ?, ?)",
                (
                    _now_iso(),
                    message,
                    kind,
                    ins_code,
                    dedupe_key,
                    json.dumps(payload, ensure_ascii=False) if payload else None,
                ),
            )
            return int(cur.lastrowid or 0)

    def has_pending_outbox(self, dedupe_key: str) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM outbox WHERE dedupe_key = ? AND delivered_at IS NULL LIMIT 1",
            (dedupe_key,),
        )
        return cur.fetchone() is not None

    def list_pending_outbox(self, max_attempts: int = 5) -> list[dict[str, Any]]:
        cur = self._conn.execute(
            "SELECT * FROM outbox WHERE delivered_at IS NULL AND attempts < ? ORDER BY id ASC",
            (max_attempts,),
        )
        return [dict(row) for row in cur.fetchall()]

    def mark_outbox_delivered(self, outbox_id: int) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE outbox SET delivered_at = ?, last_error = NULL WHERE id = ?",
                (_now_iso(), outbox_id),
            )

    def mark_outbox_failed(self, outbox_id: int, error: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                (error[:500], outbox_id),
            )

    def outbox_pending_count(self) -> int:
        cur = self._conn.execute(
            "SELECT COUNT(*) AS c FROM outbox WHERE delivered_at IS NULL"
        )
        return int(cur.fetchone()["c"])

    def list_outbox(self, limit: int = 100) -> list[dict[str, Any]]:
        cur = self._conn.execute(
            "SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [dict(row) for row in cur.fetchall()]

    # -- daily snapshots -----------------------------------------------------
    def save_snapshot(
        self,
        ins_code: str,
        date: int,
        verdict: str,
        flow_label: str | None,
        regime: str | None,
        score: float,
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO snapshots (ins_code, date, verdict, flow_label, regime, score) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(ins_code, date) DO UPDATE SET "
                "verdict=excluded.verdict, flow_label=excluded.flow_label, "
                "regime=excluded.regime, score=excluded.score",
                (ins_code, date, verdict, flow_label, regime, score),
            )

    def get_previous_snapshot(self, ins_code: str, before_date: int) -> dict[str, Any] | None:
        cur = self._conn.execute(
            "SELECT * FROM snapshots WHERE ins_code = ? AND date < ? "
            "ORDER BY date DESC LIMIT 1",
            (ins_code, before_date),
        )
        row = cur.fetchone()
        return dict(row) if row else None

    # -- analysis results ----------------------------------------------------
    def save_analysis(
        self, ins_code: str, date: int, verdict: str, score: float, payload: dict[str, Any]
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO analysis_results (ins_code, date, verdict, score, payload) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(ins_code, date) DO UPDATE SET "
                "verdict = excluded.verdict, score = excluded.score, "
                "payload = excluded.payload",
                (ins_code, date, verdict, score, json.dumps(payload, ensure_ascii=False)),
            )

    def get_analysis(self, ins_code: str, date: int) -> dict[str, Any] | None:
        cur = self._conn.execute(
            "SELECT * FROM analysis_results WHERE ins_code = ? AND date = ?",
            (ins_code, date),
        )
        row = cur.fetchone()
        if not row:
            return None
        result = dict(row)
        result["payload"] = json.loads(result["payload"]) if result["payload"] else {}
        return result
