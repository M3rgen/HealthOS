"""Insert-only loading of a verified package into a private candidate database.

The operator coordinator creates the candidate, migrates it to the package's exact source
revision and creates an invocation-owned, NOLOGIN loader role. This module then runs, on one
owner connection to that candidate:

* owner statements: fixed catalogue checks, private staging schema and grants, the exact-history
  producer swap and restore, sequence reseed and the unfiltered readback;
* archive statements, each inside a transaction under ``SET LOCAL ROLE`` to the loader role:
  binary ``COPY ... FROM STDIN`` with an explicit column list into each destination table, and
  fixed ``INSERT ... SELECT`` statements from private staging. There is no UPDATE, DELETE,
  TRUNCATE, upsert, conflict handler, trigger switch or generated substitute key.

Every identifier comes from the local model metadata. Archive values only travel as COPY data.
Errors carry fixed bilingual codes; driver and server messages are never relayed.
"""

import hashlib
import struct
from collections.abc import Callable, Coroutine, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from shutil import disk_usage, rmtree
from tempfile import TemporaryFile, mkdtemp
from types import MappingProxyType
from typing import IO, Any, LiteralString, cast
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.types.numeric import DecimalBinaryDumper
from sqlalchemy import Integer, Sequence, Table, text
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ClauseElement

from app.db.base import Base
from app.models.raw_versions import FUNCTION_BODIES
from scripts import verify_package as wire

from .admission import PreflightError, RevisionAdapter, VerifiedPackage, is_null, omitted
from .catalog import TABLE_CATALOG, TableClass, row_class
from .encode import BodyValue, ByteSource, ColumnSchema, JsonText, encode_row

ROW_LIMIT = 1000
BATCH_BYTES = 4 * 1024**2
FRAME_BYTES = 64 * 1024
LOADED_CLASSES = frozenset(
    {TableClass.RAW, TableClass.PROVENANCE, TableClass.OWNER_INPUT, TableClass.PLUGIN_RESULT}
)
OWNER_TABLE = "installed_plugins"
INERT_REGISTRY = "package-import"
_DELIVERY = "plugin_webhook_deliveries"
_PARENT = "raw_health_data"
_HISTORY = "raw_health_data_events"
_JOURNAL = "context_journal_entries"
# References the schema does not enforce with a foreign key: predecessor -> successor.
LOGICAL_EDGES = (
    ("raw_api_responses", "raw_health_data_rejections"),
    ("raw_health_data", "raw_health_data_rejections"),
    ("raw_health_data_rejections", "raw_rejection_acks"),
    ("retrieval_receipts", "retrieval_events"),
    ("retrieval_events", "retrieval_event_rejections"),
    ("raw_health_data", "raw_source_sightings"),
    ("raw_source_sightings", "raw_source_chains"),
    ("raw_source_chains", "raw_source_chain_events"),
    ("raw_source_decisions", "raw_source_chain_events"),
    ("raw_source_sightings", "raw_source_devices"),
    ("raw_source_sightings", "raw_source_pairs"),
    ("raw_health_data", "raw_source_agreements"),
    ("garmin_raw_records", "garmin_daily_projections"),
    ("apple_imports", "apple_payloads"),
    ("manual_measurements", "manual_measurement_flag_events"),
    ("plan_versions", "plan_state"),
    ("context_journal_labels", _JOURNAL),
    ("plugin_legacy_archives", "plugin_payload_chunks"),
    ("plugin_import_operations", "plugin_payload_chunks"),
    ("plugin_payload_chunks", "plugin_payloads"),
    ("plugin_records", "plugin_metric_results"),
)
_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)
_EPOCH_DAY = date(2000, 1, 1)
_SIGNATURE = b"PGCOPY\n\xff\r\n\x00" + bytes(8)
_TRAILER = b"\xff\xff"
_NULL = struct.pack(">i", -1)
_MESSAGES = {
    "candidate": "Candidate database differs from the package / Aday veritabanı paketten farklı",
    "decode": "Package row cannot be loaded / Paket satırı yüklenemiyor",
    "verify": "Candidate verification failed / Aday doğrulaması başarısız",
    "recovery": (
        "Cleanup did not finish: run recovery for this installation / "
        "Temizlik tamamlanmadı: bu kurulum için kurtarmayı çalıştırın"
    ),
    "history": "Archived event history does not match / Arşivlenmiş olay geçmişi uyuşmuyor",
    "load": "Loading into the private candidate failed / Özel adaya yükleme başarısız",
    "lock_lost": "Target reservation was lost / Hedef ayırması kaybedildi",
    "order": "Package rows cannot be ordered / Paket satırları sıralanamıyor",
    "producer": "Event producer differs from the shipped one / Olay üreticisi sürümdekinden farklı",
    "readback": "Loaded rows differ from the package / Yüklenen satırlar paketten farklı",
    "recount": "Package rows differ from admission / Paket satırları kabul sayımından farklı",
    "schema": "Unsupported package schema / Desteklenmeyen paket şeması",
    "sequence": "Key sequence cannot continue / Anahtar dizisi sürdürülemiyor",
}


class LoadError(RuntimeError):
    """Fixed diagnostic: no row values, paths, identifiers from input or server text."""

    def __init__(self, code: str, *, phase: str | None = None):
        self.code = code
        # For "recovery": the fixed code of the failure that came first, if any.
        self.phase = phase
        super().__init__(_MESSAGES[code])


# --- Load plan ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LoadPlan:
    tables: tuple[str, ...]
    owners: bool


def load_plan(adapter: RevisionAdapter, packaged: Mapping[str, Any]) -> LoadPlan:
    """Deterministic topological order over installed foreign keys and logical edges."""
    names = sorted(
        name
        for name in packaged
        if name != _DELIVERY
        and name in adapter.tables
        and adapter.tables[name].category in LOADED_CLASSES
    )
    selected = set(names)
    edges: dict[str, set[str]] = {name: set() for name in names}
    owners = False
    for name in names:
        for key in adapter.tables[name].foreign_keys:
            if key.target_table == OWNER_TABLE:
                owners = True
            elif key.target_table not in selected:
                # An export option can omit a whole parent table. Nothing to order; the
                # installed foreign key still refuses any row that references it.
                continue
            elif key.target_table != name:
                edges[name].add(key.target_table)
            else:
                raise LoadError("order")
    for before, after in LOGICAL_EDGES:
        if before in selected and after in selected:
            edges[after].add(before)
    if _HISTORY in selected and _PARENT not in selected:
        raise LoadError("schema")
    order: list[str] = []
    ready = sorted(name for name in names if not edges[name])
    pending = {name: set(before) for name, before in edges.items() if before}
    while ready:
        current = ready.pop(0)
        order.append(current)
        for name in sorted(pending):
            pending[name].discard(current)
            if not pending[name]:
                del pending[name]
                ready.append(name)
        ready.sort()
    if pending:
        raise LoadError("order")
    return LoadPlan(tuple(order), owners)


# --- Destination types and binary COPY encoding --------------------------------------------

_PG = dialect()
_FIXED_FORMATS = {
    "BOOLEAN": "boolean",
    "SMALLINT": "smallint",
    "INTEGER": "integer",
    "BIGINT": "bigint",
    "DOUBLE PRECISION": "double precision",
    "DATE": "date",
    "TIMESTAMP WITH TIME ZONE": "timestamp with time zone",
    "UUID": "uuid",
    "TEXT": "text",
    "JSON": "json",
    "JSONB": "jsonb",
    "BYTEA": "bytea",
    "NUMERIC": "numeric",
}
_INTEGERS = {"SMALLINT": ">h", "INTEGER": ">i", "BIGINT": ">q"}
_DECIMAL = DecimalBinaryDumper(Decimal)


