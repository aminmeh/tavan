"""Numbers the AI analysis must quote and never compute: the active strategy's exit
level and state for one fund, secondary stop levels, and the bubble vs the other funds.

Every level is computed here, rounded to whole toman, and passed in the payload.
"""
from __future__ import annotations

import statistics
from typing import Any

import pandas as pd

from fund_monitor.dates import gregorian_int_to_jalali

HOLD, NEAR, EXIT = "نگه‌دار", "نزدیک خروج", "بفروش در بازگشایی"
NO_POSITION = "بدون موقعیت"
PEER_POINTS = 5.0            # bubble vs the peer median, in percentage points
POSITIVE_VETO_PCT = 5.0      # absolute rule, positive side only: no new buy above +5 %
V7_TRAIL = 0.75              # V7: exit below 75 % of the highest close since entry

RULES = {
    "V0": "خرید و نگه‌داری؛ قاعدهٔ خروج ندارد",
    "V1": "نگه‌داری تا وقتی قیمت پایانی بالای EMA50 است؛ پایانی زیر EMA50 = فروش در بازگشایی روز بعد",
    "V2": "خروج وقتی قیمت پایانی زیر EMA50×0.98 بسته شود (ورود بالای EMA50×1.02)",
    "V3": "یک سیگنال بازار: شاخص هم‌وزن صندوق‌ها زیر EMA50×0.98 = فروش همه در بازگشایی",
    "V4": "یک سیگنال بازار: شاخص کل زیر EMA50×0.98 = فروش همه در بازگشایی",
    "V5": "سیگنال پایه (V2/V3/V4) + نصف‌کردن موقعیت در نوسان بالا",
    "V6": "حد ضرر متحرک روی قیمت پایانی: بالاترین پایانی از ورود − ۳×ATR14؛ پایانی زیر آن = فروش در بازگشایی",
    "V7": "حد ضرر متحرک ۲۵٪: پایانی زیر ۰٫۷۵ × بالاترین پایانی از ورود = فروش در بازگشایی",
}


def _ema50(close: pd.Series) -> pd.Series:
    from fund_monitor.strategies.variants import _ema

    return _ema(close)


def _state(close: float, level: float | None, near_gap: float | None) -> str | None:
    if level is None:
        return None
    if close < level:
        return EXIT
    if near_gap is not None and close - level <= near_gap:
        return NEAR
    return HOLD


def _entry(user_position: dict[str, Any] | None,
           paper_position: dict[str, Any] | None) -> tuple[int | None, float | None, str | None]:
    """(entry date YYYYMMDD, entry price, source): the user's position on the fund page
    first (storage ``positions``), else the paper agent's open position."""
    up = user_position or {}
    if up.get("entry_date") and (up.get("status") or "open") == "open":
        return int(up["entry_date"]), up.get("entry_price"), "ورود ثبت‌شده در صفحهٔ صندوق"
    if paper_position and float(paper_position.get("quantity") or 0) > 0 and paper_position.get("opened_at"):
        day = str(paper_position["opened_at"])[:10].replace("-", "")
        if day.isdigit():
            return int(day), float(paper_position.get("avg_cost") or 0) or None, "موقعیت معامله‌گر کاغذی"
    return None, None, None


