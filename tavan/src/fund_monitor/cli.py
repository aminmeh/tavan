"""Command-line interface.

Phase 1 commands: ``init`` and ``fetch``. Later phases add ``check``,
``analyze``, ``run``, ``web`` and ``backtest``.
"""
from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

import yaml

from fund_monitor.alerts.bale import DEFAULT_BASE_URL, bale_setup
from fund_monitor.alerts.factory import build_notifiers
from fund_monitor.alerts.outbox import deliver_or_enqueue, flush_outbox
from fund_monitor.analysis.flow import analyze_flow, rank_by_flow
from fund_monitor.analysis.signals import analyze
from fund_monitor.backtest import format_walk_forward_report, walk_forward
from fund_monitor.calendar_utils import notify_stale
from fund_monitor.config import Config, FundConfig, load_config
from fund_monitor.data.fetcher import fetch_all
from fund_monitor.data.funds import FundRepository, refresh_config
from fund_monitor.data.provider import NAV_FIELD, TSETMCProvider
from fund_monitor.data.storage import Storage
from fund_monitor.data.symbols import normalize, resolve_all, resolve_symbol
from fund_monitor.dates import gregorian_int_to_jalali, parse_date_to_gregorian_int, today_jalali
from fund_monitor.logging_setup import get_logger, setup_logging
from fund_monitor.risk.stoploss import PositionState, build_stop_report
from fund_monitor.scheduler import run_forever, run_weekly
from fund_monitor.service import adjusted_frame
from fund_monitor.text import format_number, format_pct
from fund_monitor.tracking.flow_alerts import evaluate_flow_alerts, should_fire_event
from fund_monitor.tracking.pct_alerts import compute_pct_change, run_check
from fund_monitor.tracking.stop_alerts import (
    _position_from_row,
    check_stop_alerts,
    persist_position,
)

logger = get_logger(__name__)


def _prepare(args: argparse.Namespace) -> Config:
    config = load_config(args.config)
    setup_logging(config.app.log_level, config.app.log_file)
    return config


def cmd_init(args: argparse.Namespace) -> int:
    """Create the database and resolve/cache every configured symbol."""
    config = _prepare(args)
    logger.info("Initialising database at %s", config.app.database_path)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        resolutions = resolve_all(config, provider, storage, use_cache=False)
    found = sum(1 for r in resolutions.values() if r.found)
    logger.info("Resolved %d/%d funds.", found, len(resolutions))
    for symbol, res in resolutions.items():
        if res.found:
            logger.info("  %-12s -> %s (%s)%s", symbol, res.ins_code, res.ticker,
                        " [ambiguous]" if res.ambiguous else "")
        else:
            logger.warning("  %-12s -> NOT FOUND", symbol)
    return 0 if found else 1


def cmd_fetch(args: argparse.Namespace) -> int:
    """Fetch and store missing daily history, NAV and adjustments for all funds."""
    config = _prepare(args)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        resolutions = resolve_all(config, provider, storage, use_cache=True)
        flow_days = getattr(args, "flow_days", None)
        if flow_days is None:
            flow_days = config.flow.backfill_days
        results = fetch_all(
            provider, storage, config.funds, resolutions, flow_backfill_days=flow_days
        )

    ok = sum(1 for r in results if r.ok)
    logger.info("Fetched %d/%d funds successfully.", ok, len(results))
    for r in results:
        if r.ok:
            logger.info(
                "  %-12s +%d rows (total %d)%s",
                r.symbol,
                r.new_price_rows,
                r.total_price_rows,
                " [NAV]" if r.nav_saved else "",
            )
        else:
            logger.warning("  %-12s FAILED: %s", r.symbol, r.error)
    return 0 if ok else 1


def cmd_backfill(args: argparse.Namespace) -> int:
    """Full daily history of every fund since its first trading day + the TSE total index."""
    from fund_monitor.data.backfill import backfill_since_inception

    if not args.since_inception:
        logger.error("Use --since-inception (the only backfill mode).")
        return 2
    config = _prepare(args)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        resolve_all(config, provider, storage, use_cache=True)
        result = backfill_since_inception(config, provider, storage, index=not args.no_index,
                                          index_ins_code=args.index_ins_code)
    j = gregorian_int_to_jalali
    print("Fund history (GetClosingPriceDailyList/{insCode}/0):")
    print(f"  {'fund':<12} {'insCode':<19} {'first trading day':<18} {'first row':<11} {'last row':<11} "
          f"{'rows':>5} {'traded':>6} {'new':>5}")
    failed = 0
    for f in result["funds"]:
        if f.get("error"):
            failed += 1
            print(f"  {f['symbol']:<12} {f.get('ins_code') or '-':<19} ERROR: {f['error']}")
            continue
        ftd = j(f["first_trading_day"]) if f.get("first_trading_day") else "-"
        print(f"  {f['symbol']:<12} {f['ins_code']:<19} {ftd:<18} {j(f['first_date']):<11} "
              f"{j(f['last_date']):<11} {f['rows']:>5} {f['traded_rows']:>6} {f['new_rows']:>5}")
    idx = result.get("index")
    if idx is not None:
        print("TSE total index (شاخص کل):")
        for c in idx.get("candidates") or []:
            print(f"  candidate: {c['ins_code']}  «{c['name']}»  value={c.get('value')}")
        print(f"  insCode used: {idx.get('ins_code')}")
        if idx.get("rows"):
            print(f"  first {j(idx['first_date'])} ({idx['first_date']})  last {j(idx['last_date'])} "
                  f"({idx['last_date']})  rows {idx['rows']}")
        for v in idx.get("verified") or []:
            print(f"  VERIFIED: {v}")
        for p in idx.get("problems") or []:
            print(f"  PROBLEM:  {p}")
            failed += 1
    return 1 if failed else 0


def cmd_backtest_variants(args: argparse.Namespace) -> int:
    """V0-V6 on the full history and both halves; choose the default mechanically."""
    import datetime as _dt
    import json as _json
    from pathlib import Path

    from fund_monitor.agent.config import load_agent_config, save_agent_config
    from fund_monitor.strategies.report import markdown, svg_chart, tables
    from fund_monitor.strategies.variants import DESCRIPTIONS, run_all

    config = _prepare(args)
    j = gregorian_int_to_jalali
    with Storage(config.app.database_path) as storage:
        res = run_all(config, storage, include_v6=not args.skip_v6,
                      progress=lambda v: print(f"  ... {v} done", flush=True))
    if res.get("error"):
        logger.error("Backtest failed: %s %s", res["error"], res.get("notes"))
        return 1
    print("Funds (first trading day / in the backtest from = first day + 60 bars):")
    for sym, d in res["first_days"].items():
        el = res["eligible_from"].get(sym)
        print(f"  {sym:<12} {j(d)}  ->  {j(el) if el else 'never (too short)'}")
    idx = res["index"]
    print(f"TSE total index: insCode {idx['ins_code'] or '-'}, "
          + (f"{j(idx['first'])} .. {j(idx['last'])}, {idx['rows']} rows" if idx["rows"] else "no data"))
    for n in res["notes"]:
        print(f"  note: {n}")
    print("Variants:")
    for v, d in DESCRIPTIONS.items():
        print(f"  {v}: {d}" + (f" (base chosen: {res['v5_base']}, best full-history return/DD of V2-V4)"
                                 if v == "V5" else ""))
    print("Execution: decide at the close, fill at the next open; locked opens retried; costs = market "
          "rules fees; rebalance to equal weight only when the targets change; ret/DD = return % / |max DD %|.")
    print()
    print(tables(res))
    print(f"DEFAULT (mechanical rule): {res['chosen']}  —  {res['reason']}")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M")
    chart_vars = ["V0", "V1", res["best_v2_v5"]]
    (out_dir / f"variants_{stamp}.svg").write_text(svg_chart(res, chart_vars), encoding="utf-8")
    (out_dir / f"variants_{stamp}.md").write_text(markdown(res), encoding="utf-8")
    slim = {k: v for k, v in res.items() if k != "results"}
    slim["results"] = {v: {w: {k: x for k, x in m.items() if k != "curve"} for w, m in ws.items()}
                       for v, ws in res["results"].items()}
    (out_dir / f"variants_{stamp}.json").write_text(_json.dumps(slim, ensure_ascii=False, indent=1, default=str),
                                                    encoding="utf-8")
    print(f"Chart (V0, V1, best of V2-V5 = {res['best_v2_v5']}): {out_dir / f'variants_{stamp}.svg'}")
    print(f"Report: {out_dir / f'variants_{stamp}.md'}  JSON: {out_dir / f'variants_{stamp}.json'}")
    if args.no_apply:
        print("Not applied (--no-apply).")
        return 0
    a, b = res["windows"]["full"]
    with _agent_store(config) as store:
        cfg = load_agent_config(store)
        cfg.strategy_mode = res["chosen"]
        cfg.v5_base = res["v5_base"]
        cfg.strategy_note = {
            "variant": res["chosen"], "description": DESCRIPTIONS[res["chosen"]],
            "window": f"{j(a)} .. {j(b)}", "reason": res["reason"],
            "v6_included": not args.skip_v6, "index_included": bool(idx["rows"]),
            "decided_at": _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds"),
        }
        save_agent_config(store, cfg)
    print(f"Applied: the agent's strategy mode is now {res['chosen']}.")
    return 0


