"""Verify retained provider bytes and records without materializing the archive."""

from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any
from typing import cast as typed
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    CompoundSelect,
    Select,
    Table,
    func,
    inspect,
    literal,
    null,
    select,
    true,
)
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from app.apple.records import EXPORT, body_digest
from app.core.jsonb import (
    HISTORICAL,
    MISMATCH,
    READER,
    has_potentially_respelled_number,
    readable,
    refused_text,
    stored_body,
)
from app.core.normalization import payload_hash
from app.db.base import Base
from app.db.dialect import database
from app.garmin.exchange import REDACTED_BODY, TOKEN_KIND
from app.models.apple import AppleImport, ApplePayload, AppleRawRecord
from app.models.garmin import GarminApiResponse, GarminRawRecord
from app.models.garmin_files import GarminActivityFile
from app.models.plugin_archive import (
    PluginLegacyArchive,
    PluginPayload,
    PluginPayloadChunk,
    PluginRecord,
)
from app.models.raw_versions import RawHealthDataVersion
from app.models.state import RawHealthData
from scripts.verify_package import respelled_digest_match

from .plugin_adoption import content_hash

_SLICE_BYTES = 256 * 1024
_DIAGNOSTIC_LIMIT = 10
_METADATA_ONLY = b"[garmin activity file: metadata only]"
_REDACTED = (len(REDACTED_BODY), sha256(REDACTED_BODY).hexdigest())
_METADATA = (len(_METADATA_ONLY), sha256(_METADATA_ONLY).hexdigest())
_TABLES = Base.metadata.tables

type JsonDigest = Callable[[Any], str]


@dataclass
class FamilyChecks:
    family: str
    checked: int = 0
    unavailable: int = 0
    mismatches: int = 0
    diagnostics: list[str] = field(default_factory=list)
    unreproducible: int = 0
    # Records holding more numbers the database may have respelled than the bounded search
    # tries (RESPELLING_POSITIONS): no alternative was tried, so neither verified nor refused.
    untried: int = 0
    # Google records, and adopted evidence over a jsonb body, whose digest a bounded writer
    # spelling of their stored numbers reproduced (a matching digest, never an assumption).
    respelled: int = 0
    # Checked, and an error like a mismatch, but neither proven corrupt nor verified: text a
    # test-engine writer stored before jsonb (U+0000), and text nesting past the reader's limit.
    historical: int = 0
    reader_limit: int = 0

    def check(self, code: str | None = None) -> None:
        self.checked += 1
        if code is not None:
            self.mismatches += 1
            self._diagnose(code)

    def set_apart(self, verdict: str) -> None:
        """Count a checked record under ``verdict``: HISTORICAL or READER_LIMIT (an error)."""
        self.checked += 1
        if verdict == HISTORICAL:
            self.historical += 1
        else:
            self.reader_limit += 1
        self._diagnose(verdict)

    def add(self, verdict: str) -> None:
        """Count a record already counted as checked under a refusal ``verdict``."""
        if verdict == HISTORICAL:
            self.historical += 1
        elif verdict == READER:
            self.reader_limit += 1
        else:
            self.mismatches += 1

    def _diagnose(self, code: str) -> None:
        if len(self.diagnostics) < _DIAGNOSTIC_LIMIT:
            self.diagnostics.append(f"{self.family} {code} #{self.checked}")


@asynccontextmanager
async def _rows(session: AsyncSession, query: Select | CompoundSelect, *, json: bool = False):
    rows = (
        await database(session).stream_one(session, typed(Select, query))
        if json
        else await session.stream(query.execution_options(yield_per=128))
    )
    try:
        yield rows
    finally:
        await rows.close()


async def _body_digest(
    session: AsyncSession,
    table: Table,
    key: tuple,
    size: int | None,
    accumulate: Callable[[bytes], None] | None = None,
) -> str | None:
    if size is None:
        return None
    predicate = [column == value for column, value in zip(table.primary_key, key, strict=True)]
    digest = sha256()
    for offset in range(0, size, _SLICE_BYTES):
        length = min(_SLICE_BYTES, size - offset)
        data = await session.scalar(
            select(func.substr(table.c.body, offset + 1, length)).where(*predicate)
        )
        if data is None or len(data) != length:
            return None
        digest.update(data)
        if accumulate is not None:
            accumulate(data)
    return digest.hexdigest()


@dataclass(frozen=True)
class _BinaryEvidence:
    table: Table
    digest: str = "body_sha256"
    size: str = "body_size"


