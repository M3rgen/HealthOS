"""Explicit codecs for schema fields that carry dates, instants, decimals or bytes."""

import base64
import binascii
import re
from datetime import UTC, date, datetime
from decimal import Decimal

MAX_CHUNK = 64 * 1024
_MAX_DECIMAL = 256
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_INSTANT = re.compile(_DAY.pattern + r"T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")


class WireError(RuntimeError):
    """A frame or field violated the protocol. The diagnosis carries no input."""

    def __init__(self) -> None:
        super().__init__("worker_protocol")


def encode_date(value: date) -> str:
    if type(value) is not date:
        raise WireError()
    return value.isoformat()


def decode_date(value: object) -> date:
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        raise WireError()
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise WireError() from None


def encode_instant(value: datetime) -> str:
    if value.utcoffset() is None:
        raise WireError()
    try:
        return value.astimezone(UTC).isoformat(timespec="microseconds").removesuffix("+00:00") + "Z"
    except (ValueError, OverflowError):
        raise WireError() from None


def decode_instant(value: object) -> datetime:
    if not isinstance(value, str) or not _INSTANT.fullmatch(value):
        raise WireError()
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise WireError() from None


def encode_decimal(value: Decimal) -> str:
    parts = value.as_tuple()
    exponent = parts.exponent
    if not isinstance(exponent, int) or len(parts.digits) + abs(exponent) > 2 * _MAX_DECIMAL:
        raise WireError()
    encoded = format(value, "f")
    decode_decimal(encoded)
    return encoded


def decode_decimal(value: object) -> Decimal:
    if not isinstance(value, str) or len(value) > _MAX_DECIMAL or not _DECIMAL.fullmatch(value):
        raise WireError()
    return Decimal(value)


def encode_bytes(value: bytes) -> dict[str, int | str]:
    if len(value) > MAX_CHUNK:
        raise WireError()
    return {"base64": base64.b64encode(value).decode("ascii"), "raw_len": len(value)}


def decode_bytes(value: object) -> bytes:
    if not isinstance(value, dict) or value.keys() != {"base64", "raw_len"}:
        raise WireError()
    encoded, length = value["base64"], value["raw_len"]
    if type(length) is not int or not 0 <= length <= MAX_CHUNK:
        raise WireError()
    if not isinstance(encoded, str) or len(encoded) != 4 * ((length + 2) // 3):
        raise WireError()
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise WireError() from None
    if len(decoded) != length or base64.b64encode(decoded).decode("ascii") != encoded:
        raise WireError()
    return decoded