def cmd_ai_analyze(args: argparse.Namespace) -> int:
    """AI analysis of one fund from the latest stored close; prints the diagnosis line."""
    from fund_monitor.agent.config import load_agent_config
    from fund_monitor.agent.llm import build_llm
    from fund_monitor.agent.skills import get_enabled_skills, sync_skill_files
    from fund_monitor.data.symbols import cached_ins_codes
    from fund_monitor.live.ai import generate_live_ai
    from fund_monitor.live.analysis import build_daily_analysis
    from fund_monitor.live.store import LiveStore

    config = _prepare(args)
    with Storage(config.app.database_path) as storage:
        refresh_config(config, storage)
        fund = next((f for f in config.funds if args.fund in (f.symbol, f.label)), None)
        code = (fund.ins_code or cached_ins_codes(config, storage).get(fund.symbol)) if fund else None
        if fund is None or not code:
            logger.error("Fund %s not found.", args.fund)
            return 2
        payload = build_daily_analysis(storage, fund.model_copy(update={"ins_code": code}), config)
    if not payload.get("available", True):
        logger.error("No stored daily data for %s.", args.fund)
        return 1
    cur, strat, peers = payload["current"], payload["strategy"], payload["bubble_vs_peers"]
    print(f"current: {cur['basis']} {cur['date']} = {cur['close']:,} (market {cur['market_session']})")
    print(f"strategy: {strat['mode']} | exit level: {strat.get('exit_level')} ({strat.get('exit_level_name')}) "
          f"| state: {strat.get('state')} | distance: {strat.get('distance_pct')}%")
    print("secondary stops: " + "; ".join(f"{x['name']} = {x['price']:,} ({x['distance_pct']}%)"
                                         for x in payload["stop_levels_secondary"]))
    print(f"bubble: {peers['bubble_pct']}% vs peer median {peers['peer_median_pct']}% "
          f"({peers['peer_count']} funds) -> {peers['label']}; positive veto: {peers['positive_veto']}")
    with LiveStore(config.app.database_path) as live_store, _agent_store(config) as agent_store:
        sync_skill_files(agent_store)
        cfg = load_agent_config(agent_store)
        llm = build_llm(cfg) if cfg.api_key else None
        try:
            res = generate_live_ai(live_store, agent_store, config, fund.symbol, payload, llm,
                                   skills=get_enabled_skills(agent_store, scope="analysis"))
        finally:
            if llm is not None:
                llm.close()
    print(f"DIAGNOSIS: {res.get('diagnosis') or 'no LLM call (API key not configured)'} | status={res['status']}")
    for v in res.get("violations") or []:
        print(f"RULE VIOLATION: {v}")
    print("-" * 60)
    print(res["text"])
    return 0 if res["status"] in ("ok", "partial") else 1


def cmd_update_all(args: argparse.Namespace) -> int:
    """Budgeted refresh of every fund; prints one line per fund."""
    from fund_monitor.data.update import update_all

    config = _prepare(args)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        resolve_all(config, provider, storage, use_cache=True)
        summary = update_all(config, provider, storage, budget=args.budget,
                             force=getattr(args, "force", False))
    print(f"update_all: {summary['requests']} requests (budget {summary['budget']}), "
          f"market session: {'yes' if summary['market_session'] else 'no'}, "
          f"latest completed trading day: {gregorian_int_to_jalali(summary['target_day'])}")
    print(f"{'fund':<14} {'req':>3}  {'state':<10} {'band':<22} steps / skipped / errors")
    failed = 0
    for f in summary["funds"]:
        state = "?" if f["tradable"] is None else ("مجاز" if f["tradable"] else f"متوقف:{f['state_title']}")
        band_txt = f"{f['band'][0]:,.0f}-{f['band'][1]:,.0f}" if f["band"] else "-"
        extra = "; ".join(f["steps"])
        if f["skipped"]:
            extra += " | skipped: " + "; ".join(f["skipped"])
        if f["errors"]:
            extra += " | ERRORS: " + "; ".join(f["errors"])
            failed += 1
        print(f"{f['symbol']:<14} {f['requests']:>3}  {state:<10} {band_txt:<22} {extra}")
    return 1 if failed else 0