_GARMIN_RESPONSE = _BinaryEvidence(_TABLES[GarminApiResponse.__tablename__])
_FIT = _BinaryEvidence(_TABLES[GarminActivityFile.__tablename__], "sha256", "size")
_APPLE_PAYLOAD = _BinaryEvidence(_TABLES[ApplePayload.__tablename__])
_PLUGIN_PAYLOAD = _BinaryEvidence(_TABLES[PluginPayload.__tablename__])
_PLUGIN_CHUNK = _TABLES[PluginPayloadChunk.__tablename__]


async def _verify_bodies(
    session: AsyncSession, checks: FamilyChecks, evidence: _BinaryEvidence
) -> None:
    table = evidence.table
    cols = table.c
    query = select(
        cols.id,
        cols[evidence.digest].label("expected"),
        cols[evidence.size].label("size"),
        func.length(cols.body).label("actual_size"),
    )
    if evidence is _GARMIN_RESPONSE:
        query = query.add_columns(cols.kind)
    if evidence is _PLUGIN_PAYLOAD:
        query = query.where(cols.stream_id.is_(None))
    async with _rows(session, query.order_by(cols.id)) as rows:
        async for row in rows:
            actual = await _body_digest(session, table, (row.id,), row.actual_size)
            kind = row.kind if evidence is _GARMIN_RESPONSE else None
            if _garmin_placeholder(kind, row.actual_size, actual):
                checks.unavailable += 1
            elif kind == TOKEN_KIND:
                checks.check("exchange-placeholder")
            elif actual is None:
                checks.check("body-missing")
            else:
                valid = (actual, row.actual_size) == (row.expected, row.size)
                checks.check(None if valid else "body-digest")


def _garmin_placeholder(kind: str | None, size: int | None, digest: str | None) -> bool:
    return kind is not None and (
        (size, digest) == _REDACTED or (kind == "activity-files" and (size, digest) == _METADATA)
    )


def _matches(digest: JsonDigest, body: object, expected: str) -> bool:
    if not readable(body):
        return False
    try:
        return digest(body) == expected
    except (TypeError, ValueError, OverflowError, RecursionError):
        return False


def _evidence_match(digest: JsonDigest, stored: str | None, expected: str, respells: bool):
    """``"direct"``, ``"respelled"``, HISTORICAL, READER or None for adopted evidence.

    On a database that respells numbers, a direct miss tries the bounded writer spellings of
    the record check (respelled_digest_match); only a matching digest passes. Nothing is
    set apart as not reproducible here: every other outcome is a mismatch (None).
    """
    body = stored_body(stored)
    if not readable(body):
        verdict = refused_text(stored, body, expected)
        return None if verdict == MISMATCH else verdict
    if _matches(digest, body, expected):
        return "direct"
    if respells:
        # payload_hash and body_digest share the canonical text respelled_digest_match hashes.
        if respelled_digest_match(body, expected) is True:
            return "respelled"
    return None


async def _verify_records(
    session: AsyncSession, checks: FamilyChecks, table: Table, hash_column: str, digest: JsonDigest
) -> None:
    cols = table.c
    # The stored text, judged exactly (stored_body): a decoded float would round away a digit.
    query = select(
        database(session).retained_text(cols.body).label("body"),
        cols[hash_column].label("expected"),
    )
    can_respell_numbers = table.name in (
        GarminRawRecord.__tablename__,
        AppleRawRecord.__tablename__,
    )
    async with _rows(session, query.order_by(cols.id), json=True) as rows:
        async for row in rows:
            body = stored_body(row.body)
            if not readable(body):
                verdict = refused_text(row.body, body, row.expected)
                if verdict == MISMATCH:
                    checks.check("record-digest")
                else:
                    checks.set_apart(verdict)
            elif _matches(digest, body, row.expected):
                checks.check()
            elif can_respell_numbers and has_potentially_respelled_number(body):
                checks.unreproducible += 1
            else:
                checks.check("record-digest")


def _stream_receipts():
    cols = PluginPayload.__table__.c
    return select(
        cols.stream_id,
        literal(-1).label("ordinal"),
        cols.plugin_id,
        cols.channel,
        cols.body_sha256.label("expected"),
        cols.body_size.label("size"),
        func.length(cols.body).label("actual_size"),
        cols.id.label("receipt_id"),
        cols.complete,
        cols.error_code.is_not(None).label("has_error"),
    ).where(cols.stream_id.is_not(None))


def _stream_chunks():
    cols = _PLUGIN_CHUNK.c
    return select(
        cols.stream_id,
        cols.ordinal,
        cols.plugin_id,
        cols.channel,
        cols.sha256.label("expected"),
        cols.size_bytes.label("size"),
        func.length(cols.body).label("actual_size"),
        null().label("receipt_id"),
        null().label("complete"),
        null().label("has_error"),
    )


