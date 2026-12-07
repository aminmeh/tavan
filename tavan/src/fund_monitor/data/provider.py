"""Market data provider interface and the TSETMC JSON implementation.

The parsing functions are pure (payload -> models) so they can be unit-tested
against saved fixtures without touching the network. ``TSETMCProvider`` only
adds HTTP, retries, backoff and rate limiting on top of them.
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import Any
from urllib.parse import quote

import httpx

from fund_monitor.config import ApiConfig
from fund_monitor.data.models import (
    Adjustment,
    ClientType,
    ClientTypeLive,
    DailyBar,
    NavInfo,
    Quote,
    SearchResult,
    ShareChange,
)
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)

# The ETF endpoint exposes the redemption price (pRedTran), the closest public
# proxy for NAV. Kept here so reports / check-nav can state which field was used.
NAV_FIELD = "pRedTran (قیمت ابطال)"


# ---------------------------------------------------------------------------
# Pure parsers (unit-tested against fixtures)
# ---------------------------------------------------------------------------
def _f(value: Any, default: float = 0.0) -> float:
    """Coerce a JSON value to float, tolerating None/strings."""
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _i(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_search(payload: dict[str, Any]) -> list[SearchResult]:
    """Parse the instrument-search response into ``SearchResult`` objects."""
    items = payload.get("instrumentSearch") or []
    results: list[SearchResult] = []
    for item in items:
        ins_code = str(item.get("insCode") or "").strip()
        if not ins_code:
            continue
        results.append(
            SearchResult(
                ins_code=ins_code,
                ticker=(item.get("lVal18AFC") or "").strip(),
                name=(item.get("lVal30") or "").strip(),
                flow=_i(item.get("flow")),
            )
        )
    return results


def parse_daily(payload: dict[str, Any]) -> list[DailyBar]:
    """Parse the daily OHLCV response into ``DailyBar`` objects (ascending date)."""
    items = payload.get("closingPriceDaily") or []
    bars: list[DailyBar] = []
    for item in items:
        date = _i(item.get("dEven"))
        if not date:
            continue
        bars.append(
            DailyBar(
                date=date,
                open=_f(item.get("priceFirst")),
                high=_f(item.get("priceMax")),
                low=_f(item.get("priceMin")),
                close=_f(item.get("pClosing")),
                last=_f(item.get("pDrCotVal")),
                prev_close=_f(item.get("priceYesterday")),
                volume=_f(item.get("qTotTran5J")),
                value=_f(item.get("qTotCap")),
                trades=_f(item.get("zTotTran")),
            )
        )
    bars.sort(key=lambda b: b.date)
    return bars


def parse_quote(payload: dict[str, Any]) -> Quote | None:
    """Parse the last-price info response into a ``Quote``."""
    info = payload.get("closingPriceInfo")
    if not isinstance(info, dict):
        return None
    ins_code = str(info.get("insCode") or "").strip()
    if ins_code in {"", "0"}:
        # The info endpoint sometimes returns insCode "0"; callers pass the real one.
        ins_code = ""
    return Quote(
        ins_code=ins_code,
        date=_i(info.get("dEven")),
        last=_f(info.get("pDrCotVal")),
        close=_f(info.get("pClosing")),
        prev_close=_f(info.get("priceYesterday")),
        change=_f(info.get("priceChange")),
        open=_f(info.get("priceFirst")),
        high=_f(info.get("priceMax")),
        low=_f(info.get("priceMin")),
        volume=_f(info.get("qTotTran5J")),
        value=_f(info.get("qTotCap")),
        trades=_f(info.get("zTotTran")),
        state_code=str((info.get("instrumentState") or {}).get("cEtaval") or ""),
        state_title=str((info.get("instrumentState") or {}).get("cEtavalTitle") or ""),
        h_even=_i(info.get("hEven")),
        final_last_date=_i(info.get("finalLastDate")),
    )


def parse_client_type_live(payload: dict[str, Any], ins_code: str) -> ClientTypeLive | None:
    """Parse the intraday client-type response (``clientType`` with volumes + counts)."""
    item = payload.get("clientType")
    if not isinstance(item, dict) or "buy_I_Volume" not in item:
        return None
    return ClientTypeLive(
        ins_code=ins_code,
        buy_i_volume=_f(item.get("buy_I_Volume")),
        buy_n_volume=_f(item.get("buy_N_Volume")),
        sell_i_volume=_f(item.get("sell_I_Volume")),
        sell_n_volume=_f(item.get("sell_N_Volume")),
        buy_i_count=_f(item.get("buy_CountI")),
        buy_n_count=_f(item.get("buy_CountN")),
        sell_i_count=_f(item.get("sell_CountI")),
        sell_n_count=_f(item.get("sell_CountN")),
    )


def _find_key(obj: Any, key: str) -> Any:
    """First value for ``key`` anywhere in a nested JSON object (wrapper-agnostic)."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for value in obj.values():
            found = _find_key(value, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find_key(value, key)
            if found is not None:
                return found
    return None


def parse_price_band(payload: dict[str, Any]) -> tuple[float, float] | None:
    """(min, max) allowed price from ``psGelStaMin`` / ``psGelStaMax``.

    Only used once the probe has confirmed these fields on a real response; a
    missing or non-positive value returns None (the caller falls back to ±6 %).
    """
    lo = _f(_find_key(payload, "psGelStaMin"))
    hi = _f(_find_key(payload, "psGelStaMax"))
    if lo > 0 and hi > lo:
        return lo, hi
    return None


def book_at(history: list[dict[str, Any]], hhmmss: int | None = None) -> dict[str, Any]:
    """Rebuild the 5-level book from a ``bestLimitsHistory`` change log.

    Each history row replaces one level (``number`` 1..5) at time ``hEven``; rows are
    ordered by ``refID``. The book at ``hhmmss`` is the latest row per level up to
    that time (default: end of day). Returns the same shape as ``BestLimits``.
    """
    levels: dict[int, dict[str, Any]] = {}
    for row in sorted(history, key=lambda r: (_i(r.get("hEven")), _i(r.get("refID")))):
        if hhmmss is not None and _i(row.get("hEven")) > hhmmss:
            break
        number = _i(row.get("number"))
        if 1 <= number <= 5:
            levels[number] = row
    return {"bestLimits": [levels[n] for n in sorted(levels)]}


def parse_adjustments(payload: dict[str, Any]) -> list[Adjustment]:
    """Parse the price-adjustment response into ``Adjustment`` objects."""
    items = payload.get("priceAdjust") or []
    adjustments: list[Adjustment] = []
    for item in items:
        date = _i(item.get("dEven") or item.get("date"))
        if not date:
            continue
        adjustments.append(Adjustment(date=date, raw=item))
    adjustments.sort(key=lambda a: a.date)
    return adjustments


def parse_share_changes(payload: dict[str, Any]) -> list[ShareChange]:
    """Parse the instrument share-change response into ``ShareChange`` objects."""
    items = payload.get("instrumentShareChange") or []
    changes: list[ShareChange] = []
    for item in items:
        date = _i(item.get("dEven") or item.get("date"))
        if not date:
            continue
        changes.append(
            ShareChange(
                date=date,
                old_shares=_f(item.get("numberOfShareOld")),
                new_shares=_f(item.get("numberOfShareNew")),
                raw=item,
            )
        )
    changes.sort(key=lambda c: c.date)
    return changes


def parse_client_type_history(
    payload: dict[str, Any], ins_code: str
) -> ClientType | None:
    """Parse a ``GetClientTypeHistory`` response into a ``ClientType``."""
    item = payload.get("clientType")
    if not isinstance(item, dict):
        return None
    date = _i(item.get("recDate") or item.get("dEven"))
    if not date:
        return None
    return ClientType(
        ins_code=str(item.get("insCode") or ins_code),
        date=date,
        buy_i_volume=_f(item.get("buy_I_Volume")),
        buy_n_volume=_f(item.get("buy_N_Volume")),
        buy_i_value=_f(item.get("buy_I_Value")),
        buy_n_value=_f(item.get("buy_N_Value")),
        sell_i_volume=_f(item.get("sell_I_Volume")),
        sell_n_volume=_f(item.get("sell_N_Volume")),
        sell_i_value=_f(item.get("sell_I_Value")),
        sell_n_value=_f(item.get("sell_N_Value")),
        buy_i_count=_f(item.get("buy_I_Count")),
        buy_n_count=_f(item.get("buy_N_Count")),
        sell_i_count=_f(item.get("sell_I_Count")),
        sell_n_count=_f(item.get("sell_N_Count")),
    )


def parse_nav(payload: dict[str, Any], ins_code: str) -> NavInfo | None:
    """Parse the ETF/fund info response into a ``NavInfo`` (NAV proxy)."""
    etf = payload.get("etf")
    if not isinstance(etf, dict):
        return None
    redeem = _f(etf.get("pRedTran"))
    subscribe = _f(etf.get("pSubTran"))
    date = _i(etf.get("deven") or etf.get("dEven"))
    if redeem <= 0 and subscribe <= 0:
        return None
    return NavInfo(
        ins_code=ins_code,
        date=date,
        redeem=redeem,
        subscribe=subscribe,
    )


# ---------------------------------------------------------------------------
# Provider interface
# ---------------------------------------------------------------------------
class MarketDataProvider(ABC):
    """Abstract market data source so TSETMC can be swapped out later."""

    @abstractmethod
    def search_instruments(self, term: str) -> list[SearchResult]:
        """Return instruments matching ``term``."""

    @abstractmethod
    def get_daily_history(self, ins_code: str) -> list[DailyBar]:
        """Return the full daily OHLCV history, ascending by date."""

    @abstractmethod
    def get_last_price(self, ins_code: str) -> Quote | None:
        """Return the latest snapshot for ``ins_code``."""

    @abstractmethod
    def get_adjustments(self, ins_code: str) -> list[Adjustment]:
        """Return price-adjustment events for ``ins_code``."""

    @abstractmethod
    def get_nav(self, ins_code: str) -> NavInfo | None:
        """Return the NAV proxy for ``ins_code`` if available, else ``None``."""

    def get_share_changes(self, ins_code: str) -> list[ShareChange]:
        """Return capital-increase / share-count changes. Default: none."""
        return []

    # Optional endpoints: providers return None when unsupported / not configured.
    request_count: int = 0

    def get_client_type_live(self, ins_code: str) -> ClientTypeLive | None:
        """Today's intraday real/legal flow, if the endpoint is configured."""
        return None

    def get_order_book_history(self, ins_code: str, date: int) -> list[dict[str, Any]] | None:
        """A past day's ``bestLimitsHistory`` change log, if the endpoint is configured."""
        return None

    def get_price_band(self, ins_code: str) -> tuple[float, float] | None:
        """Exchange's allowed (min, max) price for today, if a band endpoint is configured."""
        return None

    def get_client_type_history(self, ins_code: str, date: int) -> ClientType | None:
        """Return real/legal client breakdown for one day. Default: none."""
        return None

    def get_order_book(self, ins_code: str) -> dict[str, Any] | None:
        """Return the raw best-limits (order book) payload. Default: none."""
        return None


# ---------------------------------------------------------------------------
# TSETMC implementation
# ---------------------------------------------------------------------------
class TSETMCProvider(MarketDataProvider):
    """TSETMC JSON API provider with retries, backoff and rate limiting."""

    def __init__(self, api: ApiConfig, client: httpx.Client | None = None) -> None:
        self.api = api
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=api.base_url.rstrip("/"),
            headers={"User-Agent": api.user_agent, "Accept": "application/json"},
            timeout=api.timeout_seconds,
        )
        self._last_request_ts = 0.0
        self.request_count = 0  # every HTTP attempt (retries included), for budgets

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> TSETMCProvider:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _throttle(self) -> None:
        delay = self.api.rate_limit_delay_seconds
        if delay <= 0:
            return
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < delay:
            time.sleep(delay - elapsed)

    def _get(self, path: str) -> dict[str, Any] | None:
        """GET a path with retries + exponential backoff. Returns parsed JSON or None."""
        self._throttle()
        last_exc: Exception | None = None
        for attempt in range(1, self.api.retries + 1):
            try:
                self.request_count += 1
                response = self._client.get(path)
                self._last_request_ts = time.monotonic()
                if response.status_code == 200:
                    data = response.json()
                    if isinstance(data, dict):
                        return data
                    logger.warning("Non-object JSON from %s", path)
                    return None
                logger.warning(
                    "HTTP %s for %s (attempt %d/%d)",
                    response.status_code,
                    path,
                    attempt,
                    self.api.retries,
                )
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                logger.warning(
                    "Request error for %s (attempt %d/%d): %s",
                    path,
                    attempt,
                    self.api.retries,
                    exc,
                )
            if attempt < self.api.retries:
                backoff = self.api.backoff_base_seconds * (2 ** (attempt - 1))
                time.sleep(backoff)
        if last_exc:
            logger.error("Giving up on %s after %d attempts: %s", path, self.api.retries, last_exc)
        else:
            logger.error("Giving up on %s after %d attempts", path, self.api.retries)
        return None

    def search_instruments(self, term: str) -> list[SearchResult]:
        path = self.api.endpoints.search.format(term=quote(term, safe=""))
        payload = self._get(path)
        return parse_search(payload) if payload else []

    def get_daily_history(self, ins_code: str) -> list[DailyBar]:
        path = self.api.endpoints.daily.format(ins_code=ins_code)
        payload = self._get(path)
        return parse_daily(payload) if payload else []

    # Default paths for the index endpoints; config.yaml (api.endpoints.index_*) overrides.
    INDEX_HISTORY_PATH = "Index/GetIndexB2History/{index_ins_code}"
    INDEX_LIST_PATH = "Index/GetIndexB1LastAll/All/1"

    def get_index_list(self) -> dict[str, Any] | None:
        """All indices, latest values (raw payload)."""
        return self._get(self.api.endpoints.index_last_all or self.INDEX_LIST_PATH)

    def get_index_history(self, index_ins_code: str) -> dict[str, Any] | None:
        """Full daily history of one index (raw payload)."""
        path = (self.api.endpoints.index_history or self.INDEX_HISTORY_PATH).format(
            index_ins_code=index_ins_code, ins_code=index_ins_code)
        return self._get(path)

    def get_last_price(self, ins_code: str) -> Quote | None:
        path = self.api.endpoints.info.format(ins_code=ins_code)
        payload = self._get(path)
        if not payload:
            return None
        quote = parse_quote(payload)
        if quote is not None and not quote.ins_code:
            quote = Quote(**{**quote.__dict__, "ins_code": ins_code})
        return quote

    def get_adjustments(self, ins_code: str) -> list[Adjustment]:
        path = self.api.endpoints.adjustments.format(ins_code=ins_code)
        payload = self._get(path)
        return parse_adjustments(payload) if payload else []

    def get_nav(self, ins_code: str) -> NavInfo | None:
        path = self.api.endpoints.etf.format(ins_code=ins_code)
        payload = self._get(path)
        if not payload:
            return None
        nav = parse_nav(payload, ins_code)
        if nav is None:
            logger.warning("No NAV data available for insCode %s", ins_code)
        return nav

    def get_share_changes(self, ins_code: str) -> list[ShareChange]:
        path = self.api.endpoints.share_change.format(ins_code=ins_code)
        payload = self._get(path)
        return parse_share_changes(payload) if payload else []

    def get_client_type_history(self, ins_code: str, date: int) -> ClientType | None:
        path = self.api.endpoints.client_type_history.format(
            ins_code=ins_code, date=date
        )
        payload = self._get(path)
        if not payload:
            return None
        return parse_client_type_history(payload, ins_code)

    def get_order_book(self, ins_code: str) -> dict[str, Any] | None:
        path = self.api.endpoints.best_limits.format(ins_code=ins_code)
        return self._get(path)

    def get_client_type_live(self, ins_code: str) -> ClientTypeLive | None:
        template = self.api.endpoints.client_type_live
        if not template:
            return None  # not verified/configured: no request
        payload = self._get(template.format(ins_code=ins_code))
        return parse_client_type_live(payload, ins_code) if payload else None

    def get_order_book_history(self, ins_code: str, date: int) -> list[dict[str, Any]] | None:
        template = self.api.endpoints.best_limits_history
        if not template:
            return None
        payload = self._get(template.format(ins_code=ins_code, date=date))
        rows = (payload or {}).get("bestLimitsHistory")
        return rows if isinstance(rows, list) else None

    def get_price_band(self, ins_code: str) -> tuple[float, float] | None:
        for template in (self.api.endpoints.static_threshold, self.api.endpoints.instrument_info):
            if not template:
                continue
            payload = self._get(template.format(ins_code=ins_code))
            band = parse_price_band(payload) if payload else None
            if band:
                return band
        return None