def cmd_check(args: argparse.Namespace) -> int:
    """Evaluate percent-change thresholds on stored data and send alerts."""
    config = _prepare(args)
    notifiers = build_notifiers(config)
    fired = 0
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        flush_outbox(storage, notifiers)
        resolutions = resolve_all(config, provider, storage, use_cache=True)
        for fund in config.funds:
            res = resolutions[fund.symbol]
            if not res.found or not res.ins_code:
                logger.warning("Skipping %s: unresolved symbol.", fund.label)
                continue
            ins_code = res.ins_code
            if notify_stale(storage, config, fund, ins_code, notifiers):
                logger.warning("Skipping alerts for %s: stale data.", fund.label)
                continue
            df = storage.get_prices_df(ins_code)
            if df.empty:
                logger.warning("No stored prices for %s (%s); run fetch first.", fund.label, ins_code)
                continue
            adjusted = adjusted_frame(storage, ins_code)
            snapshot = compute_pct_change(adjusted, fund.start_date)
            if snapshot is not None:
                logger.info(
                    "%s: %s from %s (base %s).",
                    fund.label,
                    format_pct(snapshot.pct_change),
                    gregorian_int_to_jalali(snapshot.base_date),
                    snapshot.base_source,
                )
            events = run_check(
                storage, fund, ins_code, adjusted, notifiers, config.alerts.rearm_margin_pct
            )
            fired += len(events)

            flow = analyze_flow(
                storage.get_client_type_df(ins_code),
                adjusted,
                window=config.flow.window,
                zscore_window=config.flow.zscore_window,
                divergence_window=config.flow.divergence_window,
                market_maker_discount=config.flow.market_maker_discount,
            )
            flow_events = evaluate_flow_alerts(
                storage,
                ins_code,
                flow,
                int(adjusted["date"].iloc[-1]),
                config.flow.alert_cooldown_days,
            )
            for event_name, message in flow_events:
                deliver_or_enqueue(
                    storage,
                    notifiers,
                    f"💸 {fund.label}: {message}",
                    kind="flow",
                    ins_code=ins_code,
                    dedupe_key=f"flow:{ins_code}:{event_name}:{int(adjusted['date'].iloc[-1])}",
                    payload={
                        "ins_code": ins_code,
                        "event": event_name,
                        "date": int(adjusted["date"].iloc[-1]),
                    },
                )
            fired += len(flow_events)

            last_date = int(adjusted["date"].iloc[-1])

            # Verdict change by 2+ levels (immediate, with cooldown).
            analysis = analyze(
                adjusted,
                nav_df=storage.get_nav_df(ins_code),
                client_df=storage.get_client_type_df(ins_code),
                weights=config.analysis.weights,
                flow_window=config.flow.window,
                flow_zscore_window=config.flow.zscore_window,
                flow_divergence_window=config.flow.divergence_window,
                flow_market_maker_discount=config.flow.market_maker_discount,
                limit_pct=config.analysis.limit_pct,
                start_date=fund.start_date,
            )
            rank = {"فروش قوی": -2, "فروش": -1, "نگهداری": 0, "خرید": 1, "خرید قوی": 2}
            previous = storage.get_previous_snapshot(ins_code, last_date)
            if (
                previous
                and previous.get("verdict") in rank
                and analysis.verdict in rank
                and abs(rank[analysis.verdict] - rank[previous["verdict"]]) >= 2
                and should_fire_event(
                    storage, ins_code, "verdict_change", last_date, config.flow.alert_cooldown_days
                )
            ):
                message = f"تغییر سیگنال از «{previous['verdict']}» به «{analysis.verdict}»"
                deliver_or_enqueue(
                    storage,
                    notifiers,
                    f"🔔 {fund.label}: {message}",
                    kind="verdict_change",
                    ins_code=ins_code,
                    dedupe_key=f"verdict_change:{ins_code}:{last_date}",
                    payload={
                        "ins_code": ins_code,
                        "event": "verdict_change",
                        "date": last_date,
                    },
                )
                fired += 1
            storage.save_snapshot(
                ins_code,
                last_date,
                analysis.verdict,
                flow.label if flow.available else None,
                (analysis.indicators.get("regime") or {}).get("regime"),
                analysis.score,
            )

            # Stop hit / near stop (position-aware, own cooldown).
            fired += check_stop_alerts(storage, config, fund, ins_code, adjusted, notifiers)
    logger.info("Check complete: %d alert(s) fired.", fired)
    return 0


def cmd_flow(args: argparse.Namespace) -> int:
    """Show the money-flow verdict per fund and a cross-fund ranking."""
    config = _prepare(args)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        resolutions = resolve_all(config, provider, storage, use_cache=True)
        results = {}
        for fund in config.funds:
            res = resolutions[fund.symbol]
            if not res.found or not res.ins_code:
                continue
            df = adjusted_frame(storage, res.ins_code)
            if df.empty:
                continue
            flow = analyze_flow(
                storage.get_client_type_df(res.ins_code),
                df,
                window=config.flow.window,
                zscore_window=config.flow.zscore_window,
                divergence_window=config.flow.divergence_window,
                market_maker_discount=config.flow.market_maker_discount,
            )
            results[fund.label] = flow
            if flow.available:
                logger.info(
                    "%s: %s (score %.1f) — %s",
                    fund.label,
                    flow.verdict,
                    flow.score,
                    " | ".join(flow.reasons[:3]),
                )
            else:
                logger.warning("%s: داده جریان پول موجود نیست (fetch --flow-days).", fund.label)

        logger.info("— رتبه‌بندی جریان پول حقیقی —")
        for rank, (label, flow) in enumerate(rank_by_flow(results), 1):
            rel = flow.metrics.get("relative_flow")
            rel_txt = format_pct(rel * 100) if rel is not None else "-"
            logger.info("%d. %s | %s | جریان نسبی %s", rank, label, flow.verdict, rel_txt)
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    """Run technical analysis on stored data and persist the results."""
    config = _prepare(args)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        resolutions = resolve_all(config, provider, storage, use_cache=True)
        for fund in config.funds:
            res = resolutions[fund.symbol]
            if not res.found or not res.ins_code:
                logger.warning("Skipping %s: unresolved symbol.", fund.label)
                continue
            ins_code = res.ins_code
            df = storage.get_prices_df(ins_code)
            if df.empty:
                logger.warning("No stored prices for %s; run fetch first.", fund.label)
                continue
            adjusted = adjusted_frame(storage, ins_code)
            result = analyze(adjusted, nav_df=storage.get_nav_df(ins_code), weights=config.analysis.weights)
            latest_date = int(adjusted["date"].iloc[-1])
            storage.save_analysis(
                ins_code,
                latest_date,
                result.verdict,
                result.score,
                {
                    "reasons": result.reasons,
                    "components": result.components,
                    "skipped": result.skipped,
                },
            )
            logger.info(
                "%s: %s (score %.1f) — %s",
                fund.label,
                result.verdict,
                result.score,
                " | ".join(result.reasons[:3]) or "بدون دلیل",
            )
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """Start the scheduler (morning + post-close jobs) and block."""
    config = _prepare(args)
    if getattr(args, "with_web", False):
        import threading

        from fund_monitor.web.app import run_server as run_web_server

        logger.info("Starting web UI at http://%s:%s", config.web.host, config.web.port)
        thread = threading.Thread(target=run_web_server, args=(config,), daemon=True)
        thread.start()
    logger.info("Starting scheduler. Press Ctrl+C to stop.")
    run_forever(config)
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    """Start the local web UI."""
    from fund_monitor.web.app import run_server as run_web_server

    config = _prepare(args)
    logger.info("Serving web UI at http://%s:%s", config.web.host, config.web.port)
    run_web_server(config)
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    """Backtest the combined signal on stored history for every fund."""
    config = _prepare(args)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        resolutions = resolve_all(config, provider, storage, use_cache=True)
        for fund in config.funds:
            res = resolutions[fund.symbol]
            if not res.found or not res.ins_code:
                continue
            df = adjusted_frame(storage, res.ins_code)
            if df.empty:
                logger.warning("No stored prices for %s; run fetch first.", fund.label)
                continue
            bt = config.backtest
            wf = walk_forward(
                df,
                weights=config.analysis.weights,
                nav_df=storage.get_nav_df(res.ins_code),
                client_df=storage.get_client_type_df(res.ins_code),
                start_date=fund.start_date,
                buy_threshold=bt.buy_threshold,
                sell_threshold=bt.sell_threshold,
                step=args.step,
                train_ratio=bt.train_ratio,
                round_trip_cost_pct=bt.round_trip_cost_pct,
                slippage_pct=bt.slippage_pct,
                flow_market_maker_discount=config.flow.market_maker_discount,
                limit_pct=config.analysis.limit_pct,
            )
            logger.info("\n%s", format_walk_forward_report(fund.label, wf))
    return 0


def cmd_check_nav(args: argparse.Namespace) -> int:
    """Validate the NAV proxy and show the computed bubble per fund."""
    config = _prepare(args)
    logger.info("NAV field used: %s", NAV_FIELD)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        resolutions = resolve_all(config, provider, storage, use_cache=True)
        for fund in config.funds:
            res = resolutions[fund.symbol]
            if not res.found or not res.ins_code:
                logger.warning("%s: نماد یافت نشد.", fund.label)
                continue
            df = adjusted_frame(storage, res.ins_code)  # no-trade days dropped
            nav = storage.get_latest_nav(res.ins_code)
            if df.empty:
                logger.warning("%s: داده قیمتی موجود نیست (fetch را اجرا کنید).", fund.label)
                continue
            last_price = float(df.iloc[-1]["close"])
            if nav is None or nav.redeem <= 0:
                logger.warning("%s: NAV موجود نیست؛ حباب قابل محاسبه نیست.", fund.label)
                continue
            bubble = (last_price / nav.redeem - 1.0) * 100.0
            logger.info(
                "%s | قیمت: %s ریال | NAV: %s ریال | حباب: %s | فیلد: %s",
                fund.label,
                format_number(last_price),
                format_number(nav.redeem),
                format_pct(bubble),
                NAV_FIELD,
            )
    logger.info(
        "یادآوری: صندوق‌های اهرمی معمولاً با حباب منفی معامله می‌شوند؛ "
        "سیگنال از حباب نسبی به تاریخ خودش (z-score) استفاده می‌کند، نه مقدار مطلق."
    )
    return 0


