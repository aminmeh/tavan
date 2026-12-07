"""Performance metrics, on-demand report, AI analysis, and mismatch detection.

All numbers are computed here in plain Python; the LLM only writes prose.
"""
from __future__ import annotations

import json
import re
from typing import Any

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.llm import LLMClient, LLMError
from fund_monitor.agent.skills import market_rules_prompt
from fund_monitor.agent.store import AgentStore
from fund_monitor.logging_setup import get_logger
from fund_monitor.text import format_pct

logger = get_logger(__name__)

CAVEAT = (
    "⚠️ نتایج کاغذی، جایگاه صف، تأخیر و اثر بازار را نادیده می‌گیرند. "
    "بازه‌های کوتاه معنای آماری کمی دارند؛ تعداد معاملات را در نظر بگیرید."
)


def time_weighted_return(
    equity_points: list[tuple[str, float]], flows: dict[str, float]
) -> float:
    """TWR (%) that is neutral to deposits/withdrawals."""
    if len(equity_points) < 2:
        return 0.0
    points = sorted(equity_points, key=lambda x: x[0])
    factor = 1.0
    prev = points[0][1]
    for ts, equity in points[1:]:
        flow = flows.get(ts, 0.0)
        if prev > 0:
            period_return = (equity - flow) / prev - 1.0
            factor *= 1.0 + period_return
        prev = equity
    return (factor - 1.0) * 100.0


def _max_drawdown(equity_values: list[float]) -> float:
    if not equity_values:
        return 0.0
    peak = equity_values[0]
    worst = 0.0
    for value in equity_values:
        peak = max(peak, value)
        if peak > 0:
            worst = min(worst, value / peak - 1.0)
    return worst * 100.0


def compute_metrics(
    store: AgentStore,
    session_id: int,
    *,
    from_ts: str | None = None,
    to_ts: str | None = None,
    prices: dict[str, float] | None = None,
) -> dict[str, Any]:
    prices = prices or {}
    # Everything below is limited to the current accounting epoch (since the last
    # reset/initial): trades from before a reset must not affect win rate etc.
    equity_rows = [
        r for r in store.epoch_equity(session_id)
        if (from_ts is None or r["ts"] >= from_ts) and (to_ts is None or r["ts"] <= to_ts)
    ]
    trades = [
        t for t in store.epoch_trades(session_id)
        if (from_ts is None or t["created_at"] >= from_ts)
        and (to_ts is None or t["created_at"] <= to_ts)
    ]
    transactions = store.epoch_transactions(session_id)
    net_contrib = store.net_contributions(session_id)
    cash = store.get_cash(session_id)
    positions = store.list_positions(session_id)
    positions_value = sum(float(p["quantity"]) * float(prices.get(p["ins_code"]) or p["avg_cost"]) for p in positions)
    equity = cash + positions_value

    realized = sum(float(t["realized_pnl"]) for t in trades)
    fees = sum(float(t["fee"]) for t in trades)
    unrealized = sum(
        (float(prices.get(p["ins_code"]) or p["avg_cost"]) - float(p["avg_cost"])) * float(p["quantity"])
        for p in positions
    )
    profit = equity - net_contrib
    return_pct = (profit / net_contrib * 100.0) if net_contrib > 0 else 0.0

    flows: dict[str, float] = {}
    for tx in transactions:
        amount = float(tx["amount_rial"])
        if tx["type"] in {"initial", "reset", "deposit"}:
            flows[tx["created_at"]] = flows.get(tx["created_at"], 0.0) + amount
        elif tx["type"] == "withdraw":
            flows[tx["created_at"]] = flows.get(tx["created_at"], 0.0) - amount
    twr = time_weighted_return([(r["ts"], float(r["equity"])) for r in equity_rows], flows)

    # Win rate is measured over closing trades (a BUY has no realized P&L).
    closing = [t for t in trades if t["side"] != "BUY"]
    wins = [float(t["realized_pnl"]) for t in closing if float(t["realized_pnl"]) > 0]
    losses = [float(t["realized_pnl"]) for t in closing if float(t["realized_pnl"]) < 0]
    win_rate = len(wins) / len(closing) * 100.0 if closing else 0.0
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = sum(losses) / len(losses) if losses else 0.0
    profit_factor = (sum(wins) / abs(sum(losses))) if losses else (float("inf") if wins else 0.0)

    equity_values = [float(r["equity"]) for r in equity_rows]
    exposure = (
        sum(1 for r in equity_rows if float(r["positions_value"]) > 0) / len(equity_rows) * 100.0
        if equity_rows else 0.0
    )

    per_fund: dict[str, dict[str, Any]] = {}
    for t in trades:
        entry = per_fund.setdefault(t["symbol"], {"trades": 0, "realized": 0.0, "fees": 0.0})
        entry["trades"] += 1
        entry["realized"] += float(t["realized_pnl"])
        entry["fees"] += float(t["fee"])
    for p in positions:
        entry = per_fund.setdefault(p["symbol"], {"trades": 0, "realized": 0.0, "fees": 0.0})
        entry["unrealized"] = (float(prices.get(p["ins_code"]) or p["avg_cost"]) - float(p["avg_cost"])) * float(p["quantity"])

    low_conf = sum(1 for t in trades if int(t.get("low_confidence") or 0))
    fill_quality = (1 - low_conf / len(trades)) * 100.0 if trades else 100.0

    best = max(trades, key=lambda t: float(t["realized_pnl"]), default=None)
    worst = min(trades, key=lambda t: float(t["realized_pnl"]), default=None)

    return {
        "net_contributions_rial": net_contrib,
        "cash_rial": cash,
        "positions_value_rial": positions_value,
        "equity_rial": equity,
        "profit_rial": profit,
        "return_pct": return_pct,
        "twr_pct": twr,
        "realized_pnl_rial": realized,
        "unrealized_pnl_rial": unrealized,
        "fees_rial": fees,
        "trades": len(trades),
        "win_rate_pct": win_rate,
        "avg_win_rial": avg_win,
        "avg_loss_rial": avg_loss,
        "profit_factor": profit_factor if profit_factor != float("inf") else None,
        "max_drawdown_pct": _max_drawdown(equity_values),
        "exposure_pct": exposure,
        "best_trade_rial": float(best["realized_pnl"]) if best else 0.0,
        "worst_trade_rial": float(worst["realized_pnl"]) if worst else 0.0,
        "fill_quality_pct": fill_quality,
        "per_fund": per_fund,
        "low_trade_count": len(trades) < 20,
        "caveat": CAVEAT,
    }


