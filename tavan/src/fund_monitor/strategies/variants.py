"""Simple, robust strategy variants V0-V6, compared on risk-adjusted results.

All parameters are fixed in advance (EMA50, ±2 % band, 20-day volatility, 80th
percentile, 60-bar warm-up). Execution model shared by V0-V5:

* Signals at the CLOSE of day t (only data <= t), executed at the OPEN of the next
  trading day. An open locked at limit-up (buy) / limit-down (sell) does not fill; the
  order is retried at the next open. Closures have no bars, so nothing trades.
* Equal weight across the funds that are "on" (× the V5 exposure scale), total <= 100 %.
  The portfolio is rebalanced to the targets only when the target vector changes (a
  switch, a fund becoming eligible); otherwise positions drift.
* Each fund enters the universe at its first trading day + 60 bars (EMA50 warm-up).
* Costs: the market-rules buy fee, sell fee + tax. Fractional units (no lot rounding).
* Valuation: mark to market at the close (no exit fee at the end of a window).

V6 is the current agent strategy, replayed by ``agent.simulate.simulate``.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from fund_monitor.config import Config
from fund_monitor.data.storage import Storage
from fund_monitor.market_rules import MarketRules, band, load_market_rules

EMA_SPAN = 50
BAND = 0.02
WARMUP_BARS = 60
VOL_WINDOW = 20
VOL_PCTL = 0.80
LOCK_TOL = 0.0005            # an open within 0.05 % of the band edge counts as locked

MAIN_VARIANTS = ("V0", "V1", "V2", "V3", "V4", "V5", "V6")
DESCRIPTIONS = {
    "V0": "equal-weight buy-and-hold",
    "V1": "per fund: hold while close > EMA50",
    "V2": "per fund, ±2% band: in > EMA50×1.02, out < EMA50×0.98",
    "V3": "one market signal: equal-weight index of the funds, ±2% band on EMA50",
    "V4": "one market signal: TSE total index (شاخص کل), ±2% band on EMA50",
    "V5": "best of V2/V3/V4 + 50% exposure when 20d volatility > its past 80th percentile",
    "V6": "current agent strategy (trend regime, ATR trailing stop) - reference",
}


@dataclass
class Universe:
    frames: dict[str, pd.DataFrame]          # date, open, high, low, close, lo, hi (adjusted)
    symbols: dict[str, str]
    first_day: dict[str, int]
    eligible_from: dict[str, int]
    dates: list[int]
    index: pd.DataFrame | None = None        # date, close (TSE total index)
    index_ins_code: str | None = None
    notes: list[str] = field(default_factory=list)


def _d(value: int) -> dt.date:
    return dt.date(int(value) // 10000, int(value) // 100 % 100, int(value) % 100)


def load_universe(config: Config, storage: Storage, rules: MarketRules | None = None) -> Universe:
    """Every configured fund from its first stored trading day, adjusted, with daily bands."""
    from fund_monitor.data.backfill import TOTAL_INDEX_KEY
    from fund_monitor.data.symbols import cached_ins_codes
    from fund_monitor.service import adjusted_frame

    rules = rules or load_market_rules(config)
    codes = cached_ins_codes(config, storage)
    frames: dict[str, pd.DataFrame] = {}
    symbols: dict[str, str] = {}
    first: dict[str, int] = {}
    elig: dict[str, int] = {}
    notes: list[str] = []
    for fund in config.funds:
        code = fund.ins_code or codes.get(fund.symbol)
        if not code:
            notes.append(f"{fund.symbol}: insCode unknown, skipped")
            continue
        raw = adjusted_frame(storage, code)
        if raw.empty:
            notes.append(f"{fund.symbol}: no price data, skipped")
            continue
        o, h, lo_, c = (("adj_open", "adj_high", "adj_low", "adj_close") if "adj_close" in raw.columns
                        else ("open", "high", "low", "close"))
        df = pd.DataFrame({
            "date": raw["date"].astype(int), "open": raw[o].astype(float), "high": raw[h].astype(float),
            "low": raw[lo_].astype(float), "close": raw[c].astype(float),
        }).reset_index(drop=True)
        # The day's band from TSETMC's previous close (adjusted like the bar).
        factor = raw["adj_factor"].astype(float) if "adj_factor" in raw.columns else pd.Series(1.0, index=raw.index)
        prev = (raw["prev_close"].astype(float) * factor) if "prev_close" in raw.columns else df["close"].shift(1)
        prev = prev.where(prev > 0, df["close"].shift(1))
        bands = [band(float(p), rules, date=int(d)) if pd.notna(p) and p > 0 else (0.0, 0.0)
                 for p, d in zip(prev, df["date"], strict=False)]
        df["lo"] = [b[0] for b in bands]
        df["hi"] = [b[1] for b in bands]
        frames[code] = df
        symbols[code] = fund.symbol
        first[code] = int(df["date"].iloc[0])
        if len(df) > WARMUP_BARS:
            elig[code] = int(df["date"].iloc[WARMUP_BARS])
        else:
            notes.append(f"{fund.symbol}: fewer than {WARMUP_BARS + 1} bars, never eligible")
    dates = sorted({int(d) for df in frames.values() for d in df["date"]})
    index_code = storage.get_meta(TOTAL_INDEX_KEY)
    index_df = storage.get_index_df(index_code) if index_code else None
    if index_df is not None and index_df.empty:
        index_df = None
    if index_df is None:
        notes.append("TSE total index: no data (run `backfill --since-inception`); V4 not available")
    return Universe(frames, symbols, first, elig, dates, index_df, index_code, notes)


# -- signals -------------------------------------------------------------------
def _ema(close: pd.Series) -> pd.Series:
    return close.ewm(span=EMA_SPAN, adjust=False, min_periods=EMA_SPAN).mean()


def band_state(close: pd.Series, band_pct: float) -> pd.Series:
    """On/off with hysteresis: on above EMA50×(1+b), off below EMA50×(1-b); b=0 is V1."""
    ema = _ema(close)
    out = np.zeros(len(close), dtype=bool)
    on = False
    for i, (c, e) in enumerate(zip(close.to_numpy(), ema.to_numpy(), strict=False)):
        if np.isnan(e):
            on = False
        elif band_pct <= 0:
            on = c > e
        elif not on and c > e * (1 + band_pct):
            on = True
        elif on and c < e * (1 - band_pct):
            on = False
        out[i] = on
    return pd.Series(out, index=close.index)


def composite_level(u: Universe) -> pd.Series:
    """Equal-weight index of the funds (chained mean of daily returns; a fund is included
    from its second bar). Equivalent to normalizing each fund to 1 on its first day."""
    rets = []
    for code, df in u.frames.items():
        r = df.set_index("date")["close"].pct_change()
        rets.append(r.rename(code))
    panel = pd.concat(rets, axis=1).reindex(u.dates)
    mean = panel.mean(axis=1, skipna=True).fillna(0.0)
    return (1 + mean).cumprod()


def vol_scale(level: pd.Series) -> pd.Series:
    """0.5 when the 20-day realized volatility is above the 80th percentile of its own
    PAST values (expanding window, strictly before today), else 1.0."""
    logret = np.log(level).diff()
    vol = logret.rolling(VOL_WINDOW, min_periods=VOL_WINDOW).std()
    thr = vol.shift(1).expanding(min_periods=VOL_WINDOW).quantile(VOL_PCTL)
    return pd.Series(np.where(vol > thr, 0.5, 1.0), index=level.index)


@dataclass
class Signals:
    on: pd.DataFrame        # dates x funds, bool (eligible and signal on)
    scale: pd.DataFrame     # dates x funds, exposure multiplier
    eligible: pd.DataFrame  # dates x funds, bool
    detail: str = ""
    market: bool = False    # one signal for all funds (V3/V4, V5 on those)


def _eligible(u: Universe) -> pd.DataFrame:
    idx = pd.Index(u.dates)
    return pd.DataFrame({c: pd.Series(idx >= u.eligible_from.get(c, 10**9), index=idx) for c in u.frames})


def _per_fund(u: Universe, band_pct: float) -> pd.DataFrame:
    cols = {}
    for code, df in u.frames.items():
        st = band_state(df["close"], band_pct)
        st.index = df["date"].to_numpy()
        cols[code] = st.astype(float).reindex(u.dates).ffill().fillna(0.0).astype(bool)
    return pd.DataFrame(cols)


def _market(u: Universe, level: pd.Series, band_pct: float) -> pd.Series:
    st = band_state(level.reset_index(drop=True), band_pct)
    st.index = level.index
    # The level is valid only from its own 60th bar (EMA warm-up).
    st.iloc[:WARMUP_BARS] = False
    return st


def index_level(u: Universe) -> pd.Series | None:
    if u.index is None:
        return None
    s = u.index.set_index(u.index["date"].astype(int))["close"].astype(float)
    return s[~s.index.duplicated()].sort_index()


def build_signals(u: Universe, variant: str, band_pct: float = BAND, v5_base: str | None = None) -> Signals:
    elig = _eligible(u)
    ones = pd.DataFrame(1.0, index=elig.index, columns=elig.columns)
    if variant == "V0":
        return Signals(elig.copy(), ones, elig)
    if variant == "V1":
        return Signals(_per_fund(u, 0.0) & elig, ones, elig)
    if variant == "V2":
        return Signals(_per_fund(u, band_pct) & elig, ones, elig)
    if variant in ("V3", "V4"):
        level = composite_level(u) if variant == "V3" else index_level(u)
        if level is None:
            raise ValueError("V4 needs the TSE total index history (run backfill --since-inception)")
        st = _market(u, level, band_pct)
        # Index days may differ from fund days: the state as of the latest index day <= t.
        st = (st.astype(float).reindex(sorted(set(st.index) | set(u.dates))).ffill().fillna(0.0)
              .reindex(u.dates).astype(bool))
        on = pd.DataFrame({c: st.astype(bool).to_numpy() for c in elig.columns}, index=elig.index) & elig
        return Signals(on, ones, elig, market=True)
    if variant == "V5":
        base = v5_base or "V3"
        sig = build_signals(u, base, band_pct)
        if base == "V2":
            scale = pd.DataFrame({
                c: vol_scale(df.set_index("date")["close"]).reindex(u.dates).ffill().fillna(1.0)
                for c, df in u.frames.items()})
        else:
            level = composite_level(u) if base == "V3" else index_level(u)
            assert level is not None
            sc = vol_scale(level).reindex(sorted(set(level.index) | set(u.dates))).ffill().fillna(1.0)
            sc = sc.reindex(u.dates)
            scale = pd.DataFrame({c: sc.to_numpy() for c in elig.columns}, index=elig.index)
        return Signals(sig.on, scale, elig, detail=f"base {base}", market=sig.market)
    raise ValueError(f"unknown variant {variant}")


def target_weights(sig: Signals, date: int) -> dict[str, float]:
    """Equal weight across the funds that are on at the close of ``date`` (× scale)."""
    if date not in sig.on.index:
        prior = [d for d in sig.on.index if d <= date]
        if not prior:
            return {}
        date = prior[-1]
    on = sig.on.loc[date]
    n = int(on.sum())
    if n == 0:
        return {}
    return {c: float(sig.scale.loc[date, c]) / n for c in on.index if bool(on[c])}


# -- execution ------------------------------------------------------------------
def run_portfolio(u: Universe, sig: Signals, start: int, end: int, rules: MarketRules,
                  capital: float = 1_000_000_000.0) -> dict[str, Any]:
    """Next-open execution of the targets of ``sig`` over [start, end]."""
    fee_b, fee_s = rules.fee_buy, rules.fee_sell + rules.sell_tax
    bars = {c: df.set_index("date") for c, df in u.frames.items()}
    all_dates = u.dates
    days = [d for d in all_dates if start <= d <= end]
    if not days:
        return {"error": "no trading days"}
    pos_idx = {d: i for i, d in enumerate(all_dates)}
    cash, qty = capital, {c: 0.0 for c in u.frames}
    last_px: dict[str, float] = {}
    last_target: dict[str, float] | None = None
    pending: set[str] = set()
    target: dict[str, float] = {}
    eq_rows, trades, fees = [], 0, 0.0
    decided_dates = [all_dates[pos_idx[d] - 1] for d in days if pos_idx[d] > 0]
    switches = count_switches(sig, decided_dates)
    for d in days:
        i = pos_idx[d]
        decided = all_dates[i - 1] if i > 0 else None
        target = target_weights(sig, decided) if decided is not None else {}
        if target != last_target:
            pending = set(target) | {c for c, q in qty.items() if q > 0}
            last_target = target
        today = {c: bars[c].loc[d] for c in u.frames if d in bars[c].index}
        for c, row in today.items():
            last_px[c] = float(row["open"])
        equity_open = cash + sum(q * last_px.get(c, 0.0) for c, q in qty.items() if q > 0)
        # Sells first (they fund the buys), then buys with the cash available.
        for side in ("SELL", "BUY"):
            for c in sorted(pending):
                if c not in today:
                    continue                      # halted / not yet listed: retry next open
                row = today[c]
                o, lo, hi = float(row["open"]), float(row["lo"]), float(row["hi"])
                if o <= 0:
                    continue
                desired = target.get(c, 0.0) * equity_open
                cur = qty[c] * o
                diff = desired - cur
                if side == "SELL" and diff < -1e-6 * equity_open:
                    if lo > 0 and o <= lo * (1 + LOCK_TOL):
                        continue                  # locked at limit-down: no buyer at the open
                    sell_q = min(qty[c], -diff / o)
                    value = sell_q * o
                    fee = value * fee_s
                    cash += value - fee
                    fees += fee
                    qty[c] -= sell_q
                    if qty[c] * o < 1e-6 * equity_open:
                        qty[c] = 0.0
                    trades += 1
                    pending.discard(c)
                elif side == "BUY" and diff > 1e-6 * equity_open:
                    if hi > 0 and o >= hi * (1 - LOCK_TOL):
                        continue                  # locked at limit-up: no seller at the open
                    value = min(diff, cash / (1 + fee_b))
                    if value <= 1e-6 * equity_open:
                        continue
                    fee = value * fee_b
                    cash -= value + fee
                    fees += fee
                    qty[c] += value / o
                    trades += 1
                    pending.discard(c)
                elif side == "BUY" and abs(diff) <= 1e-6 * equity_open:
                    pending.discard(c)
        for c, row in today.items():
            last_px[c] = float(row["close"])
        pos_value = sum(q * last_px.get(c, 0.0) for c, q in qty.items() if q > 0)
        eq_rows.append((d, cash + pos_value, pos_value))
    curve = pd.DataFrame(eq_rows, columns=["date", "equity", "positions"])
    return metrics(curve, capital, trades=trades, fees=fees, switches=switches)


def count_switches(sig: Signals, decided: list[int]) -> int:
    """Signal flips inside the window, eligibility changes excluded.

    Per-fund variants: one per fund that turns on or off. Market-signal variants: one per
    day the market signal flips. V5 also counts each change of the exposure level.
    """
    n = 0
    for a, b in zip(decided, decided[1:], strict=False):
        both = sig.eligible.loc[a] & sig.eligible.loc[b]
        oa, ob = sig.on.loc[a] & both, sig.on.loc[b] & both
        flips = (oa != ob)
        scale_moves = (sig.scale.loc[a] != sig.scale.loc[b]) & oa & ob
        if sig.market:
            n += int(bool(flips.any())) + int(bool(scale_moves.any()))
        else:
            n += int(flips.sum()) + int(scale_moves.sum())
    return n


def metrics(curve: pd.DataFrame, capital: float, *, trades: int, fees: float,
            switches: int | None) -> dict[str, Any]:
    from fund_monitor.dates import gregorian_int_to_jalali

    eq = curve["equity"].astype(float).to_numpy()
    pos = curve["positions"].astype(float).to_numpy()
    first, last = int(curve["date"].iloc[0]), int(curve["date"].iloc[-1])
    ret = (eq[-1] / capital - 1) * 100
    years = max((_d(last) - _d(first)).days, 1) / 365.25
    cagr = ((eq[-1] / capital) ** (1 / years) - 1) * 100 if eq[-1] > 0 else -100.0
    peak = np.maximum.accumulate(np.concatenate([[capital], eq]))[1:]
    max_dd = float(((eq / peak) - 1).min() * 100)
    months = pd.Series(eq, index=[gregorian_int_to_jalali(int(d))[:7] for d in curve["date"]])
    month_end = months.groupby(level=0, sort=False).last()
    prev = month_end.shift(1).fillna(capital)
    month_ret = (month_end / prev - 1) * 100
    worst = month_ret.idxmin()
    invested = np.where(eq > 0, pos / eq, 0.0)
    return {
        "first": first, "last": last, "days": len(eq),
        "return_pct": ret, "cagr_pct": cagr, "max_dd_pct": max_dd,
        "ret_dd": (ret / abs(max_dd)) if max_dd < 0 else (math.inf if ret > 0 else 0.0),
        "worst_month": worst, "worst_month_pct": float(month_ret.min()),
        "avg_invested_pct": float(invested.mean() * 100),
        "switches": switches, "trades": int(trades), "fees_rial": float(fees),
        "time_in_market_pct": float((pos > 0).mean() * 100),
        "curve": curve,
    }


def windows(u: Universe) -> dict[str, tuple[int, int]]:
    """Full history (from the first fund's first day + 60 bars) and its two date halves."""
    start = min(u.eligible_from.values())
    end = u.dates[-1]
    mid = _d(start) + (_d(end) - _d(start)) / 2
    mid_i = mid.year * 10000 + mid.month * 100 + mid.day
    second = min(d for d in u.dates if d > mid_i)
    first_end = max(d for d in u.dates if d <= mid_i)
    return {"full": (start, end), "first half": (start, first_end), "second half": (second, end)}


def run_v6(config: Config, start: int, end: int, capital_toman: float = 100_000_000) -> dict[str, Any]:
    """The current agent strategy over [start, end], in the same metrics."""
    from fund_monitor.agent.config import load_agent_config
    from fund_monitor.agent.simulate import simulate
    from fund_monitor.agent.store import AgentStore

    with AgentStore(config.app.database_path) as store:
        cfg = load_agent_config(store)
    res = simulate(config, cfg, date_from=start, date_to=end, capital_toman=capital_toman,
                   session_name=f"variants V6 {start}-{end}")
    if res.get("error"):
        return {"error": res["error"]}
    rows = [(int(r["ts"][:10].replace("-", "")), r["equity"], r["positions_value"]) for r in res["equity_curve"]]
    curve = pd.DataFrame(rows, columns=["date", "equity", "positions"]).groupby("date", as_index=False).last()
    held: dict[str, float] = {}
    switches = 0
    for t in res["trade_list"]:
        before = held.get(t["symbol"], 0.0)
        after = before + (t["quantity"] if t["side"] == "BUY" else -t["quantity"])
        held[t["symbol"]] = after
        if (before <= 0) != (after <= 0):
            switches += 1
    return metrics(curve, res["capital_rial"], trades=len(res["trade_list"]),
                   fees=sum(t["fee"] for t in res["trade_list"]), switches=switches)


def choose_default(results: dict[str, dict[str, dict[str, Any]]]) -> tuple[str, str]:
    """Best return/DD on the full history among the main variants that are no worse
    than V1 on return/DD in BOTH halves; V1 if none qualifies."""
    def rd(v: str, w: str) -> float | None:
        r = results.get(v, {}).get(w)
        return None if not r or r.get("error") else r["ret_dd"]

    base1, base2 = rd("V1", "first half"), rd("V1", "second half")
    qualified = []
    for v in MAIN_VARIANTS:
        full, h1, h2 = rd(v, "full"), rd(v, "first half"), rd(v, "second half")
        if None in (full, h1, h2, base1, base2):
            continue
        if h1 >= base1 and h2 >= base2:  # type: ignore[operator]
            qualified.append((full, v))
    if not qualified:
        return "V1", "no variant qualified -> V1"
    best = max(qualified)[1]
    names = ", ".join(v for _, v in sorted(qualified, reverse=True))
    return best, f"qualified (>= V1 return/DD in both halves): {names}; best full-history return/DD: {best}"


def run_all(config: Config, storage: Storage, *, include_v6: bool = True,
            capital: float = 1_000_000_000.0, progress: Any = None) -> dict[str, Any]:
    rules = load_market_rules(config)
    u = load_universe(config, storage, rules)
    if not u.eligible_from:
        return {"error": "no fund has enough history", "notes": u.notes}
    wins = windows(u)
    results: dict[str, dict[str, dict[str, Any]]] = {}

    def run(label: str, sig: Signals | None, err: str | None = None) -> None:
        results[label] = {}
        for w, (a, b) in wins.items():
            results[label][w] = {"error": err} if sig is None else run_portfolio(u, sig, a, b, rules, capital)
        if progress:
            progress(label)

    for v in ("V0", "V1", "V2", "V3"):
        run(v, build_signals(u, v))
    try:
        run("V4", build_signals(u, "V4"))
    except ValueError as exc:
        run("V4", None, str(exc))
    base_scores = {v: results[v]["full"].get("ret_dd") for v in ("V2", "V3", "V4")
                   if not results[v]["full"].get("error")}
    v5_base = max(base_scores, key=lambda k: base_scores[k]) if base_scores else "V3"
    run("V5", build_signals(u, "V5", v5_base=v5_base))
    for v in ("V2", "V3"):
        for b in (0.01, 0.03):
            run(f"{v}@{int(b * 100)}%", build_signals(u, v, band_pct=b))
    if include_v6:
        results["V6"] = {}
        for w, (a, b) in wins.items():
            results["V6"][w] = run_v6(config, a, b, capital_toman=capital / 10)
        if progress:
            progress("V6")
    else:
        results["V6"] = {w: {"error": "skipped (--skip-v6)"} for w in wins}
    chosen, reason = choose_default(results)
    best_25 = max((v for v in ("V2", "V3", "V4", "V5") if not results[v]["full"].get("error")),
                  key=lambda v: results[v]["full"]["ret_dd"])
    first_days = {u.symbols[c]: u.first_day[c] for c in u.frames}
    return {"windows": wins, "results": results, "chosen": chosen, "reason": reason,
            "v5_base": v5_base, "best_v2_v5": best_25, "first_days": first_days,
            "eligible_from": {u.symbols[c]: d for c, d in u.eligible_from.items()},
            "index": {"ins_code": u.index_ins_code,
                      "first": int(u.index["date"].iloc[0]) if u.index is not None else None,
                      "last": int(u.index["date"].iloc[-1]) if u.index is not None else None,
                      "rows": int(len(u.index)) if u.index is not None else 0},
            "notes": u.notes}
