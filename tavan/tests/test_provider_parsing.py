"""Parsing tests against real saved TSETMC fixtures."""
from __future__ import annotations

from fund_monitor.data.provider import (
    parse_adjustments,
    parse_daily,
    parse_nav,
    parse_quote,
    parse_search,
)


def test_parse_search(search_payload):
    items = {"instrumentSearch": search_payload["اهرم"]}
    results = parse_search(items)
    assert results
    first = results[0]
    assert first.ins_code == "17914401175772326"
    assert first.ticker == "اهرم"
    assert first.flow == 1


def test_parse_search_empty():
    assert parse_search({}) == []
    assert parse_search({"instrumentSearch": []}) == []


def test_parse_daily(daily_payload):
    bars = parse_daily(daily_payload)
    assert len(bars) == 1171
    # ascending by date
    dates = [b.date for b in bars]
    assert dates == sorted(dates)
    latest = bars[-1]
    assert latest.date == 20261109
    assert latest.close == 84243.0
    assert latest.last == 86161.0
    assert latest.open == 81285.0
    assert latest.high == 86161.0
    assert latest.low == 79801.0
    assert latest.prev_close == 81284.0
    assert latest.volume == 401141135.0


def test_parse_quote(info_payload):
    quote = parse_quote(info_payload)
    assert quote is not None
    assert quote.last == 86161.0
    assert quote.close == 84243.0
    assert quote.prev_close == 84243.0
    assert quote.date == 20261110


def test_parse_quote_missing():
    assert parse_quote({}) is None
    assert parse_quote({"closingPriceInfo": None}) is None


def test_parse_adjustments(adjust_payload):
    assert parse_adjustments(adjust_payload) == []


def test_parse_nav(etf_payload):
    nav = parse_nav(etf_payload, "17914401175772326")
    assert nav is not None
    assert nav.redeem == 95230.0
    assert nav.subscribe == 96583.0
    assert nav.date == 20261109


def test_parse_nav_missing():
    assert parse_nav({}, "x") is None
    assert parse_nav({"etf": {"pRedTran": 0, "pSubTran": 0}}, "x") is None
