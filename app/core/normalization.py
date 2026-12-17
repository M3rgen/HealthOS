"""Source-neutral normalization: UTC timestamps, units, digests and SQL numeric bounds."""

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import Context, Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from sqlalchemy import Numeric
from sqlalchemy.orm import DeclarativeBase

from app.core.daily_operands import fit_numeric

# Decimal can reject a syntactically numeric exponent beyond its implementation limit.
# Ordinary text in generic payload attributes is still not a numeric measurement.
_DECIMAL_TEXT = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")


def number(value: object) -> Decimal | None:
    """Ignore missing/text fields, but reject unrepresentable numeric measurements.

    Write callers catch DecimalException around normalization only. Read paths retain
    common.number's permissive parsing and their existing finite arithmetic checks.
    """
    if isinstance(value, bool) or value is None:
        return None
    text = str(value)
    try:
        parsed = Decimal(text, context=Context(traps=[InvalidOperation]))
    except (InvalidOperation, ValueError):
        if _DECIMAL_TEXT.fullmatch(text.strip()):
            raise InvalidOperation("Unrepresentable source number") from None
        return None
    if not parsed.is_finite():
        raise InvalidOperation("Nonfinite source number")
    return parsed


def duration_seconds(value: object) -> Decimal | None:
    return number(value[:-1] if isinstance(value, str) and value.endswith("s") else value)


def first_number(
    payload: dict,
    candidates: tuple[str, ...],
    *,
    parse: Callable[[object], Decimal | None] = number,
) -> Decimal | None:
    """Select the first parsed field, preserving the caller's numeric error policy."""
    for name in candidates:
        parsed = parse(payload.get(name))
        if parsed is not None:
            return parsed
    return None


def from_milli(value: Decimal) -> Decimal:
    """Shift the unit exactly, without context rounding before SQL scale rounding."""
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise InvalidOperation("Nonfinite source number")
    return Decimal((sign, digits, exponent - 3))


def terminating_decimal(value: Fraction) -> Decimal:
    """Convert an exact sum or product of finite decimals without ambient rounding."""
    context = Context(traps=[InvalidOperation])
    if value.denominator == 1:
        return Decimal(value.numerator, context=context)
    # The denominator contains only two and five. Both powers are bounded by
    # floor(log2(denominator)), so this power of ten is an exact common scale.
    scale = value.denominator.bit_length() - 1
    coefficient = value.numerator * (10**scale // value.denominator)
    sign, digits, _ = Decimal(coefficient, context=context).as_tuple()
    return Decimal((sign, digits, -scale), context=context)


def prepare_numeric(model: type[DeclarativeBase], values: dict) -> None:
    """Fit every Numeric column; only a required column's overflow rejects the record.

    An optional value that cannot be stored becomes NULL, so a measurement is never
    lost for its extra metric. Send the rounded Decimal too: PostgreSQL's wire numeric
    has exponent limits even when a tiny source number would round to zero.
    """
    for column in model.__table__.columns:
        kind = column.type
        if not isinstance(kind, Numeric):
            continue
        value = values.get(column.name)
        if value is None:
            continue
        precision, scale = kind.precision, kind.scale
        if precision is None or scale is None:
            raise RuntimeError("Numeric column requires explicit precision and scale")
        if not value.is_finite():
            raise InvalidOperation("Nonfinite normalized number")
        rounded = fit_numeric(value, precision, scale)
        if rounded is None and not column.nullable:
            raise InvalidOperation("Numeric column overflow")
        values[column.name] = rounded


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def payload_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


# An empty fraction just before the UTC offset, as in "01:30:00.+01:00".
_EMPTY_FRACTION = re.compile(r"[.,](?=[+\-zZ])")


def iso_datetime(text: str) -> datetime:
    """datetime.fromisoformat with Python 3.12's answer on every version (the image runs 3.12).

    3.13 refuses an empty fraction before the offset, which 3.12 reads as zero, and keeps the
    fraction of an offset under one second, which 3.12 reads as UTC.
    """
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        empty = _EMPTY_FRACTION.search(text)
        if empty is None:
            raise
        parsed = datetime.fromisoformat(text[: empty.end()] + "0" + text[empty.end() :])
    offset = parsed.utcoffset()
    if offset and abs(offset) < timedelta(seconds=1):
        return parsed.replace(tzinfo=UTC)
    return parsed


def parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = iso_datetime(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=parsed.tzinfo or UTC).astimezone(UTC)
    except (ValueError, OverflowError):
        # A valid local datetime can overflow Python's year range when converted to UTC.
        return None


def instant_ms(value: Any) -> datetime | None:
    """An epoch in milliseconds; flags and unrepresentable instants are absent."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def civil_bounds(day: date, zone: tzinfo = UTC) -> tuple[datetime, datetime]:
    """Half-open UTC bounds of a civil day, including 23/25-hour timezone days."""
    return (
        datetime.combine(day, time.min, zone).astimezone(UTC),
        datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC),
    )
