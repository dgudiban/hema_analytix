"""Unit string helpers."""

# Canonical equivalences (equality-only; no value conversion is performed).
# 1 cubic millimeter == 1 microliter, so "cumm" == "/uL".
_EQUIVALENT_UNITS = {
    "cumm": "/ul",
    "/cumm": "/ul",
    "cu.mm": "/ul",
    "mill/cumm": "million/ul",
    "mill/cu.mm": "million/ul",
    "mill/ul": "million/ul",
}


def normalize_unit(unit: str | None) -> str:
    """Light unit normalization for compatibility checks.

    Lowercases, maps µ -> u, and drops spaces so "K/µL", "k/ul" and "K / µL"
    compare equal, then maps known-equivalent spellings ("cumm" -> "/ul").
    This is equality-only: no unit *conversion* is performed.
    """
    canonical = (unit or "").lower().replace("µ", "u").replace(" ", "")
    return _EQUIVALENT_UNITS.get(canonical, canonical)


# Cell-count units expressed as a factor to cells per microliter (/uL).
# Indian labs commonly report platelets in lakhs/cumm (1 lakh = 100,000)
# and WBC as a raw count per cumm, while US labs use K/uL (x10^3/uL) and
# M/uL (x10^6/uL). Comparing raw numbers across these invents huge deltas,
# so Compare converts through this table when both units are known counts.
_COUNT_FACTORS = {
    "/ul": 1.0,
    "cells/ul": 1.0,
    "k/ul": 1_000.0,
    "x10^3/ul": 1_000.0,
    "10^3/ul": 1_000.0,
    "thousand/ul": 1_000.0,
    "thousands/ul": 1_000.0,
    "lakhs/cumm": 100_000.0,
    "lakh/cumm": 100_000.0,
    "lakhs/ul": 100_000.0,
    "m/ul": 1_000_000.0,
    "million/ul": 1_000_000.0,
    "million/cumm": 1_000_000.0,
    "x10^6/ul": 1_000_000.0,
    "10^6/ul": 1_000_000.0,
}


def convert_value(
    value: float | None, from_unit: str | None, to_unit: str | None
) -> float | None:
    """Convert a cell-count value between known count units.

    Returns the converted value, or None when either unit is not a known
    count unit (caller keeps the raw value). Same-unit returns value as-is.
    """
    if value is None:
        return None
    src = _COUNT_FACTORS.get(normalize_unit(from_unit))
    dst = _COUNT_FACTORS.get(normalize_unit(to_unit))
    if src is None or dst is None:
        return None
    return round(value * src / dst, 4)
