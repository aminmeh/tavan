"""FastAPI router for the paper-trading agent UI and JSON API."""
from __future__ import annotations

import json
import re
from typing import Any

import yaml
from fastapi import APIRouter, BackgroundTasks, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from fund_monitor.agent.broker import PaperBroker
from fund_monitor.agent.calendar import market_state
from fund_monitor.agent.config import (
    AgentConfig,
    load_agent_config,
    mask_key,
    save_agent_config,
    save_agent_secret,
)
from fund_monitor.agent.guards import effective_limits
from fund_monitor.agent.llm import build_llm
from fund_monitor.agent.money import parse_amount_to_rial
from fund_monitor.agent.reports import generate_report
from fund_monitor.agent.scheduler import run_agent_cycle
from fund_monitor.agent.skills import (
    MARKET_RULES_NAME,
    SCOPES,
    Skill,
    build_skills_prompt,
    get_enabled_skills,
)
from fund_monitor.agent.store import AgentStore
from fund_monitor.calendar_utils import holidays
from fund_monitor.config import Config
from fund_monitor.data.provider import TSETMCProvider
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)

_SKILL_NAME_RE = re.compile(r"[\w\-]{1,60}")


class SettingsPayload(BaseModel):
    values: dict[str, Any]
    api_key: str | None = None


class SkillPayload(BaseModel):
    description: str = ""
    body: str = ""
    enabled: bool = True
    rules: dict[str, Any] | None = None


class WalletPayload(BaseModel):
    action: str
    amount: str | float | None = None


class UnifiedSkillPayload(BaseModel):
    name: str
    scope: str = "agent"  # agent | analysis | all
    description: str = ""
    body: str = ""
    rules_yaml: str = ""
    enabled: bool = True
    # When renaming or moving a skill to another scope: its previous key.
    original_name: str | None = None
    original_scope: str | None = None


class SimulatePayload(BaseModel):
    max_bars: int = 120
    step: int = 1
    # Jalali or Gregorian dates ("1405-06-01" / 20260823). Both or neither.
    date_from: str | int | None = None
    date_to: str | int | None = None
    capital: float = 100_000_000  # Toman
    funds: list[str] | None = None