def cmd_test_alert(args: argparse.Namespace) -> int:
    """Send a test alert through the configured notifiers and report clearly."""
    config = _prepare(args)
    notifiers = build_notifiers(config)
    if not notifiers:
        logger.error("هیچ اطلاع‌رسانی تنظیم نشده است. alerts.notifiers را بررسی کنید.")
        return 1
    message = (
        "✅ پیام آزمایشی fund_monitor\n"
        "اگر این پیام را می‌بینید، اطلاع‌رسانی درست کار می‌کند."
    )
    failures = 0
    for notifier in notifiers:
        ok = notifier.send(message)
        if ok:
            logger.info("اطلاع‌رسانی «%s» با موفقیت ارسال شد.", notifier.name)
        else:
            failures += 1
            logger.error("ارسال از طریق «%s» ناموفق بود.", notifier.name)
    if failures:
        logger.error(
            "برخی اطلاع‌رسانی‌ها ناموفق بودند. برای تلگرام، اتصال/پروکسی "
            "(alerts.telegram.proxy یا TELEGRAM_PROXY) و توکن/چت‌آیدی را بررسی کنید."
        )
        return 1
    return 0


def _save_bale_env(token: str, chat_ids: list[str]) -> None:
    """Write/update BALE_BOT_TOKEN and BALE_CHAT_IDS in .env (best effort)."""
    path = ".env"
    lines: list[str] = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    updates = {
        "BALE_BOT_TOKEN": token,
        "BALE_CHAT_IDS": ",".join(chat_ids),
    }
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in updates:
            new_lines.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            new_lines.append(line)
    for key, value in updates.items():
        if key not in seen:
            new_lines.append(f"{key}={value}")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(new_lines) + "\n")
    logger.info("Saved Bale credentials to .env")


def cmd_bale_setup(args: argparse.Namespace) -> int:
    """Validate a Bale bot token and discover chat ids via getMe/getUpdates."""
    token = args.token or os.environ.get("BALE_BOT_TOKEN")
    if not token:
        try:
            token = input("Bale bot token (from @botfather in Bale): ").strip()
        except EOFError:
            token = ""
    if not token:
        logger.error("توکن بازوی بله داده نشد. با --token یا متغیر BALE_BOT_TOKEN مقدار بدهید.")
        return 1

    base_url = args.base_url or DEFAULT_BASE_URL
    result = bale_setup(token, base_url=base_url)
    if not result.get("ok"):
        logger.error(
            "اعتبارسنجی توکن ناموفق بود: %s. اتصال اینترنت/آدرس پایه را بررسی کنید.",
            result.get("error"),
        )
        return 1

    bot = result.get("bot") or {}
    logger.info(
        "بازوی بله تأیید شد: @%s (%s)",
        bot.get("username", "?"),
        bot.get("first_name", "?"),
    )
    chat_ids = result.get("chat_ids") or []
    if chat_ids:
        logger.info("شناسه‌های گفتگو یافت‌شده: %s", ", ".join(chat_ids))
        if args.save:
            _save_bale_env(token, chat_ids)
    else:
        logger.info(
            "هیچ شناسه گفتگویی یافت نشد. ابتدا در بله به بازو یک پیام بفرستید، "
            "سپس دوباره bale-setup را اجرا کنید."
        )
    return 0


def _resolve_one(config: Config, storage: Storage, provider: TSETMCProvider, symbol: str) -> str | None:
    resolutions = resolve_all(config, provider, storage, use_cache=True)
    for fund in config.funds:
        if symbol in {fund.symbol, fund.display_name, fund.ins_code}:
            res = resolutions.get(fund.symbol)
            return res.ins_code if res and res.found else None
    res = resolutions.get(symbol)
    return res.ins_code if res and res.found else None


def cmd_position_set(args: argparse.Namespace) -> int:
    """Set an entry (and optional manual stop) for a fund and compute its stops."""
    config = _prepare(args)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        fund = next(
            (f for f in config.funds if args.symbol in {f.symbol, f.display_name, f.ins_code}),
            None,
        )
        if fund is None:
            logger.error("صندوق «%s» یافت نشد.", args.symbol)
            return 1
        ins_code = _resolve_one(config, storage, provider, args.symbol)
        if not ins_code:
            logger.error("insCode برای «%s» یافت نشد.", args.symbol)
            return 1
        df = adjusted_frame(storage, ins_code)
        if df.empty:
            logger.error("داده قیمتی موجود نیست؛ ابتدا fetch را اجرا کنید.")
            return 1
        last_date = int(df["date"].iloc[-1])
        entry_date = (
            parse_date_to_gregorian_int(args.entry_date) if args.entry_date else last_date
        )
        entry_price = float(args.entry_price) if args.entry_price else float(df["adj_close"].iloc[-1])
        position = PositionState(
            ins_code=ins_code,
            entry_date=entry_date,
            entry_price=entry_price,
            manual_stop=args.stop,
            manual_stop_pct=args.stop_pct,
        )
        report = build_stop_report(
            df,
            position=position,
            entry_price=entry_price,
            manual_stop=args.stop,
            manual_stop_pct=args.stop_pct,
            atr_multiplier=config.risk.atr_multiplier,
            swing_lookback=config.risk.swing_lookback,
            percent_stop=config.risk.percent_stop,
            stop_method=config.risk.stop_method,
            trigger_on=config.risk.trigger_on,
        )
        if report.position is not None:
            persist_position(storage, report.position)
        logger.info(
            "ورود %s ثبت شد: قیمت %s، حد ضرر اولیه %s، حد ضرر متحرک %s، حد ضرر فعال %s",
            fund.label,
            format_number(entry_price),
            format_number(report.position.initial_stop if report.position else None),
            format_number(report.trailing_stop),
            format_number(report.active_stop),
        )
    return 0


def cmd_position_clear(args: argparse.Namespace) -> int:
    config = _prepare(args)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        ins_code = _resolve_one(config, storage, provider, args.symbol)
        if not ins_code:
            logger.error("insCode برای «%s» یافت نشد.", args.symbol)
            return 1
        storage.clear_position(ins_code)
        logger.info("موقعیت/حد ضرر «%s» پاک شد.", args.symbol)
    return 0


def cmd_position_show(args: argparse.Namespace) -> int:
    config = _prepare(args)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        fund = next(
            (f for f in config.funds if args.symbol in {f.symbol, f.display_name, f.ins_code}),
            None,
        )
        ins_code = _resolve_one(config, storage, provider, args.symbol)
        if not fund or not ins_code:
            logger.error("صندوق «%s» یافت نشد.", args.symbol)
            return 1
        df = adjusted_frame(storage, ins_code)
        if df.empty:
            logger.error("داده قیمتی موجود نیست.")
            return 1
        position = _position_from_row(storage.get_position(ins_code), ins_code)
        report = build_stop_report(
            df,
            position=position,
            entry_price=fund.entry_price,
            manual_stop=fund.manual_stop,
            manual_stop_pct=fund.manual_stop_pct,
            atr_multiplier=config.risk.atr_multiplier,
            swing_lookback=config.risk.swing_lookback,
            percent_stop=config.risk.percent_stop,
            stop_method=config.risk.stop_method,
            trigger_on=config.risk.trigger_on,
        )
        if report.position is not None:
            persist_position(storage, report.position)
        logger.info(
            "%s | قیمت %s | ورود %s | حد ضرر اولیه %s | متحرک %s | فعال %s | فعال‌شده=%s",
            fund.label,
            format_number(report.current_price),
            format_number(position.entry_price),
            format_number(report.position.initial_stop if report.position else None),
            format_number(report.trailing_stop),
            format_number(report.active_stop),
            report.triggered,
        )
        for level in report.suggested:
            logger.info(
                "  پیشنهادی %s: %s%s",
                level.method,
                format_number(level.price),
                " (غیرفعال)" if level.informational else "",
            )
    return 0


