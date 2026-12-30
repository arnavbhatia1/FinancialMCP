"""Shared utility functions and constants for the FinancialMCP package."""

import math
import re

TRADING_DAYS_PER_YEAR = 252

# "BRK.B" is written "BRK-B" by both Yahoo and SEC. Exchange suffixes such as
# ".TO" or ".L" must be left alone.
_SHARE_CLASS = re.compile(r"^([A-Z]+)\.([AB])$")


def safe_round(value: float | None, decimals: int = 4) -> float | None:
    """Round *value*; None for None, NaN or infinity."""
    if value is None:
        return None
    number = float(value)
    return round(number, decimals) if math.isfinite(number) else None


def as_number(value) -> float | None:
    """*value* as a finite float, or None (Yahoo sometimes sends "Infinity")."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def normalize_symbol(symbol: str) -> str:
    """Canonical ticker: trimmed, upper-case, no "$", share classes dashed."""
    cleaned = symbol.strip().upper().lstrip("$")
    return _SHARE_CLASS.sub(r"\1-\2", cleaned)


def parse_symbols(symbols: str) -> list[str]:
    """Comma-separated tickers as a normalized, de-duplicated list."""
    parsed = (normalize_symbol(s) for s in symbols.split(","))
    return list(dict.fromkeys(s for s in parsed if s))
