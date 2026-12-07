"""Deterministic risk guard. The LLM only proposes; this code decides.

Skill rules can only make the guard stricter than the global config. Exits
(SELL/REDUCE) are never blocked for confidence/trade-count reasons; only a
missing position or an invalid price vetoes them.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.decision import Decision
from fund_monitor.agent.skills import Skill
from fund_monitor.logging_setup import get_logger
from fund_monitor.market_rules import MarketRules, round_to_tick

logger = get_logger(__name__)

_KNOWN_TOKENS = {
    "stale_data", "market_closed", "limit_locked", "thick_sell_wall",
    "buy_queue_at_limit_up", "sell_queue_at_limit_down", "low_confidence",
    "daily_loss_hit", "stop_cooldown",
    "bubble_above_5pct",  # raw bubble (price / NAV - 1) above cfg.bubble_buy_max_pct (default 5 %)
    "no_trend",           # close <= EMA50 or ADX < 20 (agent/trend.py)
}


@dataclass
class GuardContext:
    market_open: bool = True
    stale: bool = False
    daily_loss_hit: bool = False
    stop_cooldown: bool = False
    trades_today: int = 0
    now_hhmm: tuple[int, int] | None = None


@dataclass
class GuardResult:
    decision: Decision
    vetoed: bool = False
    reasons: list[str] = field(default_factory=list)
    skills_applied: list[str] = field(default_factory=list)
    skills_vetoed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _hhmm(value: str) -> tuple[int, int]:
    h, m = value.split(":")
    return int(h), int(m)


def _snapshot_signal_conf(snapshot: dict) -> tuple[float, float]:
    analysis = snapshot.get("analysis") or {}
    signal_conf = float(analysis.get("signal_confidence") or 0.0)
    coverage = float(analysis.get("data_coverage") or analysis.get("confidence") or 0.0)
    if coverage > 1.0:
        coverage = coverage / 100.0
    return signal_conf, coverage


def _trend_entry_veto(snapshot: dict) -> str | None:
    """Trend entry conditions: close > EMA50, ADX > 25 (``trend_ok``) and close > EMA20.

    Bubble (> cfg.bubble_buy_max_pct) and limit-locked are checked further down.
    """
    trend = snapshot.get("trend") or {}
    if not trend:
        return "داده روند موجود نیست"
    if not trend.get("trend_ok"):
        return "رژیم روند نیست (قیمت بالای EMA50 و ADX بالای ۲۵ لازم است)"
    close, ema20 = trend.get("close"), trend.get("ema20")
    if close is None or ema20 is None or float(close) <= float(ema20):
        return "قیمت زیر EMA20 است"
    return None


def effective_limits(cfg: AgentConfig, skills: list[Skill]) -> dict:
    limits = {
        "max_position_pct": cfg.max_position_pct,
        "max_order_value_pct": cfg.max_order_value_pct,
        "min_confidence": cfg.min_confidence,
        "min_data_coverage": cfg.min_data_coverage,
        "max_trades_per_day": cfg.max_trades_per_day,
        "max_daily_loss_pct": cfg.daily_loss_limit_pct,
        # Bars/cycles without a new BUY after a stop; skills can only lengthen it.
        "cooldown_cycles": cfg.stop_cooldown_cycles,
        "require_stop": False,
        "forbid_buy_when": set(),
        "forbid_sell_when": set(),
        "trading_windows": [],
    }
    applied: list[str] = []
    warnings: list[str] = []
    for skill in skills:
        rules = skill.rules or {}
        used = False
        for key in ("max_position_pct", "max_order_value_pct"):
            if key in rules:
                limits[key] = min(limits[key], float(rules[key]))
                used = True
        for key in ("min_confidence", "min_data_coverage"):
            if key in rules:
                limits[key] = max(limits[key], float(rules[key]))
                used = True
        for key in ("max_trades_per_day", "cooldown_cycles"):
            if key in rules:
                if key == "max_trades_per_day":
                    limits["max_trades_per_day"] = min(limits["max_trades_per_day"], int(rules[key]))
                else:  # cooldown_cycles: stricter = longer
                    limits["cooldown_cycles"] = max(limits["cooldown_cycles"], int(rules[key]))
                used = True
        if "max_daily_loss_pct" in rules:
            limits["max_daily_loss_pct"] = min(limits["max_daily_loss_pct"], float(rules["max_daily_loss_pct"]))
            used = True
        if rules.get("require_stop"):
            limits["require_stop"] = True
            used = True
        for token in rules.get("forbid_buy_when") or []:
            token = str(token)
            if token not in _KNOWN_TOKENS:
                warnings.append(f"{skill.name}: unknown token {token!r}")
            limits["forbid_buy_when"].add(token)
            used = True
        for token in rules.get("forbid_sell_when") or []:
            token = str(token)
            if token not in _KNOWN_TOKENS:
                warnings.append(f"{skill.name}: unknown token {token!r}")
            limits["forbid_sell_when"].add(token)
            used = True
        if rules.get("trading_window"):
            limits["trading_windows"].append((skill.name, str(rules["trading_window"])))
            used = True
        known = {
            "max_position_pct", "max_order_value_pct", "min_confidence", "min_data_coverage",
            "max_trades_per_day", "max_daily_loss_pct", "require_stop", "forbid_buy_when",
            "forbid_sell_when", "trading_window", "cooldown_cycles",
        }
        for key in rules:
            if key not in known:
                warnings.append(f"{skill.name}: unknown rule {key!r}")
        if used:
            applied.append(skill.name)
    return {**limits, "applied": applied, "warnings": warnings}


def _veto(decision, reason, applied, reasons, warnings, skills_vetoed=None) -> GuardResult:
    logger.info("Guard veto for %s: %s", decision.fund, reason)
    return GuardResult(
        decision=Decision(
            fund=decision.fund, action="HOLD", confidence=decision.confidence,
            reasons=list(decision.reasons) + [f"وتو: {reason}"], risks=list(decision.risks),
        ),
        vetoed=True, reasons=reasons + [reason], skills_applied=list(applied),
        skills_vetoed=list(skills_vetoed or []), warnings=warnings,
    )


def apply_guard(
    decision: Decision, snapshot: dict, position: dict | None, wallet: dict,
    cfg: AgentConfig, skills: list[Skill], ctx: GuardContext,
) -> GuardResult:
    limits = effective_limits(cfg, skills)
    applied: list[str] = list(limits["applied"])
    warnings: list[str] = list(limits["warnings"])
    reasons: list[str] = []

    if decision.action == "HOLD":
        return GuardResult(decision=decision, reasons=reasons, skills_applied=applied, warnings=warnings)

    price = float(decision.limit_price or snapshot.get("price") or snapshot.get("close") or 0.0)
    current_qty = float(position.get("quantity") or 0.0) if position else 0.0

    # Exits are risk-reducing: only a missing position or invalid price vetoes them.
    if decision.action in {"SELL", "REDUCE"}:
        if current_qty <= 0:
            return _veto(decision, "بدون موقعیت نمی‌توان فروخت", applied, reasons, warnings)
        if price <= 0:
            return _veto(decision, "قیمت نامعتبر", applied, reasons, warnings)
        features = snapshot.get("features") or {}
        flags = {
            "sell_queue_at_limit_down": bool(features.get("sell_queue_at_limit_down")),
            "limit_locked": bool(features.get("sell_queue_at_limit_down")),
            "low_confidence": bool(features.get("low_confidence")),
            "market_closed": not ctx.market_open,
        }
        for token in limits["forbid_sell_when"]:
            if flags.get(token):
                return _veto(decision, f"قاعده مهارت: فروش ممنوع وقتی {token}", applied, reasons, warnings)
        qty = float(decision.quantity or current_qty)
        decision.quantity = min(qty if qty > 0 else current_qty, current_qty)
        if decision.action == "REDUCE" and (not decision.quantity or decision.quantity <= 0):
            decision.quantity = math.floor(current_qty / 2)
        return GuardResult(decision=decision, reasons=reasons, skills_applied=applied, warnings=warnings)

    # BUY
    if not ctx.market_open:
        return _veto(decision, "بازار بسته است", applied, reasons, warnings)
    if ctx.stale:
        return _veto(decision, "داده قدیمی است", applied, reasons, warnings)
    if price <= 0:
        return _veto(decision, "قیمت نامعتبر", applied, reasons, warnings)

    signal_conf, coverage = _snapshot_signal_conf(snapshot)
    variant = cfg.strategy_mode != "V6"   # V0-V5: the variant's signal is the only entry rule
    if not variant and cfg.entry_mode == "trend":
        # Trend-regime entry: the trend conditions are the gate, not the composite score.
        trend_veto = _trend_entry_veto(snapshot)
        if trend_veto:
            return _veto(decision, trend_veto, applied, reasons, warnings)
    elif not variant and signal_conf < limits["min_confidence"]:
        return _veto(decision, f"اطمینان سیگنال {signal_conf:.0f} < {limits['min_confidence']:.0f}", applied, reasons, warnings)
    if coverage < limits["min_data_coverage"]:
        return _veto(decision, f"پوشش داده {coverage * 100:.0f}% کم است", applied, reasons, warnings)
    if ctx.trades_today >= limits["max_trades_per_day"]:
        return _veto(decision, "سقف معاملات روزانه", applied, reasons, warnings)
    if ctx.daily_loss_hit:
        return _veto(decision, "سقف زیان روزانه", applied, reasons, warnings)
    if ctx.stop_cooldown:
        return _veto(decision, "دوره خنک‌شدن پس از حد ضرر", applied, reasons, warnings)

    features = snapshot.get("features") or {}
    trend = snapshot.get("trend") or {}
    bubble = snapshot.get("bubble")
    bubble_pct = float(bubble) * 100 if bubble is not None else None
    flags = {
        "stale_data": ctx.stale, "market_closed": not ctx.market_open,
        "limit_locked": bool(features.get("buy_queue_at_limit_up") or features.get("sell_queue_at_limit_down")),
        "thick_sell_wall": bool(features.get("thick_sell_wall")),
        "buy_queue_at_limit_up": bool(features.get("buy_queue_at_limit_up")),
        "sell_queue_at_limit_down": bool(features.get("sell_queue_at_limit_down")),
        "low_confidence": bool(features.get("low_confidence")),
        "daily_loss_hit": ctx.daily_loss_hit, "stop_cooldown": ctx.stop_cooldown,
        "bubble_above_5pct": bubble_pct is not None and bubble_pct > cfg.bubble_buy_max_pct,
        "no_trend": bool(trend.get("no_trend")) if trend else False,
    }
    # Bubble guard (config, independent of skills, live only - no NAV history to backtest):
    # no NEW position into a positive bubble; adding to / holding a position stays allowed.
    if current_qty <= 0 and bubble_pct is not None and bubble_pct > cfg.bubble_buy_max_pct:
        return _veto(decision, f"حباب {bubble_pct:+.1f}% بالای آستانهٔ خرید {cfg.bubble_buy_max_pct:g}% (بدون بک‌تست)",
                     applied, reasons, warnings)
    for token in limits["forbid_buy_when"]:
        if flags.get(token):
            return _veto(decision, f"قاعده مهارت: خرید ممنوع وقتی {token}", applied, reasons, warnings)

    if cfg.require_ta_agreement and not variant:
        analysis = snapshot.get("analysis") or {}
        verdict = analysis.get("verdict") or ""
        score = float(analysis.get("score") or 0.0)
        if verdict in {"فروش", "فروش قوی"} or score <= -15:
            return _veto(decision, "سیگنال تکنیکال مخالف خرید", applied, reasons, warnings)

    if ctx.now_hhmm and limits["trading_windows"]:
        for skill_name, window in limits["trading_windows"]:
            try:
                start_s, end_s = window.split("-")
                if not (_hhmm(start_s) <= ctx.now_hhmm <= _hhmm(end_s)):
                    return _veto(decision, f"خارج از پنجره معاملاتی مهارت {skill_name}", applied, reasons, warnings)
            except ValueError:
                warnings.append(f"{skill_name}: invalid trading_window {window!r}")

    equity = float(wallet.get("equity") or wallet.get("cash") or 0.0)
    cash = float(wallet.get("cash") or 0.0)
    requested = float(decision.quantity or 0.0)
    max_order_value = equity * min(cfg.max_order_value_pct, limits["max_order_value_pct"]) / 100.0
    max_by_order = math.floor(max_order_value / price) if price > 0 else 0
    max_position_value = equity * limits["max_position_pct"] / 100.0
    current_value = current_qty * price
    max_by_position = math.floor(max(0.0, max_position_value - current_value) / price)
    max_by_cash = math.floor(cash / price) if price > 0 else 0
    # Total exposure cap across all funds (trend sizing targets equal weight up to it).
    invested = float(wallet.get("positions_value") or 0.0)
    room = equity * cfg.max_total_exposure_pct / 100.0 - invested
    max_by_exposure = math.floor(max(0.0, room) / price)
    qty = min(requested if requested > 0 else max_by_order, max_by_order, max_by_position, max_by_cash,
              max_by_exposure)
    if qty <= 0:
        return _veto(decision, "بودجه/سقف موقعیت اجازه نمی‌دهد", applied, reasons, warnings)
    decision.quantity = qty
    if variant:
        # The variants exit only on their signal (that is what was backtested): no stop.
        decision.stop_price = None
        reasons.append(f"حالت {cfg.strategy_mode}: بدون حد ضرر؛ خروج فقط با سیگنال")
    elif decision.stop_price is None or decision.stop_price <= 0:
        # On the tick, and rounded up for a sell stop (never a price that cannot trade).
        atr = trend.get("atr") if trend else None
        if atr:
            decision.stop_price = round_to_tick(price - cfg.trailing_atr_mult * float(atr), MarketRules(), "SELL")
            reasons.append(f"حد ضرر متحرک اولیه: قیمت − {cfg.trailing_atr_mult:g}×ATR")
        else:
            decision.stop_price = round_to_tick(price * 0.92, MarketRules(), "SELL")
            reasons.append("حد ضرر پیش‌فرض ۸٪ (ATR در دسترس نبود)")
    return GuardResult(decision=decision, reasons=reasons, skills_applied=applied, warnings=warnings)