def physical_type(compiled: str) -> str:
    """PostgreSQL's format_type spelling of a compiled local column type."""
    if compiled in _FIXED_FORMATS:
        return _FIXED_FORMATS[compiled]
    for prefix, spelling in (
        ("VARCHAR(", "character varying("),
        ("CHAR(", "character("),
        ("NUMERIC(", "numeric("),
    ):
        if compiled.startswith(prefix) and compiled.endswith(")"):
            return spelling + compiled[len(prefix) :].replace(" ", "")
    raise LoadError("schema")


@dataclass(frozen=True, slots=True)
class _Column:
    name: str
    wire: str
    compiled: str
    nullable: bool


def _columns(destination: Table, columns: tuple[ColumnSchema, ...]) -> tuple[_Column, ...]:
    result = []
    for column in columns:
        compiled = destination.c[column.name].type.compile(dialect=_PG)
        physical_type(compiled)
        result.append(_Column(column.name, column.type, compiled, column.nullable))
    return tuple(result)


class _Frames:
    """Bounded COPY data: small values coalesce, wide values pass in FRAME_BYTES pieces."""

    def __init__(self, write: Callable[[bytes], None], alive: Callable[[], bool]):
        self._write = write
        self._alive = alive
        self._buffer = bytearray()
        self.bytes = 0
        self._checked = 0

    def add(self, data: bytes) -> None:
        self._buffer += data
        self.bytes += len(data)
        if len(self._buffer) >= FRAME_BYTES:
            self.flush()

    def flush(self) -> None:
        while self._buffer:
            piece = bytes(self._buffer[:FRAME_BYTES])
            del self._buffer[:FRAME_BYTES]
            self._write(piece)
        if self.bytes - self._checked >= 16 * FRAME_BYTES:
            self._checked = self.bytes
            if not self._alive():
                raise LoadError("lock_lost")


