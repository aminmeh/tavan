"""Probe TSETMC endpoints that the code does not use yet (sections B and C).

Usage (needs an Iranian IP; TSETMC usually blocks other networks):
    python scripts/probe_tsetmc.py [--ins 17914401175772326] [--date 20261109]
    docker compose exec app python scripts/probe_tsetmc.py          # inside the container

For every candidate path it prints HTTP status, response size, top-level keys and
whether the EXPECTED fields are present, and saves the raw body to
tests/fixtures/probe_<name>_ahrom.json. It uses the same base URL, User-Agent,
timeout, retries and rate limit as the app (config.yaml ``api:``).

Only an endpoint marked VERIFIED (HTTP 200 + every expected field present) may be
enabled: the script prints the exact config.yaml lines to add under api.endpoints.
Nothing is changed automatically.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fund_monitor.config import load_config  # noqa: E402

AHROM = "17914401175772326"
TOTAL_INDEX = "32097828799138957"  # شاخص کل — commonly used insCode, itself NOT VERIFIED

# (config key, purpose, path template, expected fields)
CANDIDATES: list[tuple[str, str, str, list[str]]] = [
    ("info", "connectivity check (already VERIFIED)", "ClosingPrice/GetClosingPriceInfo/{ins}",
     ["pClosing", "priceYesterday", "cEtaval"]),
    # B) a real response exists in tests/fixtures; confirm the path
    ("client_type_live", "intraday money flow (today)", "ClientType/GetClientType/{ins}/1/0",
     ["buy_I_Volume", "buy_CountI", "sell_I_Volume", "sell_CountI"]),
    ("best_limits_history", "order-book change log of a past day", "BestLimits/{ins}/{date}",
     ["bestLimitsHistory", "hEven", "number", "pMeDem", "pMeOf"]),
    # C) unverified
    ("instrument_info", "static info + allowed price band", "Instrument/GetInstrumentInfo/{ins}",
     ["psGelStaMax", "psGelStaMin"]),
    ("static_threshold", "allowed price band only", "MarketData/GetStaticThreshold/{ins}/0",
     ["psGelStaMax", "psGelStaMin"]),
    ("trades", "today's tick-by-tick trades", "Trade/GetTrade/{ins}",
     ["nTran", "hEven", "qTitTran", "pTran"]),
    ("trades_history", "a past day's trades", "Trade/GetTradeHistory/{ins}/{date}/false",
     ["nTran", "hEven", "qTitTran", "pTran"]),
    ("closing_price_daily", "one day's closing row", "ClosingPrice/GetClosingPriceDaily/{ins}/{date}",
     ["dEven", "pClosing", "priceYesterday"]),
    ("index_history", "total index history", "Index/GetIndexB2History/{index}",
     ["dEven", "xNivInuClMresIbs"]),
    ("index_last_all", "all indices, latest", "Index/GetIndexB1LastAll/All/1",
     ["insCode", "xDrNivJIdx004", "xVarIdxJRfV"]),
]


def find_keys(obj: Any, wanted: set[str], found: set[str] | None = None, depth: int = 0) -> set[str]:
    """Which of ``wanted`` appear as keys anywhere in the JSON (first 200 list items)."""
    found = found if found is not None else set()
    if depth > 8 or found >= wanted:
        return found
    if isinstance(obj, dict):
        found |= wanted & set(obj)
        for value in obj.values():
            find_keys(value, wanted, found, depth + 1)
    elif isinstance(obj, list):
        for value in obj[:200]:
            find_keys(value, wanted, found, depth + 1)
    return found


def previous_trading_day(today: dt.date) -> int:
    day = today - dt.timedelta(days=1)
    while day.weekday() in (3, 4):  # Thursday, Friday
        day -= dt.timedelta(days=1)
    return day.year * 10000 + day.month * 100 + day.day


def probe(client: httpx.Client, path: str, retries: int, delay: float) -> tuple[Any, int | str, bytes]:
    last: Any = None
    for attempt in range(1, max(1, retries) + 1):
        time.sleep(delay)
        try:
            res = client.get(path)
            return res, res.status_code, res.content
        except httpx.HTTPError as exc:
            last = exc
            time.sleep(min(8.0, 2 ** (attempt - 1)))
    return None, f"ERR {type(last).__name__}: {str(last)[:70]}", b""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Probe unverified TSETMC endpoints")
    ap.add_argument("--ins", default=AHROM, help="insCode (default: اهرم)")
    ap.add_argument("--date", type=int, default=None, help="past trading day yyyymmdd (default: previous Sat-Wed)")
    ap.add_argument("--index", default=TOTAL_INDEX, help="index insCode for index_history")
    ap.add_argument("--config", default=None, help="config.yaml path")
    ap.add_argument("--out", default=str(ROOT / "tests" / "fixtures"), help="where to save bodies")
    args = ap.parse_args(argv)

    config = load_config(args.config)
    api = config.api
    date = args.date or previous_trading_day(dt.date.today())
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    client = httpx.Client(
        base_url=api.base_url.rstrip("/"),
        headers={"User-Agent": api.user_agent, "Accept": "application/json"},
        timeout=api.timeout_seconds,
    )
    rows: list[dict[str, Any]] = []
    try:
        for key, purpose, template, expected in CANDIDATES:
            path = template.format(ins=args.ins, date=date, index=args.index)
            _res, status, body = probe(client, path, api.retries, api.rate_limit_delay_seconds)
            row: dict[str, Any] = {"key": key, "purpose": purpose, "path": path, "template": template,
                                   "status": status, "size": len(body), "top_keys": [], "missing": expected,
                                   "verdict": "NOT VERIFIED", "saved": None}
            if status == 200 and body:
                try:
                    data = json.loads(body)
                except ValueError:
                    data = None
                    row["note"] = "not JSON"
                if data is not None:
                    row["top_keys"] = list(data.keys())[:6] if isinstance(data, dict) else [type(data).__name__]
                    found = find_keys(data, set(expected))
                    row["missing"] = [f for f in expected if f not in found]
                    target = out / f"probe_{key}_ahrom.json"
                    target.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
                    row["saved"] = str(target.relative_to(ROOT)) if target.is_relative_to(ROOT) else str(target)
                    if not row["missing"]:
                        row["verdict"] = "VERIFIED"
            rows.append(row)
    finally:
        client.close()

    print(f"TSETMC probe — {dt.datetime.now().isoformat(timespec='seconds')} — {api.base_url} — insCode {args.ins}, date {date}")
    print(f"{'endpoint':<20} {'status':<34} {'bytes':>9}  {'verdict':<13} top-level keys / missing fields")
    for r in rows:
        detail = ",".join(r["top_keys"]) or "-"
        if r["missing"] and r["status"] == 200:
            detail += f"  missing: {','.join(r['missing'])}"
        print(f"{r['key']:<20} {str(r['status']):<34} {r['size']:>9}  {r['verdict']:<13} {detail}")
    verified = [r for r in rows if r["verdict"] == "VERIFIED" and r["key"] != "info"]
    print()
    if verified:
        print("Add these lines under api.endpoints in config.yaml (only these are verified):")
        for r in verified:
            tpl = r["template"].replace("{ins}", "{ins_code}")
            print(f'    {r["key"]}: "{tpl}"')
    else:
        print("No new endpoint verified. Keep them disabled (empty) in config.yaml.")
    (out / "probe_report.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Report: {out / 'probe_report.json'}")
    connectivity = rows[0]["status"] == 200
    if not connectivity:
        print("The already-verified info endpoint failed too: this network cannot reach TSETMC "
              "(an Iranian IP is usually required). Results above say nothing about the paths.")
    return 0 if connectivity else 2


if __name__ == "__main__":
    sys.exit(main())
