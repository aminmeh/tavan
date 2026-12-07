"""One agent cycle: snapshots -> orders/stops -> decisions -> guard -> broker."""
from __future__ import annotations

import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo

from fund_monitor.agent.broker import PaperBroker
from fund_monitor.agent.calendar import market_state
from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.decision import Decision, decide_with_llm, rule_based_decision
from fund_monitor.agent.guards import GuardContext, apply_guard, effective_limits
from fund_monitor.agent.llm import LLMClient
from fund_monitor.agent.market import build_snapshot
from fund_monitor.agent.skills import (
    build_skills_prompt,
    get_enabled_skills,
    market_rules_prompt,
    skills_hash,
)
from fund_monitor.agent.store import AgentStore
from fund_monitor.alerts.base import dispatch
from fund_monitor.alerts.factory import build_notifiers
from fund_monitor.calendar_utils import holidays, is_stale
from fund_monitor.config import Config
from fund_monitor.data.provider import MarketDataProvider
from fund_monitor.data.storage import Storage
from fund_monitor.data.symbols import cached_ins_codes
from fund_monitor.logging_setup import get_logger
from fund_monitor.strategies.live import (
    APPLIED_KEY,
    live_targets,
    peer_bubble_warnings,
    variant_decisions,
)

logger = get_logger(__name__)
TEHRAN = ZoneInfo("Asia/Tehran")


def _trades_today(store: AgentStore, session_id: int, now: dt.datetime) -> int:
    prefix = now.date().isoformat()
    return sum(1 for t in store.list_trades(session_id) if str(t["created_at"]).startswith(prefix))


def _daily_loss_hit(store: AgentStore, session_id: int, now: dt.datetime, limit_pct: float) -> bool:
    prefix = now.date().isoformat()
    today = [r for r in store.list_equity(session_id) if str(r["ts"]).startswith(prefix)]
    if len(today) < 2:
        return False
    start = float(today[0]["equity"])
    current = float(today[-1]["equity"])
    if start <= 0:
        return False
    return (current / start - 1.0) * 100.0 <= -abs(limit_pct)


def trading_days_since(day: int, today: int, holidays: set[int] | None = None) -> int:
    """Trading days after ``day`` up to and including ``today`` (Sat-Wed, minus holidays)."""
    from fund_monitor.dates import gregorian_int_to_date, is_trading_weekday

    holidays = holidays or set()
    start, end = gregorian_int_to_date(int(day)), gregorian_int_to_date(int(today))
    n, cur = 0, start + dt.timedelta(days=1)
    while cur <= end:
        g = cur.year * 10000 + cur.month * 100 + cur.day
        if is_trading_weekday(g) and g not in holidays:
            n += 1
        cur += dt.timedelta(days=1)
    return n


def _stop_cooldown(store: AgentStore, session_id: int, ins_code: str, cfg: AgentConfig, now: dt.datetime,
                   cycles: int | None = None, holidays: set[int] | None = None) -> bool:
    """No new BUY in a fund during the N trading days after its stop day.

    Same rule as the simulation: a stop on day s blocks buys on s .. s+N; the earliest
    re-entry is on day s+N+1 (N = ``cooldown_cycles``, skills can lengthen it).
    """
    from fund_monitor.agent.calendar import TEHRAN

    last = store.last_stop(session_id, ins_code)
    if not last:
        return False
    try:
        last_dt = dt.datetime.fromisoformat(last["ts"])
    except ValueError:
        return False
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=dt.UTC)
    n = cycles if cycles is not None else cfg.stop_cooldown_cycles
    d0 = last_dt.astimezone(TEHRAN).date()
    d1 = (now if now.tzinfo else now.replace(tzinfo=dt.UTC)).astimezone(TEHRAN).date()
    as_int = lambda d: d.year * 10000 + d.month * 100 + d.day  # noqa: E731
    return trading_days_since(as_int(d0), as_int(d1), holidays) <= n


def _close_basis_exits(
    broker: PaperBroker, store: AgentStore, session_id: int,
    snapshots: dict[str, dict[str, Any]], now: dt.datetime,
) -> list[dict[str, Any]]:
    """Close-basis trailing stop: the last stored daily close < stop -> sell now (the open).

    Runs in session; the daily close is the previous session's (today's bar is stored
    after the close). An intraday touch of the stop does not exit.
    """
    from fund_monitor.agent.calendar import TEHRAN

    today = now.astimezone(TEHRAN).date()
    today_int = today.year * 10000 + today.month * 100 + today.day
    out: list[dict[str, Any]] = []
    open_sells = {o["ins_code"] for o in store.list_open_orders(session_id) if o["side"] == "SELL"}
    for pos in store.list_positions(session_id):
        code = pos["ins_code"]
        snap = snapshots.get(code) or {}
        trend = snap.get("trend") or {}
        close, day = trend.get("close"), trend.get("date")
        stop = pos.get("stop_price")
        if not stop or close is None or not day or code in open_sells:
            continue
        if int(day) >= today_int or float(close) >= float(stop):
            continue
        res = broker.submit(snap, "SELL", "MARKET", float(pos["quantity"]), None,
                            reason=f"trailing stop on close: {float(close):,.0f} < {float(stop):,.0f}")
        if res["trades"]:
            store.add_stop(session_id, code, float(close))
        out.extend(res["trades"])
    return out


