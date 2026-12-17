"""Apple units, timestamps and interval handling for candidate rows."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Context, Decimal, DecimalException, InvalidOperation, localcontext
from fractions import Fraction
from typing import Any

from app.apple.records import (
    CATEGORY,
    HAE_METRIC,
    HAE_WORKOUT,
    QUANTITY,
    RECORD,
    AppleRecord,
    parse_apple_date,
)
from app.core import normalization as numeric
from app.core.daily_operands import finite_sleep_seconds, sleep_operand

from .apple_normalize_validation import RejectedRow

# Sleep stage of a record value (export category values and HAE ``value`` texts).
SLEEP_STAGES = {
    "HKCategoryValueSleepAnalysisAsleepCore": "core",
    "HKCategoryValueSleepAnalysisAsleepDeep": "deep",
    "HKCategoryValueSleepAnalysisAsleepREM": "rem",
    "HKCategoryValueSleepAnalysisAwake": "awake",
    "HKCategoryValueSleepAnalysisAsleep": "asleep",
    "HKCategoryValueSleepAnalysisAsleepUnspecified": "asleep",
    "HKCategoryValueSleepAnalysisInBed": "in_bed",
    "core": "core",
    "deep": "deep",
    "rem": "rem",
    "awake": "awake",
    "asleep": "asleep",
    "unspecified": "asleep",
    "asleep unspecified": "asleep",
    "in bed": "in_bed",
    "inbed": "in_bed",
}
ASLEEP_STAGES = ("core", "deep", "rem", "asleep")
NIGHT = "night"
STAGE_COLUMN = {
    "core": "light_sleep_seconds",
    "deep": "deep_sleep_seconds",
    "rem": "rem_sleep_seconds",
    "awake": "awake_seconds",
}

# Unit factors to the column's unit (keys compared as given first, then case-folded).
METERS = {"m": 1, "km": 1000, "mi": "1609.344", "ft": "0.3048", "yd": "0.9144", "cm": "0.01"}
KCAL = {"kcal": 1, "Cal": 1, "kJ": "0.2390057361376673", "J": "0.0002390057361376673"}
KCAL_EXACT = {"cal": "0.001"}  # a small calorie: only with this exact spelling
KILOGRAMS = {"kg": 1, "lb": "0.45359237", "lbs": "0.45359237", "g": "0.001"}
KILOGRAMS |= {"oz": "0.028349523125", "st": "6.35029318"}
SECONDS: dict[str, str | int] = {
    "s": 1,
    "sec": 1,
    "min": 60,
    "hr": 3600,
    "h": 3600,
    "hour": 3600,
    "hours": 3600,
}
SECONDS |= {"ms": "0.001", "d": 86400, "day": 86400}
MILLISECONDS: dict[str, str | int] = {
    "ms": 1,
    "millisecond": 1,
    "milliseconds": 1,
    "s": 1000,
    "sec": 1000,
    "second": 1000,
    "seconds": 1000,
}
ACTIVITY_UNITS = {
    "appleMoveTime": "min",
    "appleMoveTimeGoal": "min",
    "appleExerciseTime": "min",
    "appleExerciseTimeGoal": "min",
    "appleStandHours": "count",
    "appleStandHoursGoal": "count",
}
_OFFSET = re.compile(r"([+-])(\d{2}):?(\d{2})\s*$")
_HAE_START = ("start", "startDate", "sleepStart", "inBedStart", "date")
HAE_END_FIELDS = ("end", "endDate", "sleepEnd", "inBedEnd")
SLEEP_START = ("sleepStart", "inBedStart")
SLEEP_END = ("sleepEnd", "inBedEnd")


def sleep_stage(source_record_id: str | None) -> str | None:
    """The stage of an Apple ``sleep_sessions`` row (the last field of its id)."""
    if not source_record_id:
        return None
    return source_record_id.rsplit(":", 1)[-1]


def channel_of(source_record_id: str | None) -> str | None:
    """The channel (``export`` or ``hae``) of an Apple row's ``source_record_id``."""
    if not source_record_id:
        return None
    return source_record_id.split(":", 1)[0]


def number(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, str | int | float | Decimal):
        return None
    try:
        return numeric.number(value)
    except DecimalException:
        return None


def _factor(
    table: dict[str, str | int], unit: object, exact: dict[str, str] | None = None
) -> Decimal | None:
    if not isinstance(unit, str):
        return None
    text = unit.strip()
    context = Context(traps=[InvalidOperation])
    if exact and text in exact:
        return Decimal(str(exact[text]), context=context)
    if text in table:
        return Decimal(str(table[text]), context=context)
    folded = {name.casefold(): value for name, value in table.items()}
    found = folded.get(text.casefold())
    return Decimal(str(found), context=context) if found is not None else None


def convert(
    value: Decimal | None, unit: object, table: dict[str, str | int], *, default: str | None = None
) -> Decimal | None:
    """``value`` in the table's unit; ``default`` names the unit assumed when none is given
    (an unknown unit gives None: a number of unknown scale is not guessed)."""
    if value is None:
        return None
    if unit is None or (isinstance(unit, str) and not unit.strip()):
        if default is None:
            return None
        unit = default
    factor = _factor(table, unit, KCAL_EXACT if table is KCAL else None)
    if factor is None:
        return None
    with localcontext(Context()):
        return value if factor == 1 else value * factor


