"""Apply the shared sign rule to parsed daily measurements."""

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from fractions import Fraction

_ZERO_ALLOWED = frozenset(("steps", "sleep_seconds"))
_POSITIVE_ONLY = frozenset(("resting_bpm", "hrv_ms", "spo2"))


def eligible_daily(metric: str, value: Decimal | None) -> bool:
    """Check exact sign before scaling, storage rounding or binary conversion."""
    if value is None or not value.is_finite():
        return False
    if metric in _ZERO_ALLOWED:
        return value >= 0
    return metric in _POSITIVE_ONLY and value > 0


def first_daily_field(
    metric: str,
    payload: Mapping[str, object],
    fields: Sequence[str],
    parse: Callable[[object], Decimal | None],
) -> tuple[str | None, Decimal | None, str | None]:
    """Return the chosen name, value and first supplied name for diagnostics."""
    first = None
    for field in fields:
        if field not in payload:
            continue
        if first is None:
            first = field
        value = parse(payload[field])
        if eligible_daily(metric, value):
            return field, value, first
    return None, None, first


def publish_ratio(value: Fraction) -> float | None:
    """Convert an exact daily result once, preserving the finite nonzero boundary."""
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if result != 0 or value == 0 else None
