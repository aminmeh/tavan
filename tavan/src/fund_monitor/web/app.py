"""FastAPI backend for the local web UI.

Thin layer over the existing modules: no business logic lives here. Endpoints
read from SQLite via the service layer and return JSON; the static page consumes
them. Bound to 127.0.0.1 by default (see ``config.web``).
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import secrets
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from fund_monitor.analysis import indicators as ind
from fund_monitor.analysis.flow import analyze_flow, flow_series, rank_by_flow
from fund_monitor.config import Config, FundConfig, load_config
from fund_monitor.data.fetcher import fetch_fund
from fund_monitor.data.funds import FundRepository, refresh_config
from fund_monitor.data.models import ResolutionResult
from fund_monitor.data.provider import MarketDataProvider, TSETMCProvider
from fund_monitor.data.storage import Storage
from fund_monitor.data.symbols import cached_ins_codes, normalize, resolve_all, resolve_symbol
from fund_monitor.dates import (
    date_to_gregorian_int,
    gregorian_int_to_jalali,
    parse_date_to_gregorian_int,
    tehran_today,
    today_jalali,
)
from fund_monitor.logging_setup import get_logger
from fund_monitor.reports import build_decision_card, decision_card_to_dict, report_to_dict
from fund_monitor.risk.stoploss import PositionState, build_stop_report
from fund_monitor.service import adjusted_frame, build_all_reports, build_report_data
from fund_monitor.tracking.stop_alerts import persist_position

logger = get_logger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"

ProviderFactory = Callable[[Any], MarketDataProvider]


class FundCreate(BaseModel):
    """Payload for adding a fund from the web UI."""

    symbol: str
    start_date: str | None = None
    up: float = 20.0
    down: float = -20.0
    stop_pct: float | None = None
    ins_code: str | None = None


class PositionUpdate(BaseModel):
    """Entry/manual-stop payload from the web UI."""

    entry_price: float | None = None
    entry_date: str | None = None
    manual_stop: float | None = None
    manual_stop_pct: float | None = None


class SettingsUpdate(BaseModel):
    """Editable per-fund settings from the web UI."""

    start_date: str | None = None
    thresholds: list[float] | None = None
    up_threshold_pct: float | None = None
    down_threshold_pct: float | None = None
    manual_stop: float | None = None
    manual_stop_pct: float | None = None
    entry_price: float | None = None


def _find_fund(config: Config, symbol: str):
    for fund in config.funds:
        if symbol in {fund.symbol, fund.display_name, fund.ins_code}:
            return fund
    return None


def _chart_history(df: pd.DataFrame, limit: int = 250) -> list[dict[str, Any]]:
    """Recent OHLC + SMA20/SMA50 + Bollinger bands for the candlestick chart."""
    if df.empty:
        return []
    frame = df.tail(limit).copy()
    close = frame["adj_close"]
    frame["sma20"] = ind.sma(close, 20)
    frame["sma50"] = ind.sma(close, 50)
    bb = ind.bollinger(close)
    frame["bb_upper"] = bb["upper"]
    frame["bb_lower"] = bb["lower"]
    frame["rsi"] = ind.rsi(close)
    frame["macd_hist"] = ind.macd(close)["hist"]
    rows: list[dict[str, Any]] = []
    for _, row in frame.iterrows():
        rows.append(
            {
                "date": int(row["date"]),
                "date_jalali": gregorian_int_to_jalali(int(row["date"])),
                "open": _num(row["adj_open"]),
                "high": _num(row["adj_high"]),
                "low": _num(row["adj_low"]),
                "close": _num(row["adj_close"]),
                "sma20": _num(row["sma20"]),
                "sma50": _num(row["sma50"]),
                "bb_upper": _num(row["bb_upper"]),
                "bb_lower": _num(row["bb_lower"]),
                "rsi": _num(row["rsi"]),
                "macd_hist": _num(row["macd_hist"]),
            }
        )
    return rows


def _trading_state(storage: Storage, ins_code: str | None, config: Any = None) -> dict[str, Any] | None:
    """Latest instrumentState / band from update_all (None until the first update).

    ``next_band_*``: the next session's band = latest close x (1 +- band % in force),
    tick-rounded; shown as «دامنه جلسه بعد» while the market is not in session.
    """
    if not ins_code:
        return None
    row = storage.get_market_state(ins_code)
    if not row:
        return None
    from fund_monitor.agent.calendar import market_state
    from fund_monitor.agent.config import AgentConfig
    from fund_monitor.market_rules import limit_pct_on, load_market_rules, round_to_tick

    rules = load_market_rules(config)
    band_pct = limit_pct_on(None, rules)
    base = row.get("close_price") or row.get("last_price")
    next_lo = next_hi = None
    if base:
        next_lo = round_to_tick(float(base) * (1 - band_pct / 100.0), rules, "SELL")
        next_hi = round_to_tick(float(base) * (1 + band_pct / 100.0), rules, "BUY")
    try:
        session = market_state(AgentConfig())
    except Exception:  # noqa: BLE001 - display only
        session = None
    return {
        "session": session,
        "band_pct": band_pct,
        "next_band_base": base,
        "next_band_lo": next_lo,
        "next_band_hi": next_hi,
        "tradable": None if row.get("tradable") is None else bool(row["tradable"]),
        "state_code": row.get("state_code"),
        "state_title": row.get("state_title"),
        "d_even": row.get("d_even"),
        "h_even": row.get("h_even"),  # Tehran local HHMMSS
        "last_price": row.get("last_price"),
        "close_price": row.get("close_price"),
        "prev_close": row.get("prev_close"),
        "band_lo": row.get("band_lo"),
        "band_hi": row.get("band_hi"),
        "band_source": row.get("band_source"),
        "updated_at": row.get("updated_at"),
    }


def _num(value: Any) -> float | None:
    try:
        if value is None or pd.isna(value):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def create_app(
    config: Config | None = None,
    *,
    config_path: str = "config.yaml",
    provider_factory: ProviderFactory = TSETMCProvider,
    start_schedulers: bool | None = None,
) -> FastAPI:
    """Build the FastAPI application.

    ``start_schedulers`` (default: env ``ENABLE_SCHEDULERS``) runs the daily,
    live and agent schedulers inside the web process, so one container does
    everything.
    """
    if config is None:
        config = load_config(config_path)
    if start_schedulers is None:
        start_schedulers = os.environ.get("ENABLE_SCHEDULERS", "0").lower() in {"1", "true", "yes"}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):  # noqa: ANN202
        started = _start_schedulers(config, provider_factory) if start_schedulers else []
        _app.state.schedulers = started
        try:
            yield
        finally:
            for sched in started:
                try:
                    sched.shutdown(wait=False)
                except Exception:  # noqa: BLE001 - best effort on exit
                    logger.exception("Scheduler shutdown failed")
            logger.info("Web app stopped; schedulers shut down.")

    app = FastAPI(title="fund_monitor", version="0.1.0", lifespan=lifespan)
    app.state.schedulers = []

    @app.middleware("http")
    async def _request_log(request: Request, call_next):
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            logger.exception("HTTP %s %s -> unhandled error", request.method, request.url.path)
            raise
        ms = (time.perf_counter() - start) * 1000
        level = logging.WARNING if response.status_code >= 500 else logging.INFO
        if not request.url.path.startswith("/static") and request.url.path != "/api/live/stream":
            logger.log(level, "HTTP %s %s -> %s (%.0f ms)", request.method,
                       request.url.path, response.status_code, ms)
        return response
    app.state.config = config
    app.state.config_path = config_path
    app.state.provider_factory = provider_factory
    app.state.refresh_state = {
        "running": False,
        "ok": None,
        "error": None,
        "funds": [],
        "started_at": None,
        "finished_at": None,
    }

    @app.middleware("http")
    async def _security_middleware(request: Request, call_next):
        csrf = request.cookies.get("csrf_token") or secrets.token_urlsafe(16)
        path = request.url.path
        if path.startswith("/api") and path != "/api/meta":
            if config.web.token:
                provided = request.headers.get("X-Web-Token") or request.cookies.get("web_token")
                if provided != config.web.token:
                    resp = JSONResponse({"detail": "unauthorized"}, status_code=401)
                    resp.set_cookie("csrf_token", csrf, httponly=False, samesite="strict")
                    return resp
            if request.method in {"POST", "PUT", "DELETE", "PATCH"}:
                if request.headers.get("X-CSRF-Token") != csrf:
                    resp = JSONResponse({"detail": "csrf validation failed"}, status_code=403)
                    resp.set_cookie("csrf_token", csrf, httponly=False, samesite="strict")
                    return resp
        response = await call_next(request)
        if request.cookies.get("csrf_token") != csrf:
            response.set_cookie("csrf_token", csrf, httponly=False, samesite="strict")
        return response

    def _run_refresh(cfg: Config) -> None:
        state = app.state.refresh_state
        state.update(running=True, ok=None, error=None, started_at=dt.datetime.now(dt.UTC).isoformat())
        provider = app.state.provider_factory(cfg.api)
        try:
            from fund_monitor.data.update import update_all

            with Storage(cfg.app.database_path) as storage:
                # Symbol resolution uses the cache (no request for known funds).
                resolve_all(cfg, provider, storage, use_cache=True)
                summary = update_all(cfg, provider, storage)
            state.update(
                running=False,
                ok=True,
                requests=summary["requests"],
                budget=summary["budget"],
                funds=[
                    {"symbol": r["symbol"], "new_rows": r["new_price_rows"], "ok": not r["errors"],
                     "error": "; ".join(r["errors"]) or None, "tradable": r["tradable"],
                     "requests": r["requests"], "skipped": r["skipped"]}
                    for r in summary["funds"]
                ],
                finished_at=dt.datetime.now(dt.UTC).isoformat(),
            )
        except (httpx.HTTPError, ValueError, KeyError, RuntimeError, OSError) as exc:
            logger.exception("Background refresh failed")
            state.update(
                running=False,
                ok=False,
                error=str(exc),
                finished_at=dt.datetime.now(dt.UTC).isoformat(),
            )
        finally:
            close = getattr(provider, "close", None)
            if callable(close):
                close()

    def _fetch_one(cfg: Config, symbol: str, ins_code: str) -> None:
        """Background fetch of a newly added fund (history, NAV, flow)."""
        provider = app.state.provider_factory(cfg.api)
        try:
            with Storage(cfg.app.database_path) as storage:
                fund = FundConfig(symbol=symbol, ins_code=ins_code, start_date=today_jalali())
                resolution = ResolutionResult(
                    term=symbol, ins_code=ins_code, ticker=symbol, name=symbol
                )
                fetch_fund(
                    provider,
                    storage,
                    fund,
                    resolution,
                    flow_backfill_days=cfg.flow.backfill_days,
                )
        except (httpx.HTTPError, ValueError, KeyError, RuntimeError, OSError) as exc:
            logger.exception("Background fetch failed for %s (%s): %s", symbol, ins_code, exc)
        finally:
            close = getattr(provider, "close", None)
            if callable(close):
                close()

    def _storage() -> Storage:
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
        return Storage(config.app.database_path)

    @app.get("/api/meta")
    def meta() -> dict[str, Any]:
        return {
            "today_jalali": today_jalali(),
            "token_required": bool(config.web.token),
        }

    @app.get("/api/calendar/trading-days")
    def trading_days(limit: int = 400) -> list[dict[str, Any]]:
        """Days with real trades in the DB (closures / halts excluded), newest last."""
        with Storage(config.app.database_path) as storage:
            rows = storage._conn.execute(
                "SELECT DISTINCT date FROM prices WHERE volume > 0 ORDER BY date DESC LIMIT ?",
                (max(1, min(int(limit), 5000)),),
            ).fetchall()
        return [{"date": int(r[0]), "jalali": gregorian_int_to_jalali(int(r[0]))} for r in reversed(rows)]

    @app.get("/api/health")
    def health() -> JSONResponse:
        """Liveness + readiness: the DB opens and the schedulers are running."""
        info: dict[str, Any] = {"status": "ok", "time": dt.datetime.now(dt.UTC).isoformat()}
        try:
            with Storage(config.app.database_path) as storage:
                info["funds"] = int(storage._conn.execute("SELECT COUNT(*) FROM funds").fetchone()[0])
                info["price_rows"] = int(storage._conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0])
                last = storage._conn.execute("SELECT MAX(date) FROM prices").fetchone()[0]
                info["last_price_date"] = gregorian_int_to_jalali(int(last)) if last else None
        except Exception as exc:  # noqa: BLE001 - health must report, not crash
            logger.exception("Health check: database error")
            return JSONResponse({"status": "error", "error": f"database: {exc}"}, status_code=503)
        info["schedulers"] = [
            {"jobs": [{"id": j.id, "next_run": j.next_run_time.isoformat() if j.next_run_time else None}
                      for j in s.get_jobs()], "running": bool(s.running)}
            for s in app.state.schedulers
        ]
        return JSONResponse(info)

    @app.get("/api/funds")
    def list_funds() -> list[dict[str, Any]]:
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            resolutions = cached_ins_codes(config, storage)
            reports = build_all_reports(config, storage, resolutions)
            out: list[dict[str, Any]] = []
            for report in reports:
                payload = report_to_dict(report)
                ins_code = resolutions.get(report.fund.symbol)
                payload["start_date"] = report.fund.start_date
                payload["thresholds"] = report.fund.thresholds
                if ins_code:
                    frame = adjusted_frame(storage, ins_code)
                    payload["sparkline"] = (
                        [float(x) for x in frame["adj_close"].tail(30)]
                        if not frame.empty
                        else []
                    )
                else:
                    payload["sparkline"] = []
                payload["trading_state"] = _trading_state(storage, ins_code, config)
                out.append(payload)
            return out

    @app.get("/api/funds/manage")
    def manage_funds() -> list[dict[str, Any]]:
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            repo = FundRepository(storage)
            out: list[dict[str, Any]] = []
            for fund in repo.list_all():
                last = storage.get_max_price_date(fund.ins_code) if fund.ins_code else None
                out.append(
                    {
                        "symbol": fund.symbol,
                        "label": fund.label,
                        "ins_code": fund.ins_code,
                        "active": fund.active,
                        "start_date": fund.start_date,
                        "thresholds": fund.thresholds,
                        "last_date": last,
                        "last_date_jalali": gregorian_int_to_jalali(last) if last else None,
                    }
                )
            return out

    @app.post("/api/funds")
    def add_fund(payload: FundCreate, background: BackgroundTasks, fetch: bool = False) -> dict[str, Any]:
        provider = app.state.provider_factory(config.api)
        try:
            with Storage(config.app.database_path) as storage:
                refresh_config(config, storage)
                repo = FundRepository(storage)
                if repo.get(payload.symbol) is not None:
                    raise HTTPException(status_code=409, detail="fund already tracked")
                if payload.ins_code:
                    ins_code, ticker = payload.ins_code, payload.symbol
                else:
                    res = resolve_symbol(provider, storage, payload.symbol)
                    if not res.found or not res.ins_code:
                        raise HTTPException(status_code=404, detail="symbol not found")
                    if res.ambiguous:
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "message": "ambiguous symbol; provide ins_code",
                                "candidates": [
                                    {"ticker": c.ticker, "ins_code": c.ins_code, "name": c.name}
                                    for c in res.candidates[:10]
                                ],
                            },
                        )
                    ins_code, ticker = res.ins_code, res.ticker or payload.symbol
                fund = FundConfig(
                    symbol=ticker,
                    display_name=payload.symbol,
                    ins_code=ins_code,
                    start_date=payload.start_date or today_jalali(),
                    thresholds=[payload.down, payload.up],
                    up_threshold_pct=payload.up,
                    down_threshold_pct=payload.down,
                    manual_stop_pct=payload.stop_pct,
                    active=True,
                )
                repo.add(fund)
        finally:
            close = getattr(provider, "close", None)
            if callable(close):
                close()

        if fetch:
            background.add_task(_fetch_one, config, ticker, ins_code)
        return {"ok": True, "symbol": ticker, "ins_code": ins_code}

    @app.delete("/api/funds/{symbol}")
    def delete_fund(symbol: str, purge: bool = False) -> dict[str, Any]:
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            repo = FundRepository(storage)
            if not repo.remove(symbol, purge=purge):
                raise HTTPException(status_code=404, detail="fund not found")
        return {"ok": True, "symbol": symbol, "purged": purge}

    @app.post("/api/funds/{symbol}/toggle")
    def toggle_fund(symbol: str) -> dict[str, Any]:
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            repo = FundRepository(storage)
            fund = repo.get(symbol)
            if fund is None:
                raise HTTPException(status_code=404, detail="fund not found")
            repo.set_active(fund.symbol, not fund.active)
        return {"ok": True, "symbol": fund.symbol, "active": not fund.active}

    @app.get("/api/funds/discover")
    def discover_funds() -> list[dict[str, Any]]:
        provider = app.state.provider_factory(config.api)
        try:
            with Storage(config.app.database_path) as storage:
                refresh_config(config, storage)
                repo = FundRepository(storage)
                tracked = {f.ins_code for f in repo.list_all() if f.ins_code}
                tracked |= {normalize(f.symbol) for f in repo.list_all()}
                results = provider.search_instruments("اهرم")
                seen: set[str] = set()
                out: list[dict[str, Any]] = []
                for item in results:
                    if item.ins_code in seen:
                        continue
                    if "اهرمی" not in normalize(item.name) or item.flow not in (1, 2):
                        continue
                    seen.add(item.ins_code)
                    out.append(
                        {
                            "ticker": item.ticker,
                            "name": item.name,
                            "ins_code": item.ins_code,
                            "tracked": item.ins_code in tracked or normalize(item.ticker) in tracked,
                        }
                    )
                return out
        finally:
            close = getattr(provider, "close", None)
            if callable(close):
                close()

    @app.get("/api/symbols/search")
    def search_symbols(q: str) -> list[dict[str, Any]]:
        provider = app.state.provider_factory(config.api)
        try:
            results = provider.search_instruments(q)
            return [
                {"ticker": r.ticker, "name": r.name, "ins_code": r.ins_code, "flow": r.flow}
                for r in results[:20]
            ]
        finally:
            close = getattr(provider, "close", None)
            if callable(close):
                close()

    @app.get("/api/funds/{symbol}/analysis")
    def fund_analysis(symbol: str) -> dict[str, Any]:
        """Detail-page sections, all from the latest stored daily close (never the live payload)."""
        from fund_monitor.live.analysis import build_daily_analysis
        from fund_monitor.live.store import LiveStore

        fund = _find_fund(config, symbol)
        if fund is None:
            raise HTTPException(status_code=404, detail="fund not found")
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            ins_code = fund.ins_code or cached_ins_codes(config, storage).get(fund.symbol)
            if not ins_code:
                raise HTTPException(status_code=404, detail="fund not resolved; run init")
            payload = build_daily_analysis(storage, fund.model_copy(update={"ins_code": ins_code}), config)
        with LiveStore(config.app.database_path) as live_store:
            ai = live_store.get_ai(fund.symbol)
        return {"analysis": payload, "ai": ai}

    @app.get("/api/funds/{symbol}")
    def fund_detail(symbol: str) -> dict[str, Any]:
        fund = _find_fund(config, symbol)
        if fund is None:
            raise HTTPException(status_code=404, detail="fund not found")
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            ins_code = cached_ins_codes(config, storage).get(fund.symbol)
            if not ins_code:
                raise HTTPException(status_code=404, detail="fund not resolved; run init")
            data = build_report_data(config, storage, fund, ins_code)
            if data is None:
                raise HTTPException(status_code=404, detail="no stored data; run fetch")
            df = adjusted_frame(storage, ins_code)
            payload = report_to_dict(data)
            payload["history"] = _chart_history(df)
            payload["indicators"] = data.analysis.indicators if data.analysis else {}
            payload["components"] = data.analysis.components if data.analysis else {}
            payload["skipped"] = data.analysis.skipped if data.analysis else []
            series = flow_series(storage.get_client_type_df(ins_code), df)
            payload["flow_series"] = series.to_dict(orient="records") if not series.empty else []
            payload["decision_card"] = decision_card_to_dict(data)
            payload["decision_text"] = build_decision_card(data)
            payload["trading_state"] = _trading_state(storage, ins_code, config)
            return payload

    @app.get("/api/flow")
    def flow_ranking() -> list[dict[str, Any]]:
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            resolutions = cached_ins_codes(config, storage)
            results = {}
            for fund in config.funds:
                ins_code = resolutions.get(fund.symbol)
                if not ins_code:
                    continue
                df = adjusted_frame(storage, ins_code)
                if df.empty:
                    continue
                results[fund.label] = analyze_flow(
                    storage.get_client_type_df(ins_code),
                    df,
                    window=config.flow.window,
                    zscore_window=config.flow.zscore_window,
                    divergence_window=config.flow.divergence_window,
                )
            out: list[dict[str, Any]] = []
            for label, flow in rank_by_flow(results):
                out.append(
                    {
                        "label": label,
                        "available": flow.available,
                        "verdict": flow.verdict,
                        "label_short": flow.label,
                        "score": flow.score,
                        "relative_flow": flow.metrics.get("relative_flow"),
                        "flow_zscore": flow.metrics.get("flow_zscore"),
                        "persistence_days": flow.metrics.get("persistence_days"),
                        "reasons": flow.reasons,
                    }
                )
            return out

    @app.get("/api/alerts")
    def alerts() -> list[dict[str, Any]]:
        with Storage(config.app.database_path) as storage:
            rows = storage.get_all_alert_states()
            out: list[dict[str, Any]] = []
            for row in rows:
                instrument = storage.get_instrument(row["ins_code"]) or {}
                fired = row.get("last_fired_date")
                out.append(
                    {
                        "ins_code": row["ins_code"],
                        "label": instrument.get("ticker") or row["ins_code"],
                        "threshold": row["threshold"],
                        "armed": bool(row["armed"]),
                        "last_fired_date": fired,
                        "last_fired_jalali": gregorian_int_to_jalali(fired) if fired else None,
                        "last_value": row.get("last_value"),
                    }
                )
            return out

    @app.post("/api/funds/{symbol}/settings")
    def update_settings(symbol: str, update: SettingsUpdate) -> dict[str, Any]:
        fund = _find_fund(config, symbol)
        if fund is None:
            raise HTTPException(status_code=404, detail="fund not found")
        data = update.model_dump(exclude_unset=True)
        if not data:
            raise HTTPException(status_code=400, detail="no settings provided")
        if "start_date" in data:
            try:
                gregorian = parse_date_to_gregorian_int(data["start_date"])
            except ValueError:
                raise HTTPException(status_code=400, detail="invalid start_date") from None
            if gregorian > date_to_gregorian_int(tehran_today()):
                raise HTTPException(status_code=400, detail="start_date cannot be in the future")
        with Storage(config.app.database_path) as storage:
            existing = storage.get_fund_settings().get(fund.symbol, {})
            existing.update(data)
            storage.set_fund_setting(fund.symbol, existing)
            refresh_config(config, storage)
        return {"ok": True, "symbol": fund.symbol, "settings": existing}

    @app.post("/api/funds/{symbol}/position")
    def set_position(symbol: str, update: PositionUpdate) -> dict[str, Any]:
        fund = _find_fund(config, symbol)
        if fund is None:
            raise HTTPException(status_code=404, detail="fund not found")
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            ins_code = cached_ins_codes(config, storage).get(fund.symbol)
            if not ins_code:
                raise HTTPException(status_code=404, detail="fund not resolved")
            df = adjusted_frame(storage, ins_code)
            if df.empty:
                raise HTTPException(status_code=404, detail="no stored data")
            last_date = int(df["date"].iloc[-1])
            entry_date = (
                parse_date_to_gregorian_int(update.entry_date)
                if update.entry_date
                else last_date
            )
            entry_price = (
                update.entry_price
                if update.entry_price is not None
                else float(df["adj_close"].iloc[-1])
            )
            if entry_price <= 0:
                raise HTTPException(status_code=400, detail="entry_price must be positive")
            position = PositionState(
                ins_code=ins_code,
                entry_date=entry_date,
                entry_price=entry_price,
                manual_stop=update.manual_stop,
                manual_stop_pct=update.manual_stop_pct,
            )
            report = build_stop_report(
                df,
                position=position,
                entry_price=entry_price,
                manual_stop=update.manual_stop,
                manual_stop_pct=update.manual_stop_pct,
                atr_multiplier=config.risk.atr_multiplier,
                swing_lookback=config.risk.swing_lookback,
                percent_stop=config.risk.percent_stop,
                stop_method=config.risk.stop_method,
                trigger_on=config.risk.trigger_on,
            )
            if report.position is not None:
                persist_position(storage, report.position)
        return {
            "ok": True,
            "symbol": fund.symbol,
            "entry_price": entry_price,
            "entry_date": entry_date,
            "initial_stop": report.position.initial_stop if report.position else None,
            "trailing_stop": report.trailing_stop,
            "active_stop": report.active_stop,
            "triggered": report.triggered,
        }

    @app.delete("/api/funds/{symbol}/position")
    def clear_position(symbol: str) -> dict[str, Any]:
        fund = _find_fund(config, symbol)
        if fund is None:
            raise HTTPException(status_code=404, detail="fund not found")
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            ins_code = cached_ins_codes(config, storage).get(fund.symbol)
            if not ins_code:
                raise HTTPException(status_code=404, detail="fund not resolved")
            storage.clear_position(ins_code)
        return {"ok": True, "symbol": fund.symbol}

    @app.post("/api/refresh")
    def refresh(background: BackgroundTasks) -> dict[str, Any]:
        state = app.state.refresh_state
        if state.get("running"):
            return {"ok": True, "status": "already_running"}
        background.add_task(_run_refresh, config)
        return {"ok": True, "status": "started"}

    @app.get("/api/refresh/status")
    def refresh_status() -> dict[str, Any]:
        return app.state.refresh_state

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    # Agent (paper trading) UI + API.
    from fund_monitor.agent.config import seed_agent_settings_from_config
    from fund_monitor.agent.skills import sync_skill_files
    from fund_monitor.agent.store import AgentStore
    from fund_monitor.agent.web import build_agent_router

    with AgentStore(config.app.database_path) as agent_store:
        sync_skill_files(agent_store)
        seed_agent_settings_from_config(agent_store, config)
    app.include_router(build_agent_router(config, provider_factory))

    from fund_monitor.live.web import build_live_router

    app.include_router(build_live_router(config, provider_factory))

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def _run_update(config: Config, provider_factory: ProviderFactory, force: bool) -> None:
    """Self-update job: fetch fresh TSETMC data for every fund (budgeted update_all)."""
    from fund_monitor.data.update import update_all

    provider = provider_factory(config.api)
    try:
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            resolve_all(config, provider, storage, use_cache=True)
            summary = update_all(config, provider, storage, force=force)
        errors = [f"{f['symbol']}: {'; '.join(f['errors'])}" for f in summary["funds"] if f["errors"]]
        logger.info("Self-update%s: %d requests, %d funds, %d with errors%s",
                    " (final, forced)" if force else "", summary["requests"], len(summary["funds"]),
                    len(errors), (" — " + " | ".join(errors)) if errors else "")
    except Exception:  # noqa: BLE001 - a failed update must never stop the app
        logger.exception("Self-update failed")
    finally:
        close = getattr(provider, "close", None)
        if callable(close):
            close()


def _start_schedulers(config: Config, provider_factory: ProviderFactory) -> list[Any]:
    """Start the self-update, daily, live and agent schedulers; one failing never blocks the others."""
    started: list[Any] = []
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.cron import CronTrigger

        minutes = max(1, int(os.environ.get("UPDATE_INTERVAL_MINUTES", "15")))
        updater = BackgroundScheduler(timezone=config.app.timezone)
        # Right after start-up, then every N minutes: the app is never left on old data.
        updater.add_job(
            _run_update, "interval", minutes=minutes, args=[config, provider_factory, False],
            id="data_update", max_instances=1, coalesce=True, misfire_grace_time=600,
            next_run_time=dt.datetime.now(dt.UTC) + dt.timedelta(seconds=5),
        )
        # After each session: a forced update so the official closing prices are stored.
        updater.add_job(
            _run_update, CronTrigger(day_of_week="sat,sun,mon,tue,wed", hour=13, minute=5,
                                     timezone=config.app.timezone),
            args=[config, provider_factory, True], id="data_update_final",
            max_instances=1, coalesce=True, misfire_grace_time=6 * 3600,
        )
        updater.start()
        started.append(updater)
        logger.info("Self-update started: now, every %d min, and forced at 13:05 after each session.", minutes)
    except Exception:  # noqa: BLE001
        logger.exception("Self-update scheduler failed to start")
    try:
        from fund_monitor.scheduler import build_scheduler

        daily = build_scheduler(config)
        daily.start()
        started.append(daily)
        logger.info("Daily scheduler started (morning / post-close / weekly).")
    except Exception:  # noqa: BLE001
        logger.exception("Daily scheduler failed to start")
    try:
        from fund_monitor.live import scheduler as live_sched

        live = live_sched.build_live_scheduler(config, provider_factory)
        live.start()
        live_sched.LIVE_SCHEDULER = live
        started.append(live)
        logger.info("Live scheduler started.")
    except Exception:  # noqa: BLE001
        logger.exception("Live scheduler failed to start")
    try:
        from fund_monitor.agent import scheduler as agent_sched
        from fund_monitor.agent.config import load_agent_config
        from fund_monitor.agent.store import AgentStore

        agent = agent_sched.build_agent_scheduler(config, provider_factory)
        agent.start()
        with AgentStore(config.app.database_path) as store:
            enabled = load_agent_config(store).enabled
        if not enabled:
            agent.pause_job("agent_cycle")
        agent_sched.AGENT_SCHEDULER = agent
        started.append(agent)
        logger.info("Agent scheduler started (%s).", "active" if enabled else "paused: agent disabled")
    except Exception:  # noqa: BLE001
        logger.exception("Agent scheduler failed to start")
    return started


def run_server(config: Config, config_path: str = "config.yaml") -> None:
    """Run the web server with uvicorn (blocking). Uvicorn logs use our handlers."""
    import uvicorn

    from fund_monitor.logging_setup import route_external_loggers

    route_external_loggers()
    # The running app keeps itself up to date unless ENABLE_SCHEDULERS=0.
    start = os.environ.get("ENABLE_SCHEDULERS", "1").lower() in {"1", "true", "yes"}
    app = create_app(config, config_path=config_path, start_schedulers=start)
    uvicorn.run(app, host=config.web.host, port=config.web.port, log_config=None,
                access_log=False, log_level=config.app.log_level.lower())