def build_agent_router(config: Config, provider_factory=TSETMCProvider) -> APIRouter:
    router = APIRouter()

    def _store() -> AgentStore:
        return AgentStore(config.app.database_path)

    @router.get("/agent")
    def agent_page() -> RedirectResponse:
        return RedirectResponse("/#trading")

    @router.get("/agent/settings")
    def agent_settings_page() -> RedirectResponse:
        return RedirectResponse("/#ai")

    @router.get("/api/agent/settings")
    def get_settings() -> dict[str, Any]:
        with _store() as store:
            return load_agent_config(store).public_dict()

    @router.post("/api/agent/settings")
    def update_settings(payload: SettingsPayload) -> dict[str, Any]:
        with _store() as store:
            current = load_agent_config(store)
            merged = current.model_dump()
            merged.update(payload.values)
            merged.pop("api_key", None)
            cfg = AgentConfig.model_validate(merged)
            save_agent_config(store, cfg)
            if payload.api_key:
                save_agent_secret(payload.api_key)
                cfg.api_key = payload.api_key
        from fund_monitor.agent import scheduler as agent_sched

        if agent_sched.AGENT_SCHEDULER is not None:
            agent_sched.reschedule(agent_sched.AGENT_SCHEDULER, cfg)
            agent_sched.set_agent_enabled(cfg.enabled)
        return cfg.public_dict()

    @router.post("/api/agent/test-llm")
    def test_llm() -> dict[str, Any]:
        with _store() as store:
            cfg = load_agent_config(store)
        if not cfg.api_key:
            return {"ok": False, "message": "کلید API تنظیم نشده است."}
        llm = build_llm(cfg)
        try:
            ok, message = llm.test_connection()
            return {"ok": ok, "message": message}
        finally:
            llm.close()

    score_cache: dict[tuple[str, int], tuple[float | None, str | None]] = {}

    def _with_current_scores(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Attach the detail page's score (same function, latest stored close) per fund.

        ``score`` stays the score the decision was taken on (its own ``score_as_of``,
        usually the previous close during the session); the table shows ``current_score``
        so the number matches the detail page.
        """
        from fund_monitor.data.storage import Storage
        from fund_monitor.data.symbols import cached_ins_codes
        from fund_monitor.dates import gregorian_int_to_jalali
        from fund_monitor.service import adjusted_frame, fund_signal

        codes = {r.get("ins_code") for r in rows if r.get("ins_code")}
        if not codes:
            return rows
        out: dict[str, tuple[float | None, str | None]] = {}
        try:
            with Storage(config.app.database_path) as storage:
                resolved = cached_ins_codes(config, storage)
                by_code = {(f.ins_code or resolved.get(f.symbol)): f for f in config.funds}
                for code in codes:
                    fund = by_code.get(code)
                    df = adjusted_frame(storage, code)
                    if fund is None or df.empty:
                        continue
                    last = int(df["date"].iloc[-1])
                    key = (code, last)
                    if key not in score_cache:
                        sig = fund_signal(df, storage.get_nav_df(code), storage.get_client_type_df(code),
                                          fund.model_copy(update={"ins_code": code}), config)
                        score_cache[key] = (round(float(sig.score), 2) if sig.score is not None else None,
                                            gregorian_int_to_jalali(last))
                    out[code] = score_cache[key]
        except Exception as exc:  # noqa: BLE001 - the table still renders without it
            logger.warning("current scores unavailable: %s", exc)
        for r in rows:
            cur = out.get(r.get("ins_code") or "")
            r["current_score"], r["current_as_of"] = cur if cur else (None, None)
            sa = r.get("score_as_of")
            if sa and str(sa).isdigit() and len(str(sa)) == 8:
                r["score_as_of"] = gregorian_int_to_jalali(int(sa))
        return rows

    @router.get("/api/agent/status")
    def status() -> dict[str, Any]:
        with _store() as store:
            cfg = load_agent_config(store)
            broker = PaperBroker(store, cfg)
            positions = broker.positions()
            prices = {p["ins_code"]: p["avg_cost"] for p in positions}
            return {
                "enabled": cfg.enabled,
                "mode": cfg.mode,
                "strategy_mode": cfg.strategy_mode,
                "strategy_note": cfg.strategy_note,
                "interval_minutes": cfg.interval_minutes,
                "market_state": market_state(cfg, holidays(config)),
                "cash": broker.cash(),
                "equity": broker.equity(prices),
                "positions": positions,
                "open_orders": store.list_open_orders(store.default_session_id),
                "decisions": _with_current_scores(store.list_decisions(store.default_session_id, limit=20)),
                "skills": [{"name": s["name"], "enabled": bool(s["enabled"])} for s in store.list_skills()],
                "api_key_masked": mask_key(cfg.api_key),
            }

    @router.post("/api/agent/toggle")
    def toggle() -> dict[str, Any]:
        with _store() as store:
            cfg = load_agent_config(store)
            cfg.enabled = not cfg.enabled
            save_agent_config(store, cfg)
        from fund_monitor.agent import scheduler as agent_sched

        agent_sched.set_agent_enabled(cfg.enabled)
        return {"ok": True, "enabled": cfg.enabled}

    @router.post("/api/agent/run")
    def run_now(background: BackgroundTasks) -> dict[str, Any]:
        background.add_task(run_agent_cycle, config, provider_factory=provider_factory)
        return {"ok": True, "status": "started"}

    @router.get("/api/agent/skills")
    def list_skills() -> list[dict[str, Any]]:
        with _store() as store:
            return store.list_skills(scope="agent")

    @router.post("/api/agent/skills/{name}")
    def save_skill(name: str, payload: SkillPayload) -> dict[str, Any]:
        with _store() as store:
            store.save_skill(
                name, payload.description, payload.enabled, payload.body,
                payload.rules or {}, scope="agent",
            )
        return {"ok": True}

    @router.post("/api/agent/skills/{name}/toggle")
    def toggle_skill(name: str) -> dict[str, Any]:
        with _store() as store:
            row = store.get_skill(name, scope="agent")
            if row is None:
                raise HTTPException(status_code=404, detail="skill not found")
            store.save_skill(
                name, row["description"] or "", not bool(row["enabled"]),
                row["body"] or "", json.loads(row["rules_json"]) if row["rules_json"] else {},
                scope="agent",
            )
            return {"ok": True, "enabled": not bool(row["enabled"])}

    # -- unified skills (one place for every scope) ---------------------------
    @router.get("/api/skills")
    def list_all_skills() -> list[dict[str, Any]]:
        with _store() as store:
            rows = store.list_skills()
        out = []
        for r in rows:
            try:
                rules = json.loads(r["rules_json"]) if r["rules_json"] else {}
            except json.JSONDecodeError:
                rules = {}
            out.append({
                "name": r["name"], "scope": r["scope"], "description": r["description"] or "",
                "body": r["body"] or "", "enabled": bool(r["enabled"]),
                "rules": rules,
                "rules_yaml": yaml.safe_dump(rules, allow_unicode=True, sort_keys=False) if rules else "",
                "locked": r["name"] == MARKET_RULES_NAME,
                "updated_at": r["updated_at"],
            })
        order = {"all": 0, "agent": 1, "analysis": 2}
        out.sort(key=lambda s: (not s["locked"], order.get(s["scope"], 9), s["name"]))
        return out

    @router.post("/api/skills")
    def save_any_skill(payload: UnifiedSkillPayload) -> dict[str, Any]:
        name = payload.name.strip()
        if not _SKILL_NAME_RE.fullmatch(name):
            raise HTTPException(status_code=422, detail="نام مهارت فقط حروف، عدد، - و _ (حداکثر ۶۰ نویسه)")
        if payload.scope not in SCOPES:
            raise HTTPException(status_code=422, detail="دامنه باید agent، analysis یا all باشد")
        try:
            rules = yaml.safe_load(payload.rules_yaml) if payload.rules_yaml.strip() else {}
        except yaml.YAMLError as exc:
            raise HTTPException(status_code=422, detail=f"قواعد YAML نامعتبر است: {exc}") from exc
        if rules is None:
            rules = {}
        if not isinstance(rules, dict):
            raise HTTPException(status_code=422, detail="قواعد باید به شکل key: value باشد")
        locked = name == MARKET_RULES_NAME or payload.original_name == MARKET_RULES_NAME
        if locked and (name != MARKET_RULES_NAME or payload.scope != "all"):
            raise HTTPException(status_code=422, detail="قواعد بازار قابل تغییر نام یا دامنه نیست")
        warnings = effective_limits(AgentConfig(), [Skill(name=name, rules=rules)])["warnings"]
        with _store() as store:
            with store.transaction():
                old_name = payload.original_name or name
                old_scope = payload.original_scope or payload.scope
                if (old_name, old_scope) != (name, payload.scope):
                    store.delete_skill(old_name, scope=old_scope)
                store.save_skill(name, payload.description, True if locked else payload.enabled,
                                 payload.body, rules, scope=payload.scope)
        logger.info("Skill saved: %s [%s] enabled=%s", name, payload.scope, payload.enabled)
        return {"ok": True, "warnings": warnings}

    @router.post("/api/skills/{scope}/{name}/toggle")
    def toggle_any_skill(scope: str, name: str) -> dict[str, Any]:
        if name == MARKET_RULES_NAME:
            raise HTTPException(status_code=422, detail="قواعد بازار همیشه فعال است")
        with _store() as store:
            row = store.get_skill(name, scope=scope)
            if row is None:
                raise HTTPException(status_code=404, detail="مهارت پیدا نشد")
            rules = json.loads(row["rules_json"]) if row["rules_json"] else {}
            store.save_skill(name, row["description"] or "", not bool(row["enabled"]),
                             row["body"] or "", rules, scope=scope)
        logger.info("Skill toggled: %s [%s] -> %s", name, scope, not bool(row["enabled"]))
        return {"ok": True, "enabled": not bool(row["enabled"])}

    @router.delete("/api/skills/{scope}/{name}")
    def delete_any_skill(scope: str, name: str) -> dict[str, Any]:
        if name == MARKET_RULES_NAME:
            raise HTTPException(status_code=422, detail="قواعد بازار قابل حذف نیست")
        with _store() as store:
            if store.get_skill(name, scope=scope) is None:
                raise HTTPException(status_code=404, detail="مهارت پیدا نشد")
            store.delete_skill(name, scope=scope)
        logger.info("Skill deleted: %s [%s]", name, scope)
        return {"ok": True}

    @router.post("/api/agent/run-once")
    def run_once() -> dict[str, Any]:
        """One real paper cycle, waiting for the result (UI shows what happened)."""
        result = run_agent_cycle(config, dry_run=False, provider_factory=provider_factory)
        skipped = result.get("skipped")
        message = None
        if skipped and str(skipped).startswith("market_"):
            message = "بازار بسته است — معامله‌ای انجام نشد"
        elif skipped == "disabled":
            message = "معامله‌گر غیرفعال است — ابتدا آن را فعال کنید"
        return {"ok": True, "result": result, "message": message}

    @router.post("/api/agent/dry-run")
    def skills_dry_run() -> dict[str, Any]:
        result = run_agent_cycle(config, dry_run=True, provider_factory=provider_factory)
        return {"ok": True, "result": result}

    @router.get("/api/agent/wallet")
    def wallet() -> dict[str, Any]:
        with _store() as store:
            cfg = load_agent_config(store)
            broker = PaperBroker(store, cfg)
            return {
                "cash": broker.cash(),
                "transactions": store.list_transactions(store.default_session_id),
                "net_contributions": store.net_contributions(store.default_session_id),
            }

    @router.post("/api/agent/wallet")
    def wallet_update(payload: WalletPayload) -> dict[str, Any]:
        with _store() as store:
            cfg = load_agent_config(store)
            broker = PaperBroker(store, cfg)
            try:
                amount = parse_amount_to_rial(payload.amount) if payload.amount not in (None, "") else 0.0
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail="مبلغ نامعتبر است") from None
            if payload.action == "set":
                if amount <= 0:
                    raise HTTPException(status_code=400, detail="سرمایه باید مثبت باشد")
                broker.set_initial_capital(amount)
            elif payload.action == "deposit":
                if amount <= 0:
                    raise HTTPException(status_code=400, detail="مبلغ باید مثبت باشد")
                broker.deposit(amount)
            elif payload.action == "withdraw":
                if not broker.withdraw(amount):
                    raise HTTPException(status_code=400, detail="موجودی نقد کافی نیست")
            elif payload.action == "reset":
                if not broker.reset(amount if amount > 0 else broker.cash()):
                    return {"ok": True, "cash": broker.cash(), "duplicate": True}
            else:
                raise HTTPException(status_code=400, detail="عملیات نامعتبر")
            return {"ok": True, "cash": broker.cash()}

    @router.get("/api/agent/report")
    def report(from_ts: str | None = None, to_ts: str | None = None) -> dict[str, Any]:
        with _store() as store:
            cfg = load_agent_config(store)
            llm = build_llm(cfg) if cfg.mode == "llm" and cfg.api_key else None
            try:
                skills_prompt = build_skills_prompt(get_enabled_skills(store))
                return generate_report(
                    store, store.default_session_id, cfg, llm,
                    from_ts=from_ts, to_ts=to_ts, skills_prompt=skills_prompt,
                )
            finally:
                if llm is not None:
                    llm.close()

    @router.get("/api/agent/reports")
    def reports() -> list[dict[str, Any]]:
        with _store() as store:
            return store.list_reports(store.default_session_id)

    @router.get("/api/agent/decisions")
    def decisions(limit: int = 100) -> list[dict[str, Any]]:
        with _store() as store:
            return _with_current_scores(store.list_decisions(store.default_session_id, limit=limit))

    @router.get("/api/agent/snapshots/{ins_code}")
    def snapshots(ins_code: str, limit: int = 50) -> list[dict[str, Any]]:
        with _store() as store:
            return store.list_snapshots(ins_code, limit=limit)

    @router.post("/api/agent/simulate")
    def run_simulation(payload: SimulatePayload) -> dict[str, Any]:
        from fund_monitor.agent.simulate import simulate, simulate_daily
        from fund_monitor.dates import parse_date_to_gregorian_int

        with _store() as store:
            cfg = load_agent_config(store)
        if payload.date_from is not None or payload.date_to is not None:
            if payload.date_from is None or payload.date_to is None:
                raise HTTPException(status_code=422, detail="date_from و date_to هر دو لازم‌اند")
            try:
                date_from = parse_date_to_gregorian_int(payload.date_from)
                date_to = parse_date_to_gregorian_int(payload.date_to)
            except (ValueError, TypeError) as exc:
                raise HTTPException(status_code=422, detail=f"تاریخ نامعتبر: {exc}") from exc
            return simulate(
                config, cfg, date_from=date_from, date_to=date_to,
                capital_toman=payload.capital, funds=payload.funds, step=payload.step,
            )
        return simulate_daily(
            config, cfg, max_bars=payload.max_bars, step=payload.step,
            capital_toman=payload.capital,
        )

    return router
