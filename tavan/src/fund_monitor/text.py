"""Persian text formatting helpers for user-facing messages."""
from __future__ import annotations

_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def to_persian_digits(text: str) -> str:
    """Convert ASCII digits in ``text`` to Persian digits."""
    return text.translate(_PERSIAN_DIGITS)


def format_number(value: float | int | None, decimals: int = 0) -> str:
    """Format a number with thousands separators and Persian digits."""
    if value is None:
        return "-"
    if decimals <= 0:
        rendered = f"{round(value):,}"
    else:
        rendered = f"{value:,.{decimals}f}"
    return to_persian_digits(rendered)


def format_pct(value: float | None, decimals: int = 2) -> str:
    """Format a signed percentage with Persian digits, e.g. ``+۲۱.۳۰٪``."""
    if value is None:
        return "-"
    sign = "+" if value > 0 else ""
    rendered = f"{sign}{value:.{decimals}f}%"
    return to_persian_digits(rendered)


def format_price(value: float | int | None) -> str:
    """Format a Rial price with Persian digits and a unit suffix."""
    return f"{format_number(value)} ریال"
