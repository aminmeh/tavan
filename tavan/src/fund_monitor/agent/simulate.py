"""Daily-resolution paper-trading simulation ("تست خرید و فروش").

Execution model (no look-ahead):

* Decisions are taken at the CLOSE of day ``d`` using only rows ``<= d``.
* A non-HOLD decision becomes a day order for ``d+1``, executed at the OPEN of the
  next trading day within that day's ±band (market-on-open semantics: the limit
  is the band edge). An open locked at limit-up (buy) / limit-down (sell) does
  not fill; the reason is counted in the funnel. Unfilled orders expire.
* Stops are checked on bars after the entry bar; a gap below the stop fills at
  the open, a day locked at limit-down does not fill.
* Funds share one wallet and are processed date by date (outer loop dates,
  inner loop funds), so cash competition and the equity curve are real.
* Every trade, order and equity row carries the bar's own timestamp.

Approximations: fills at the open price with no slippage or queue position; the
order size is capped at ``max_fill_pct_of_day_volume`` of that day's volume.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter
from typing import Any

import pandas as pd

from fund_monitor.agent.broker import PaperBroker
from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.decision import rule_based_decision
from fund_monitor.agent.guards import GuardContext, apply_guard, effective_limits
from fund_monitor.agent.money import toman_to_rial
from fund_monitor.agent.reports import compute_metrics
from fund_monitor.agent.skills import get_enabled_skills, sync_skill_files
from fund_monitor.agent.store import AgentStore
from fund_monitor.agent.trend import trailing_stop, trend_features
from fund_monitor.analysis.flow import analyze_flow
from fund_monitor.config import Config, FundConfig
from fund_monitor.data.funds import FundRepository
from fund_monitor.data.storage import Storage
from fund_monitor.data.symbols import cached_ins_codes
from fund_monitor.dates import TEHRAN_TZ, gregorian_int_to_jalali
from fund_monitor.market_rules import MarketRules, band, load_market_rules, round_to_tick, tick_for
from fund_monitor.service import adjusted_frame, fund_signal

RESOLUTION = "daily_approximate"
EXECUTION = "decide_at_close_fill_next_open"
WARMUP_BARS = 40
OPEN_HHMM = "09:00"
CLOSE_HHMM = "12:30"


def bar_ts(date: int, hhmm: str = CLOSE_HHMM) -> str:
    """ISO timestamp of a bar in Tehran time, e.g. ``2026-10-05T12:30:00+03:30``."""
    s = str(int(date))
    return f"{s[:4]}-{s[4:6]}-{s[6:]}T{hhmm}:00+03:30"


def _price_cols(df: pd.DataFrame) -> tuple[str, str, str, str]:
    if "adj_close" in df.columns:
        return "adj_open", "adj_high", "adj_low", "adj_close"
    return "open", "high", "low", "close"


def _prev_close_for_row(df: pd.DataFrame, i: int) -> float:
    """TSETMC's previous close of bar ``i`` (the band base), adjusted like the bar."""
    row = df.iloc[i]
    if "prev_close" in df.columns and pd.notna(row["prev_close"]) and float(row["prev_close"]) > 0:
        factor = float(row["adj_factor"]) if "adj_factor" in df.columns and pd.notna(row["adj_factor"]) else 1.0
        return float(row["prev_close"]) * factor
    if i > 0:
        return float(df.iloc[i - 1][_price_cols(df)[3]])
    return 0.0


def _band_for_row(df: pd.DataFrame, i: int, rules: MarketRules) -> tuple[float, float]:
    """(limit_down, limit_up) of bar ``i``, based on that day's previous close."""
    return band(_prev_close_for_row(df, i), rules, date=int(df.iloc[i]["date"]))