def sleep_seconds(value: object, unit: object) -> Decimal | None:
    quantity = sleep_operand(value)
    if quantity is None:
        return None
    if unit is None or (isinstance(unit, str) and not unit.strip()):
        unit = "hr"
    factor = _factor(SECONDS, unit)
    if factor is None:
        return None
    quantity = finite_sleep_seconds(quantity)
    seconds = numeric.terminating_decimal(Fraction(quantity) * Fraction(factor))
    return finite_sleep_seconds(seconds)


@dataclass(frozen=True)
class SleepPart:
    seconds: Decimal | None
    rejected: bool = False


def sleep_part(value: object, unit: object) -> SleepPart:
    try:
        return SleepPart(sleep_seconds(value, unit))
    except DecimalException:
        return SleepPart(None, rejected=True)


def night_total(
    parts: dict, unit: object, *, stage: Callable[[str], SleepPart] | None = None
) -> Decimal | None:
    """Read the explicit total, or sum only the contributing asleep stages."""
    try:
        total = sleep_seconds(parts.get("totalSleep"), unit)
        if total is not None:
            return total if total >= 0 else None
        known = []
        for name in ("asleep", "core", "deep", "rem"):
            part = stage(name) if stage is not None else sleep_part(parts.get(name), unit)
            if part.rejected:
                return None
            if part.seconds is not None:
                known.append(part.seconds)
        if not known or any(value < 0 for value in known):
            return None
        return numeric.terminating_decimal(sum(map(Fraction, known), Fraction()))
    except DecimalException:
        return None


def celsius(value: Decimal | None, unit: object) -> Decimal | None:
    if value is None:
        return None
    text = unit.strip().casefold() if isinstance(unit, str) else "degc"
    if text in {"degc", "°c", "c", "celsius", ""}:
        return value
    if text in {"degf", "°f", "f", "fahrenheit"}:
        with localcontext(Context()):
            return (value - 32) * 5 / 9
    return None


def millisecond_exponent(unit: object) -> int | None:
    """Resolve the unit as a power of ten without applying it to a value."""
    factor = _factor(MILLISECONDS, unit)
    return factor.adjusted() if factor is not None else None


def shift_quantity(value: Decimal, places: int) -> Decimal | None:
    if not places:
        return value
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        return value
    try:
        return Decimal((sign, digits, exponent + places), context=Context(traps=[InvalidOperation]))
    except (DecimalException, OverflowError):
        return None


def percent(value: Decimal | None) -> Decimal | None:
    """Convert fractions to percent exactly, before storage rounding."""
    with localcontext(Context()):
        return shift_quantity(value, 2) if value is not None and value <= 1 else value


def offset_of(text: object) -> str | None:
    """``+01:00`` from an Apple timestamp's offset (``2026-11-06 07:00:00 +0100``)."""
    if not isinstance(text, str):
        return None
    match = _OFFSET.search(text)
    if match is None:
        return None
    return f"{match.group(1)}{match.group(2)}:{match.group(3)}"


def _first_timestamp(values: dict[str, Any], names: tuple[str, ...]) -> str | None:
    for name in names:
        value = values.get(name)
        if isinstance(value, str) and parse_apple_date(value) is not None:
            return value
    return None


def record_timezone(record: AppleRecord, *, summarized_sleep: bool = False) -> str | None:
    """Offset of the timestamp selected as the start, retaining the legacy offset format."""
    if record.kind == HAE_METRIC:
        names = SLEEP_START if summarized_sleep else _HAE_START
        return offset_of(_first_timestamp(point_of(record), names))
    if record.kind == HAE_WORKOUT:
        workout = record.body.get("workout")
        return (
            offset_of(_first_timestamp(workout, ("start",))) if isinstance(workout, dict) else None
        )
    return offset_of(_first_timestamp(record.body, ("startDate",)))


def validate_interval(start: datetime | None, end: datetime | None) -> None:
    if (
        (start is not None and start.utcoffset() is None)
        or (end is not None and end.utcoffset() is None)
        or (start is not None and end is not None and end < start)
    ):
        raise RejectedRow("projection_interval")


def _hae_bucket(aggregation: object) -> timedelta | None:
    """The span of a summarized HAE point from the automation's aggregation header
    (undocumented values: anything naming seconds/minutes/hours/days/weeks)."""
    if not isinstance(aggregation, str):
        return None
    text = aggregation.casefold()
    for word, span in (
        ("sec", timedelta(seconds=1)),
        ("min", timedelta(minutes=1)),
        ("hour", timedelta(hours=1)),
        ("day", timedelta(days=1)),
        ("week", timedelta(weeks=1)),
    ):
        if word in text:
            return span
    return None


def point_of(record: AppleRecord) -> dict[str, Any]:
    point = record.body.get("point")
    return point if isinstance(point, dict) else {}


def interval(
    record: AppleRecord, *, infer_bucket: bool = True
) -> tuple[datetime | None, datetime | None]:
    """The record's start and end; a HAE point without an end spans its aggregation bucket
    (or is an instant when the bucket is unknown)."""
    start, end = record.start, record.end
    if record.kind == HAE_METRIC:
        point = point_of(record)
        start = start or parse_apple_date(_first_timestamp(point, _HAE_START))
        end = end or parse_apple_date(_first_timestamp(point, HAE_END_FIELDS))
        validate_interval(start, end)
        if infer_bucket and start is not None and end is None:
            bucket = _hae_bucket(record.body.get("aggregation"))
            end = start + bucket if bucket is not None else start
    elif record.kind in (QUANTITY, CATEGORY, RECORD):
        start = start or parse_apple_date(record.body.get("startDate"))
        end = end or parse_apple_date(record.body.get("endDate"))
    if start is not None and end is None:
        end = start
    validate_interval(start, end)
    return start, end
