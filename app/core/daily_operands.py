"""Decode exact numeric operands for daily field selection.

Digits are Unicode decimal characters (category Nd) in the coefficient,
exponent and NaN payload. Special names are case-insensitive ASCII letters.
"""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import MAX_EMAX, MIN_ETINY, ROUND_HALF_UP, Context, Decimal, InvalidOperation
from enum import Enum, auto
from fractions import Fraction
from functools import partial
from itertools import islice
from math import isfinite
from typing import Any
from unicodedata import decimal

from app.core.retained_identity import MAX_SPELLING as _MAX_SPELLING
from app.core.retained_identity import IntegerToken, retained_integer


class OperandIssue(Enum):
    UNREADABLE = auto()
    NONFINITE = auto()
    POSITIVE_OVERFLOW = auto()
    POSITIVE_UNDERFLOW = auto()
    TOO_LONG = auto()
    NEGATIVE_UNREPRESENTABLE = auto()


type Operand = Decimal | OperandIssue

# JSONB can spell an exponent as thousands of positional zeros. Bound both the
# spelling and the coefficient, including plain integers, before converting.
_MAX_DIGITS = 4_096
_INTEGER_OPERAND_LIMIT = 10**_MAX_DIGITS
# Midpoint above binary64's largest finite value. Rounding this tie overflows.
_OVERFLOW_AT = Decimal(2**1024 - 2**970, context=Context(traps=[InvalidOperation]))
_FINITE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_NONFINITE = re.compile(r"[+-]?(?:(?ai:inf(?:inity)?)|(?ai:s?nan)\d*)")

# Every binary64 rounding midpoint is an odd integer of at most 54 bits times
# a power of two no smaller than 2**-1075. Its exact decimal needs fewer than
# 800 significant digits, as do the fixed-scale SQL and percent boundaries.
_QUANTITY_PREFIX = 800


@dataclass(frozen=True)
class _QuantitySpelling:
    sign: int
    digits: tuple[int, ...]
    significant: int
    exponent: int

    def operand(self) -> Operand:
        adjusted = self.exponent + max(0, self.significant - 1)
        if self.exponent < MIN_ETINY or adjusted > MAX_EMAX:
            return OperandIssue.UNREADABLE
        exponent = self.exponent + self.significant - len(self.digits)
        context = Context(traps=[InvalidOperation])
        return Decimal((self.sign, self.digits, exponent), context=context)


def _quantity_characters(source: str) -> Iterator[str]:
    """Apply the decoder's outer whitespace and digit separator rules in one pass."""
    characters = iter(source)
    started = False
    for character in characters:
        if character.isspace():
            if not started:
                continue
            if not all(rest.isspace() for rest in characters):
                yield "\x00"
            return
        started = True
        if character != "_":
            yield character


def _quantity_exponent(characters: Iterator[str], limit: int) -> int | None:
    character = next(characters, "")
    negative = character == "-"
    if character in ("+", "-"):
        character = next(characters, "")
    if not character:
        return None
    exponent = 0
    while character:
        digit = decimal(character, -1)
        if digit < 0:
            return None
        if exponent < limit:
            exponent = min(limit, exponent * 10 + digit)
        character = next(characters, "")
    return -exponent if negative else exponent


def _quantity_special(character: str, characters: Iterator[str]) -> OperandIssue:
    if character in ("I", "i"):
        valid = "".join(islice(characters, 7)).lower() in {"nf", "nfinity"} and not next(
            characters, ""
        )
    else:
        if character in ("S", "s"):
            character = next(characters, "")
        valid = (character + "".join(islice(characters, 2))).lower() == "nan" and all(
            decimal(rest, -1) >= 0 for rest in characters
        )
    return OperandIssue.NONFINITE if valid else OperandIssue.UNREADABLE


def _scan_quantity(source: str) -> _QuantitySpelling | OperandIssue:
    characters = _quantity_characters(source)
    character = next(characters, "")
    sign = int(character == "-")
    if character in ("+", "-"):
        character = next(characters, "")
    if character in ("I", "i", "N", "n", "S", "s"):
        return _quantity_special(character, characters)
    digits: list[int] = []
    significant = fraction = 0
    point = sticky = seen_digit = False
    while character:
        digit = decimal(character, -1)
        if digit >= 0:
            seen_digit = True
            fraction += point
            if digit or significant:
                significant += 1
                if len(digits) < _QUANTITY_PREFIX:
                    digits.append(digit)
                elif digit:
                    sticky = True
        elif character == "." and not point:
            point = True
        else:
            break
        character = next(characters, "")
    if not seen_digit or character not in ("", "e", "E"):
        return OperandIssue.UNREADABLE
    exponent = _quantity_exponent(characters, -MIN_ETINY + len(source) + 1) if character else 0
    if exponent is None:
        return OperandIssue.UNREADABLE
    # Keep a nonzero tail on the same side of any rounding midpoint.
    if sticky:
        digits.append(1)
    return _QuantitySpelling(sign, tuple(digits), significant, exponent - fraction)


