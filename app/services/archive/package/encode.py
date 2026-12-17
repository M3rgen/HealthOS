"""Version 1 schema and deterministic row bytes, independent of ZIP layout."""

import codecs
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from math import isfinite
from typing import cast
from uuid import UUID

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Table,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Dialect

from .catalog import TABLE_CATALOG, TableClass, masked_columns, row_columns

READ_BYTES = 8 * 1024**2
_TEXT_BLOCK = 256 * 1024
DIGEST_MODULUS = 1 << 256
_JSON_TYPES = ("json", "jsonb")
_OUTSIDE_STRING = re.compile(rb'"|[ \t\r\n]+')
_INSIDE_STRING = re.compile(rb'["\\]')
_SQL_NULL = "$sql_null"


@dataclass(frozen=True, slots=True)
class Member:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class BodyRef:
    segment: str
    offset: int
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class BodyValue:
    """The logical digest is for the original field, regardless of its segment layout."""

    parts: tuple[BodyRef, ...]
    size: int
    sha256: str

    def wire(self) -> dict:
        if len(self.parts) == 1:
            return {"$body": _ref_fields(self.parts[0])}
        return {
            "$body_parts": [_ref_fields(part) for part in self.parts],
            "size": self.size,
            "sha256": self.sha256,
        }

    def logical(self) -> dict:
        return {"$bytes": {"size": self.size, "sha256": self.sha256}}


def _ref_fields(ref: BodyRef) -> dict:
    return {"segment": ref.segment, "offset": ref.offset, "size": ref.size, "sha256": ref.sha256}


@dataclass(frozen=True, slots=True)
class ByteSource:
    """Length and random-access slices of a field in the same snapshot.

    Supply verified_sha256 only for binary data whose digest has already been checked
    against the stored bytes. Text and JSON slices are UTF-8 bytes, with byte offsets.
    """

    size: int
    read: Callable[[int, int], Awaitable[bytes]]
    verified_sha256: str | None = None

    async def chunks(
        self, start: int = 0, size: int | None = None, *, block_bytes: int = READ_BYTES
    ) -> AsyncIterator[bytes]:
        end = self.size if size is None else start + size
        if block_bytes <= 0 or not 0 <= start <= end <= self.size:
            raise ValueError("Invalid field extent / Geçersiz alan aralığı")
        while start < end:
            length = min(READ_BYTES, block_bytes, end - start)
            chunk = await self.read(start, length)
            if len(chunk) != length:
                raise ValueError("Field length changed / Alan uzunluğu değişti")
            yield chunk
            start += length


@dataclass(frozen=True, slots=True)
class JsonText:
    """Trusted SQL JSON text, before any driver JSON decoding."""

    data: bytes


def decode_json_text(value: object) -> object:
    return json.loads(value.data) if isinstance(value, JsonText) else value


@dataclass(frozen=True, slots=True)
class ColumnSchema:
    name: str
    type: str
    nullable: bool
    pk_position: int | None = None
    scale: int | None = None
    precision: int | None = None


@dataclass(frozen=True, slots=True)
class ForeignKey:
    columns: tuple[str, ...]
    target_table: str
    target_columns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TableSchema:
    name: str
    category: TableClass
    columns: tuple[ColumnSchema, ...]
    foreign_keys: tuple[ForeignKey, ...] = ()


def table_schema(table: Table, category: TableClass, dialect: Dialect) -> TableSchema:
    """Use the declared schema and the actual storage kind of variant JSON columns."""
    registered = table.name in TABLE_CATALOG
    kept = set(row_columns(table.name) if registered else table.columns.keys())
    masked = masked_columns(table.name) if registered else frozenset()
    pk = (
        {column.name: index for index, column in enumerate(table.primary_key, 1)}
        if all(column.name in kept for column in table.primary_key)
        else {}
    )
    columns = []
    for column in table.columns:
        if column.name not in kept:
            continue
        kind = column.type
        wire_type = _column_type(kind, dialect)
        numeric = kind if isinstance(kind, Numeric) and wire_type == "decimal" else None
        nullable = column.nullable
        if nullable is None:
            raise ValueError("Column nullability unknown / Sütunun boş değer kuralı belirsiz")
        columns.append(
            ColumnSchema(
                column.name,
                wire_type,
                nullable or column.name in masked,
                pk.get(column.name),
                numeric.scale if numeric is not None else None,
                numeric.precision if numeric is not None else None,
            )
        )
    keys = sorted(
        (
            ForeignKey(
                tuple(element.parent.name for element in constraint.elements),
                constraint.referred_table.name,
                tuple(element.column.name for element in constraint.elements),
            )
            for constraint in table.foreign_key_constraints
            if all(element.parent.name in kept for element in constraint.elements)
        ),
        key=lambda key: (key.columns, key.target_table, key.target_columns),
    )
    return TableSchema(table.name, category, tuple(columns), tuple(keys))


