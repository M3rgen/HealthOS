"""Choose the Garmin resting quantity before it can displace an equivalent field."""

import json
from decimal import Context, Decimal, DecimalException, localcontext

from app.core.daily_operands import Operand, OperandIssue
from app.core.daily_validity import eligible_daily
from app.core.normalization import prepare_numeric
from app.models.health import RestingHeartRate
from app.parsers.common import daily_number


def parsed_leaf(value: object) -> Operand:
    # Decode only the selected member, before default JSON floats erase its sign.
    if not isinstance(value, str):
        return OperandIssue.UNREADABLE
    try:
        return daily_number(json.loads(value, parse_float=str, parse_int=str, parse_constant=str))
    except (ValueError, RecursionError):
        return OperandIssue.UNREADABLE


def projection_leaf(value: object) -> Decimal | None:
    operand = daily_number(value)
    return operand if isinstance(operand, Decimal) else None


def resting_choice(primary: Operand, backup: Operand) -> tuple[Decimal | None, int]:
    """Return a positive stored quantity and its branch. Overflow stops selection."""
    for branch, candidate in enumerate((primary, backup)):
        if candidate is OperandIssue.POSITIVE_OVERFLOW:
            return None, branch
        if candidate is OperandIssue.POSITIVE_UNDERFLOW:
            continue  # Below the storage quantum; allow the other field.
        if not isinstance(candidate, Decimal) or not eligible_daily("resting_bpm", candidate):
            continue
        fitted = {"bpm": candidate}
        try:
            with localcontext(Context()):
                prepare_numeric(RestingHeartRate, fitted)
        except DecimalException:
            return None, branch
        if eligible_daily("resting_bpm", fitted["bpm"]):
            return fitted["bpm"], branch
    return None, 0
