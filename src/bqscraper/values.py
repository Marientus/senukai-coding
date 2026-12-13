"""Value parsing and validation helpers shared by parsers and models."""

import re
from decimal import Decimal

_MONEY_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_GTIN_LENGTHS = frozenset({8, 12, 13, 14})


def parse_money(value: str | int | Decimal) -> Decimal:
    """Return a finite, non-negative Decimal; raise ValueError otherwise."""
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise ValueError(f"unsupported money type: {type(value).__name__}")
    if isinstance(value, str):
        text = value.strip()
        if not _MONEY_RE.fullmatch(text):
            raise ValueError(f"invalid money string: {value!r}")
        result = Decimal(text)
    else:
        result = Decimal(value)
    if not result.is_finite():
        raise ValueError(f"money must be finite: {value!r}")
    if result < 0:
        raise ValueError(f"money must be >= 0: {value!r}")
    return result


def is_valid_gtin(code: str) -> bool:
    """True for 8/12/13/14 ASCII digits with a valid GS1 mod-10 check digit."""
    if len(code) not in _GTIN_LENGTHS or not (code.isascii() and code.isdigit()):
        return False
    digits = [int(c) for c in code]
    body, check = digits[:-1], digits[-1]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check