def _column_type(kind: object, dialect: Dialect) -> str:
    if isinstance(kind, JSON):
        return "jsonb" if isinstance(kind.dialect_impl(dialect), JSONB) else "json"
    if isinstance(kind, DateTime):
        if not kind.timezone:
            raise ValueError("Timestamp lacks a timezone / Zaman damgası saat dilimsiz")
        return "timestamp"
    for sql_type, wire_type in (
        (Date, "date"),
        (Boolean, "boolean"),
        (Integer, "integer"),
        (Float, "float"),
        (Numeric, "decimal"),
        (Uuid, "uuid"),
        (LargeBinary, "bytes"),
        (String, "text"),
    ):
        if isinstance(kind, sql_type):
            return wire_type
    raise ValueError("Unsupported column type / Desteklenmeyen sütun türü")


def compact_json(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
    ).encode()


def utc_timestamp(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("Timestamp lacks an offset / Zaman damgası ofsetsiz")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _special_number(value: Decimal | float) -> str:
    is_nan = value.is_nan() if isinstance(value, Decimal) else value != value
    if is_nan:
        return "NaN"
    return "-Infinity" if value < 0 else "Infinity"


def _decimal_text(value: Decimal, column: ColumnSchema) -> str:
    if not value.is_finite():
        return _special_number(value)
    if column.scale is None:
        raise ValueError("Decimal scale required / Ondalık basamak sayısı gerekli")
    text = format(value, f".{column.scale}f")
    if Decimal(text) != value:
        raise ValueError("Decimal exceeds its scale / Değer ondalık basamak sınırını aşıyor")
    return text


def _scalar(value: object, column: ColumnSchema) -> object:
    match column.type, value:
        case "timestamp", datetime():
            return utc_timestamp(value)
        case "date", date() if not isinstance(value, datetime):
            return value.isoformat()
        case "decimal", Decimal():
            return _decimal_text(value, column)
        case "uuid", UUID():
            return str(value)
        case "float", float():
            return value if isfinite(value) else _special_number(value)
        case "integer", int() if not isinstance(value, bool):
            return value
        case "boolean", bool():
            return value
        case "text", str():
            return value
    raise ValueError("Invalid column value / Geçersiz sütun değeri")


def decode_scalar(column: ColumnSchema, token: object, *, sql_null: bool = False) -> object:
    """Decode by trusted schema. For JSON, pass the lexical JsonText, including literal null."""
    if sql_null and column.type not in _JSON_TYPES:
        raise ValueError("Unexpected SQL NULL marker / Beklenmeyen SQL NULL işareti")
    if sql_null or (token is None and column.type not in _JSON_TYPES):
        if not column.nullable or token is not None:
            raise ValueError("Invalid SQL NULL / Geçersiz SQL NULL")
        return None
    if isinstance(token, JsonText | BodyValue):
        if (column.type in _JSON_TYPES and isinstance(token, JsonText)) or (
            column.type == "bytes" and isinstance(token, BodyValue)
        ):
            return token
    if isinstance(token, str):
        match column.type:
            case "timestamp":
                value = datetime.fromisoformat(token)
                if value.utcoffset() is None:
                    raise ValueError("Timestamp lacks an offset / Zaman damgası ofsetsiz")
                return value.astimezone(UTC)
            case "date":
                return date.fromisoformat(token)
            case "decimal":
                return Decimal(token)
            case "uuid":
                return UUID(token)
            case "float" if token in ("NaN", "Infinity", "-Infinity"):
                return float(token)
    return _scalar(token, column)


class _JsonCompactor:
    """Remove only whitespace between tokens, including across chunk boundaries."""

    quoted = False
    escaped = False

    def feed(self, chunk: bytes) -> bytes:
        output = bytearray()
        start = 0
        pos = int(self.escaped)
        self.escaped = False
        while match := (_INSIDE_STRING if self.quoted else _OUTSIDE_STRING).search(chunk, pos):
            pos = match.end()
            if chunk[match.start()] == 34:  # '"'
                self.quoted = not self.quoted
            elif self.quoted:
                self.escaped = pos == len(chunk)
                pos += 1
            else:
                output.extend(chunk[start : match.start()])
                start = pos
        output.extend(chunk[start:])
        return bytes(output)


async def _json_chunks(value: JsonText | ByteSource) -> AsyncIterator[bytes]:
    compact = _JsonCompactor()
    if isinstance(value, JsonText):
        for start in range(0, len(value.data), _TEXT_BLOCK):
            yield compact.feed(value.data[start : start + _TEXT_BLOCK])
    else:
        async for chunk in value.chunks(block_bytes=_TEXT_BLOCK):
            yield compact.feed(chunk)


async def _text_chunks(value: str | ByteSource) -> AsyncIterator[bytes]:
    yield b'"'
    if isinstance(value, str):
        for start in range(0, len(value), _TEXT_BLOCK):
            yield compact_json(value[start : start + _TEXT_BLOCK])[1:-1]
    else:
        decoder = codecs.getincrementaldecoder("utf-8")()
        async for chunk in value.chunks(block_bytes=_TEXT_BLOCK):
            yield compact_json(decoder.decode(chunk))[1:-1]
        yield compact_json(decoder.decode(b"", final=True))[1:-1]
    yield b'"'


@dataclass(frozen=True, slots=True)
class _WideField:
    chunks: Callable[[], AsyncIterator[bytes]]


@dataclass(frozen=True, slots=True)
class _Field:
    key: bytes
    wire: bytes | _WideField
    logical: bytes | None = None


@dataclass(frozen=True, slots=True)
class EncodedRow:
    fields: tuple[_Field, ...]

    async def chunks(self) -> AsyncIterator[tuple[bytes, bytes | None]]:
        """Yield wire bytes and their logical replacement, if any."""
        yield b"{", None
        for index, field in enumerate(self.fields):
            yield (b"," if index else b"") + field.key + b":", None
            if isinstance(field.wire, _WideField):
                async for chunk in field.wire.chunks():
                    yield chunk, None
            else:
                yield field.wire, field.logical
        yield b"}", None

    async def size_with_lf(self) -> int:
        size = 3 + max(0, len(self.fields) - 1)  # braces, LF and commas
        for field in self.fields:
            size += len(field.key) + 1
            if isinstance(field.wire, _WideField):
                async for chunk in field.wire.chunks():
                    size += len(chunk)
            else:
                size += len(field.wire)
        return size


def _encode_field(column: ColumnSchema, value: object) -> _Field:
    key = compact_json(column.name)
    if value is None and column.nullable:
        return _Field(key, b"null")
    if column.type in _JSON_TYPES and isinstance(value, JsonText | ByteSource):
        if isinstance(value, JsonText) and len(value.data) <= _TEXT_BLOCK:
            return _Field(key, _JsonCompactor().feed(value.data))
        return _Field(key, _WideField(lambda: _json_chunks(value)))
    if column.type == "text" and (
        isinstance(value, ByteSource) or (isinstance(value, str) and len(value) > _TEXT_BLOCK)
    ):
        text = cast("str | ByteSource", value)
        return _Field(key, _WideField(lambda: _text_chunks(text)))
    if column.type == "bytes" and isinstance(value, BodyValue):
        return _Field(key, compact_json(value.wire()), compact_json(value.logical()))
    return _Field(key, compact_json(_scalar(value, column)))


def encode_row(columns: tuple[ColumnSchema, ...], values: Mapping[str, object]) -> EncodedRow:
    """Sort outer SQL-column keys only. LF belongs to the member, never to the row digest."""
    if values.keys() != {column.name for column in columns} or _SQL_NULL in values:
        raise ValueError("Row columns differ from schema / Satır sütunları şemadan farklı")
    fields = {column.name: _encode_field(column, values[column.name]) for column in columns}
    sql_nulls = sorted(
        column.name
        for column in columns
        if column.type in _JSON_TYPES and values[column.name] is None
    )
    if sql_nulls:
        fields[_SQL_NULL] = _Field(compact_json(_SQL_NULL), compact_json(sql_nulls))
    return EncodedRow(tuple(fields[name] for name in sorted(fields)))