def _selected_funds(config: Config, agent_cfg: AgentConfig) -> list[Any]:
    if not agent_cfg.funds:
        return list(config.funds)
    wanted = set(agent_cfg.funds)
    return [f for f in config.funds if f.symbol in wanted or f.label in wanted]


def run_cycle(
    agent_store: AgentStore,
    config: Config,
    agent_cfg: AgentConfig,
    provider: MarketDataProvider,
    llm: LLMClient | None = None,
    *,
    now: dt.datetime | None = None,
    dry_run: bool = False,
    session_id: int | None = None,
) -> dict[str, Any]:
    now = now or dt.datetime.now(dt.UTC)
    session_id = session_id or agent_store.default_session_id
    broker = PaperBroker(agent_store, agent_cfg, session_id)
    broker.ensure_initial_capital()

    holiday_set = holidays(config)
    state = market_state(agent_cfg, holiday_set, now)
    if state != "open" and not dry_run:
        return {"skipped": f"market_{state}", "trades": [], "decisions": []}

    skills = get_enabled_skills(agent_store)
    # The user's (web-edited) market rules lead the prompt; they cannot be disabled.
    skills_prompt = market_rules_prompt(agent_store) + "\n\n" + build_skills_prompt(skills)
    shash = skills_hash(skills)
    skills_used = [s.name for s in skills]

    notifiers = build_notifiers(config)
    executed: list[dict[str, Any]] = []
    decisions_out: list[dict[str, Any]] = []

    with Storage(config.app.database_path) as storage:
        resolutions = cached_ins_codes(config, storage)
        funds = _selected_funds(config, agent_cfg)
        snapshots: dict[str, dict[str, Any]] = {}
        for fund in funds:
            ins_code = fund.ins_code or resolutions.get(fund.symbol)
            if not ins_code:
                continue
            fund = fund.model_copy(update={"ins_code": ins_code})
            snap = build_snapshot(provider, storage, fund, config, agent_cfg, now=now)
            snapshots[ins_code] = snap
            agent_store.add_snapshot(
                ins_code,
                price=snap.get("price"),
                close=snap.get("close"),
                high=snap.get("high"),
                low=snap.get("low"),
                volume=snap.get("volume"),
                value=snap.get("value"),
                nav=snap.get("nav"),
                bubble=snap.get("bubble"),
                book_json=_json(snap.get("book")),
                features_json=_json(snap.get("features")),
                flow_json=_json(snap.get("flow")),
            )

        prices = {code: (s.get("price") or s.get("close") or 0.0) for code, s in snapshots.items()}
        # V0-V5: the simple variants exit only on their signal (no stops), as backtested.
        variant_mode = agent_cfg.strategy_mode != "V6"
        # Housekeeping: fill due open orders and trigger stops first.
        if not dry_run:
            executed.extend(broker.process_open_orders(snapshots))
            if not variant_mode and agent_cfg.stop_basis == "close":
                executed.extend(_close_basis_exits(broker, agent_store, session_id, snapshots, now))
            elif not variant_mode:
                executed.extend(broker.check_stops(snapshots))

        # Trailing stops: max(entry, highest close since entry) - k x ATR, never lowered.
        if not dry_run and not variant_mode:
            _raise_trailing_stops(agent_store, storage, session_id, snapshots, agent_cfg)
        limits = effective_limits(agent_cfg, skills)
        eligible = [c for c, sn in snapshots.items() if (sn.get("trend") or {}).get("trend_ok")]
        per_fund_cap = min(agent_cfg.max_order_value_pct, limits["max_position_pct"])
        wallet = {
            "cash": broker.cash(),
            "equity": broker.equity(prices),
            "positions_value": broker.positions_value(prices),
            # Equal weight across the funds in a trend regime, up to the total exposure cap.
            "target_weight_pct": min(per_fund_cap, agent_cfg.max_total_exposure_pct / max(1, len(eligible))),
        }
        peer_warnings = peer_bubble_warnings(snapshots)   # live only, «بدون بک‌تست»
        variant_targets: dict[str, Any] = {}
        variant_plan: dict[str, Any] = {}
        if variant_mode:
            variant_targets = live_targets(config, storage, agent_cfg)
            if not variant_targets.get("error"):
                positions_now = {p["ins_code"]: p for p in agent_store.list_positions(session_id)}
                variant_plan = variant_decisions(
                    variant_targets, positions_now, snapshots, wallet["equity"], agent_cfg,
                    agent_store.get_settings().get(APPLIED_KEY),
                )
        trades_today = _trades_today(agent_store, session_id, now)
        daily_loss = _daily_loss_hit(agent_store, session_id, now, agent_cfg.daily_loss_limit_pct)

        for ins_code, snap in snapshots.items():
            fund = next((f for f in funds if (f.ins_code or resolutions.get(f.symbol)) == ins_code), None)
            if fund is None:
                continue
            stale = is_stale(storage, ins_code, config, now)
            position = agent_store.get_position(session_id, ins_code)
            recent = agent_store.list_decisions(session_id, limit=5)
            raw = ""
            if variant_mode:
                decision = variant_plan.get(ins_code) or Decision(
                    fund=fund.symbol, action="HOLD",
                    reasons=[f"{agent_cfg.strategy_mode}: سیگنال در دسترس نیست "
                             f"({variant_targets.get('error') or 'بدون داده'})؛ بدون معامله"])
            elif agent_cfg.mode == "llm" and llm is not None:
                decision, raw = decide_with_llm(
                    llm, snap, position, wallet, recent, skills_prompt, fund.symbol
                )
            else:
                decision = rule_based_decision(snap, position, wallet, agent_cfg)

            if ins_code in peer_warnings:
                decision.risks.append(peer_warnings[ins_code])
            ctx = GuardContext(
                market_open=True,
                stale=stale,
                daily_loss_hit=daily_loss,
                stop_cooldown=_stop_cooldown(agent_store, session_id, ins_code, agent_cfg, now,
                                             cycles=limits["cooldown_cycles"], holidays=holiday_set),
                trades_today=trades_today,
                now_hhmm=(now.hour, now.minute),
            )
            guard = apply_guard(decision, snap, position, wallet, agent_cfg, skills, ctx)
            final = guard.decision
            executed_now = 0
            if not dry_run and not guard.vetoed and final.action != "HOLD" and final.quantity:
                side = "BUY" if final.action == "BUY" else "SELL"
                trades = broker.submit(
                    snap, side, final.order_type, float(final.quantity),
                    final.limit_price, stop_price=final.stop_price,
                    reason=f"agent {final.action}",
                )["trades"]
                executed.extend(trades)
                executed_now = len(trades)
                trades_today += executed_now
                if trades:
                    dispatch(
                        notifiers,
                        f"🤖 {fund.label}: {final.action} {int(final.quantity)} @ "
                        f"{final.limit_price or snap.get('price')} (paper)",
                    )

            agent_store.add_decision(
                session_id,
                ins_code=ins_code,
                dry_run=int(dry_run),
                # What the decision was based on (same score as the detail page for that as_of).
                score=(snap.get("analysis") or {}).get("score"),
                score_as_of=(snap.get("trend") or {}).get("date"),
                ref_price=snap.get("price"),
                price_basis=snap.get("price_basis") or "last",
                action=final.action,
                quantity=final.quantity,
                order_type=final.order_type,
                limit_price=final.limit_price,
                stop_price=final.stop_price,
                confidence=final.confidence,
                horizon=final.horizon,
                reasons_json=_json(final.reasons),
                risks_json=_json(final.risks),
                raw_response=raw,
                prompt_hash=shash,
                skills_used_json=_json(skills_used),
                skills_hash=shash,
                veto_reason="; ".join(guard.reasons) if guard.vetoed else None,
                executed=executed_now,
            )
            decisions_out.append(
                {
                    "symbol": fund.symbol,
                    "action": final.action,
                    "quantity": final.quantity,
                    "confidence": final.confidence,
                    "vetoed": guard.vetoed,
                    "veto_reasons": guard.reasons,
                    "skills_applied": guard.skills_applied,
                    "skills_vetoed": guard.skills_vetoed,
                    "executed": executed_now,
                }
            )

        if not dry_run and variant_mode and variant_targets.get("switch") and not variant_targets.get("error"):
            agent_store.set_settings({APPLIED_KEY: variant_targets["as_of"]})   # rebalance once per signal day
        if not dry_run:
            broker.mark(prices)

    return {"skipped": None, "trades": executed, "decisions": decisions_out}


