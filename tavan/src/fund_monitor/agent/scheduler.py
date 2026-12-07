"""Agent scheduler: run one cycle every N minutes (market hours enforced in engine)."""
from __future__ import annotations

import time

from apscheduler.schedulers.background import BackgroundScheduler

from fund_monitor.agent.config import AgentConfig, load_agent_config
from fund_monitor.agent.engine import run_cycle
from fund_monitor.agent.llm import build_llm
from fund_monitor.agent.store import AgentStore
from fund_monitor.config import Config
from fund_monitor.data.provider import TSETMCProvider
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)


def run_agent_cycle(config: Config, *, dry_run: bool = False, provider_factory=TSETMCProvider) -> dict:
    with AgentStore(config.app.database_path) as store:
        from fund_monitor.agent.skills import sync_skill_files

        sync_skill_files(store)  # changed skill files take effect on the next cycle
        cfg = load_agent_config(store)
        if not cfg.enabled and not dry_run:
            return {"skipped": "disabled", "trades": [], "decisions": []}
        provider = provider_factory(config.api)
        llm = None
        try:
            if cfg.mode == "llm" and cfg.api_key:
                llm = build_llm(cfg)
            result = run_cycle(store, config, cfg, provider, llm, dry_run=dry_run)
            logger.info(
                "Agent cycle: skipped=%s trades=%d decisions=%d",
                result.get("skipped"),
                len(result.get("trades", [])),
                len(result.get("decisions", [])),
            )
            return result
        except Exception:  # noqa: BLE001 - never crash the scheduler
            logger.exception("Agent cycle failed")
            return {"skipped": "error", "trades": [], "decisions": []}
        finally:
            close_provider = getattr(provider, "close", None)
            if callable(close_provider):
                close_provider()
            if llm is not None:
                llm.close()


AGENT_SCHEDULER: BackgroundScheduler | None = None


def set_agent_enabled(enabled: bool) -> None:
    """Pause/resume the running agent job (no-op when no scheduler runs here)."""
    if AGENT_SCHEDULER is None:
        return
    try:
        if enabled:
            AGENT_SCHEDULER.resume_job("agent_cycle")
        else:
            AGENT_SCHEDULER.pause_job("agent_cycle")
        logger.info("Agent job %s.", "resumed" if enabled else "paused")
    except Exception:  # noqa: BLE001
        logger.exception("Could not pause/resume agent job")


def build_agent_scheduler(config: Config, provider_factory=TSETMCProvider) -> BackgroundScheduler:
    with AgentStore(config.app.database_path) as store:
        cfg = load_agent_config(store)
    scheduler = BackgroundScheduler(timezone=config.app.timezone)
    scheduler.add_job(
        run_agent_cycle,
        "interval",
        minutes=max(1, cfg.interval_minutes),
        args=[config],
        kwargs={"provider_factory": provider_factory},
        id="agent_cycle",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    return scheduler


def reschedule(scheduler: BackgroundScheduler, cfg: AgentConfig) -> None:
    try:
        scheduler.reschedule_job("agent_cycle", trigger="interval", minutes=max(1, cfg.interval_minutes))
    except Exception:  # noqa: BLE001
        logger.exception("Could not reschedule agent job")


def run_forever(config: Config, provider_factory=TSETMCProvider) -> None:
    scheduler = build_agent_scheduler(config, provider_factory)
    scheduler.start()
    logger.info("Agent scheduler started (interval from settings).")
    try:
        while True:
            time.sleep(3600)
    except (KeyboardInterrupt, SystemExit):
        logger.info("Agent scheduler stopping.")
    finally:
        scheduler.shutdown(wait=False)