class _Stream:
    def __init__(self, row: Row[Any]):
        self.stream_id = row.stream_id
        self.owner = (row.plugin_id, row.channel)
        self.receipt = row if row.receipt_id is not None else None
        self.digest = sha256()
        self.size = 0
        self.next_ordinal = 0

    async def verify_chunk(self, session: AsyncSession, row: Row[Any]) -> str | None:
        actual = await _body_digest(
            session,
            _PLUGIN_CHUNK,
            (row.stream_id, row.ordinal),
            row.actual_size,
            self.digest.update,
        )
        ordered = row.ordinal == self.next_ordinal
        self.next_ordinal = row.ordinal + 1
        self.size += row.actual_size or 0
        if (row.plugin_id, row.channel) != self.owner:
            return "chunk-owner"
        if not ordered:
            return "chunk-ordinal"
        if actual is None or (actual, row.actual_size) != (row.expected, row.size):
            return "chunk-digest"
        return None

    def finish(self, checks: FamilyChecks) -> None:
        row = self.receipt
        if row is None:
            checks.unavailable += 1
            return
        if not row.complete:
            checks.unavailable += 1
        if (
            row.receipt_id != self.stream_id
            or row.actual_size is not None
            or (row.complete == row.has_error)
        ):
            checks.check("stream-receipt")
        else:
            valid = (self.digest.hexdigest(), self.size) == (row.expected, row.size)
            checks.check(None if valid else "stream-digest")


async def _verify_streams(session: AsyncSession, checks: FamilyChecks, tables: set[str]) -> None:
    queries = []
    if PluginPayload.__tablename__ in tables:
        queries.append(_stream_receipts())
    if PluginPayloadChunk.__tablename__ in tables:
        queries.append(_stream_chunks())
    if not queries:
        return
    query = queries[0].union_all(queries[1]) if len(queries) == 2 else queries[0]
    stream = None
    async with _rows(session, query.order_by("stream_id", "ordinal")) as rows:
        async for row in rows:
            if stream is None or row.stream_id != stream.stream_id:
                if stream is not None:
                    stream.finish(checks)
                stream = _Stream(row)
            if row.receipt_id is None:
                checks.check(await stream.verify_chunk(session, row))
    if stream is not None:
        stream.finish(checks)


# Only built-in relations with a known stored representation can be verified here.
# An external adapter's relation name is data, never a SQL identifier.
_LEGACY_RECORDS: dict[str, tuple[Table, str, str, JsonDigest]] = {
    RawHealthData.__tablename__: (
        _TABLES[RawHealthData.__tablename__],
        "raw_json",
        "payload_hash",
        payload_hash,
    ),
    RawHealthDataVersion.__tablename__: (
        _TABLES[RawHealthDataVersion.__tablename__],
        "raw_json",
        "payload_hash",
        payload_hash,
    ),
    GarminRawRecord.__tablename__: (
        _TABLES[GarminRawRecord.__tablename__],
        "body",
        "body_sha256",
        payload_hash,
    ),
    AppleRawRecord.__tablename__: (
        _TABLES[AppleRawRecord.__tablename__],
        "body",
        "body_sha256",
        body_digest,
    ),
}


async def _legacy_record(
    session: AsyncSession,
    row: Row[Any],
    respells: bool,
    *,
    included_version: ColumnElement[bool] | None = None,
):
    table, body, hash_column, digest = _LEGACY_RECORDS[row.legacy_table]
    try:
        key = UUID(row.legacy_pk) if table is RawHealthData.__table__ else int(row.legacy_pk)
    except ValueError:
        return None
    if isinstance(key, int) and (str(key) != row.legacy_pk or not -(2**63) <= key < 2**63):
        return None
    parent = (
        await session.execute(
            select(database(session).retained_text(table.c[body]), table.c[hash_column]).where(
                table.c.id == key
            )
        )
    ).first()
    if parent is None:
        return None
    if parent[1] == row.content_hash:
        return _evidence_match(digest, parent[0], row.content_hash, respells)
    if table is not RawHealthData.__table__:
        return None
    versions = RawHealthDataVersion
    historical = (
        await session.execute(
            select(database(session).retained_text(versions.raw_json))
            .where(
                versions.raw_id == key,
                versions.payload_hash == row.content_hash,
                included_version if included_version is not None else true(),
            )
            .order_by(versions.version)
            .limit(1)
        )
    ).first()
    if historical is None:
        return None
    return _evidence_match(digest, historical[0], row.content_hash, respells)


