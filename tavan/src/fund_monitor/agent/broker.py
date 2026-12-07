"""Paper broker: virtual wallet, realistic order matching, fees, stops.

Fills walk the recorded order book, respect the daily price band and tick size,
never over-fill, never sell more than held, never let cash go negative, and are
written atomically (cash + position + trade + order in one transaction).
"""
from __future__ import annotations

import datetime as dt
import math
import threading
from typing import Any

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.market import OrderBook, OrderBookLevel
from fund_monitor.agent.store import AgentStore
from fund_monitor.logging_setup import get_logger
from fund_monitor.market_rules import MarketRules, in_band, round_to_tick, tick_for

logger = get_logger(__name__)
_RESET_LOCK = threading.Lock()

DEFAULT_INITIAL_RIAL = 100_000_000 * 10  # 100,000,000 toman


def book_from_snapshot(snapshot: dict[str, Any]) -> OrderBook:
    book = snapshot.get("book") or {}
    bids = [OrderBookLevel(float(b["price"]), float(b["volume"]), float(b.get("orders", 0))) for b in book.get("bids", [])]
    asks = [OrderBookLevel(float(a["price"]), float(a["volume"]), float(a.get("orders", 0))) for a in book.get("asks", [])]
    return OrderBook(bids=bids, asks=asks)


