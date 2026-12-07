"""Fund repository: SQLite is the source of truth for the tracked fund list.

``config.yaml`` is only an initial seed (imported on first run). Use
``fund-monitor funds ...`` or the web UI to add/remove/enable/disable funds, and
``fund-monitor funds export`` to write the current list back to YAML.
"""
from __future__ import annotations

import datetime as dt
import json

from fund_monitor.config import Config, FundConfig, apply_fund_overrides
from fund_monitor.data.storage import Storage
from fund_monitor.data.symbols import normalize
from fund_monitor.dates import today_jalali


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


class FundRepository:
    """CRUD over the ``funds`` table."""

    def __init__(self, storage: Storage) -> None:
        self.storage = storage

    def count(self) -> int:
        cur = self.storage._conn.execute("SELECT COUNT(*) AS c FROM funds")
        return int(cur.fetchone()["c"])

    def _row_to_fund(self, row) -> FundConfig:
        thresholds = json.loads(row["thresholds"]) if row["thresholds"] else []
        return FundConfig(
            symbol=row["symbol"],
            display_name=row["display_name"],
            ins_code=row["ins_code"],
            start_date=row["start_date"] or today_jalali(),
            thresholds=thresholds,
            up_threshold_pct=row["up_threshold_pct"] if row["up_threshold_pct"] is not None else 20.0,
            down_threshold_pct=row["down_threshold_pct"] if row["down_threshold_pct"] is not None else -20.0,
            manual_stop=row["manual_stop"],
            manual_stop_pct=row["manual_stop_pct"],
            entry_price=row["entry_price"],
            active=bool(row["active"]),
        )

    def list_all(self) -> list[FundConfig]:
        cur = self.storage._conn.execute("SELECT * FROM funds ORDER BY symbol")
        return [self._row_to_fund(row) for row in cur.fetchall()]

    def list_active(self) -> list[FundConfig]:
        cur = self.storage._conn.execute(
            "SELECT * FROM funds WHERE active = 1 ORDER BY symbol"
        )
        return [self._row_to_fund(row) for row in cur.fetchall()]

    def get(self, symbol: str) -> FundConfig | None:
        cur = self.storage._conn.execute(
            "SELECT * FROM funds WHERE symbol = ? OR display_name = ? OR ins_code = ?",
            (symbol, symbol, symbol),
        )
        row = cur.fetchone()
        return self._row_to_fund(row) if row else None

    def seed_from_config(self, funds: list[FundConfig]) -> int:
        if self.count() > 0:
            return 0
        for fund in funds:
            self.add(fund)
        return len(funds)

    def add(self, fund: FundConfig) -> None:
        now = _now()
        with self.storage._cursor() as cur:
            cur.execute(
                "INSERT INTO funds (symbol, display_name, ins_code, start_date, thresholds, "
                "up_threshold_pct, down_threshold_pct, manual_stop, manual_stop_pct, "
                "entry_price, active, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(symbol) DO UPDATE SET "
                "display_name=excluded.display_name, ins_code=excluded.ins_code, "
                "start_date=excluded.start_date, thresholds=excluded.thresholds, "
                "up_threshold_pct=excluded.up_threshold_pct, "
                "down_threshold_pct=excluded.down_threshold_pct, "
                "manual_stop=excluded.manual_stop, manual_stop_pct=excluded.manual_stop_pct, "
                "entry_price=excluded.entry_price, active=excluded.active, "
                "updated_at=excluded.updated_at",
                (
                    fund.symbol,
                    fund.label,
                    fund.ins_code,
                    fund.start_date,
                    json.dumps(fund.thresholds),
                    fund.up_threshold_pct,
                    fund.down_threshold_pct,
                    fund.manual_stop,
                    fund.manual_stop_pct,
                    fund.entry_price,
                    int(fund.active),
                    now,
                    now,
                ),
            )

    def update_fields(self, symbol: str, **fields) -> bool:
        fund = self.get(symbol)
        if fund is None:
            return False
        allowed = {
            "display_name",
            "ins_code",
            "start_date",
            "up_threshold_pct",
            "down_threshold_pct",
            "manual_stop",
            "manual_stop_pct",
            "entry_price",
            "active",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return False
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        with self.storage._cursor() as cur:
            cur.execute(
                f"UPDATE funds SET {set_clause}, updated_at = ? WHERE symbol = ?",
                (*updates.values(), _now(), fund.symbol),
            )
        return True

    def set_active(self, symbol: str, active: bool) -> bool:
        return self.update_fields(symbol, active=int(active))

    def remove(self, symbol: str, purge: bool = False) -> bool:
        """Remove a fund from tracking.

        By default the tracking entry is deleted but stored history is kept
        (soft delete). With ``purge=True`` all stored data is deleted too.
        """
        fund = self.get(symbol)
        if fund is None:
            return False
        if purge and fund.ins_code:
            self.storage.purge_fund_data(fund.ins_code)
        with self.storage._cursor() as cur:
            cur.execute("DELETE FROM funds WHERE symbol = ?", (fund.symbol,))
        return True


def load_funds_into_config(config: Config, storage: Storage) -> Config:
    """Seed the DB from config on first run, then load active funds from the DB."""
    repo = FundRepository(storage)
    if repo.count() == 0 and config.funds:
        repo.seed_from_config(config.funds)
    if repo.count() > 0:
        funds = repo.list_active()
        # Backfill ins_code from the symbol cache for funds seeded without it.
        for fund in funds:
            if not fund.ins_code:
                cached = storage.get_cached_symbol(normalize(fund.symbol))
                if cached is not None and cached.ins_code:
                    fund.ins_code = cached.ins_code
                    repo.update_fields(fund.symbol, ins_code=cached.ins_code)
        config.funds = funds
    return config


def refresh_config(config: Config, storage: Storage) -> Config:
    """Reload the fund list from SQLite and apply stored per-fund overrides."""
    load_funds_into_config(config, storage)
    apply_fund_overrides(config, storage.get_fund_settings())
    return config
