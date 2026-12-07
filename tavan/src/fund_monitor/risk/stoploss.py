"""Stop-loss logic.

Key rules (Round 3):
- Suggested stops without an entry price are **informational only** (relative to
  the current price) and never trigger alerts.
- A position (entry) or a manual stop is required for an *active* stop.
- The initial stop is fixed at the entry date; the trailing (Chandelier) stop is
  computed only from the entry date and is monotonic non-decreasing.
- ``active_stop = max(initial/manual, trailing)``; trigger when the latest low or
  close (configurable) is at or below the active stop.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from fund_monitor.analysis.indicators import atr


@dataclass
class StopLevel:
    method: str
    price: float
    distance_pct: float
    note: str = ""
    informational: bool = False


@dataclass
class PositionState:
    ins_code: str
    entry_date: int | None = None
    entry_price: float | None = None
    initial_stop: float | None = None
    manual_stop: float | None = None
    manual_stop_pct: float | None = None
    highest_since_entry: float | None = None
    trailing_stop: float | None = None
    status: str = "open"


@dataclass
class StopLossReport:
    current_price: float
    manual: StopLevel | None = None
    suggested: list[StopLevel] = field(default_factory=list)
    trailing_stop: float | None = None
    active_stop: float | None = None
    triggered: bool = False
    trigger_price: float | None = None
    trigger_on: str = "close"
    position: PositionState | None = None
    position_units: int | None = None


def _ohlc(df: pd.DataFrame) -> pd.DataFrame:
    """Prefer adjusted OHLC columns when present; keep ``date`` if available."""
    out = pd.DataFrame(index=df.index)
    if "date" in df.columns:
        out["date"] = df["date"].to_numpy()
    if "adj_close" in df.columns:
        out["high"] = df.get("adj_high", df["high"]).to_numpy()
        out["low"] = df.get("adj_low", df["low"]).to_numpy()
        out["close"] = df["adj_close"].to_numpy()
    else:
        out["high"] = df["high"].to_numpy()
        out["low"] = df["low"].to_numpy()
        out["close"] = df["close"].to_numpy()
    return out


def _distance_pct(current: float, stop: float) -> float:
    if current <= 0:
        return 0.0
    return (current - stop) / current * 100.0


def manual_stop_level(
    current_price: float,
    *,
    manual_stop: float | None = None,
    manual_stop_pct: float | None = None,
    entry_price: float | None = None,
) -> StopLevel | None:
    """Manual stop from an absolute price or a percent below the entry price."""
    if manual_stop is not None and manual_stop > 0:
        return StopLevel(
            method="manual",
            price=float(manual_stop),
            distance_pct=_distance_pct(current_price, manual_stop),
            note="قیمت دستی",
        )
    if manual_stop_pct is not None and entry_price is not None and entry_price > 0:
        price = entry_price * (1 - manual_stop_pct / 100.0)
        return StopLevel(
            method="manual_pct",
            price=price,
            distance_pct=_distance_pct(current_price, price),
            note=f"{manual_stop_pct:.1f}% زیر قیمت ورود",
        )
    return None


def atr_stop_level(
    df: pd.DataFrame,
    *,
    current_price: float | None = None,
    entry_price: float | None = None,
    multiplier: float = 2.0,
    period: int = 14,
) -> StopLevel | None:
    """ATR stop: ``base - multiplier * ATR`` (base = entry or current)."""
    ohlc = _ohlc(df)
    if len(ohlc) < period + 1:
        return None
    atr_series = atr(ohlc["high"], ohlc["low"], ohlc["close"], period).dropna()
    if atr_series.empty:
        return None
    atr_value = float(atr_series.iloc[-1])
    current = current_price if current_price is not None else float(ohlc["close"].iloc[-1])
    base = entry_price if entry_price is not None else current
    price = base - multiplier * atr_value
    if price <= 0:
        return None
    return StopLevel(
        method="atr",
        price=price,
        distance_pct=_distance_pct(current, price),
        note=f"{multiplier:g}×ATR",
        informational=entry_price is None,
    )


def swing_low_stop_level(
    df: pd.DataFrame,
    *,
    current_price: float | None = None,
    lookback: int = 20,
) -> StopLevel | None:
    """Stop at the lowest low of the last ``lookback`` bars."""
    ohlc = _ohlc(df)
    if ohlc.empty:
        return None
    window = ohlc.tail(lookback)
    price = float(window["low"].min())
    current = current_price if current_price is not None else float(ohlc["close"].iloc[-1])
    if price <= 0:
        return None
    return StopLevel(
        method="swing_low",
        price=price,
        distance_pct=_distance_pct(current, price),
        note=f"کف {lookback} روزه",
        informational=True,
    )


def percent_stop_level(
    current_price: float, percent: float = 10.0, entry_price: float | None = None
) -> StopLevel | None:
    """Stop a fixed percent below the entry (or current price if no entry)."""
    base = entry_price if entry_price is not None else current_price
    if base <= 0 or percent <= 0:
        return None
    price = base * (1 - percent / 100.0)
    return StopLevel(
        method="percent",
        price=price,
        distance_pct=_distance_pct(current_price, price),
        note=f"{percent:.1f}%",
        informational=entry_price is None,
    )


def initial_stop_at_entry(
    df: pd.DataFrame,
    entry_date: int,
    entry_price: float,
    *,
    method: str = "atr",
    atr_multiplier: float = 2.0,
    period: int = 14,
    swing_lookback: int = 20,
    percent_stop: float = 10.0,
) -> float | None:
    """Compute the fixed initial stop using data up to ``entry_date``."""
    ohlc = _ohlc(df)
    if "date" not in ohlc.columns:
        return None
    sub = ohlc[ohlc["date"] <= entry_date]
    if sub.empty or entry_price <= 0:
        return None
    if method == "swing":
        price = float(sub["low"].tail(swing_lookback).min())
    elif method == "percent":
        price = entry_price * (1 - percent_stop / 100.0)
    else:  # atr
        if len(sub) < period + 1:
            return None
        atr_series = atr(sub["high"], sub["low"], sub["close"], period).dropna()
        if atr_series.empty:
            return None
        price = entry_price - atr_multiplier * float(atr_series.iloc[-1])
    return price if price > 0 else None


def trailing_stop_from_entry(
    df: pd.DataFrame,
    entry_date: int,
    *,
    multiplier: float = 2.0,
    period: int = 14,
) -> tuple[float | None, float | None]:
    """Chandelier trailing stop computed only from ``entry_date``.

    Returns ``(trailing_stop, highest_since_entry)``. The trailing stop is
    monotonic non-decreasing (``cummax``).
    """
    ohlc = _ohlc(df)
    if "date" not in ohlc.columns:
        return None, None
    mask = ohlc["date"] >= entry_date
    sub = ohlc[mask]
    if sub.empty:
        return None, None
    atr_full = atr(ohlc["high"], ohlc["low"], ohlc["close"], period)
    atr_sub = atr_full[mask]
    highest = sub["high"].cummax()
    raw = highest - multiplier * atr_sub
    trailing = raw.cummax()
    trailing_value = float(trailing.iloc[-1]) if not trailing.dropna().empty else None
    highest_value = float(highest.iloc[-1])
    return trailing_value, highest_value


def trailing_stop_series(
    df: pd.DataFrame,
    *,
    multiplier: float = 2.0,
    period: int = 14,
) -> pd.Series:
    """Whole-history Chandelier series (kept for backward compatibility)."""
    ohlc = _ohlc(df)
    if ohlc.empty:
        return pd.Series(dtype=float)
    atr_series = atr(ohlc["high"], ohlc["low"], ohlc["close"], period)
    highest = ohlc["high"].cummax()
    raw = highest - multiplier * atr_series
    return raw.cummax()


def update_position(
    df: pd.DataFrame,
    position: PositionState,
    *,
    atr_multiplier: float = 2.0,
    period: int = 14,
) -> PositionState:
    """Update highest-since-entry and trailing stop (never moves down)."""
    if position.entry_date is None or position.entry_price is None:
        return position
    trailing, highest = trailing_stop_from_entry(
        df, position.entry_date, multiplier=atr_multiplier, period=period
    )
    if highest is not None:
        position.highest_since_entry = max(position.highest_since_entry or 0.0, highest)
    if trailing is not None:
        position.trailing_stop = max(position.trailing_stop or -np.inf, trailing)
    return position


def evaluate_trigger(
    df: pd.DataFrame, active_stop: float | None, trigger_on: str = "close"
) -> tuple[bool, float | None]:
    """Triggered if the latest low/close is at or below ``active_stop``."""
    if active_stop is None:
        return False, None
    ohlc = _ohlc(df)
    if ohlc.empty:
        return False, None
    last = ohlc.iloc[-1]
    price = float(last["low"] if trigger_on == "low" else last["close"])
    return price <= active_stop, price


def position_size(
    capital: float,
    risk_per_trade_pct: float,
    entry_price: float,
    stop_price: float,
) -> int:
    """Units to buy so that hitting the stop risks ``risk_per_trade_pct`` of capital."""
    if capital <= 0 or risk_per_trade_pct <= 0 or entry_price <= 0:
        return 0
    per_unit_risk = entry_price - stop_price
    if per_unit_risk <= 0:
        return 0
    risk_amount = capital * risk_per_trade_pct / 100.0
    return int(np.floor(risk_amount / per_unit_risk))


def build_stop_report(
    df: pd.DataFrame,
    *,
    current_price: float | None = None,
    entry_price: float | None = None,
    manual_stop: float | None = None,
    manual_stop_pct: float | None = None,
    position: PositionState | None = None,
    atr_multiplier: float = 2.0,
    swing_lookback: int = 20,
    percent_stop: float = 10.0,
    stop_method: str = "atr",
    trigger_on: str = "close",
    capital: float | None = None,
    risk_per_trade_pct: float | None = None,
) -> StopLossReport:
    """Build a stop-loss report. Only an entry or manual stop yields an active stop."""
    ohlc = _ohlc(df)
    current = current_price if current_price is not None else float(ohlc["close"].iloc[-1])
    pos = position or PositionState(ins_code="")

    effective_entry = pos.entry_price if pos.entry_price is not None else entry_price
    effective_manual = pos.manual_stop if pos.manual_stop is not None else manual_stop
    effective_manual_pct = (
        pos.manual_stop_pct if pos.manual_stop_pct is not None else manual_stop_pct
    )

    report = StopLossReport(current_price=current, trigger_on=trigger_on, position=pos)
    report.manual = manual_stop_level(
        current,
        manual_stop=effective_manual,
        manual_stop_pct=effective_manual_pct,
        entry_price=effective_entry,
    )

    # Suggested stops are informational unless an entry exists.
    suggested: list[StopLevel] = []
    atr_level = atr_stop_level(
        df, current_price=current, entry_price=effective_entry, multiplier=atr_multiplier
    )
    if atr_level:
        suggested.append(atr_level)
    swing_level = swing_low_stop_level(df, current_price=current, lookback=swing_lookback)
    if swing_level:
        suggested.append(swing_level)
    pct_level = percent_stop_level(current, percent_stop, entry_price=effective_entry)
    if pct_level:
        suggested.append(pct_level)
    report.suggested = suggested

    if effective_entry is not None and pos.entry_date is not None:
        pos = update_position(df, pos, atr_multiplier=atr_multiplier)
        if pos.initial_stop is None:
            pos.initial_stop = initial_stop_at_entry(
                df,
                pos.entry_date,
                effective_entry,
                method=stop_method,
                atr_multiplier=atr_multiplier,
                swing_lookback=swing_lookback,
                percent_stop=percent_stop,
            )
        candidates = [
            pos.initial_stop,
            report.manual.price if report.manual else None,
            pos.trailing_stop,
        ]
        valid = [c for c in candidates if c is not None]
        report.active_stop = max(valid) if valid else None
        report.trailing_stop = pos.trailing_stop
        report.position = pos
    elif report.manual is not None:
        # Manual stop without an entry is still an active stop.
        report.active_stop = report.manual.price
        report.trailing_stop = None
    else:
        report.active_stop = None
        report.trailing_stop = None

    report.triggered, report.trigger_price = evaluate_trigger(df, report.active_stop, trigger_on)

    if (
        capital is not None
        and risk_per_trade_pct is not None
        and report.active_stop is not None
        and effective_entry is not None
    ):
        report.position_units = position_size(
            capital, risk_per_trade_pct, effective_entry, report.active_stop
        )

    return report
