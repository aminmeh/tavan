"""Full-history backfill: every fund since its first trading day, plus the TSE total index.

``start_date`` of a fund is a display setting only; the backtests use each fund from its
own first trading day (+ a warm-up). The TSE total index (شاخص کل) is found in the
"all indices" list by name and its daily history is downloaded and checked.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from fund_monitor.config import Config
from fund_monitor.data.storage import Storage
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)

# Commonly used insCode of شاخص کل; verified at run time against the index list.
TOTAL_INDEX_INS_CODE = "32097828799138957"
TOTAL_INDEX_KEY = "total_index_ins_code"     # meta key holding the verified insCode


def _norm(text: str) -> str:
    """Persian/Arabic letter forms and spaces normalized for name matching."""
    table = str.maketrans({"ك": "ک", "ي": "ی", "ى": "ی", "‌": " ", "ـ": ""})
    return " ".join(str(text or "").translate(table).split())


def _rows(payload: Any) -> list[dict[str, Any]]:
    """The first list of dict rows found in a TSETMC payload."""
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for value in payload.values():
            if isinstance(value, list) and value and isinstance(value[0], dict):
                return value
    return []


def _num(row: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
    return None


def find_total_index(payload: Any) -> list[dict[str, Any]]:
    """Candidates named «شاخص کل» (not the equal-weight «هم وزن» one) in the index list."""
    out = []
    for row in _rows(payload):
        name = _norm(row.get("lVal30") or row.get("name") or "")
        if name.startswith("شاخص کل") and "هم وزن" not in name and "هموزن" not in name:
            out.append({"ins_code": str(row.get("insCode") or ""), "name": name,
                        "value": _num(row, "xDrNivJIdx004", "xNivInuClMresIbs", "indexValue"),
                        "date": row.get("dEven")})
    return out


def parse_index_history(payload: Any) -> list[tuple[int, float, float | None, float | None]]:
    """(date, close, high, low) rows, ascending; tolerant to the field names in use."""
    out: dict[int, tuple[int, float, float | None, float | None]] = {}
    for row in _rows(payload):
        try:
            date = int(row.get("dEven") or 0)
        except (TypeError, ValueError):
            continue
        close = _num(row, "xNivInuClMresIbs", "xNivInuCl", "close", "indexValue")
        if date < 19000101 or close is None or close <= 0:
            continue
        out[date] = (date, close, _num(row, "xNivInuPhMresIbs", "high"), _num(row, "xNivInuPbMresIbs", "low"))
    return [out[d] for d in sorted(out)]


def _greg_to_date(value: int) -> dt.date:
    return dt.date(value // 10000, value // 100 % 100, value % 100)


def backfill_since_inception(
    config: Config, provider: Any, storage: Storage, *, index: bool = True,
    index_ins_code: str | None = None,
) -> dict[str, Any]:
    """Download every fund's full daily history (+ adjustments) and the total index."""
    from fund_monitor.data.symbols import cached_ins_codes

    codes = cached_ins_codes(config, storage)
    funds_out: list[dict[str, Any]] = []
    for fund in config.funds:
        code = fund.ins_code or codes.get(fund.symbol)
        item: dict[str, Any] = {"symbol": fund.symbol, "ins_code": code, "error": None}
        if not code:
            item["error"] = "insCode unknown (run update-all once)"
            funds_out.append(item)
            continue
        bars = provider.get_daily_history(code)            # .../GetClosingPriceDailyList/{insCode}/0
        if not bars:
            item["error"] = "no rows returned"
            funds_out.append(item)
            continue
        item["new_rows"] = storage.upsert_prices(code, bars)
        try:
            storage.upsert_adjustments(code, provider.get_adjustments(code))
        except Exception as exc:  # noqa: BLE001 - adjustments are optional for the backfill
            item["adjustments_error"] = str(exc)
        df = storage.get_prices_df(code)
        traded = df[df["volume"].fillna(0) > 0]
        item.update({
            "rows": int(len(df)), "traded_rows": int(len(traded)),
            "first_date": int(df["date"].iloc[0]), "last_date": int(df["date"].iloc[-1]),
            "first_trading_day": int(traded["date"].iloc[0]) if not traded.empty else None,
            "api_rows": len(bars),
        })
        funds_out.append(item)

    index_out: dict[str, Any] | None = None
    if index:
        index_out = {"ins_code": None, "verified": [], "problems": []}
        listing = provider.get_index_list()
        candidates = find_total_index(listing) if listing else []
        index_out["candidates"] = candidates
        chosen = index_ins_code or (candidates[0]["ins_code"] if len(candidates) == 1 else None)
        if not listing:
            index_out["problems"].append("index list endpoint returned nothing")
        elif not candidates:
            index_out["problems"].append("no «شاخص کل» in the index list")
        elif len(candidates) > 1 and not index_ins_code:
            index_out["problems"].append("several «شاخص کل» candidates: pass --index-ins-code")
        else:
            index_out["verified"].append(f"«{candidates[0]['name']}» found in the index list")
        if chosen is None and not candidates:
            chosen = TOTAL_INDEX_INS_CODE
            index_out["problems"].append(f"falling back to the commonly used insCode {chosen} (NOT verified by name)")
        if chosen and chosen != TOTAL_INDEX_INS_CODE:
            index_out["verified"].append(f"insCode {chosen} differs from the commonly used {TOTAL_INDEX_INS_CODE}")
        elif chosen:
            index_out["verified"].append(f"insCode {chosen} matches the commonly used one")
        index_out["ins_code"] = chosen
        rows = parse_index_history(provider.get_index_history(chosen)) if chosen else []
        if rows:
            storage.upsert_index(chosen, rows)
            storage.set_meta(TOTAL_INDEX_KEY, chosen)
            index_out.update({"rows": len(rows), "first_date": rows[0][0], "last_date": rows[-1][0]})
            fund_last = max((f.get("last_date") or 0) for f in funds_out) if funds_out else 0
            if fund_last and (_greg_to_date(fund_last) - _greg_to_date(rows[-1][0])).days > 7:
                index_out["problems"].append("index history ends more than 7 days before the funds' data")
            else:
                index_out["verified"].append("index history is up to date with the funds' data")
            listed = next((c for c in candidates if c["ins_code"] == chosen), None)
            if listed and listed.get("value"):
                diff = abs(rows[-1][1] / listed["value"] - 1) * 100
                (index_out["verified"] if diff < 1.0 else index_out["problems"]).append(
                    f"last history close {rows[-1][1]:,.1f} vs index list value {listed['value']:,.1f} "
                    f"({diff:.2f}% apart)")
        else:
            index_out["problems"].append("index history endpoint returned no rows")
    return {"funds": funds_out, "index": index_out}
