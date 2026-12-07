"""Live analysis engine: structured groups with values + Persian status labels."""
from __future__ import annotations

import datetime as dt
from typing import Any

import numpy as np
import pandas as pd

from fund_monitor.analysis import indicators as ind
from fund_monitor.analysis import signals
from fund_monitor.analysis.flow import analyze_flow
from fund_monitor.config import Config, FundConfig
from fund_monitor.dates import TEHRAN_TZ, gregorian_int_to_jalali, parse_date_to_gregorian_int
from fund_monitor.market_rules import load_market_rules, valid_change_pct
from fund_monitor.risk.stoploss import build_stop_report
from fund_monitor.tracking.pct_alerts import compute_pct_change


def _last(series: pd.Series | None) -> float | None:
    """Value on the LATEST row only. A NaN there means "not computable today" (None);
    it must never fall back to an older day (that showed months-old CMF values)."""
    if series is None or series.empty:
        return None
    value = series.iloc[-1]
    return None if pd.isna(value) else float(value)


def _status(value: float | None, up: float, down: float) -> str:
    if value is None:
        return "نامشخص"
    if value > up:
        return "صعودی"
    if value < down:
        return "نزولی"
    return "خنثی"


def _ohlc(df: pd.DataFrame) -> pd.DataFrame:
    if "adj_close" in df.columns:
        factor = df["adj_factor"] if "adj_factor" in df.columns else 1.0
        return pd.DataFrame(
            {
                "high": df.get("adj_high", df["high"]),
                "low": df.get("adj_low", df["low"]),
                "close": df["adj_close"],
                "volume": df.get("volume", 0.0),
                # Traded value (qTotCap), adjusted like the prices, for the real VWAP.
                "value": df["value"] * factor if "value" in df.columns else np.nan,
            }
        )
    out = df[["high", "low", "close", "volume"]].copy()
    out["value"] = df["value"] if "value" in df.columns else np.nan
    return out



def previous_close(snapshot: dict[str, Any], df: pd.DataFrame, today: int | None = None) -> float | None:
    """Yesterday's closing price for the daily change.

    During the session today's bar is not in the stored daily frame yet, so the
    second-to-last stored close is the close of *two* days ago (the old bug that
    showed +8.84 % instead of +2.72 %). Order of preference:
    1. ``prev_close`` from the live quote (TSETMC priceYesterday);
    2. the last stored raw close when its date is before today;
    3. the second-to-last stored close (today's bar already stored).
    """
    snap_prev = snapshot.get("prev_close")
    if snap_prev:
        try:
            value = float(snap_prev)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            return value
    if df is None or df.empty:
        return None
    raw = df["close"] if "close" in df.columns else df.get("adj_close")
    if raw is None:
        return None
    raw = raw.dropna()
    if raw.empty:
        return None
    if today is None:
        today = int(dt.datetime.now(TEHRAN_TZ).strftime("%Y%m%d"))
    last_date = int(df["date"].iloc[-1]) if "date" in df.columns else today
    if last_date < today:
        return float(raw.iloc[-1])
    return float(raw.iloc[-2]) if len(raw) >= 2 else None

