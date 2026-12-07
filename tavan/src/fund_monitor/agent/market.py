"""Agent market snapshot: price, NAV/bubble, flow, indicators, order book."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.trend import trend_features
from fund_monitor.analysis.flow import analyze_flow
from fund_monitor.config import Config, FundConfig
from fund_monitor.data.provider import MarketDataProvider
from fund_monitor.data.storage import Storage
from fund_monitor.logging_setup import get_logger
from fund_monitor.service import adjusted_frame, fund_signal

logger = get_logger(__name__)


@dataclass
class OrderBookLevel:
    price: float
    volume: float
    orders: float


@dataclass
class OrderBook:
    bids: list[OrderBookLevel] = field(default_factory=list)
    asks: list[OrderBookLevel] = field(default_factory=list)


def parse_order_book(payload: dict[str, Any] | None) -> OrderBook:
    """Parse ``bestLimits`` (a 5-level snapshot) into bids/asks.

    ``bestLimitsHistory`` is a change log (one row per level update during the day),
    not a snapshot: it is first replayed to the book at the end of the day.
    """
    if not payload:
        return OrderBook()
    if not payload.get("bestLimits") and payload.get("bestLimitsHistory"):
        from fund_monitor.data.provider import book_at

        payload = book_at(payload["bestLimitsHistory"])
    items = payload.get("bestLimits") or []
    bids: list[OrderBookLevel] = []
    asks: list[OrderBookLevel] = []
    for item in items:
        p_dem = float(item.get("pMeDem") or 0)
        p_of = float(item.get("pMeOf") or 0)
        if p_dem > 0:
            bids.append(
                OrderBookLevel(p_dem, float(item.get("qTitMeDem") or 0), float(item.get("zOrdMeDem") or 0))
            )
        if p_of > 0:
            asks.append(
                OrderBookLevel(p_of, float(item.get("qTitMeOf") or 0), float(item.get("zOrdMeOf") or 0))
            )
    bids.sort(key=lambda x: x.price, reverse=True)
    asks.sort(key=lambda x: x.price)
    return OrderBook(bids=bids[:5], asks=asks[:5])


def order_book_features(
    book: OrderBook,
    last_price: float | None,
    limit_up: float | None = None,
    limit_down: float | None = None,
) -> dict[str, Any]:
    bid1 = book.bids[0].volume if book.bids else 0.0
    ask1 = book.asks[0].volume if book.asks else 0.0
    bid5 = sum(b.volume for b in book.bids)
    ask5 = sum(a.volume for a in book.asks)
    # No book (or an empty one) means "unknown", never 0.00.
    imb1 = (bid1 - ask1) / (bid1 + ask1) if (bid1 + ask1) > 0 else None
    imb5 = (bid5 - ask5) / (bid5 + ask5) if (bid5 + ask5) > 0 else None
    best_bid = book.bids[0].price if book.bids else None
    best_ask = book.asks[0].price if book.asks else None
    spread_pct = None
    if best_bid and best_ask and (best_bid + best_ask) > 0:
        spread_pct = (best_ask - best_bid) / ((best_ask + best_bid) / 2) * 100.0
    other_asks = [a.volume for a in book.asks[1:]]
    avg_other = sum(other_asks) / len(other_asks) if other_asks else 0.0
    thick_sell_wall = bool(book.asks) and ask1 > 0 and ask1 >= 3 * max(1.0, avg_other) and ask1 > 2 * max(bid1, 1.0)
    buy_queue_at_limit_up = bool(
        limit_up and best_bid and best_bid >= limit_up * 0.999 and ask1 == 0
    )
    sell_queue_at_limit_down = bool(
        limit_down and best_ask and best_ask <= limit_down * 1.001 and bid1 == 0
    )
    return {
        "bid_volume_1": bid1,
        "ask_volume_1": ask1,
        "bid_volume_5": bid5,
        "ask_volume_5": ask5,
        "imbalance_1": round(imb1, 4) if imb1 is not None else None,
        "imbalance_5": round(imb5, 4) if imb5 is not None else None,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "spread_pct": round(spread_pct, 4) if spread_pct is not None else None,
        "thick_sell_wall": thick_sell_wall,
        "buy_queue_at_limit_up": buy_queue_at_limit_up,
        "sell_queue_at_limit_down": sell_queue_at_limit_down,
        "low_confidence": not book.bids and not book.asks,
    }


def _book_to_dict(book: OrderBook) -> dict[str, Any]:
    return {
        "bids": [{"price": b.price, "volume": b.volume, "orders": b.orders} for b in book.bids],
        "asks": [{"price": a.price, "volume": a.volume, "orders": a.orders} for a in book.asks],
    }


def build_snapshot(
    provider: MarketDataProvider,
    storage: Storage,
    fund: FundConfig,
    config: Config,
    agent_cfg: AgentConfig,
    *,
    now: dt.datetime | None = None,
    price_basis: str = "last",
    fetch_book: bool = True,
) -> dict[str, Any]:
    """Fetch the quote (+ order book) and build one market snapshot for a fund."""
    ins_code = fund.ins_code or ""
    quote = provider.get_last_price(ins_code) if ins_code else None
    book_raw = provider.get_order_book(ins_code) if (ins_code and fetch_book) else None
    return assemble_snapshot(quote, book_raw, storage, fund, config, now=now, price_basis=price_basis)


def assemble_snapshot(
    quote: Any,
    book_raw: dict[str, Any] | None,
    storage: Storage,
    fund: FundConfig,
    config: Config,
    *,
    now: dt.datetime | None = None,
    price_basis: str = "last",
) -> dict[str, Any]:
    """Build a snapshot from an already-fetched quote (no network).

    ``price_basis``: "last" (in session: last trade pDrCotVal) or "closing" (market
    closed: official close pClosing). Both prices are always included.
    """
    ins_code = fund.ins_code or ""
    df = adjusted_frame(storage, ins_code) if ins_code else None

    last_price = float(quote.last) if quote and quote.last else None
    close = float(quote.close) if quote and quote.close else None
    prev_close = float(quote.prev_close) if quote and quote.prev_close else None
    high = float(quote.high) if quote and quote.high else None
    low = float(quote.low) if quote and quote.low else None
    volume = float(quote.volume) if quote and quote.volume else None
    value = float(quote.value) if quote and quote.value else None

    nav = None
    nav_row = storage.get_latest_nav(ins_code) if ins_code else None
    if nav_row is not None and nav_row.redeem > 0:
        nav = nav_row.redeem
    basis = close if close else (last_price or 0.0)
    bubble = (basis / nav - 1.0) if (nav and basis) else None

    flow = None
    analysis = None
    if df is not None and not df.empty:
        if close is None:
            close = float(df["close"].iloc[-1])
        if high is None:
            high = float(df["high"].iloc[-1])
        if low is None:
            low = float(df["low"].iloc[-1])
        flow = analyze_flow(
            storage.get_client_type_df(ins_code),
            df,
            window=config.flow.window,
            zscore_window=config.flow.zscore_window,
            divergence_window=config.flow.divergence_window,
            market_maker_discount=config.flow.market_maker_discount,
        )
        analysis = fund_signal(
            df, storage.get_nav_df(ins_code), storage.get_client_type_df(ins_code), fund, config
        )

    limit_pct = config.analysis.limit_pct
    limit_up = prev_close * (1 + limit_pct / 100.0) if prev_close else None
    limit_down = prev_close * (1 - limit_pct / 100.0) if prev_close else None

    book = parse_order_book(book_raw)
    features = order_book_features(book, last_price or close, limit_up, limit_down)

    if price_basis == "closing":
        price = close or last_price
    else:
        price = last_price or close
    ts = (now or dt.datetime.now(dt.UTC)).isoformat(timespec="seconds")
    return {
        "symbol": fund.symbol,
        "label": fund.label,
        "ins_code": ins_code,
        "ts": ts,
        "price": price,
        "price_basis": price_basis,
        "last_trade": last_price,          # pDrCotVal
        "quote_date": int(quote.date) if quote and quote.date else None,      # dEven
        "quote_time": int(getattr(quote, "h_even", 0) or 0) or None,          # hEven, Tehran
        "state_title": getattr(quote, "state_title", "") if quote else "",
        "tradable": getattr(quote, "tradable", None) if quote else None,
        "close": close,
        "prev_close": prev_close,
        "high": high,
        "low": low,
        "volume": volume,
        "value": value,
        "nav": nav,
        "bubble": bubble,
        "limit_up": limit_up,
        "limit_down": limit_down,
        "book": _book_to_dict(book),
        "features": features,
        # Trend regime / exits / trailing stop inputs, from the stored daily closes.
        "trend": trend_features(df) if df is not None and not df.empty else {},
        "flow": {
            "available": bool(flow and flow.available),
            "verdict": flow.verdict if flow else None,
            "label": flow.label if flow else None,
            "score": flow.score if flow else None,
            "metrics": {
                "relative_flow": flow.metrics.get("relative_flow") if flow else None,
                "flow_zscore": flow.metrics.get("flow_zscore") if flow else None,
                "persistence_days": flow.metrics.get("persistence_days") if flow else None,
                "price_flow_divergence": flow.metrics.get("price_flow_divergence") if flow else None,
            },
        },
        "analysis": {
            "verdict": analysis.verdict if analysis else None,
            "score": analysis.score if analysis else None,
            "confidence": analysis.confidence if analysis else 0.0,
            "data_coverage": analysis.data_coverage if analysis else 0.0,
            "signal_confidence": analysis.signal_confidence if analysis else 0.0,
            "reasons": analysis.reasons[:5] if analysis else [],
            "skipped": analysis.skipped if analysis else [],
        },
    }