def _scalar_bytes(column: _Column, value: object) -> bytes:
    compiled = column.compiled
    if compiled == "BOOLEAN" and type(value) is bool:
        return b"\x01" if value else b"\x00"
    if compiled in _INTEGERS and type(value) is int:
        return struct.pack(_INTEGERS[compiled], value)
    if compiled == "DOUBLE PRECISION":
        if isinstance(value, str) and value in ("NaN", "Infinity", "-Infinity"):
            value = float(value)
        if type(value) is float:
            return struct.pack(">d", value)
    if compiled.startswith("NUMERIC") and isinstance(value, str):
        if (dumped := _DECIMAL.dump(Decimal(value))) is not None:
            return bytes(dumped)
    if compiled == "DATE" and isinstance(value, str):
        return struct.pack(">i", (date.fromisoformat(value) - _EPOCH_DAY).days)
    if compiled == "TIMESTAMP WITH TIME ZONE" and isinstance(value, str):
        moment = datetime.fromisoformat(value)
        if moment.utcoffset() is None:
            raise LoadError("decode")
        return struct.pack(">q", (moment - _EPOCH) // timedelta(microseconds=1))
    if compiled == "UUID" and isinstance(value, str):
        return UUID(value).bytes
    raise LoadError("decode")


@dataclass(slots=True)
class _RowSink:
    frames: _Frames
    package: VerifiedPackage


def _text(sink: _RowSink, row: wire.TableRow, span: wire.Span) -> None:
    if span.size <= wire.BLOCK:
        data = cast(str, row.row.scalar(span, wire.BLOCK)).encode("utf-8")
        sink.frames.add(struct.pack(">i", len(data)) + data)
        return
    length = 0
    row.row.pos = span.start
    for part in row.row.string_parts():
        length += len(part.encode("utf-8"))
    sink.frames.add(struct.pack(">i", length))
    row.row.pos = span.start
    for part in row.row.string_parts():
        sink.frames.add(part.encode("utf-8"))


def _document(sink: _RowSink, row: wire.TableRow, span: wire.Span, binary: bool) -> None:
    # The lexical JSON text of the verified row, unchanged; jsonb's binary input is a version
    # byte followed by that text.
    sink.frames.add(struct.pack(">i", span.size + binary) + (b"\x01" if binary else b""))
    for block in row.row.blocks(span):
        sink.frames.add(block)


def _body(sink: _RowSink, row: wire.TableRow, span: wire.Span) -> None:
    parts, size, expected = wire._body_parts(row.row.scalar(span, wire.METADATA_BYTES))
    if not isinstance(size, int) or not 0 <= size < 2**31:
        raise LoadError("decode")
    sink.frames.add(struct.pack(">i", size))
    digest, seen = hashlib.sha256(), 0
    for part in parts:
        for block in sink.package.body(
            part["segment"], part["offset"], part["size"], part["sha256"]
        ):
            digest.update(block)
            seen += len(block)
            sink.frames.add(block)
    if seen != size or digest.hexdigest() != expected:
        raise LoadError("decode")


def _encode(sink: _RowSink, row: wire.TableRow, columns: tuple[_Column, ...]) -> None:
    sink.frames.add(struct.pack(">h", len(columns)))
    for column in columns:
        span = row.spans[column.name]
        if column.wire in wire.JSON_TYPES:
            if column.name in row.sql_null:
                sink.frames.add(_NULL)
            else:
                _document(sink, row, span, column.compiled == "JSONB")
        elif is_null(row, column.name):
            sink.frames.add(_NULL)
        elif column.wire == "text":
            _text(sink, row, span)
        elif column.wire == "bytes":
            _body(sink, row, span)
        else:
            data = _scalar_bytes(column, row.get(column.name))
            sink.frames.add(struct.pack(">i", len(data)) + data)


# --- Target and results ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CandidateBinding:
    """Database identities recorded by the lifecycle under the live reservation."""

    database_oid: int
    reserved_oid: int
    # The manifest digest the reservation journaled: the only package this candidate loads.
    manifest_sha256: str = ""
    # System identifier, name and OID of the candidate, as the lifecycle proved them.
    identity: str = ""


@dataclass(frozen=True, slots=True)
class LoadTarget:
    """An open owner connection to the private candidate and this invocation's resources."""

    connection: psycopg.Connection = field(repr=False)
    loader_role: str
    staging_schema: str
    scratch: Path
    # False once the reservation's maintenance session no longer holds the target lock.
    alive: Callable[[], bool] = field(repr=False)
    binding: CandidateBinding | None = None


@dataclass(frozen=True, slots=True)
class TableReadback:
    rows: int
    digest: str


@dataclass(frozen=True, slots=True)
class LoadResult:
    """Private handoff for I/J/K: no completion status, only evidence."""

    source_head: str
    tables: Mapping[str, TableReadback]
    owners: int
    marked_parents: int
    archived_events: int
    sequences: Mapping[str, tuple[int, bool]]
    statements: Mapping[str, int]


@dataclass(slots=True)
class _Counters:
    copy: int = 0
    copy_bytes: int = 0
    promote: int = 0
    validate: int = 0
    batches: dict[str, int] = field(default_factory=dict)


@contextmanager
def _database(code: str) -> Iterator[None]:
    try:
        yield
    except (LoadError, PreflightError):
        raise
    except psycopg.Error:
        raise LoadError(code) from None


def _one(connection: psycopg.Connection, query: Any, parameters: Any = None) -> Any:
    row = connection.execute(query, parameters).fetchone()
    if row is None:
        raise LoadError("load")
    return row[0]


def _ident(*names: str) -> sql.Identifier:
    return sql.Identifier(*names)


def _column_list(columns: tuple[_Column, ...]) -> sql.Composed:
    return sql.SQL(", ").join(_ident(column.name) for column in columns)


# --- Candidate checks ------------------------------------------------------------------------

_STAMP = "SELECT version_num FROM ONLY public.alembic_version LIMIT 2"
_PHYSICAL = """
SELECT a.attname::text, format_type(a.atttypid, a.atttypmod), a.attnotnull,
       a.attidentity::text, a.attgenerated::text
FROM pg_catalog.pg_attribute a
WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum
"""


# Every non-internal trigger in public at each supported source revision, as
# table|trigger|function|pg_get_triggerdef lines sorted and hashed. 0055 to 0061 were taken
# once from databases migrated cleanly to that revision on PostgreSQL 17 (by a
# one-off inventory script). 0062 was not measured: it executes trigger DDL only on the test engine,
# so 0061's count and digest were carried forward; the PostgreSQL load of every source revision
# (test_previous_revision_preserves_keys_and_next_sequence) checks them against 0062.
# 0063 was measured on PostgreSQL 17.10, clean and upgraded from 0062 alike, by
# a one-off measurement script; that run also measured 0062 itself and found
# the carried-forward 259 lines and digest exact. 0064 was measured the same way on 17.10,
# migrated cleanly. 0065 touches no trigger; test_pg_token_rewrite measures it with and
# without the rewrite. 0066 adds a weight index only, leaving these guards intact.
_GUARDS_0064 = (263, "1101188abdb5803d75d5bbe7b8fa5ab8bf7c5e10d14c4b66770a1676ec0d3186")
GUARD_INVENTORY = MappingProxyType(
    {
        "20261203_0055_apple_packages": (
            244,
            "08d4b098e801d8d365ff4cc4772bcb164d01d182d92f7e7c1ef89a27db591495",
        ),
        "20261203_0056_context_journal": (
            249,
            "5d0dc5b784e92bee859826d50c6cacc99dbe89abd823bdba47430b9eca0ddf69",
        ),
        "20261203_0057_plugin_read_src": (
            249,
            "5d0dc5b784e92bee859826d50c6cacc99dbe89abd823bdba47430b9eca0ddf69",
        ),
        "20261204_0058_selected_dirty": (
            256,
            "21c0626932cd0f4c78a5526a49be30fe27a91f8da7fec58665723612708df2ff",
        ),
        "20261204_0059_selected_inputs": (
            257,
            "c5eade69dff177ca136689c579bab92f68cd13747af355eabab7b3de79b5851e",
        ),
        "20261208_0060_no_replace": (
            257,
            "c5eade69dff177ca136689c579bab92f68cd13747af355eabab7b3de79b5851e",
        ),
        "20261208_0061_package_imports": (
            259,
            "e550e1edf5efb60630e0545efdb3f211b83516d70f8d22ca89d2e24fe488f350",
        ),
        "20261211_0062_plugin_no_replace": (
            259,
            "e550e1edf5efb60630e0545efdb3f211b83516d70f8d22ca89d2e24fe488f350",
        ),
        "20261213_0063_daily_validity": (
            261,
            "dedb73881a0059fc81208c7db1bd592a096fbf916d82cdbd3641bc29ec3b3916",
        ),
        "20261227_0064_token_placeholder": _GUARDS_0064,
        "20261227_0065_token_rewrite": _GUARDS_0064,
        "20261227_0066_weight_provider": _GUARDS_0064,
    }
)
_TRIGGERS = """
SELECT c.relname::text, t.tgname::text, p.proname::text, pg_get_triggerdef(t.oid),
       t.tgenabled::text
FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid
WHERE n.nspname = 'public' AND NOT t.tgisinternal
"""


def _check_guards(connection: psycopg.Connection, revision: str) -> None:
    """The source revision's exact trigger inventory, every trigger firing ALWAYS."""
    rows = connection.execute(_TRIGGERS).fetchall()
    lines = sorted("|".join(row[:4]) for row in rows)
    digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()
    if (len(lines), digest) != GUARD_INVENTORY.get(revision) or any(row[4] != "A" for row in rows):
        raise LoadError("candidate")


_CURRENT = (
    "SELECT system_identifier::text || ':' || current_database() || ':' || d.oid::text "
    "FROM pg_catalog.pg_control_system(), pg_catalog.pg_database d "
    "WHERE d.datname = current_database()"
)


def _check_binding(target: LoadTarget) -> None:
    """The connection reaches exactly the recorded candidate, never the reserved target."""
    binding = target.binding
    if (
        binding is None
        or binding.database_oid == binding.reserved_oid
        or not binding.identity.endswith(f":{binding.database_oid}")
    ):
        raise LoadError("candidate")
    with _database("candidate"):
        if _one(target.connection, _CURRENT) != binding.identity:
            raise LoadError("candidate")


def _check_candidate(target: LoadTarget, package: VerifiedPackage, plan: LoadPlan) -> None:
    connection = target.connection
    _check_binding(target)
    with _database("candidate"), connection.transaction():
        if connection.execute(_STAMP).fetchall() != [(package.adapter.head,)]:
            raise LoadError("candidate")
        _check_guards(connection, package.adapter.head)
        for name in (*plan.tables, *((OWNER_TABLE,) if plan.owners else ()), _DELIVERY):
            if name == _DELIVERY and name not in package.adapter.destinations:
                continue
            destination = package.adapter.destinations.get(name)
            if destination is None:
                destination = Base.metadata.tables[name]
            expected = [_expected_column(column) for column in destination.columns]
            found = connection.execute(_PHYSICAL, (f"public.{name}",)).fetchall()
            # COPY names every column, so physical order is irrelevant; names, types,
            # nullability, identity and generation are not.
            if sorted(map(tuple, found)) != sorted(expected):
                raise LoadError("candidate")


def _expected_column(column: Any) -> tuple[str, str, bool, str, str]:
    identity = column.identity
    return (
        column.name,
        physical_type(column.type.compile(dialect=_PG)),
        not column.nullable,
        "" if identity is None else ("a" if identity.always else "d"),
        "" if column.computed is None else "s",
    )


# --- Generic table load ----------------------------------------------------------------------


class _Batch:
    """One COPY per batch, one transaction per batch, under the loader role."""

    def __init__(
        self,
        target: LoadTarget,
        relation: tuple[str, str],
        columns: tuple[_Column, ...],
        counters: _Counters,
    ):
        self._target = target
        self._statement = sql.SQL("COPY {} ({}) FROM STDIN (FORMAT BINARY)").format(
            _ident(*relation), _column_list(columns)
        )
        self._counters = counters
        self._table = ".".join(relation)
        self.rows = 0
        self.bytes = 0

    @contextmanager
    def open(self) -> Iterator[_Frames]:
        connection = self._target.connection
        if not self._target.alive():
            raise LoadError("lock_lost")
        with _database("load"), connection.transaction():
            _set_role(connection, self._target.loader_role)
            with connection.cursor() as cursor, cursor.copy(self._statement) as copy:
                frames = _Frames(copy.write, self._target.alive)
                frames.add(_SIGNATURE)
                try:
                    yield frames
                    frames.add(_TRAILER)
                    frames.flush()
                except (LoadError, PreflightError):
                    raise
                except Exception:
                    # A raw exception would reach the server as COPY's failure text.
                    raise LoadError("decode") from None
            self._counters.copy += 1
            self._counters.copy_bytes += frames.bytes
            self._counters.batches[self._table] = self._counters.batches.get(self._table, 0) + 1


def _set_role(connection: psycopg.Connection, role: str) -> None:
    connection.execute(sql.SQL("SET LOCAL ROLE {}").format(_ident(role)))


@dataclass(slots=True)
class _Tally:
    counts: list[int] = field(default_factory=lambda: [0, 0])
    digests: list[int] = field(default_factory=lambda: [0, 0])

    def add(self, row: wire.TableRow, skipped: bool) -> None:
        self.counts[skipped] += 1
        self.digests[skipped] = (self.digests[skipped] + row.logical_digest()) % wire.MODULUS

    def check(self, package: VerifiedPackage, name: str) -> None:
        expected = package.accounting[name]
        if (
            self.counts != [expected.retained, expected.skipped]
            or f"{self.digests[0]:064x}" != expected.retained_digest
            or f"{self.digests[1]:064x}" != expected.skipped_digest
        ):
            raise LoadError("recount")


def _rows(
    package: VerifiedPackage, name: str, scratch: Path
) -> Iterator[tuple[wire.TableRow, int]]:
    table = package.tables[name]
    for member in table.members:
        if member.endswith(".bin"):
            continue
        with package.member(member) as blocks:
            for line, size in wire._lines(blocks, scratch):
                yield wire.TableRow(wire.JsonRow(line, size, scratch), table), size


def _classified(
    package: VerifiedPackage, name: str, scratch: Path, tally: _Tally
) -> Iterator[tuple[wire.TableRow, int]]:
    """Recheck H1's classifier and accounting on the pinned stream; yield retained rows."""
    try:
        for row, size in _rows(package, name, scratch):
            skipped = omitted(row)
            tally.add(row, skipped)
            if not skipped:
                yield row, size + sum(body.size for body in row.bodies.values())
    except wire.VerificationError:
        raise LoadError("decode") from None


def _copy_rows(
    target: LoadTarget,
    package: VerifiedPackage,
    destination: tuple[tuple[str, str], tuple[_Column, ...]],
    rows: Iterator[tuple[wire.TableRow, int]],
    counters: _Counters,
) -> int:
    relation, columns = destination
    loaded = 0
    pending = next(rows, None)
    while pending is not None:
        batch = _Batch(target, relation, columns, counters)
        with batch.open() as frames:
            sink = _RowSink(frames, package)
            while pending is not None:
                row, size = pending
                if batch.rows and (
                    batch.rows >= ROW_LIMIT or batch.bytes + size + 2 * len(columns) > BATCH_BYTES
                ):
                    break
                _encode(sink, row, columns)
                batch.rows += 1
                batch.bytes += size
                loaded += 1
                pending = next(rows, None)
    return loaded


def _layout(package: VerifiedPackage, name: str) -> tuple[_Column, ...]:
    return _columns(package.adapter.destinations[name], package.adapter.tables[name].columns)


def _load_table(
    target: LoadTarget, package: VerifiedPackage, name: str, counters: _Counters
) -> None:
    tally = _Tally()
    _copy_rows(
        target,
        package,
        (("public", name), _layout(package, name)),
        _classified(package, name, target.scratch, tally),
        counters,
    )
    tally.check(package, name)


# --- Inert plugin owners --------------------------------------------------------------------

_OWNERS = """
INSERT INTO public.installed_plugins
    (id, registry_identity, state, enabled, generation,
     desired_version, current_version, operation_id, error_code)
SELECT owner, %s, 'disabled', false, 0, NULL, NULL, NULL, NULL
FROM unnest(%s::text[]) AS owner ORDER BY owner
"""


def _inert_owners(target: LoadTarget, package: VerifiedPackage, counters: _Counters) -> int:
    owners = list(package.owners)
    if not owners:
        return 0
    connection = target.connection
    with _database("load"), connection.transaction():
        _set_role(connection, target.loader_role)
        cursor = connection.execute(_OWNERS, (INERT_REGISTRY, owners))
        counters.promote += 1
        if cursor.rowcount != len(owners):
            raise LoadError("load")
    return len(owners)


# --- Journal predecessor order --------------------------------------------------------------


class _Slice:
    """File view of one spooled line, as the verifier's row reader expects."""

    def __init__(self, file: IO[bytes], offset: int):
        self._file = file
        self._offset = offset

    def seek(self, position: int) -> None:
        self._file.seek(self._offset + position)

    def read(self, size: int) -> bytes:
        return self._file.read(size)


def _journal_rows(
    package: VerifiedPackage, scratch: Path, tally: _Tally
) -> Iterator[tuple[wire.TableRow, int]]:
    """Predecessor first: spool lines to private disk, order chains by depth in a disk index."""
    table = package.tables[_JOURNAL]
    directory = Path(mkdtemp(dir=scratch))
    try:
        with (
            TemporaryFile(dir=directory) as spool,
            closing(wire._index(directory, disk_usage(directory).free)) as index,
        ):
            index.execute(
                "CREATE TABLE journal_order (id TEXT PRIMARY KEY, pred TEXT, seq INTEGER UNIQUE,"
                " start INTEGER, size INTEGER)"
            )
            rows = _classified(package, _JOURNAL, scratch, tally)
            for sequence, (row, _estimate) in enumerate(rows):
                start = spool.seek(0, 2)
                for block in row.row.blocks(wire.Span(0, row.row.size)):
                    spool.write(block)
                index.execute(
                    "INSERT INTO journal_order VALUES (?, ?, ?, ?, ?)",
                    (row.get("id"), row.get("supersedes_id"), sequence, start, row.row.size),
                )
            ordered = index.execute(
                """
                WITH RECURSIVE chain(id, depth) AS (
                    SELECT id, 0 FROM journal_order WHERE pred IS NULL
                    UNION ALL SELECT r.id, c.depth + 1
                    FROM journal_order r JOIN chain c ON r.pred = c.id
                )
                SELECT start, size FROM journal_order JOIN chain USING (id) ORDER BY depth, seq
                """
            )
            seen = 0
            for start, size in ordered:
                seen += 1
                reader = cast(IO[bytes], _Slice(spool, start))
                yield wire.TableRow(wire.JsonRow(reader, size, scratch), table), size
            if seen != index.execute("SELECT count(*) FROM journal_order").fetchone()[0]:
                raise LoadError("order")
    finally:
        rmtree(directory, ignore_errors=True)


# --- Exact replay of insert-trigger history -------------------------------------------------

_PRODUCER = "raw_health_data_record_event"
_PRODUCER_SIGNATURE = f"public.{_PRODUCER}()"
SHIPPED_PRODUCER = FUNCTION_BODIES[_PRODUCER]
# PostgreSQL 17's deparse of the two bindings migration 0011 installs; unchanged through 0061.
PRODUCER_BINDINGS = (
    (
        "raw_health_data_deletion_event",
        "A",
        "CREATE TRIGGER raw_health_data_deletion_event AFTER UPDATE ON public.raw_health_data "
        "FOR EACH ROW WHEN ((old.source_deleted_at IS DISTINCT FROM new.source_deleted_at)) "
        "EXECUTE FUNCTION raw_health_data_record_event()",
    ),
    (
        "raw_health_data_restored_event",
        "A",
        "CREATE TRIGGER raw_health_data_restored_event AFTER INSERT ON public.raw_health_data "
        "FOR EACH ROW WHEN ((new.source_deleted_at IS NOT NULL)) "
        "EXECUTE FUNCTION raw_health_data_record_event()",
    ),
)
_FINGERPRINT = """
SELECT p.oid::bigint, pg_get_functiondef(p.oid), pg_get_userbyid(p.proowner), p.proacl::text,
       p.prosecdef, p.proconfig, p.provolatile::text, p.proleakproof, l.lanname::text,
       ARRAY(SELECT ARRAY[t.oid::text, t.tgname::text, t.tgenabled::text, pg_get_triggerdef(t.oid)]
             FROM pg_catalog.pg_trigger t WHERE t.tgfoid = p.oid ORDER BY t.tgname COLLATE "C")
FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_language l ON l.oid = p.prolang
WHERE p.oid = %s::regprocedure
"""


def expected_producer_definition(body: str = SHIPPED_PRODUCER) -> str:
    return (
        f"CREATE OR REPLACE FUNCTION {_PRODUCER_SIGNATURE}\n RETURNS trigger\n"
        f" LANGUAGE plpgsql\nAS $function${body}$function$\n"
    )


def _fingerprint(connection: psycopg.Connection) -> tuple:
    row = connection.execute(_FINGERPRINT, (_PRODUCER_SIGNATURE,)).fetchone()
    if row is None:
        raise LoadError("producer")
    return tuple(tuple(map(tuple, item)) if isinstance(item, list) else item for item in row)


def _check_shipped(fingerprint: tuple, owner: str) -> None:
    """The shipped producer, owned by the operator that migrated the candidate."""
    _, definition, found_owner, acl, secdef, config, volatile, leakproof, language, bindings = (
        fingerprint
    )
    if (
        found_owner != owner
        or definition != expected_producer_definition()
        or acl is not None
        or secdef
        or config is not None
        or volatile != "v"
        or leakproof
        or language != "plpgsql"
        or tuple(binding[1:] for binding in bindings)
        != tuple(tuple(binding) for binding in PRODUCER_BINDINGS)
    ):
        raise LoadError("producer")


def _create_producer(body: str) -> sql.Composed:
    return sql.SQL(
        "CREATE OR REPLACE FUNCTION public.{}() RETURNS trigger LANGUAGE plpgsql AS {}"
    ).format(_ident(_PRODUCER), sql.Literal(body))


def _replacement_body(
    target: LoadTarget, pid: int, columns: tuple[_Column, ...], events: tuple[_Column, ...]
) -> str:
    """Fixed local text; only the generated role name, own backend PID and local identifiers."""
    stage = sql.Identifier(target.staging_schema).as_string(target.connection)

    def image(prefix: str) -> str:
        return ", ".join(
            f"{prefix}.{sql.Identifier(c.name).as_string(target.connection)}"
            + ("::text" if c.wire in wire.JSON_TYPES else "")
            for c in columns
        )

    event_columns = ", ".join(sql.Identifier(c.name).as_string(target.connection) for c in events)
    role = sql.Literal(target.loader_role).as_string(target.connection)
    return f"""
BEGIN
    IF TG_OP = 'INSERT' AND TG_WHEN = 'AFTER' AND TG_LEVEL = 'ROW'
       AND TG_TABLE_SCHEMA = 'public' AND TG_TABLE_NAME = 'raw_health_data'
       AND TG_NAME = 'raw_health_data_restored_event'
       AND current_user = {role} AND pg_catalog.pg_backend_pid() = {int(pid)} THEN
        INSERT INTO {stage}.consumed (raw_id) VALUES (NEW.id);
        IF NOT EXISTS (SELECT 1 FROM {stage}.marked m
                       WHERE m.id = NEW.id AND ({image("m")}) IS NOT DISTINCT FROM ({image("NEW")}))
        THEN
            RAISE EXCEPTION 'package loader: unexpected marked parent' USING ERRCODE = 'P0001';
        END IF;
        INSERT INTO public.raw_health_data_events ({event_columns})
            SELECT {event_columns} FROM {stage}.history h WHERE h.raw_id = NEW.id ORDER BY h.id;
        RETURN NULL;
    END IF;
    RAISE EXCEPTION 'package loader: archived history producer is restricted'
        USING ERRCODE = 'P0001';
END
"""


def _stage_history(
    target: LoadTarget, package: VerifiedPackage, counters: _Counters, events: tuple[_Column, ...]
) -> _Tally:
    tally = _Tally()
    _copy_rows(
        target,
        package,
        ((target.staging_schema, "history"), events),
        _classified(package, _HISTORY, target.scratch, tally),
        counters,
    )
    tally.check(package, _HISTORY)
    return tally


def _marked(
    rows: Iterator[tuple[wire.TableRow, int]], marked: bool
) -> Iterator[tuple[wire.TableRow, int]]:
    for row, size in rows:
        if (not is_null(row, "source_deleted_at")) == marked:
            yield row, size


def _stage(target: LoadTarget, name: str) -> sql.Identifier:
    return _ident(target.staging_schema, name)


def _staging_sql(target: LoadTarget) -> list[sql.Composed]:
    return [
        sql.SQL("CREATE UNLOGGED TABLE {} (LIKE public.raw_health_data_events)").format(
            _stage(target, "history")
        ),
        sql.SQL("ALTER TABLE {} ADD PRIMARY KEY (id)").format(_stage(target, "history")),
        # The producer looks up one parent's history per marked insert.
        sql.SQL("CREATE INDEX ON {} (raw_id, id)").format(_stage(target, "history")),
        sql.SQL("CREATE UNLOGGED TABLE {} (LIKE public.raw_health_data)").format(
            _stage(target, "marked")
        ),
        sql.SQL("ALTER TABLE {} ADD PRIMARY KEY (id)").format(_stage(target, "marked")),
        sql.SQL("CREATE UNLOGGED TABLE {} (raw_id uuid PRIMARY KEY)").format(
            _stage(target, "consumed")
        ),
    ]


# Work tables written by unchanged derived-invalidation triggers on archive inserts. They are
# rebuilt later and are never authoritative; the loader may insert and maintain them.
TRIGGER_WORK_TABLES = (
    "coverage_dirty",
    "derived_day_pending",
    "derived_days",
    "google_heart_hours",
    "google_heart_pending",
    "google_step_hours",
    "google_step_pending",
    "google_summary_discordant_days",
)
# The revision that created a trigger work table, for tables younger than the oldest
# supported source revision: a candidate migrated to an older revision has no such table.
_TRIGGER_WORK_SINCE = MappingProxyType(
    {"google_summary_discordant_days": "20261213_0063_daily_validity"}
)


def _prepare(target: LoadTarget, plan: LoadPlan, owners: bool) -> None:
    """Owner: private staging schema and the loader's grants, nothing else."""
    connection = target.connection
    role = _ident(target.loader_role)
    destinations = [*plan.tables, *((OWNER_TABLE,) if owners else ())]
    with _database("candidate"), connection.transaction():
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(_ident(target.staging_schema)))
        if _PARENT in plan.tables:
            for statement in _staging_sql(target):
                connection.execute(statement)
        connection.execute(
            sql.SQL("GRANT USAGE ON SCHEMA public, {} TO {}").format(
                _ident(target.staging_schema), role
            )
        )
        connection.execute(
            sql.SQL("GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA {} TO {}").format(
                _ident(target.staging_schema), role
            )
        )
        for name in destinations:
            connection.execute(
                sql.SQL("GRANT SELECT, INSERT ON {} TO {}").format(_ident("public", name), role)
            )
        for name in sorted(
            name
            for name, spec in TABLE_CATALOG.items()
            if spec.category == TableClass.DERIVED and name not in TRIGGER_WORK_TABLES
        ):
            # Invalidation triggers look up normalized rows; a candidate holds none yet.
            connection.execute(
                sql.SQL("GRANT SELECT ON {} TO {}").format(_ident("public", name), role)
            )
        revision = _one(connection, _STAMP)
        for name in TRIGGER_WORK_TABLES:
            if revision < _TRIGGER_WORK_SINCE.get(name, revision):
                continue
            connection.execute(
                sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON {} TO {}").format(
                    _ident("public", name), role
                )
            )


