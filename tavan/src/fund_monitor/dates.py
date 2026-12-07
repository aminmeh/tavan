"""Date helpers: Gregorian <-> Jalali conversion and TSETMC date handling.

TSETMC dates are Gregorian ``YYYYMMDD`` integers. User-facing dates are Jalali
strings (``YYYY-MM-DD``). Config may specify a start date in either calendar.
"""
from __future__ import annotations

import datetime as _dt
import re
from zoneinfo import ZoneInfo

import jdatetime

TEHRAN_TZ = ZoneInfo("Asia/Tehran")

_ISO_RE = re.compile(r"^\s*(\d{4})[-/](\d{1,2})[-/](\d{1,2})\s*$")
_COMPACT_RE = re.compile(r"^\s*(\d{4})(\d{2})(\d{2})\s*$")

# Years below this are treated as Jalali (Gregorian years are ~1900+).
_JALALI_YEAR_THRESHOLD = 1700


def _split_date(text: str) -> tuple[int, int, int]:
    m = _ISO_RE.match(text) or _COMPACT_RE.match(text)
    if not m:
        raise ValueError(f"Unrecognised date format: {text!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def parse_date_to_gregorian_int(text: str | int) -> int:
    """Parse a Jalali or Gregorian date into a Gregorian ``YYYYMMDD`` integer.

    A year < 1700 is interpreted as Jalali, otherwise Gregorian. Compact
    ``YYYYMMDD`` and ``YYYY-MM-DD`` / ``YYYY/MM/DD`` are both accepted.
    """
    if isinstance(text, int):
        return text
    year, month, day = _split_date(str(text))
    if year < _JALALI_YEAR_THRESHOLD:
        greg = jdatetime.date(year, month, day).togregorian()
    else:
        greg = _dt.date(year, month, day)
    return greg.year * 10000 + greg.month * 100 + greg.day


def gregorian_int_to_date(value: int) -> _dt.date:
    """Convert a ``YYYYMMDD`` integer to a ``datetime.date``."""
    year, month, day = value // 10000, (value // 100) % 100, value % 100
    return _dt.date(year, month, day)


def date_to_gregorian_int(value: _dt.date) -> int:
    return value.year * 10000 + value.month * 100 + value.day


def gregorian_int_to_jalali(value: int) -> str:
    """Format a Gregorian ``YYYYMMDD`` integer as a Jalali ``YYYY-MM-DD`` string."""
    greg = gregorian_int_to_date(value)
    jal = jdatetime.date.fromgregorian(date=greg)
    return f"{jal.year:04d}-{jal.month:02d}-{jal.day:02d}"


def gregorian_int_to_jalali_long(value: int) -> str:
    """Format a Gregorian date as a Jalali string with Persian month name."""
    greg = gregorian_int_to_date(value)
    jal = jdatetime.date.fromgregorian(date=greg)
    return jal.strftime("%Y %B %d").replace(" 0", " ")


def tehran_today() -> _dt.date:
    """Today's date in Asia/Tehran (never the machine's local timezone)."""
    return _dt.datetime.now(TEHRAN_TZ).date()


def today_jalali() -> str:
    """Today's date in Asia/Tehran as a Jalali ``YYYY-MM-DD`` string."""
    return gregorian_int_to_jalali(date_to_gregorian_int(tehran_today()))


def is_weekend(value: int) -> bool:
    """Iranian market weekend: Thursday (3) and Friday (4)."""
    return gregorian_int_to_date(value).weekday() in (3, 4)


def is_trading_weekday(value: int) -> bool:
    """Saturday (5) through Wednesday (2) are potential trading days."""
    return not is_weekend(value)