async def _legacy_fit(session: AsyncSession, row: Row[Any]) -> bool:
    try:
        key = int(row.legacy_pk)
    except ValueError:
        return False
    if str(key) != row.legacy_pk or not -(2**63) <= key < 2**63:
        return False
    table = _FIT.table
    parent = (
        await session.execute(
            select(table.c.sha256, table.c.size, func.length(table.c.body)).where(table.c.id == key)
        )
    ).first()
    if parent is None or parent[0] != row.content_hash or parent[1] != parent[2]:
        return False
    return await _body_digest(session, table, (key,), parent[2]) == row.content_hash


async def legacy_evidence_holds(
    session: AsyncSession,
    retained: ColumnElement[bool],
    *,
    included_version: ColumnElement[bool] | None = None,
) -> bool:
    """Whether every legacy mapping ``retained`` selects names bytes an included body produces:
    a registered record relation's current record or included historical version under its
    canonical rule (respelled where the column respells numbers), or a FIT file's bytes.
    Only direct and respelled matches prove record evidence for export and replay.
    One row read per mapping, SQL logging suppressed; no relation is chosen by the mapping's
    text outside the registered ones."""
    mapping = PluginLegacyArchive
    respells = database(session).raw_json_respells_numbers
    query = select(
        mapping.evidence_type, mapping.legacy_table, mapping.legacy_pk, mapping.content_hash
    ).where(retained)
    async with database(session).private_sql(session):
        async with _rows(session, query.order_by(mapping.id)) as rows:
            async for row in rows:
                if row.legacy_table in _LEGACY_RECORDS:
                    held = row.evidence_type == "record" and await _legacy_record(
                        session, row, respells, included_version=included_version
                    ) in {"direct", "respelled"}
                elif row.legacy_table == _FIT.table.name:
                    held = row.evidence_type == "payload" and await _legacy_fit(session, row)
                else:
                    held = False
                if not held:
                    return False
    return True


async def _verify_legacy(
    session: AsyncSession, checks: FamilyChecks, tables: set[str], respells: bool
) -> None:
    mapping = PluginLegacyArchive
    if mapping.__tablename__ not in tables:
        return
    query = select(
        mapping.evidence_type, mapping.legacy_table, mapping.legacy_pk, mapping.content_hash
    )
    async with _rows(session, query.order_by(mapping.id)) as rows:
        async for row in rows:
            name = row.legacy_table
            if name in _LEGACY_RECORDS:
                found = (
                    row.evidence_type == "record"
                    and name in tables
                    and await _legacy_record(session, row, respells)
                )
                if found == "respelled":
                    checks.respelled += 1
                    continue
                if found in (HISTORICAL, READER):
                    checks.set_apart(found)
                    continue
                valid = found == "direct"
            elif name == _FIT.table.name:
                valid = (
                    row.evidence_type == "payload"
                    and name in tables
                    and await _legacy_fit(session, row)
                )
            else:
                checks.unavailable += 1
                continue
            checks.check(None if valid else "legacy-evidence")


async def verify_providers(session: AsyncSession) -> dict[str, FamilyChecks]:
    """Scan a fresh read-only snapshot. Checked includes failed checks on retained evidence."""
    garmin, apple, plugin = (FamilyChecks(name) for name in ("Garmin", "Apple", "Plugin/Eklenti"))
    adapter = database(session)
    async with (
        session.begin(),
        adapter.readonly(session, repeatable=True),
        adapter.private_sql(session),
    ):
        tables = await session.run_sync(
            lambda sync: set(inspect(sync.connection()).get_table_names())
        )
        for checks, evidence in (
            (garmin, _GARMIN_RESPONSE),
            (garmin, _FIT),
            (apple, _APPLE_PAYLOAD),
            (plugin, _PLUGIN_PAYLOAD),
        ):
            if evidence.table.name in tables:
                await _verify_bodies(session, checks, evidence)
        for checks, model, column, digest in (
            (garmin, GarminRawRecord, "body_sha256", payload_hash),
            (apple, AppleRawRecord, "body_sha256", body_digest),
            (plugin, PluginRecord, "content_hash", content_hash),
        ):
            if model.__tablename__ in tables:
                await _verify_records(session, checks, _TABLES[model.__tablename__], column, digest)
        if AppleImport.__tablename__ in tables:
            apple.unavailable = (
                await session.scalar(
                    select(func.count())
                    .select_from(AppleImport)
                    .where(AppleImport.channel == EXPORT)
                )
                or 0
            )
        await _verify_streams(session, plugin, tables)
        await _verify_legacy(session, plugin, tables, adapter.raw_json_respells_numbers)
    return {checks.family: checks for checks in (garmin, apple, plugin)}
