"""Combine indicators into a weighted score (-100..+100) and a verdict.

Each category produces a score in ``[-100, 100]``. Categories that cannot be
computed (too little history, missing NAV, ...) are skipped rather than fatal.
The final score is the weight-normalised average of the available categories.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from fund_monitor.analysis import indicators as ind
from fund_monitor.analysis import patterns as pat
from fund_monitor.analysis.flow import analyze_flow
from fund_monitor.dates import parse_date_to_gregorian_int
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)

DEFAULT_WEIGHTS: dict[str, float] = {
    "trend": 20.0,
    "flow": 20.0,
    "bubble": 15.0,
    "momentum": 10.0,
    "volume": 10.0,
    "relative_strength": 10.0,
    "volatility": 5.0,
    "levels": 5.0,
    "price_limit": 5.0,
    "patterns": 5.0,
}

MIN_NAV_DAYS = 20  # NAV days needed before the bubble percentile / z-score mean anything
ABS_BUBBLE_PCT = 5.0  # with fewer NAV days: raw bubble beyond +-5 % is expensive / cheap
VERDICT_STRONG_BUY = "خرید قوی"
VERDICT_BUY = "خرید"
VERDICT_HOLD = "نگهداری"
VERDICT_SELL = "فروش"
VERDICT_STRONG_SELL = "فروش قوی"


@dataclass
class AnalysisResult:
    """Result of combining all indicators for one fund."""

    score: float
    verdict: str
    reasons: list[str] = field(default_factory=list)
    components: dict[str, float] = field(default_factory=dict)
    indicators: dict[str, Any] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    skipped_reasons: dict[str, str] = field(default_factory=dict)
    # ``confidence`` is kept as an alias of data coverage for backward compat;
    # decision code must use ``signal_confidence`` (strength + agreement).
    confidence: float = 1.0
    data_coverage: float = 1.0
    signal_confidence: float = 0.0


def _last(series: pd.Series | None) -> float | None:
    """Value on the LATEST row only; NaN there -> None, never an older day's value."""
    if series is None or series.empty:
        return None
    value = series.iloc[-1]
    return None if pd.isna(value) else float(value)


def _ohlc(df: pd.DataFrame) -> pd.DataFrame:
    """Return a normalised OHLCV frame, preferring adjusted prices when present."""
    out = pd.DataFrame(index=df.index)
    if "date" in df.columns:
        out["date"] = df["date"]
    if "adj_close" in df.columns:
        mapping = {
            "open": "adj_open",
            "high": "adj_high",
            "low": "adj_low",
            "close": "adj_close",
        }
        for target, source in mapping.items():
            out[target] = df[source] if source in df.columns else df[target]
    else:
        for col in ("open", "high", "low", "close"):
            out[col] = df[col]
    out["volume"] = df["volume"] if "volume" in df.columns else 0.0
    factor = df["adj_factor"] if "adj_factor" in df.columns else 1.0
    # Traded value (qTotCap), adjusted like the prices: the real VWAP numerator.
    if "value" in df.columns:
        out["value"] = df["value"] * factor
    # priceYesterday (the band base), adjusted like the prices.
    if "prev_close" in df.columns:
        out["prev_close"] = (df["prev_close"] * factor).where(df["prev_close"] > 0)
    return out


