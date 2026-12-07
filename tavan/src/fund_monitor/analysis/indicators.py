"""Technical indicators implemented in plain pandas/numpy.

All functions are pure: they take price/volume Series and return Series or small
DataFrames. They never raise on short input; they simply return ``NaN`` until
enough data is available, so callers can skip uncomputable indicators.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def sma(series: pd.Series, period: int) -> pd.Series:
    """Simple moving average."""
    return series.rolling(window=period, min_periods=period).mean()


def ema(series: pd.Series, period: int) -> pd.Series:
    """Exponential moving average (``adjust=False``)."""
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    """Wilder's true range."""
    prev_close = close.shift(1)
    ranges = pd.concat(
        [(high - low), (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    )
    return ranges.max(axis=1)


def atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Average true range using Wilder smoothing."""
    tr = true_range(high, low, close)
    return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Relative strength index (Wilder)."""
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    result = 100 - 100 / (1 + rs)
    # When there are no losses, RSI is 100; keep NaN where there is no data yet.
    result = result.mask(avg_loss == 0, 100.0)
    result = result.mask(avg_gain.isna(), np.nan)
    return result


def macd(
    close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9
) -> pd.DataFrame:
    """MACD line, signal line and histogram."""
    macd_line = ema(close, fast) - ema(close, slow)
    signal_line = macd_line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    hist = macd_line - signal_line
    return pd.DataFrame({"macd": macd_line, "signal": signal_line, "hist": hist})


def stochastic(
    high: pd.Series, low: pd.Series, close: pd.Series, k: int = 14, d: int = 3
) -> pd.DataFrame:
    """Stochastic oscillator %K and %D."""
    lowest = low.rolling(k, min_periods=k).min()
    highest = high.rolling(k, min_periods=k).max()
    rng = (highest - lowest).replace(0.0, np.nan)
    k_line = 100 * (close - lowest) / rng
    d_line = k_line.rolling(d, min_periods=d).mean()
    return pd.DataFrame({"k": k_line, "d": d_line})


def stochastic_rsi(
    close: pd.Series,
    rsi_period: int = 14,
    stoch_period: int = 14,
    k: int = 3,
    d: int = 3,
) -> pd.DataFrame:
    """Stochastic RSI (%K and %D)."""
    rsi_series = rsi(close, rsi_period)
    lowest = rsi_series.rolling(stoch_period, min_periods=stoch_period).min()
    highest = rsi_series.rolling(stoch_period, min_periods=stoch_period).max()
    rng = (highest - lowest).replace(0.0, np.nan)
    raw = 100 * (rsi_series - lowest) / rng
    k_line = raw.rolling(k, min_periods=k).mean()
    d_line = k_line.rolling(d, min_periods=d).mean()
    return pd.DataFrame({"k": k_line, "d": d_line})


def cci(
    high: pd.Series, low: pd.Series, close: pd.Series, period: int = 20
) -> pd.Series:
    """Commodity channel index."""
    tp = (high + low + close) / 3
    sma_tp = tp.rolling(period, min_periods=period).mean()
    mad = tp.rolling(period, min_periods=period).apply(
        lambda x: np.mean(np.abs(x - x.mean())), raw=True
    )
    mad = mad.replace(0.0, np.nan)
    return (tp - sma_tp) / (0.015 * mad)


def williams_r(
    high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14
) -> pd.Series:
    """Williams %R (range -100..0)."""
    highest = high.rolling(period, min_periods=period).max()
    lowest = low.rolling(period, min_periods=period).min()
    rng = (highest - lowest).replace(0.0, np.nan)
    return -100 * (highest - close) / rng


def roc(close: pd.Series, period: int = 12) -> pd.Series:
    """Rate of change in percent."""
    return close.pct_change(periods=period) * 100.0


def bollinger(
    close: pd.Series, period: int = 20, num_std: float = 2.0
) -> pd.DataFrame:
    """Bollinger bands plus bandwidth and %B."""
    mid = sma(close, period)
    std = close.rolling(period, min_periods=period).std(ddof=0)
    upper = mid + num_std * std
    lower = mid - num_std * std
    bandwidth = (upper - lower) / mid.replace(0.0, np.nan) * 100.0
    pct_b = (close - lower) / (upper - lower).replace(0.0, np.nan)
    return pd.DataFrame(
        {"mid": mid, "upper": upper, "lower": lower, "bandwidth": bandwidth, "pct_b": pct_b}
    )


def keltner(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    ema_period: int = 20,
    atr_period: int = 10,
    multiplier: float = 2.0,
) -> pd.DataFrame:
    """Keltner channels."""
    mid = ema(close, ema_period)
    atr_series = atr(high, low, close, atr_period)
    upper = mid + multiplier * atr_series
    lower = mid - multiplier * atr_series
    return pd.DataFrame({"mid": mid, "upper": upper, "lower": lower})


def adx(
    high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14
) -> pd.DataFrame:
    """Average directional index with +DI and -DI."""
    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = pd.Series(
        np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=high.index
    )
    minus_dm = pd.Series(
        np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=high.index
    )
    tr = true_range(high, low, close)
    atr_series = tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    plus_di = 100 * plus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / atr_series
    minus_di = 100 * minus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / atr_series
    di_sum = (plus_di + minus_di).replace(0.0, np.nan)
    dx = 100 * (plus_di - minus_di).abs() / di_sum
    adx_line = dx.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    return pd.DataFrame({"adx": adx_line, "plus_di": plus_di, "minus_di": minus_di})


def obv(close: pd.Series, volume: pd.Series) -> pd.Series:
    """On-balance volume."""
    direction = np.sign(close.diff().fillna(0.0))
    return (direction * volume.fillna(0.0)).cumsum()


def money_flow_index(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    volume: pd.Series,
    period: int = 14,
) -> pd.Series:
    """Money flow index (0..100)."""
    tp = (high + low + close) / 3
    raw_flow = tp * volume.fillna(0.0)
    prev_tp = tp.shift(1)
    positive = raw_flow.where(tp > prev_tp, 0.0)
    negative = raw_flow.where(tp < prev_tp, 0.0)
    pos_sum = positive.rolling(period, min_periods=period).sum()
    neg_sum = negative.rolling(period, min_periods=period).sum()
    ratio = pos_sum / neg_sum.replace(0.0, np.nan)
    mfi = 100 - 100 / (1 + ratio)
    return mfi.where(neg_sum != 0, 100.0)


def chaikin_money_flow(
    high: pd.Series, low: pd.Series, close: pd.Series, volume: pd.Series, period: int = 20
) -> pd.Series:
    """Chaikin Money Flow (CMF) over ``period`` bars, in [-1, 1].

    A bar with high == low (a session locked at the price limit) has a money-flow
    multiplier of 0 (standard convention). It used to become NaN, which made the
    20-bar sum NaN for the next 20 bars, and callers then silently showed the CMF of
    an older day.
    """
    rng = high - low
    multiplier = pd.Series(
        np.where(rng > 0, ((close - low) - (high - close)) / rng.where(rng > 0, 1.0), 0.0),
        index=close.index,
    )
    money_flow_volume = multiplier * volume.fillna(0.0)
    vol_sum = volume.fillna(0.0).rolling(period, min_periods=period).sum().replace(0.0, np.nan)
    return money_flow_volume.rolling(period, min_periods=period).sum() / vol_sum


def accumulation_distribution(
    high: pd.Series, low: pd.Series, close: pd.Series, volume: pd.Series
) -> pd.Series:
    """Accumulation/Distribution line (cumulative)."""
    rng = (high - low).replace(0.0, np.nan)
    multiplier = ((close - low) - (high - close)) / rng
    return (multiplier * volume.fillna(0.0)).cumsum()


def force_index(close: pd.Series, volume: pd.Series, period: int = 13) -> pd.Series:
    """Elder's Force Index (EMA of price change × volume)."""
    raw = close.diff() * volume.fillna(0.0)
    return raw.ewm(span=period, adjust=False, min_periods=period).mean()


def vwap(
    high: pd.Series, low: pd.Series, close: pd.Series, volume: pd.Series
) -> pd.Series:
    """Cumulative VWAP (meaningful only with intraday bars)."""
    tp = (high + low + close) / 3
    cumulative_volume = volume.fillna(0.0).cumsum().replace(0.0, np.nan)
    return (tp * volume.fillna(0.0)).cumsum() / cumulative_volume


def ichimoku(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    conversion: int = 9,
    base: int = 26,
    span_b: int = 52,
) -> pd.DataFrame:
    """Ichimoku cloud components."""
    tenkan = (high.rolling(conversion, min_periods=conversion).max()
              + low.rolling(conversion, min_periods=conversion).min()) / 2
    kijun = (high.rolling(base, min_periods=base).max()
             + low.rolling(base, min_periods=base).min()) / 2
    senkou_a = ((tenkan + kijun) / 2).shift(base)
    senkou_b = ((high.rolling(span_b, min_periods=span_b).max()
                 + low.rolling(span_b, min_periods=span_b).min()) / 2).shift(base)
    chikou = close.shift(-base)
    return pd.DataFrame(
        {
            "tenkan": tenkan,
            "kijun": kijun,
            "senkou_a": senkou_a,
            "senkou_b": senkou_b,
            "chikou": chikou,
        }
    )


def supertrend(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    period: int = 10,
    multiplier: float = 3.0,
) -> pd.DataFrame:
    """Supertrend line and direction (1 = uptrend, -1 = downtrend)."""
    atr_series = atr(high, low, close, period)
    hl2 = (high + low) / 2
    upper_basic = hl2 + multiplier * atr_series
    lower_basic = hl2 - multiplier * atr_series

    n = len(close)
    final_upper = np.full(n, np.nan)
    final_lower = np.full(n, np.nan)
    trend = np.full(n, np.nan)

    close_arr = close.to_numpy(dtype=float)
    ub = upper_basic.to_numpy(dtype=float)
    lb = lower_basic.to_numpy(dtype=float)

    for i in range(n):
        if i == 0 or np.isnan(ub[i]) or np.isnan(lb[i]):
            final_upper[i] = ub[i]
            final_lower[i] = lb[i]
            trend[i] = 1.0
            continue
        final_upper[i] = (
            ub[i]
            if (ub[i] < final_upper[i - 1] or close_arr[i - 1] > final_upper[i - 1])
            else final_upper[i - 1]
        )
        final_lower[i] = (
            lb[i]
            if (lb[i] > final_lower[i - 1] or close_arr[i - 1] < final_lower[i - 1])
            else final_lower[i - 1]
        )
        if close_arr[i] > final_upper[i - 1]:
            trend[i] = 1.0
        elif close_arr[i] < final_lower[i - 1]:
            trend[i] = -1.0
        else:
            trend[i] = trend[i - 1]

    st_line = np.where(trend == 1.0, final_lower, final_upper)
    return pd.DataFrame(
        {"supertrend": st_line, "direction": trend}, index=close.index
    )


def anchored_vwap(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    volume: pd.Series,
    start_index: int = 0,
    value: pd.Series | None = None,
) -> pd.Series:
    """Anchored VWAP from ``start_index`` (anchor day included).

    With ``value`` (TSETMC qTotCap, traded value in Rial, adjusted like the prices)
    this is the real average price paid: sum(value) / sum(volume). Without it, the
    typical price (H+L+C)/3 approximates each day's average price; that approximation
    ran 0.1-0.25 % below the real VWAP on these funds, so callers pass ``value``.
    """
    vol = volume.fillna(0.0)
    if value is not None:
        cum_pv = value.fillna(0.0).iloc[start_index:].cumsum()
        cum_v = vol.iloc[start_index:].cumsum().replace(0.0, np.nan)
        return (cum_pv / cum_v).reindex(close.index)
    tp = (high + low + close) / 3
    cum_pv = (tp * vol).iloc[start_index:].cumsum()
    cum_v = vol.iloc[start_index:].cumsum().replace(0.0, np.nan)
    avwap = cum_pv / cum_v
    return avwap.reindex(close.index)


def donchian(
    high: pd.Series, low: pd.Series, period: int = 20
) -> pd.DataFrame:
    """Donchian channel (upper, mid, lower) over ``period`` bars."""
    upper = high.rolling(period, min_periods=period).max()
    lower = low.rolling(period, min_periods=period).min()
    mid = (upper + lower) / 2
    return pd.DataFrame({"upper": upper, "mid": mid, "lower": lower})


def drawdown_stats(close: pd.Series) -> dict[str, float]:
    """Current drawdown, max drawdown and days since the last high."""
    if close.empty:
        return {"current_drawdown_pct": 0.0, "max_drawdown_pct": 0.0, "days_since_high": 0}
    running_max = close.cummax()
    drawdown = close / running_max - 1.0
    current = float(drawdown.iloc[-1] * 100.0)
    max_dd = float(drawdown.min() * 100.0)
    mask = close.to_numpy() == running_max.to_numpy()
    last_high_pos = int(np.where(mask)[0][-1]) if mask.any() else len(close) - 1
    days_since_high = len(close) - 1 - last_high_pos
    return {
        "current_drawdown_pct": current,
        "max_drawdown_pct": max_dd,
        "days_since_high": days_since_high,
    }


def price_limit_flags(
    close: pd.Series, prev_close: pd.Series, limit_pct: float | pd.Series = 4.0
) -> pd.DataFrame:
    """Flag days closing at the daily limit up/down.

    ``limit_pct`` may be a per-row Series: the band changed over time (3/4/6 %).
    """
    change = close / prev_close.replace(0.0, np.nan) - 1.0
    threshold = limit_pct / 100.0
    eps = 1e-4
    limit_up = change >= threshold - eps
    limit_down = change <= -threshold + eps
    return pd.DataFrame({"limit_up": limit_up.fillna(False), "limit_down": limit_down.fillna(False)})


def consecutive_limit_days(flags: pd.Series) -> int:
    """Number of consecutive True values at the end of ``flags``."""
    count = 0
    for value in flags.to_numpy()[::-1]:
        if bool(value):
            count += 1
        else:
            break
    return count


def weekly_confirmation(df: pd.DataFrame) -> int:
    """Weekly trend confirmation: +1 bullish, -1 bearish, 0 mixed.

    Resamples daily OHLC to weekly and checks EMA(10) vs EMA(30) and MACD hist.
    """
    if df is None or df.empty or "date" not in df.columns:
        return 0
    frame = df.copy()
    try:
        frame["dt"] = pd.to_datetime(frame["date"].astype(str), format="%Y%m%d")
    except (ValueError, TypeError):
        return 0
    frame = frame.set_index("dt").sort_index()
    # Saturday-start weeks: bins end on Friday (Iranian market week).
    weekly = frame["close"].resample("W-FRI").last().dropna()
    if len(weekly) < 30:
        return 0
    ema10 = ema(weekly, 10).iloc[-1]
    ema30 = ema(weekly, 30).iloc[-1]
    hist = macd(weekly)["hist"].iloc[-1]
    if pd.isna(ema10) or pd.isna(ema30) or pd.isna(hist):
        return 0
    bullish = ema10 > ema30 and hist > 0
    bearish = ema10 < ema30 and hist < 0
    if bullish:
        return 1
    if bearish:
        return -1
    return 0


def market_regime(adx_value: float | None) -> str:
    """Classify the market regime from ADX: trending / ranging / neutral."""
    if adx_value is None:
        return "neutral"
    if adx_value >= 25:
        return "trending"
    if adx_value <= 20:
        return "ranging"
    return "neutral"


def rolling_volatility(
    close: pd.Series, period: int = 20, annualize: int = 252
) -> pd.Series:
    """Annualised rolling volatility of daily returns, in percent."""
    returns = close.pct_change()
    return returns.rolling(period, min_periods=period).std(ddof=0) * np.sqrt(annualize) * 100


def max_drawdown(close: pd.Series) -> float:
    """Maximum drawdown as a negative percentage (e.g. ``-35.2``)."""
    if close.empty:
        return 0.0
    running_max = close.cummax()
    drawdown = close / running_max - 1.0
    return float(drawdown.min() * 100.0)


def pivot_points(high: float, low: float, close: float) -> dict[str, float]:
    """Classic floor-trader pivot points."""
    p = (high + low + close) / 3
    return {
        "pivot": p,
        "r1": 2 * p - low,
        "s1": 2 * p - high,
        "r2": p + (high - low),
        "s2": p - (high - low),
        "r3": high + 2 * (p - low),
        "s3": low - 2 * (high - p),
    }
