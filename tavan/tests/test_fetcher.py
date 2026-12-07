"""Fetch pipeline tests with a fake provider (no network)."""
from __future__ import annotations

from fund_monitor.config import FundConfig
from fund_monitor.data.fetcher import fetch_all, fetch_fund
from fund_monitor.data.models import (
    Adjustment,
    DailyBar,
    NavInfo,
    Quote,
    ResolutionResult,
    SearchResult,
)
from fund_monitor.data.provider import MarketDataProvider


def _bar(date: int, close: float) -> DailyBar:
    return DailyBar(date, close - 1, close + 1, close - 1, close, close, close - 1, 100.0, 1000.0, 5.0)


class FakeProvider(MarketDataProvider):
    def __init__(self, bars, nav=None, adjustments=None):
        self.bars = bars
        self.nav = nav
        self.adjustments = adjustments or []

    def search_instruments(self, term: str) -> list[SearchResult]:
        return []

    def get_daily_history(self, ins_code: str) -> list[DailyBar]:
        return list(self.bars)

    def get_last_price(self, ins_code: str) -> Quote | None:
        return None

    def get_adjustments(self, ins_code: str) -> list[Adjustment]:
        return list(self.adjustments)

    def get_nav(self, ins_code: str) -> NavInfo | None:
        return self.nav


def test_fetch_fund_stores_data(storage):
    provider = FakeProvider(
        bars=[_bar(20260101, 10), _bar(20260102, 11)],
        nav=NavInfo("X", 20260102, 12.0, 12.5),
        adjustments=[Adjustment(20260102, {"dEven": 20260102})],
    )
    fund = FundConfig(symbol="X", start_date="2025-01-01")
    res = ResolutionResult(term="X", ins_code="X", ticker="X", name="X")
    result = fetch_fund(provider, storage, fund, res)
    assert result.ok
    assert result.new_price_rows == 2
    assert result.total_price_rows == 2
    assert result.nav_saved
    assert result.adjustments_saved == 1


def test_fetch_fund_incremental(storage):
    fund = FundConfig(symbol="X", start_date="2025-01-01")
    res = ResolutionResult(term="X", ins_code="X", ticker="X", name="X")
    provider = FakeProvider(bars=[_bar(20260101, 10), _bar(20260102, 11)])
    fetch_fund(provider, storage, fund, res)
    provider.bars = [_bar(20260101, 10), _bar(20260102, 11), _bar(20260103, 12)]
    result = fetch_fund(provider, storage, fund, res)
    assert result.new_price_rows == 1
    assert result.total_price_rows == 3


def test_fetch_unresolved(storage):
    provider = FakeProvider(bars=[])
    fund = FundConfig(symbol="Y", start_date="2025-01-01")
    res = ResolutionResult(term="Y", ins_code=None, ticker=None, name=None, found=False)
    result = fetch_fund(provider, storage, fund, res)
    assert not result.ok
    assert result.error == "unresolved symbol"


def test_fetch_all(storage):
    funds = [FundConfig(symbol="A", start_date="2025-01-01"), FundConfig(symbol="B", start_date="2025-01-01")]
    resolutions = {
        "A": ResolutionResult("A", "A", "A", "A"),
        "B": ResolutionResult("B", "B", "B", "B"),
    }
    provider = FakeProvider(bars=[_bar(20260101, 10)])
    results = fetch_all(provider, storage, funds, resolutions)
    assert len(results) == 2
    assert all(r.ok for r in results)
