"""LLM decision schema, prompt assembly, parsing/repair, and rule-based mode."""
from __future__ import annotations

import json
import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.llm import LLMClient, LLMError
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)


class DecisionParseError(ValueError):
    pass


class Decision(BaseModel):
    model_config = ConfigDict(extra="ignore")

    fund: str
    action: Literal["BUY", "SELL", "HOLD", "REDUCE"] = "HOLD"
    quantity: float | None = None
    order_type: Literal["LIMIT", "MARKET"] = "LIMIT"
    limit_price: float | None = None
    stop_price: float | None = None
    confidence: float = 0.0
    horizon: str = "intraday"
    reasons: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)


SYSTEM_PROMPT = (
    "You are a PAPER-TRADING decision assistant for Iranian leveraged funds. "
    "You never place real orders. Decide one action per fund. "
    "Use ONLY the numbers and signals provided; do not invent data. "
    "Return ONLY a single valid JSON object matching the decision schema, with no extra text. "
    "If uncertain, choose HOLD."
)


def _extract_json(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise DecisionParseError("no JSON object found in response")
    return text[start : end + 1]


def parse_decision(text: str, fund: str) -> Decision:
    try:
        data = json.loads(_extract_json(text))
    except json.JSONDecodeError as exc:
        raise DecisionParseError(f"invalid JSON: {exc}") from exc
    data.setdefault("fund", fund)
    try:
        return Decision.model_validate(data)
    except ValidationError as exc:
        raise DecisionParseError(f"schema error: {exc}") from exc


def build_prompt(
    snapshot: dict[str, Any],
    position: dict[str, Any] | None,
    wallet: dict[str, Any],
    recent_decisions: list[dict[str, Any]],
    skills_prompt: str,
) -> tuple[str, str]:
    from fund_monitor.agent.skills import market_rules_prompt

    system = SYSTEM_PROMPT
    if "### MARKET RULES" not in (skills_prompt or ""):
        system = system + "\n\n" + market_rules_prompt()
    if skills_prompt:
        system = system + "\n\n" + skills_prompt
    user = json.dumps(
        {
            "task": "decide one action for this fund",
            "snapshot": snapshot,
            "position": position,
            "wallet": wallet,
            "recent_decisions": recent_decisions[-5:],
            "schema": {
                "fund": "string",
                "action": "BUY|SELL|HOLD|REDUCE",
                "quantity": "number|null",
                "order_type": "LIMIT|MARKET",
                "limit_price": "number|null",
                "stop_price": "number|null",
                "confidence": "0-100",
                "horizon": "intraday|swing",
                "reasons": ["..."],
                "risks": ["..."],
            },
        },
        ensure_ascii=False,
    )
    return system, user


def decide_with_llm(
    llm: LLMClient,
    snapshot: dict[str, Any],
    position: dict[str, Any] | None,
    wallet: dict[str, Any],
    recent_decisions: list[dict[str, Any]],
    skills_prompt: str,
    fund: str,
) -> tuple[Decision, str]:
    """Call the LLM, parse, and repair once on invalid JSON. Returns (decision, raw)."""
    system, user = build_prompt(snapshot, position, wallet, recent_decisions, skills_prompt)
    raw = llm.complete(system, user, json_mode=True)
    try:
        return parse_decision(raw, fund), raw
    except DecisionParseError as exc:
        logger.warning("LLM JSON invalid (%s); attempting one repair", exc)
        repair_user = (
            user
            + f"\n\nYour previous reply was invalid: {exc}. "
            "Return ONLY valid JSON matching the schema."
        )
        try:
            raw2 = llm.complete(system, repair_user, json_mode=True)
            return parse_decision(raw2, fund), raw2
        except (DecisionParseError, LLMError) as exc2:
            logger.warning("LLM repair failed: %s", exc2)
            return Decision(fund=fund, action="HOLD", reasons=[f"LLM parse error: {exc2}"]), raw


def rule_based_decision(
    snapshot: dict[str, Any],
    position: dict[str, Any] | None,
    wallet: dict[str, Any],
    agent_cfg: AgentConfig,
    rules: Any = None,
) -> Decision:
    """No-LLM baseline: trend following (see agent/trend.py for the rules)."""
    from fund_monitor.agent.trend import trend_break
    from fund_monitor.market_rules import MarketRules, round_to_tick, tick_for

    rules = rules or MarketRules()
    fund = snapshot.get("symbol") or snapshot.get("label") or ""
    analysis = snapshot.get("analysis") or {}
    features = snapshot.get("features") or {}
    price = float(snapshot.get("price") or snapshot.get("close") or 0.0)
    signal_conf = float(analysis.get("signal_confidence") or 0.0)
    coverage = float(analysis.get("data_coverage") or analysis.get("confidence") or 0.0)
    if coverage > 1.0:
        coverage = coverage / 100.0

    limit_up = snapshot.get("limit_up")
    limit_down = snapshot.get("limit_down")
    tick = tick_for(price, rules)

    def sell_price() -> float:
        best_bid = features.get("best_bid")
        if best_bid and (not limit_down or best_bid >= limit_down):
            return round_to_tick(float(best_bid), rules, "SELL")
        px = max(price - tick, limit_down) if limit_down else price - tick
        return round_to_tick(px, rules, "SELL")

    has_position = bool(position and position.get("quantity", 0) > 0)
    reasons: list[str] = []
    risks: list[str] = []
    trend = snapshot.get("trend") or {}

    if has_position:
        # Exit ONLY on a trend break (the trailing stop is handled by the broker).
        # No trimming of winners: one-day money outflow or an overbought RSI is not an exit.
        broken = trend_break(trend)
        if broken:
            reasons.append(broken)
            return Decision(fund=fund, action="SELL", quantity=position.get("quantity"),
                            order_type="LIMIT", limit_price=sell_price(),
                            confidence=max(signal_conf, 60), reasons=reasons, risks=risks)
        return Decision(fund=fund, action="HOLD", confidence=signal_conf,
                        reasons=["روند ادامه دارد؛ نگه‌داری تا شکست روند یا حد ضرر متحرک"])

    # No position: BUY only in a trend regime (close > EMA50 and ADX > 25) above EMA20.
    if not trend:
        return Decision(fund=fund, action="HOLD", confidence=signal_conf,
                        reasons=["داده روند کافی نیست"])
    if not trend.get("trend_ok"):
        return Decision(fund=fund, action="HOLD", confidence=signal_conf,
                        reasons=["رژیم روند نیست (قیمت بالای EMA50 و ADX بالای ۲۵ لازم است)"])
    if trend.get("ema20") and trend.get("close") is not None and trend["close"] <= trend["ema20"]:
        return Decision(fund=fund, action="HOLD", confidence=signal_conf,
                        reasons=["قیمت زیر EMA20 است"])
    if features.get("thick_sell_wall"):
        return Decision(fund=fund, action="HOLD", confidence=signal_conf,
                        risks=["دیوار فروش سنگین"], reasons=["ورود به دیوار فروش"])
    if features.get("buy_queue_at_limit_up"):
        return Decision(fund=fund, action="HOLD", confidence=signal_conf,
                        risks=["صف خرید قفل"], reasons=["خرید در صف خرید ممکن نیست"])
    if coverage < agent_cfg.min_data_coverage:
        return Decision(fund=fund, action="HOLD", confidence=signal_conf,
                        reasons=["پوشش داده کم است"])

    best_ask = features.get("best_ask")
    if best_ask and (not limit_up or float(best_ask) <= float(limit_up) + 1e-6):
        px = float(best_ask)
    else:
        px = min(price + tick, limit_up) if limit_up else price + tick
    px = round_to_tick(px, rules, "BUY")
    if limit_up and px > float(limit_up) + 1e-6:
        px = float(limit_up)

    # Sizing: equal weight across the funds eligible today, capped per fund and in total.
    equity = float(wallet.get("equity") or wallet.get("cash") or 0.0)
    per_fund_cap = min(agent_cfg.max_order_value_pct, agent_cfg.max_position_pct)
    target_pct = float(wallet.get("target_weight_pct") or per_fund_cap)
    target_pct = min(target_pct, per_fund_cap)
    quantity = math.floor(equity * target_pct / 100.0 / px) if px > 0 else 0
    if quantity <= 0:
        return Decision(fund=fund, action="HOLD", confidence=signal_conf,
                        reasons=["بودجه کافی نیست"])
    atr = trend.get("atr")
    stop = round_to_tick(px - agent_cfg.trailing_atr_mult * float(atr), rules, "SELL") if atr else None
    reasons.append(
        f"رژیم روند: قیمت بالای EMA50، ADX {float(trend.get('adx') or 0):.0f}؛ وزن هدف {target_pct:.1f}٪"
    )
    return Decision(
        fund=fund, action="BUY", quantity=quantity, order_type="LIMIT",
        limit_price=px, stop_price=stop, confidence=signal_conf,
        reasons=reasons, risks=risks,
    )
