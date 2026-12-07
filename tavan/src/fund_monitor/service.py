"""Service layer: assemble report data from storage for CLI, scheduler and web."""
from __future__ import annotations

import pandas as pd

from fund_monitor.analysis.flow import analyze_flow
from fund_monitor.analysis.signals import analyze
from fund_monitor.calendar_utils import is_stale
from fund_monitor.config import Config, FundConfig
from fund_monitor.data.quality import build_adjusted_frame
from fund_monitor.data.storage import Storage
from fund_monitor.reports import FundReportData, build_fund_report_data
from fund_monitor.risk.stoploss import build_stop_report
from fund_monitor.text import format_pct
from fund_monitor.tracking.pct_alerts import (
    compute_pct_change,
    record_base_price,
    resolve_thresholds,
)
from fund_monitor.tracking.stop_alerts import _position_from_row, persist_position


def adjusted_frame(storage: Storage, ins_code: str, *, drop_no_trade: bool = True) -> pd.DataFrame:
    """Return the adjusted OHLCV frame for a fund (empty if no data).

    ``drop_no_trade`` (default) removes days without trades (market closures and
    symbol halts are stored as ``volume == 0`` rows, often with open/high/low = 0).
    They are not real sessions, so indicators (ATR, RSI, EMA), returns, charts and
    the simulation must not see them. Raw rows stay in storage; data-quality
    reporting reads them from ``storage.get_prices_df``.
    """
    df = storage.get_prices_df(ins_code)
    if df.empty:
        return df
    adjusted = build_adjusted_frame(
        df,
        storage.get_adjustments(ins_code),
        storage.get_share_changes(ins_code),
    )
    if drop_no_trade and "volume" in adjusted.columns:
        adjusted = adjusted[adjusted["volume"].fillna(0) > 0].reset_index(drop=True)
    return adjusted


def _active_alerts(pct: float | None, thresholds: list[float]) -> list[str]:
    if pct is None:
        return []
    alerts: list[str] = []
    for threshold in thresholds:
        crossed = pct >= threshold if threshold >= 0 else pct <= threshold
        if crossed:
            direction = "افزایش" if threshold >= 0 else "کاهش"
            alerts.append(f"{direction} فراتر از {format_pct(threshold)}")
    return alerts


def build_report_data(
    config: Config,
    storage: Storage,
    fund: FundConfig,
    ins_code: str,
) -> FundReportData | None:
    """Build a ``FundReportData`` for one fund from stored data."""
    df = adjusted_frame(storage, ins_code)
    if df.empty:
        return None

    last = df.iloc[-1]
    last_price = float(last["adj_close"])
    last_date = int(last["date"])
    # Daily change = close / priceYesterday (TSETMC's own previous close, adjusted like
    # the bar); the previous stored row is only a fallback.
    daily_change_pct: float | None = None
    prev_close = 0.0
    if "prev_close" in df.columns and pd.notna(last.get("prev_close")) and float(last["prev_close"]) > 0:
        factor = float(last["adj_factor"]) if "adj_factor" in df.columns and pd.notna(last["adj_factor"]) else 1.0
        prev_close = float(last["prev_close"]) * factor
    elif len(df) >= 2:
        prev_close = float(df.iloc[-2]["adj_close"])
    if prev_close > 0:
        daily_change_pct = (last_price / prev_close - 1.0) * 100.0

    # NAV valid on the day of the close (not a newer NAV): header bubble and the
    # bubble section share one as_of.
    nav_row = storage.get_latest_nav(ins_code, on_or_before=last_date)
    nav = nav_row.redeem if nav_row is not None else None

    snapshot = compute_pct_change(df, fund.start_date)
    if snapshot is not None:
        snapshot.ins_code = ins_code
        record_base_price(storage, snapshot)

    analysis = fund_signal(
        df, storage.get_nav_df(ins_code), storage.get_client_type_df(ins_code), fund, config
    )

    position = _position_from_row(storage.get_position(ins_code), ins_code)
    stops = build_stop_report(
        df,
        current_price=last_price,
        position=position,
        entry_price=fund.entry_price,
        manual_stop=fund.manual_stop,
        manual_stop_pct=fund.manual_stop_pct,
        atr_multiplier=config.risk.atr_multiplier,
        swing_lookback=config.risk.swing_lookback,
        percent_stop=config.risk.percent_stop,
        stop_method=config.risk.stop_method,
        trigger_on=config.risk.trigger_on,
        capital=config.risk.capital,
        risk_per_trade_pct=config.risk.risk_per_trade_pct,
    )
    if stops.position is not None:
        persist_position(storage, stops.position)

    active_alerts = _active_alerts(
        snapshot.pct_change if snapshot else None, resolve_thresholds(fund)
    )

    flow = analyze_flow(
        storage.get_client_type_df(ins_code),
        df,
        window=config.flow.window,
        zscore_window=config.flow.zscore_window,
        divergence_window=config.flow.divergence_window,
        market_maker_discount=config.flow.market_maker_discount,
    )

    regime_name = (analysis.indicators.get("regime") or {}).get("regime")
    flow_label = flow.label if flow.available else None
    previous = storage.get_previous_snapshot(ins_code, last_date)
    storage.save_snapshot(
        ins_code, last_date, analysis.verdict, flow_label, regime_name, analysis.score
    )

    return build_fund_report_data(
        fund,
        last_price=last_price,
        last_date=last_date,
        daily_change_pct=daily_change_pct,
        nav=nav,
        pct_snapshot=snapshot,
        analysis=analysis,
        stops=stops,
        active_alerts=active_alerts,
        flow=flow,
        previous=previous,
        stale=is_stale(storage, ins_code, config),
    )


def build_all_reports(
    config: Config,
    storage: Storage,
    resolutions: dict[str, str],
) -> list[FundReportData]:
    """Build reports for every fund that has a resolved insCode."""
    reports: list[FundReportData] = []
    for fund in config.funds:
        ins_code = resolutions.get(fund.symbol)
        if not ins_code:
            continue
        data = build_report_data(config, storage, fund, ins_code)
        if data is not None:
            reports.append(data)
    return reports


def fund_signal(
    df: pd.DataFrame,
    nav_df: pd.DataFrame | None,
    client_df: pd.DataFrame | None,
    fund: FundConfig,
    config: Config,
):
    """THE combined score + verdict. The detail page, the agent, the live board and the
    simulation all call this one function with the same parameters, so "امتیاز" is the
    same number everywhere for the same as_of (the last row of ``df``)."""
    return analyze(
        df,
        nav_df=nav_df,
        client_df=client_df,
        weights=config.analysis.weights,
        flow_window=config.flow.window,
        flow_zscore_window=config.flow.zscore_window,
        flow_divergence_window=config.flow.divergence_window,
        flow_market_maker_discount=config.flow.market_maker_discount,
        limit_pct=config.analysis.limit_pct,
        start_date=fund.start_date,
    )
