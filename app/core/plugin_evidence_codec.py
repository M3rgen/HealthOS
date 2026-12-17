"""Bounded, canonical JSON for plug-in reads and metric evidence. No host services."""

import hashlib
import json
import re
import struct
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from datetime import UTC, date, datetime, time, timedelta
from functools import cache
from math import isfinite
from types import MappingProxyType, UnionType
from typing import Any, ClassVar, Literal, Union, cast, get_args, get_origin, get_type_hints
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_TREE_BYTES = 16 * 1024 * 1024
MAX_DEPTH = 24
MAX_NODES = 262_144
MAX_EVIDENCE_IDS = 64
MAX_CIVIL_DAYS = 31
MAX_EXACT_INTEGER = 2**53
HEX64 = re.compile(r"[0-9a-f]{64}")
REF = re.compile(r"[0-9a-f]{32}")
_ARCHIVE_ID = re.compile(
    r"(?:raw\.(?:apple|garmin|google)\.[a-z0-9-]+|"
    r"projection\.(?:apple|garmin|google|demo|fit)\.[a-z0-9_-]+\.[a-z0-9-]+|declared|reader)"
    r"\.[a-f0-9]{64}"
)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_INSTANT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")
type Domain = Literal[
    "window",
    "raw",
    "projection",
    "session",
    "member",
    "set",
    "input",
    "result",
    "owner",
    "source",
    "provider",
    "reader",
]


class WireError(ValueError):
    """A value-free codec failure."""


@dataclass(frozen=True, slots=True)
class WireValue:
    """Base for the closed DTO schemas. Copy containers before retaining them."""

    _wire_optional_nulls: ClassVar[tuple[str, ...]] = ()

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is list:
                object.__setattr__(self, field.name, tuple(value))
            elif type(value) in (dict, MappingProxyType):
                object.__setattr__(self, field.name, MappingProxyType(dict(value)))


def parse_date(value: str) -> date:
    if type(value) is not str or not _DATE.fullmatch(value):
        raise WireError("invalid_wire")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise WireError("invalid_wire") from None


@dataclass(frozen=True, slots=True)
class CivilWindow(WireValue):
    first: str
    until: str
    timezone: str


def civil_interval(
    window: CivilWindow, *, days: int, now: datetime | None = None
) -> tuple[datetime, datetime]:
    if type(window) is not CivilWindow or type(window.timezone) is not str:
        raise WireError("invalid_wire")
    try:
        first, until = parse_date(window.first), parse_date(window.until)
        if not 1 <= (until - first).days <= days:
            raise WireError("invalid_wire")
        if not 1 <= len(window.timezone) <= 255:
            raise WireError("invalid_wire")
        zone = ZoneInfo(window.timezone)
        if now is not None:
            if now.utcoffset() is None or until - timedelta(days=1) > now.astimezone(zone).date():
                raise WireError("invalid_wire")
        bounds = tuple(
            _midnight(first + timedelta(days=i), zone) for i in range((until - first).days + 1)
        )
    except (ValueError, OverflowError, ZoneInfoNotFoundError) as exc:
        if isinstance(exc, WireError):
            raise
        raise WireError("invalid_wire") from None
    return bounds[0], bounds[-1]


def _midnight(day: date, zone: ZoneInfo) -> datetime:
    boundary = datetime.combine(day, time.min, zone).astimezone(UTC)
    if boundary.astimezone(zone).date() != day:
        raise WireError("invalid_wire")
    return boundary


def parse_instant(value: str) -> datetime:
    if type(value) is not str or not _INSTANT.fullmatch(value):
        raise WireError("invalid_wire")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise WireError("invalid_wire") from None


def instant_text(value: datetime) -> str:
    if value.utcoffset() is None:
        raise WireError("invalid_wire")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def instant_us(value: datetime) -> int:
    if value.utcoffset() is None:
        raise WireError("invalid_wire")
    return (value - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)


def utf8(value: str) -> bytes:
    if "\0" in value:
        raise WireError("invalid_wire")
    try:
        return value.encode("utf-8", "strict")
    except UnicodeEncodeError:
        raise WireError("invalid_wire") from None


def binary64(value: object, *, signed_zero: bool = False) -> float:
    """One normalization for JSON, result identity and DOUBLE PRECISION/REAL."""
    if type(value) is int and abs(value) <= MAX_EXACT_INTEGER:
        return float(value)
    if type(value) is float and isfinite(value):
        return value if value or signed_zero else 0.0
    raise WireError("invalid_wire")


def number_atom(value: int | float | None) -> tuple[str, str] | None:
    return None if value is None else ("f", struct.pack(">d", binary64(value)).hex())


class _Tree:
    def __init__(self, limit: int):
        self.remaining = limit
        self.nodes = MAX_NODES

    def visit(self, value: Any, depth: int = 0) -> Any:
        self.nodes -= 1
        if depth > MAX_DEPTH or self.nodes < 0:
            raise WireError("metric_output_budget")
        kind = type(value)
        if kind is str:
            if len(value) > self.remaining:
                raise WireError("metric_output_budget")
            self.remaining -= 2 + len(utf8(value))
        elif kind is int and value.bit_length() <= 64:
            self.remaining -= len(str(value))
        elif kind is float and isfinite(value):
            self.remaining -= len(repr(value))
        elif kind in (bool, type(None)):
            self.remaining -= 5 if value is False else 4
        elif kind in (list, tuple):
            self.charge(2 + max(0, len(value) - 1))
            return [self.visit(item, depth + 1) for item in value]
        elif kind in (dict, MappingProxyType):
            self.charge(2 + len(value) + max(0, len(value) - 1))
            return {
                self.key(key, depth): self.visit(item, depth + 1) for key, item in value.items()
            }
        elif isinstance(value, WireValue):
            optional = value._wire_optional_nulls
            omitted = optional if all(getattr(value, name) is None for name in optional) else ()
            return self.visit(
                {
                    field.name: getattr(value, field.name)
                    for field in fields(value)
                    if field.name not in omitted
                },
                depth,
            )
        else:
            raise WireError("invalid_wire")
        if self.remaining < 0:
            raise WireError("metric_output_budget")
        return value

    def charge(self, size: int) -> None:
        self.remaining -= size
        if self.remaining < 0:
            raise WireError("metric_output_budget")

    def key(self, key: object, depth: int) -> str:
        if type(key) is not str:
            raise WireError("invalid_wire")
        return self.visit(key, depth + 1)