class PaperBroker:
    def __init__(
        self, store: AgentStore, cfg: AgentConfig, session_id: int | None = None,
        rules: MarketRules | None = None,
    ) -> None:
        self.store = store
        self.cfg = cfg
        self.session_id = session_id or store.default_session_id
        self.rules = rules or MarketRules()
        self.last_stop_reason: str | None = None

    # -- wallet --------------------------------------------------------------
    def cash(self) -> float:
        return self.store.get_cash(self.session_id)

    def positions(self) -> list[dict[str, Any]]:
        return self.store.list_positions(self.session_id)

    def positions_value(self, prices: dict[str, float]) -> float:
        return sum(
            float(p["quantity"]) * float(prices.get(p["ins_code"]) or p["avg_cost"])
            for p in self.positions()
        )

    def equity(self, prices: dict[str, float]) -> float:
        return self.cash() + self.positions_value(prices)

    def reserved_cash(self) -> float:
        total = 0.0
        for order in self.store.list_open_orders(self.session_id):
            if order["side"] == "BUY":
                remaining = float(order["quantity"]) - float(order["filled_qty"] or 0)
                total += remaining * float(order["limit_price"] or 0) * (1 + self.rules.fee_buy)
        return total

    def buying_power(self) -> float:
        return max(0.0, self.cash() - self.reserved_cash())

    def sellable_qty(self, ins_code: str) -> float:
        pos = self.store.get_position(self.session_id, ins_code)
        held = float(pos["quantity"]) if pos else 0.0
        pending = 0.0
        for order in self.store.list_open_orders(self.session_id):
            if order["side"] == "SELL" and order["ins_code"] == ins_code:
                pending += float(order["quantity"]) - float(order["filled_qty"] or 0)
        return max(0.0, held - pending)

    def ensure_initial_capital(self, amount_rial: float = DEFAULT_INITIAL_RIAL) -> None:
        if not self.store.list_transactions(self.session_id):
            self.store.set_cash(self.session_id, amount_rial)
            self.store.add_transaction(self.session_id, "initial", amount_rial, "سرمایه اولیه")

    def _has_exposure(self) -> bool:
        return bool(self.positions()) or bool(self.store.list_open_orders(self.session_id))

    def set_initial_capital(self, amount_rial: float) -> None:
        if amount_rial <= 0:
            raise ValueError("amount must be positive")
        if self._has_exposure():
            raise ValueError("ابتدا بازنشانی کنید (موقعیت/سفارش باز وجود دارد)")
        self.reset(amount_rial)

    def deposit(self, amount_rial: float) -> None:
        if amount_rial <= 0:
            raise ValueError("amount must be positive")
        with self.store.transaction():
            self.store.set_cash(self.session_id, self.cash() + amount_rial)
            self.store.add_transaction(self.session_id, "deposit", amount_rial, "واریز")

    def withdraw(self, amount_rial: float) -> bool:
        if amount_rial <= 0 or amount_rial > self.cash():
            return False
        with self.store.transaction():
            self.store.set_cash(self.session_id, self.cash() - amount_rial)
            self.store.add_transaction(self.session_id, "withdraw", amount_rial, "برداشت")
        return True

    RESET_DEDUPE_SECONDS = 5.0

    def _is_duplicate_reset(self, initial_rial: float, now: dt.datetime) -> bool:
        """True when this reset would change nothing.

        Either the same reset ran < 5 s ago (double click / retried request), or the
        wallet is still exactly in its last reset state (that reset, same amount, cash
        untouched, no position, no open order) - resetting again would only add a row.
        """
        txs = self.store.list_transactions(self.session_id)
        if not txs:
            return False
        last = txs[-1]
        if last["type"] not in ("reset", "initial"):
            return False
        if abs(float(last["amount_rial"]) - float(initial_rial)) >= 0.5:
            return False
        try:
            prev = dt.datetime.fromisoformat(str(last["created_at"]))
            if prev.tzinfo is None:
                prev = prev.replace(tzinfo=dt.UTC)
            if 0 <= (now - prev).total_seconds() < self.RESET_DEDUPE_SECONDS:
                return True
        except ValueError:
            pass
        untouched = (abs(self.cash() - float(initial_rial)) < 0.5 and not self.positions()
                     and not self.store.list_open_orders(self.session_id))
        if not untouched:
            return False
        trades = self.store.epoch_trades(self.session_id)
        return not trades

    def reset(self, initial_rial: float = DEFAULT_INITIAL_RIAL, *, ts: str | None = None) -> bool:
        """Start a new accounting epoch: cancel orders, drop positions, set cash.

        Idempotent: returns False (and writes nothing) when the reset would change
        nothing - see ``_is_duplicate_reset``. Serialized in-process, so two
        concurrent requests (a double click) cannot both pass the check.
        """
        now = dt.datetime.fromisoformat(ts) if ts else dt.datetime.now(dt.UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=dt.UTC)
        with _RESET_LOCK:
            if self._is_duplicate_reset(initial_rial, now):
                return False
            self._do_reset(initial_rial, ts)
        return True

    def _do_reset(self, initial_rial: float, ts: str | None) -> None:
        with self.store.transaction():
            self.store.cancel_open_orders(self.session_id, ts=ts)
            for pos in self.positions():
                self.store.delete_position(self.session_id, pos["ins_code"])
            self.store.set_cash(self.session_id, initial_rial)
            self.store.add_transaction(self.session_id, "reset", initial_rial, "بازنشانی", ts=ts)

    # -- fills ---------------------------------------------------------------
    def _fee(self, side: str, value: float) -> float:
        if side == "BUY":
            return value * self.rules.fee_buy
        return value * (self.rules.fee_sell + self.rules.sell_tax)

    def _walk(self, levels: list[OrderBookLevel], qty: float) -> tuple[float, float]:
        remaining, notional, filled = qty, 0.0, 0.0
        for level in levels:
            if remaining <= 0:
                break
            take = min(remaining, level.volume)
            if take <= 0:
                continue
            notional += take * level.price
            filled += take
            remaining -= take
        return filled, (notional / filled if filled > 0 else 0.0)

    def _try_fill(
        self, side: str, qty: float, order_type: str, limit_price: float | None,
        book: OrderBook, last_price: float | None, lo: float, hi: float,
        day_volume: float | None, ts: str | None,
    ) -> tuple[float, float, bool, str]:
        """Return (filled, avg_price, low_confidence, reason)."""
        levels = book.asks if side == "BUY" else book.bids
        if limit_price:
            if side == "BUY":
                levels = [lv for lv in levels if lv.price <= limit_price + 1e-9]
            else:
                levels = [lv for lv in levels if lv.price >= limit_price - 1e-9]
        if levels:
            fillable = sum(lv.volume for lv in levels)
            # Cap by a share of the day's traded volume.
            if day_volume and day_volume > 0:
                cap = day_volume * self.rules.max_fill_pct_of_day_volume / 100.0
                fillable = min(fillable, cap)
            filled, avg = self._walk(levels, min(qty, fillable))
            if filled > 0:
                if hi > lo and not in_band(avg, lo, hi):
                    return 0.0, 0.0, False, "قیمت خارج از دامنه مجاز"
                return filled, avg, False, ""
            return 0.0, 0.0, False, "نقدینگی کافی در دفتر سفارش نیست"

        if order_type != "MARKET" or not last_price:
            return 0.0, 0.0, False, "قیمت سفارش زیر بهترین فروش/بالای بهترین خرید"

        # Empty book: fall back to last ± slippage, capped, never through the band.
        if side == "BUY" and hi and last_price >= hi - 1e-9:
            return 0.0, 0.0, True, "صف خرید قفل است"
        if side == "SELL" and lo and last_price <= lo + 1e-9:
            return 0.0, 0.0, True, "صف فروش قفل است"
        px = last_price * (1 + self.cfg.fallback_slippage_pct / 100) if side == "BUY" else last_price * (1 - self.cfg.fallback_slippage_pct / 100)
        if hi and side == "BUY":
            px = min(px, hi)
        if lo and side == "SELL":
            px = max(px, lo)
        cap = qty
        if day_volume and day_volume > 0:
            cap = min(qty, day_volume * self.rules.max_fill_pct_of_day_volume / 100.0)
        return cap, px, True, "دفتر سفارش موجود نیست (تخمینی)"

    def _apply_trade(
        self, ins_code: str, symbol: str, side: str, qty: float, price: float,
        low_confidence: bool, reason: str, stop_price: float | None, ts: str | None,
    ) -> dict[str, Any]:
        value = qty * price
        fee = self._fee(side, value)
        realized = 0.0
        pos = self.store.get_position(self.session_id, ins_code)
        with self.store.transaction():
            if side == "BUY":
                old_qty = float(pos["quantity"]) if pos else 0.0
                old_avg = float(pos["avg_cost"]) if pos else 0.0
                old_realized = float(pos["realized_pnl"]) if pos else 0.0
                old_fees = float(pos["fees_paid"]) if pos else 0.0
                new_qty = old_qty + qty
                new_avg = (old_qty * old_avg + value) / new_qty if new_qty > 0 else 0.0
                self.store.set_cash(self.session_id, self.cash() - (value + fee))
                self.store.save_position(
                    self.session_id, ins_code, symbol, ts=ts, quantity=new_qty,
                    avg_cost=new_avg, realized_pnl=old_realized, fees_paid=old_fees + fee,
                    stop_price=stop_price if stop_price is not None else (pos or {}).get("stop_price"),
                )
            else:
                if not pos:
                    return {}
                avg_cost = float(pos["avg_cost"])
                realized = (price - avg_cost) * qty - fee
                new_qty = float(pos["quantity"]) - qty
                self.store.set_cash(self.session_id, self.cash() + (value - fee))
                if new_qty <= 0.0000001:
                    self.store.delete_position(self.session_id, ins_code)
                else:
                    self.store.save_position(
                        self.session_id, ins_code, symbol, ts=ts, quantity=new_qty,
                        avg_cost=avg_cost, realized_pnl=float(pos["realized_pnl"]) + realized,
                        fees_paid=float(pos["fees_paid"]) + fee, stop_price=pos.get("stop_price"),
                    )
            self.store.add_trade(
                self.session_id, ts=ts, ins_code=ins_code, symbol=symbol, side=side,
                quantity=qty, price=price, fee=fee, realized_pnl=realized,
                low_confidence=int(low_confidence), reason=reason,
            )
        return {
            "ins_code": ins_code, "symbol": symbol, "side": side, "quantity": qty,
            "price": price, "fee": fee, "realized_pnl": realized,
            "low_confidence": low_confidence,
        }

    def submit(
        self, snapshot: dict[str, Any], side: str, order_type: str, quantity: float,
        limit_price: float | None, *, stop_price: float | None = None,
        reason: str = "", ts: str | None = None,
    ) -> dict[str, Any]:
        ins_code = snapshot.get("ins_code") or ""
        symbol = snapshot.get("symbol") or ""
        price = snapshot.get("price") or snapshot.get("close")
        lo = float(snapshot.get("limit_down") or 0.0)
        hi = float(snapshot.get("limit_up") or 0.0)
        day_volume = snapshot.get("volume")
        qty = max(0.0, float(quantity))
        if qty <= 0 or not ins_code:
            return {"trades": [], "order_id": None, "status": "REJECTED", "reason": "مقدار نامعتبر"}

        # Validate and round the limit price.
        if limit_price is not None and hi > lo:
            if not in_band(float(limit_price), lo, hi):
                return {"trades": [], "order_id": None, "status": "REJECTED",
                        "reason": "REJECTED: خارج از دامنه مجاز"}
            limit_price = round_to_tick(float(limit_price), self.rules, "BUY" if side == "BUY" else "SELL")

        if side == "SELL":
            qty = min(qty, self.sellable_qty(ins_code))
            if qty <= 0:
                return {"trades": [], "order_id": None, "status": "REJECTED", "reason": "موقعیتی برای فروش نیست"}

        book = book_from_snapshot(snapshot)
        filled, avg, low_conf, fill_reason = self._try_fill(
            side, qty, order_type, limit_price, book, price, lo, hi, day_volume, ts,
        )
        trades: list[dict[str, Any]] = []
        if side == "BUY" and filled > 0:
            affordable = math.floor(self.buying_power() / (avg * (1 + self.rules.fee_buy))) if avg > 0 else 0
            if filled > affordable:
                filled = float(affordable)
                if filled <= 0:
                    return {"trades": [], "order_id": None, "status": "REJECTED", "reason": "نقدینگی کافی نیست"}
        if filled > 0:
            trade = self._apply_trade(ins_code, symbol, side, filled, avg, low_conf, reason, stop_price, ts)
            if trade:
                trades.append(trade)
        remaining = qty - filled
        order_id = None
        status = "FILLED" if filled >= qty else ("PARTIAL" if filled > 0 else "NONE")
        if remaining > 0 and order_type == "LIMIT" and limit_price:
            order_id = self.store.add_order(
                self.session_id, ts=ts, ins_code=ins_code, symbol=symbol, side=side,
                order_type="LIMIT", quantity=qty, limit_price=limit_price, status="OPEN",
                filled_qty=filled, avg_fill_price=avg, ttl_cycles=1,
                low_confidence=int(low_conf), note=reason,
            )
            if filled > 0:
                status = "PARTIAL"
        elif filled <= 0:
            status = "NONE"
        return {
            "trades": trades, "order_id": order_id, "status": status,
            "reason": fill_reason or ("" if filled > 0 else "بدون پر شدن"),
        }

    def process_open_orders(self, snapshots: dict[str, dict[str, Any]], ts: str | None = None) -> list[dict[str, Any]]:
        trades: list[dict[str, Any]] = []
        for order in self.store.list_open_orders(self.session_id):
            snap = snapshots.get(order["ins_code"])
            if not snap:
                continue
            remaining = float(order["quantity"]) - float(order["filled_qty"] or 0)
            if remaining <= 0:
                self.store.update_order(order["id"], ts=ts, status="FILLED")
                continue
            lo = float(snap.get("limit_down") or 0.0)
            hi = float(snap.get("limit_up") or 0.0)
            if order["side"] == "SELL":
                remaining = min(remaining, self.sellable_qty(order["ins_code"]))
            filled, avg, low_conf, reason = self._try_fill(
                order["side"], remaining, "LIMIT", order["limit_price"],
                book_from_snapshot(snap), snap.get("price"), lo, hi, snap.get("volume"), ts,
            )
            if order["side"] == "BUY" and filled > 0:
                affordable = math.floor(self.buying_power() / (avg * (1 + self.rules.fee_buy))) if avg > 0 else 0
                filled = min(filled, float(affordable))
            if filled > 0:
                trade = self._apply_trade(
                    order["ins_code"], order["symbol"], order["side"], filled, avg,
                    low_conf, order.get("note") or "open-order", None, ts,
                )
                if trade:
                    trades.append(trade)
                old_filled = float(order["filled_qty"] or 0)
                old_avg = float(order["avg_fill_price"] or 0)
                new_filled = old_filled + filled
                new_avg = (old_avg * old_filled + avg * filled) / new_filled if new_filled else avg
                total_qty = float(order["quantity"])
                status = "FILLED" if new_filled >= total_qty - 1e-9 else "OPEN"
                self.store.update_order(
                    order["id"], ts=ts, filled_qty=new_filled, avg_fill_price=new_avg, status=status
                )
            else:
                self.store.update_order(order["id"], ts=ts, status="OPEN")
        return trades

    # -- simulation helpers --------------------------------------------------
    def place_next_day_order(
        self, snapshot: dict[str, Any], side: str, quantity: float, limit_price: float,
        *, stop_price: float | None = None, ts: str | None = None, reason: str = "",
    ) -> int:
        return self.store.add_order(
            self.session_id, ts=ts, ins_code=snapshot.get("ins_code"), symbol=snapshot.get("symbol"),
            side=side, order_type="LIMIT", quantity=quantity, limit_price=limit_price,
            status="OPEN", filled_qty=0, avg_fill_price=0, ttl_cycles=1,
            low_confidence=0, note=reason, stop_price=stop_price,
        )

    def fill_open_orders_at_open(
        self, ins_code: str, open_price: float, lo: float, hi: float, ts: str | None = None,
        *, skipped: list[tuple[dict[str, Any], str]] | None = None,
        day_volume: float | None = None,
    ) -> list[dict[str, Any]]:
        """Fill a fund's day orders at the next session's open price.

        ``skipped`` (optional) receives ``(order, reason)`` for every order that did
        not fill, with reason one of ``locked_open``, ``out_of_band``, ``limit``,
        ``no_position`` or ``cash``. Unfilled orders stay OPEN (callers expire them).
        A partial fill records the real filled quantity, never the full order size.
        """
        trades: list[dict[str, Any]] = []

        def skip(order: dict[str, Any], reason: str) -> None:
            if skipped is not None:
                skipped.append((order, reason))

        tick = tick_for(open_price, self.rules) if open_price > 0 else 0.0
        for order in self.store.list_open_orders(self.session_id):
            if order["ins_code"] != ins_code:
                continue
            side = order["side"]
            limit = float(order["limit_price"] or 0)
            remaining = float(order["quantity"]) - float(order["filled_qty"] or 0)
            if remaining <= 0:
                continue
            # Unfillable conditions: price outside band or locked at the limit.
            if hi > lo and not in_band(open_price, lo, hi):
                skip(order, "out_of_band")
                continue
            if side == "BUY" and hi > lo and open_price >= hi - tick - 1e-9:
                skip(order, "locked_open")  # buy queue at limit-up
                continue
            if side == "SELL" and hi > lo and open_price <= lo + tick + 1e-9:
                skip(order, "locked_open")  # sell queue at limit-down
                continue
            if side == "BUY" and limit and open_price > limit + 1e-9:
                skip(order, "limit")
                continue
            if side == "SELL" and limit and open_price < limit - 1e-9:
                skip(order, "limit")
                continue
            if side == "SELL":
                pos = self.store.get_position(self.session_id, ins_code)
                remaining = min(remaining, float(pos["quantity"]) if pos else 0.0)
                if remaining <= 0:
                    skip(order, "no_position")
                    continue
            if day_volume and day_volume > 0:
                remaining = min(
                    remaining, math.floor(day_volume * self.rules.max_fill_pct_of_day_volume / 100.0)
                )
            if side == "BUY":
                # This order's own reservation is released before checking cash.
                own_reserved = remaining * limit * (1 + self.rules.fee_buy) if limit else 0.0
                power = self.buying_power() + own_reserved
                affordable = math.floor(power / (open_price * (1 + self.rules.fee_buy))) if open_price > 0 else 0
                remaining = min(remaining, float(affordable))
                if remaining <= 0:
                    skip(order, "cash")
                    continue
            stop = order.get("stop_price")
            trade = self._apply_trade(
                ins_code, order["symbol"], side, remaining, open_price, False,
                order.get("note") or "sim-order", float(stop) if stop else None, ts,
            )
            if trade:
                trades.append(trade)
                new_filled = float(order["filled_qty"] or 0) + remaining
                status = "FILLED" if new_filled >= float(order["quantity"]) - 1e-9 else "OPEN"
                self.store.update_order(
                    order["id"], ts=ts, filled_qty=new_filled, avg_fill_price=open_price, status=status,
                )
        return trades

    def check_stops_bar(
        self, ins_code: str, low: float, ts: str | None = None, *, allow: bool = True,
        open_price: float | None = None, high: float | None = None,
        lo: float = 0.0, hi: float = 0.0, at_open: bool = False,
    ) -> list[dict[str, Any]]:
        """Daily-bar stop check.

        Touch basis (default): fills at the stop, or at the open when the bar gapped
        below the stop. ``at_open=True`` (close basis): the previous close was below
        the stop, so sell at this bar's open. Either way a bar that traded only at the
        limit-down price (sell queue all day) cannot fill: the stop is recorded but the
        position stays (retried on the next bar). Prices are kept in the band.
        """
        self.last_stop_reason = None
        if not allow:
            return []
        pos = self.store.get_position(self.session_id, ins_code)
        if not pos or not pos.get("stop_price"):
            return []
        stop = float(pos["stop_price"])
        if at_open:
            if open_price is None or open_price <= 0:
                return []
            low = min(low, open_price)
            stop = max(stop, open_price)  # the fill below is min(stop, open) = the open
        elif low > stop:
            return []
        self.store.add_stop(self.session_id, ins_code, float(low), ts=ts)
        tick = tick_for(low, self.rules)
        if hi > lo and lo > 0 and high is not None and high <= lo + tick + 1e-9:
            self.last_stop_reason = "stop_locked"
            return []  # locked at limit-down all day: no buyer, the stop cannot fill
        price = stop
        if open_price is not None and open_price < stop:
            price = open_price  # gap down through the stop
        price = round_to_tick(price, self.rules, "SELL")
        if hi > lo:
            price = min(max(price, lo), hi)
        qty = float(pos["quantity"])
        if qty <= 0:
            return []
        # A protective exit replaces any resting sell order for the same fund.
        for order in self.store.list_open_orders(self.session_id):
            if order["ins_code"] == ins_code and order["side"] == "SELL":
                self.store.update_order(order["id"], ts=ts, status="CANCELLED")
        self.last_stop_reason = "stop"
        trade = self._apply_trade(
            ins_code, pos["symbol"], "SELL", qty, price, True,
            f"stop-loss @ {pos['stop_price']}" + (" (close basis, at open)" if at_open else ""), None, ts,
        )
        return [trade] if trade else []

    # -- live stops ----------------------------------------------------------
    def check_stops(self, snapshots: dict[str, dict[str, Any]], ts: str | None = None) -> list[dict[str, Any]]:
        trades: list[dict[str, Any]] = []
        for pos in self.positions():
            stop = pos.get("stop_price")
            snap = snapshots.get(pos["ins_code"])
            if not stop or not snap:
                continue
            trigger_price = snap.get("low") or snap.get("price")
            if trigger_price is None or float(trigger_price) > float(stop):
                continue
            self.store.add_stop(self.session_id, pos["ins_code"], float(trigger_price), ts=ts)
            result = self.submit(
                snap, "SELL", "MARKET", float(pos["quantity"]), None,
                reason=f"stop-loss @ {stop}", ts=ts,
            )
            trades.extend(result["trades"])
        return trades

    def mark(self, prices: dict[str, float], ts: str | None = None) -> float:
        equity = self.equity(prices)
        with self.store.transaction():
            self.store.add_equity(
                self.session_id, self.cash(), self.positions_value(prices), equity, ts=ts
            )
        return equity
