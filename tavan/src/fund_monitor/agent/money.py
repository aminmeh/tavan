"""Money helpers. Internally everything is Rial; the UI shows Toman.

1 Toman = 10 Rial.
"""
from __future__ import annotations

TOMAN_PER_RIAL = 0.1
RIAL_PER_TOMAN = 10


def toman_to_rial(toman: float) -> float:
    return float(toman) * RIAL_PER_TOMAN


def rial_to_toman(rial: float) -> float:
    return float(rial) * TOMAN_PER_RIAL


def parse_amount_to_rial(text: str | int | float) -> float:
    """Parse a user amount (Toman) accepting Persian digits and separators."""
    if isinstance(text, (int, float)):
        return toman_to_rial(float(text))
    cleaned = str(text).strip()
    persian = "۰۱۲۳۴۵۶۷۸۹"
    arabic = "٠١٢٣٤٥٦٧٨٩"
    for i, ch in enumerate(persian):
        cleaned = cleaned.replace(ch, str(i))
    for i, ch in enumerate(arabic):
        cleaned = cleaned.replace(ch, str(i))
    cleaned = cleaned.replace(",", "").replace("٬", "").replace(" ", "")
    if not cleaned:
        raise ValueError("amount is empty")
    return toman_to_rial(float(cleaned))