def wire_data(value: object, *, limit: int = MAX_TREE_BYTES) -> Any:
    return _Tree(limit).visit(value)


def encode_json(value: object, *, limit: int = MAX_TREE_BYTES) -> bytes:
    data = wire_data(value, limit=limit)
    encoded = utf8(
        json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    )
    if len(encoded) > limit:
        raise WireError("metric_output_budget")
    return encoded


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise WireError("invalid_wire")
    return result


def _invalid_constant(_name: str) -> None:
    raise WireError("invalid_wire")


def _integer(value: str) -> int:
    if len(value) > 21:
        raise WireError("invalid_wire")
    return int(value)


def decode_json(encoded: bytes | str, *, limit: int = MAX_TREE_BYTES) -> Any:
    if len(encoded) > limit:
        raise WireError("metric_output_budget")
    data = utf8(encoded) if isinstance(encoded, str) else encoded
    if len(data) > limit:
        raise WireError("metric_output_budget")
    try:
        parsed = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_object,
            parse_constant=_invalid_constant,
            parse_int=_integer,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise WireError("invalid_wire") from None
    return wire_data(parsed, limit=limit)


def canonical_digest(domain: Domain, content: object) -> str:
    return hashlib.sha256(encode_json((domain, 1, content))).hexdigest()


def window_key(start_us: int, stop_us: int, timezone: str) -> str:
    return canonical_digest("window", (start_us, stop_us, timezone))


def sorted_unique(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted(set(values), key=utf8))


@dataclass(frozen=True, slots=True)
class Evidence(WireValue):
    ids: tuple[str, ...]
    count: int
    digest: str
    complete: bool


def evidence_for(ids: Iterable[str]) -> Evidence:
    unique = set()
    remaining = MAX_TREE_BYTES
    for key in ids:
        if type(key) is not str or len(key) > 255 or not _ARCHIVE_ID.fullmatch(key):
            raise WireError("invalid_wire")
        remaining -= len(key) + 3
        if remaining < 0:
            raise WireError("metric_output_budget")
        unique.add(key)
    ordered = sorted_unique(unique)
    return Evidence(
        ordered[:MAX_EVIDENCE_IDS],
        len(ordered),
        canonical_digest("set", ordered),
        len(ordered) <= MAX_EVIDENCE_IDS,
    )


def check_evidence(value: Evidence) -> None:
    sample = evidence_for(value.ids)
    if (
        value.ids != sample.ids
        or not HEX64.fullmatch(value.digest)
        or len(value.ids) != min(MAX_EVIDENCE_IDS, value.count)
        or value.complete != (value.count <= MAX_EVIDENCE_IDS)
        or (value.complete and value != sample)
    ):
        raise WireError("invalid_wire")


def _union(args: tuple, value: Any, variables: dict) -> Any:
    for option in args:
        try:
            return read_schema(option, value, variables)
        except WireError:
            continue
    raise WireError("invalid_wire")


@cache
def _schema_fields(schema: type[WireValue]) -> dict[str, Any]:
    hints = get_type_hints(schema)
    return {field.name: hints[field.name] for field in fields(schema)}


def _dto(schema: type[WireValue], value: Any, variables: dict) -> Any:
    hints = _schema_fields(schema)
    if schema._wire_optional_nulls and type(value) is dict and value.keys() != hints.keys():
        value = dict.fromkeys(schema._wire_optional_nulls) | value
    if type(value) is not dict or value.keys() != hints.keys():
        raise WireError("invalid_wire")
    return schema(
        **{name: read_schema(hint, value[name], variables) for name, hint in hints.items()}
    )


def read_schema(schema: Any, value: Any, variables: dict | None = None) -> Any:
    """Decode built-in containers, exact primitives and WireValue dataclasses."""
    variables = variables or {}
    schema = variables.get(schema, schema)
    origin, args = get_origin(schema), get_args(schema)
    if origin is Literal and any(type(value) is type(arg) and value == arg for arg in args):
        return value
    if origin in (UnionType, Union):
        return _union(args, value, variables)
    if origin is tuple and type(value) is list:
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(read_schema(args[0], item, variables) for item in value)
        if len(value) == len(args):
            return tuple(
                read_schema(arg, item, variables) for arg, item in zip(args, value, strict=True)
            )
    if origin is Mapping and type(value) is dict:
        return MappingProxyType(
            {
                read_schema(args[0], key, variables): read_schema(args[1], item, variables)
                for key, item in value.items()
            }
        )
    if isinstance(origin, type):
        generic = cast(type, origin)
        if issubclass(generic, WireValue):
            bindings = dict(zip(generic.__type_params__, args, strict=True))
            return _dto(generic, value, variables | bindings)
    if isinstance(schema, type) and issubclass(schema, WireValue):
        return _dto(schema, value, variables)
    if schema is float:
        return binary64(value)
    if type(value) is schema:
        return value
    raise WireError("invalid_wire")
