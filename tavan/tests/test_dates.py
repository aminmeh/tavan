"""Date conversion tests."""
from __future__ import annotations

import pytest

from fund_monitor.dates import (
    gregorian_int_to_jalali,
    is_trading_weekday,
    is_weekend,
    parse_date_to_gregorian_int,
)


def test_jalali_start_date():
    assert parse_date_to_gregorian_int("1404-06-01") == 20250823


def test_gregorian_start_date():
    assert parse_date_to_gregorian_int("2025-08-23") == 20250823


def test_compact_date():
    assert parse_date_to_gregorian_int("20250823") == 20250823


def test_int_passthrough():
    assert parse_date_to_gregorian_int(20250823) == 20250823


def test_gregorian_to_jalali():
    assert gregorian_int_to_jalali(20261109) == "1405-08-18"
    assert gregorian_int_to_jalali(20250823) == "1404-06-01"


def test_roundtrip():
    for jal in ["1404-01-01", "1404-12-29", "1405-06-15"]:
        greg = parse_date_to_gregorian_int(jal)
        assert gregorian_int_to_jalali(greg) == jal


def test_weekend():
    # 2026-11-12 is a Thursday, 2026-11-13 is a Friday.
    assert is_weekend(20261112)
    assert is_weekend(20261113)
    assert not is_weekend(20261114)  # Saturday
    assert is_trading_weekday(20261114)
    assert not is_trading_weekday(20261112)


def test_invalid_date():
    with pytest.raises(ValueError):
        parse_date_to_gregorian_int("not-a-date")