def build_live_analysis(
    snapshot: dict[str, Any],
    df: pd.DataFrame,
    nav_df: pd.DataFrame | None,
    client_df: pd.DataFrame | None,
    fund: FundConfig,
    config: Config,
    *,
    stale: bool = False,
) -> dict[str, Any]:
    """Compute the dashboard analysis groups for one fund."""
    if df is None or df.empty:
        return {
            "fund": fund.symbol, "label": fund.label, "ins_code": fund.ins_code,
            "price": snapshot.get("price"), "stale": stale, "available": False,
            "reason": "داده روزانه موجود نیست",
        }

    ohlc = _ohlc(df)
    close = ohlc["close"]
    high = ohlc["high"]
    low = ohlc["low"]
    volume = ohlc["volume"]
    data_ts = int(df["date"].iloc[-1])

    price = snapshot.get("price") or _last(close)
    prev_close = previous_close(snapshot, df)
    raw_change = (price / prev_close - 1) * 100 if (price and prev_close) else None
    change_pct = valid_change_pct(price, prev_close, load_market_rules(config)) if raw_change is not None else None
    change_invalid = raw_change is not None and change_pct is None
    snap_pct = compute_pct_change(df, fund.start_date)
    pct_since_start = snap_pct.pct_change if snap_pct else None

    # Trend
    ema20 = _last(ind.ema(close, 20))
    ema50 = _last(ind.ema(close, 50))
    slope20 = None
    ema20_series = ind.ema(close, 20)
    if len(ema20_series.dropna()) > 5:
        slope20 = float(ema20_series.iloc[-1] - ema20_series.iloc[-6])
    adx_df = ind.adx(high, low, close)
    adx_val = _last(adx_df["adx"])
    plus_di = _last(adx_df["plus_di"])
    minus_di = _last(adx_df["minus_di"])
    if adx_val is None:
        adx_strength = "نامشخص"
    elif adx_val < 20:
        adx_strength = "ضعیف"
    elif adx_val <= 25:
        adx_strength = "متوسط"
    else:
        adx_strength = "قوی"
    above20 = price > ema20 if (price and ema20) else None
    above50 = price > ema50 if (price and ema50) else None
    trend_status = _status(
        (1 if above20 else -1) + (1 if above50 else -1) if above20 is not None and above50 is not None else None,
        0.5, -0.5,
    )
    trend = {
        "ts": gregorian_int_to_jalali(data_ts),
        "ema20": ema20, "ema50": ema50, "price": price,
        "above_ema20": above20, "above_ema50": above50,
        "cross": ("صعودی" if ema20 and ema50 and ema20 > ema50 else "نزولی" if ema20 and ema50 else "نامشخص"),
        "slope20": slope20,
        "adx": adx_val, "plus_di": plus_di, "minus_di": minus_di, "adx_strength": adx_strength,
        "status": trend_status,
        "meaning": "قیمت نسبت به میانگین‌ها و قدرت روند (ADX).",
    }

    # Momentum
    rsi_val = _last(ind.rsi(close))
    if rsi_val is None:
        rsi_status = "نامشخص"
    elif rsi_val >= 70:
        rsi_status = "اشباع خرید"
    elif rsi_val <= 30:
        rsi_status = "اشباع فروش"
    else:
        rsi_status = "خنثی"
    macd_df = ind.macd(close)
    macd_line = _last(macd_df["macd"])
    macd_signal = _last(macd_df["signal"])
    macd_hist = _last(macd_df["hist"])
    hist_dir = None
    if len(macd_df["hist"].dropna()) >= 2:
        hist_dir = "صعودی" if macd_df["hist"].iloc[-1] >= macd_df["hist"].iloc[-2] else "نزولی"
    momentum_status = _status(
        (1 if (rsi_val or 50) > 55 else -1 if (rsi_val or 50) < 45 else 0)
        + (1 if (macd_hist or 0) > 0 else -1 if (macd_hist or 0) < 0 else 0),
        0.5, -0.5,
    )
    momentum = {
        "ts": gregorian_int_to_jalali(data_ts),
        "rsi": rsi_val, "rsi_status": rsi_status,
        "macd": macd_line, "signal": macd_signal, "hist": macd_hist, "hist_dir": hist_dir,
        "cross": ("صعودی" if macd_line and macd_signal and macd_line > macd_signal else "نزولی" if macd_line and macd_signal else "نامشخص"),
        "status": momentum_status,
        "meaning": "RSI و MACD برای سنجش مومنتوم.",
    }

    # Volatility & stops
    atr_val = _last(ind.atr(high, low, close))
    atr_pct = (atr_val / price * 100) if (atr_val and price) else None
    bb = ind.bollinger(close)
    pct_b = _last(bb["pct_b"])
    bandwidth = _last(bb["bandwidth"])
    squeeze = None
    bw = bb["bandwidth"].dropna()
    if len(bw) >= 20 and bandwidth is not None:
        squeeze = bandwidth <= float(bw.tail(120).quantile(0.2))
    stops = build_stop_report(
        df,
        current_price=price,
        entry_price=fund.entry_price,
        manual_stop=fund.manual_stop,
        manual_stop_pct=fund.manual_stop_pct,
        atr_multiplier=config.risk.atr_multiplier,
        swing_lookback=config.risk.swing_lookback,
        percent_stop=config.risk.percent_stop,
        stop_method=config.risk.stop_method,
        trigger_on=config.risk.trigger_on,
    )
    volatility = {
        "ts": gregorian_int_to_jalali(data_ts),
        "atr": atr_val, "atr_pct": atr_pct,
        "bb_upper": _last(bb["upper"]), "bb_mid": _last(bb["mid"]), "bb_lower": _last(bb["lower"]),
        "pct_b": pct_b, "bandwidth": bandwidth, "squeeze": squeeze,
        "active_stop": stops.active_stop,
        "stops": [
            {"method": lv.method, "price": lv.price, "distance_pct": lv.distance_pct,
             "informational": lv.informational, "note": lv.note}
            for lv in stops.suggested
        ],
        "stop_active": stops.active_stop is not None,
        "status": "هشدار" if (atr_pct is not None and atr_pct > 5) else "عادی",
        "meaning": "ATR و بولینگر؛ حد ضرر فقط با ورود/دستی فعال است.",
    }

    # Volume & flow
    start_index = 0
    if "date" in df.columns:
        start_greg = parse_date_to_gregorian_int(fund.start_date)
        matches = np.where(df["date"].to_numpy() >= start_greg)[0]
        if len(matches):
            start_index = int(matches[0])
    value = ohlc["value"] if ohlc["value"].notna().any() else None
    avwap = _last(ind.anchored_vwap(high, low, close, volume, start_index=start_index, value=value))
    price_vs_vwap = (price / avwap - 1) * 100 if (price and avwap) else None
    cmf = _last(ind.chaikin_money_flow(high, low, close, volume))
    flow = analyze_flow(
        client_df, df,
        window=config.flow.window, zscore_window=config.flow.zscore_window,
        divergence_window=config.flow.divergence_window,
        market_maker_discount=config.flow.market_maker_discount,
    )
    volume_flow = {
        "ts": gregorian_int_to_jalali(data_ts),
        "anchored_vwap": avwap, "price_vs_vwap_pct": price_vs_vwap,
        "cmf": cmf,
        "flow_available": flow.available,
        "flow_label": flow.label if flow.available else "نامشخص",
        "flow_verdict": flow.verdict if flow.available else "نامشخص",
        "net_real_value": flow.metrics.get("net_real_value") if flow.available else None,
        "net_real_5d": flow.metrics.get("net_real_value_5d") if flow.available else None,
        "net_real_10d": flow.metrics.get("net_real_value_10d") if flow.available else None,
        "net_real_20d": flow.metrics.get("net_real_value_20d") if flow.available else None,
        "buyer_power": flow.metrics.get("buyer_power") if flow.available else None,
        "persistence_days": flow.metrics.get("persistence_days") if flow.available else None,
        "flow_zscore": flow.metrics.get("flow_zscore") if flow.available else None,
        "legal_divergence": flow.metrics.get("legal_divergence") if flow.available else None,
        "caveat": "جریان حقوقی شامل بازارگردان است.",
        "status": flow.label if flow.available else "نامشخص",
        "meaning": "VWAP لنگرشده، CMF و جریان پول حقیقی/حقوقی.",
    }

    # Market-specific: bubble + order book
    raw_close = None
    if "close" in df.columns and "date" in df.columns:
        raw_close = pd.Series(
            df["close"].to_numpy(dtype=float),
            index=pd.Index(df["date"].to_numpy(dtype=np.int64)),
        )
    bubble_score, bubble_reasons, bubble_metrics = signals._score_bubble(raw_close, nav_df) if raw_close is not None else (None, [], {})
    book = snapshot.get("book") or {}
    features = snapshot.get("features") or {}
    market_specific = {
        "ts": gregorian_int_to_jalali(data_ts),
        "bubble": bubble_metrics.get("bubble"),
        "bubble_percentile": bubble_metrics.get("bubble_percentile"),
        "bubble_zscore": bubble_metrics.get("bubble_zscore"),
        "bubble_label": bubble_metrics.get("bubble_label", "نامشخص"),
        "nav_source": bubble_metrics.get("nav_source", "نامشخص"),
        "bids": book.get("bids", []),
        "asks": book.get("asks", []),
        "imbalance_1": features.get("imbalance_1"),
        "imbalance_5": features.get("imbalance_5"),
        "spread_pct": features.get("spread_pct"),
        "thick_sell_wall": features.get("thick_sell_wall"),
        "buy_queue_at_limit_up": features.get("buy_queue_at_limit_up"),
        "sell_queue_at_limit_down": features.get("sell_queue_at_limit_down"),
        "book_low_confidence": features.get("low_confidence"),
        "bubble_reasons": bubble_reasons,
        "meaning": "حباب نسبت به تاریخ خودِ صندوق (NAV تقریبی) و عمق بازار.",
    }

    # Bubble from THIS snapshot's price (live last trade in session, else the close) and the
    # latest NAV on or before that day; the history-based label stays as context.
    from fund_monitor.live.strategy_view import live_bubble, queue_state, v1_live_status

    quote_day = int(snapshot["quote_date"]) if snapshot.get("quote_date") else data_ts
    lb = live_bubble(price, nav_df, as_of=quote_day)
    if lb["bubble"] is not None:
        market_specific["bubble_history_label"] = market_specific.get("bubble_label")
        market_specific["bubble"] = lb["bubble"]
        market_specific["bubble_price"] = price
        market_specific["nav_value"] = lb["nav"]
        market_specific["nav_date"] = lb["nav_date"]
        market_specific["bubble_basis"] = ("آخرین معامله" if snapshot.get("price_basis") != "closing"
                                           else "قیمت پایانی") + f" ÷ NAV {lb['nav_date']}"
    # Live view: queue state from the book tokens, V1 status with this price against
    # today's EMA50 exit level (provisional while the day's close is not stored yet).
    provisional = quote_day > data_ts
    live_view = {
        "queue_state": queue_state(features),
        "v1": v1_live_status(price, ema50, atr_val, provisional=provisional),
        "price": price, "quote_date": gregorian_int_to_jalali(quote_day),
        "quote_time": snapshot.get("quote_time"),
        "signal_as_of": gregorian_int_to_jalali(data_ts),
    }

    # Combined verdict
    from fund_monitor.service import fund_signal

    analysis = fund_signal(df, nav_df, client_df, fund, config)
    combined = {
        "ts": gregorian_int_to_jalali(data_ts),
        "score": analysis.score,
        "verdict": analysis.verdict,
        "confidence": analysis.confidence,
        "components": analysis.components,
        "skipped": analysis.skipped,
        "skipped_reasons": analysis.skipped_reasons,
        "reasons": analysis.reasons[:8],
    }

    return {
        "fund": fund.symbol,
        "label": fund.label,
        "ins_code": fund.ins_code,
        "price": price,
        "change_pct": change_pct,
        "prev_close": prev_close,
        "change_invalid": change_invalid,
        "pct_since_start": pct_since_start,
        "stale": stale,
        "available": True,
        "data_ts": gregorian_int_to_jalali(data_ts),
        "snapshot_ts": snapshot.get("ts"),
        # What the price is: "live" (session, last trade) or "closing" (official close).
        "data_kind": "closing" if snapshot.get("price_basis") == "closing" else "live",
        "last_trade": snapshot.get("last_trade"),
        "closing_price": snapshot.get("close"),
        "as_of": gregorian_int_to_jalali(int(snapshot["quote_date"])) if snapshot.get("quote_date")
        else gregorian_int_to_jalali(data_ts),
        "as_of_time": snapshot.get("quote_time"),
        "tradable": snapshot.get("tradable"),
        "state_title": snapshot.get("state_title"),
        "trend": trend,
        "momentum": momentum,
        "volatility": volatility,
        "volume_flow": volume_flow,
        "market_specific": market_specific,
        "combined": combined,
        "live_view": live_view,
    }


