"""AI analysis for the live dashboard, using the analysis-scoped skills."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from typing import Any

from fund_monitor.agent.calendar import market_state
from fund_monitor.agent.config import load_agent_config
from fund_monitor.agent.llm import LLMClient, LLMError, build_llm, diagnosis_line
from fund_monitor.agent.reports import mismatch_check
from fund_monitor.agent.skills import (
    build_skills_prompt,
    get_enabled_skills,
    market_rules_prompt,
    skills_hash,
)
from fund_monitor.agent.store import AgentStore
from fund_monitor.calendar_utils import holidays
from fund_monitor.config import Config
from fund_monitor.live.store import LiveStore
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)

REQUIRED_SECTIONS = [
    "وضعیت فعلی",
    "سناریوی صعودی",
    "سناریوی نزولی",
    "سطوح کلیدی",
    "ریسک‌ها",
    "جمع‌بندی",
]
PREDICTION_SECTION = "پیش‌بینی کوتاه‌مدت"


def required_sections(skills) -> list[str]:
    sections = list(REQUIRED_SECTIONS)
    if any(s.name == "prediction" for s in skills):
        sections.append(PREDICTION_SECTION)
    return sections


def check_sections(text: str, required: list[str]) -> list[str]:
    return [s for s in required if s not in text]


HARD_RULES = """HARD RULES (code-enforced; the text is checked after generation):
1. Every price level is already computed in the JSON. NEVER compute, choose or round a level
   yourself: quote only `strategy.exit_level`, `strategy.ema50`,
   `strategy.highest_close_since_entry`, `stop_levels_secondary[].price`, `current.close`,
   `volatility.*` values as given.
2. «سطوح کلیدی» MUST start with the active strategy's exit level: `strategy.exit_level`
   (name: `strategy.exit_level_name`, rule: `strategy.rule`) and the state `strategy.state`.
   The ATR / percent levels in `stop_levels_secondary` are secondary information only and
   come after it. Do not recommend a different stop than the strategy's exit.
3. «جمع‌بندی» MUST use `strategy.state` and `strategy.exit_level`: for the holder, hold above the
   exit level / sell at the next open when the state is «بفروش در بازگشایی».
4. «وضعیت فعلی» MUST start with the current close and its date exactly as
   `current.close` and `current.date` (e.g. «قیمت پایانی 1405-08-20: 93,736»).
5. When `current.market_open` is false, never write «دیروز» or «پایانی دیروز»; name every
   price by its date (`current.previous_close_date` for the previous close).
6. Bubble: use `bubble_vs_peers.label` (vs the median of the other funds today). A negative
   bubble is normal for leveraged funds and is NOT "cheap" by itself. The only absolute rule
   is `bubble_vs_peers.positive_veto`: a bubble above +5% = no new buy.
7. If `strategy.exit_level` is null, say why (`strategy.note` / `strategy.state`).
8. Every block has a `source` (`sources.daily` = the daily close and its date; `sources.live`
   = the live snapshot and its time). Name the source and time whenever you use a number.
   Intraday facts (live price, live change, queue, live order book, imbalance) come ONLY from
   `live`; never present an order book or imbalance as today's pressure unless it is in
   `live.order_book`. If `live` is null there is no live data: say the analysis is on the
   daily close only. When `live` exists, «وضعیت فعلی» states `current.live_price` with
   `current.live_time` and the queue state, next to the daily close and its date."""

_FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _norm_numbers(text: str) -> str:
    """Persian/Arabic digits to ASCII, thousands separators removed, decimal mark to '.'."""
    import re as _re

    t = text.translate(_FA_DIGITS).replace("٫", ".")
    return _re.sub(r"(?<=\d)[,٬](?=\d{3})", "", t)


def _section(text: str, title: str, all_titles: list[str]) -> str:
    start = text.find(title)
    if start < 0:
        return ""
    ends = [text.find(t, start + len(title)) for t in all_titles if t != title]
    ends = [e for e in ends if e > start]
    return text[start:min(ends) if ends else len(text)]


def rule_violations(text: str, payload: dict[str, Any]) -> list[str]:
    """The code-enforced rules above, checked on the model's text."""
    import re as _re

    out: list[str] = []
    titles = REQUIRED_SECTIONS + [PREDICTION_SECTION]
    cur = payload.get("current") or {}
    strat = payload.get("strategy") or {}
    if cur.get("close") is not None:
        status = _norm_numbers(_section(text, "وضعیت فعلی", titles))
        if str(int(cur["close"])) not in status or (cur.get("date") and str(cur["date"]) not in status):
            out.append(f"«وضعیت فعلی» قیمت پایانی {int(cur['close']):,} و تاریخ {cur.get('date')} را نگفته")
    if cur.get("live_price"):
        status = _norm_numbers(_section(text, "وضعیت فعلی", titles))
        if str(round(float(cur["live_price"]))) not in status:
            out.append(f"«وضعیت فعلی» قیمت زنده {round(float(cur['live_price'])):,} ({cur.get('live_time')}) را نگفته")
    if cur and cur.get("market_open") is False and "دیروز" in text:
        out.append("بازار بسته است ولی متن «دیروز» نوشته")
    level = strat.get("exit_level")
    if level is not None:
        lvl = str(level) if isinstance(level, float) and not float(level).is_integer() else str(int(level))
        keys = _norm_numbers(_section(text, "سطوح کلیدی", titles))
        first = _re.search(r"\d{4,}(?:\.\d+)?", keys)
        if lvl not in keys:
            out.append(f"«سطوح کلیدی» سطح خروج استراتژی ({level}) را ندارد")
        elif first and first.group(0) != lvl:
            out.append(f"«سطوح کلیدی» با سطح خروج استراتژی ({level}) شروع نشده")
        if lvl not in _norm_numbers(_section(text, "جمع‌بندی", titles)):
            out.append(f"«جمع‌بندی» از سطح خروج استراتژی ({level}) استفاده نکرده")
    return out