def strategy_exit(
    df: pd.DataFrame, mode: str, *, atr: float | None,
    user_position: dict[str, Any] | None = None, position: dict[str, Any] | None = None,
    market_level: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Exit rule, exact exit level and state of the active strategy for this fund.

    ``df`` is the adjusted daily frame (``adj_close``); the latest row is "today".
    «نزدیک خروج» = the close is above the exit level by at most one ATR(14).
    """
    closes = df["adj_close"].astype(float).reset_index(drop=True)
    dates = df["date"].astype(int).reset_index(drop=True)
    close = float(closes.iloc[-1])
    out: dict[str, Any] = {
        "mode": mode, "rule": RULES.get(mode, mode), "close": round(close),
        "close_date": gregorian_int_to_jalali(int(dates.iloc[-1])),
        "exit_level": None, "exit_level_name": None, "state": None,
        "distance_pct": None, "near_rule": "فاصلهٔ قیمت پایانی تا سطح خروج حداکثر ۱×ATR14",
    }
    level: float | None = None
    if mode in ("V1", "V2"):
        ema = _ema50(closes)
        e = float(ema.iloc[-1]) if pd.notna(ema.iloc[-1]) else None
        if e is not None:
            level = e if mode == "V1" else e * 0.98
            out["exit_level_name"] = "EMA50" if mode == "V1" else "EMA50×0.98"
            out["ema50"] = round(e)
    elif mode in ("V6", "V7"):
        day, price, source = _entry(user_position, position)
        if day is None:
            out["state"] = NO_POSITION
            out["note"] = "ورودی ثبت نشده؛ سطح خروج پس از ورود از بالاترین پایانی محاسبه می‌شود"
            return out
        since = closes[dates >= day]
        if since.empty:
            out["state"] = NO_POSITION
            return out
        highest = float(since.max())
        out.update({"entry_date": gregorian_int_to_jalali(day), "entry_price": price, "entry_source": source,
                    "highest_close_since_entry": round(highest)})
        if mode == "V7":
            level = highest * V7_TRAIL
            out["exit_level_name"] = "بالاترین پایانی از ورود × ۰٫۷۵"
        elif atr:
            level = max(price or 0.0, highest) - 3 * atr
            out["exit_level_name"] = "max(ورود، بالاترین پایانی از ورود) − ۳×ATR14"
            if position and position.get("stop_price"):
                level = max(level, float(position["stop_price"]))   # never lowered
    elif mode in ("V3", "V4", "V5") and market_level:
        out.update({k: market_level[k] for k in ("signal_series", "signal_value", "signal_date") if k in market_level})
        out["exit_level"] = market_level.get("exit_level")
        out["exit_level_name"] = market_level.get("exit_level_name")
        out["state"] = market_level.get("state")
        out["near_rule"] = "فاصلهٔ سری سیگنال تا سطح خروج حداکثر ۱×میانگین تغییر روزانهٔ ۱۴ روزه"
        return out
    elif mode == "V0":
        out["state"] = HOLD
        out["note"] = "در V0 فروش فقط با تغییر استراتژی"
        return out
    if level is not None:
        out["exit_level"] = round(level)
        out["distance_pct"] = round((close / level - 1) * 100, 1)
        out["state"] = _state(close, level, atr)
    return out


def market_exit(config: Any, storage: Any, mode: str, v5_base: str = "V3") -> dict[str, Any] | None:
    """V3/V4/V5: exit level and state of the market signal series (one for all funds)."""
    from fund_monitor.strategies.variants import composite_level, index_level, load_universe

    base = v5_base if mode == "V5" else mode
    if base not in ("V3", "V4"):
        return None
    u = load_universe(config, storage)
    series = composite_level(u) if base == "V3" else index_level(u)
    if series is None or len(series) < 60:
        return None
    ema = _ema50(series.reset_index(drop=True))
    value, e = float(series.iloc[-1]), float(ema.iloc[-1])
    level = e * 0.98
    step = float(series.pct_change().abs().tail(14).mean() * value)
    return {"signal_series": "شاخص هم‌وزن صندوق‌ها" if base == "V3" else "شاخص کل",
            "signal_value": round(value, 4 if base == "V3" else 0),
            "signal_date": gregorian_int_to_jalali(int(series.index[-1])),
            "exit_level": round(level, 4 if base == "V3" else 0), "exit_level_name": "EMA50×0.98 سری سیگنال",
            "state": _state(value, level, step)}


def secondary_stops(close: float, atr: float | None, *, highest_since_entry: float | None,
                    percent_stop: float) -> list[dict[str, Any]]:
    """Secondary information only; each level is computed here with its exact formula."""
    rows: list[tuple[str, float]] = []
    if atr:
        rows += [("قیمت پایانی − ۲×ATR14", close - 2 * atr), ("قیمت پایانی − ۳×ATR14", close - 3 * atr)]
        if highest_since_entry:
            rows.append(("بالاترین پایانی از ورود − ۳×ATR14", highest_since_entry - 3 * atr))
    rows.append((f"قیمت پایانی − {percent_stop:g}٪", close * (1 - percent_stop / 100)))
    return [{"name": n, "price": round(p), "distance_pct": round((p / close - 1) * 100, 1)} for n, p in rows]


def peer_bubble(bubble_pct: float | None, peers: dict[str, float]) -> dict[str, Any]:
    """Bubble vs the median bubble of the OTHER funds on the same day (points)."""
    out: dict[str, Any] = {"bubble_pct": None if bubble_pct is None else round(bubble_pct, 1),
                           "peer_median_pct": None, "peer_count": len(peers), "gap_points": None,
                           "label": "نامشخص",
                           "positive_veto": bubble_pct is not None and bubble_pct > POSITIVE_VETO_PCT,
                           "rule": f"≥{PEER_POINTS:g} واحد بالاتر از میانهٔ هم‌گروه‌ها = گران‌تر، "
                                   f"≥{PEER_POINTS:g} واحد پایین‌تر = ارزان‌تر؛ حباب مثبت بالای "
                                   f"+{POSITIVE_VETO_PCT:g}٪ = خرید تازه ممنوع"}
    if bubble_pct is None or len(peers) < 2:
        return out
    med = statistics.median(peers.values())
    gap = bubble_pct - med
    out.update({"peer_median_pct": round(med, 1), "gap_points": round(gap, 1),
                "label": ("گران‌تر از هم‌گروه‌ها" if gap >= PEER_POINTS
                          else "ارزان‌تر از هم‌گروه‌ها" if gap <= -PEER_POINTS else "هم‌سطح")})
    return out


def peer_bubbles_on(storage: Any, config: Any, date: int, exclude_code: str) -> dict[str, float]:
    """Raw bubble (%) of every other fund on ``date``: its close that day / NAV on or before it."""
    from fund_monitor.data.symbols import cached_ins_codes

    codes = cached_ins_codes(config, storage)
    out: dict[str, float] = {}
    for f in config.funds:
        code = f.ins_code or codes.get(f.symbol)
        if not code or code == exclude_code:
            continue
        prices = storage.get_prices_df(code)
        nav = storage.get_nav_df(code)
        if prices.empty or nav is None or nav.empty:
            continue
        row = prices[(prices["date"] == date) & (prices["volume"].fillna(0) > 0)]
        nav_rows = nav[(nav["date"] <= date) & (nav["redeem"] > 0)]
        if row.empty or nav_rows.empty:
            continue
        out[f.symbol] = (float(row["close"].iloc[-1]) / float(nav_rows["redeem"].iloc[-1]) - 1) * 100
    return out


def ai_context(storage: Any, fund: Any, config: Any, df: pd.DataFrame, *, atr: float | None,
               bubble: float | None) -> dict[str, Any]:
    """Everything the AI text must quote: current close + date, the active strategy's exit,
    secondary stops and the bubble vs peers. Computed here; the model chooses nothing."""
    from fund_monitor.agent.calendar import market_state
    from fund_monitor.agent.config import load_agent_config
    from fund_monitor.agent.store import AgentStore
    from fund_monitor.calendar_utils import holidays

    with AgentStore(config.app.database_path) as store:
        cfg = load_agent_config(store)
        paper = store.get_position(store.default_session_id, fund.ins_code or "")
    mode = cfg.strategy_mode
    session = market_state(cfg, holidays(config))
    user_pos = storage.get_position(fund.ins_code or "")
    mkt = market_exit(config, storage, mode, cfg.v5_base) if mode in ("V3", "V4", "V5") else None
    exit_ = strategy_exit(df, mode, atr=atr, user_position=user_pos, position=paper, market_level=mkt)
    dates = df["date"].astype(int)
    close = float(df["adj_close"].iloc[-1])
    current = {
        "close": round(close), "date": gregorian_int_to_jalali(int(dates.iloc[-1])),
        "basis": "قیمت پایانی", "market_session": session,
        "market_open": session == "open",
        "previous_close": round(float(df["adj_close"].iloc[-2])) if len(df) >= 2 else None,
        "previous_close_date": gregorian_int_to_jalali(int(dates.iloc[-2])) if len(df) >= 2 else None,
    }
    peers = peer_bubbles_on(storage, config, int(dates.iloc[-1]), fund.ins_code or "")
    return {
        "current": current,
        "strategy": exit_,
        "stop_levels_secondary": secondary_stops(
            close, atr, highest_since_entry=exit_.get("highest_close_since_entry"),
            percent_stop=config.risk.percent_stop),
        "bubble_vs_peers": peer_bubble(None if bubble is None else bubble * 100, peers),
    }


# -- live helpers (board + detail page) ------------------------------------------
QUEUE_SELL, QUEUE_BUY, QUEUE_NONE, QUEUE_UNKNOWN = "صف فروش", "صف خرید", "عادی", "نامشخص"
EMA_ALPHA = 2 / (50 + 1)


def queue_state(features: dict[str, Any] | None) -> str:
    """From the order-book tokens: sell queue = best ask at the lower limit with no bid
    volume; buy queue = best bid at the upper limit with no ask volume."""
    f = features or {}
    if f.get("sell_queue_at_limit_down"):
        return QUEUE_SELL
    if f.get("buy_queue_at_limit_up"):
        return QUEUE_BUY
    if f.get("low_confidence") or f.get("book_low_confidence") or (
            f.get("best_bid") is None and f.get("best_ask") is None and f.get("imbalance_1") is None):
        return QUEUE_UNKNOWN
    return QUEUE_NONE


def v1_live_status(price: float | None, ema50_last_close: float | None, atr: float | None,
                   *, provisional: bool) -> dict[str, Any]:
    """V1 with the live price: today's EMA50 exit level = yesterday's EMA50 updated with the
    live price (``provisional``), or the EMA50 itself when the price is that day's close."""
    if not price or not ema50_last_close:
        return {"level": None, "state": None, "distance_pct": None, "text": "نامشخص"}
    level = ema50_last_close + EMA_ALPHA * (price - ema50_last_close) if provisional else ema50_last_close
    dist = (level / price - 1) * 100          # how far the price may fall to the exit (negative)
    if price < level:
        state, text = EXIT, "زیر سطح خروج (فروش در صورت پایانی)"
    elif atr and price - level <= atr:
        state, text = NEAR, f"نزدیک خروج · تا خروج −{abs(dist):.1f}%"
    else:
        state, text = HOLD, f"نگه‌دار · تا خروج −{abs(dist):.1f}%"
    return {"level": round(level), "state": state, "distance_pct": round(dist, 1), "text": text,
            "provisional": provisional}


def live_bubble(price: float | None, nav_df: Any, as_of: int | None = None) -> dict[str, Any]:
    """Bubble from the given price and the latest NAV (on or before ``as_of``), with its date."""
    out: dict[str, Any] = {"bubble": None, "nav": None, "nav_date": None}
    if not price or nav_df is None or getattr(nav_df, "empty", True):
        return out
    nav = nav_df[nav_df["redeem"] > 0]
    if as_of is not None:
        nav = nav[nav["date"] <= int(as_of)]
    if nav.empty:
        return out
    row = nav.iloc[-1]
    out.update({"bubble": float(price) / float(row["redeem"]) - 1.0, "nav": float(row["redeem"]),
                "nav_date": gregorian_int_to_jalali(int(row["date"]))})
    return out


def peer_tag(bubble_pct: float | None, others: list[float]) -> tuple[str, float | None]:
    """«گران‌تر / هم‌سطح / ارزان‌تر از هم‌گروه‌ها» vs the median of the other funds (±5 points)."""
    if bubble_pct is None or len(others) < 2:
        return "نامشخص", None
    med = statistics.median(others)
    gap = bubble_pct - med
    tag = ("گران‌تر از هم‌گروه‌ها" if gap >= PEER_POINTS else
           "ارزان‌تر از هم‌گروه‌ها" if gap <= -PEER_POINTS else "هم‌سطح")
    return tag, med