def build_daily_analysis(storage: Any, fund: FundConfig, config: Config) -> dict[str, Any]:
    """Every detail-page section from ONE input: the latest stored daily close.

    Header, sections and stop card all use the same close and the same ``as_of``
    (ATR %, stop distances and VWAP distance included). The stored live payload is
    never read here; it serves only /#live during market hours. The order book is
    the latest stored one and carries its own timestamp.
    """
    import json as _json

    from fund_monitor.agent.market import order_book_features, parse_order_book
    from fund_monitor.market_rules import band
    from fund_monitor.service import adjusted_frame

    ins_code = fund.ins_code or ""
    df = adjusted_frame(storage, ins_code) if ins_code else pd.DataFrame()
    if df.empty:
        return {"fund": fund.symbol, "label": fund.label, "available": False,
                "reason": "داده روزانه موجود نیست", "data_kind": "daily"}
    last = df.iloc[-1]
    factor = float(last["adj_factor"]) if "adj_factor" in df.columns and pd.notna(last["adj_factor"]) else 1.0
    close = float(last["adj_close"])
    prev = float(last["prev_close"]) * factor if pd.notna(last.get("prev_close")) and float(last["prev_close"] or 0) > 0 \
        else (float(df.iloc[-2]["adj_close"]) if len(df) >= 2 else 0.0)
    rules = load_market_rules(config)
    lo, hi = band(prev, rules, date=int(last["date"])) if prev > 0 else (0.0, 0.0)

    state = storage.get_market_state(ins_code) or {}
    book_raw: dict[str, Any] = {}
    if state.get("book_json"):
        try:
            book_raw = _json.loads(state["book_json"]) or {}
        except ValueError:
            book_raw = {}
    # Never mix sources: the daily block only keeps the CLOSING book of the same day as the
    # daily close. A book from a later day (e.g. this morning's) belongs to the live block.
    daily_day = int(last["date"])
    book_day = int(state["d_even"]) if state.get("d_even") else None
    dropped_book_day = None
    if book_raw and book_day != daily_day:
        dropped_book_day = book_day
        book_raw = {}
    book = parse_order_book(book_raw)
    snapshot = {
        "ts": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "price": close, "close": close, "prev_close": prev or None,
        "last_trade": float(last["last"]) * factor if "last" in df.columns and pd.notna(last["last"]) else None,
        "quote_date": int(last["date"]), "price_basis": "closing",
        "book": {"bids": [lv.__dict__ for lv in book.bids], "asks": [lv.__dict__ for lv in book.asks]},
        "features": order_book_features(book, close, hi or None, lo or None),
        "tradable": None if state.get("tradable") is None else bool(state["tradable"]),
        "state_title": state.get("state_title") or "",
    }
    payload = build_live_analysis(
        snapshot, df, storage.get_nav_df(ins_code), storage.get_client_type_df(ins_code),
        fund, config, stale=False,
    )
    payload["data_kind"] = "daily"
    # Numbers the AI text must quote (never compute): see live/strategy_view.py.
    from fund_monitor.live.strategy_view import ai_context

    payload.update(ai_context(storage, fund, config, df, atr=(payload.get("volatility") or {}).get("atr"),
                              bubble=(payload.get("market_specific") or {}).get("bubble")))
    market = payload.get("market_specific") or {}
    # The book is a separate, possibly older observation: show when it was taken.
    market["book_ts"] = state.get("updated_at") if book_raw else None
    market["book_date"] = gregorian_int_to_jalali(int(state["d_even"])) if book_raw and state.get("d_even") else None
    market["book_time"] = state.get("h_even") if book_raw else None
    if dropped_book_day:
        market["book_note"] = (f"دفتر سفارش {gregorian_int_to_jalali(dropped_book_day)} با قیمت‌های پایانی "
                               f"{gregorian_int_to_jalali(daily_day)} هم‌منبع نیست و اینجا استفاده نشد")
    daily_label = f"پایانی {gregorian_int_to_jalali(daily_day)}"
    for key in ("trend", "momentum", "volatility", "volume_flow", "market_specific", "combined", "strategy"):
        if isinstance(payload.get(key), dict):
            payload[key]["source"] = daily_label
    if book_raw:
        market["book_source"] = f"دفتر سفارش پایانی {gregorian_int_to_jalali(daily_day)}"
    live = live_block(config, fund, df, payload)
    payload["live"] = live
    payload["sources"] = {
        "daily": daily_label,
        "live": live["source"] if live else None,
        "order_book": (live["order_book"]["source"] if live and live.get("order_book")
                       else market.get("book_source")),
    }
    if live:
        # The AI's "current" is the live price; the daily close stays next to it.
        payload["current"] = {**payload.get("current", {}), "live_price": live["last_trade"],
                              "live_time": live["time"], "live_change_pct": live["change_pct"],
                              "live_queue_state": live["queue_state"], "market_open": True}
    return payload