def model_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """What the model sees: the detail page's stop-card list (one configured ATR multiple,
    unnamed) is removed; the model gets only the explicitly named, code-computed levels
    (`strategy`, `stop_levels_secondary`) and the user's active stop if any."""
    out = dict(payload)
    vol = dict(out.get("volatility") or {})
    vol.pop("stops", None)
    out["volatility"] = vol
    return out


def _prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def generate_live_ai(
    live_store: LiveStore,
    agent_store: AgentStore,
    config: Config,
    fund_symbol: str,
    payload: dict[str, Any],
    llm: LLMClient | None,
    *,
    skills=None,
    force: bool = False,
) -> dict[str, Any]:
    """Generate (or fall back to numeric) AI analysis for one fund."""
    if skills is None:
        skills = get_enabled_skills(agent_store, scope="analysis")
    skills_prompt = build_skills_prompt(skills)
    shash = skills_hash(skills)
    verdict = (payload.get("combined") or {}).get("verdict")
    required = required_sections(skills)

    if llm is None:
        text = (
            "تحلیل هوش مصنوعی انجام نشد: کلید API یا مدل تنظیم نشده است. "
            "فقط نتیجهٔ کمّی در دسترس است.\n\n"
            f"سیگنال ترکیبی: {verdict} | امتیاز: {(payload.get('combined') or {}).get('score')}"
        )
        live_store.save_ai(
            fund_symbol, text, model=None, skills_hash=shash,
            prompt_hash="", status="numeric_only", verdict=verdict,
        )
        return {"status": "numeric_only", "text": text, "missing_sections": required, "mismatches": []}

    prompt = (
        "You are a careful market analyst writing a PERSIAN analysis for a dashboard. "
        "Use ONLY the supplied computed numbers; never invent values. "
        "These skills are mandatory instructions; follow them.\n\n"
        + market_rules_prompt(agent_store) + "\n\n"
        + (skills_prompt + "\n\n" if skills_prompt else "")
        + HARD_RULES + "\n\n"
        + "ANALYSIS JSON:\n"
        + json.dumps(model_payload(payload), ensure_ascii=False)
        + "\n\nWrite the analysis with the required sections."
    )
    meta: dict[str, Any] = {}
    try:
        text = llm.complete("You are a careful financial analyst.", prompt, json_mode=False)
        meta = dict(getattr(llm, "last_meta", {}) or {})
        status = "ok"
    except (LLMError, Exception) as exc:  # noqa: BLE001 - fall back, never crash
        logger.warning("Live AI failed for %s: %s", fund_symbol, exc)
        text = (
            f"تحلیل هوش مصنوعی انجام نشد ({exc}). فقط نتیجهٔ کمّی در دسترس است.\n\n"
            f"سیگنال ترکیبی: {verdict}"
        )
        model = getattr(getattr(llm, "config", None), "model", None)
        meta = {"provider": getattr(getattr(llm, "config", None), "provider", None), "model": model,
                "requested_model": model, "finish_reason": "error", "error": str(exc)[:300]}
        live_store.save_ai(
            fund_symbol, text, model=model, skills_hash=shash,
            prompt_hash="", status="error", verdict=verdict, meta=meta,
        )
        return {"status": "error", "text": text, "missing_sections": required, "mismatches": [],
                "model": model, "meta": meta, "diagnosis": diagnosis_line(meta)}

    missing = check_sections(text, required)
    mismatches = mismatch_check(text, payload)
    violations = rule_violations(text, payload)
    if meta.get("finish_reason") in ("length", "max_tokens"):
        text += "\n\n⚠️ پاسخ به سقف توکن رسید و ناقص است (max_tokens را بیشتر کنید)."
        status = "partial"
    if missing:
        text += "\n\n⚠️ بخش‌های الزامی غایب: " + "، ".join(missing)
        status = "partial"
    if mismatches:
        text += "\n\n⚠️ اعداد زیر با محاسبات هم‌خوان نیستند: " + "، ".join(mismatches[:10])
    if violations:
        text += "\n\n⚠️ قواعد رعایت نشده: " + "؛ ".join(violations)
        status = "partial"
    model = meta.get("model") or (getattr(llm.config, "model", None) if hasattr(llm, "config") else None)
    if not meta and hasattr(llm, "config"):
        meta = {"provider": getattr(llm.config, "provider", None), "model": model,
                "requested_model": model, "finish_reason": None}
    live_store.save_ai(
        fund_symbol, text, model=model, skills_hash=shash, prompt_hash=_prompt_hash(prompt),
        status=status, verdict=verdict, meta=meta,
    )
    logger.info("AI analysis %s: %s", fund_symbol, diagnosis_line(meta))
    return {"status": status, "text": text, "missing_sections": missing, "mismatches": mismatches,
            "violations": violations, "model": model, "meta": meta, "diagnosis": diagnosis_line(meta)}