def rule_based_summary(numbers: dict[str, Any]) -> str:
    lines = [
        "خلاصهٔ عملکرد (محاسبه‌شده در کد):",
        f"سرمایه خالص واریزشده: {numbers['net_contributions_rial']:,.0f} ریال",
        f"ارزش پورتفوی: {numbers['equity_rial']:,.0f} ریال",
        f"سود/زیان: {numbers['profit_rial']:,.0f} ریال ({format_pct(numbers['return_pct'])})",
        f"بازده وزنی‌زمانی (TWR): {format_pct(numbers['twr_pct'])}",
        f"معاملات: {numbers['trades']} | نرخ برد: {format_pct(numbers['win_rate_pct'])}",
        f"کارمزدها: {numbers['fees_rial']:,.0f} ریال | حداکثر افت: {format_pct(numbers['max_drawdown_pct'])}",
    ]
    if numbers["low_trade_count"]:
        lines.append("⚠️ تعداد معاملات کمتر از ۲۰ است؛ نتیجه از نظر آماری ضعیف است.")
    lines.append(CAVEAT)
    return "\n".join(lines)


def _collect_numbers(obj: Any, out: set[float]) -> None:
    if isinstance(obj, dict):
        for v in obj.values():
            _collect_numbers(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _collect_numbers(v, out)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        out.add(round(float(obj), 2))


def mismatch_check(analysis_text: str, numbers: dict[str, Any]) -> list[str]:
    """Flag numeric tokens in the analysis that do not match computed numbers."""
    allowed: set[float] = set()
    _collect_numbers(numbers, allowed)
    allowed_str = {f"{v:,.0f}" for v in allowed} | {f"{v:.1f}" for v in allowed} | {f"{v:.2f}" for v in allowed}
    mismatches: list[str] = []
    for token in re.findall(r"[-+]?\d[\d,]*\.?\d*%?", analysis_text):
        has_pct = token.endswith("%")
        cleaned = token.rstrip("%").replace(",", "")
        try:
            value = float(cleaned)
        except ValueError:
            continue
        if not has_pct and abs(value) < 1000:
            continue  # ignore small non-percentage numbers (counts, etc.)
        if has_pct:
            if not any(abs(value - v) <= max(0.1, abs(v) * 0.005) for v in allowed):
                mismatches.append(token)
        else:
            if cleaned not in allowed_str and not any(abs(value - v) <= max(1.0, abs(v) * 0.01) for v in allowed):
                mismatches.append(token)
    return mismatches


def generate_report(
    store: AgentStore,
    session_id: int,
    cfg: AgentConfig,
    llm: LLMClient | None,
    *,
    from_ts: str | None = None,
    to_ts: str | None = None,
    prices: dict[str, float] | None = None,
    skills_prompt: str = "",
) -> dict[str, Any]:
    numbers = compute_metrics(store, session_id, from_ts=from_ts, to_ts=to_ts, prices=prices)
    analysis_text = ""
    model = None
    status = "numeric_only"
    mismatches: list[str] = []

    if llm is not None and cfg.api_key:
        decisions = store.list_decisions(session_id, limit=50)
        prompt = (
            "You are writing a Persian performance analysis for a PAPER-TRADING agent. "
            "Use ONLY the supplied numbers; do not invent values. "
            "Explain what worked/failed, patterns, whether it beat buy-and-hold, risks, "
            "and concrete suggestions. Keep it concise.\n\n"
            + market_rules_prompt(store) + "\n\n"
            + (skills_prompt + "\n\n" if skills_prompt else "")
            + "NUMBERS:\n"
            + json.dumps(numbers, ensure_ascii=False)
            + "\n\nRECENT DECISIONS:\n"
            + json.dumps(decisions[:20], ensure_ascii=False)
        )
        try:
            analysis_text = llm.complete("You are a careful financial analyst.", prompt, json_mode=False)
            model = cfg.model
            status = "ok"
            mismatches = mismatch_check(analysis_text, numbers)
            if mismatches:
                analysis_text += "\n\n⚠️ اعداد زیر با محاسبات کد هم‌خوان نیستند: " + "، ".join(mismatches[:10])
        except (LLMError, Exception) as exc:  # noqa: BLE001 - fall back, never crash
            logger.warning("AI analysis failed: %s", exc)
            analysis_text = rule_based_summary(numbers) + f"\n\n(تحلیل هوش مصنوعی انجام نشد: {exc})"
            status = "numeric_only"
    else:
        analysis_text = rule_based_summary(numbers)

    report_id = store.add_report(
        session_id,
        from_date=from_ts,
        to_date=to_ts,
        numbers_json=json.dumps(numbers, ensure_ascii=False),
        analysis_text=analysis_text,
        model=model,
        status=status,
    )
    return {
        "id": report_id,
        "numbers": numbers,
        "analysis": analysis_text,
        "model": model,
        "status": status,
        "mismatches": mismatches,
    }