def _finite_operand(value: Decimal, *, allow_binary64_overflow: bool) -> Operand:
    if not value.is_finite():
        return OperandIssue.NONFINITE
    if len(value.as_tuple().digits) > _MAX_DIGITS:
        return OperandIssue.TOO_LONG
    if not allow_binary64_overflow:
        comparison = Context(traps=[InvalidOperation]).compare(value, _OVERFLOW_AT)
        if not comparison.is_signed():
            return OperandIssue.POSITIVE_OVERFLOW
    return value


def exact_operand(
    source: object, *, reject_unrepresentable: bool = False, allow_binary64_overflow: bool = False
) -> Operand:
    """Decode a Python operand independently of the caller's Decimal context."""
    if isinstance(source, IntegerToken):
        source = _integer_operand(source)
    if isinstance(source, Decimal):
        return _finite_operand(source, allow_binary64_overflow=allow_binary64_overflow)
    if isinstance(source, int) and not isinstance(source, bool):
        if source.bit_length() > _MAX_DIGITS * 4:
            return OperandIssue.TOO_LONG
        return _finite_operand(
            Decimal(source, context=Context(traps=[InvalidOperation])),
            allow_binary64_overflow=allow_binary64_overflow,
        )
    if not isinstance(source, str):
        return source if isinstance(source, OperandIssue) else OperandIssue.UNREADABLE
    return _text_operand(source, reject_unrepresentable, allow_binary64_overflow)


def export_quantity_operand(source: object) -> Operand:
    """Retain the sign and rounding boundaries of an Export XML quantity."""
    if isinstance(source, str):
        scanned = _scan_quantity(source)
        return scanned if isinstance(scanned, OperandIssue) else scanned.operand()
    return exact_operand(repr(source) if isinstance(source, float) else source)


def strict_signed_operand(source: object, *, allow_binary64_overflow: bool = False) -> Operand:
    """Keep the sign when a bounded numeric spelling cannot become a Decimal."""
    if isinstance(source, str):
        return _text_operand(source, True, allow_binary64_overflow, keep_negative=True)
    return exact_operand(
        source, reject_unrepresentable=True, allow_binary64_overflow=allow_binary64_overflow
    )


def _text_operand(
    source: str,
    reject_unrepresentable: bool,
    allow_binary64_overflow: bool,
    *,
    keep_negative: bool = False,
) -> Operand:
    if len(source) > _MAX_SPELLING:
        if keep_negative:
            scanned = _scan_quantity(source)
            if isinstance(scanned, _QuantitySpelling) and scanned.sign and scanned.significant:
                return OperandIssue.NEGATIVE_UNREPRESENTABLE
        return OperandIssue.TOO_LONG
    # Retain Decimal's digit separator grammar in quoted operands.
    spelling = source.strip().replace("_", "")
    if _NONFINITE.fullmatch(spelling):
        return OperandIssue.NONFINITE
    if not _FINITE.fullmatch(spelling):
        return OperandIssue.UNREADABLE
    mantissa, _, exponent = spelling.lower().partition("e")
    coefficient = mantissa.lstrip("+-").replace(".", "")
    if not coefficient.isascii():
        coefficient = "".join(str(decimal(digit)) for digit in coefficient)
    significant = coefficient.lstrip("0")
    if len(significant) > _MAX_DIGITS:
        if keep_negative and spelling.startswith("-"):
            return OperandIssue.NEGATIVE_UNREPRESENTABLE
        return OperandIssue.TOO_LONG
    context = Context(traps=[InvalidOperation])
    try:
        value = Decimal(spelling, context=context)
        if not allow_binary64_overflow and not context.compare(value, _OVERFLOW_AT).is_signed():
            return OperandIssue.POSITIVE_OVERFLOW
        return value
    except InvalidOperation:
        if not significant:
            return Decimal("-0" if spelling.startswith("-") else "0", context=context)
        if spelling.startswith("-"):
            if keep_negative:
                return OperandIssue.NEGATIVE_UNREPRESENTABLE
            return OperandIssue.TOO_LONG if reject_unrepresentable else OperandIssue.UNREADABLE
        if exponent.startswith("-"):
            return OperandIssue.POSITIVE_UNDERFLOW
        return OperandIssue.POSITIVE_OVERFLOW


