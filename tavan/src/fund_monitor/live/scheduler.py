"""1-minute live refresh scheduler (market hours only, no overlap)."""
from __future__ import annotations

import datetime as dt
import json
import threading
import time

from apscheduler.schedulers.background import BackgroundScheduler

from fund_monitor.agent.calendar import market_state
from fund_monitor.agent.config import load_agent_config
from fund_monitor.agent.market import build_snapshot
from fund_monitor.agent.store import AgentStore
from fund_monitor.calendar_utils import holidays
from fund_monitor.config import Config
from fund_monitor.data.provider import TSETMCProvider
from fund_monitor.data.storage import Storage
from fund_monitor.data.symbols import cached_ins_codes
from fund_monitor.live.analysis import build_live_analysis
from fund_monitor.live.store import LiveStore
from fund_monitor.logging_setup import get_logger
from fund_monitor.service import adjusted_frame

logger = get_logger(__name__)

_LOCK = threading.Lock()
LIVE_SCHEDULER: BackgroundScheduler | None = None


def _iso(now: dt.datetime) -> str:
    return now.astimezone(dt.UTC).isoformat(timespec="seconds")


def save_live_payload(
    config: Config,
    storage: Storage,
    live_store: LiveStore,
    agent_store: AgentStore,
    fund,
    snap: dict,
    now: dt.datetime,
    *,
    latency_ms: float | None = None,
) -> dict:
    """Persist one fund's snapshot + live analysis; stamps everything with ``now``.

    Shared by the minute-by-minute live refresh and update_all, so the live board
    and the daily dashboard are built from the same quote.
    """
    ins_code = fund.ins_code
    agent_store.add_snapshot(
        ins_code,
        price=snap.get("price"), close=snap.get("close"),
        high=snap.get("high"), low=snap.get("low"),
        volume=snap.get("volume"), value=snap.get("value"),
        nav=snap.get("nav"), bubble=snap.get("bubble"),
        book_json=json.dumps(snap.get("book"), ensure_ascii=False),
        features_json=json.dumps(snap.get("features"), ensure_ascii=False),
        flow_json=json.dumps(snap.get("flow"), ensure_ascii=False),
    )
    df = adjusted_frame(storage, ins_code)
    payload = build_live_analysis(
        snap, df, storage.get_nav_df(ins_code),
        storage.get_client_type_df(ins_code), fund, config, stale=False,
    )
    ts = _iso(now)
    live_store.save_analysis(fund.symbol, payload, ts=ts)
    combined = payload.get("combined") or {}
    live_store.add_history(fund.symbol, ts, payload.get("price"), combined.get("score"), combined.get("verdict"))
    live_store.update_state(fund.symbol, last_success_ts=ts, latency_ms=latency_ms, stale=False)
    return payload


def run_live_refresh(
    config: Config, *, provider_factory=TSETMCProvider, now: dt.datetime | None = None,
    force: bool = False,
) -> dict:
    """Refresh live snapshots + analysis for every fund. Never overlaps.

    Outside the session it does nothing unless ``force``: then the closing snapshot
    (pClosing as the price, no order book) is saved for every fund.
    """
    if not _LOCK.acquire(blocking=False):
        logger.warning("Live refresh skipped: previous run still in progress.")
        return {"skipped": "overlap", "funds": 0}
    try:
        now = now or dt.datetime.now(dt.UTC)
        with LiveStore(config.app.database_path) as live_store, \
                AgentStore(config.app.database_path) as agent_store, \
                Storage(config.app.database_path) as storage:
            agent_cfg = load_agent_config(agent_store)
            interval = live_store.interval_minutes()
            state = market_state(agent_cfg, holidays(config), now)
            if state != "open" and not force:
                return {"skipped": f"market_{state}", "funds": 0}
            session = state == "open"
            provider = provider_factory(config.api)
            results = []
            try:
                resolutions = cached_ins_codes(config, storage)
                for fund in config.funds:
                    ins_code = fund.ins_code or resolutions.get(fund.symbol)
                    if not ins_code:
                        continue
                    fund = fund.model_copy(update={"ins_code": ins_code})
                    t0 = time.perf_counter()
                    try:
                        snap = build_snapshot(
                            provider, storage, fund, config, agent_cfg, now=now,
                            price_basis="last" if session else "closing", fetch_book=session,
                        )
                        latency = (time.perf_counter() - t0) * 1000
                        save_live_payload(config, storage, live_store, agent_store, fund, snap, now,
                                          latency_ms=latency)
                        results.append({"fund": fund.symbol, "ok": True, "latency_ms": latency})
                    except Exception as exc:  # noqa: BLE001 - one fund must not block others
                        logger.exception("Live refresh failed for %s", fund.symbol)
                        live_store.update_state(fund.symbol, last_error=str(exc), stale=True)
                        results.append({"fund": fund.symbol, "ok": False, "error": str(exc)})

                # Stale marking: last success older than 3x interval.
                threshold = now - dt.timedelta(minutes=3 * interval)
                for symbol, st in live_store.all_states().items():
                    last = st.get("last_success_ts")
                    stale = True
                    if last:
                        try:
                            stale = dt.datetime.fromisoformat(last) < threshold
                        except ValueError:
                            stale = True
                    live_store.set_stale(symbol, stale)
            finally:
                close_provider = getattr(provider, "close", None)
                if callable(close_provider):
                    close_provider()
            return {"skipped": None, "funds": len(results), "results": results, "interval": interval}
    finally:
        _LOCK.release()


def build_live_scheduler(config: Config, provider_factory=TSETMCProvider) -> BackgroundScheduler:
    with LiveStore(config.app.database_path) as live_store:
        interval = live_store.interval_minutes()
        ai_interval = int(live_store.get_settings().get("ai_interval_minutes", 15) or 15)
    scheduler = BackgroundScheduler(timezone=config.app.timezone)
    scheduler.add_job(
        run_live_refresh,
        "interval",
        minutes=interval,
        args=[config],
        kwargs={"provider_factory": provider_factory},
        id="live_refresh",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=30,
    )
    scheduler.add_job(
        _run_ai_job,
        "interval",
        minutes=max(1, ai_interval),
        args=[config, provider_factory],
        id="live_ai_refresh",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=120,
    )
    return scheduler


def _run_ai_job(config: Config, provider_factory) -> None:
    try:
        from fund_monitor.live.ai import run_live_ai_refresh

        run_live_ai_refresh(config, provider_factory=provider_factory)
    except Exception:  # noqa: BLE001 - AI must never crash the scheduler
        logger.exception("Live AI refresh failed")


def reschedule(scheduler: BackgroundScheduler, interval_minutes: int) -> None:
    try:
        scheduler.reschedule_job(
            "live_refresh", trigger="interval", minutes=max(1, min(60, interval_minutes))
        )
    except Exception:  # noqa: BLE001
        logger.exception("Could not reschedule live refresh")


def run_forever(config: Config, provider_factory=TSETMCProvider) -> None:
    global LIVE_SCHEDULER
    scheduler = build_live_scheduler(config, provider_factory)
    LIVE_SCHEDULER = scheduler
    scheduler.start()
    logger.info("Live scheduler started.")
    try:
        while True:
            time.sleep(3600)
    except (KeyboardInterrupt, SystemExit):
        logger.info("Live scheduler stopping.")
    finally:
        scheduler.shutdown(wait=False)