def _clip(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return float(max(low, min(high, value)))


def _verdict(score: float) -> str:
    if score >= 40:
        return VERDICT_STRONG_BUY
    if score >= 15:
        return VERDICT_BUY
    if score > -15:
        return VERDICT_HOLD
    if score > -40:
        return VERDICT_SELL
    return VERDICT_STRONG_SELL


def _score_trend(ohlc: pd.DataFrame) -> tuple[float | None, list[str], dict[str, Any]]:
    close = ohlc["close"]
    signals: list[float] = []
    reasons: list[str] = []
    metrics: dict[str, Any] = {}

    for period in (20, 50, 100, 200):
        value = _last(ind.sma(close, period))
        metrics[f"sma{period}"] = value
        if value is not None:
            direction = 1.0 if close.iloc[-1] > value else -1.0
            signals.append(direction)
            if period in (50, 200):
                reasons.append(
                    f"قیمت {'بالای' if direction > 0 else 'زیر'} میانگین {period} روزه است."
                )

    ema20 = _last(ind.ema(close, 20))
    ema50 = _last(ind.ema(close, 50))
    metrics["ema20"] = ema20
    metrics["ema50"] = ema50
    if ema20 is not None and ema50 is not None:
        signals.append(1.0 if ema20 > ema50 else -1.0)

    macd_df = ind.macd(close)
    macd_hist = _last(macd_df["hist"])
    metrics["macd_hist"] = macd_hist
    if macd_hist is not None:
        signals.append(1.0 if macd_hist > 0 else -1.0)
        reasons.append("هیستوگرام MACD مثبت است." if macd_hist > 0 else "هیستوگرام MACD منفی است.")

    adx_df = ind.adx(ohlc["high"], ohlc["low"], close)
    adx_val = _last(adx_df["adx"])
    plus_di = _last(adx_df["plus_di"])
    minus_di = _last(adx_df["minus_di"])
    metrics.update({"adx": adx_val, "plus_di": plus_di, "minus_di": minus_di})
    if adx_val is not None and plus_di is not None and minus_di is not None and adx_val > 25:
        signals.append(1.0 if plus_di > minus_di else -1.0)

    st_df = ind.supertrend(ohlc["high"], ohlc["low"], close)
    st_dir = _last(st_df["direction"])
    metrics["supertrend_direction"] = st_dir
    if st_dir is not None:
        signals.append(1.0 if st_dir > 0 else -1.0)

    ichi = ind.ichimoku(ohlc["high"], ohlc["low"], close)
    cloud_top = _last(pd.concat([ichi["senkou_a"], ichi["senkou_b"]], axis=1).max(axis=1))
    metrics["cloud_top"] = cloud_top
    if cloud_top is not None:
        signals.append(1.0 if close.iloc[-1] > cloud_top else -1.0)

    if not signals:
        return None, reasons, metrics
    return _clip(np.mean(signals)) * 100, reasons, metrics


def _score_momentum(
    ohlc: pd.DataFrame, regime: str = "trending"
) -> tuple[float | None, list[str], dict[str, Any]]:
    close, high, low = ohlc["close"], ohlc["high"], ohlc["low"]
    signals: list[float] = []
    reasons: list[str] = []
    metrics: dict[str, Any] = {}

    ranging = regime == "ranging"
    rsi_val = _last(ind.rsi(close))
    metrics["rsi"] = rsi_val
    if rsi_val is not None:
        if ranging:
            # Mean-reversion in a ranging market: low RSI is bullish.
            signals.append(_clip((50 - rsi_val) / 50))
        else:
            # Trend-following: momentum above/below the 50 midline.
            signals.append(_clip((rsi_val - 50) / 50))
        if rsi_val >= 70:
            reasons.append(f"RSI در ناحیه اشباع خرید است ({rsi_val:.1f}).")
        elif rsi_val <= 30:
            reasons.append(f"RSI در ناحیه اشباع فروش است ({rsi_val:.1f}).")

    stoch = ind.stochastic(high, low, close)
    k_val, d_val = _last(stoch["k"]), _last(stoch["d"])
    metrics.update({"stoch_k": k_val, "stoch_d": d_val})
    if k_val is not None and d_val is not None:
        signals.append(1.0 if k_val > d_val else -1.0)

    cci_val = _last(ind.cci(high, low, close))
    metrics["cci"] = cci_val
    if cci_val is not None:
        signals.append(_clip((-1 if ranging else 1) * cci_val / 100))

    wr_val = _last(ind.williams_r(high, low, close))
    metrics["williams_r"] = wr_val
    if wr_val is not None:
        # Trend-following: near 0 is strong, near -100 is weak (inverted when ranging).
        signals.append(_clip((-1 if ranging else 1) * (wr_val + 50) / 50))

    roc_val = _last(ind.roc(close))
    metrics["roc"] = roc_val
    if roc_val is not None:
        signals.append(1.0 if roc_val > 0 else -1.0)

    if not signals:
        return None, reasons, metrics
    return _clip(np.mean(signals)) * 100, reasons, metrics


def _score_volatility(ohlc: pd.DataFrame) -> tuple[float | None, list[str], dict[str, Any]]:
    close = ohlc["close"]
    metrics: dict[str, Any] = {}
    bb = ind.bollinger(close)
    pct_b = _last(bb["pct_b"])
    bandwidth = _last(bb["bandwidth"])
    metrics.update({"bollinger_pct_b": pct_b, "bollinger_bandwidth": bandwidth})
    if pct_b is None:
        return None, [], metrics
    reasons: list[str] = []
    if pct_b > 1:
        reasons.append("قیمت بالای باند بالای بولینگر است.")
    elif pct_b < 0:
        reasons.append("قیمت زیر باند پایین بولینگر است.")
    # Trend-following: riding the upper band is strength, the lower band weakness.
    return _clip((pct_b - 0.5) * 2) * 100, reasons, metrics


def _score_volume(ohlc: pd.DataFrame) -> tuple[float | None, list[str], dict[str, Any]]:
    close, high, low = ohlc["close"], ohlc["high"], ohlc["low"]
    volume = ohlc["volume"]
    signals: list[float] = []
    reasons: list[str] = []
    metrics: dict[str, Any] = {}

    obv_series = ind.obv(close, volume)
    if len(obv_series) > 10:
        obv_slope = obv_series.iloc[-1] - obv_series.iloc[-10]
        metrics["obv_slope"] = float(obv_slope)
        signals.append(1.0 if obv_slope > 0 else -1.0)

    vol_avg = _last(volume.rolling(20, min_periods=20).mean())
    last_vol = _last(volume)
    metrics["volume_vs_avg"] = (last_vol / vol_avg) if (last_vol and vol_avg) else None
    if last_vol is not None and vol_avg and vol_avg > 0:
        price_up = close.iloc[-1] >= close.iloc[-2]
        if last_vol > 1.5 * vol_avg:
            signals.append(1.0 if price_up else -1.0)
            reasons.append("حجم معاملات به‌طور محسوس بالاتر از میانگین است.")

    mfi_val = _last(ind.money_flow_index(high, low, close, volume))
    metrics["mfi"] = mfi_val
    if mfi_val is not None:
        # Trend-following money flow.
        signals.append(_clip((mfi_val - 50) / 50))

    if not signals:
        return None, reasons, metrics
    return _clip(np.mean(signals)) * 100, reasons, metrics


def _score_levels(
    ohlc: pd.DataFrame, start_index: int = 0
) -> tuple[float | None, list[str], dict[str, Any]]:
    metrics: dict[str, Any] = {}
    levels = pat.support_resistance(ohlc)
    metrics["support"] = levels["support"]
    metrics["resistance"] = levels["resistance"]
    close = float(ohlc["close"].iloc[-1])
    reasons: list[str] = []
    score = 0.0
    counted = 0
    if levels["support"]:
        nearest_support = max(levels["support"])
        if close >= nearest_support:
            dist = (close - nearest_support) / close
            if dist < 0.03:
                score += 1.0
                counted += 1
                reasons.append("قیمت نزدیک سطح حمایت است.")
    if levels["resistance"]:
        nearest_resistance = min(levels["resistance"])
        if close <= nearest_resistance:
            dist = (nearest_resistance - close) / close
            if dist < 0.03:
                score -= 1.0
                counted += 1
                reasons.append("قیمت نزدیک سطح مقاومت است.")
    # Anchored VWAP from the beginning of the stored history (crowd cost).
    avwap = _last(
        ind.anchored_vwap(
            ohlc["high"], ohlc["low"], ohlc["close"], ohlc["volume"], start_index=start_index,
            value=ohlc["value"] if "value" in ohlc.columns and ohlc["value"].notna().any() else None,
        )
    )
    metrics["anchored_vwap"] = avwap
    if avwap is not None and avwap > 0:
        if close > avwap:
            score += 1.0
            counted += 1
            reasons.append("قیمت بالای VWAP لنگرشده (بالاتر از میانگین بهای بازار).")
        else:
            score -= 1.0
            counted += 1
            reasons.append("قیمت زیر VWAP لنگرشده (زیر میانگین بهای بازار).")

    # Donchian breakout (20-day) with the previous channel boundary.
    don = ind.donchian(ohlc["high"], ohlc["low"], 20)
    if len(don) >= 2:
        upper_prev = don["upper"].shift(1).iloc[-1]
        lower_prev = don["lower"].shift(1).iloc[-1]
        metrics["donchian_upper"] = _last(don["upper"])
        metrics["donchian_lower"] = _last(don["lower"])
        if pd.notna(upper_prev) and close > upper_prev:
            score += 1.0
            counted += 1
            reasons.append("شکست سقف کانال دانچیان ۲۰ روزه.")
        elif pd.notna(lower_prev) and close < lower_prev:
            score -= 1.0
            counted += 1
            reasons.append("شکست کف کانال دانچیان ۲۰ روزه.")

    if counted == 0:
        return None, reasons, metrics
    return _clip(score / counted) * 100, reasons, metrics


def _score_patterns(ohlc: pd.DataFrame) -> tuple[float | None, list[str], dict[str, Any]]:
    if len(ohlc) < 3:
        return None, [], {}
    bullish = {
        "چکش": bool(pat.hammer(ohlc).iloc[-1]),
        "پوشای صعودی": bool(pat.bullish_engulfing(ohlc).iloc[-1]),
        "ستاره صبحگاهی": bool(pat.morning_star(ohlc).iloc[-1]),
        "هارامی صعودی": bool(pat.bullish_harami(ohlc).iloc[-1]),
    }
    bearish = {
        "ستاره دنباله‌دار": bool(pat.shooting_star(ohlc).iloc[-1]),
        "پوشای نزولی": bool(pat.bearish_engulfing(ohlc).iloc[-1]),
        "ستاره شامگاهی": bool(pat.evening_star(ohlc).iloc[-1]),
        "هارامی نزولی": bool(pat.bearish_harami(ohlc).iloc[-1]),
    }
    metrics = {"bullish_patterns": [k for k, v in bullish.items() if v],
               "bearish_patterns": [k for k, v in bearish.items() if v]}
    reasons: list[str] = []
    score = 0.0
    if any(bullish.values()):
        score += 1.0
        reasons.append("الگوی کندلی صعودی: " + "، ".join(k for k, v in bullish.items() if v))
    if any(bearish.values()):
        score -= 1.0
        reasons.append("الگوی کندلی نزولی: " + "، ".join(k for k, v in bearish.items() if v))
    if score == 0.0:
        return None, reasons, metrics
    return _clip(score) * 100, reasons, metrics


def _score_bubble(
    close: pd.Series, nav_df: pd.DataFrame | None
) -> tuple[float | None, list[str], dict[str, Any]]:
    if nav_df is None or nav_df.empty or "redeem" not in nav_df.columns:
        return None, [], {}
    nav = nav_df[["date", "redeem"]].dropna()
    nav = nav[nav["redeem"] > 0]
    if nav.empty:
        return None, [], {}
    return _bubble_from_series(close, nav, {})


def _bubble_from_series(
    close: pd.Series, nav: pd.DataFrame, metrics: dict[str, Any]
) -> tuple[float | None, list[str], dict[str, Any]]:
    # Join raw price and NAV on real dates (merge_asof backward); drop rows with
    # no matching/prior NAV instead of interpolating out-of-range values.
    price = pd.DataFrame(
        {
            "date": close.index.to_numpy(dtype=np.int64),
            "price": close.to_numpy(dtype=float),
        }
    ).dropna()
    price = price.sort_values("date")
    merged = pd.merge_asof(
        price, nav.sort_values("date"), on="date", direction="backward"
    )
    merged = merged.dropna(subset=["price", "redeem"])
    merged = merged[merged["redeem"] > 0]
    if merged.empty:
        return None, [], metrics
    bubble = pd.Series(
        merged["price"].to_numpy(dtype=float) / merged["redeem"].to_numpy(dtype=float) - 1.0,
        index=merged["date"].to_numpy(),
    )
    bubble = bubble.replace([np.inf, -np.inf], np.nan).dropna()
    if bubble.empty:
        return None, [], metrics
    metrics["nav_source"] = "تقریب: قیمت ابطال pRedTran"

    latest = float(bubble.iloc[-1])
    # Percentile / z-score need a real NAV history. merge_asof carries one NAV forward
    # over many price days, so count distinct NAV days, not price days.
    nav_days = int((nav["date"] <= int(merged["date"].max())).sum())
    metrics["nav_days"] = nav_days
    if nav_days < MIN_NAV_DAYS:
        # Too little history for a percentile. Only the POSITIVE side has an absolute
        # rule (> +5 % expensive, penalty). Leveraged funds normally trade at a negative
        # bubble, so a negative value is not "cheap": it scores 0. Cheap/expensive vs
        # the other funds is judged peer-relative in the analysis payload.
        pct = latest * 100
        if pct > ABS_BUBBLE_PCT:
            label, score = "گران", -min(1.0, pct / 10.0) * 100
            reason = f"حباب {pct:+.1f}% (آستانه مطلق، داده NAV کم)"
        else:
            label, score = "بدون امتیاز", 0.0
            reason = f"حباب {pct:+.1f}% (داده NAV کم؛ فقط حباب مثبت بالای +{ABS_BUBBLE_PCT:g}٪ جریمه دارد)"
        metrics.update({
            "bubble": latest, "bubble_ma": None, "bubble_zscore": None, "bubble_percentile": None,
            "bubble_window": nav_days, "bubble_method": "absolute",
            "bubble_label": f"{label} (آستانه مطلق فقط سمت مثبت، {nav_days} روز NAV)",
        })
        return score, [reason], metrics
    window = bubble.tail(120)
    mean = float(window.mean())
    std = float(window.std(ddof=0))
    zscore = (latest - mean) / std if std > 0 else 0.0
    percentile = float((window <= latest).mean())

    metrics["bubble"] = latest
    metrics["bubble_ma"] = float(bubble.tail(20).mean()) if len(bubble) >= 5 else None
    metrics["bubble_zscore"] = zscore
    metrics["bubble_percentile"] = percentile
    metrics["bubble_window"] = len(window)
    if percentile >= 0.8:
        label = "گران"
    elif percentile <= 0.2:
        label = "ارزان"
    else:
        label = "معمولی"
    metrics["bubble_label"] = label

    reasons: list[str] = []
    # Leveraged funds normally trade at a negative bubble, so we judge the bubble
    # relative to its own history (z-score / percentile), not its absolute value.
    if label == "گران":
        reasons.append(
            f"حباب نسبت به تاریخ خودش گران است (صدک {percentile * 100:.0f}٪، z={zscore:.1f})."
        )
    elif label == "ارزان":
        reasons.append(
            f"حباب نسبت به تاریخ خودش ارزان است (صدک {percentile * 100:.0f}٪، z={zscore:.1f})."
        )
    return _clip(-zscore / 2.0) * 100, reasons, metrics


def _score_price_limit(
    ohlc: pd.DataFrame, limit_pct: float = 4.0
) -> tuple[float | None, list[str], dict[str, Any]]:
    from fund_monitor.market_rules import MarketRules, limit_pct_on

    close = ohlc["close"]
    prev = ohlc["prev_close"] if "prev_close" in ohlc.columns else close.shift(1)
    pct: float | pd.Series = limit_pct
    if "date" in ohlc.columns:
        rules = MarketRules()  # the band in force on each day (3/4/6 %)
        pct = pd.Series([limit_pct_on(int(d), rules) for d in ohlc["date"]], index=ohlc.index)
    flags = ind.price_limit_flags(close, prev, pct)
    up_streak = ind.consecutive_limit_days(flags["limit_up"])
    down_streak = ind.consecutive_limit_days(flags["limit_down"])
    up20 = int(flags["limit_up"].tail(20).sum())
    down20 = int(flags["limit_down"].tail(20).sum())
    metrics = {
        "limit_up_streak": up_streak,
        "limit_down_streak": down_streak,
        "limit_up_days_20": up20,
        "limit_down_days_20": down20,
    }
    if up_streak == 0 and down_streak == 0 and up20 == 0 and down20 == 0:
        # Computable (the band is known): no limit days is a neutral 0, not "skipped".
        return 0.0, [], metrics
    reasons: list[str] = []
    if up_streak >= 2:
        reasons.append(f"{up_streak} روز متوالی صف خرید (سقف مجاز).")
    if down_streak >= 2:
        reasons.append(f"{down_streak} روز متوالی صف فروش (کف مجاز).")
    return _clip((up_streak - down_streak) / 2.0) * 100, reasons, metrics


def _score_relative_strength(
    ohlc: pd.DataFrame,
    benchmark_df: pd.DataFrame | None,
    windows: tuple[int, ...] = (20, 60),
) -> tuple[float | None, list[str], dict[str, Any]]:
    if benchmark_df is None or benchmark_df.empty:
        return None, [], {}
    bench_col = "adj_close" if "adj_close" in benchmark_df.columns else "close"
    if bench_col not in benchmark_df.columns:
        return None, [], {}
    bench = benchmark_df.sort_values("date")[bench_col].reset_index(drop=True)
    close = ohlc["close"].reset_index(drop=True)
    scores: list[float] = []
    metrics: dict[str, Any] = {}
    for window in windows:
        if len(close) > window and len(bench) > window:
            fund_ret = close.iloc[-1] / close.iloc[-1 - window] - 1.0
            bench_ret = bench.iloc[-1] / bench.iloc[-1 - window] - 1.0
            excess = fund_ret - bench_ret
            metrics[f"rs_{window}"] = excess * 100.0
            scores.append(_clip(excess / 0.1))
    if not scores:
        return None, [], metrics
    reasons: list[str] = []
    if float(np.mean(scores)) > 0.3:
        reasons.append("قدرت نسبی بالاتر از شاخص/همتایان.")
    elif float(np.mean(scores)) < -0.3:
        reasons.append("قدرت نسبی پایین‌تر از شاخص/همتایان.")
    return _clip(np.mean(scores)) * 100, reasons, metrics


def _score_flow(
    ohlc: pd.DataFrame,
    client_df: pd.DataFrame | None,
    *,
    window: int = 10,
    zscore_window: int = 60,
    divergence_window: int = 10,
    market_maker_discount: float = 0.3,
) -> tuple[float | None, list[str], dict[str, Any]]:
    if client_df is None or client_df.empty:
        return None, [], {}
    price_df = ohlc.copy()
    price_df["date"] = price_df.index
    price_df = price_df.reset_index(drop=True)
    result = analyze_flow(
        client_df,
        price_df,
        window=window,
        zscore_window=zscore_window,
        divergence_window=divergence_window,
        market_maker_discount=market_maker_discount,
    )
    if not result.available:
        return None, [], {}
    metrics = {"flow_verdict": result.verdict, "flow_label": result.label, **result.metrics}
    return result.score, result.reasons, metrics


def analyze(
    df: pd.DataFrame,
    *,
    nav_df: pd.DataFrame | None = None,
    client_df: pd.DataFrame | None = None,
    benchmark_df: pd.DataFrame | None = None,
    weights: dict[str, float] | None = None,
    min_bars: int = 30,
    flow_window: int = 10,
    flow_zscore_window: int = 60,
    flow_divergence_window: int = 10,
    limit_pct: float = 4.0,
    start_date: str | int | None = None,
    flow_market_maker_discount: float = 0.3,
) -> AnalysisResult:
    """Analyse a price frame and return a weighted score and verdict.

    ``df`` needs OHLC columns; adjusted ``adj_*`` columns are preferred when
    present. ``nav_df`` (columns ``date``, ``redeem``) enables the bubble score.
    """
    weights = weights or DEFAULT_WEIGHTS
    if df is None or df.empty:
        return AnalysisResult(0.0, VERDICT_HOLD, ["داده‌ای برای تحلیل موجود نیست."], skipped=list(weights))

    ohlc = _ohlc(df).reset_index(drop=True)
    if "date" in ohlc.columns:
        ohlc = ohlc.set_index(pd.Index(ohlc["date"].to_numpy()))
        date_indexed = ohlc
    else:
        date_indexed = ohlc

    start_index = 0
    if start_date is not None and "date" in ohlc.columns:
        start_gregorian = parse_date_to_gregorian_int(start_date)
        matches = np.where(ohlc["date"].to_numpy() >= start_gregorian)[0]
        if len(matches):
            start_index = int(matches[0])

    skipped: list[str] = []
    skipped_reasons: dict[str, str] = {}
    components: dict[str, float] = {}
    reasons: list[str] = []
    indicators: dict[str, Any] = {}

    raw_close: pd.Series | None = None
    if "close" in df.columns and "date" in df.columns:
        raw_close = pd.Series(
            df["close"].to_numpy(dtype=float),
            index=pd.Index(df["date"].to_numpy(dtype=np.int64)),
        )

    if len(ohlc) < min_bars:
        return AnalysisResult(
            score=0.0,
            verdict=VERDICT_HOLD,
            reasons=["تاریخچه کافی برای تحلیل تکنیکال موجود نیست."],
            components={},
            indicators={"bars": len(ohlc)},
            skipped=list(weights),
            skipped_reasons={name: "insufficient history" for name in weights},
            confidence=0.0,
            data_coverage=0.0,
            signal_confidence=0.0,
        )

    adx_val = _last(ind.adx(ohlc["high"], ohlc["low"], ohlc["close"])["adx"])
    regime = ind.market_regime(adx_val)
    weekly = ind.weekly_confirmation(df)
    drawdown = ind.drawdown_stats(ohlc["close"])
    indicators["regime"] = {
        "regime": regime,
        "adx": adx_val,
        "weekly_confirmation": weekly,
        "drawdown": drawdown,
    }

    scorers = {
        "trend": lambda: _score_trend(ohlc),
        "momentum": lambda: _score_momentum(ohlc, regime),
        "volatility": lambda: _score_volatility(ohlc),
        "volume": lambda: _score_volume(ohlc),
        "levels": lambda: _score_levels(ohlc, start_index),
        "patterns": lambda: _score_patterns(ohlc),
        "bubble": lambda: _score_bubble(
            raw_close if raw_close is not None else date_indexed["close"], nav_df
        ),
        "price_limit": lambda: _score_price_limit(ohlc, limit_pct),
        "relative_strength": lambda: _score_relative_strength(ohlc, benchmark_df),
        "flow": lambda: _score_flow(
            ohlc,
            client_df,
            window=flow_window,
            zscore_window=flow_zscore_window,
            divergence_window=flow_divergence_window,
            market_maker_discount=flow_market_maker_discount,
        ),
    }

    for name, scorer in scorers.items():
        if name not in weights or weights[name] <= 0:
            continue
        try:
            score, cat_reasons, metrics = scorer()
        except (
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            ZeroDivisionError,
            AttributeError,
            np.linalg.LinAlgError,
        ) as exc:
            logger.exception("Indicator category %r failed", name)
            skipped_reasons[name] = str(exc)
            score, cat_reasons, metrics = None, [], {}
        indicators[name] = metrics
        if score is None:
            skipped.append(name)
            skipped_reasons.setdefault(name, "not computable")
            continue
        components[name] = round(float(score), 2)
        reasons.extend(cat_reasons)

    if not components:
        return AnalysisResult(
            0.0,
            VERDICT_HOLD,
            ["شاخص قابل محاسبه‌ای برای تحلیل موجود نیست."],
            components={},
            indicators=indicators,
            skipped=skipped,
            skipped_reasons=skipped_reasons,
            confidence=0.0,
            data_coverage=0.0,
            signal_confidence=0.0,
        )

    total_weight = sum(weights[name] for name in components)
    score = sum(weights[name] * value for name, value in components.items()) / total_weight
    score = round(_clip(score / 100) * 100, 2)

    # Weekly confirmation: a strong verdict needs the weekly trend to agree.
    verdict = _verdict(score)
    if verdict == VERDICT_STRONG_BUY and weekly <= 0:
        verdict = VERDICT_BUY
        score = min(score, 39.0)
        reasons.append("تأیید هفتگی هم‌جهت نیست؛ سیگنال به «خرید» محدود شد.")
    elif verdict == VERDICT_STRONG_SELL and weekly >= 0:
        verdict = VERDICT_SELL
        score = max(score, -39.0)
        reasons.append("تأیید هفتگی هم‌جهت نیست؛ سیگنال به «فروش» محدود شد.")

    # Put the most impactful category reasons first, de-duplicate, cap length.
    unique_reasons: list[str] = []
    for reason in reasons:
        if reason not in unique_reasons:
            unique_reasons.append(reason)

    possible_weight = sum(w for w in weights.values() if w > 0)
    available_weight = sum(weights[name] for name in components)
    data_coverage = round(available_weight / possible_weight, 3) if possible_weight else 0.0

    # Signal confidence: strength + agreement between categories, damped by
    # data coverage. This is NOT the same as data coverage.
    signs = [1 if v > 5 else -1 if v < -5 else 0 for v in components.values()]
    direction = 1 if score > 0 else -1 if score < 0 else 0
    agree = sum(1 for s in signs if s == direction and s != 0)
    active = sum(1 for s in signs if s != 0) or 1
    agreement = agree / active
    strength = min(abs(score) / 60.0, 1.0)
    signal_confidence = round(
        100 * (0.6 * strength + 0.4 * agreement) * (0.5 + 0.5 * data_coverage), 1
    )

    return AnalysisResult(
        score=score,
        verdict=verdict,
        reasons=unique_reasons[:8],
        components=components,
        indicators=indicators,
        skipped=skipped,
        skipped_reasons=skipped_reasons,
        confidence=data_coverage,
        data_coverage=data_coverage,
        signal_confidence=signal_confidence,
    )