def release(target: LoadTarget) -> None:
    """Owner: drop private staging and every privilege granted to the loader here."""
    connection = target.connection
    with _database("candidate"), connection.transaction():
        connection.execute(
            sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(_ident(target.staging_schema))
        )
        connection.execute(sql.SQL("DROP OWNED BY {}").format(_ident(target.loader_role)))


# Per marked parent, the number of archived events, zero included. Each event image is
# compared row by row against staging by _ALL_EVENTS; no proof builds one value per parent.
_EXPECTED = """
CREATE UNLOGGED TABLE {expected} AS
SELECT m.id AS raw_id, count(h.id) AS events
FROM {marked} m LEFT JOIN {history} h ON h.raw_id = m.id GROUP BY m.id
"""
_CONSUMED = """
SELECT (SELECT count(*) FROM {consumed}) = (SELECT count(*) FROM {marked})
   AND NOT EXISTS (SELECT 1 FROM {marked} m LEFT JOIN {consumed} c ON c.raw_id = m.id
                   WHERE c.raw_id IS NULL)
"""
_PER_PARENT = """
SELECT NOT EXISTS (
    SELECT 1 FROM {expected} x
    WHERE x.events IS DISTINCT FROM (
        SELECT count(*) FROM public.raw_health_data_events e WHERE e.raw_id = x.raw_id))
"""
# An event names its record by UUID and repeats the record's immutable type and point ID; a
# package can bind an event to one record while carrying another's. Set-based, over every
# event the replay inserted, for marked and unmarked parents alike.
_BOUND_EVENTS = """
SELECT NOT EXISTS (
    SELECT 1 FROM public.raw_health_data_events e
    JOIN public.raw_health_data r ON r.id = e.raw_id
    WHERE e.data_type IS DISTINCT FROM r.data_type
       OR e.google_data_point_id IS DISTINCT FROM r.google_data_point_id)
"""
_ALL_EVENTS = """
SELECT NOT EXISTS (
    SELECT 1 FROM {history} h FULL JOIN public.raw_health_data_events e ON e.id = h.id
    WHERE h.id IS NULL OR e.id IS NULL OR h::text IS DISTINCT FROM e::text)
"""


