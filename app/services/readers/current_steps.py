"""Read a step measurement from its current payload, never a retained normalized row."""

from datetime import datetime
from decimal import Decimal
from typing import Literal, overload

from app.core.records import RecordType
from app.parsers.common import payload_for, temporal
from app.parsers.google_daily import daily_steps


@overload
def read_current_steps(
    record: dict, exact: Literal[False] = False
) -> tuple[datetime, datetime, float] | None: ...


@overload
def read_current_steps(
    record: dict, exact: Literal[True]
) -> tuple[datetime, datetime, Decimal] | None: ...


def read_current_steps(
    record: dict, exact: bool = False
) -> tuple[datetime, datetime, Decimal | float] | None:
    measured = read_exact_current_steps(record)
    if exact or measured is None:
        return measured
    left, right, count = measured
    return left, right, float(count) if count else 0.0


def read_exact_current_steps(record: dict) -> tuple[datetime, datetime, Decimal] | None:
    left, right, count, _ = read_exact_current_steps_with_field(record)
    if count is None or left is None or right is None or right <= left:
        return None
    return left, right, count


def read_exact_current_steps_with_field(
    record: dict,
) -> tuple[datetime | None, datetime | None, Decimal | None, str | None]:
    """Use normalization's field aliases and time parser, preserving measured zero.

    A correction that cannot normalize deliberately leaves the old Steps row in place.
    Its count and interval are historical evidence, so readers must validate both against
    the current raw payload. Eligibility (identity, quarantine, deletion) stays with the
    caller's query; this function only establishes whether a measurement exists.
    """
    spec = RecordType("steps")
    field, count = daily_steps(payload_for(spec, record))
    left, right, _ = temporal(spec, record)
    return left, right, count, field