def _utcnow() -> dt.datetime:
    """Clock for the live block (patched in tests)."""
    return dt.datetime.now(dt.UTC)


def live_block(config: Config, fund: FundConfig, df: pd.DataFrame, daily_payload: dict[str, Any]) -> dict[str, Any] | None:
    """The live snapshot for the detail page, only while the market is open and the live
    payload is fresh and from a later day than the daily close. Returns None otherwise
    (and then no live order book is used anywhere)."""
    from fund_monitor.agent.calendar import TEHRAN, market_state
    from fund_monitor.agent.config import load_agent_config
    from fund_monitor.agent.store import AgentStore
    from fund_monitor.calendar_utils import holidays
    from fund_monitor.live.store import LiveStore

    with AgentStore(config.app.database_path) as agent_store:
        session = market_state(load_agent_config(agent_store), holidays(config), _utcnow())
    if session != "open":
        return None
    with LiveStore(config.app.database_path) as live_store:
        lp = live_store.get_analysis(fund.symbol) or {}
        st = live_store.get_state(fund.symbol) or {}
        interval = live_store.interval_minutes()
    if lp.get("data_kind") != "live" or not lp.get("price"):
        return None
    last_ok = st.get("last_success_ts") or lp.get("snapshot_ts")
    try:
        ts = dt.datetime.fromisoformat(str(last_ok))
        ts = ts if ts.tzinfo else ts.replace(tzinfo=dt.UTC)
    except (TypeError, ValueError):
        return None
    if _utcnow() - ts > dt.timedelta(minutes=3 * interval):
        return None                                   # stale live data: not shown as live
    view = lp.get("live_view") or {}
    daily_day = int(df["date"].iloc[-1])
    today = _utcnow().astimezone(TEHRAN).date()
    if daily_day >= today.year * 10000 + today.month * 100 + today.day:
        return None                                   # today's close already stored: no separate live block
    hhmm = ts.astimezone(TEHRAN).strftime("%H:%M")
    qt = lp.get("as_of_time")
    if qt:
        q = f"{int(qt):06d}"
        hhmm = f"{q[:2]}:{q[2:4]}"
    m = lp.get("market_specific") or {}
    book = None
    if m.get("bids") or m.get("asks"):
        book = {"source": f"دفتر سفارش زنده {hhmm}", "bids": m.get("bids"), "asks": m.get("asks"),
                "imbalance_1": m.get("imbalance_1"), "imbalance_5": m.get("imbalance_5"),
                "spread_pct": m.get("spread_pct")}
    return {
        "source": f"زنده {hhmm}",
        "last_trade": lp.get("last_trade") or lp.get("price"),
        "price": lp.get("price"),
        "previous_close": lp.get("prev_close"),
        "change_pct": lp.get("change_pct"),
        "time": hhmm,
        "date": lp.get("as_of"),
        "queue_state": view.get("queue_state") or "نامشخص",
        "v1": view.get("v1") or {},
        "bubble": m.get("bubble"), "nav_date": m.get("nav_date"),
        "order_book": book,
    }