def cmd_weekly(args: argparse.Namespace) -> int:
    """Send the weekly summary now (flow ranking + returns + verdicts)."""
    config = _prepare(args)
    ok = run_weekly(config)
    return 0 if ok else 1


def cmd_rs(args: argparse.Namespace) -> int:
    """Rank funds by relative strength (20/60-day return vs peers)."""
    config = _prepare(args)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        resolutions = resolve_all(config, provider, storage, use_cache=True)
        rows = []
        for fund in config.funds:
            res = resolutions[fund.symbol]
            if not res.found or not res.ins_code:
                continue
            df = adjusted_frame(storage, res.ins_code)
            if df.empty:
                continue
            close = df["adj_close"]
            r20 = float(close.iloc[-1] / close.iloc[-21] - 1) * 100 if len(close) > 21 else None
            r60 = float(close.iloc[-1] / close.iloc[-61] - 1) * 100 if len(close) > 61 else None
            rows.append((fund.label, r20, r60))
        rows.sort(key=lambda r: r[1] if r[1] is not None else -1e9, reverse=True)
        logger.info("— قدرت نسبی بین صندوق‌ها (بازده ۲۰/۶۰ روزه) —")
        for rank, (label, r20, r60) in enumerate(rows, 1):
            logger.info(
                "%d. %s | ۲۰ روزه: %s | ۶۰ روزه: %s",
                rank,
                label,
                format_pct(r20) if r20 is not None else "-",
                format_pct(r60) if r60 is not None else "-",
            )
    return 0


def cmd_funds_list(args: argparse.Namespace) -> int:
    """List tracked funds with status, last data date and flow-row count."""
    config = _prepare(args)
    with Storage(config.app.database_path) as storage:
        refresh_config(config, storage)
        repo = FundRepository(storage)
        funds = repo.list_all()
        if not funds:
            logger.info("هیچ صندوقی ثبت نشده است.")
            return 0
        for fund in funds:
            last = storage.get_max_price_date(fund.ins_code) if fund.ins_code else None
            ct = storage.count_client_type(fund.ins_code) if fund.ins_code else 0
            logger.info(
                "%s | %s | insCode=%s | %s | آخرین داده=%s | client_type=%d",
                fund.symbol,
                fund.label,
                fund.ins_code or "-",
                "فعال" if fund.active else "غیرفعال",
                last or "-",
                ct,
            )
    return 0


def cmd_funds_add(args: argparse.Namespace) -> int:
    """Add a fund (resolve insCode, validate, persist to SQLite)."""
    config = _prepare(args)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        repo = FundRepository(storage)
        if repo.get(args.symbol) is not None:
            logger.warning("صندوق «%s» قبلاً ثبت شده است.", args.symbol)
            return 1

        if args.ins_code:
            ins_code, ticker = args.ins_code, args.symbol
        else:
            res = resolve_symbol(provider, storage, args.symbol)
            if not res.found or not res.ins_code:
                logger.error("نماد «%s» یافت نشد.", args.symbol)
                return 1
            if res.ambiguous:
                logger.warning("نماد «%s» مبهم است؛ یکی را با --ins-code انتخاب کنید:", args.symbol)
                for candidate in res.candidates[:10]:
                    logger.info("  %s | %s | %s", candidate.ticker, candidate.ins_code, candidate.name)
                return 1
            ins_code, ticker = res.ins_code, res.ticker or args.symbol

        fund = FundConfig(
            symbol=ticker,
            display_name=args.symbol,
            ins_code=ins_code,
            start_date=args.start_date or today_jalali(),
            thresholds=[args.down, args.up],
            up_threshold_pct=args.up,
            down_threshold_pct=args.down,
            manual_stop_pct=args.stop_pct,
            active=True,
        )
        repo.add(fund)
        logger.info(
            "صندوق «%s» (%s) اضافه شد. برای دریافت داده `fund-monitor fetch` را اجرا کنید.",
            ticker,
            ins_code,
        )
    return 0


def cmd_funds_remove(args: argparse.Namespace) -> int:
    """Remove a fund (soft delete by default; --purge deletes its data)."""
    config = _prepare(args)
    with Storage(config.app.database_path) as storage:
        refresh_config(config, storage)
        repo = FundRepository(storage)
        if not repo.remove(args.symbol, purge=args.purge):
            logger.warning("صندوق «%s» یافت نشد.", args.symbol)
            return 1
        logger.info(
            "صندوق «%s» %s شد.", args.symbol, "حذف کامل" if args.purge else "غیرفعال (تاریخچه حفظ شد)"
        )
    return 0


def _cmd_funds_toggle(args: argparse.Namespace, active: bool) -> int:
    config = _prepare(args)
    with Storage(config.app.database_path) as storage:
        refresh_config(config, storage)
        repo = FundRepository(storage)
        if not repo.set_active(args.symbol, active):
            logger.warning("صندوق «%s» یافت نشد.", args.symbol)
            return 1
        logger.info("صندوق «%s» %s شد.", args.symbol, "فعال" if active else "غیرفعال")
    return 0


def cmd_funds_enable(args: argparse.Namespace) -> int:
    return _cmd_funds_toggle(args, True)


def cmd_funds_disable(args: argparse.Namespace) -> int:
    return _cmd_funds_toggle(args, False)


def cmd_funds_discover(args: argparse.Namespace) -> int:
    """Find leveraged funds (name contains «اهرمی») not yet tracked."""
    config = _prepare(args)
    with Storage(config.app.database_path) as storage, TSETMCProvider(config.api) as provider:
        refresh_config(config, storage)
        repo = FundRepository(storage)
        tracked_codes = {f.ins_code for f in repo.list_all() if f.ins_code}
        tracked_symbols = {normalize(f.symbol) for f in repo.list_all()}

        results = provider.search_instruments("اهرم")
        seen: set[str] = set()
        candidates = []
        for item in results:
            if item.ins_code in seen:
                continue
            if "اهرمی" in normalize(item.name) and item.flow in (1, 2):
                seen.add(item.ins_code)
                candidates.append(item)
        if not candidates:
            logger.info("صندوق اهرمی جدیدی یافت نشد.")
            return 0

        for item in candidates:
            is_tracked = item.ins_code in tracked_codes or normalize(item.ticker) in tracked_symbols
            price = None
            if not is_tracked:
                quote = provider.get_last_price(item.ins_code)
                price = quote.last if quote else None
            df = storage.get_prices_df(item.ins_code)
            avg_value = None
            if not df.empty and "value" in df.columns:
                traded = df[df["volume"].fillna(0) > 0]  # closures / halts are not trading days
                avg_value = float(traded["value"].tail(20).mean()) if not traded.empty else None
            logger.info(
                "%s | %s | %s | قیمت=%s | میانگین ارزش=%s | %s",
                item.ticker,
                item.ins_code,
                item.name,
                format_number(price) if price else "-",
                format_number(avg_value) if avg_value else "-",
                "قبلاً ثبت شده" if is_tracked else "جدید",
            )
    return 0