def _pseudo_snapshot(
    df: pd.DataFrame,
    i: int,
    fund: FundConfig,
    config: Config,
    rules: MarketRules,
    nav_df: pd.DataFrame | None = None,
    client_df: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Snapshot at the close of bar ``i`` built only from rows ``<= i``."""
    window = df.iloc[: i + 1]
    row = df.iloc[i]
    _, hcol, lcol, ccol = _price_cols(df)
    close = float(row[ccol])
    date = int(row["date"])
    lo, hi = _band_for_row(df, i, rules)
    tick = tick_for(close, rules)
    nav_upto = nav_df[nav_df["date"] <= date] if nav_df is not None and not nav_df.empty else None
    client_upto = client_df[client_df["date"] <= date] if client_df is not None and not client_df.empty else None
    flow = analyze_flow(
        client_upto if client_upto is not None else pd.DataFrame(), window,
        window=config.flow.window, zscore_window=config.flow.zscore_window,
        divergence_window=config.flow.divergence_window,
        market_maker_discount=config.flow.market_maker_discount,
    )
    analysis = fund_signal(window, nav_upto, client_upto, fund, config)
    nav = None
    if nav_upto is not None and not nav_upto.empty:
        last_nav = float(nav_upto["redeem"].iloc[-1] or 0.0)
        nav = last_nav if last_nav > 0 else None
    return {
        "symbol": fund.symbol, "label": fund.label, "ins_code": fund.ins_code,
        "ts": bar_ts(date), "date": date,
        "price": close, "close": close, "prev_close": _prev_close_for_row(df, i) or None,
        "high": float(row[hcol]), "low": float(row[lcol]),
        "volume": float(row["volume"]) if "volume" in df.columns else None,
        "nav": nav, "bubble": (close / nav - 1.0) if nav else None,
        "limit_up": hi or None, "limit_down": lo or None,
        "book": {"bids": [], "asks": []},
        # A daily bar has no order book; queue flags come from the closing price.
        "trend": trend_features(window),
        "features": {
            "low_confidence": False, "thick_sell_wall": False,
            "buy_queue_at_limit_up": bool(hi and close >= hi - tick),
            "sell_queue_at_limit_down": bool(lo and close <= lo + tick),
        },
        "flow": {"available": flow.available, "label": flow.label, "verdict": flow.verdict,
                 "score": flow.score, "metrics": flow.metrics},
        "analysis": {
            "verdict": analysis.verdict, "score": analysis.score,
            "confidence": analysis.confidence,
            "data_coverage": analysis.data_coverage,
            "signal_confidence": analysis.signal_confidence,
            "reasons": analysis.reasons[:3],
        },
    }


def _resolve_funds(
    config: Config, storage: Storage, agent_cfg: AgentConfig, wanted: list[str] | None
) -> list[FundConfig]:
    """Funds with an ins_code: config value, then the symbol cache, then the funds table."""
    codes = cached_ins_codes(config, storage)
    repo = FundRepository(storage)
    candidates = list(config.funds) or repo.list_active()
    selected = wanted if wanted else (agent_cfg.funds or None)
    out: list[FundConfig] = []
    for fund in candidates:
        if selected and fund.symbol not in selected and fund.label not in selected:
            continue
        ins_code = fund.ins_code or codes.get(fund.symbol)
        if not ins_code:
            stored = repo.get(fund.symbol)
            ins_code = stored.ins_code if stored else None
        if ins_code:
            out.append(fund.model_copy(update={"ins_code": ins_code}))
    return out


def _unique_session_name(store: AgentStore, base: str) -> str:
    names = {s["name"] for s in store.list_sessions()}
    name, n = base, 2
    while name in names:
        name = f"{base} #{n}"
        n += 1
    return name


def _hold_reason(decision: Any) -> str:
    if decision.reasons:
        return str(decision.reasons[0])
    if decision.risks:
        return str(decision.risks[0])
    return "-"


def simulate(
    config: Config,
    agent_cfg: AgentConfig,
    *,
    date_from: int,
    date_to: int,
    capital_toman: float = 100_000_000,
    funds: list[str] | None = None,
    mode: str = "rule_based",
    step: int = 1,
    session_name: str | None = None,
    drop_skill_rules: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Replay ``[date_from, date_to]`` (Gregorian YYYYMMDD) through the paper agent."""
    if mode != "rule_based":
        raise ValueError("only mode='rule_based' is supported by the simulation")
    # This replay implements V6 (the trend strategy); the simple variants V0-V5 are
    # backtested by strategies/variants.py. Run the guard as V6 whatever the live mode is.
    agent_cfg = agent_cfg.model_copy(update={"strategy_mode": "V6"})
    rules = load_market_rules(config)
    step = max(1, int(step))
    funnel: Counter[str] = Counter()
    notes: list[dict[str, Any]] = []

    with AgentStore(config.app.database_path) as store, Storage(config.app.database_path) as storage:
        fund_list = _resolve_funds(config, storage, agent_cfg, funds)
        frames: dict[str, pd.DataFrame] = {}
        index: dict[str, dict[int, int]] = {}
        navs: dict[str, pd.DataFrame] = {}
        clients: dict[str, pd.DataFrame] = {}
        by_code: dict[str, FundConfig] = {}
        for fund in fund_list:
            code = str(fund.ins_code)
            df = adjusted_frame(storage, code)
            if df.empty:
                funnel["fund_no_data"] += 1
                continue
            # adjusted_frame already drops no-trade days (closures, halts).
            df = df[df["date"] <= date_to].reset_index(drop=True)
            if df.empty:
                funnel["fund_no_data"] += 1
                continue
            frames[code] = df
            index[code] = {int(d): i for i, d in enumerate(df["date"])}
            navs[code] = storage.get_nav_df(code)
            clients[code] = storage.get_client_type_df(code)
            by_code[code] = fund

        dates = sorted({d for idx in index.values() for d in idx if date_from <= d <= date_to})
        if not dates:
            return {"error": "no trading days in range", "trades": 0, "funnel": dict(funnel),
                    "resolution": RESOLUTION, "execution": EXECUTION,
                    "funds": [f.symbol for f in fund_list]}

        jfrom, jto = gregorian_int_to_jalali(dates[0]), gregorian_int_to_jalali(dates[-1])
        stamp = dt.datetime.now(TEHRAN_TZ).strftime("%H%M%S")
        name = _unique_session_name(store, session_name or f"sim {jfrom}-{jto} {stamp}")
        sid = store.ensure_session(name)
        broker = PaperBroker(store, agent_cfg, sid, rules=rules)
        capital_rial = toman_to_rial(capital_toman)
        broker.reset(capital_rial, ts=bar_ts(dates[0], OPEN_HHMM))
        sync_skill_files(store)  # the skill FILES are the source of truth for the run
        skills = get_enabled_skills(store)
        if drop_skill_rules:  # what-if diagnostics only: the stored skills are not changed
            for sk in skills:
                sk.rules = {k: v for k, v in (sk.rules or {}).items() if k not in drop_skill_rules}
            funnel["what_if:dropped_skill_rules=" + ",".join(drop_skill_rules)] += 1
        limits = effective_limits(agent_cfg, skills)  # cooldown / position caps after skills

        last_close: dict[str, float] = {}
        entry_date: dict[str, int] = {}
        last_stop_bar: dict[str, int] = {}
        max_close: dict[str, float] = {}       # highest close since entry (trailing stop)
        invested_pct: list[float] = []          # positions / equity at each close
        stop_examples: list[dict[str, Any]] = []
        prev_equity = capital_rial
        # Close basis: a close below the trailing stop sells at the next open.
        basis_close = agent_cfg.stop_basis == "close"
        pending_exit: dict[str, dict[str, Any]] = {}

        for day_no, d in enumerate(dates):
            open_ts, close_ts = bar_ts(d, OPEN_HHMM), bar_ts(d, CLOSE_HHMM)
            today = {code: index[code][d] for code in frames if d in index[code]}
            trades_today = 0

            # -- OPEN: fill orders placed at the previous close -----------------
            for code, i in today.items():
                df = frames[code]
                ocol, hcol, lcol, ccol = _price_cols(df)
                row = df.iloc[i]
                lo, hi = _band_for_row(df, i, rules)
                skipped: list[tuple[dict[str, Any], str]] = []
                fills = broker.fill_open_orders_at_open(
                    code, float(row[ocol]), lo, hi, ts=open_ts, skipped=skipped,
                    day_volume=float(row["volume"]),
                )
                for trade in fills:
                    funnel["fills"] += 1
                    funnel[f"fills:{trade['side']}"] += 1
                    trades_today += 1
                    if trade["side"] == "BUY":
                        entry_date.setdefault(code, d)
                    elif store.get_position(sid, code) is None:
                        entry_date.pop(code, None)
                        max_close.pop(code, None)
                for order, reason in skipped:
                    funnel[f"no_fill_{reason}"] += 1
                    notes.append({"date": d, "fund": by_code[code].symbol,
                                  "side": order["side"], "event": f"no_fill_{reason}"})
            expired = store.expire_day_orders(sid, ts=open_ts)
            funnel["expired"] += expired

            # -- stops ---------------------------------------------------------------
            # Close basis (default): the previous close was below the stop -> sell at this
            # open (a gap below the stop fills at the open, as before). No intraday-touch
            # exits. Touch basis: a low at/below the stop fills at min(stop, open).
            # Either way no fill while locked at limit-down all day (retried next bar).
            for code, i in today.items():
                df = frames[code]
                ocol, hcol, lcol, ccol = _price_cols(df)
                row = df.iloc[i]
                lo, hi = _band_for_row(df, i, rules)
                pos = store.get_position(sid, code)
                stop_before = float(pos["stop_price"]) if pos and pos.get("stop_price") else None
                o = float(row[ocol])
                if basis_close:
                    trigger = pending_exit.get(code)
                    if trigger is None:
                        continue
                    if pos is None:
                        pending_exit.pop(code, None)
                        continue
                    gap = stop_before is not None and o < stop_before
                    stop_trades = broker.check_stops_bar(
                        code, float(row[lcol]), ts=open_ts, allow=True, open_price=o,
                        high=float(row[hcol]), lo=lo, hi=hi, at_open=True,
                    )
                    kind = (f"close {trigger['close']:,.0f} < stop on {gregorian_int_to_jalali(trigger['date'])}"
                            f" -> sold at next open" + (" (opened below the stop)" if gap else ""))
                else:
                    allow = code in entry_date and entry_date[code] < d
                    gap = stop_before is not None and o <= stop_before
                    stop_trades = broker.check_stops_bar(
                        code, float(row[lcol]), ts=bar_ts(d, OPEN_HHMM if gap else "12:00"), allow=allow,
                        open_price=o, high=float(row[hcol]), lo=lo, hi=hi,
                    )
                    kind = "gap: filled at open" if gap else "filled at stop"
                if stop_trades:
                    funnel["stops"] += 1
                    if basis_close:
                        funnel["stops:close_below_stop_sold_at_open"] += 1
                    else:
                        funnel["stops:gap_at_open" if gap else "stops:at_stop"] += 1
                    trades_today += 1
                    last_stop_bar[code] = i
                    entry_date.pop(code, None)
                    max_close.pop(code, None)
                    pending_exit.pop(code, None)
                    stop_examples.append({"date": d, "fund": by_code[code].symbol, "stop": stop_before,
                                          "open": o, "low": float(row[lcol]),
                                          "fill": float(stop_trades[0]["price"]), "kind": kind})
                elif broker.last_stop_reason == "stop_locked":
                    funnel["stop_locked"] += 1
                    notes.append({"date": d, "fund": by_code[code].symbol, "event": "stop_locked"})
                    stop_examples.append({"date": d, "fund": by_code[code].symbol, "stop": stop_before,
                                          "open": o, "low": float(row[lcol]), "fill": None,
                                          "kind": "locked at limit-down: no fill, retry next day"})

            # -- CLOSE: trailing stops, then decide and place next-day orders --------
            snaps: dict[str, dict[str, Any]] = {}
            for code, i in today.items():
                df = frames[code]
                last_close[code] = float(df.iloc[i][_price_cols(df)[3]])
                if i >= WARMUP_BARS:
                    snaps[code] = _pseudo_snapshot(df, i, by_code[code], config, rules,
                                                   navs.get(code), clients.get(code))
                pos = store.get_position(sid, code)
                if (basis_close and pos and float(pos.get("quantity") or 0) > 0 and pos.get("stop_price")
                        and last_close[code] < float(pos["stop_price"])):
                    if code not in pending_exit:
                        funnel["close_below_stop"] += 1
                    pending_exit.setdefault(code, {"date": d, "close": last_close[code]})
                    continue
                if pos and float(pos.get("quantity") or 0) > 0:
                    # Trailing stop: max(entry, highest close since entry) - k x ATR, never lowered.
                    max_close[code] = max(max_close.get(code, 0.0), last_close[code])
                    atr = (snaps.get(code) or {}).get("trend", {}).get("atr")
                    new_stop = trailing_stop(float(pos["avg_cost"]), max_close[code], atr,
                                             float(pos["stop_price"]) if pos.get("stop_price") else None,
                                             agent_cfg.trailing_atr_mult)
                    if new_stop and (not pos.get("stop_price") or new_stop > float(pos["stop_price"])):
                        store.save_position(sid, code, pos["symbol"], ts=close_ts,
                                            stop_price=round_to_tick(new_stop, rules, "SELL"))
                        funnel["trailing_stop_raised"] += 1
            positions_value = sum(
                float(p["quantity"]) * last_close.get(p["ins_code"], float(p["avg_cost"]))
                for p in broker.positions()
            )
            equity = broker.cash() + positions_value
            daily_loss_hit = prev_equity > 0 and (equity / prev_equity - 1.0) * 100.0 <= -agent_cfg.daily_loss_limit_pct
            decide_today = day_no % step == 0
            # Equal weight across the funds in a trend regime today, up to the total cap.
            eligible = [c for c, sn in snaps.items() if (sn.get("trend") or {}).get("trend_ok")]
            per_fund_cap = min(agent_cfg.max_order_value_pct, limits["max_position_pct"])
            target_pct = min(per_fund_cap, agent_cfg.max_total_exposure_pct / max(1, len(eligible)))
            invested_pct.append(positions_value / equity * 100 if equity > 0 else 0.0)
            next_day = dates[day_no + 1] if day_no + 1 < len(dates) else d

            for code, i in today.items():
                funnel["bars"] += 1
                if i < WARMUP_BARS:
                    funnel["warmup"] += 1
                    continue
                if not decide_today:
                    funnel["skipped_by_step"] += 1
                    continue
                if code in pending_exit:
                    funnel["pending_stop_exit"] += 1
                    continue
                snap = snaps[code]
                position = store.get_position(sid, code)
                wallet = {"cash": broker.buying_power(), "equity": equity,
                          "positions_value": positions_value, "target_weight_pct": target_pct}
                decision = rule_based_decision(snap, position, wallet, agent_cfg, rules)
                if decision.action == "HOLD":
                    funnel[f"decision:HOLD:{_hold_reason(decision)}"] += 1
                    continue
                funnel[f"decision:{decision.action}"] += 1
                # Cooldown after a stop on day s, in TRADING DAYS: no BUY decided on s .. s+N-1,
                # so the earliest re-entry fills on s+N+1 (same as the live agent).
                cooldown = code in last_stop_bar and i - last_stop_bar[code] < limits["cooldown_cycles"]
                guard = apply_guard(
                    decision, snap, position, wallet, agent_cfg, skills,
                    GuardContext(market_open=True, now_hhmm=(12, 30), trades_today=trades_today,
                                 daily_loss_hit=daily_loss_hit, stop_cooldown=cooldown),
                )
                if guard.vetoed:
                    funnel[f"veto:{guard.reasons[-1] if guard.reasons else '-'}"] += 1
                    continue
                final = guard.decision
                qty = float(final.quantity or 0)
                side = "BUY" if final.action == "BUY" else "SELL"
                if side == "SELL":
                    qty = min(qty, broker.sellable_qty(code))
                if qty <= 0:
                    funnel["veto:zero_quantity"] += 1
                    continue
                # Next session's band: today's close x (1 +- the band % in force that day).
                next_lo, next_hi = band(last_close[code], rules, date=next_day)
                limit = next_hi if side == "BUY" else next_lo
                broker.place_next_day_order(
                    snap, side, qty, limit,
                    stop_price=final.stop_price if side == "BUY" else None,
                    ts=close_ts, reason=f"sim {final.action}",
                )
                funnel["orders_placed"] += 1
                funnel[f"orders_placed:{side}"] += 1

            held = {p["ins_code"]: last_close.get(p["ins_code"], float(p["avg_cost"]))
                    for p in broker.positions()}
            prev_equity = broker.mark(held, ts=close_ts)

        # Orders placed at the last close have no next open inside the range.
        funnel["expired"] += store.cancel_open_orders(sid, ts=bar_ts(dates[-1], CLOSE_HHMM))

        metrics = compute_metrics(store, sid, prices=dict(last_close))
        trade_list = [
            {"ts": t["created_at"], "symbol": t["symbol"], "side": t["side"],
             "quantity": float(t["quantity"]), "price": float(t["price"]),
             "fee": float(t["fee"]), "realized_pnl": float(t["realized_pnl"]),
             "reason": t["reason"]}
            for t in store.epoch_trades(sid)
        ]
        equity_curve = [
            {"ts": r["ts"], "cash": float(r["cash"]), "positions_value": float(r["positions_value"]),
             "equity": float(r["equity"])}
            for r in store.epoch_equity(sid)
        ]
        open_positions = [dict(p) for p in broker.positions()]

    bh = _buy_and_hold(frames, index, by_code, dates, rules)
    bh_row = _rule_portfolio(frames, index, by_code, dates, rules, capital_rial, "bh")
    bh["equal_weight_pct"] = bh_row["return_pct"]
    baseline = _rule_portfolio(frames, index, by_code, dates, rules, capital_rial, "trend")
    avg_inv = sum(invested_pct) / len(invested_pct) if invested_pct else 0.0
    comparison = {
        "strategy": _strategy_row(trade_list, open_positions, last_close, capital_rial,
                                  equity_curve[-1]["equity"] if equity_curve else capital_rial,
                                  metrics["max_drawdown_pct"], avg_inv, rules),
        "buy_and_hold": bh_row,
        "trend_baseline": baseline,
    }
    closing = [t for t in trade_list if t["side"] != "BUY"]
    wins = [t["realized_pnl"] for t in closing if t["realized_pnl"] > 0]
    losses = [t["realized_pnl"] for t in closing if t["realized_pnl"] < 0]
    return {
        **metrics,
        "avg_invested_pct": sum(invested_pct) / len(invested_pct) if invested_pct else 0.0,
        "avg_win_toman": (sum(wins) / len(wins) / 10) if wins else 0.0,
        "avg_loss_toman": (sum(losses) / len(losses) / 10) if losses else 0.0,
        "closed_trades": len(closing),
        "trend_baseline": baseline,
        "comparison": comparison,
        "stop_examples": stop_examples[:20],
        "target_rules": {
            "entry": "close > EMA50 and ADX > 25 and close > EMA20",
            "exit": "close < EMA20 two days in a row, close < EMA50, or trailing stop",
            "trailing_stop": f"max(entry, highest close) - {agent_cfg.trailing_atr_mult:g} x ATR14, "
                             + ("close basis: close < stop -> sell at next open" if basis_close
                                else "touch basis: low <= stop"),
            "entry_gate": agent_cfg.entry_mode,
            "sizing": f"equal weight, <= {limits['max_position_pct']:g}% per fund, "
                      f"<= {agent_cfg.max_total_exposure_pct:g}% total",
            "cooldown_trading_days": limits["cooldown_cycles"],
        },
        "session": name,
        "session_id": sid,
        "date_from": dates[0], "date_to": dates[-1],
        "date_from_jalali": jfrom, "date_to_jalali": jto,
        "trading_days": len(dates),
        "funds": [by_code[c].symbol for c in frames],
        "capital_rial": capital_rial,
        "mode": mode, "step": step,
        "fees": metrics["fees_rial"],
        "max_drawdown": metrics["max_drawdown_pct"],
        "win_rate": metrics["win_rate_pct"],
        "buy_and_hold": bh,
        "trade_list": trade_list,
        "equity_curve": equity_curve,
        "funnel": dict(sorted(funnel.items())),
        "notes": notes[:200],
        "resolution": RESOLUTION,
        "execution": EXECUTION,
    }


def _buy_and_hold(
    frames: dict[str, pd.DataFrame], index: dict[str, dict[int, int]],
    by_code: dict[str, FundConfig], dates: list[int], rules: MarketRules,
) -> dict[str, Any]:
    """Buy at the first open in range, sell at the last close; one fee each way."""
    per_fund: dict[str, float] = {}
    first, last = dates[0], dates[-1]
    for code, df in frames.items():
        in_range = [d for d in index[code] if first <= d <= last]
        if not in_range:
            continue
        ocol, _, _, ccol = _price_cols(df)
        entry = float(df.iloc[index[code][min(in_range)]][ocol])
        exit_ = float(df.iloc[index[code][max(in_range)]][ccol])
        if entry <= 0:
            continue
        net = exit_ * (1 - rules.fee_sell - rules.sell_tax) / (entry * (1 + rules.fee_buy)) - 1.0
        per_fund[by_code[code].symbol] = net * 100.0
    equal = sum(per_fund.values()) / len(per_fund) if per_fund else 0.0
    return {"per_fund_pct": per_fund, "equal_weight_pct": equal}


def simulate_daily(
    config: Config,
    agent_cfg: AgentConfig,
    *,
    session_name: str | None = None,
    max_bars: int = 120,
    step: int = 1,
    capital_toman: float = 100_000_000,
) -> dict[str, Any]:
    """Backward-compatible wrapper: simulate the last ``max_bars`` trading days."""
    with Storage(config.app.database_path) as storage:
        fund_list = _resolve_funds(config, storage, agent_cfg, None)
        all_dates: set[int] = set()
        for fund in fund_list:
            df = storage.get_prices_df(str(fund.ins_code))
            if not df.empty:
                all_dates.update(int(d) for d in df.loc[df["volume"].fillna(0) > 0, "date"])
    if not all_dates:
        return {"error": "no price data", "trades": 0, "funnel": {},
                "resolution": RESOLUTION, "execution": EXECUTION}
    ordered = sorted(all_dates)
    window = ordered[-max(1, int(max_bars)):]
    return simulate(
        config, agent_cfg, date_from=window[0], date_to=window[-1],
        capital_toman=capital_toman, step=step, session_name=session_name,
    )


def _trend_baseline(
    frames: dict[str, pd.DataFrame], index: dict[str, dict[int, int]],
    by_code: dict[str, FundConfig], dates: list[int], rules: MarketRules,
    capital: float = 1.0,
) -> dict[str, Any]:
    """Hold each fund while close > EMA50 (signal at close t, trade at open t+1), equal weight."""
    return _rule_portfolio(frames, index, by_code, dates, rules, capital, "trend")


def _rule_portfolio(
    frames: dict[str, pd.DataFrame], index: dict[str, dict[int, int]],
    by_code: dict[str, FundConfig], dates: list[int], rules: MarketRules,
    capital: float, kind: str,
) -> dict[str, Any]:
    """Comparison portfolio with the same costs as the strategy.

    ``kind="bh"``: buy every fund at the first open in range and hold.
    ``kind="trend"``: hold a fund while its previous close > EMA50 (enter / exit at
    the open, like the strategy's next-open fills).
    Each fund gets capital / n at the start (no rebalancing). Buy fee on entry, sell
    fee + tax on exit; positions still open at the end are valued at the last close
    net of the sell fee (that fee is included in ``fees`` and in the profit factor).
    """
    first, last = dates[0], dates[-1]
    fee_b, fee_s = rules.fee_buy, rules.fee_sell + rules.sell_tax
    codes = [c for c in frames if len([d for d in index[c] if first <= d <= last]) >= 1]
    if not codes:
        return {"equal_weight_pct": 0.0, "max_drawdown_pct": 0.0, "per_fund_pct": {}, "return_pct": 0.0,
                "avg_invested_pct": 0.0, "trades": 0, "profit_factor": None, "fees_rial": 0.0}
    sleeve0 = capital / len(codes)
    cash_by: dict[str, pd.Series] = {}
    pos_by: dict[str, pd.Series] = {}
    per_fund: dict[str, float] = {}
    round_trips: list[float] = []
    fees = 0.0
    fills = 0
    for code in codes:
        df = frames[code]
        ocol, _, _, ccol = _price_cols(df)
        ema50 = df[ccol].ewm(span=50, adjust=False, min_periods=50).mean()
        rows = [i for d, i in sorted(index[code].items()) if first <= d <= last]
        cash, qty, cost = sleeve0, 0.0, 0.0
        cash_v, pos_v, days = [], [], []
        for k, i in enumerate(rows):
            o, c = float(df.iloc[i][ocol]), float(df.iloc[i][ccol])
            if kind == "bh":
                want = True
            else:
                j = rows[k - 1] if k > 0 else i - 1   # the previous close (before the range on day 1)
                want = j >= 0 and pd.notna(ema50.iloc[j]) and float(df.iloc[j][ccol]) > float(ema50.iloc[j])
            if want and qty == 0 and o > 0 and cash > 0:
                qty = cash / (o * (1 + fee_b))
                fee = qty * o * fee_b
                fees += fee
                cost, cash = cash, 0.0
                fills += 1
            elif not want and qty > 0:
                proceeds = qty * o
                fee = proceeds * fee_s
                fees += fee
                cash = proceeds - fee
                round_trips.append(cash - cost)
                qty, cost = 0.0, 0.0
                fills += 1
            cash_v.append(cash)
            pos_v.append(qty * c)
            days.append(int(df.iloc[i]["date"]))
        if qty > 0:                                    # value at the last close, net of the exit fee
            fee = pos_v[-1] * fee_s
            fees += fee
            round_trips.append(pos_v[-1] - fee - cost)
            pos_v[-1] -= fee
        per_fund[by_code[code].symbol] = ((cash_v[-1] + pos_v[-1]) / sleeve0 - 1) * 100
        cash_by[code] = pd.Series(cash_v, index=days)
        pos_by[code] = pd.Series(pos_v, index=days)
    all_days = sorted(set(d for d in dates))
    cash_df = pd.concat(cash_by, axis=1).reindex(all_days).ffill()
    pos_df = pd.concat(pos_by, axis=1).reindex(all_days).ffill()
    for code in codes:                                 # before a fund's first bar: its sleeve is cash
        cash_df[code] = cash_df[code].fillna(sleeve0)
        pos_df[code] = pos_df[code].fillna(0.0)
    equity = cash_df.sum(axis=1) + pos_df.sum(axis=1)
    invested = (pos_df.sum(axis=1) / equity * 100).mean()
    dd = float((equity / equity.cummax() - 1).min() * 100)
    gains = sum(x for x in round_trips if x > 0)
    losses = -sum(x for x in round_trips if x < 0)
    ret = (float(equity.iloc[-1]) / capital - 1) * 100
    return {"equal_weight_pct": ret, "return_pct": ret, "max_drawdown_pct": dd,
            "avg_invested_pct": float(invested), "trades": fills,
            "profit_factor": (gains / losses) if losses > 0 else None,
            "round_trips": len(round_trips), "fees_rial": fees, "per_fund_pct": per_fund}


def _strategy_row(
    trade_list: list[dict[str, Any]], open_positions: list[dict[str, Any]],
    last_close: dict[str, float], capital: float, final_equity: float,
    max_dd: float, avg_invested: float, rules: MarketRules,
) -> dict[str, Any]:
    """The strategy on the comparison convention: round trips net of BOTH fees; open
    positions valued at the last close net of the sell fee."""
    fee_s = rules.fee_sell + rules.sell_tax
    book: dict[str, list[float]] = {}                  # symbol -> [qty, cost incl. buy fees, proceeds]
    round_trips: list[float] = []
    fees = 0.0
    for t in trade_list:
        q, px, fee = float(t["quantity"]), float(t["price"]), float(t["fee"])
        fees += fee
        b = book.setdefault(t["symbol"], [0.0, 0.0, 0.0])
        if t["side"] == "BUY":
            b[0] += q
            b[1] += q * px + fee
        else:
            b[2] += q * px - fee
            b[0] -= q
            if b[0] <= 1e-9:
                round_trips.append(b[2] - b[1])
                book[t["symbol"]] = [0.0, 0.0, 0.0]
    exit_fees = 0.0
    for p in open_positions:
        b = book.get(p["symbol"])
        px = last_close.get(p["ins_code"], float(p["avg_cost"]))
        value = float(p["quantity"]) * px
        exit_fees += value * fee_s
        if b:
            round_trips.append(b[2] + value * (1 - fee_s) - b[1])
    gains = sum(x for x in round_trips if x > 0)
    losses = -sum(x for x in round_trips if x < 0)
    return {"return_pct": ((final_equity - exit_fees) / capital - 1) * 100, "max_drawdown_pct": max_dd,
            "avg_invested_pct": avg_invested, "trades": len(trade_list),
            "profit_factor": (gains / losses) if losses > 0 else None,
            "round_trips": len(round_trips), "fees_rial": fees + exit_fees}
