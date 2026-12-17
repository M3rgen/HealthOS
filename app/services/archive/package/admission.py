"""Semantic admission and pinned reads of a verified archive package."""

import errno
import hashlib
import re
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from shutil import disk_usage
from types import MappingProxyType
from typing import Any, BinaryIO
from zipfile import BadZipFile

from sqlalchemy import Numeric, String, Table
from sqlalchemy.dialects.postgresql import dialect

from app.core.provider_scope import VERSION
from app.db.base import Base
from scripts import verify_package as wire

from .catalog import row_class
from .encode import ColumnSchema, JsonText, TableSchema, table_schema
from .receipts import RECEIPT_TABLES, ReceiptImage, validate_receipt

_GARMIN = "garmin_api_responses"
_DELIVERY = "plugin_webhook_deliveries"
_RECEIPTS = "package_imports"
_GARMIN_CHILDREN = frozenset({"garmin_raw_records", "garmin_record_observations"})
_GARMIN_FIELDS = frozenset({"id", "fetched_at", "status_code", "body_size", "body_sha256"})
# G decodes a count with json.loads, so the lexical integer -0 is the count zero.
_COUNT = re.compile(rb"-?0|[1-9][0-9]*")
# Destination integer widths; the v1 wire integer is signed 64-bit.
_INTEGER_BITS = MappingProxyType({"SMALLINT": 16, "INTEGER": 32, "BIGINT": 64})
_FIELD_BYTES = (1 << 30) - 1 - 4
_ROW_BYTES = (1 << 30) - 1 - (1 << 22)
_VARIABLE_TYPES = {"bytes": "BYTEA", "json": "JSON", "jsonb": "JSONB", "text": "TEXT"}
_FIXED_TYPES = {
    "boolean": ("BOOLEAN",),
    "date": ("DATE",),
    "float": ("DOUBLE PRECISION",),
    "integer": tuple(_INTEGER_BITS),
    "timestamp": ("TIMESTAMP WITH TIME ZONE",),
    "uuid": ("UUID",),
}
_JSONB_BYTES = (1 << 28) - 1
_JSONB_ARRAY_ELEMS = 1 << 24
_JSONB_OBJECT_PAIRS = 1 << 23
# PostgreSQL text holds no U+0000 and no unpaired surrogate. E decodes paired escapes.
_UNSTORABLE_TEXT = re.compile("[\x00\ud800-\udfff]")
# PostgreSQL numeric, used for every jsonb number: decimal digits before the point, the
# display scale, and the exponent magnitude its parser accepts (PG_INT32_MAX / 2).
_NUMERIC_WEIGHT = 131072
_NUMERIC_SCALE = 16383
_EXPONENT_DIGITS = len(str((2**31 - 1) // 2))
_NUMBER = re.compile(rb"-?([0-9]+)(?:\.([0-9]+))?(?:[eE]([+-]?)([0-9]+))?")
# H1's bound on JSON nesting. PostgreSQL 17.10 parsed 16,370 jsonb and 16,372 json levels
# with the default 2 MB stack; the limit depends on the build and max_stack_depth.
JSON_NESTING = 4096
# The form PostgreSQL 17 prints for a stored jsonb value, so a retained value reads back as its
# own wire bytes: escapes only where escape_json writes them (two-character forms and lowercase
# \u00xx for other control characters), numbers as numeric output (no exponent, no negative
# zero), object keys strictly increasing by byte length, then bytes, without duplicates.
_STORED_ESCAPES = frozenset((b'"', b"\\", b"b", b"f", b"n", b"r", b"t"))
_SHORT_CONTROLS = frozenset((0x08, 0x09, 0x0A, 0x0C, 0x0D))
_STORED_NUMBER = re.compile(rb"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")
# A key longer than this keeps only its prefix for ordering; equal prefixes of equally long
# keys cannot be ordered and are refused rather than held in memory.
KEY_PREFIX = 4096
OMISSION_REASONS = MappingProxyType(
    {_GARMIN: "garmin_token_metadata_only", _DELIVERY: "webhook_delivery_key_omitted"}
)
_MESSAGES = {
    "input_closed": "Verified package is closed / Doğrulanmış paket kapalı",
    "input_changed": "Input changed during copying / Girdi kopyalanırken değişti",
    "receipt": "Invalid import receipt / Geçersiz içe aktarma makbuzu",
    "replay_unsupported": "Replay proof is unavailable / Yeniden oluşturma kanıtı kullanılamıyor",
    "garmin_mask": "Invalid Garmin exchange mask / Geçersiz Garmin alışverişi maskesi",
    "retained_parent_missing": (
        "Retained row requires an omitted parent / Korunan satır, atlanan bir üst kayda bağlı"
    ),
    "unrepresentable": (
        "Retained row cannot be stored at its source revision / "
        "Korunan satır kaynak sürümünde saklanamıyor"
    ),
    "jsonb_key_limit": (
        "JSONB keys of equal length over 4,096 bytes cannot be ordered by this import / "
        "Bu içe aktarma 4.096 baytı aşan eşit uzunluktaki JSONB anahtarlarını sıralayamaz"
    ),
    "owner_limit": (
        "The package names more than 4,096 plugin owners / "
        "Paket 4.096'dan fazla eklenti sahibi adlandırıyor"
    ),
    "jsonb_form": (
        "Retained JSONB value would not read back as written / "
        "Korunan JSONB değeri yazıldığı gibi geri okunamaz"
    ),
}


class PreflightError(ValueError):
    """Fixed diagnostic with no input values or paths."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(_MESSAGES.get(code) or wire.MESSAGES[code])


@dataclass(frozen=True, slots=True)
class RevisionAdapter:
    head: str
    tables: Mapping[str, TableSchema]
    destinations: Mapping[str, Table]


@dataclass(frozen=True, slots=True)
class ComparisonScope:
    derived: bool
    omit_location: bool
    version: str
    context: Mapping
    providers: Mapping
    precedence: Mapping
    exclusions: tuple
    not_held_at_source: tuple[str, ...]
    residual_location: Mapping | None


@dataclass(frozen=True, slots=True)
class TableAccounting:
    packaged: int
    retained: int
    skipped: int
    retained_digest: str
    skipped_digest: str
    reason: str | None


@dataclass(frozen=True, slots=True)
class Admission:
    adapter: RevisionAdapter
    comparison: ComparisonScope
    accounting: Mapping[str, TableAccounting]
    historical_receipts: int
    # E's verified table records: member names, column order and wire types.
    tables: Mapping[str, wire.Table] = MappingProxyType({})
    owners: tuple[str, ...] = ()


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _adapter(head: str, tables: Mapping[str, wire.Table], *, derived: bool) -> RevisionAdapter:
    # Metadata supplies the local identifiers and load types. The verifier's pinned
    # per-head projection hashes independently check their order and wire definitions.
    supported = RECEIPT_TABLES.get(head)
    if supported is None or not tables.keys() <= supported:
        raise PreflightError("schema")
    destinations = {name: Base.metadata.tables[name] for name in sorted(supported)}
    pg = dialect()
    layouts = {
        name: table_schema(table, row_class(name, include_derived=derived), pg)
        for name, table in destinations.items()
    }
    for name, table in tables.items():
        local = wire.metadata(wire.compact(_schema_image(layouts[name])))
        if (
            local["columns"] != list(table.columns.values())
            or local["foreign_keys"] != table.foreign
        ):
            raise PreflightError("schema")
    return RevisionAdapter(head, MappingProxyType(layouts), MappingProxyType(destinations))


def _schema_image(layout: TableSchema):
    return {
        "columns": [asdict(column) for column in layout.columns],
        "foreign_keys": [asdict(key) for key in layout.foreign_keys],
    }


@dataclass(frozen=True, slots=True)
class _Text:
    limit: int | None
    padded: bool


@dataclass(frozen=True, slots=True)
class _Bounds:
    """Destination storage rules that a table's projected wire types do not express."""

    required: frozenset[str]
    integers: Mapping[str, int]
    texts: Mapping[str, _Text]
    documents: Mapping[str, bool]
    finite: frozenset[str]
    floats: frozenset[str]
    row_base: int


def _column_charge(column: ColumnSchema, compiled: str) -> int:
    # Each charge includes up to seven leading alignment bytes.
    if compiled == _VARIABLE_TYPES.get(column.type) or (
        column.type == "text" and re.fullmatch(r"(?:VARCHAR|CHAR)\([1-9][0-9]*\)", compiled)
    ):
        return 25
    if compiled in _FIXED_TYPES.get(column.type, ()):
        return 23
    if column.type == "decimal":
        precision, scale = column.precision, column.scale
        if precision is None and scale is None and compiled == "NUMERIC":
            # Eight header bytes and up to 36,864 two-byte base-10000 digits.
            return 73_743
        if (
            precision is not None
            and precision > 0
            and compiled == f"NUMERIC({precision}, {scale})"
            and 8 + 2 * ((precision + 6) // 4) <= 32
        ):
            return 39
    raise PreflightError("schema")


def _bounds(destination: Table, layout: TableSchema) -> _Bounds:
    # Computed once per table from the local model's PostgreSQL types, never the package.
    pg = dialect()
    required, finite, floats = set(), set(), set()
    integers, texts, documents = {}, {}, {}
    projected = {column.name for column in layout.columns}
    expected = set(destination.c.keys())
    if destination.name == _DELIVERY:
        expected.discard("delivery_id")
    if len(layout.columns) > 32 or len(layout.columns) != len(projected) or projected != expected:
        raise PreflightError("schema")
    row_base = 248  # Heap wrapper and aligned header, including the largest null bitmap.
    for column in layout.columns:
        target = destination.c[column.name]
        if column.nullable and not target.nullable:
            required.add(column.name)
        kind, compiled = target.type.dialect_impl(pg), target.type.compile(dialect=pg)
        row_base += _column_charge(column, compiled)
        if column.type == "integer":
            bits = _INTEGER_BITS[compiled]
            if bits < 64:
                integers[column.name] = 1 << (bits - 1)
        elif column.type == "text":
            limit = kind.length if isinstance(kind, String) else None
            texts[column.name] = _Text(limit, compiled.startswith("CHAR("))
        elif column.type in wire.JSON_TYPES:
            documents[column.name] = compiled == "JSONB"
        elif column.type == "decimal" and isinstance(kind, Numeric) and kind.precision:
            finite.add(column.name)
        elif column.type == "float":
            floats.add(column.name)
    return _Bounds(
        frozenset(required),
        MappingProxyType(integers),
        MappingProxyType(texts),
        MappingProxyType(documents),
        frozenset(finite),
        frozenset(floats),
        row_base,
    )


def _null(row: wire.TableRow, name: str) -> bool:
    start = row.spans[name].start
    return row.row.data(wire.Span(start, start + 1), 1) == b"n"


def _numeric_payload_bound(token: bytes) -> int | None:
    # PostgreSQL's numeric input: the exponent shifts the leading digit and the scale.
    match = _NUMBER.fullmatch(token)
    if match is None:
        return None
    whole, fraction, sign, power = match[1], match[2] or b"", match[3], match[4] or b"0"
    power = power.lstrip(b"0") or b"0"
    if len(power) > _EXPONENT_DIGITS or int(power) > (2**31 - 1) // 2:
        return None
    exponent = -int(power) if sign == b"-" else int(power)
    digits = whole + fraction
    significant = digits.lstrip(b"0")
    leading = len(whole) - 1 - (len(digits) - len(significant)) + exponent
    if max(0, len(fraction) - exponent) > _NUMERIC_SCALE or (
        significant and leading >= _NUMERIC_WEIGHT
    ):
        return None
    # Allow for any alignment of the first significant digit within a base-10000 group.
    groups = (len(significant.rstrip(b"0")) + 6) // 4 if significant else 0
    return 3 + 8 + 2 * groups


class _Depth:
    """Count E's open containers while delegating its disk-backed stack."""

    def __init__(self, stack: Any, scan: "_Scan"):
        self._stack = stack
        self._scan = scan

    def __bool__(self) -> bool:
        return bool(self._stack)

    def push(self, *frame: Any) -> None:
        # E pushes one frame per open nonempty container. Counting one more level covers
        # an empty innermost container, so the bound is exact or conservative by one.
        if self._scan.depth + 2 > JSON_NESTING:
            raise PreflightError("unrepresentable")
        self._scan.depth += 1
        if self._scan.jsonb:
            self._scan.child_counts.append(0)
            self._scan.keys.append(None)
        self._stack.push(*frame)

    def pop(self) -> Any:
        self._scan.depth -= 1
        if self._scan.jsonb:
            self._scan.child_counts.pop()
            self._scan.keys.pop()
        return self._stack.pop()


class _RowBudget:
    def __init__(self) -> None:
        self.total = 0

    def add(self, delta: int) -> None:
        self.total += delta
        if self.total > _ROW_BYTES:
            raise PreflightError("unrepresentable")


class _Scan(wire.JsonRow):
    """E's bounded tokenizer over one column, applying the destination's storage rules."""

    def __init__(
        self,
        row: wire.JsonRow,
        *,
        converted: bool,
        jsonb: bool = False,
        budget: _RowBudget | None = None,
    ):
        super().__init__(row.file, row.size, row.directory)
        self.converted = converted
        self.jsonb = jsonb
        self.budget = budget
        self.encoded_bytes = 0
        self.child_counts: list[int] = []
        # Per open container: the previous key's (byte length, prefix) in an object.
        self.keys: list[tuple[int, bytes] | None] = []
        self._key: bytearray | None = None
        self._key_bytes = 0
        self.fits = True
        self.depth = 0
        self.characters = 0

    def string_parts(self):
        decoded_bytes = 0
        for part in super().string_parts():
            if self.converted and _UNSTORABLE_TEXT.search(part):
                if self.jsonb:
                    raise PreflightError("unrepresentable")
                self.fits = False
            if self.jsonb:
                encoded = part.encode("utf-8")
                size = len(encoded)
                if self._key is not None:
                    self._key_bytes += size
                    self._key += encoded[: max(0, KEY_PREFIX - len(self._key))]
                decoded_bytes += size
                if decoded_bytes > _JSONB_BYTES:
                    raise PreflightError("unrepresentable")
                self._charge_jsonb(size)
            self.characters += len(part)
            yield part

    def _primitive(self) -> bytes:
        token = super()._primitive()
        if self.jsonb and token[:1] not in b"ntf":
            payload = _numeric_payload_bound(token)
            if payload is None:
                raise PreflightError("unrepresentable")
            if not _STORED_NUMBER.fullmatch(token) or (
                token.startswith(b"-") and not token.strip(b"-0.")
            ):
                raise PreflightError("jsonb_form")
            self._charge_jsonb(payload)
        return token

    def _escape(self) -> str:
        start = self.pos
        character = super()._escape()
        # An unstorable character is refused as unrepresentable by string_parts.
        if self.jsonb and not _UNSTORABLE_TEXT.search(character):
            escape = self.data(wire.Span(start, self.pos), 12)
            if escape not in _STORED_ESCAPES and not (
                len(escape) == 5
                and escape[3:] == escape[3:].lower()
                and ord(character) < 0x20
                and ord(character) not in _SHORT_CONTROLS
            ):
                raise PreflightError("jsonb_form")
        return character

    def _ordered_key(self) -> None:
        key = (self._key_bytes, bytes(self._key or b""))
        previous = self.keys[-1]
        self.keys[-1] = key
        if previous is None:
            return
        if previous[0] == key[0] and previous[1] == key[1] and key[0] > KEY_PREFIX:
            raise PreflightError("jsonb_key_limit")
        if previous >= key:
            raise PreflightError("jsonb_form")

    def _charge_jsonb(self, size: int) -> None:
        self.encoded_bytes += size
        if self.encoded_bytes > _JSONB_BYTES:
            raise PreflightError("unrepresentable")
        if self.budget is not None:
            self.budget.add(size)

    def _charge_value_header(self, *, root: bool = False) -> None:
        if self.peek() in (b"{", b"["):
            self._charge_jsonb(4 if root else 7)
        elif root:
            self._charge_jsonb(8)

    def _before_child(self, end: bytes) -> None:
        if self.jsonb:
            object_ = end == b"}"
            self.child_counts[-1] += 1
            limit = _JSONB_OBJECT_PAIRS if object_ else _JSONB_ARRAY_ELEMS
            if self.child_counts[-1] > limit:
                raise PreflightError("unrepresentable")
            self._charge_jsonb(8 if object_ else 4)
            if object_:
                self._key, self._key_bytes = bytearray(), 0
        super()._before_child(end)
        if self.jsonb:
            if self._key is not None:
                self._ordered_key()
                self._key = None
            self._charge_value_header()

    def _container(self, stack: Any) -> None:
        super()._container(_Depth(stack, self))


def _text_fits(
    row: wire.TableRow, name: str, text: _Text, *, budget: _RowBudget | None = None
) -> bool:
    span = row.spans[name]
    # One character takes at most twelve bytes, as an escaped surrogate pair.
    if text.limit is not None and span.size > 12 * text.limit + 2:
        return False
    scan = _Scan(row.row, converted=True)
    scan.pos = span.start
    decoded_bytes = 0
    for part in scan.string_parts():
        if not scan.fits or (text.limit is not None and scan.characters > text.limit):
            return False
        size = len(part.encode("utf-8"))
        decoded_bytes += size
        if decoded_bytes > _FIELD_BYTES:
            return False
        if budget is not None:
            budget.add(size)
    # PostgreSQL pads a shorter character(n) value, so it would store a different string.
    return not text.padded or scan.characters == text.limit


def _document_fits(
    row: wire.TableRow, name: str, binary: bool, *, budget: _RowBudget | None = None
) -> bool:
    # json keeps the lexical text after a syntax check; jsonb converts every string to
    # text and every number to numeric. Both parsers have a stack-depth limit.
    span = row.spans[name]
    if span.size > _FIELD_BYTES:
        return False
    if not binary and budget is not None:
        budget.add(span.size)
    scan = _Scan(row.row, converted=binary, jsonb=binary, budget=budget)
    scan.pos = span.start
    if binary:
        scan._charge_value_header(root=True)
    scan.value()
    return scan.fits


def _float_fits(row: wire.TableRow, name: str) -> bool:
    # PostgreSQL's float8 input refuses a nonzero spelling that underflows to zero.
    token = row.row.data(row.spans[name], wire.TOKEN_LIMIT)
    if token.startswith(b'"') or float(token) != 0.0:
        return True
    mantissa = re.split(rb"[eE]", token, maxsplit=1)[0]
    return re.search(rb"[1-9]", mantissa) is None


def _values_fit(row: wire.TableRow, bounds: _Bounds) -> bool:
    budget = _RowBudget()
    budget.add(bounds.row_base)
    for body in row.bodies.values():
        if body.size > _FIELD_BYTES:
            return False
        budget.add(body.size)
    for name, text in bounds.texts.items():
        if not _null(row, name) and not _text_fits(row, name, text, budget=budget):
            return False
    for name, binary in bounds.documents.items():
        if name not in row.sql_null and not _document_fits(row, name, binary, budget=budget):
            return False
    for name in bounds.finite:
        # A finite-precision numeric stores NaN but not the infinities.
        if row.get(name) in ("Infinity", "-Infinity"):
            return False
    return all(_null(row, name) or _float_fits(row, name) for name in bounds.floats)


def _representable(row: wire.TableRow, bounds: _Bounds) -> bool:
    for name in bounds.required:
        # A JSON null without the SQL-null marker is a stored JSON value.
        json = row.table.columns[name]["type"] in wire.JSON_TYPES
        if name in row.sql_null or (not json and _null(row, name)):
            return False
    for name, limit in bounds.integers.items():
        value = row.get(name)
        if value is not None and not -limit <= value < limit:
            return False
    return _values_fit(row, bounds)


def _comparison(manifest: dict[str, Any], verified: wire.VerificationResult) -> ComparisonScope:
    # Stage II has no reviewed exact reconstruction for any declared replay limitation.
    context = manifest["read_context"]
    if (
        verified.comparison_version != "healthos-derived/2"
        or context["scope_version"] != VERSION
        or context.get("unrepresentable_days")
        or manifest.get("replay_limitations")
    ):
        raise PreflightError("replay_unsupported")
    return ComparisonScope(
        verified.derived,
        verified.omit_gps_files_and_tracks,
        verified.comparison_version,
        _freeze(context),
        _freeze(manifest["provider_scope"]),
        _freeze(manifest["source_precedence"]),
        _freeze(manifest["excluded"]),
        tuple(manifest["not_held_at_source"]),
        _freeze(manifest["residual_location"]),
    )


def _receipt_json(row: wire.TableRow, name: str, maximum: int) -> bytes:
    span = row.spans[name]
    if span.size > maximum:
        raise PreflightError("receipt")
    return row.row.data(span, maximum)


def _receipt_counts(row: wire.TableRow) -> JsonText:
    # The longest valid escape of any character in a registered ASCII table name
    # takes six bytes. Each count has at most nineteen digits.
    span = row.spans["table_counts"]
    row.row.pos = span.start
    if row.row.peek() != b"{":
        raise PreflightError("receipt")
    names = set().union(*RECEIPT_TABLES.values())
    limit = 2 + sum(6 * len(name) + 23 for name in names)
    data = _receipt_json(row, "table_counts", limit)
    # Check individual tokens before handing bounded lexical JSON to G. G detects
    # duplicate keys and applies the historical source head's exact key domain.
    for key, value in row.row.items(object_=True):
        name = row.row.scalar(key, 6 * max(map(len, names)) + 2)
        token = row.row.data(value, len(str(2**63 - 1)))
        if not isinstance(name, str) or name not in names or not _COUNT.fullmatch(token):
            raise PreflightError("receipt")
    return JsonText(data)


def _check_receipt(image: ReceiptImage) -> None:
    try:
        validate_receipt(image, RECEIPT_TABLES)
    except ValueError:
        raise PreflightError("receipt") from None
    if image.id == 2**63 - 1:
        raise PreflightError("receipt")


def _historical(row: wire.TableRow) -> None:
    try:
        heads = wire.metadata(_receipt_json(row, "source_alembic_heads", 6 * 32 + 4))
        if not isinstance(heads, list) or len(heads) != 1:
            raise PreflightError("receipt")
        _check_receipt(
            ReceiptImage(
                row.get("id"),
                datetime.fromisoformat(row.get("imported_at")),
                row.get("manifest_sha256"),
                row.get("format_version"),
                row.row.scalar(row.spans["source_app_version"], 6 * 128 + 2),
                tuple(heads),
                _receipt_counts(row),
                row.row.scalar(row.spans["result"], 6 * len("passed") + 2),
            )
        )
    except wire.VerificationError:
        raise PreflightError("receipt") from None


def _prospective(manifest: dict[str, Any], pin: str, tables: Mapping[str, wire.Table]) -> None:
    app = manifest["application"]
    _check_receipt(
        ReceiptImage(
            1,
            datetime.fromisoformat(manifest["created_at"]),
            pin,
            manifest["format_version"],
            app["version"],
            tuple(app["alembic_heads"]),
            JsonText(wire.compact({name: table.count for name, table in tables.items()})),
            "passed",
        )
    )


def _body_metadata(row: wire.TableRow) -> None:
    for name, span in row.spans.items():
        if (
            row.table.columns[name]["type"] == "bytes"
            and row.row.data(wire.Span(span.start, span.start + 1), 1) != b"n"
        ):
            # E has already verified the physical extents and their aggregate digest.
            _, size, digest = wire._body_parts(row.row.scalar(span, wire.METADATA_BYTES))
            row.bodies[name] = wire.Body(0, size, digest)


def omitted(row: wire.TableRow) -> bool:
    """Classify one verified wire row: True for a counted omission. Fills body metadata.

    H1's prepass and H2's reread of the pinned stream share this exact predicate.
    """
    _body_metadata(row)
    name = row.table.name
    if name == _DELIVERY:
        return True
    if name != _GARMIN or row.get("kind") is not None:
        return False
    if (
        row.sql_null != {"headers"}
        or row.bodies
        or any(row.get(field) is not None for field in row.spans.keys() - _GARMIN_FIELDS)
        or not 1 <= row.get("id") < 2**63
        or not wire._timestamp(row.get("fetched_at"))
        or not isinstance(row.get("status_code"), int)
        or not 100 <= row.get("status_code") <= 599
        or not 0 <= row.get("body_size") < 2**31
        or not wire.digest_text(row.get("body_sha256"))
    ):
        raise PreflightError("garmin_mask")
    return True


def _row_checks(row: wire.TableRow, index: Any) -> bool:
    if row.table.name == _RECEIPTS:
        _historical(row)
    skipped = omitted(row)
    name = row.table.name
    if skipped and name == _GARMIN:
        wire._key(index, _GARMIN, [row.get("id")], unique=True)
    elif name in _GARMIN_CHILDREN and (response := row.get("response_id")) is not None:
        wire._ref(index, _GARMIN, [response])
    return skipped


def _classify(
    archive: wire.Archive, table: wire.Table, directory: Path, index: Any, bounds: _Bounds
) -> TableAccounting:
    counts, digests = [0, 0], [0, 0]
    for name in table.members:
        if name.endswith(".bin"):
            continue
        for line, size in wire._lines(archive.blocks(name), directory):
            row = wire.TableRow(wire.JsonRow(line, size, directory), table)
            skipped = int(_row_checks(row, index))
            if not skipped and not _representable(row, bounds):
                raise PreflightError("unrepresentable")
            counts[skipped] += 1
            digests[skipped] = (digests[skipped] + row.logical_digest()) % wire.MODULUS
    if sum(counts) != table.count or f"{sum(digests) % wire.MODULUS:064x}" != table.digest:
        raise PreflightError("table_digest")
    return TableAccounting(
        table.count,
        counts[0],
        counts[1],
        f"{digests[0]:064x}",
        f"{digests[1]:064x}",
        OMISSION_REASONS.get(table.name),
    )


def _prepass(
    archive: wire.Archive,
    tables: Mapping[str, wire.Table],
    directory: Path,
    adapter: RevisionAdapter,
) -> Mapping[str, TableAccounting]:
    # Only the mask-specific delta to E's already-verified graph needs another index.
    # Both sides are collected independently of part and table order.
    with closing(wire._index(directory, disk_usage(directory).free)) as index:
        accounting = {
            name: _classify(
                archive,
                table,
                directory,
                index,
                _bounds(adapter.destinations[name], adapter.tables[name]),
            )
            for name, table in tables.items()
        }
        overlap = index.execute(
            "SELECT EXISTS (SELECT 1 FROM refs JOIN keys USING (kind, key))"
        ).fetchone()
        if overlap[0]:
            raise PreflightError("retained_parent_missing")
    return MappingProxyType(accounting)


# More distinct owner IDs than this are refused rather than held in memory.
OWNER_LIMIT = 4096


def _check_owner_widths(
    archive: wire.Archive, members: Sequence[str], directory: Path
) -> tuple[str, ...]:
    # E checked the bindings. The original owner ID must also fit the inert parent.
    kind = Base.metadata.tables["installed_plugins"].c.id.type
    if not isinstance(kind, String) or kind.length is None:
        raise PreflightError("schema")
    width = kind.length
    owners: set[str] = set()
    for name in members:
        for line, size in wire._lines(archive.blocks(name), directory):
            row = wire.JsonRow(line, size, directory)
            span = row.columns()["plugin_id"]
            if span.size > 6 * width + 2 or len(owner := row.scalar(span)) > width:
                raise PreflightError("row")
            owners.add(owner)
            if len(owners) > OWNER_LIMIT:
                raise PreflightError("owner_limit")
    return tuple(sorted(owners))


_MEMBER_READ_ERRORS = (wire.VerificationError, OSError, zlib.error, BadZipFile, EOFError)


def _member_error(error: Exception) -> str:
    if isinstance(error, wire.VerificationError):
        return error.code
    if isinstance(error, OSError):
        return "space" if error.errno == errno.ENOSPC else "io"
    if isinstance(error, EOFError):
        return "member"
    return "zip"


class _Blocks(Iterator[bytes]):
    """A read-only view of member blocks. The owner keeps and drains the generator."""

    __slots__ = ("_failure", "_invalidate", "_source", "read_error")

    def __init__(self, source: Iterator[bytes], invalidate: Callable[[], None]):
        self._source = source
        self._invalidate = invalidate
        self._failure: str | None = None
        self.read_error: Exception | None = None

    def __next__(self) -> bytes:
        if self._failure is not None:
            raise StopIteration
        try:
            return next(self._source)
        except _MEMBER_READ_ERRORS as error:
            # Recorded for the owner even if the consumer catches it.
            self._failure = _member_error(error)
            self.read_error = error
            self._invalidate()
            raise

    @property
    def failure(self) -> str | None:
        return self._failure


class VerifiedPackage:
    """A read-only descriptor and its admission evidence, valid only in the owning context."""

    def __init__(
        self,
        file: BinaryIO,
        archive: wire.Archive,
        verified: wire.VerificationResult,
        admission: Admission,
        scratch: Path | None = None,
    ):
        self._scratch = scratch
        self._file = file
        self._archive = archive
        self._verified = verified
        self._admission = admission
        self._reading = False
        self._read_failed = False

    @property
    def scratch(self) -> Path | None:
        """The run's private directory (H1's), for files a reader must spill; None if unset."""
        return self._scratch

    @property
    def manifest_sha256(self) -> str:
        return self._verified.manifest_sha256

    @property
    def external_pin_matched(self) -> bool:
        return self._verified.manifest_digest_matched

    @property
    def format_version(self) -> int:
        return 1

    @property
    def adapter(self) -> RevisionAdapter:
        return self._admission.adapter

    @property
    def comparison(self) -> ComparisonScope:
        return self._admission.comparison

    @property
    def accounting(self) -> Mapping[str, TableAccounting]:
        return self._admission.accounting

    @property
    def historical_receipts(self) -> int:
        return self._admission.historical_receipts

    @property
    def tables(self) -> Mapping[str, wire.Table]:
        return self._admission.tables

    @property
    def owners(self) -> tuple[str, ...]:
        """Distinct verified plugin owner IDs, including owners referenced only by a trace."""
        return self._admission.owners

    @property
    def read_failed(self) -> bool:
        return self._read_failed

    @property
    def closed(self) -> bool:
        """True once the owning context closed the pinned descriptor, or a read failed."""
        return self._read_failed or self._file.closed

    def _invalidate_read(self) -> None:
        self._read_failed = True
        # A close error must not replace the active read error.
        with suppress(OSError):
            self._file.close()

    def body(self, segment: str, offset: int, size: int, sha256: str) -> Iterator[bytes]:
        """Read one body extent of a stored segment by position and check its SHA-256.

        The segment is part of the private immutable copy. A digest or extent mismatch
        latches the handle closed, like a failed member read.
        """
        if self._read_failed or self._file.closed:
            raise PreflightError("input_closed")
        entry = self._archive.entries.get(segment)
        if (
            entry is None
            or not segment.endswith(".bin")
            or entry.method != 0
            or not 0 <= offset <= offset + size <= entry.size
        ):
            self._invalidate_read()
            raise PreflightError("body")
        digest = hashlib.sha256()
        position, remaining = entry.offset + offset, size
        while remaining:
            try:
                self._file.seek(position)
                block = self._file.read(min(remaining, wire.BLOCK))
            except OSError as error:
                self._invalidate_read()
                raise PreflightError(_member_error(error)) from None
            if not block:
                self._invalidate_read()
                raise PreflightError("body")
            digest.update(block)
            position += len(block)
            remaining -= len(block)
            yield block
        if digest.hexdigest() != sha256:
            self._invalidate_read()
            raise PreflightError("body")

    def parts(self, name: str) -> tuple[str, ...]:
        """A check member's verified names in order: the base member, then each
        ``.part-NNNN.jsonl`` the writer split it into (E checked their sequence)."""
        return tuple(wire._auxiliary_names(self._archive.digests.keys(), name))

    @contextmanager
    def member(self, name: str) -> Iterator[Iterator[bytes]]:
        """Validate the original manifest pin and verify the whole member on consumption."""
        if self._read_failed or self._file.closed or self._reading:
            raise PreflightError("input_closed")
        if name not in self._archive.entries:
            raise KeyError("Unknown package member")
        self._reading = True
        try:
            try:
                wire._manifest(self._archive, self.manifest_sha256)
            except _MEMBER_READ_ERRORS as error:
                self._invalidate_read()
                raise PreflightError(_member_error(error)) from None
            with closing(self._archive.blocks(name)) as blocks:
                # The consumer cannot close the generator, so a successful exit always
                # reaches exhaustion and the verifier's length, CRC and SHA-256 checks.
                view = _Blocks(blocks, self._invalidate_read)
                try:
                    yield view
                    if view.failure is None:
                        for _ in view:
                            pass
                except Exception as error:
                    if error is not view.read_error:
                        raise
                finally:
                    view.read_error = None
                if view.failure is not None:
                    raise PreflightError(view.failure) from None
        finally:
            self._reading = False


def admit_input(
    file: BinaryIO, expected: str | None, directory: Path, length: int
) -> VerifiedPackage:
    """Finish E's check before applying the stricter, read-only H1 admission pass."""
    try:
        verified = wire.verify_package(file, expected, scratch_directory=directory)
        file.seek(0)
        archive = wire.Archive(file, length)
        manifest, pin = wire._manifest(archive, verified.manifest_sha256)
        tables, auxiliary = wire._schemas(archive, manifest)
        head = manifest["application"]["alembic_heads"][0]
        adapter = _adapter(head, tables, derived=verified.derived)
        comparison = _comparison(manifest, verified)
        _prospective(manifest, pin, tables)
        owners = _check_owner_widths(archive, auxiliary[wire.OWNER], directory)
        accounting = _prepass(archive, tables, directory, adapter)
    except wire.VerificationError as error:
        raise PreflightError(error.code) from None
    receipt = accounting.get(_RECEIPTS)
    admission = Admission(
        adapter,
        comparison,
        accounting,
        receipt.packaged if receipt else 0,
        MappingProxyType(dict(tables)),
        owners,
    )
    return VerifiedPackage(file, archive, verified, admission, directory)
