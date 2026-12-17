"""Equivalent fields for Google daily measurements."""

import math
from decimal import Decimal, InvalidOperation

from app.core.daily_operands import OperandIssue, wire_operand
from app.core.daily_validity import eligible_daily

DAILY_SPO2_FIELDS = ("averagePercentage", "percentage", "average")
DAILY_STEP_FIELDS = ("count", "countSum", "steps")


def daily_field(
    metric: str, payload: dict, fields: tuple[str, ...]
) -> tuple[str | None, Decimal | None]:
    """Resolve equivalent fields while retaining Google's in-record numeric barrier."""
    first = None
    for field in fields:
        if field not in payload:
            continue
        if first is None:
            first = field
        value, _, barrier = daily_operand(metric, payload[field])
        if barrier:
            break
        if value is not None:
            return field, value
    return first, None


def daily_operand(metric: str, supplied: object) -> tuple[Decimal | None, str | None, bool]:
    """Resolve one wire operand, including a sign rejection or numeric barrier."""
    value = wire_operand(supplied)
    if not isinstance(value, Decimal):
        return (
            None,
            None,
            value
            in (
                OperandIssue.NONFINITE,
                OperandIssue.POSITIVE_OVERFLOW,
                OperandIssue.POSITIVE_UNDERFLOW,
            ),
        )
    if not eligible_daily(metric, value):
        return None, "negative" if value < 0 else "zero", False
    converted = float(value)
    if not math.isfinite(converted) or (converted == 0 and value != 0):
        return None, None, True
    return value, None, False


def daily_spo2(payload: dict) -> tuple[str | None, Decimal | None]:
    return daily_field("spo2", payload, DAILY_SPO2_FIELDS)


def daily_steps(payload: dict) -> tuple[str | None, Decimal | None]:
    return daily_field("steps", payload, DAILY_STEP_FIELDS)


def first_projection_operand(payload: dict, fields: tuple[str, ...]) -> Decimal | None:
    """Keep the original projection field order and numeric rejection on storage."""
    for field in fields:
        value = wire_operand(payload.get(field))
        if isinstance(value, Decimal):
            return value
        if value is OperandIssue.NONFINITE:
            raise InvalidOperation("Nonfinite source number")
        if value is OperandIssue.POSITIVE_UNDERFLOW:
            return Decimal(0)  # Scalar projection evidence at SQL scale only.
        if value is OperandIssue.POSITIVE_OVERFLOW:
            break
    return None