def cmd_funds_export(args: argparse.Namespace) -> int:
    """Write the current fund list from SQLite back to config.yaml."""
    config = _prepare(args)
    path = args.config or os.environ.get("FUND_MONITOR_CONFIG", "config.yaml")
    with Storage(config.app.database_path) as storage:
        refresh_config(config, storage)
        repo = FundRepository(storage)
        funds = repo.list_all()

    data: dict = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    data["funds"] = [
        {
            "symbol": f.symbol,
            "display_name": f.label,
            "ins_code": f.ins_code,
            "start_date": f.start_date,
            "thresholds": f.thresholds,
            "up_threshold_pct": f.up_threshold_pct,
            "down_threshold_pct": f.down_threshold_pct,
            "manual_stop": f.manual_stop,
            "manual_stop_pct": f.manual_stop_pct,
            "entry_price": f.entry_price,
        }
        for f in funds
    ]
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(data, fh, allow_unicode=True, sort_keys=False)
    logger.info("%d صندوق در %s نوشته شد.", len(funds), path)
    return 0


def _agent_store(config: Config):
    from fund_monitor.agent.config import seed_agent_settings_from_config
    from fund_monitor.agent.store import AgentStore

    store = AgentStore(config.app.database_path)
    seed_agent_settings_from_config(store, config)
    return store


def _date_arg_to_iso(value: str | None) -> str | None:
    if not value:
        return None
    greg = parse_date_to_gregorian_int(value)
    return f"{greg // 10000:04d}-{(greg // 100) % 100:02d}-{greg % 100:02d}"


def cmd_agent_run_once(args: argparse.Namespace) -> int:
    from fund_monitor.agent.scheduler import run_agent_cycle

    config = _prepare(args)
    result = run_agent_cycle(config, dry_run=args.dry_run)
    logger.info(
        "Agent cycle: skipped=%s trades=%d decisions=%d",
        result.get("skipped"), len(result.get("trades", [])), len(result.get("decisions", [])),
    )
    for d in result.get("decisions", []):
        logger.info("  %s: %s qty=%s veto=%s", d["symbol"], d["action"], d["quantity"], d["vetoed"])
    return 0


def cmd_agent_run(args: argparse.Namespace) -> int:
    from fund_monitor.agent.scheduler import run_forever as agent_run_forever

    config = _prepare(args)
    logger.info("Starting agent scheduler (paper trading only).")
    agent_run_forever(config)
    return 0


def cmd_agent_status(args: argparse.Namespace) -> int:
    from fund_monitor.agent.broker import PaperBroker
    from fund_monitor.agent.calendar import market_state
    from fund_monitor.agent.config import load_agent_config
    from fund_monitor.calendar_utils import holidays

    config = _prepare(args)
    with _agent_store(config) as store:
        cfg = load_agent_config(store)
        broker = PaperBroker(store, cfg)
        positions = broker.positions()
        prices = {p["ins_code"]: p["avg_cost"] for p in positions}
        logger.info(
            "Agent: enabled=%s mode=%s interval=%dm market=%s",
            cfg.enabled, cfg.mode, cfg.interval_minutes, market_state(cfg, holidays(config)),
        )
        logger.info("Cash: %s | Equity: %s | Positions: %d",
                    format_number(broker.cash()), format_number(broker.equity(prices)), len(positions))
        for p in positions:
            logger.info("  %s qty=%s avg=%s stop=%s", p["symbol"], p["quantity"], p["avg_cost"], p["stop_price"])
    return 0


def cmd_agent_reset_wallet(args: argparse.Namespace) -> int:
    from fund_monitor.agent.broker import DEFAULT_INITIAL_RIAL, PaperBroker
    from fund_monitor.agent.config import load_agent_config
    from fund_monitor.agent.money import parse_amount_to_rial

    config = _prepare(args)
    amount = parse_amount_to_rial(args.amount) if args.amount else DEFAULT_INITIAL_RIAL
    with _agent_store(config) as store:
        broker = PaperBroker(store, load_agent_config(store))
        broker.reset(amount)
        logger.info("Wallet reset to %s rial.", format_number(amount))
    return 0


def cmd_agent_report(args: argparse.Namespace) -> int:
    from fund_monitor.agent.config import load_agent_config
    from fund_monitor.agent.llm import build_llm
    from fund_monitor.agent.reports import generate_report
    from fund_monitor.agent.skills import build_skills_prompt, get_enabled_skills

    config = _prepare(args)
    from_ts = _date_arg_to_iso(args.from_date)
    to_ts = _date_arg_to_iso(args.to_date)
    with _agent_store(config) as store:
        cfg = load_agent_config(store)
        llm = build_llm(cfg) if cfg.mode == "llm" and cfg.api_key else None
        try:
            report = generate_report(
                store, store.default_session_id, cfg, llm,
                from_ts=from_ts, to_ts=to_ts,
                skills_prompt=build_skills_prompt(get_enabled_skills(store)),
            )
        finally:
            if llm is not None:
                llm.close()
    logger.info("\n%s", report["analysis"])
    return 0


def cmd_agent_simulate(args: argparse.Namespace) -> int:
    from fund_monitor.agent.config import load_agent_config
    from fund_monitor.agent.simulate import simulate, simulate_daily

    config = _prepare(args)
    with _agent_store(config) as store:
        cfg = load_agent_config(store)
    # Per-run overrides (the stored settings are not changed).
    if args.trailing_atr_mult is not None:
        cfg.trailing_atr_mult = float(args.trailing_atr_mult)
    if args.stop_basis:
        cfg.stop_basis = args.stop_basis
    funds = [f.strip() for f in args.funds.split(",") if f.strip()] if args.funds else None
    if args.from_date or args.to_date:
        if not (args.from_date and args.to_date):
            logger.error("--from and --to must be given together.")
            return 2
        result = simulate(
            config, cfg,
            date_from=parse_date_to_gregorian_int(args.from_date),
            date_to=parse_date_to_gregorian_int(args.to_date),
            capital_toman=args.capital, funds=funds, step=args.step,
            drop_skill_rules=tuple(args.drop_skill_rule or ()),
        )
    else:
        result = simulate_daily(
            config, cfg, max_bars=args.bars, step=args.step, capital_toman=args.capital,
        )
    if result.get("error"):
        logger.error("Simulation failed: %s (funnel=%s)", result["error"], result.get("funnel"))
        return 1
    _print_simulation(result, diagnose=args.diagnose)
    return 0