def _proof(connection: psycopg.Connection, template: LiteralString, target: LoadTarget) -> None:
    names = {name: _stage(target, name) for name in ("expected", "marked", "history", "consumed")}
    if not _one(connection, sql.SQL(template).format(**names)):
        raise LoadError("history")


def _replay_history(
    target: LoadTarget,
    parents: tuple[_Column, ...],
    events: tuple[_Column, ...],
    counters: _Counters,
    initial: tuple | None,
) -> tuple[int, int]:
    """One READ COMMITTED owner transaction. The replacement producer never survives it."""
    connection = target.connection
    pid = connection.info.backend_pid
    if not target.alive():
        raise LoadError("lock_lost")
    with _database("history"), connection.transaction():
        if connection.execute("SHOW transaction_isolation").fetchone() != ("read committed",):
            raise LoadError("history")
        connection.execute(
            "LOCK TABLE public.raw_health_data, public.raw_health_data_events "
            "IN ACCESS EXCLUSIVE MODE"
        )
        before = _fingerprint(connection)
        # Exactly the producer, owner and trigger OIDs pinned before the first archive write.
        if before != initial:
            raise LoadError("producer")
        names = {name: _stage(target, name) for name in ("expected", "marked", "history")}
        connection.execute(sql.SQL(_EXPECTED).format(**names))
        connection.execute(_create_producer(_replacement_body(target, pid, parents, events)))
        if _fingerprint(connection)[0] != before[0]:
            raise LoadError("producer")
        _set_role(connection, target.loader_role)
        parent_columns, event_columns = _column_list(parents), _column_list(events)
        connection.execute(
            sql.SQL("INSERT INTO public.raw_health_data ({}) SELECT {} FROM {} ORDER BY id").format(
                parent_columns, parent_columns, _stage(target, "marked")
            )
        )
        connection.execute(
            sql.SQL(
                "INSERT INTO public.raw_health_data_events ({}) SELECT {} FROM {} h "
                "WHERE NOT EXISTS (SELECT 1 FROM {} m WHERE m.id = h.raw_id) ORDER BY h.id"
            ).format(
                event_columns, event_columns, _stage(target, "history"), _stage(target, "marked")
            )
        )
        counters.promote += 2
        connection.execute("RESET ROLE")
        for template in (_CONSUMED, _PER_PARENT, _ALL_EVENTS, _BOUND_EVENTS):
            _proof(connection, template, target)
            counters.validate += 1
        connection.execute(_create_producer(SHIPPED_PRODUCER))
        if _fingerprint(connection) != before:
            raise LoadError("producer")
        if not target.alive():
            raise LoadError("lock_lost")
        marked = _one(
            connection, sql.SQL("SELECT count(*) FROM {}").format(_stage(target, "marked"))
        )
        history = _one(
            connection, sql.SQL("SELECT count(*) FROM {}").format(_stage(target, "history"))
        )
    return marked, history


