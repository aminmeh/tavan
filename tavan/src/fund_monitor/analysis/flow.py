"""Money-flow analysis: is real (حقیقی) money entering or leaving a fund?

Data comes from TSETMC's client-type history (real = I, legal = N). Values are in
Rial. When the API omits values, we approximate value from volume using the daily
average trade price (``qTotCap / qTotTran5J``) — documented approximation.

Note: for ETFs/leveraged funds the legal side often includes market makers and
fund managers, so legal flow is shown as context and weighted lower.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from fund_monitor.analysis import indicators as ind
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)

VERDICT_STRONG_INFLOW = "ورود قوی پول حقیقی"
VERDICT_INFLOW = "ورود پول حقیقی"
VERDICT_NEUTRAL = "خنثی"
VERDICT_OUTFLOW = "خروج پول حقیقی"
VERDICT_STRONG_OUTFLOW = "خروج قوی پول حقیقی"


@dataclass
class FlowResult:
    score: float
    verdict: str
    label: str  # "ورود" | "خروج" | "خنثی"
    reasons: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    available: bool = True


def _safe_div(a: float, b: float) -> float | None:
    if b is None or b == 0 or np.isnan(b):
        return None
    return a / b


def _clip(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return float(max(low, min(high, value)))


def _verdict(score: float) -> tuple[str, str]:
    if score >= 40:
        return VERDICT_STRONG_INFLOW, "ورود"
    if score >= 15:
        return VERDICT_INFLOW, "ورود"
    if score > -15:
        return VERDICT_NEUTRAL, "خنثی"
    if score > -40:
        return VERDICT_OUTFLOW, "خروج"
    return VERDICT_STRONG_OUTFLOW, "خروج"


def _prepare(client_df: pd.DataFrame, price_df: pd.DataFrame | None) -> pd.DataFrame:
    df = client_df.sort_values("date").reset_index(drop=True).copy()
    if price_df is not None and not price_df.empty:
        cols = [c for c in ("date", "high", "low", "close", "volume", "value") if c in price_df.columns]
        prices = price_df[cols].copy()
        df = df.merge(prices, on="date", how="left")
        if "volume" in df.columns and "value" in df.columns:
            vol = df["volume"].replace(0, np.nan)
            df["avg_price"] = df["value"] / vol
        else:
            df["avg_price"] = np.nan
    else:
        df["avg_price"] = np.nan

    # Net real flow: prefer provided values, fall back to volume * avg price.
    net_value = df["buy_i_value"].fillna(0.0) - df["sell_i_value"].fillna(0.0)
    fallback = (df["buy_i_volume"].fillna(0.0) - df["sell_i_volume"].fillna(0.0)) * df[
        "avg_price"
    ].fillna(0.0)
    use_fallback = (df["buy_i_value"].fillna(0.0) == 0) & (df["sell_i_value"].fillna(0.0) == 0)
    df["net_real_value"] = np.where(use_fallback, fallback, net_value)
    df["net_real_volume"] = df["buy_i_volume"].fillna(0.0) - df["sell_i_volume"].fillna(0.0)
    df["net_legal_value"] = df["buy_n_value"].fillna(0.0) - df["sell_n_value"].fillna(0.0)
    df["traded_value"] = df["buy_i_value"].fillna(0.0) + df["buy_n_value"].fillna(0.0)

    buy_count = df["buy_i_count"].replace(0, np.nan)
    sell_count = df["sell_i_count"].replace(0, np.nan)
    df["per_capita_buy"] = df["buy_i_volume"] / buy_count
    df["per_capita_sell"] = df["sell_i_volume"] / sell_count
    df["buyer_power"] = df["per_capita_buy"] / df["per_capita_sell"].replace(0, np.nan)
    return df


def _persistence(net_values: np.ndarray) -> int:
    """Consecutive days (ending today) with the same net-flow sign."""
    if len(net_values) == 0:
        return 0
    sign = np.sign(net_values[-1])
    if sign == 0:
        return 0
    count = 0
    for value in net_values[::-1]:
        if np.sign(value) == sign:
            count += 1
        else:
            break
    return count if sign > 0 else -count


def analyze_flow(
    client_df: pd.DataFrame,
    price_df: pd.DataFrame | None = None,
    *,
    window: int = 10,
    zscore_window: int = 60,
    divergence_window: int = 10,
    market_maker_discount: float = 0.3,
) -> FlowResult:
    """Compute a money-flow verdict from client-type and price data."""
    if client_df is None or client_df.empty:
        return FlowResult(
            score=0.0,
            verdict=VERDICT_NEUTRAL,
            label="نامشخص",
            reasons=["داده جریان پول (حقیقی/حقوقی) موجود نیست."],
            metrics={},
            available=False,
        )

    df = _prepare(client_df, price_df)
    latest = df.iloc[-1]
    metrics: dict[str, Any] = {}

    net_values = df["net_real_value"].to_numpy(dtype=float)
    metrics["net_real_value"] = float(net_values[-1])
    metrics["net_real_volume"] = float(latest["net_real_volume"])
    metrics["net_legal_value"] = float(latest["net_legal_value"])

    for horizon in (5, 10, 20):
        metrics[f"net_real_value_{horizon}d"] = float(np.nansum(net_values[-horizon:]))

    # Buyer power (real).
    buyer_power = latest.get("buyer_power")
    buyer_power = float(buyer_power) if pd.notna(buyer_power) else None
    metrics["buyer_power"] = buyer_power
    metrics["per_capita_buy"] = float(latest["per_capita_buy"]) if pd.notna(latest["per_capita_buy"]) else None
    metrics["per_capita_sell"] = float(latest["per_capita_sell"]) if pd.notna(latest["per_capita_sell"]) else None

    # Flow z-score vs its own recent history, EXCLUDING today.
    prior = df["net_real_value"].iloc[:-1].tail(zscore_window)
    std = float(prior.std(ddof=0))
    mean = float(prior.mean())
    zscore = (float(net_values[-1]) - mean) / std if std > 0 else 0.0
    metrics["flow_zscore"] = zscore
    if "close" in df.columns:
        missing_price_days = int(df["close"].isna().sum())
        metrics["missing_price_days"] = missing_price_days
        if missing_price_days:
            logger.warning(
                "Flow: %d client-type day(s) have no matching price row.", missing_price_days
            )

    # Persistence.
    streak = _persistence(net_values)
    metrics["persistence_days"] = streak

    # Relative flow vs 20-day average traded value.
    avg_traded = float(df["traded_value"].tail(20).mean())
    relative_flow = _safe_div(float(net_values[-1]), avg_traded)
    metrics["relative_flow"] = relative_flow

    # Legal vs real divergence.
    legal = float(latest["net_legal_value"])
    real = float(net_values[-1])
    legal_divergence = None
    if legal > 0 and real < 0:
        legal_divergence = "legal_buying_real_selling"
    elif legal < 0 and real > 0:
        legal_divergence = "legal_selling_real_buying"
    metrics["legal_divergence"] = legal_divergence

    # Price-flow divergence.
    divergence = _price_flow_divergence(df, divergence_window)
    metrics["price_flow_divergence"] = divergence

    # Volume-based indicators (OHLCV) if available.
    cmf = ad = force = None
    if price_df is not None and not price_df.empty and {"high", "low", "close", "volume"} <= set(price_df.columns):
        p = price_df.sort_values("date")
        # Same (adjusted) prices as every other indicator; value of the LATEST day only.
        hi = p["adj_high"] if "adj_high" in p.columns else p["high"]
        lo = p["adj_low"] if "adj_low" in p.columns else p["low"]
        cl = p["adj_close"] if "adj_close" in p.columns else p["close"]
        cmf_series = ind.chaikin_money_flow(hi, lo, cl, p["volume"])
        last_cmf = cmf_series.iloc[-1] if not cmf_series.empty else None
        cmf = None if last_cmf is None or pd.isna(last_cmf) else float(last_cmf)
        ad_series = ind.accumulation_distribution(p["high"], p["low"], p["close"], p["volume"])
        ad = float(ad_series.iloc[-1]) if not ad_series.empty else None
        force_series = ind.force_index(p["close"], p["volume"]).dropna()
        force = float(force_series.iloc[-1]) if not force_series.empty else None
    metrics.update({"cmf": cmf, "ad_line": ad, "force_index": force})

    # --- Score components ---------------------------------------------------
    components: dict[str, float] = {}
    if relative_flow is not None:
        components["relative_flow"] = _clip(relative_flow / 0.15) * 100
    if buyer_power is not None:
        components["buyer_power"] = _clip((buyer_power - 1.0) / 0.5) * 100
    components["zscore"] = _clip(zscore / 2.0) * 100
    if streak != 0:
        components["persistence"] = _clip(streak / 5.0) * 100
    if divergence == "distribution":
        components["divergence"] = -60.0
    elif divergence == "accumulation":
        components["divergence"] = 60.0
    if cmf is not None:
        components["cmf"] = _clip(cmf / 0.2) * 100
    # Legal-side flow is context only (market makers/fund managers), so it is
    # discounted before contributing to the score.
    if relative_flow is not None and avg_traded > 0:
        legal_relative = legal / avg_traded
        components["legal_flow"] = _clip(legal_relative / 0.15) * 100 * market_maker_discount

    metrics["components"] = {k: round(v, 2) for k, v in components.items()}
    score = round(float(np.mean(list(components.values()))), 2) if components else 0.0
    verdict, label = _verdict(score)

    reasons = _build_reasons(
        streak, buyer_power, zscore, divergence, relative_flow, legal_divergence, score
    )
    return FlowResult(
        score=score,
        verdict=verdict,
        label=label,
        reasons=reasons,
        metrics=metrics,
        available=True,
    )


def _price_flow_divergence(df: pd.DataFrame, window: int) -> str | None:
    if "close" not in df.columns or len(df) < window + 1:
        return None
    closes = df["close"].to_numpy(dtype=float)
    if np.isnan(closes[-1]) or np.isnan(closes[-window - 1]):
        return None
    price_change = closes[-1] / closes[-window - 1] - 1.0
    cum_flow = np.nancumsum(df["net_real_value"].to_numpy(dtype=float))
    flow_change = cum_flow[-1] - cum_flow[-window - 1]
    if price_change > 0.01 and flow_change < 0:
        return "distribution"
    # Accumulation: price roughly flat (small band) while real flow is positive.
    if -0.03 <= price_change <= 0.01 and flow_change > 0:
        return "accumulation"
    return None


def _build_reasons(
    streak: int,
    buyer_power: float | None,
    zscore: float,
    divergence: str | None,
    relative_flow: float | None,
    legal_divergence: str | None,
    score: float,
) -> list[str]:
    reasons: list[str] = []
    if streak >= 3:
        reasons.append(f"{streak} روز متوالی ورود پول حقیقی.")
    elif streak <= -3:
        reasons.append(f"{abs(streak)} روز متوالی خروج پول حقیقی.")
    if buyer_power is not None and buyer_power >= 1.2:
        reasons.append(f"قدرت خریدار حقیقی بالاست ({buyer_power:.2f}).")
    elif buyer_power is not None and buyer_power <= 0.8:
        reasons.append(f"قدرت خریدار حقیقی پایین است ({buyer_power:.2f}).")
    if abs(zscore) >= 2:
        reasons.append(f"جریان پول امروز غیرعادی است (z={zscore:.1f}).")
    if divergence == "distribution":
        reasons.append("واگرایی منفی با قیمت (احتمال توزیع).")
    elif divergence == "accumulation":
        reasons.append("واگرایی مثبت با قیمت (احتمال انباشت).")
    if relative_flow is not None and abs(relative_flow) >= 0.05:
        reasons.append(f"جریان خالص حقیقی {relative_flow * 100:.1f}٪ ارزش معاملات است.")
    if legal_divergence == "legal_buying_real_selling":
        reasons.append("خرید حقوقی هم‌زمان با فروش حقیقی (نقش بازارگردان را در نظر بگیرید).")
    elif legal_divergence == "legal_selling_real_buying":
        reasons.append("فروش حقوقی هم‌زمان با خرید حقیقی.")
    if not reasons:
        reasons.append("جریان پول حقیقی معنادار نیست.")
    return reasons


def flow_series(client_df: pd.DataFrame, price_df: pd.DataFrame | None = None) -> pd.DataFrame:
    """Return a date-indexed frame with cumulative net real flow and price (for charts)."""
    if client_df is None or client_df.empty:
        return pd.DataFrame(columns=["date", "cum_net_real_value", "close"])
    df = _prepare(client_df, price_df)
    df["cum_net_real_value"] = df["net_real_value"].cumsum()
    cols = ["date", "cum_net_real_value", "net_real_value"]
    if "close" in df.columns:
        cols.append("close")
    return df[cols]


def rank_by_flow(results: dict[str, FlowResult]) -> list[tuple[str, FlowResult]]:
    """Rank funds by relative flow (descending); unavailable funds go last."""
    def key(item: tuple[str, FlowResult]) -> float:
        flow = item[1]
        rel = flow.metrics.get("relative_flow")
        return rel if rel is not None else -1e9

    return sorted(results.items(), key=key, reverse=True)