def _print_simulation(result: dict, *, diagnose: bool) -> None:
    rial = 10.0
    print(f"Session: {result['session']}  ({result['date_from_jalali']} .. {result['date_to_jalali']}, "
          f"{result['trading_days']} trading days, funds: {', '.join(result['funds'])})")
    print("Summary:")
    tb = result.get("trend_baseline") or {}
    pf = result["profit_factor"]
    rows = [
        ("strategy return %", f"{result['return_pct']:.2f}"),
        ("equal-weight buy & hold %", f"{result['buy_and_hold']['equal_weight_pct']:.2f}"),
        ("trend-filter baseline % (close>EMA50)", f"{tb.get('equal_weight_pct', 0):.2f}"),
        ("max drawdown % (strategy)", f"{result['max_drawdown']:.2f}"),
        ("max drawdown % (trend baseline)", f"{tb.get('max_drawdown_pct', 0):.2f}"),
        ("avg invested %", f"{result.get('avg_invested_pct', 0):.1f}"),
        ("trades (fills) / closed", f"{result['trades']} / {result.get('closed_trades', 0)}"),
        ("profit factor", f"{pf:.2f}" if isinstance(pf, (int, float)) else "n/a (no losing trade)"),
        ("win rate %", f"{result['win_rate']:.1f}"),
        ("avg win / avg loss (toman)", f"{result.get('avg_win_toman', 0):,.0f} / {result.get('avg_loss_toman', 0):,.0f}"),
        ("fees (toman)", f"{result['fees'] / rial:,.0f}"),
        ("equity (toman)", f"{result['equity_rial'] / rial:,.0f}"),
    ]
    for key, value in rows:
        print(f"  {key:<40} {value}")
    cmp_ = result.get("comparison")
    if cmp_:
        print("Comparison (same costs; open positions valued at the last close net of the sell fee):")
        print(f"  {'':<22}{'return %':>10}{'max DD %':>10}{'avg inv %':>11}{'trades':>8}{'PF':>7}{'fees (toman)':>15}")
        for label, key in (("strategy", "strategy"), ("equal-weight B&H", "buy_and_hold"),
                           ("trend baseline", "trend_baseline")):
            r = cmp_[key]
            pfv = f"{r['profit_factor']:.2f}" if isinstance(r.get("profit_factor"), (int, float)) else "n/a"
            print(f"  {label:<22}{r['return_pct']:>10.2f}{r['max_drawdown_pct']:>10.2f}"
                  f"{r['avg_invested_pct']:>11.1f}{r['trades']:>8d}{pfv:>7}{r['fees_rial'] / rial:>15,.0f}")
    print("Buy & hold / trend baseline per fund (%):")
    for sym, pct in result["buy_and_hold"]["per_fund_pct"].items():
        print(f"  {sym:<16} B&H {pct:8.2f}   trend {tb.get('per_fund_pct', {}).get(sym, float('nan')):8.2f}")
    if result.get("target_rules"):
        print("Rules: " + " | ".join(f"{k}: {v}" for k, v in result["target_rules"].items()))
    print("Decision funnel:")
    for key, count in result["funnel"].items():
        print(f"  {count:6d}  {key}")
    if diagnose:
        print("First 20 trades:")
        for t in result["trade_list"][:20]:
            print(f"  {t['ts']}  {t['side']:<4} {t['symbol']:<12} qty={t['quantity']:>10,.0f} "
                  f"price={t['price']:>9,.0f} fee={t['fee']:>9,.0f} pnl={t['realized_pnl']:>12,.0f}  {t['reason']}")
        if result.get("stop_examples"):
            print("Stop fills (first 10):")
            for e in result["stop_examples"][:10]:
                fill = f"{e['fill']:,.0f}" if e["fill"] else "-"
                print(f"  {gregorian_int_to_jalali(e['date'])} {e['fund']:<12} stop={e['stop']:,.0f} "
                      f"open={e['open']:,.0f} low={e['low']:,.0f} fill={fill}  ({e['kind']})")
        if result.get("notes"):
            print("No-fill / stop notes (first 20):")
            for n in result["notes"][:20]:
                print(f"  {gregorian_int_to_jalali(n['date'])} {n['fund']} {n.get('side', '')} {n['event']}")


def cmd_live_refresh(args: argparse.Namespace) -> int:
    from fund_monitor.live.scheduler import run_live_refresh

    config = _prepare(args)
    result = run_live_refresh(config)
    logger.info(
        "Live refresh: skipped=%s funds=%d",
        result.get("skipped"), result.get("funds", 0),
    )
    return 0


def cmd_live_run(args: argparse.Namespace) -> int:
    from fund_monitor.live.scheduler import run_forever as live_run_forever

    config = _prepare(args)
    if getattr(args, "with_web", False):
        import threading

        from fund_monitor.web.app import run_server as run_web_server

        logger.info("Starting web UI at http://%s:%s", config.web.host, config.web.port)
        threading.Thread(target=run_web_server, args=(config,), daemon=True).start()
    logger.info("Starting live dashboard scheduler (1-minute refresh).")
    live_run_forever(config)
    return 0


