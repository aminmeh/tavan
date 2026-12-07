"""FastAPI router for the live dashboard (no charts, read-only)."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

from fund_monitor.agent.calendar import market_state
from fund_monitor.agent.config import load_agent_config
from fund_monitor.agent.llm import build_llm
from fund_monitor.agent.skills import build_skills_prompt, get_enabled_skills, skills_hash
from fund_monitor.agent.store import AgentStore
from fund_monitor.calendar_utils import holidays
from fund_monitor.config import Config
from fund_monitor.dates import gregorian_int_to_jalali
from fund_monitor.live.ai import generate_live_ai
from fund_monitor.live.scheduler import run_live_refresh
from fund_monitor.live.store import LiveStore
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)
TEHRAN = ZoneInfo("Asia/Tehran")


class SettingsPayload(BaseModel):
    interval_minutes: int | None = None
    ai_interval_minutes: int | None = None
    ai_max_calls_per_cycle: int | None = None


class SkillPayload(BaseModel):
    description: str = ""
    body: str = ""
    enabled: bool = True
    rules: dict[str, Any] | None = None


def _jalali_time(iso: str | None) -> str:
    if not iso:
        return "-"
    try:
        value = dt.datetime.fromisoformat(iso)
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.UTC)
        local = value.astimezone(TEHRAN)
        day = local.year * 10000 + local.month * 100 + local.day
        return f"{gregorian_int_to_jalali(day)} {local.strftime('%H:%M:%S')}"
    except ValueError:
        return "-"


def freshness(
    payload: dict[str, Any], state: dict[str, Any], market: str, interval: int,
    now: dt.datetime | None = None,
) -> tuple[str, str]:
    """Freshness decided when the data is READ, never trusted from when it was saved.

    fresh   ("تازه")            market open, live data, younger than 3 x interval
    closing ("پایانی <date>")   the official closing snapshot of that day
    stale   ("قدیمی")           anything else (e.g. a mid-session payload after the close)
    """
    now = now or dt.datetime.now(dt.UTC)
    last = state.get("last_success_ts") or payload.get("snapshot_ts")
    age: dt.timedelta | None = None
    if last:
        try:
            ts = dt.datetime.fromisoformat(str(last))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=dt.UTC)
            age = now - ts
        except ValueError:
            age = None
    kind = payload.get("data_kind")
    if market == "open" and kind != "closing" and age is not None and age < dt.timedelta(minutes=3 * interval):
        return "fresh", "تازه"
    if kind == "closing":
        return "closing", f"پایانی {payload.get('as_of') or payload.get('data_ts') or ''}".strip()
    return "stale", "قدیمی"


def _row(payload: dict[str, Any], state: dict[str, Any], market_now: str = "closed",
         interval: int = 3) -> dict[str, Any]:
    fresh_kind, fresh_label = freshness(payload, state, market_now, interval)
    market = payload.get("market_specific") or {}
    flow = payload.get("volume_flow") or {}
    momentum = payload.get("momentum") or {}
    trend = payload.get("trend") or {}
    combined = payload.get("combined") or {}
    return {
        "fund": payload.get("fund"),
        "label": payload.get("label"),
        "price": payload.get("price"),
        "change_pct": payload.get("change_pct"),
        "pct_since_start": payload.get("pct_since_start"),
        "bubble": market.get("bubble"),
        "bubble_label": market.get("bubble_label"),
        "bubble_history_label": market.get("bubble_history_label") or market.get("bubble_label"),
        "bubble_basis": market.get("bubble_basis"),
        "nav_value": market.get("nav_value"),
        "nav_date": market.get("nav_date"),
        "queue_state": (payload.get("live_view") or {}).get("queue_state") or "نامشخص",
        "v1": (payload.get("live_view") or {}).get("v1") or {},
        "signal_as_of": (payload.get("live_view") or {}).get("signal_as_of") or combined.get("ts"),
        "flow_label": flow.get("flow_label"),
        "rsi": momentum.get("rsi"),
        "adx_strength": trend.get("adx_strength"),
        "trend_status": trend.get("status"),
        "verdict": combined.get("verdict"),
        "score": combined.get("score"),
        "imbalance_1": market.get("imbalance_1"),
        "stale": fresh_kind != "fresh",
        "freshness": fresh_kind,
        "freshness_label": fresh_label,
        "data_kind": payload.get("data_kind") or "live",
        "last_trade": payload.get("last_trade"),
        "closing_price": payload.get("closing_price"),
        "as_of": payload.get("as_of") or payload.get("data_ts"),
        "tradable": payload.get("tradable"),
        "state_title": payload.get("state_title"),
        "last_update": _jalali_time(state.get("last_success_ts") or payload.get("snapshot_ts")),
        "available": payload.get("available", True),
    }


def _add_peer_tags(rows: list[dict[str, Any]]) -> None:
    """Short bubble tag vs the median bubble of the OTHER funds on the board (±5 points);
    the long explanation goes to ``bubble_tooltip``."""
    from fund_monitor.live.strategy_view import peer_tag

    values = {r["fund"]: r["bubble"] * 100 for r in rows if isinstance(r.get("bubble"), (int, float))}
    for r in rows:
        b = values.get(r["fund"])
        tag, med = peer_tag(b, [v for f, v in values.items() if f != r["fund"]])
        r["bubble_tag"] = tag
        r["bubble_peer_median"] = None if med is None else round(med, 1)
        parts = []
        if b is not None and med is not None:
            parts.append(f"حباب {b:+.1f}% در برابر میانهٔ {len(values) - 1} صندوق دیگر {med:+.1f}% "
                         f"({b - med:+.1f} واحد؛ ±۵ واحد = گران‌تر/ارزان‌تر)")
        if r.get("bubble_basis"):
            parts.append(f"مبنا: {r['bubble_basis']}" + (f" (NAV {r['nav_value']:,.0f})" if r.get("nav_value") else ""))
        if r.get("bubble_history_label"):
            parts.append(f"نسبت به تاریخچهٔ خود صندوق: {r['bubble_history_label']}")
        parts.append("حباب منفی برای صندوق اهرمی عادی است؛ حباب مثبت بالای +۵٪ = خرید تازه ممنوع.")
        r["bubble_tooltip"] = " · ".join(parts)


def build_live_router(config: Config, provider_factory=None) -> APIRouter:
    from fund_monitor.data.provider import TSETMCProvider

    provider_factory = provider_factory or TSETMCProvider
    router = APIRouter()

    def _dashboard() -> dict[str, Any]:
        with LiveStore(config.app.database_path) as live_store, \
                AgentStore(config.app.database_path) as agent_store:
            agent_cfg = load_agent_config(agent_store)
            state = market_state(agent_cfg, holidays(config))
            analyses = live_store.all_analysis()
            states = live_store.all_states()
            interval = live_store.interval_minutes()
            rows = []
            for fund in config.funds:
                payload = analyses.get(fund.symbol)
                st = states.get(fund.symbol, {})
                if payload:
                    rows.append(_row(payload, st, state, interval))
                else:
                    rows.append({
                        "fund": fund.symbol, "label": fund.label, "price": None,
                        "change_pct": None, "pct_since_start": None, "bubble": None,
                        "bubble_label": "نامشخص", "flow_label": "نامشخص", "rsi": None,
                        "adx_strength": "نامشخص", "trend_status": "نامشخص",
                        "verdict": "نامشخص", "score": None, "imbalance_1": None,
                        "stale": True, "last_update": "-", "available": False,
                    })
            _add_peer_tags(rows)
            sell_queues = [r for r in rows if r.get("queue_state") == "صف فروش"]
            return {
                # Broad sell-off: 3 or more funds in a sell queue at the lower limit.
                "selloff": {"count": len(sell_queues), "funds": [r.get("label") or r.get("fund") for r in sell_queues],
                            "time": _jalali_time(max((states.get(r["fund"], {}).get("last_success_ts") or "")
                                                     for r in sell_queues) or None) if sell_queues else None,
                            "show": len(sell_queues) >= 3},
                "market_state": state,
                # The board is "live" only while the market is open; otherwise it shows closing data.
                "board_kind": "live" if state == "open" else "closing",
                "ts": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                "ts_jalali": _jalali_time(dt.datetime.now(dt.UTC).isoformat()),
                "interval": live_store.interval_minutes(),
                "rows": rows,
            }

    # -- pages ---------------------------------------------------------------
    # Old standalone pages now open the matching tab of the single-page app.
    @router.get("/live")
    def live_page() -> RedirectResponse:
        return RedirectResponse("/#live")

    @router.get("/live/skills")
    def live_skills_page() -> RedirectResponse:
        return RedirectResponse("/#skills")

    @router.get("/live/{fund}.md", response_class=PlainTextResponse)
    def live_markdown(fund: str) -> str:
        with LiveStore(config.app.database_path) as live_store:
            payload = live_store.get_analysis(fund)
            ai = live_store.get_ai(fund)
        if not payload:
            raise HTTPException(status_code=404, detail="no analysis for fund")
        return _to_markdown(payload, ai)

    @router.get("/live/{fund}")
    def live_detail_page(fund: str) -> RedirectResponse:
        return RedirectResponse("/#fund/" + quote(fund))

    # -- API: dashboard / stream --------------------------------------------
    @router.get("/api/live")
    def api_live() -> dict[str, Any]:
        return _dashboard()

    @router.get("/api/live/stream")
    async def api_live_stream(request: Request, once: int = 0):
        async def gen():
            while True:
                data = json.dumps(_dashboard(), ensure_ascii=False)
                yield f"data: {data}\n\n"
                if once:
                    break
                if await request.is_disconnected():
                    break
                await asyncio.sleep(5)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @router.post("/api/live/refresh")
    def api_live_refresh(background: BackgroundTasks) -> dict[str, Any]:
        background.add_task(run_live_refresh, config, provider_factory=provider_factory)
        return {"ok": True, "status": "started"}

    @router.get("/api/live/settings")
    def get_live_settings() -> dict[str, Any]:
        with LiveStore(config.app.database_path) as live_store:
            settings = live_store.get_settings()
            return {
                "interval_minutes": live_store.interval_minutes(),
                "ai_interval_minutes": int(settings.get("ai_interval_minutes", 15) or 15),
                "ai_max_calls_per_cycle": int(settings.get("ai_max_calls_per_cycle", 3) or 3),
            }

    @router.post("/api/live/settings")
    def set_live_settings(payload: SettingsPayload) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if payload.interval_minutes is not None:
            data["interval_minutes"] = max(1, min(60, int(payload.interval_minutes)))
        if payload.ai_interval_minutes is not None:
            data["ai_interval_minutes"] = max(1, int(payload.ai_interval_minutes))
        if payload.ai_max_calls_per_cycle is not None:
            data["ai_max_calls_per_cycle"] = max(1, int(payload.ai_max_calls_per_cycle))
        with LiveStore(config.app.database_path) as live_store:
            live_store.set_settings(data)
        try:
            from fund_monitor.live import scheduler as live_sched

            if live_sched.LIVE_SCHEDULER is not None and "interval_minutes" in data:
                live_sched.reschedule(live_sched.LIVE_SCHEDULER, data["interval_minutes"])
        except Exception:  # noqa: BLE001
            logger.exception("Could not reschedule live job")
        return {"ok": True, **get_live_settings()}

    # -- API: skills (analysis scope) ---------------------------------------
    @router.get("/api/live/skills")
    def list_live_skills() -> list[dict[str, Any]]:
        with AgentStore(config.app.database_path) as store:
            return store.list_skills(scope="analysis")

    @router.post("/api/live/skills/{name}")
    def save_live_skill(name: str, payload: SkillPayload) -> dict[str, Any]:
        with AgentStore(config.app.database_path) as store:
            store.save_skill(
                name, payload.description, payload.enabled, payload.body,
                payload.rules or {}, scope="analysis",
            )
        return {"ok": True}

    @router.post("/api/live/skills/{name}/toggle")
    def toggle_live_skill(name: str) -> dict[str, Any]:
        with AgentStore(config.app.database_path) as store:
            row = store.get_skill(name, scope="analysis")
            if row is None:
                raise HTTPException(status_code=404, detail="skill not found")
            store.save_skill(
                name, row["description"] or "", not bool(row["enabled"]),
                row["body"] or "", json.loads(row["rules_json"]) if row["rules_json"] else {},
                scope="analysis",
            )
            return {"ok": True, "enabled": not bool(row["enabled"])}

    @router.post("/api/live/skills-dry-run")
    def live_skills_dry_run(fund: str | None = None) -> dict[str, Any]:
        with LiveStore(config.app.database_path) as live_store, \
                AgentStore(config.app.database_path) as agent_store:
            analyses = live_store.all_analysis()
            symbol = fund or (next(iter(analyses)) if analyses else None)
            if not symbol or symbol not in analyses:
                raise HTTPException(status_code=404, detail="no analysis available")
            payload = analyses[symbol]
            agent_cfg = load_agent_config(agent_store)
            skills = get_enabled_skills(agent_store, scope="analysis")
            llm = build_llm(agent_cfg) if agent_cfg.api_key else None
            if llm is None:
                return {"ok": True, "status": "numeric_only", "text": "کلید API تنظیم نشده است."}
            prompt = (
                "You are a careful market analyst. Use ONLY the supplied numbers. "
                "These skills are mandatory.\n\n"
                + build_skills_prompt(skills)
                + "\n\nANALYSIS JSON:\n"
                + json.dumps(payload, ensure_ascii=False)
            )
            try:
                text = llm.complete("You are a careful financial analyst.", prompt, json_mode=False)
                return {"ok": True, "status": "ok", "text": text, "skills_hash": skills_hash(skills)}
            finally:
                llm.close()

    # -- API: per-fund -------------------------------------------------------
    @router.get("/api/live/{fund}")
    def api_live_fund(fund: str) -> dict[str, Any]:
        with LiveStore(config.app.database_path) as live_store:
            payload = live_store.get_analysis(fund)
            if not payload:
                raise HTTPException(status_code=404, detail="no analysis for fund")
            ai = live_store.get_ai(fund)
            history = live_store.list_history(fund, limit=20)
            state = live_store.get_state(fund) or {}
            interval = live_store.interval_minutes()
        with AgentStore(config.app.database_path) as agent_store:
            market = market_state(load_agent_config(agent_store), holidays(config))
        kind, label = freshness(payload, state, market, interval)
        return {"analysis": payload, "ai": ai, "history": history, "state": state,
                "market_state": market, "freshness": kind, "freshness_label": label}

    @router.post("/api/live/{fund}/analyze")
    def api_live_analyze(fund: str) -> dict[str, Any]:
        from fund_monitor.data.funds import refresh_config
        from fund_monitor.data.storage import Storage
        from fund_monitor.data.symbols import cached_ins_codes
        from fund_monitor.live.analysis import build_daily_analysis

        # Same numbers as the detail page: computed from the latest stored daily close.
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            fund_cfg = next((f for f in config.funds if f.symbol == fund or f.label == fund), None)
            ins_code = (fund_cfg.ins_code or cached_ins_codes(config, storage).get(fund_cfg.symbol)) if fund_cfg else None
            if fund_cfg is None or not ins_code:
                raise HTTPException(status_code=404, detail="fund not found")
            payload = build_daily_analysis(storage, fund_cfg.model_copy(update={"ins_code": ins_code}), config)
        if not payload.get("available", True):
            raise HTTPException(status_code=404, detail="no stored daily data for fund")
        with LiveStore(config.app.database_path) as live_store, \
                AgentStore(config.app.database_path) as agent_store:
            agent_cfg = load_agent_config(agent_store)
            llm = build_llm(agent_cfg) if agent_cfg.api_key else None
            try:
                result = generate_live_ai(
                    live_store, agent_store, config, fund, payload, llm,
                    skills=get_enabled_skills(agent_store, scope="analysis"),
                )
            finally:
                if llm is not None:
                    llm.close()
        return {"ok": True, **result}

    return router


def _to_markdown(payload: dict[str, Any], ai: dict[str, Any] | None) -> str:
    combined = payload.get("combined") or {}
    trend = payload.get("trend") or {}
    momentum = payload.get("momentum") or {}
    vol = payload.get("volatility") or {}
    flow = payload.get("volume_flow") or {}
    market = payload.get("market_specific") or {}
    lines = [
        f"# {payload.get('label')} ({payload.get('fund')})",
        f"قیمت: {payload.get('price')} | تغییر: {payload.get('change_pct')}% | "
        f"از شروع: {payload.get('pct_since_start')}%",
        f"سیگنال: {combined.get('verdict')} (امتیاز {combined.get('score')})",
        "",
        "## روند",
        f"EMA20={trend.get('ema20')} EMA50={trend.get('ema50')} ADX={trend.get('adx')} "
        f"({trend.get('adx_strength')}) وضعیت={trend.get('status')}",
        "## مومنتوم",
        f"RSI={momentum.get('rsi')} ({momentum.get('rsi_status')}) MACD={momentum.get('macd')} "
        f"Hist={momentum.get('hist')}",
        "## نوسان و حد ضرر",
        f"ATR={vol.get('atr')} ({vol.get('atr_pct')}%) حد ضرر فعال={vol.get('active_stop')}",
        "## حجم و پول",
        f"VWAP={flow.get('anchored_vwap')} ({flow.get('price_vs_vwap_pct')}%) CMF={flow.get('cmf')} "
        f"جریان={flow.get('flow_label')}",
        "## مخصوص بازار",
        f"حباب={market.get('bubble')} ({market.get('bubble_label')}) "
        f"عدم‌تعادل={market.get('imbalance_1')} اسپرد={market.get('spread_pct')}",
        "",
        "## تحلیل هوش مصنوعی",
        (ai or {}).get("text") or "در دسترس نیست",
        "",
        "> این گزارش اطلاع‌رسانی است و توصیه مالی نیست.",
    ]
    return "\n".join(lines)
