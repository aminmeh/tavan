"""Independent reconciliation of a paper-trading session.

Usage:
    python scripts/reconcile_paper.py <db> <session_name> [--fee-buy 0.00232]
        [--fee-sell 0.002375] [--sell-tax 0] [--band-pct 6] [--tick 1]

Deliberately does NOT import fund_monitor: plain SQL plus arithmetic, so a bug
in the broker cannot hide itself. Replays the trades of the current accounting
epoch (since the last reset/initial) and checks that

* each trade's fee matches the fee schedule;
* final cash, open positions and fees match what the app stored;
* every equity row equals cash + sum(qty x last close on or before that day);
* cash never goes below 0 and positions never go below 0;
* every fill lies inside that day's band (prev_close +/- band) and on a tick.

Exit code 0 prints OK; any mismatch prints the problems and exits with 1.
"""
from __future__ import annotations

import argparse
import math
import sqlite3
import sys
from collections import defaultdict

EPS_RIAL = 1.0  # rounding tolerance in Rial


def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _ts_date(ts: str) -> int:
    return int(ts[:10].replace("-", ""))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("db")
    ap.add_argument("session")
    ap.add_argument("--fee-buy", type=float, default=0.00232)
    ap.add_argument("--fee-sell", type=float, default=0.002375)
    ap.add_argument("--sell-tax", type=float, default=0.0)
    ap.add_argument("--band-pct", type=float, default=6.0)
    ap.add_argument("--tick", type=float, default=1.0)
    args = ap.parse_args(argv)

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    problems: list[str] = []

    row = conn.execute("SELECT id FROM agent_sessions WHERE name = ?", (args.session,)).fetchone()
    if row is None:
        print(f"FAIL: session {args.session!r} not found")
        return 1
    sid = int(row["id"])

    epoch = conn.execute(
        "SELECT id, amount_rial, created_at FROM wallet_transactions WHERE session_id = ? "
        "AND type IN ('reset', 'initial') ORDER BY id DESC LIMIT 1", (sid,)
    ).fetchone()
    if epoch is None:
        print("FAIL: no reset/initial transaction (no accounting epoch)")
        return 1
    epoch_id, epoch_ts = int(epoch["id"]), epoch["created_at"]

    def epoch_filter(table: str, ts_col: str) -> tuple[str, list]:
        if "epoch" in _cols(conn, table):
            return (f"session_id = ? AND (epoch = ? OR (epoch IS NULL AND {ts_col} >= ?))",
                    [sid, epoch_id, epoch_ts])
        return f"session_id = ? AND {ts_col} >= ?", [sid, epoch_ts]

    where, params = epoch_filter("paper_trades", "created_at")
    trades = [dict(r) for r in conn.execute(f"SELECT * FROM paper_trades WHERE {where} ORDER BY id", params)]
    where, params = epoch_filter("paper_equity", "ts")
    equity_rows = [dict(r) for r in conn.execute(f"SELECT * FROM paper_equity WHERE {where} ORDER BY id", params)]
    flows = [dict(r) for r in conn.execute(
        "SELECT * FROM wallet_transactions WHERE session_id = ? AND id >= ? ORDER BY id", (sid, epoch_id))]

    # Market data: closes for valuation, prev_close for the band.
    codes = {t["ins_code"] for t in trades}
    prices: dict[str, dict[int, sqlite3.Row]] = {}
    for code in codes:
        prices[code] = {int(r["date"]): r for r in conn.execute(
            "SELECT date, close, prev_close, volume FROM prices WHERE ins_code = ? ORDER BY date", (code,))}

    def last_close(code: str, date: int) -> float | None:
        best = None
        for d, r in prices.get(code, {}).items():
            if d <= date and (r["volume"] or 0) > 0 and (best is None or d > best[0]):
                best = (d, float(r["close"]))
        return best[1] if best else None

    # -- replay ---------------------------------------------------------------
    events: list[tuple[str, int, str, dict]] = []  # (ts, order, kind, row)
    for f in flows:
        events.append((f["created_at"], 0, "flow", f))
    for t in trades:
        events.append((t["created_at"], 1, "trade", t))
    for e in equity_rows:
        events.append((e["ts"], 2, "equity", e))
    events.sort(key=lambda x: (x[0], x[1], x[3]["id"]))

    cash = 0.0
    qty: dict[str, float] = defaultdict(float)
    fees_since_flat: dict[str, float] = defaultdict(float)
    total_fees = 0.0
    for ts, _, kind, rec in events:
        if kind == "flow":
            amount = float(rec["amount_rial"])
            if rec["type"] in ("reset", "initial"):
                cash = amount
                qty.clear()
                fees_since_flat.clear()
            elif rec["type"] == "deposit":
                cash += amount
            elif rec["type"] == "withdraw":
                cash -= amount
            continue
        if kind == "trade":
            code, side = rec["ins_code"], rec["side"]
            q, p, fee = float(rec["quantity"]), float(rec["price"]), float(rec["fee"])
            value = q * p
            rate = args.fee_buy if side == "BUY" else args.fee_sell + args.sell_tax
            if abs(fee - value * rate) > EPS_RIAL:
                problems.append(f"trade {rec['id']}: fee {fee:.2f} != expected {value * rate:.2f}")
            total_fees += fee
            if side == "BUY":
                cash -= value + fee
                qty[code] += q
                fees_since_flat[code] += fee
            else:
                cash += value - fee
                qty[code] -= q
                fees_since_flat[code] += fee
                if abs(qty[code]) < 1e-7:
                    qty[code] = 0.0
                    fees_since_flat[code] = 0.0
            if cash < -EPS_RIAL:
                problems.append(f"trade {rec['id']} ({ts}): cash below 0 ({cash:,.2f})")
            if qty[code] < -1e-7:
                problems.append(f"trade {rec['id']} ({ts}): position {code} below 0 ({qty[code]})")
            # Band and tick of the fill day.
            day = prices.get(code, {}).get(_ts_date(ts))
            if day is None:
                problems.append(f"trade {rec['id']}: no price row for {code} on {_ts_date(ts)}")
            else:
                prev = float(day["prev_close"] or 0)
                if prev > 0:
                    hi = math.floor(prev * (1 + args.band_pct / 100) / args.tick) * args.tick
                    lo = math.ceil(prev * (1 - args.band_pct / 100) / args.tick) * args.tick
                    if not (lo - 1e-9 <= p <= hi + 1e-9):
                        problems.append(f"trade {rec['id']}: price {p} outside band [{lo}, {hi}] on {_ts_date(ts)}")
                if abs(p / args.tick - round(p / args.tick)) > 1e-9:
                    problems.append(f"trade {rec['id']}: price {p} not on tick {args.tick}")
            continue
        # equity row
        date = _ts_date(ts)
        pv = 0.0
        for code, q in qty.items():
            if q <= 0:
                continue
            c = last_close(code, date)
            if c is None:
                problems.append(f"equity {rec['id']}: no close for {code} on/before {date}")
                continue
            pv += q * c
        if abs(float(rec["cash"]) - cash) > EPS_RIAL:
            problems.append(f"equity {rec['id']} ({ts}): cash {float(rec['cash']):,.2f} != replay {cash:,.2f}")
        if abs(float(rec["positions_value"]) - pv) > EPS_RIAL:
            problems.append(f"equity {rec['id']} ({ts}): positions {float(rec['positions_value']):,.2f} != replay {pv:,.2f}")
        if abs(float(rec["equity"]) - (cash + pv)) > EPS_RIAL:
            problems.append(f"equity {rec['id']} ({ts}): equity {float(rec['equity']):,.2f} != cash+positions {cash + pv:,.2f}")
        if cash < -EPS_RIAL:
            problems.append(f"equity {rec['id']} ({ts}): cash below 0")

    # -- final state vs stored --------------------------------------------------
    stored_cash = conn.execute("SELECT cash_rial FROM paper_wallet WHERE session_id = ?", (sid,)).fetchone()
    stored_cash = float(stored_cash[0]) if stored_cash else 0.0
    if abs(stored_cash - cash) > EPS_RIAL:
        problems.append(f"wallet cash {stored_cash:,.2f} != replay {cash:,.2f}")
    stored_pos = {r["ins_code"]: r for r in conn.execute(
        "SELECT * FROM paper_positions WHERE session_id = ?", (sid,))}
    for code in set(stored_pos) | {c for c, q in qty.items() if q > 0}:
        want = qty.get(code, 0.0)
        have = float(stored_pos[code]["quantity"]) if code in stored_pos else 0.0
        if abs(want - have) > 1e-6:
            problems.append(f"position {code}: stored {have} != replay {want}")
        if code in stored_pos and abs(float(stored_pos[code]["fees_paid"]) - fees_since_flat[code]) > EPS_RIAL:
            problems.append(f"position {code}: fees_paid {float(stored_pos[code]['fees_paid']):,.2f} "
                            f"!= replay {fees_since_flat[code]:,.2f}")

    print(f"session={args.session!r} id={sid} epoch_tx={epoch_id} trades={len(trades)} "
          f"equity_rows={len(equity_rows)} cash={cash:,.0f} fees={total_fees:,.0f} "
          f"open_positions={sum(1 for q in qty.values() if q > 0)}")
    if problems:
        print(f"FAIL: {len(problems)} problem(s)")
        for p in problems[:50]:
            print("  " + p)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
