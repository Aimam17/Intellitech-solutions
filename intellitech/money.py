"""Money helpers. All arithmetic is Decimal; the language model never computes a figure."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")
_CLEAN = re.compile(r"[^\d.\-()]")


def parse_amount(value: object) -> Decimal | None:
    """Parse '$1,605.00', '(86.00)', '-86', 1605 or Decimal into a 2-place Decimal. None if unparseable."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value.quantize(CENT, ROUND_HALF_UP)
    if isinstance(value, int):
        return Decimal(value).quantize(CENT)
    if isinstance(value, float):  # floats arrive from JSON; go through str to avoid binary artefacts
        value = repr(value)
    text = str(value).strip()
    if not text:
        return None
    negative = text.startswith("(") and text.endswith(")")
    text = _CLEAN.sub("", text).strip("()")
    if not text or text in {"-", "."}:
        return None
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    if negative:
        amount = -abs(amount)
    return amount.quantize(CENT, ROUND_HALF_UP)


def total(amounts) -> Decimal:
    return sum((parse_amount(a) or Decimal(0) for a in amounts), Decimal(0)).quantize(CENT)


def fmt(amount: Decimal | None) -> str:
    if amount is None:
        return "n/a"
    sign = "-" if amount < 0 else ""
    return f"{sign}${abs(amount):,.2f}"
