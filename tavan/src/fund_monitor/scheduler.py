"""APScheduler jobs for the morning and post-close reports.

The Iranian market trades Saturday to Wednesday. Jobs skip Thursday/Friday and
any configured holidays. Times and timezone come from ``config.yaml``. A startup
catch-up runs any job whose scheduled time has passed today and which has not yet
run (e.g. if the machine was asleep).
"""
from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from fund_monitor.alerts.base import Notifier
from fund_monitor.alerts.factory import build_notifiers
from fund_monitor.alerts.outbox import deliver_or_enqueue, flush_outbox
from fund_monitor.analysis.flow import analyze_flow, rank_by_flow
from fund_monitor.calendar_utils import notify_stale
from fund_monitor.config import Config
from fund_monitor.data.fetcher import fetch_all
from fund_monitor.data.funds import refresh_config
from fund_monitor.data.provider import MarketDataProvider, TSETMCProvider
from fund_monitor.data.storage import Storage
from fund_monitor.data.symbols import cached_ins_codes, resolve_all
from fund_monitor.dates import (
    date_to_gregorian_int,
    is_trading_weekday,
    parse_date_to_gregorian_int,
    tehran_today,
)
from fund_monitor.logging_setup import get_logger
from fund_monitor.reports import DISCLAIMER, build_combined_report
from fund_monitor.service import adjusted_frame, build_all_reports
from fund_monitor.text import format_pct
from fund_monitor.tracking.flow_alerts import evaluate_flow_alerts
from fund_monitor.tracking.pct_alerts import run_check
from fund_monitor.tracking.stop_alerts import check_stop_alerts

logger = get_logger(__name__)

TRADING_DAYS = "sat,sun,mon,tue,wed"
MORNING_META = "last_morning_run_date"
CLOSE_META = "last_close_run_date"
WEEKLY_META = "last_weekly_run_date"


def parse_hhmm(value: str) -> tuple[int, int]:
    """Parse ``"HH:MM"`` into ``(hour, minute)``."""
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid time format: {value!r} (expected HH:MM)")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Time out of range: {value!r}")
    return hour, minute


def parse_holidays(config: Config) -> set[int]:
    """Return configured holidays as Gregorian ``YYYYMMDD`` integers."""
    return {parse_date_to_gregorian_int(h) for h in config.scheduler.holidays}


def is_trading_day(date: dt.date, holidays: set[int]) -> bool:
    """True if ``date`` is a Saturday..Wednesday and not a configured holiday."""
    value = date_to_gregorian_int(date)
    return is_trading_weekday(value) and value not in holidays


def _today_int() -> int:
    return date_to_gregorian_int(tehran_today())


def run_morning(
    config: Config,
    notifiers: list[Notifier] | None = None,
    provider: MarketDataProvider | None = None,
) -> bool:
    """Morning report: fetch fresh data first, then report on the latest close."""
    if not is_trading_day(tehran_today(), parse_holidays(config)):
        logger.info("Morning job skipped: not a trading day.")
        return False
    notifiers = notifiers if notifiers is not None else build_notifiers(config)
    owns_provider = provider is None
    prov = provider or TSETMCProvider(config.api)
    try:
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            flush_outbox(storage, notifiers)
            resolutions = resolve_all(config, prov, storage, use_cache=True)
            fetch_all(
                prov,
                storage,
                config.funds,
                resolutions,
                flow_backfill_days=config.flow.backfill_days,
            )
            ins_codes = {
                symbol: res.ins_code for symbol, res in resolutions.items() if res.ins_code
            }
            reports = build_all_reports(config, storage, ins_codes)
            if reports:
                text = build_combined_report(reports, "گزارش صبحگاهی بازار")
                for notifier in notifiers:
                    notifier.send(text)
            storage.set_meta(MORNING_META, str(_today_int()))
        logger.info("Morning report sent for %d fund(s).", len(reports))
        return True
    finally:
        if owns_provider and isinstance(prov, TSETMCProvider):
            prov.close()