def _load_parents_and_history(
    target: LoadTarget, package: VerifiedPackage, counters: _Counters, initial: tuple | None
) -> tuple[int, int]:
    parents, events = _layout(package, _PARENT), _layout(package, _HISTORY)
    _stage_history(target, package, counters, events)
    for marked, relation in (
        (True, (target.staging_schema, "marked")),
        (False, ("public", _PARENT)),
    ):
        tally = _Tally()
        rows = _marked(_classified(package, _PARENT, target.scratch, tally), marked)
        _copy_rows(target, package, (relation, parents), rows, counters)
        tally.check(package, _PARENT)
    return _replay_history(target, parents, events, counters, initial)


# --- Sequences -------------------------------------------------------------------------------

# Every sequence owned by a column of the named public tables, and whether it is that column's
# actual generator with the parameters every shipped migration gives it: an identity column's
# own sequence, or a serial column whose default is exactly nextval() of it; of the column's own
# integer type, starting at 1, stepping by 1, from 1 to that type's maximum, never cycling, one
# value per call. A detached sequence is not listed; a substitute owned by the right column
# while the default draws from another, or a generator with other parameters, is listed as not
# the generator. (A probe found the same parameters at all eight source revisions.)
_GENERATORS = """
SELECT c.relname::text, a.attname::text, sn.nspname::text, sc.relname::text, d.deptype::text,
       s.seqstart, s.seqincrement, s.seqmin, s.seqmax,
       CASE d.deptype
           WHEN 'i' THEN a.attidentity IN ('a', 'd') AND ad.oid IS NULL
           ELSE a.attidentity = '' AND a.attgenerated = '' AND ad.oid IS NOT NULL
               AND pg_catalog.pg_get_expr(ad.adbin, ad.adrelid) = pg_catalog.format(
                   'nextval(%%L::regclass)', s.seqrelid::regclass::text)
       END
       AND s.seqtypid = a.atttypid AND s.seqstart = 1 AND s.seqincrement = 1 AND s.seqmin = 1
       AND s.seqmax = CASE a.atttypid
           WHEN 'pg_catalog.int2'::pg_catalog.regtype THEN 32767
           WHEN 'pg_catalog.int4'::pg_catalog.regtype THEN 2147483647
           WHEN 'pg_catalog.int8'::pg_catalog.regtype THEN 9223372036854775807
       END
       AND NOT s.seqcycle AND s.seqcache = 1
FROM pg_catalog.pg_depend d
JOIN pg_catalog.pg_sequence s ON s.seqrelid = d.objid
JOIN pg_catalog.pg_class sc ON sc.oid = s.seqrelid
JOIN pg_catalog.pg_namespace sn ON sn.oid = sc.relnamespace
JOIN pg_catalog.pg_class c ON c.oid = d.refobjid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum = d.refobjsubid
LEFT JOIN pg_catalog.pg_attrdef ad ON ad.adrelid = c.oid AND ad.adnum = a.attnum
WHERE d.classid = 'pg_catalog.pg_class'::regclass
  AND d.refclassid = 'pg_catalog.pg_class'::regclass
  AND d.deptype IN ('a', 'i') AND n.nspname = 'public' AND c.relname = ANY (%s)
ORDER BY 1, 2
"""
# Every column default of the named tables that draws from any sequence, owned or not, bound
# by dependency or late-bound by name (nextval('s'::text) records no dependency): only the
# serial generators above may.
_SEQUENCE_DEFAULTS = """
SELECT c.relname::text, a.attname::text
FROM pg_catalog.pg_attrdef ad
JOIN pg_catalog.pg_class c ON c.oid = ad.adrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum = ad.adnum
WHERE n.nspname = 'public' AND c.relname = ANY (%s) AND (
    pg_catalog.pg_get_expr(ad.adbin, ad.adrelid) ~* 'nextval'
    OR EXISTS (
        SELECT 1 FROM pg_catalog.pg_depend x
        JOIN pg_catalog.pg_class q ON q.oid = x.refobjid AND q.relkind = 'S'
        WHERE x.classid = 'pg_catalog.pg_attrdef'::regclass AND x.objid = ad.oid
          AND x.refclassid = 'pg_catalog.pg_class'::regclass
    )
)
"""