def _json(value: Any) -> str | None:
    import json

    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _raise_trailing_stops(
    agent_store: AgentStore, storage: Storage, session_id: int,
    snapshots: dict[str, dict[str, Any]], cfg: AgentConfig,
) -> None:
    """Daily trailing stop for every open position, from the stored daily closes."""
    from fund_monitor.agent.trend import trailing_stop
    from fund_monitor.market_rules import MarketRules, round_to_tick
    from fund_monitor.service import adjusted_frame

    for pos in agent_store.list_positions(session_id):
        code = pos["ins_code"]
        atr = ((snapshots.get(code) or {}).get("trend") or {}).get("atr")
        if not atr:
            continue
        df = adjusted_frame(storage, code)
        opened = str(pos.get("opened_at") or "")[:10].replace("-", "")
        since = df[df["date"] >= int(opened)] if opened.isdigit() else df
        if since.empty:
            continue
        highest = float(since["adj_close"].max())
        current = float(pos["stop_price"]) if pos.get("stop_price") else None
        new = trailing_stop(float(pos["avg_cost"]), highest, float(atr), current, cfg.trailing_atr_mult)
        if new and (current is None or new > current):
            agent_store.save_position(session_id, code, pos["symbol"],
                                      stop_price=round_to_tick(new, MarketRules(), "SELL"))