def run_close(
    config: Config,
    notifiers: list[Notifier] | None = None,
    provider: MarketDataProvider | None = None,
) -> bool:
    """Post-close job: fetch latest data, fire percent alerts, send final report."""
    if not is_trading_day(tehran_today(), parse_holidays(config)):
        logger.info("Close job skipped: not a trading day.")
        return False
    notifiers = notifiers if notifiers is not None else build_notifiers(config)
    owns_provider = provider is None
    prov = provider or TSETMCProvider(config.api)
    try:
        with Storage(config.app.database_path) as storage:
            refresh_config(config, storage)
            flush_outbox(storage, notifiers)
            resolutions = resolve_all(config, prov, storage, use_cache=True)
            results = fetch_all(
                prov,
                storage,
                config.funds,
                resolutions,
                flow_backfill_days=config.flow.backfill_days,
            )
            failed = [r for r in results if not r.ok]
            if failed:
                detail = ", ".join(f"{r.symbol} ({r.error})" for r in failed)
                logger.error("Fetch failed for %d fund(s): %s", len(failed), detail)
                deliver_or_enqueue(
                    storage,
                    notifiers,
                    f"⚠️ دریافت داده برای {len(failed)} صندوق ناموفق بود: {detail}",
                    kind="fetch_error",
                    dedupe_key=f"fetch_error:{_today_int()}",
                )

            for fund in config.funds:
                res = resolutions[fund.symbol]
                if not res.found or not res.ins_code:
                    continue
                if notify_stale(storage, config, fund, res.ins_code, notifiers):
                    logger.warning("Skipping alerts for %s: stale data.", fund.label)
                    continue
                df = adjusted_frame(storage, res.ins_code)
                if df.empty:
                    continue
                run_check(
                    storage,
                    fund,
                    res.ins_code,
                    df,
                    notifiers,
                    config.alerts.rearm_margin_pct,
                )
                flow = analyze_flow(
                    storage.get_client_type_df(res.ins_code),
                    df,
                    window=config.flow.window,
                    zscore_window=config.flow.zscore_window,
                    divergence_window=config.flow.divergence_window,
                    market_maker_discount=config.flow.market_maker_discount,
                )
                flow_date = int(df["date"].iloc[-1])
                for event_name, message in evaluate_flow_alerts(
                    storage,
                    res.ins_code,
                    flow,
                    flow_date,
                    config.flow.alert_cooldown_days,
                ):
                    deliver_or_enqueue(
                        storage,
                        notifiers,
                        f"💸 {fund.label}: {message}",
                        kind="flow",
                        ins_code=res.ins_code,
                        dedupe_key=f"flow:{res.ins_code}:{event_name}:{flow_date}",
                        payload={
                            "ins_code": res.ins_code,
                            "event": event_name,
                            "date": flow_date,
                        },
                    )
                check_stop_alerts(storage, config, fund, res.ins_code, df, notifiers)

            ins_codes = {
                symbol: res.ins_code
                for symbol, res in resolutions.items()
                if res.ins_code
            }
            reports = build_all_reports(config, storage, ins_codes)
            if reports:
                text = build_combined_report(reports, "گزارش پایان روز بازار")
                for notifier in notifiers:
                    notifier.send(text)
            storage.set_meta(CLOSE_META, str(_today_int()))
        logger.info("Close report sent for %d fund(s).", len(reports))
        return True
    finally:
        if owns_provider and isinstance(prov, TSETMCProvider):
            prov.close()


def run_weekly(config: Config, notifiers: list[Notifier] | None = None) -> bool:
    """Weekly summary (Wednesday after close): flow ranking + returns + verdicts."""
    if not is_trading_day(tehran_today(), parse_holidays(config)):
        logger.info("Weekly job skipped: not a trading day.")
        return False
    notifiers = notifiers if notifiers is not None else build_notifiers(config)
    with Storage(config.app.database_path) as storage:
        refresh_config(config, storage)
        resolutions = cached_ins_codes(config, storage)
        reports = build_all_reports(config, storage, resolutions)
        flows = {
            report.fund.label: report.flow
            for report in reports
            if report.flow is not None and getattr(report.flow, "available", False)
        }
        lines = ["📅 خلاصه هفتگی صندوق‌های اهرمی", ""]
        lines.append("رتبه‌بندی جریان پول حقیقی:")
        for rank, (label, flow) in enumerate(rank_by_flow(flows), 1):
            rel = flow.metrics.get("relative_flow")
            lines.append(
                f"{rank}. {label}: {flow.verdict} "
                f"({format_pct(rel * 100) if rel is not None else '-'})"
            )
        lines.append("")
        lines.append("بازده از تاریخ شروع و سیگنال:")
        for report in reports:
            pct = format_pct(report.pct_snapshot.pct_change) if report.pct_snapshot else "-"
            verdict = report.analysis.verdict if report.analysis else "-"
            lines.append(f"• {report.fund.label}: {pct} | {verdict}")
        lines.append("")
        lines.append(DISCLAIMER)
        text = "\n".join(lines)
        for notifier in notifiers:
            notifier.send(text)
        storage.set_meta(WEEKLY_META, str(_today_int()))
    logger.info("Weekly summary sent for %d fund(s).", len(reports))
    return True