class _RetainedFloat(float):
    """Use the original float for JSON metadata and its token for exact arithmetic."""

    spelling: str

    def __new__(cls, spelling: str):
        value = super().__new__(cls, spelling)
        value.spelling = spelling
        return value


def wire_operand(source: object) -> Operand:
    """Use the archive spelling of numbers already decoded at a wire boundary."""
    if isinstance(source, _RetainedFloat):
        return exact_operand(source.spelling)
    return exact_operand(repr(source) if isinstance(source, float) else source)


def sleep_operand(source: object, *, allow_binary64_overflow: bool = False) -> Decimal | None:
    """Distinguish unreadable text from invalid numeric sleep evidence."""
    parsed = exact_operand(
        _float_spelling(source) if isinstance(source, float) else source,
        reject_unrepresentable=True,
        allow_binary64_overflow=allow_binary64_overflow,
    )
    if parsed is OperandIssue.UNREADABLE:
        return None
    if isinstance(parsed, OperandIssue):
        raise InvalidOperation("Unrepresentable sleep evidence")
    return parsed


def bounded_json_integer(spelling: str) -> int | OperandIssue:
    digits = len(spelling.removeprefix("-"))
    if digits <= 19:
        return int(spelling)
    if digits > _MAX_DIGITS:
        return OperandIssue.TOO_LONG
    return int(Decimal(spelling, context=Context(traps=[InvalidOperation])))


def _integer_operand(token: IntegerToken) -> int | OperandIssue:
    if token.ascii_digits is None:
        return OperandIssue.TOO_LONG
    return bounded_json_integer(token.ascii_digits.decode("ascii"))


def _float_spelling(value: float) -> str:
    return value.spelling if isinstance(value, _RetainedFloat) else repr(value)


def exact_measurement_view(value: Any) -> Any:
    """Apply the strict numeric decoder to an already decoded retained document."""
    if isinstance(value, dict):
        return {key: exact_measurement_view(item) for key, item in value.items()}
    if isinstance(value, list):
        return [exact_measurement_view(item) for item in value]
    if isinstance(value, IntegerToken):
        return _integer_operand(value)
    if isinstance(value, float):
        return exact_operand(_float_spelling(value), reject_unrepresentable=True)
    if isinstance(value, int) and not isinstance(value, bool):
        if abs(value) >= _INTEGER_OPERAND_LIMIT:
            return OperandIssue.TOO_LONG
    return value


def exact_json_loads(
    text: str, *, reject_unrepresentable: bool = False, retain_wire_types: bool = False
):
    """Retain numeric operands without decoding a pathological integer or exponent."""
    if retain_wire_types:
        return json.loads(text, parse_int=retained_integer, parse_float=_RetainedFloat)
    parse = (
        partial(exact_operand, reject_unrepresentable=True)
        if reject_unrepresentable
        else exact_operand
    )
    return json.loads(
        text,
        parse_int=bounded_json_integer,
        parse_float=parse,
        parse_constant=parse,
    )


def json_operand(text: str | None) -> Operand:
    if text is not None:
        try:
            return exact_operand(exact_json_loads(text))
        except (ValueError, RecursionError):
            pass
    return OperandIssue.UNREADABLE


def fit_numeric(value: Decimal, precision: int, scale: int) -> Decimal | None:
    """Round as PostgreSQL Numeric(p, s), or None on overflow including rounding carry.

    Bound the quantize context by the schema, never by an untrusted source exponent.
    """
    integer_digits = precision - scale
    if value and value.adjusted() >= integer_digits:
        return None
    context = Context(prec=precision + 1, rounding=ROUND_HALF_UP, traps=[InvalidOperation])
    quantum = Decimal((0, (1,), -scale), context=context)
    rounded = value.quantize(quantum, context=context)
    return None if rounded and rounded.adjusted() >= integer_digits else rounded


def finite_sleep_seconds(value: Decimal) -> Decimal:
    """Validate before clamping; a nonzero value must not become a float zero."""
    if not value.is_finite():
        raise InvalidOperation("Nonfinite sleep evidence")
    converted = float(value)
    if not isfinite(converted) or (converted == 0 and not value.is_zero()):
        raise InvalidOperation("Unrepresentable sleep evidence")
    return value if value else Decimal(0, context=Context(traps=[InvalidOperation]))


def round_microseconds(seconds: Decimal) -> int:
    """Round exact seconds to timestamp resolution, using nearest-even ties."""
    return round(Fraction(seconds) * 1_000_000)
