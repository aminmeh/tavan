"""Adjusted price series and data-quality checks.

TSETMC's price-adjustment records expose, for each corporate event, the adjusted
close (``pClosing``) and the unadjusted close (``pClosingNotAdjusted``) on the
event date. The factor to apply to all prices *before* the event is
``pClosing / pClosingNotAdjusted`` (typically < 1 for a dividend), which removes
the artificial price drop and yields a continuous series.

Capital increases are handled similarly with ``old_shares / new_shares`` when no
price-adjustment record already covers the same date (to avoid double counting).
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta

import numpy as np
import pandas as pd

from fund_monitor.data.models import Adjustment, ShareChange
from fund_monitor.dates import gregorian_int_to_date, is_trading_weekday

_PRICE_COLS = ("open", "high", "low", "close")


def compute_adjustment_factors(
    adjustments: Iterable[Adjustment],
    share_changes: Iterable[ShareChange] | None = None,
) -> list[tuple[int, float]]:
    """Return ``[(event_date, factor), ...]`` sorted ascending, one per date.

    ``factor`` multiplies prices on days strictly before ``event_date``.
    """
    factors: dict[int, float] = {}

    for adj in adjustments:
        raw = adj.raw or {}
        adjusted = _num(raw.get("pClosing"))
        unadjusted = _num(raw.get("pClosingNotAdjusted"))
        if adjusted is not None and unadjusted and adjusted > 0 and unadjusted > 0:
            factors[adj.date] = adjusted / unadjusted

    for change in share_changes or []:
        if change.date in factors:
            # A price-adjustment record already covers this date; prefer it.
            continue
        if change.old_shares > 0 and change.new_shares > 0:
            factors[change.date] = change.old_shares / change.new_shares

    return sorted(factors.items())


def _num(value: object) -> float | None:
    try:
        if value is None:
            return None
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def apply_adjustments(
    df: pd.DataFrame,
    factors: list[tuple[int, float]],
) -> pd.DataFrame:
    """Return a copy of ``df`` with ``adj_factor`` and ``adj_*`` price columns.

    ``df`` must contain a ``date`` column (Gregorian ``YYYYMMDD`` ints) and the
    OHLC columns. The result is sorted ascending by date.
    """
    out = df.sort_values("date").reset_index(drop=True).copy()
    if out.empty:
        for col in _PRICE_COLS:
            out[f"adj_{col}"] = pd.Series(dtype="float64")
        out["adj_factor"] = pd.Series(dtype="float64")
        return out

    if not factors:
        out["adj_factor"] = 1.0
        for col in _PRICE_COLS:
            if col in out.columns:
                out[f"adj_{col}"] = out[col].astype(float)
        return out

    event_dates = np.array([d for d, _ in factors], dtype=np.int64)
    event_factors = np.array([f for _, f in factors], dtype=float)

    # suffix[i] = product of event_factors[i:] ; suffix[len] = 1
    suffix = np.ones(len(event_factors) + 1, dtype=float)
    for i in range(len(event_factors) - 1, -1, -1):
        suffix[i] = suffix[i + 1] * event_factors[i]

    # First event strictly after each bar date.
    idx = np.searchsorted(event_dates, out["date"].to_numpy(dtype=np.int64), side="right")
    per_bar = suffix[idx]
    out["adj_factor"] = per_bar
    for col in _PRICE_COLS:
        if col in out.columns:
            out[f"adj_{col}"] = out[col].astype(float) * per_bar
    return out


def quality_report(df: pd.DataFrame) -> dict[str, object]:
    """Summarise data quality: coverage, zero-volume days, missing trading days."""
    if df.empty:
        return {
            "rows": 0,
            "first_date": None,
            "last_date": None,
            "zero_volume_days": 0,
            "halted_days": 0,
            "non_positive_close": 0,
            "missing_trading_days": 0,
            "coverage_ratio": 0.0,
        }

    dates = sorted(int(d) for d in df["date"].tolist())
    first, last = dates[0], dates[-1]
    present = set(dates)

    volume = df["volume"].fillna(0) if "volume" in df.columns else pd.Series(0.0, index=df.index)
    trades = df["trades"].fillna(0) if "trades" in df.columns else pd.Series(0.0, index=df.index)
    close = df["close"].fillna(0) if "close" in df.columns else pd.Series(0.0, index=df.index)
    zero_volume = int((volume <= 0).sum())
    # A halted day has no trades and no volume.
    halted = int(((volume <= 0) & (trades <= 0)).sum())
    non_positive_close = int((close <= 0).sum())

    expected = _count_trading_days(first, last)
    missing = max(expected - len(present), 0)
    coverage = (len(present) / expected) if expected else 0.0

    return {
        "rows": len(dates),
        "first_date": first,
        "last_date": last,
        "zero_volume_days": zero_volume,
        "halted_days": halted,
        "non_positive_close": non_positive_close,
        "missing_trading_days": missing,
        "coverage_ratio": round(coverage, 4),
    }


def _count_trading_days(first: int, last: int) -> int:
    """Count Saturday..Wednesday days between two Gregorian ``YYYYMMDD`` ints."""
    start = gregorian_int_to_date(first)
    end = gregorian_int_to_date(last)
    if end < start:
        return 0
    count = 0
    current = start
    one_day = timedelta(days=1)
    while current <= end:
        if is_trading_weekday(current.year * 10000 + current.month * 100 + current.day):
            count += 1
        current = current + one_day
    return count


def build_adjusted_frame(
    df: pd.DataFrame,
    adjustments: Iterable[Adjustment],
    share_changes: Iterable[ShareChange] | None = None,
) -> pd.DataFrame:
    """Convenience helper: compute factors and return the adjusted frame."""
    factors = compute_adjustment_factors(adjustments, share_changes)
    return apply_adjustments(df, factors)