@dataclass(frozen=True, slots=True)
class KeyGenerator:
    sequence: sql.Identifier
    start: int
    step: int
    low: int
    high: int


def _draws_from_a_sequence(column: Any) -> bool:
    """Any default or update rule of the column, client-side or server-side, that is a
    ``Sequence`` or renders a nextval() call (``Sequence.next_value()`` included)."""
    for default in (column.default, column.onupdate, column.server_default, column.server_onupdate):
        if default is None:
            continue
        if isinstance(default, Sequence):
            return True
        clause = getattr(default, "arg", None)
        if isinstance(clause, str):
            rendered = clause
        elif isinstance(clause, ClauseElement):
            rendered = str(clause.compile(dialect=_PG))
        else:
            continue  # a Python value or callable: no SQL is emitted
        if "nextval(" in rendered.lower():
            return True
    return False


def table_generators(table: Table) -> set[tuple[str, str]]:
    """Columns the model gives an owned sequence: a single integer key, identity or serial.
    As in SQLAlchemy's DDL, ``autoincrement="auto"`` makes no serial of a key that refers to
    another column (garmin_time_evidence.raw_record_id). Any other column drawing from a
    sequence (a ``Sequence`` default or a nextval() server default, an unowned one included)
    is not supported and refused."""
    keys = list(table.primary_key.columns)
    generated = {
        (table.name, column.name)
        for column in keys
        if len(keys) == 1
        and isinstance(column.type, Integer)
        and (
            column.identity is not None
            or column.autoincrement in (True, "ignore_fk")
            or (column.autoincrement == "auto" and not column.foreign_keys)
        )
    }
    if any(
        _draws_from_a_sequence(column) and (table.name, column.name) not in generated
        for column in table.columns
    ):
        raise LoadError("sequence")
    return generated


def _generated_key_columns(name: str) -> set[tuple[str, str]]:
    return table_generators(Base.metadata.tables[name])


def key_generators(
    connection: psycopg.Connection, tables: Iterable[str]
) -> dict[str, KeyGenerator]:
    """Exactly the generated keys the model gives these tables, each with one owned sequence
    that is its actual generator with the shipped parameters, and no other column default
    drawing from a sequence. Anything else (a key without one, a detached or substitute
    sequence, a default drawing from elsewhere, a second owned sequence, another step, start,
    bound or cycle policy) is refused."""
    names = sorted(set(tables))
    expected = set().union(*(_generated_key_columns(name) for name in names)) if names else set()
    with _database("sequence"):
        rows = connection.execute(_GENERATORS, (names,)).fetchall()
        defaults = connection.execute(_SEQUENCE_DEFAULTS, (names,)).fetchall()
    found = {(table, column) for table, column, *_ in rows}
    serials = {(table, column) for table, column, _, _, kind, *_ in rows if kind == "a"}
    if (
        found != expected
        or len(rows) != len(expected)
        or not all(row[9] is True for row in rows)
        or len(defaults) != len(serials)
        or {tuple(row) for row in defaults} != serials
    ):
        raise LoadError("sequence")
    return {
        f"{table}.{column}": KeyGenerator(sql.Identifier(schema, sequence), start, step, low, high)
        for table, column, schema, sequence, _, start, step, low, high, _ in rows
    }


def generator_state(connection: psycopg.Connection, generator: KeyGenerator) -> tuple[int, bool]:
    with _database("sequence"):
        row = connection.execute(
            sql.SQL("SELECT last_value, is_called FROM {}").format(generator.sequence)
        ).fetchone()
    if row is None:
        raise LoadError("sequence")
    return row[0], row[1]


def reseed_sequences(
    connection: psycopg.Connection, tables: Mapping[str, Table]
) -> Mapping[str, tuple[int, bool]]:
    """Owner: continue the generator of every generated key of a loaded table after its stored
    keys. The source revision's generated keys must all be present and live first."""
    state = {}
    with _database("sequence"), connection.transaction():
        for name, generator in key_generators(connection, tables).items():
            table, column = name.split(".")
            start, low, high = generator.start, generator.low, generator.high
            if column not in tables[table].c or generator.step != 1:
                raise LoadError("sequence")
            highest = _one(
                connection,
                sql.SQL("SELECT max({}) FROM ONLY {}").format(
                    _ident(column), _ident("public", table)
                ),
            )
            if highest is not None and highest >= high:
                raise LoadError("sequence")
            value, called = (
                (start, False) if highest is None or highest < start else (highest, True)
            )
            if value < low:
                raise LoadError("sequence")
            connection.execute(
                "SELECT pg_catalog.setval(%s::regclass, %s, %s)",
                (generator.sequence.as_string(connection), value, called),
            )
            state[name] = (value, called)
    return MappingProxyType(state)


# --- Readback --------------------------------------------------------------------------------

_INLINE = 4096


def _drain(generator: Any) -> Iterator[Any]:
    """Step an async generator whose awaits never suspend: the readers here are synchronous."""
    while True:
        step = cast(Coroutine[Any, Any, Any], generator.__anext__())
        try:
            step.send(None)
        except StopIteration as done:
            yield done.value
            continue
        except StopAsyncIteration:
            return
        step.close()
        raise LoadError("readback")


def _readback_query(name: str, columns: tuple[_Column, ...], key: tuple[str, ...]):
    selected: list[sql.Composable] = []
    for column in columns:
        field_ = _ident(column.name)
        if column.wire == "bytes":
            selected += [
                sql.SQL("octet_length({})").format(field_),
                sql.SQL("encode(sha256({}), 'hex')").format(field_),
            ]
        elif column.wire in ("text", *wire.JSON_TYPES):
            selected += [
                sql.SQL("octet_length({}::text)").format(field_),
                sql.SQL("CASE WHEN octet_length({}::text) <= {} THEN {}::text END").format(
                    field_, sql.Literal(_INLINE), field_
                ),
            ]
        else:
            selected.append(field_)
    selected += [_ident(part) for part in key]
    return sql.SQL("SELECT {} FROM ONLY {}").format(
        sql.SQL(", ").join(selected), _ident("public", name)
    )


def _slice_reader(
    connection: psycopg.Connection, name: str, column: str, key: tuple[str, ...], values: tuple
):
    statement = sql.SQL(
        "SELECT substr(convert_to({}::text, 'UTF8'), %s, %s) FROM ONLY {} WHERE {}"
    ).format(
        _ident(column),
        _ident("public", name),
        sql.SQL(" AND ").join(sql.SQL("{} = %s").format(_ident(part)) for part in key),
    )

    async def read(offset: int, length: int) -> bytes:
        row = connection.execute(statement, (offset + 1, length, *values)).fetchone()
        return bytes(row[0]) if row is not None else b""

    return read