def cmd_live_status(args: argparse.Namespace) -> int:
    from fund_monitor.live.store import LiveStore

    config = _prepare(args)
    with LiveStore(config.app.database_path) as live_store:
        settings = live_store.get_settings()
        analyses = live_store.all_analysis()
        states = live_store.all_states()
        logger.info(
            "Live: interval=%dm ai_interval=%dm cached_funds=%d",
            live_store.interval_minutes(),
            int(settings.get("ai_interval_minutes", 15) or 15),
            len(analyses),
        )
        for symbol, payload in analyses.items():
            combined = payload.get("combined") or {}
            st = states.get(symbol, {})
            logger.info(
                "  %s: %s score=%s stale=%s last=%s",
                symbol, combined.get("verdict"), combined.get("score"),
                bool(payload.get("stale") or st.get("stale")), st.get("last_success_ts"),
            )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fund-monitor",
        description="Monitor Iranian leveraged funds on TSETMC.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to config.yaml (default: config.yaml or $FUND_MONITOR_CONFIG).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create the database and resolve symbols.")
    p_init.set_defaults(func=cmd_init)

    p_fetch = sub.add_parser("fetch", help="Fetch and store missing market data.")
    p_fetch.add_argument(
        "--flow-days",
        type=int,
        default=None,
        help="Backfill N trading days of client-type (flow) data (default: config).",
    )
    p_fetch.set_defaults(func=cmd_fetch)

    p_bf = sub.add_parser(
        "backfill",
        help="Download every fund's FULL daily history since its first trading day + the TSE total index.",
    )
    p_bf.add_argument("--since-inception", action="store_true", help="Full history (required).")
    p_bf.add_argument("--no-index", action="store_true", help="Skip the TSE total index.")
    p_bf.add_argument("--index-ins-code", default=None,
                      help="Use this insCode for شاخص کل instead of finding it by name.")
    p_bf.set_defaults(func=cmd_backfill)

    p_ai = sub.add_parser("ai-analyze", help="AI analysis of one fund (latest close); prints the diagnosis line.")
    p_ai.add_argument("fund", help="Fund symbol, e.g. اهرم")
    p_ai.set_defaults(func=cmd_ai_analyze)

    p_bv = sub.add_parser(
        "backtest-variants",
        help="Compare strategy variants V0-V6 (full history + both halves) and set the default.",
    )
    p_bv.add_argument("--skip-v6", action="store_true", help="Skip V6 (the slow full agent replay).")
    p_bv.add_argument("--out-dir", default="reports", help="Where to write the chart, Markdown and JSON.")
    p_bv.add_argument("--no-apply", action="store_true", help="Only report; do not change the agent mode.")
    p_bv.set_defaults(func=cmd_backtest_variants)

    p_upd = sub.add_parser(
        "update-all",
        help="Budgeted refresh of all funds (daily, NAV, flow, live state, band, adjustments).",
    )
    p_upd.add_argument("--budget", type=int, default=60, help="Max HTTP requests (default 60).")
    p_upd.add_argument("--force", action="store_true",
                       help="Re-download daily history and re-check adjustments even if up to date.")
    p_upd.set_defaults(func=cmd_update_all)
    p_upd2 = sub.add_parser("update", help="Same as update-all.")
    p_upd2.add_argument("--budget", type=int, default=60, help="Max HTTP requests (default 60).")
    p_upd2.add_argument("--force", action="store_true",
                        help="Re-download daily history and re-check adjustments even if up to date.")
    p_upd2.set_defaults(func=cmd_update_all)

    p_check = sub.add_parser("check", help="Evaluate percent-change thresholds and alert.")
    p_check.set_defaults(func=cmd_check)

    p_analyze = sub.add_parser("analyze", help="Run technical analysis on stored data.")
    p_analyze.set_defaults(func=cmd_analyze)

    p_run = sub.add_parser("run", help="Start the scheduler (morning + post-close jobs).")
    p_run.add_argument("--with-web", action="store_true", help="Also start the local web UI.")
    p_run.set_defaults(func=cmd_run)

    p_web = sub.add_parser("web", help="Start the local web UI.")
    p_web.set_defaults(func=cmd_web)

    p_backtest = sub.add_parser("backtest", help="Walk-forward backtest with costs.")
    p_backtest.add_argument("--step", type=int, default=1, help="Recompute the signal every N bars.")
    p_backtest.set_defaults(func=cmd_backtest)

    p_nav = sub.add_parser("check-nav", help="Validate NAV proxy and show bubble per fund.")
    p_nav.set_defaults(func=cmd_check_nav)

    p_test = sub.add_parser("test-alert", help="Send a test alert via configured notifiers.")
    p_test.set_defaults(func=cmd_test_alert)

    p_flow = sub.add_parser("flow", help="Show money-flow verdict and cross-fund ranking.")
    p_flow.set_defaults(func=cmd_flow)

    p_rs = sub.add_parser("rs", help="Rank funds by relative strength (20/60-day return).")
    p_rs.set_defaults(func=cmd_rs)

    p_weekly = sub.add_parser("weekly", help="Send the weekly summary now.")
    p_weekly.set_defaults(func=cmd_weekly)

    p_bale = sub.add_parser("bale-setup", help="Validate a Bale bot token and find chat ids.")
    p_bale.add_argument("--token", default=None, help="Bale bot token (else BALE_BOT_TOKEN/prompt).")
    p_bale.add_argument("--base-url", default=None, help="Override Bale API base URL.")
    p_bale.add_argument("--save", action="store_true", help="Save token/chat ids to .env.")
    p_bale.set_defaults(func=cmd_bale_setup)

    p_funds = sub.add_parser("funds", help="Manage the tracked fund list (SQLite).")
    funds_sub = p_funds.add_subparsers(dest="funds_cmd", required=True)

    p_fl = funds_sub.add_parser("list", help="List tracked funds.")
    p_fl.set_defaults(func=cmd_funds_list)

    p_fa = funds_sub.add_parser("add", help="Add a fund.")
    p_fa.add_argument("symbol")
    p_fa.add_argument("--start-date", default=None)
    p_fa.add_argument("--up", type=float, default=20.0)
    p_fa.add_argument("--down", type=float, default=-20.0)
    p_fa.add_argument("--stop-pct", type=float, default=None)
    p_fa.add_argument("--ins-code", default=None)
    p_fa.set_defaults(func=cmd_funds_add)

    p_fr = funds_sub.add_parser("remove", help="Remove a fund (soft delete).")
    p_fr.add_argument("symbol")
    p_fr.add_argument("--purge", action="store_true", help="Also delete stored data.")
    p_fr.set_defaults(func=cmd_funds_remove)

    p_fe = funds_sub.add_parser("enable", help="Enable a fund.")
    p_fe.add_argument("symbol")
    p_fe.set_defaults(func=cmd_funds_enable)

    p_fd = funds_sub.add_parser("disable", help="Disable a fund.")
    p_fd.add_argument("symbol")
    p_fd.set_defaults(func=cmd_funds_disable)

    p_fi = funds_sub.add_parser("discover", help="Find leveraged funds not yet tracked.")
    p_fi.set_defaults(func=cmd_funds_discover)

    p_fx = funds_sub.add_parser("export", help="Write the fund list back to config.yaml.")
    p_fx.set_defaults(func=cmd_funds_export)

    p_live = sub.add_parser("live", help="Live dashboard (1-minute refresh, no charts).")
    live_sub = p_live.add_subparsers(dest="live_cmd", required=True)
    p_lr = live_sub.add_parser("refresh", help="Run one live refresh now.")
    p_lr.set_defaults(func=cmd_live_refresh)
    p_lrun = live_sub.add_parser("run", help="Start the live refresh scheduler.")
    p_lrun.add_argument("--with-web", action="store_true", help="Also start the web UI.")
    p_lrun.set_defaults(func=cmd_live_run)
    p_ls = live_sub.add_parser("status", help="Show cached live analysis status.")
    p_ls.set_defaults(func=cmd_live_status)

    p_agent = sub.add_parser("agent", help="Paper-trading AI agent (no real orders).")
    agent_sub = p_agent.add_subparsers(dest="agent_cmd", required=True)

    p_ar = agent_sub.add_parser("run-once", help="Run one agent cycle now.")
    p_ar.add_argument("--dry-run", action="store_true", help="Propose decisions without executing.")
    p_ar.set_defaults(func=cmd_agent_run_once)

    p_arun = agent_sub.add_parser("run", help="Start the agent scheduler.")
    p_arun.set_defaults(func=cmd_agent_run)

    p_as = agent_sub.add_parser("status", help="Show wallet/positions.")
    p_as.set_defaults(func=cmd_agent_status)

    p_aw = agent_sub.add_parser("reset-wallet", help="Reset the virtual wallet.")
    p_aw.add_argument("--amount", default=None, help="Initial capital in Toman.")
    p_aw.set_defaults(func=cmd_agent_reset_wallet)

    p_arep = agent_sub.add_parser("report", help="Generate a performance report.")
    p_arep.add_argument("--from", dest="from_date", default=None, help="Jalali/Gregorian date.")
    p_arep.add_argument("--to", dest="to_date", default=None, help="Jalali/Gregorian date.")
    p_arep.set_defaults(func=cmd_agent_report)

    p_asim = agent_sub.add_parser(
        "simulate", help="Paper-trading simulation: decide at the close, fill at the next open."
    )
    p_asim.add_argument("--bars", type=int, default=120,
                        help="Last N trading days (used when --from/--to are not given).")
    p_asim.add_argument("--from", dest="from_date", default=None, help="Jalali date, e.g. 1405-06-01.")
    p_asim.add_argument("--to", dest="to_date", default=None, help="Jalali date, e.g. 1405-08-20.")
    p_asim.add_argument("--capital", type=float, default=100_000_000, help="Starting capital in Toman.")
    p_asim.add_argument("--funds", default=None, help="Comma-separated symbols (default: all).")
    p_asim.add_argument("--step", type=int, default=1, help="Decide every N trading days.")
    p_asim.add_argument("--drop-skill-rule", action="append", default=None,
                        help="What-if: ignore this skill rule (e.g. min_confidence) for this run only.")
    p_asim.add_argument("--trailing-atr-mult", type=float, default=None,
                        help="Trailing stop multiple k in highest close - k x ATR14 (default: setting, 3).")
    p_asim.add_argument("--stop-basis", choices=["close", "touch"], default=None,
                        help="close: close < stop sells at the next open (default); touch: intraday low.")
    p_asim.add_argument("--diagnose", action="store_true",
                        help="Also print the first 20 trades and no-fill notes.")
    p_asim.set_defaults(func=cmd_agent_simulate)

    p_pos = sub.add_parser("position", help="Manage entry and stop-loss for a fund.")
    pos_sub = p_pos.add_subparsers(dest="position_cmd", required=True)
    p_ps = pos_sub.add_parser("set", help="Set entry price/date and optional manual stop.")
    p_ps.add_argument("symbol")
    p_ps.add_argument("--entry-price", type=float, default=None)
    p_ps.add_argument("--entry-date", default=None, help="Jalali or Gregorian date.")
    p_ps.add_argument("--stop", type=float, default=None, help="Manual stop price.")
    p_ps.add_argument("--stop-pct", type=float, default=None, help="Manual stop %% below entry.")
    p_ps.set_defaults(func=cmd_position_set)
    p_pc = pos_sub.add_parser("clear", help="Clear the position/stop.")
    p_pc.add_argument("symbol")
    p_pc.set_defaults(func=cmd_position_clear)
    p_ph = pos_sub.add_parser("show", help="Show stops for a fund.")
    p_ph.add_argument("symbol")
    p_ph.set_defaults(func=cmd_position_show)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (ValueError, KeyError, RuntimeError, OSError) as exc:
        logger.exception("Unhandled error: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
