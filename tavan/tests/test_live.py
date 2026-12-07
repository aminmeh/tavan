"""Live network tests against TSETMC. Skipped unless ``--run-live`` is passed.

These require an Iranian IP (TSETMC blocks most foreign addresses).
"""
from __future__ import annotations

import pytest

from fund_monitor.config import ApiConfig
from fund_monitor.data.provider import TSETMCProvider

pytestmark = pytest.mark.live

AHROM_INS_CODE = "17914401175772326"


@pytest.fixture
def provider():
    with TSETMCProvider(ApiConfig(retries=1, rate_limit_delay_seconds=0.0)) as p:
        yield p


def test_live_search(provider):
    results = provider.search_instruments("اهرم")
    assert any(r.ticker == "اهرم" for r in results)


def test_live_daily_history(provider):
    bars = provider.get_daily_history(AHROM_INS_CODE)
    assert len(bars) > 100
    assert bars[-1].date >= bars[0].date


def test_live_last_price(provider):
    quote = provider.get_last_price(AHROM_INS_CODE)
    assert quote is not None
    assert quote.last > 0


def test_live_nav(provider):
    nav = provider.get_nav(AHROM_INS_CODE)
    # NAV may legitimately be unavailable; just ensure the call does not crash.
    assert nav is None or nav.redeem >= 0
