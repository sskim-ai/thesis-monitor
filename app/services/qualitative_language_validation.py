"""Lexical distinctions shared by qualitative business validators.

These recognizers grant no source/ref/value authority and never change stored
model prose. Only complete established labels and per-unit grammar are masked
for the relevant lexical check. All remaining numeric claims and valuation
terms still go through their existing validators.
"""
from __future__ import annotations

import re


_BUSINESS_LABEL = re.compile(
    r"(?<![A-Za-z0-9_])(?:B2B|B2C|D2C|C2C|3D|FY1)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_PER_BUSINESS_UNIT = re.compile(
    r"\bper[-\s]+(?:(?:active|paying|paid|average|full-time|billable|common)\s+){0,2}"
    r"(?:shares?|units?|customers?|subscribers?|users?|employees?|seats?|accounts?|"
    r"orders?|transactions?|vehicles?|products?|barrels?|tons?|tonnes?|"
    r"days?|weeks?|months?|years?|hours?|megawatts?|kilowatts?|mwh|kwh|mw|gw)\b",
    re.IGNORECASE,
)


def has_unbound_business_digits(text: str) -> bool:
    """B2B is a business label; 20%, FY2027 and B2B2 remain numeric text."""
    return any(char.isdigit() for char in _BUSINESS_LABEL.sub("", text))


def without_business_per_phrases(text: str) -> str:
    """Suppress only the prepositional phrase for PER-token scanning."""
    return _PER_BUSINESS_UNIT.sub("", text)