def _with_ai_context(config: Config, symbol: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Live (in-session) payloads get the same code-computed strategy exit, stops and
    peer bubble as the detail page; ``current`` is the live last trade with its time."""
    from fund_monitor.data.storage import Storage
    from fund_monitor.data.symbols import cached_ins_codes
    from fund_monitor.live.strategy_view import ai_context
    from fund_monitor.service import adjusted_frame

    try:
        with Storage(config.app.database_path) as storage:
            fund = next((f for f in config.funds if f.symbol == symbol), None)
            code = (fund.ins_code or cached_ins_codes(config, storage).get(fund.symbol)) if fund else None
            if not fund or not code:
                return payload
            fund = fund.model_copy(update={"ins_code": code})
            df = adjusted_frame(storage, code)
            if df.empty:
                return payload
            ctx = ai_context(storage, fund, config, df, atr=(payload.get("volatility") or {}).get("atr"),
                             bubble=(payload.get("market_specific") or {}).get("bubble"))
    except Exception as exc:  # noqa: BLE001 - the analysis still runs without it
        logger.warning("AI context for %s unavailable: %s", symbol, exc)
        return payload
    if payload.get("data_kind") == "live" and payload.get("price"):
        ctx["current"] = {**ctx["current"], "close": round(float(payload["price"])), "basis": "آخرین معامله",
                          "date": payload.get("as_of") or ctx["current"]["date"],
                          "time": payload.get("as_of_time"), "market_open": True,
                          "exit_level_basis": f"قیمت پایانی {ctx['strategy'].get('close_date')}"}
    return {**payload, **ctx}


def run_live_ai_refresh(config: Config, *, provider_factory=None, now: dt.datetime | None = None) -> dict:
    """Slower AI cadence: only when verdict changed / no analysis, capped per cycle."""
    now = now or dt.datetime.now(dt.UTC)
    with LiveStore(config.app.database_path) as live_store, \
            AgentStore(config.app.database_path) as agent_store:
        agent_cfg = load_agent_config(agent_store)
        if market_state(agent_cfg, holidays(config), now) != "open":
            return {"skipped": "market_closed", "generated": 0}
        llm = build_llm(agent_cfg) if agent_cfg.api_key else None
        skills = get_enabled_skills(agent_store, scope="analysis")
        max_calls = int(live_store.get_settings().get("ai_max_calls_per_cycle", 3) or 3)
        generated = 0
        for symbol, payload in live_store.all_analysis().items():
            if generated >= max_calls:
                break
            payload = _with_ai_context(config, symbol, payload)
            last = live_store.get_ai(symbol)
            verdict = (payload.get("combined") or {}).get("verdict")
            if last and last.get("status") == "ok" and last.get("verdict") == verdict:
                continue
            generate_live_ai(live_store, agent_store, config, symbol, payload, llm, skills=skills)
            generated += 1
        return {"skipped": None, "generated": generated}
