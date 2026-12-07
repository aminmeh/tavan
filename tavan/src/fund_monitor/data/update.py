"""update_all: one polite, budgeted refresh of every tracked fund.

Steps per fund (sequential; the provider rate-limits and retries every request):
  a) daily history  -> GetClosingPriceDailyList, only when the latest completed
                       trading day is not stored yet (calendar-based, no guess).
  b) NAV            -> GetETFByInsCode, every run (stored per day: NAV history).
  c) flow           -> GetClientTypeHistory for the last traded day if missing;
                       GetClientType (live) only if that endpoint is verified/configured.
  d) live snapshot  -> GetClosingPriceInfo every run (prices + instrumentState);
                       BestLimits only from pre-open to close (a book is meaningless after).
  e) price band     -> exchange band if a band endpoint is verified/configured,
                       else priceYesterday x (1 +- 6 %) from market_rules.
  f) adjustments / share changes -> once per Tehran day per fund.
  g) market index   -> only when verified (not configured by default).

Request budget (default 60 for a full update): the first run of a day needs at
most 6 requests per fund (daily, NAV, flow, info, adjustments, share changes;
the book is skipped after the close), i.e. 54 for 9 funds; later runs need 2-4.
When the budget is spent the remaining optional steps are skipped and reported.
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import asdict, dataclass, field
from typing import Any

from fund_monitor.config import Config
from fund_monitor.data.provider import MarketDataProvider
from fund_monitor.data.storage import Storage
from fund_monitor.data.symbols import cached_ins_codes
from fund_monitor.dates import TEHRAN_TZ, date_to_gregorian_int, is_trading_weekday
from fund_monitor.logging_setup import get_logger
from fund_monitor.market_rules import band, limit_pct_on, load_market_rules

logger = get_logger(__name__)

DEFAULT_BUDGET = 60
SESSION_PRE_OPEN = (8, 45)
SESSION_CLOSE = (12, 30)
DAILY_FINAL_AFTER = (13, 0)  # TSETMC publishes the day's final row some time after the close


@dataclass
class FundUpdate:
    symbol: str
    ins_code: str | None
    requests: int = 0
    new_price_rows: int = 0
    steps: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    tradable: bool | None = None
    state_title: str = ""
    band: tuple[float, float] | None = None
    band_source: str = ""


def latest_completed_trading_day(now: dt.datetime, holidays: set[int]) -> int:
    """Most recent trading day whose final daily row should exist at ``now`` (Tehran)."""
    now = now.astimezone(TEHRAN_TZ)
    day = now.date()
    if (now.hour, now.minute) < DAILY_FINAL_AFTER:
        day -= dt.timedelta(days=1)
    for _ in range(30):
        value = date_to_gregorian_int(day)
        if is_trading_weekday(value) and value not in holidays:
            return value
        day -= dt.timedelta(days=1)
    return date_to_gregorian_int(day)


def _session_live(now: dt.datetime, holidays: set[int]) -> bool:
    now = now.astimezone(TEHRAN_TZ)
    today = date_to_gregorian_int(now.date())
    if not is_trading_weekday(today) or today in holidays:
        return False
    return SESSION_PRE_OPEN <= (now.hour, now.minute) <= SESSION_CLOSE


def _last_traded_day(storage: Storage, ins_code: str) -> int | None:
    row = storage._conn.execute(
        "SELECT MAX(date) AS d FROM prices WHERE ins_code = ? AND volume > 0", (ins_code,)
    ).fetchone()
    return int(row["d"]) if row and row["d"] is not None else None


def update_all(
    config: Config,
    provider: MarketDataProvider,
    storage: Storage,
    *,
    now: dt.datetime | None = None,
    budget: int = DEFAULT_BUDGET,
    force: bool = False,
) -> dict[str, Any]:
    """Refresh every active fund within ``budget`` HTTP requests. Never raises per fund.

    Every run also rebuilds the live-board payload of each fund from the quote it just
    fetched (no extra request): the last trade in session, the official close
    (pClosing vs priceYesterday) otherwise, stamped with the run time. ``force`` also
    re-downloads the daily history and re-checks adjustments even if up to date.
    """
    from contextlib import ExitStack

    from fund_monitor.agent.market import assemble_snapshot
    from fund_monitor.agent.store import AgentStore
    from fund_monitor.calendar_utils import holidays as configured_holidays
    from fund_monitor.live.scheduler import save_live_payload
    from fund_monitor.live.store import LiveStore

    now = now or dt.datetime.now(TEHRAN_TZ)
    stores = ExitStack()
    live_store = stores.enter_context(LiveStore(config.app.database_path))
    agent_store = stores.enter_context(AgentStore(config.app.database_path))
    holiday_set = configured_holidays(config)
    rules = load_market_rules(config)
    start_count = int(getattr(provider, "request_count", 0))
    used = lambda: int(getattr(provider, "request_count", 0)) - start_count  # noqa: E731
    target_day = latest_completed_trading_day(now, holiday_set)
    live = _session_live(now, holiday_set)
    today_key = now.astimezone(TEHRAN_TZ).date().isoformat()
    codes = cached_ins_codes(config, storage)
    results: list[FundUpdate] = []

    def spend(res: FundUpdate, step: str) -> bool:
        if used() >= budget:
            res.skipped.append(f"{step}: budget")
            return False
        return True

    for fund in config.funds:
        if not getattr(fund, "active", True):
            continue
        ins_code = fund.ins_code or codes.get(fund.symbol)
        res = FundUpdate(symbol=fund.symbol, ins_code=ins_code)
        results.append(res)
        if not ins_code:
            res.errors.append("insCode not resolved (run init / add the fund again)")
            continue
        before = used()

        # a) daily history, only when the latest completed trading day is missing.
        try:
            stored = storage.get_max_price_date(ins_code) or 0
            if stored >= target_day and not force:
                res.steps.append("daily: up to date")
            elif spend(res, "daily"):
                bars = provider.get_daily_history(ins_code)
                added = storage.upsert_prices(ins_code, bars) if bars else 0
                res.new_price_rows = added
                res.steps.append(f"daily: +{added}")
                if not bars:
                    res.errors.append("daily history: empty response")
        except Exception as exc:  # noqa: BLE001 - one fund/step never aborts the run
            res.errors.append(f"daily: {exc}")
            logger.exception("update_all daily failed for %s", fund.symbol)

        # d) live snapshot first: it also tells us whether the symbol is tradable.
        quote = None
        try:
            if spend(res, "info"):
                quote = provider.get_last_price(ins_code)
                res.steps.append("info" if quote else "info: no data")
        except Exception as exc:  # noqa: BLE001
            res.errors.append(f"info: {exc}")
            logger.exception("update_all info failed for %s", fund.symbol)

        # e) band: exchange band when verified, else priceYesterday x (1 +- 6 %).
        try:
            exchange_band = provider.get_price_band(ins_code) if spend(res, "band") else None
            if exchange_band:
                res.band, res.band_source = exchange_band, "exchange"
            elif quote is not None and quote.prev_close > 0:
                lo, hi = band(quote.prev_close, rules, date=quote.date or None)
                res.band = (lo, hi)
                res.band_source = f"prev_close ±{limit_pct_on(quote.date or None, rules):g}%"
        except Exception as exc:  # noqa: BLE001
            res.errors.append(f"band: {exc}")

        book = None
        # In session: every run. After the close: the closing book once per trading day
        # (only if budget remains; a later run fetches it otherwise).
        book_key = f"closing_book:{ins_code}:{quote.date if quote is not None else ''}"
        want_book = live or (quote is not None and storage.get_meta(book_key) is None)
        if want_book:
            try:
                if (live or used() < budget - 1) and spend(res, "book"):
                    book = provider.get_order_book(ins_code)
                    res.steps.append("book" if live else "closing book")
                    if book and not live:
                        storage.set_meta(book_key, now.isoformat(timespec="seconds"))
                elif not live:
                    res.skipped.append("closing book: budget (next run)")
            except Exception as exc:  # noqa: BLE001
                res.errors.append(f"book: {exc}")
        else:
            res.skipped.append("book: closing book already stored")

        flow_live = None
        if live:
            try:
                flow_live = provider.get_client_type_live(ins_code) if spend(res, "flow_live") else None
                if flow_live is not None:
                    res.steps.append("flow live")
            except Exception as exc:  # noqa: BLE001
                res.errors.append(f"flow live: {exc}")

        if quote is not None:
            res.tradable = quote.tradable
            res.state_title = quote.state_title
            if quote.tradable is False:
                logger.warning("%s is not tradable: %s (%s)", fund.symbol, quote.state_title, quote.state_code)
        storage.upsert_market_state(
            ins_code,
            updated_at=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            **({
                "d_even": quote.date, "h_even": quote.h_even, "state_code": quote.state_code,
                "state_title": quote.state_title,
                "tradable": None if quote.tradable is None else int(quote.tradable),
                "last_price": quote.last, "close_price": quote.close, "prev_close": quote.prev_close,
                "volume": quote.volume,
            } if quote is not None else {}),
            **({"band_lo": res.band[0], "band_hi": res.band[1], "band_source": res.band_source}
               if res.band else {}),
            **({"book_json": json.dumps(book, ensure_ascii=False)} if book else {}),
            **({"flow_live_json": json.dumps(asdict(flow_live), ensure_ascii=False)} if flow_live else {}),
        )

        # b) NAV every run (one row per day -> NAV history builds up).
        try:
            if spend(res, "nav"):
                nav = provider.get_nav(ins_code)
                if nav is not None:
                    storage.upsert_nav(ins_code, nav)
                    res.steps.append("nav")
                else:
                    res.steps.append("nav: unavailable")
        except Exception as exc:  # noqa: BLE001
            res.errors.append(f"nav: {exc}")

        # c) flow of the last traded day, if not stored yet.
        try:
            last_traded = _last_traded_day(storage, ins_code)
            if last_traded and last_traded not in storage.get_client_type_dates(ins_code):
                if spend(res, "flow"):
                    item = provider.get_client_type_history(ins_code, last_traded)
                    added = storage.upsert_client_type(ins_code, [item]) if item else 0
                    res.steps.append(f"flow {last_traded}: +{added}")
            else:
                res.steps.append("flow: up to date")
        except Exception as exc:  # noqa: BLE001
            res.errors.append(f"flow: {exc}")

        # f) adjustments and share changes once per Tehran day.
        meta_key = f"adj_share_checked:{ins_code}"
        if storage.get_meta(meta_key) == today_key and not force:
            res.steps.append("adjustments: checked today")
        else:
            try:
                # Budget checked before EACH request (a request may retry up to api.retries).
                if spend(res, "adjustments"):
                    adds = storage.upsert_adjustments(ins_code, provider.get_adjustments(ins_code))
                    if spend(res, "share_changes"):
                        shares = storage.upsert_share_changes(ins_code, provider.get_share_changes(ins_code))
                        storage.set_meta(meta_key, today_key)
                        res.steps.append(f"adjustments: +{adds}, share changes: +{shares}")
            except Exception as exc:  # noqa: BLE001
                res.errors.append(f"adjustments: {exc}")

        # Live board payload from the same quote (no request): keeps /#live and / in step.
        if quote is not None:
            try:
                fund_c = fund.model_copy(update={"ins_code": ins_code})
                snap = assemble_snapshot(quote, book, storage, fund_c, config, now=now,
                                         price_basis="last" if live else "closing")
                save_live_payload(config, storage, live_store, agent_store, fund_c, snap, now)
                res.steps.append("live payload (" + ("session" if live else "closing") + ")")
            except Exception as exc:  # noqa: BLE001
                res.errors.append(f"live payload: {exc}")
                logger.exception("update_all live payload failed for %s", fund.symbol)
        else:
            res.skipped.append("live payload: no quote")

        res.requests = used() - before
        logger.info("update_all %s: %d requests | %s%s%s", fund.symbol, res.requests,
                    "; ".join(res.steps),
                    (" | skipped: " + "; ".join(res.skipped)) if res.skipped else "",
                    (" | errors: " + "; ".join(res.errors)) if res.errors else "")

    stores.close()
    total = used()
    logger.info("update_all done: %d funds, %d requests (budget %d).", len(results), total, budget)
    return {
        "requests": total,
        "budget": budget,
        "market_session": live,
        "target_day": target_day,
        "funds": [asdict(r) for r in results],
    }
