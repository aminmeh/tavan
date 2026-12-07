"""Fetch pipeline: resolve -> download -> store, incremental by date.

The daily-history endpoint returns the *full* history in one call, so the network
request itself cannot be limited to missing days. We therefore always request the
list but only *write* rows that are not already stored, so the database never
duplicates a day and no stored history is overwritten with stale data.
"""
from __future__ import annotations

from dataclasses import dataclass

from fund_monitor.config import FundConfig
from fund_monitor.data.models import ResolutionResult
from fund_monitor.data.provider import MarketDataProvider
from fund_monitor.data.storage import Storage
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)


@dataclass
class FetchResult:
    symbol: str
    ins_code: str | None
    new_price_rows: int = 0
    total_price_rows: int = 0
    nav_saved: bool = False
    adjustments_saved: int = 0
    share_changes_saved: int = 0
    client_type_rows: int = 0
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.ins_code is not None


def fetch_client_type(
    provider: MarketDataProvider,
    storage: Storage,
    ins_code: str,
    trading_dates: list[int],
    backfill_days: int,
) -> int:
    """Backfill real/legal client-type data for the last ``backfill_days`` days.

    Only missing days are requested. Returns the number of newly stored rows.
    """
    if backfill_days <= 0 or not trading_dates:
        return 0
    recent = sorted(trading_dates)[-backfill_days:]
    stored = storage.get_client_type_dates(ins_code)
    missing = [d for d in recent if d not in stored]
    if not missing:
        return 0
    collected = []
    for date in missing:
        try:
            item = provider.get_client_type_history(ins_code, date)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Client-type fetch failed for %s on %s: %s", ins_code, date, exc)
            continue
        if item is not None:
            collected.append(item)
    return storage.upsert_client_type(ins_code, collected)


def fetch_fund(
    provider: MarketDataProvider,
    storage: Storage,
    fund: FundConfig,
    resolution: ResolutionResult,
    flow_backfill_days: int = 0,
) -> FetchResult:
    """Fetch and store one fund's daily history, NAV, adjustments and flow data."""
    if not resolution.found or not resolution.ins_code:
        logger.warning("Skipping %s: symbol not resolved.", fund.label)
        return FetchResult(symbol=fund.symbol, ins_code=None, error="unresolved symbol")

    ins_code = resolution.ins_code
    result = FetchResult(symbol=fund.symbol, ins_code=ins_code)

    try:
        bars = provider.get_daily_history(ins_code)
        if not bars:
            result.error = "no daily history returned"
            logger.warning("No daily history for %s (%s).", fund.label, ins_code)
            return result
        result.new_price_rows = storage.upsert_prices(ins_code, bars)
        result.total_price_rows = storage.count_prices(ins_code)
        logger.info(
            "%s (%s): %d new daily rows (%d total).",
            fund.label,
            ins_code,
            result.new_price_rows,
            result.total_price_rows,
        )
    except Exception as exc:  # noqa: BLE001 - one fund must not abort the batch
        result.error = f"daily history failed: {exc}"
        logger.exception("Daily history failed for %s (%s)", fund.label, ins_code)
        return result

    try:
        nav = provider.get_nav(ins_code)
        if nav is not None:
            storage.upsert_nav(ins_code, nav)
            result.nav_saved = True
        else:
            logger.warning("NAV unavailable for %s (%s); continuing without it.", fund.label, ins_code)
    except Exception as exc:  # noqa: BLE001
        logger.warning("NAV fetch failed for %s (%s): %s", fund.label, ins_code, exc)

    try:
        adjustments = provider.get_adjustments(ins_code)
        result.adjustments_saved = storage.upsert_adjustments(ins_code, adjustments)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Adjustment fetch failed for %s (%s): %s", fund.label, ins_code, exc)

    try:
        share_changes = provider.get_share_changes(ins_code)
        result.share_changes_saved = storage.upsert_share_changes(ins_code, share_changes)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Share-change fetch failed for %s (%s): %s", fund.label, ins_code, exc)

    if flow_backfill_days > 0:
        try:
            trading_dates = [b.date for b in bars]
            result.client_type_rows = fetch_client_type(
                provider, storage, ins_code, trading_dates, flow_backfill_days
            )
            if result.client_type_rows:
                logger.info(
                    "%s (%s): +%d client-type rows.",
                    fund.label,
                    ins_code,
                    result.client_type_rows,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Client-type backfill failed for %s (%s): %s", fund.label, ins_code, exc)

    return result


def fetch_all(
    provider: MarketDataProvider,
    storage: Storage,
    funds: list[FundConfig],
    resolutions: dict[str, ResolutionResult],
    flow_backfill_days: int = 0,
) -> list[FetchResult]:
    """Fetch every fund sequentially (provider rate-limits between requests)."""
    results: list[FetchResult] = []
    for fund in funds:
        resolution = resolutions[fund.symbol]
        results.append(
            fetch_fund(
                provider, storage, fund, resolution, flow_backfill_days=flow_backfill_days
            )
        )
    return results
