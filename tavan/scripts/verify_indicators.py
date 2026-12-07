"""Independent check of every indicator the fund detail page shows.

Usage:
    python scripts/verify_indicators.py [--tolerance 0.5] [--out logs/verify_indicators.txt]
    docker compose exec app python scripts/verify_indicators.py

What it does, per fund (read-only; nothing is written to the DB):
  * loads the stored daily rows exactly like the app (fund_monitor.service.adjusted_frame:
    adjustments applied, no-trade days dropped). Only DATA LOADING is shared with the app.
  * recomputes every indicator with textbook reference formulas written here in plain
    pandas/numpy (Wilder smoothing seeded with a simple average, EMA seeded with an SMA),
    never importing fund_monitor.analysis.
  * reads what the page shows from the same API the page calls:
      header / stop card / daily panels -> GET /api/funds/{fund}
      sections (روند، مومنتوم، نوسان، حجم و پول، حباب) -> GET /api/funds/{fund}/analysis
  * compares app vs reference for the latest stored date (tolerance 0.5 %), and reports
    WHICH input the app value actually matches: the latest stored daily close (required),
    an older daily close, the live snapshot price, or a series computed with no-trade
    days included (the code before Task 3).
  * checks the header price against TSETMC's final prices for 1405-08-20.
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fund_monitor.config import load_config  # noqa: E402
from fund_monitor.data.funds import refresh_config  # noqa: E402
from fund_monitor.data.storage import Storage  # noqa: E402
from fund_monitor.data.symbols import cached_ins_codes  # noqa: E402
from fund_monitor.dates import gregorian_int_to_jalali, parse_date_to_gregorian_int  # noqa: E402
from fund_monitor.service import adjusted_frame  # noqa: E402  (data loading only)

# TSETMC final (closing) prices for 1405-08-20, given by the user.
TSETMC_FINAL_1405_08_20 = {
    "اهرم": 93736, "بیدار": 77302, "توان": 89391, "جهش": 58066, "دوایکس": 52506,
    "شتاب": 69416, "موج": 122688, "نارنج اهرم": 84488, "نارنج": 84488, "پیشران": 45669,
}
FINAL_DATE = "1405-08-20"


# ---------------------------------------------------------------- reference formulas
def ref_sma(x: pd.Series, n: int) -> float:
    return float(x.tail(n).mean()) if len(x) >= n else math.nan


def ref_ema_series(x: pd.Series, n: int) -> pd.Series:
    """EMA, alpha = 2/(n+1), seeded with the SMA of the first n values."""
    v = x.to_numpy(dtype=float)
    out = np.full(len(v), np.nan)
    if len(v) < n:
        return pd.Series(out, index=x.index)
    a = 2.0 / (n + 1)
    out[n - 1] = v[:n].mean()
    for i in range(n, len(v)):
        out[i] = a * v[i] + (1 - a) * out[i - 1]
    return pd.Series(out, index=x.index)


def wilder(x: np.ndarray, n: int, first: int = 0) -> np.ndarray:
    """Wilder average: seed = mean of the first n values (from ``first``), then (p*(n-1)+v)/n."""
    out = np.full(len(x), np.nan)
    if len(x) - first < n:
        return out
    out[first + n - 1] = np.nanmean(x[first:first + n])
    for i in range(first + n, len(x)):
        out[i] = (out[i - 1] * (n - 1) + x[i]) / n
    return out


def true_range(h: np.ndarray, lo: np.ndarray, c: np.ndarray) -> np.ndarray:
    pc = np.r_[np.nan, c[:-1]]
    tr = np.maximum(h - lo, np.maximum(np.abs(h - pc), np.abs(lo - pc)))
    tr[0] = h[0] - lo[0]
    return tr


def ref_atr(h, lo, c, n=14) -> float:
    return float(wilder(true_range(h, lo, c), n)[-1])


def ref_rsi(c: np.ndarray, n=14) -> float:
    d = np.diff(c)
    gain, loss = np.clip(d, 0, None), np.clip(-d, 0, None)
    ag, al = wilder(gain, n)[-1], wilder(loss, n)[-1]
    if al == 0:
        return 100.0
    return float(100 - 100 / (1 + ag / al))


def ref_adx(h, lo, c, n=14) -> tuple[float, float, float]:
    up = np.r_[np.nan, np.diff(h)]
    dn = np.r_[np.nan, -np.diff(lo)]
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = true_range(h, lo, c)
    # Wilder sums from bar 1 (bar 0 has no previous bar).
    atr_w = wilder(tr, n, first=1)
    pdi = 100 * wilder(pdm, n, first=1) / atr_w
    mdi = 100 * wilder(mdm, n, first=1) / atr_w
    dx = 100 * np.abs(pdi - mdi) / (pdi + mdi)
    first_dx = int(np.argmax(~np.isnan(dx)))
    adx = wilder(dx, n, first=first_dx)
    return float(adx[-1]), float(pdi[-1]), float(mdi[-1])


def ref_macd(c: pd.Series) -> tuple[float, float, float]:
    line = ref_ema_series(c, 12) - ref_ema_series(c, 26)
    sig = ref_ema_series(line.dropna(), 9)
    return float(line.iloc[-1]), float(sig.iloc[-1]), float(line.iloc[-1] - sig.iloc[-1])


def ref_bollinger(c: pd.Series, n=20, k=2.0) -> dict[str, float]:
    w = c.tail(n).to_numpy(dtype=float)
    mid, sd = w.mean(), w.std(ddof=0)  # population std (ddof=0)
    up, low = mid + k * sd, mid - k * sd
    return {"bb_mid": mid, "bb_upper": up, "bb_lower": low,
            "pct_b": (c.iloc[-1] - low) / (up - low), "bandwidth": (up - low) / mid * 100}


def ref_cmf(h, lo, c, v, n=20) -> float:
    h, lo, c, v = (np.asarray(a, dtype=float)[-n:] for a in (h, lo, c, v))
    rng = h - lo
    mult = np.where(rng > 0, ((c - lo) - (h - c)) / np.where(rng > 0, rng, 1), 0.0)
    return float((mult * v).sum() / v.sum())


def ref_vwap(df: pd.DataFrame, start: int) -> tuple[float, float]:
    """(value/volume VWAP from TSETMC qTotCap/qTotTran5J, typical-price VWAP) since start_date."""
    part = df[df["date"] >= start]  # anchor day included
    vol = part["volume"].astype(float)
    factor = part["adj_factor"].astype(float) if "adj_factor" in part.columns else 1.0
    value = part["value"].astype(float) * factor  # Rial value adjusted like the prices
    value_vwap = float(value.sum() / vol.sum()) if vol.sum() else math.nan
    tp = (part["adj_high"] + part["adj_low"] + part["adj_close"]) / 3
    tp_vwap = float((tp * vol).sum() / vol.sum()) if vol.sum() else math.nan
    return value_vwap, tp_vwap


# The exchange band over time (from the market-rules skill): +-3 % until 1404-04-16,
# +-4 % from 1404-04-17 (2025-07-08), +-6 % from 1405-08-16 (2026-11-07).
BAND_SCHEDULE = ((0, 3.0), (20250708, 4.0), (20261107, 6.0))


def band_pct(date: int) -> float:
    pct = BAND_SCHEDULE[0][1]
    for start, value in BAND_SCHEDULE:
        if date >= start:
            pct = value
    return pct


def ref_band(prev_close: float, pct: float = 6.0, tick: float = 1.0) -> tuple[float, float]:
    return (math.ceil(prev_close * (1 - pct / 100) / tick) * tick,
            math.floor(prev_close * (1 + pct / 100) / tick) * tick)


def references(df: pd.DataFrame, price: float, nav: float | None, start: int) -> dict[str, float]:
    """Every reference value from the daily frame ``df`` (its last row = the evaluated day)."""
    h, lo, c = (df[k].to_numpy(dtype=float) for k in ("adj_high", "adj_low", "adj_close"))
    v = df["volume"].to_numpy(dtype=float)
    cs = df["adj_close"].astype(float)
    atr = ref_atr(h, lo, c)
    adx, pdi, mdi = ref_adx(h, lo, c)
    macd, sig, hist = ref_macd(cs)
    bb = ref_bollinger(cs)
    vwap_value, vwap_tp = ref_vwap(df, start)
    out = {
        "ema20": float(ref_ema_series(cs, 20).iloc[-1]), "ema50": float(ref_ema_series(cs, 50).iloc[-1]),
        "sma200": ref_sma(cs, 200), "rsi": ref_rsi(c), "macd": macd, "macd_signal": sig, "macd_hist": hist,
        "adx": adx, "plus_di": pdi, "minus_di": mdi, "atr": atr, "atr_pct": atr / price * 100,
        **bb, "cmf": ref_cmf(h, lo, c, v),
        "vwap": vwap_value, "vwap_typical": vwap_tp, "vwap_dist": (price / vwap_value - 1) * 100,
        "vwap_dist_typical": (price / vwap_tp - 1) * 100,
        "donchian_upper": float(np.max(h[-20:])), "donchian_lower": float(np.min(lo[-20:])),
        "stop_atr": price - 2 * atr, "stop_percent": price * 0.9, "stop_swing_low": float(np.min(lo[-20:])),
    }
    if nav:
        out["bubble"] = (price / nav - 1) * 100
    return out


# ---------------------------------------------------------------- comparison helpers
def diff_pct(app: float, ref: float) -> float:
    if ref == 0:
        return 0.0 if app == 0 else math.inf
    return abs(app - ref) / abs(ref) * 100


def fmt(x: Any) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "-"
    if isinstance(x, (int, float)):
        return f"{x:,.4f}" if abs(x) < 100 else f"{x:,.1f}"
    return str(x)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify the indicators shown on the fund detail page")
    ap.add_argument("--tolerance", type=float, default=0.5, help="max |diff| in percent (default 0.5)")
    ap.add_argument("--out", default=None, help="also write the report to this file")
    ap.add_argument("--fund", default=None, help="only this fund symbol")
    ap.add_argument("--config", default=None, help="config.yaml (default: FUND_MONITOR_CONFIG or ./config.yaml)")
    ap.add_argument("--db", default=None, help="database path (default: from config / FUND_MONITOR_DB)")
    args = ap.parse_args(argv)

    from fastapi.testclient import TestClient

    from fund_monitor.web.app import create_app

    config = load_config(args.config)
    if args.db:
        config.app.database_path = args.db
    client = TestClient(create_app(config, start_schedulers=False))
    lines: list[str] = []
    totals = {"PASS": 0, "FAIL": 0, "NOT SHOWN": 0}
    fail_rows: list[str] = []

    def emit(text: str = "") -> None:
        lines.append(text)
        print(text)

    with Storage(config.app.database_path) as storage:
        refresh_config(config, storage)
        codes = cached_ins_codes(config, storage)
        emit(f"DB: {config.app.database_path} | tolerance {args.tolerance}% | Bollinger: app uses population std (ddof=0)")
        for fund in config.funds:
            if args.fund and fund.symbol != args.fund:
                continue
            ins = fund.ins_code or codes.get(fund.symbol)
            if not ins:
                emit(f"\n### {fund.symbol}: insCode not resolved — skipped")
                continue
            df = adjusted_frame(storage, ins)
            df_old = adjusted_frame(storage, ins, drop_no_trade=False)  # what the pre-Task-3 code saw
            if len(df) < 60:
                emit(f"\n### {fund.symbol}: only {len(df)} trading days — skipped")
                continue
            last = df.iloc[-1]
            d_date = int(last["date"])
            close_d = float(last["adj_close"])
            close_prev = float(df.iloc[-2]["adj_close"])
            nav_df = storage.get_nav_df(ins)
            nav_row = nav_df[(nav_df["date"] <= d_date) & (nav_df["redeem"] > 0)].tail(1)
            nav = float(nav_row["redeem"].iloc[0]) if not nav_row.empty else None
            nav_date = int(nav_row["date"].iloc[0]) if not nav_row.empty else None
            start = parse_date_to_gregorian_int(fund.start_date)

            daily = client.get(f"/api/funds/{fund.symbol}").json()
            # The detail page's sections (same API the page calls).
            det_res = client.get(f"/api/funds/{fund.symbol}/analysis")
            detail = det_res.json().get("analysis") if det_res.status_code == 200 else None
            if detail is not None and detail.get("available") is False:
                detail = None
            # The /#live payload, only to detect it if the page were still reading it.
            live_res = client.get(f"/api/live/{fund.symbol}")
            live = live_res.json().get("analysis") if live_res.status_code == 200 else None
            live_price = float(live["price"]) if live and live.get("price") else None

            # Reference sets for the input-source detection.
            ref = references(df, close_d, nav, start)                       # REQUIRED input
            ref_prev = references(df.iloc[:-1], close_prev, nav, start)      # previous day's close/series
            ref_old = references(df_old[df_old["date"] <= d_date], close_d, nav, start)  # incl. no-trade days
            candidates = [
                (f"daily close {gregorian_int_to_jalali(d_date)} ({close_d:,.0f})", ref),
                (f"daily close {gregorian_int_to_jalali(int(df.iloc[-2]['date']))} ({close_prev:,.0f})", ref_prev),
            ]
            if live_price:
                candidates.append((f"/#live snapshot {live.get('snapshot_ts')} price {live_price:,.0f}",
                                   references(df, live_price, nav, start)))
            candidates.append(("series incl. no-trade days (old code), daily close", ref_old))

            def source_of(key: str, app_value: float, candidates=candidates, df=df) -> str:
                for label, cand in candidates:
                    if key in cand and not math.isnan(cand[key]) and diff_pct(app_value, cand[key]) <= args.tolerance:
                        return label
                if key == "cmf":  # look for the older day whose CMF equals the app value
                    h, lo, c = (df[k].to_numpy(dtype=float) for k in ("adj_high", "adj_low", "adj_close"))
                    v = df["volume"].to_numpy(dtype=float)
                    for end in range(len(df) - 1, 19, -1):
                        val = ref_cmf(h[:end + 1], lo[:end + 1], c[:end + 1], v[:end + 1])
                        if abs(val - app_value) <= 1e-4:
                            return f"CMF of an OLDER day: {gregorian_int_to_jalali(int(df['date'].iloc[end]))}"
                return "no candidate matches"

            emit(f"\n### {fund.symbol} — latest stored day {gregorian_int_to_jalali(d_date)}, close {close_d:,.0f}, "
                 f"NAV {fmt(nav)} ({gregorian_int_to_jalali(nav_date) if nav_date else '-'}), "
                 f"detail sections as_of: {detail.get('data_ts') if detail else 'none'}")
            emit(f"{'source':<8} {'indicator':<16} {'app value':>16} {'reference':>16} {'diff%':>8}  {'result':<9} input the app used")

            def check(section: str, key: str, app_value: Any, ref_key: str | None = None,
                      ref=ref, fund=fund, source_of=source_of) -> None:
                ref_key = ref_key or key
                reference = ref.get(ref_key, math.nan)
                if app_value is None or (isinstance(app_value, float) and math.isnan(app_value)):
                    totals["NOT SHOWN"] += 1
                    emit(f"{section:<8} {key:<16} {'not shown':>16} {fmt(reference):>16} {'-':>8}  NOT SHOWN")
                    return
                app_value = float(app_value)
                d = diff_pct(app_value, reference)
                result = "PASS" if d <= args.tolerance else "FAIL"
                totals[result] += 1
                src = source_of(ref_key, app_value)
                row = (f"{section:<8} {key:<16} {fmt(app_value):>16} {fmt(reference):>16} {d:>7.3f}%  {result:<9} {src}")
                emit(row)
                if result == "FAIL":
                    fail_rows.append(f"{fund.symbol}: {row.strip()}")

            # Header (GET /api/funds) and TSETMC final price.
            final = TSETMC_FINAL_1405_08_20.get(fund.symbol)
            hdr_price = float(daily.get("last_price") or math.nan)
            if final:
                d = diff_pct(hdr_price, final)
                ok = daily.get("last_date_jalali") == FINAL_DATE and d <= args.tolerance
                totals["PASS" if ok else "FAIL"] += 1
                row = (f"{'header':<8} {'price vs TSETMC':<16} {fmt(hdr_price):>16} {fmt(float(final)):>16} {d:>7.3f}%  "
                       f"{'PASS' if ok else 'FAIL':<9} app date {daily.get('last_date_jalali')} vs TSETMC final {FINAL_DATE}")
                emit(row)
                if not ok:
                    fail_rows.append(f"{fund.symbol}: {row.strip()}")
            prev_close = float(last["prev_close"]) * float(last.get("adj_factor", 1.0) or 1.0)
            ref["change"] = (close_d / prev_close - 1) * 100 if prev_close else math.nan
            check("header", "daily change %", daily.get("daily_change_pct"), "change")
            check("header", "bubble %", daily.get("bubble_pct"), "bubble")
            ts = daily.get("trading_state") or {}
            band_lo, band_hi = ref_band(prev_close, band_pct(d_date))
            ref["band_lo"], ref["band_hi"] = band_lo, band_hi
            check("header", "band low", ts.get("band_lo"), "band_lo")
            check("header", "band high", ts.get("band_hi"), "band_hi")

            ind = daily.get("indicators") or {}
            trend, mom = ind.get("trend") or {}, ind.get("momentum") or {}
            vol, lev = ind.get("volatility") or {}, ind.get("levels") or {}
            check("daily", "ema20", trend.get("ema20"))
            check("daily", "ema50", trend.get("ema50"))
            check("daily", "sma200", trend.get("sma200"))
            check("daily", "rsi14", mom.get("rsi"), "rsi")
            check("daily", "macd_hist", trend.get("macd_hist"))
            check("daily", "adx14", trend.get("adx"), "adx")
            check("daily", "+di", trend.get("plus_di"), "plus_di")
            check("daily", "-di", trend.get("minus_di"), "minus_di")
            check("daily", "%B", vol.get("bollinger_pct_b"), "pct_b")
            check("daily", "bandwidth", vol.get("bollinger_bandwidth"), "bandwidth")
            check("daily", "avwap", lev.get("anchored_vwap"), "vwap")
            check("daily", "donchian_upper", lev.get("donchian_upper"))
            check("daily", "donchian_lower", lev.get("donchian_lower"))
            stops = {s["method"]: s["price"] for s in (daily.get("stops") or {}).get("suggested", [])}
            check("stopcard", "stop atr", stops.get("atr"), "stop_atr")
            check("stopcard", "stop percent", stops.get("percent"), "stop_percent")
            check("stopcard", "stop swing_low", stops.get("swing_low"), "stop_swing_low")

            flow_metrics = (daily.get("flow") or {}).get("metrics") or {}
            check("daily", "cmf20", flow_metrics.get("cmf"), "cmf")

            if detail:
                # Every section must carry the header's as_of.
                same = detail.get("data_ts") == daily.get("last_date_jalali")
                totals["PASS" if same else "FAIL"] += 1
                row = (f"{'detail':<8} {'as_of':<16} {str(detail.get('data_ts')):>16} "
                       f"{str(daily.get('last_date_jalali')):>16} {'-':>8}  {'PASS' if same else 'FAIL':<9} header vs sections")
                emit(row)
                if not same:
                    fail_rows.append(f"{fund.symbol}: {row.strip()}")
                live = detail
                tr, mo = live.get("trend") or {}, live.get("momentum") or {}
                vo, vf, ms = live.get("volatility") or {}, live.get("volume_flow") or {}, live.get("market_specific") or {}
                check("detail", "ema20", tr.get("ema20"))
                check("detail", "ema50", tr.get("ema50"))
                check("detail", "adx14", tr.get("adx"), "adx")
                check("detail", "+di", tr.get("plus_di"), "plus_di")
                check("detail", "-di", tr.get("minus_di"), "minus_di")
                check("detail", "rsi14", mo.get("rsi"), "rsi")
                check("detail", "macd", mo.get("macd"))
                check("detail", "macd_signal", mo.get("signal"), "macd_signal")
                check("detail", "macd_hist", mo.get("hist"), "macd_hist")
                check("detail", "atr14", vo.get("atr"), "atr")
                check("detail", "atr %", vo.get("atr_pct"), "atr_pct")
                check("detail", "bb_upper", vo.get("bb_upper"))
                check("detail", "bb_mid", vo.get("bb_mid"))
                check("detail", "bb_lower", vo.get("bb_lower"))
                check("detail", "%B", vo.get("pct_b"), "pct_b")
                check("detail", "bandwidth", vo.get("bandwidth"))
                lstops = {s["method"]: s["price"] for s in vo.get("stops") or []}
                check("detail", "stop atr", lstops.get("atr"), "stop_atr")
                check("detail", "stop percent", lstops.get("percent"), "stop_percent")
                check("detail", "stop swing_low", lstops.get("swing_low"), "stop_swing_low")
                check("detail", "cmf20", vf.get("cmf"), "cmf")
                check("detail", "avwap", vf.get("anchored_vwap"), "vwap")
                check("detail", "vwap dist %", vf.get("price_vs_vwap_pct"), "vwap_dist")
                bub = ms.get("bubble")
                check("detail", "bubble %", bub * 100 if bub is not None else None, "bubble")
            else:
                emit("detail   (no daily analysis for this fund)")

    emit("")
    emit(f"TOTAL: PASS {totals['PASS']} | FAIL {totals['FAIL']} | NOT SHOWN {totals['NOT SHOWN']}")
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 1 if totals["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
