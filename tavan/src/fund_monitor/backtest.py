"""Backtest of the combined signal with realistic execution.

Execution model (no look-ahead): the signal is computed using data up to the
close of day ``t`` and executed at the **open of day ``t+1``** (falling back to
the close of ``t+1`` with extra slippage when the open is missing). Fills are
skipped on days locked at the price limit (``high == low``). Round-trip cost and
slippage are applied on entry and exit.

The backtest uses the **same** scoring function and weight profile as live
(``config.analysis.weights``), including flow and bubble when their history is
available; unavailable categories are skipped consistently and reported.

Past results do not guarantee future results.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from fund_monitor.analysis.signals import analyze

DISCLAIMER = (
    "⚠️ نتایج گذشته تضمینی برای آینده نیست. این بک‌تست صرفاً برای ارزیابی است "
    "و توصیه مالی نیست."
)

EXECUTION_NOTE = "اجرای معامله در قیمت بازشدن روز بعد از صدور سیگنال (بدون نگاه به آینده)."


@dataclass
class Trade:
    entry_date: int
    exit_date: int
    entry_price: float
    exit_price: float
    return_pct: float


@dataclass
class BacktestResult:
    trades: list[Trade] = field(default_factory=list)
    win_rate: float = 0.0
    avg_return_pct: float = 0.0
    max_drawdown_pct: float = 0.0
    strategy_return_pct: float = 0.0
    buy_hold_return_pct: float = 0.0
    exposure_pct: float = 0.0
    bars: int = 0
    round_trip_cost_pct: float = 0.0
    slippage_pct: float = 0.0
    equity_curve: list[tuple[int, float]] = field(default_factory=list)
    skipped_categories: dict[str, str] = field(default_factory=dict)
    disclaimer: str = DISCLAIMER


@dataclass
class WalkForwardResult:
    status: str  # "ok" | "insufficient_data"
    in_sample: BacktestResult
    out_of_sample: BacktestResult
    chosen_profile: str
    chosen_weights: dict[str, float]
    split_date: int | None
    train_ratio: float
    execution_note: str = EXECUTION_NOTE
    disclaimer: str = DISCLAIMER


def _col(df: pd.DataFrame, primary: str, fallback: str) -> str:
    return primary if primary in df.columns else fallback


def _nav_window(nav_df: pd.DataFrame | None, last_date: int) -> pd.DataFrame | None:
    if nav_df is None or nav_df.empty:
        return None
    return nav_df[nav_df["date"] <= last_date]


def _client_window(client_df: pd.DataFrame | None, last_date: int) -> pd.DataFrame | None:
    if client_df is None or client_df.empty:
        return None
    return client_df[client_df["date"] <= last_date]


def _is_locked(high: float, low: float) -> bool:
    if not (np.isfinite(high) and np.isfinite(low)):
        return False
    scale = max(1.0, abs(high))
    return abs(high - low) <= 1e-6 * scale


def backtest(
    df: pd.DataFrame,
    *,
    weights: dict[str, float] | None = None,
    nav_df: pd.DataFrame | None = None,
    client_df: pd.DataFrame | None = None,
    start_date: str | int | None = None,
    buy_threshold: float = 15.0,
    sell_threshold: float = -15.0,
    min_bars: int = 60,
    step: int = 1,
    round_trip_cost_pct: float = 0.5,
    slippage_pct: float = 0.1,
    flow_market_maker_discount: float = 0.3,
    limit_pct: float = 4.0,
) -> BacktestResult:
    """Run the combined-signal backtest over ``df`` (ascending by date)."""
    if df is None or df.empty:
        return BacktestResult()

    frame = df.sort_values("date").reset_index(drop=True)
    close_col = _col(frame, "adj_close", "close")
    open_col = _col(frame, "adj_open", "open")
    high_col = _col(frame, "adj_high", "high")
    low_col = _col(frame, "adj_low", "low")
    if open_col not in frame.columns:
        open_col = close_col
    if high_col not in frame.columns or low_col not in frame.columns:
        high_col = low_col = close_col

    closes = frame[close_col].to_numpy(dtype=float)
    opens = frame[open_col].to_numpy(dtype=float)
    highs = frame[high_col].to_numpy(dtype=float)
    lows = frame[low_col].to_numpy(dtype=float)
    dates = frame["date"].to_numpy(dtype=np.int64)
    n = len(frame)

    if n <= min_bars:
        return BacktestResult(
            bars=n, round_trip_cost_pct=round_trip_cost_pct, slippage_pct=slippage_pct
        )

    per_side_cost = (round_trip_cost_pct / 2.0 + slippage_pct) / 100.0
    result = BacktestResult(
        bars=n, round_trip_cost_pct=round_trip_cost_pct, slippage_pct=slippage_pct
    )

    position = 0
    pending: int | None = None
    entry_price: float | None = None
    entry_date: int | None = None
    equity = 1.0
    exposure_bars = 0
    last_score = 0.0

    for i in range(min_bars, n):
        old_position = position

        # Execute yesterday's decision at today's OPEN (skip if limit-locked).
        if pending is not None and pending != position and not _is_locked(highs[i], lows[i]):
            fill = opens[i]
            extra_slippage = 0.0
            if not np.isfinite(fill) or fill <= 0:
                fill = closes[i]
                extra_slippage = slippage_pct / 100.0
            if pending == 1:
                entry_price = float(fill) * (1.0 + per_side_cost + extra_slippage)
                entry_date = int(dates[i])
                equity *= 1.0 - per_side_cost
            else:
                if entry_price is not None and entry_date is not None:
                    exit_price = float(fill) * (1.0 - per_side_cost - extra_slippage)
                    ret = (exit_price / entry_price - 1.0) * 100.0
                    result.trades.append(
                        Trade(entry_date, int(dates[i]), entry_price, exit_price, ret)
                    )
                equity *= 1.0 - per_side_cost
                entry_price = None
                entry_date = None
            position = pending
        pending = None

        # Accrue overnight gap with the old position, intraday with the new one.
        prev_close = closes[i - 1]
        if prev_close > 0 and np.isfinite(opens[i]) and opens[i] > 0:
            overnight = opens[i] / prev_close - 1.0
            intraday = closes[i] / opens[i] - 1.0
            equity *= (1.0 + old_position * overnight) * (1.0 + position * intraday)
        else:
            equity *= 1.0 + position * (closes[i] / prev_close - 1.0 if prev_close > 0 else 0.0)

        if position == 1:
            exposure_bars += 1
        result.equity_curve.append((int(dates[i]), equity))

        # Signal at today's close; executes at tomorrow's open.
        if (i - min_bars) % max(step, 1) == 0:
            window = frame.iloc[: i + 1]
            analysis = analyze(
                window,
                nav_df=_nav_window(nav_df, int(dates[i])),
                client_df=_client_window(client_df, int(dates[i])),
                weights=weights,
                start_date=start_date,
                flow_market_maker_discount=flow_market_maker_discount,
                limit_pct=limit_pct,
            )
            last_score = analysis.score
            result.skipped_categories.update(analysis.skipped_reasons)

        if last_score >= buy_threshold:
            desired = 1
        elif last_score <= sell_threshold:
            desired = 0
        else:
            desired = position
        if desired != position:
            pending = desired

    # Close any open position at the final close (forced, for reporting).
    if position == 1 and entry_price is not None and entry_date is not None:
        exit_price = float(closes[-1]) * (1.0 - per_side_cost)
        ret = (exit_price / entry_price - 1.0) * 100.0
        result.trades.append(Trade(entry_date, int(dates[-1]), entry_price, exit_price, ret))
        equity *= 1.0 - per_side_cost

    returns = [t.return_pct for t in result.trades]
    result.win_rate = (sum(1 for r in returns if r > 0) / len(returns) * 100.0) if returns else 0.0
    result.avg_return_pct = float(np.mean(returns)) if returns else 0.0
    result.strategy_return_pct = (equity - 1.0) * 100.0
    result.exposure_pct = exposure_bars / max(1, n - min_bars) * 100.0

    if result.equity_curve:
        curve = np.array([v for _, v in result.equity_curve], dtype=float)
        running_max = np.maximum.accumulate(curve)
        drawdown = curve / running_max - 1.0
        result.max_drawdown_pct = float(drawdown.min() * 100.0)

    if closes[min_bars] > 0:
        result.buy_hold_return_pct = (closes[-1] / closes[min_bars] - 1.0) * 100.0

    return result


def walk_forward(
    df: pd.DataFrame,
    *,
    weights: dict[str, float] | None = None,
    weight_profiles: dict[str, dict[str, float]] | None = None,
    nav_df: pd.DataFrame | None = None,
    client_df: pd.DataFrame | None = None,
    start_date: str | int | None = None,
    buy_threshold: float = 15.0,
    sell_threshold: float = -15.0,
    min_bars: int = 60,
    step: int = 1,
    train_ratio: float = 0.7,
    round_trip_cost_pct: float = 0.5,
    slippage_pct: float = 0.1,
    flow_market_maker_discount: float = 0.3,
    limit_pct: float = 4.0,
) -> WalkForwardResult:
    """In-sample then out-of-sample. Uses live ``weights`` when provided."""
    if df is None or df.empty:
        empty = BacktestResult()
        return WalkForwardResult(
            "insufficient_data", empty, empty, "live", weights or {}, None, train_ratio
        )

    frame = df.sort_values("date").reset_index(drop=True)
    n = len(frame)
    split_idx = int(n * train_ratio)

    chosen_profile = "live"
    chosen_weights = weights or (weight_profiles or {}).get("balanced", {})
    if weights is None and weight_profiles:
        # Legacy: choose the best profile on the train period.
        train_df = frame.iloc[:split_idx].reset_index(drop=True)
        best_return = -np.inf
        for name, profile in weight_profiles.items():
            res = backtest(
                train_df,
                weights=profile,
                nav_df=nav_df,
                client_df=client_df,
                start_date=start_date,
                buy_threshold=buy_threshold,
                sell_threshold=sell_threshold,
                min_bars=min_bars,
                step=step,
                round_trip_cost_pct=round_trip_cost_pct,
                slippage_pct=slippage_pct,
                flow_market_maker_discount=flow_market_maker_discount,
                limit_pct=limit_pct,
            )
            if res.strategy_return_pct > best_return:
                best_return = res.strategy_return_pct
                chosen_profile = name
                chosen_weights = profile

    if split_idx <= min_bars or (n - split_idx) <= min_bars:
        empty = BacktestResult()
        return WalkForwardResult(
            "insufficient_data",
            empty,
            empty,
            chosen_profile,
            chosen_weights,
            None,
            train_ratio,
        )

    train_df = frame.iloc[:split_idx].reset_index(drop=True)
    in_sample = backtest(
        train_df,
        weights=chosen_weights,
        nav_df=nav_df,
        client_df=client_df,
        start_date=start_date,
        buy_threshold=buy_threshold,
        sell_threshold=sell_threshold,
        min_bars=min_bars,
        step=step,
        round_trip_cost_pct=round_trip_cost_pct,
        slippage_pct=slippage_pct,
        flow_market_maker_discount=flow_market_maker_discount,
        limit_pct=limit_pct,
    )

    warmup_start = max(0, split_idx - min_bars)
    test_df = frame.iloc[warmup_start:].reset_index(drop=True)
    out_of_sample = backtest(
        test_df,
        weights=chosen_weights,
        nav_df=nav_df,
        client_df=client_df,
        start_date=start_date,
        buy_threshold=buy_threshold,
        sell_threshold=sell_threshold,
        min_bars=min_bars,
        step=step,
        round_trip_cost_pct=round_trip_cost_pct,
        slippage_pct=slippage_pct,
        flow_market_maker_discount=flow_market_maker_discount,
        limit_pct=limit_pct,
    )

    return WalkForwardResult(
        "ok",
        in_sample,
        out_of_sample,
        chosen_profile,
        chosen_weights,
        int(frame.iloc[split_idx]["date"]),
        train_ratio,
    )


def _skipped_text(result: BacktestResult) -> str:
    if not result.skipped_categories:
        return "-"
    return "، ".join(f"{k} ({v})" for k, v in result.skipped_categories.items())


def format_backtest_report(label: str, result: BacktestResult) -> str:
    """Render a Persian backtest summary."""
    from fund_monitor.text import format_number, format_pct

    return (
        f"🧪 بک‌تست {label}\n"
        f"تعداد معاملات: {format_number(len(result.trades))}\n"
        f"نرخ برد: {format_pct(result.win_rate)}\n"
        f"میانگین بازده هر معامله: {format_pct(result.avg_return_pct)}\n"
        f"حداکثر افت سرمایه: {format_pct(result.max_drawdown_pct)}\n"
        f"مواجهه با بازار: {format_pct(result.exposure_pct)}\n"
        f"بازده استراتژی: {format_pct(result.strategy_return_pct)}\n"
        f"بازده خرید و نگهداری: {format_pct(result.buy_hold_return_pct)}\n"
        f"هزینه رفت‌وبرگشت: {format_pct(result.round_trip_cost_pct)} | "
        f"لغزش هر طرف: {format_pct(result.slippage_pct)}\n"
        f"دسته‌های محاسبه‌نشده: {_skipped_text(result)}\n"
        f"{EXECUTION_NOTE}\n"
        f"{DISCLAIMER}"
    )


def format_walk_forward_report(label: str, wf: WalkForwardResult) -> str:
    """Render a walk-forward summary; out-of-sample is the headline number."""
    from fund_monitor.dates import gregorian_int_to_jalali
    from fund_monitor.text import format_pct

    if wf.status != "ok":
        return (
            f"🧪 بک‌تست راه‌رونده {label}\n"
            "داده کافی برای تقسیم درون‌نمونه/خارج‌نمونه وجود ندارد "
            f"(status={wf.status}).\n"
            f"{DISCLAIMER}"
        )

    oos = wf.out_of_sample
    split = gregorian_int_to_jalali(wf.split_date) if wf.split_date else "-"
    return (
        f"🧪 بک‌تست راه‌رونده {label}\n"
        f"⭐ سرتیتر (خارج‌نمونه): بازده استراتژی {format_pct(oos.strategy_return_pct)} | "
        f"خرید و نگهداری {format_pct(oos.buy_hold_return_pct)} | "
        f"نرخ برد {format_pct(oos.win_rate)} | افت {format_pct(oos.max_drawdown_pct)} | "
        f"مواجهه {format_pct(oos.exposure_pct)}\n"
        f"تاریخ تقسیم آموزش/آزمون: {split} (نسبت آموزش {format_pct(wf.train_ratio * 100)})\n"
        f"پروفایل وزن: {wf.chosen_profile}\n"
        f"— درون‌نمونه —\n"
        f"{format_backtest_report(label, wf.in_sample)}\n"
        f"— خارج‌نمونه —\n"
        f"{format_backtest_report(label, oos)}\n"
        f"{EXECUTION_NOTE}\n"
        f"{DISCLAIMER}"
    )