def build_scheduler(config: Config) -> BackgroundScheduler:
    """Create (but do not start) a scheduler with the two daily jobs."""
    tz = config.app.timezone
    scheduler = BackgroundScheduler(timezone=tz)
    morning_h, morning_m = parse_hhmm(config.scheduler.morning_time)
    close_h, close_m = parse_hhmm(config.scheduler.close_time)
    weekly_h, weekly_m = parse_hhmm(config.scheduler.weekly_time)

    scheduler.add_job(
        run_morning,
        CronTrigger(day_of_week=TRADING_DAYS, hour=morning_h, minute=morning_m, timezone=tz),
        args=[config],
        id="morning_report",
        name="Morning report",
        misfire_grace_time=6 * 3600,
        coalesce=True,
    )
    scheduler.add_job(
        run_close,
        CronTrigger(day_of_week=TRADING_DAYS, hour=close_h, minute=close_m, timezone=tz),
        args=[config],
        id="close_report",
        name="Post-close report",
        misfire_grace_time=6 * 3600,
        coalesce=True,
    )
    scheduler.add_job(
        run_weekly,
        CronTrigger(day_of_week="wed", hour=weekly_h, minute=weekly_m, timezone=tz),
        args=[config],
        id="weekly_report",
        name="Weekly summary",
        misfire_grace_time=6 * 3600,
        coalesce=True,
    )
    return scheduler


def run_catch_up(
    config: Config,
    *,
    now: dt.datetime | None = None,
    morning_fn: Callable[[Config], bool] = run_morning,
    close_fn: Callable[[Config], bool] = run_close,
) -> list[str]:
    """Run any of today's jobs whose time has passed and which have not run yet."""
    tz = config.app.timezone
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(tz)
    now = now or dt.datetime.now(zone)
    if now.tzinfo is None:
        now = now.replace(tzinfo=zone)

    if not is_trading_day(now.date(), parse_holidays(config)):
        return []

    ran: list[str] = []
    morning_h, morning_m = parse_hhmm(config.scheduler.morning_time)
    close_h, close_m = parse_hhmm(config.scheduler.close_time)
    morning_dt = now.replace(hour=morning_h, minute=morning_m, second=0, microsecond=0)
    close_dt = now.replace(hour=close_h, minute=close_m, second=0, microsecond=0)

    with Storage(config.app.database_path) as storage:
        today = str(date_to_gregorian_int(now.date()))
        if now >= morning_dt and storage.get_meta(MORNING_META) != today:
            if morning_fn(config):
                ran.append("morning")
        if now >= close_dt and storage.get_meta(CLOSE_META) != today:
            if close_fn(config):
                ran.append("close")
    return ran


def run_forever(config: Config) -> None:
    """Start the scheduler, perform catch-up, and block until interrupted."""
    scheduler = build_scheduler(config)
    scheduler.start()
    logger.info(
        "Scheduler started (morning %s, close %s, tz %s).",
        config.scheduler.morning_time,
        config.scheduler.close_time,
        config.app.timezone,
    )
    try:
        ran = run_catch_up(config)
        if ran:
            logger.info("Catch-up ran: %s", ", ".join(ran))
        while True:
            time.sleep(3600)
    except (KeyboardInterrupt, SystemExit):
        logger.info("Scheduler stopping.")
    finally:
        scheduler.shutdown(wait=False)