def _row_values(
    connection: psycopg.Connection,
    name: str,
    columns: tuple[_Column, ...],
    key: tuple[str, ...],
    record: tuple,
) -> dict[str, object]:
    values: dict[str, object] = {}
    position = 0
    keys = record[len(record) - len(key) :]
    for column in columns:
        if column.wire == "bytes":
            size, digest = record[position : position + 2]
            position += 2
            values[column.name] = None if size is None else BodyValue((), size, digest)
        elif column.wire in ("text", *wire.JSON_TYPES):
            size, inline = record[position : position + 2]
            position += 2
            if size is None:
                values[column.name] = None
            elif inline is not None and column.wire == "text":
                values[column.name] = inline
            elif inline is not None:
                values[column.name] = JsonText(inline.encode("utf-8"))
            else:
                values[column.name] = ByteSource(
                    size, _slice_reader(connection, name, column.name, key, keys)
                )
        else:
            values[column.name] = record[position]
            position += 1
    return values


def readback(connection: psycopg.Connection, package: VerifiedPackage, name: str) -> TableReadback:
    """Owner: re-encode every physical row of a loaded table with B's codec, unfiltered."""
    layout = package.adapter.tables[name]
    columns = _layout(package, name)
    key = tuple(column.name for column in package.adapter.destinations[name].primary_key)
    total = rows = 0
    with _database("readback"), connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        with connection.cursor(name=f"healthos_readback_{rows}") as cursor:
            cursor.itersize = 256
            cursor.execute(_readback_query(name, columns, key))
            for record in cursor:
                values = _row_values(connection, name, columns, key, record)
                digest = hashlib.sha256()
                for data, logical in _drain(encode_row(layout.columns, values).chunks()):
                    digest.update(data if logical is None else logical)
                total = (total + int.from_bytes(digest.digest(), "big")) % wire.MODULUS
                rows += 1
    return TableReadback(rows, f"{total:064x}")


def _physical_count(connection: psycopg.Connection, name: str) -> int:
    with _database("readback"):
        return _one(
            connection, sql.SQL("SELECT count(*) FROM ONLY {}").format(_ident("public", name))
        )


async def candidate_identity(session: AsyncSession) -> str:
    """Cluster, name and OID of the database this application session reached."""
    return (await session.execute(text(_CURRENT))).scalar_one()


def check_new_sequences(connection: psycopg.Connection, tables: list[str]) -> None:
    """Tables the upgrade created: exactly the model's generated keys, each drawing from its
    own owned sequence, at its start and never called. A detached, missing or substitute
    sequence is refused, not skipped."""
    for generator in key_generators(connection, tables).values():
        if generator_state(connection, generator) != (generator.start, False):
            raise LoadError("sequence")


def expected_tables(package: VerifiedPackage) -> tuple[str, ...]:
    """Tables whose retained rows must read back, from H1's accounting and the reviewed
    catalogue classes, independently of the load plan."""
    derived = package.comparison.derived
    return tuple(
        sorted(
            name
            for name in package.accounting
            if name != _DELIVERY and row_class(name, include_derived=derived) in LOADED_CLASSES
        )
    )


_INERT_OWNERS = """
SELECT id, registry_identity, state, enabled, generation, desired_version, current_version,
       operation_id, error_code
FROM ONLY public.installed_plugins
"""


def check_inert_owners(connection: psycopg.Connection, package: VerifiedPackage) -> None:
    """Exactly one disabled, never-installed owner per verified owner ID, nothing else."""
    expected = [
        (owner, INERT_REGISTRY, "disabled", False, 0, None, None, None, None)
        for owner in sorted(package.owners)
    ]
    with _database("readback"):
        # Compared as sets of rows ordered in Python: the database's collation (ICU, for one)
        # orders IDs differently from byte order.
        found = sorted(tuple(row) for row in connection.execute(_INERT_OWNERS).fetchall())
        if found != expected:
            raise LoadError("readback")


def verify_loaded(
    connection: psycopg.Connection,
    package: VerifiedPackage,
    *,
    alive: Callable[[], bool] | None = None,
) -> Mapping[str, TableReadback]:
    """Every expected table's retained partition equals unfiltered physical readback; no
    delivery is present; the owners are exactly the inert ones."""
    found = {}
    for name in expected_tables(package):
        if alive is not None and not alive():
            raise LoadError("lock_lost")
        result = readback(connection, package, name)
        expected = package.accounting[name]
        if (result.rows, result.digest) != (expected.retained, expected.retained_digest):
            raise LoadError("readback")
        found[name] = result
    if _DELIVERY in package.adapter.destinations and _physical_count(connection, _DELIVERY):
        raise LoadError("readback")
    check_inert_owners(connection, package)
    return MappingProxyType(found)


def _tally_deliveries(package: VerifiedPackage, scratch: Path) -> None:
    """Reread every delivery on the pinned stream and match H1's counts; none reaches SQL."""
    if _DELIVERY not in package.tables:
        return
    tally = _Tally()
    for _row in _classified(package, _DELIVERY, scratch, tally):
        raise LoadError("recount")
    tally.check(package, _DELIVERY)


# --- Entry point -----------------------------------------------------------------------------


def load_archive(
    target: LoadTarget, verified_package: VerifiedPackage, source_schema: str
) -> LoadResult:
    """Load the retained archive image insert-only into the private candidate at its source stamp.

    Requires the live reservation (``target.alive``), the original verified handle and the exact
    source revision. Nothing is written before the handle, stamp, physical schema and shipped
    event producer have been checked.
    """
    package = verified_package
    binding = target.binding
    if (
        package.read_failed
        or package.closed
        or package.adapter.head != source_schema
        or binding is None
        or package.manifest_sha256 != binding.manifest_sha256
    ):
        raise LoadError("candidate")
    if not target.alive():
        raise LoadError("lock_lost")
    plan = load_plan(package.adapter, package.tables)
    if (_PARENT in plan.tables) != (_HISTORY in plan.tables):
        raise LoadError("schema")
    owners = bool(package.owners)
    if plan.owners and not owners and _owner_rows(package, plan):
        raise LoadError("schema")
    _check_candidate(target, package, plan)
    initial = None
    if _PARENT in plan.tables:
        with _database("producer"), target.connection.transaction():
            initial = _fingerprint(target.connection)
            _check_shipped(initial, _one(target.connection, "SELECT session_user::text"))
    _prepare(target, plan, owners)
    # From here on the connection is the proven candidate: release its staging and grants on
    # every exit. A refused connection above receives no cleanup statement.
    try:
        counters = _Counters()
        inert = _inert_owners(target, package, counters) if owners else 0
        marked = events = 0
        for name in plan.tables:
            if name == _HISTORY:
                continue
            if name == _PARENT:
                marked, events = _load_parents_and_history(target, package, counters, initial)
            elif name == _JOURNAL:
                tally = _Tally()
                _copy_rows(
                    target,
                    package,
                    (("public", name), _layout(package, name)),
                    _journal_rows(package, target.scratch, tally),
                    counters,
                )
                tally.check(package, name)
            else:
                _load_table(target, package, name, counters)
        destinations = {name: package.adapter.destinations[name] for name in plan.tables}
        sequences = reseed_sequences(target.connection, destinations)
        _tally_deliveries(package, target.scratch)
        tables = verify_loaded(target.connection, package, alive=target.alive)
        return LoadResult(
            source_head=source_schema,
            tables=tables,
            owners=inert,
            marked_parents=marked,
            archived_events=events,
            sequences=sequences,
            statements=MappingProxyType(
                {
                    "copy": counters.copy,
                    "copy_bytes": counters.copy_bytes,
                    "promote": counters.promote,
                    "validate": counters.validate,
                    **{f"batches:{name}": count for name, count in counters.batches.items()},
                }
            ),
        )
    finally:
        release(target)


def _owner_rows(package: VerifiedPackage, plan: LoadPlan) -> bool:
    return any(
        package.accounting[name].retained
        for name in plan.tables
        if any(key.target_table == OWNER_TABLE for key in package.adapter.tables[name].foreign_keys)
    )
