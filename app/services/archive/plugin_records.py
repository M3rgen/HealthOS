"""API-1 archive adapter and the transaction shared by raw and projection writes."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Any, Literal
from typing import cast as typed
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Select,
    Subquery,
    Text,
    cast,
    func,
    literal,
    select,
    tuple_,
    union_all,
)
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import CTE
from sqlalchemy.types import TypeEngine

from app.core.jsonb import READER_LIMIT, stored_body
from app.core.normalization import iso_datetime
from app.core.plugin_sdk import Operation, Transaction
from app.core.plugin_types import (
    ArchivedRecord,
    DailyRead,
    JsonObject,
    JsonValue,
    LegacySourceBinding,
    PayloadReceipt,
    ProjectionKind,
    ProjectionOutput,
    ProjectionValues,
    RawRecord,
    ReadWindow,
    RecordReceipt,
)
from app.core.plugin_validation import ValueBudget, bounded_value
from app.db.dialect import dialect_insert
from app.models.plugin_archive import PluginLegacyArchive, PluginRecord

from .plugin_adoption import (
    LegacyArchive,
    canonical_json,
    content_hash,
    verify_record_digest,
)
from .plugin_payloads import (
    BYTE_LIMIT,
    PayloadMetadata,
    PluginArchiveError,
    archive_headers,
    archive_receipt_id,
    archive_text,
    evidence_link,
    evidence_references,
    store_payload,
)
from .plugin_streams import (
    ArchiveAdmission,
    ArchiveCapacityError,
    ArchiveReservation,
    Sessions,
    StreamIdentity,
    append_stream,
)

RECORDS_PER_BATCH = 2000
RECORDS_PER_INSERT = 500
REPLAY_PAGE_SIZE = 5000
REPLAY_FETCH_SIZE = 16
RECORD_BYTES = 1024 * 1024
BATCH_BYTES = 16 * RECORD_BYTES
type VersionKey = tuple[str, str, str, str]
type ProjectionWriter = Callable[
    [AsyncSession, LegacySourceBinding, ProjectionOutput], Awaitable[None]
]
type DailyReader = Callable[[str, ReadWindow], Awaitable[Sequence[DailyRead]]]
type RecordReader = Callable[[str, ReadWindow, int], Awaitable[Sequence[JsonObject]]]


def record_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        timestamp = iso_datetime(archive_text(value, 64))
        if timestamp.utcoffset() is None:
            raise ValueError
        return timestamp.astimezone(UTC)
    except (ValueError, OverflowError):
        raise PluginArchiveError("archive_timestamp_invalid") from None


def time_text(value: datetime) -> str:
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC).isoformat()


def prepare_record(
    record: RawRecord, plugin_id: str, import_id: str | None, budget: ValueBudget
) -> tuple[VersionKey, dict[str, Any]]:
    record_budget = ValueBudget(nodes=10_000, bytes=RECORD_BYTES)
    bounded_value(record, postgres=True, budget=record_budget)
    budget.charge(RECORD_BYTES - record_budget.bytes)
    if not {"key", "kind", "body"}.issubset(record):
        raise PluginArchiveError("archive_record_fields")
    channel = archive_text(record.get("channel", "default"), 64)
    kind = archive_text(record["kind"], 64)
    key = archive_text(record["key"], 512)
    body = record["body"]
    digest = content_hash(body)
    source = record.get("source_name")
    timezone = record.get("source_timezone")
    device = record.get("device")
    if device is not None and not isinstance(device, dict):
        raise PluginArchiveError("archive_device_invalid")
    payload_id = record.get("payload_id")
    if payload_id is not None:
        archive_receipt_id(payload_id)
    return (channel, kind, key, digest), {
        "plugin_id": plugin_id,
        "channel": channel,
        "kind": kind,
        "source_key": key,
        "content_hash": digest,
        "body": body,
        "source_name": archive_text(source, 255) if source is not None else None,
        "device": device,
        "source_start_time": record_time(record.get("start_time")),
        "source_end_time": record_time(record.get("end_time")),
        "source_timezone": archive_text(timezone, 128) if timezone is not None else None,
        "payload_id": payload_id,
        "import_id": import_id,
        "received_at": datetime.now(UTC),
    }


async def insert_versions(
    session: AsyncSession, plugin_id: str, entries: Mapping[VersionKey, dict[str, Any]]
) -> tuple[dict[VersionKey, str], set[VersionKey]]:
    table = PluginRecord.__table__
    columns = (table.c.channel, table.c.kind, table.c.source_key, table.c.content_hash)

    async def find(keys: set[VersionKey]) -> dict[VersionKey, str]:
        matches = await session.execute(
            select(*columns, table.c.id).where(
                table.c.plugin_id == plugin_id, tuple_(*columns).in_(sorted(keys))
            )
        )
        return {
            (channel, kind, key, digest): identity
            for channel, kind, key, digest, identity in matches
        }

    found = await find(set(entries))
    new: set[VersionKey] = set()
    if missing := entries.keys() - found.keys():
        statement = (
            dialect_insert(session, table)
            .on_conflict_do_nothing(index_elements=["plugin_id", *(c.name for c in columns)])
            .returning(*columns, table.c.id)
        )
        rows = [entries[key] | {"id": str(uuid4())} for key in sorted(missing)]
        inserted = await session.execute(statement, rows)
        for channel, kind, key, digest, identity in inserted:
            version = (channel, kind, key, digest)
            found[version] = identity
            new.add(version)
        if raced := missing - new:
            found.update(await find(raced))
    if len(found) != len(entries):
        raise PluginArchiveError("archive_record_conflict")
    return found, new


class PluginArchiveBatch:
    def __init__(self, archive: PluginArchive, session: AsyncSession):
        self.archive = archive
        self.session = session

    async def append_records(self, records: Sequence[RawRecord]) -> Sequence[RecordReceipt]:
        if len(records) > RECORDS_PER_BATCH:
            raise PluginArchiveError("archive_batch_limit")
        budget = ValueBudget(bytes=BATCH_BYTES)
        prepared = [
            prepare_record(record, self.archive.binding.plugin_id, self.archive.import_id, budget)
            for record in records
        ]
        by_key = dict(reversed(prepared))  # Preserve metadata from the first occurrence.
        versions = sorted(by_key)  # Match lock order across concurrent batches.
        known: dict[VersionKey, str] = {}
        new: set[VersionKey] = set()
        for offset in range(0, len(versions), RECORDS_PER_INSERT):
            block = {key: by_key[key] for key in versions[offset : offset + RECORDS_PER_INSERT]}
            if self.archive.legacy:
                old = await self.archive.legacy.record_versions(self.session, list(block))
                known.update(old)
                block = {key: row for key, row in block.items() if key not in old}
            if block:
                for field in ("payload_id", "import_id"):
                    ids = {row[field] for row in block.values() if row[field] is not None}
                    references = await evidence_references(
                        self.session,
                        self.archive.binding.plugin_id,
                        field,
                        ids,
                        self.archive.legacy,
                    )
                    for row in block.values():
                        row.update(evidence_link(field, row[field], references, row["channel"]))
                found, inserted = await insert_versions(
                    self.session, self.archive.binding.plugin_id, block
                )
                known.update(found)
                new.update(inserted)
        receipts = []
        for version, _ in prepared:
            receipts.append(RecordReceipt(known[version], version[-1], version not in new))
            new.discard(version)
        return receipts

    async def project(
        self, kind: ProjectionKind, values: ProjectionValues, *, record_id: str, key: str
    ) -> None:
        archive = self.archive
        archive_text(record_id, 512)
        archive_text(key, 512)
        if archive.projection_writer is None:
            raise PluginArchiveError("archive_projection_unavailable")
        if archive.legacy and record_id.startswith("legacy:"):
            exists = await archive.legacy.entry(self.session, "record", record_id)
        else:
            exists = await self.session.scalar(
                select(PluginRecord.id).where(
                    PluginRecord.id == record_id,
                    PluginRecord.plugin_id == archive.binding.plugin_id,
                )
            )
        if exists is None:
            raise PluginArchiveError("archive_record_unknown")
        await archive.projection_writer(
            self.session, archive.binding, ProjectionOutput(kind, key, record_id, values)
        )


@dataclass(frozen=True)
class ArchiveContext:
    import_id: str | None = None
    reservation: ArchiveReservation | None = None
    projection_writer: ProjectionWriter | None = None
    transaction_session: Callable[[Transaction], AsyncSession] | None = None
    daily_reader: DailyReader | None = None
    record_reader: RecordReader | None = None


class PluginArchive:
    """Call-scoped SDK archive. The host injects access to its transaction and readers."""

    def __init__(
        self,
        sessions: Sessions,
        binding: LegacySourceBinding,
        admission: ArchiveAdmission,
        *,
        legacy: LegacyArchive | None = None,
        context: ArchiveContext | None = None,
    ):
        if legacy is not None and legacy.binding != binding:
            raise PluginArchiveError("archive_legacy_binding")
        self.sessions = sessions
        self.binding = binding
        self.admission = admission
        self.legacy = legacy
        context = context or ArchiveContext()
        self.import_id = archive_receipt_id(context.import_id)
        self.reservation = context.reservation
        self.projection_writer = context.projection_writer
        self.transaction_session = context.transaction_session
        self.daily_reader = context.daily_reader
        self.record_reader = context.record_reader

    async def append_payload(
        self,
        body: bytes,
        *,
        media_type: str,
        channel: str = "default",
        headers: Mapping[str, str] | None = None,
    ) -> PayloadReceipt:
        if not isinstance(body, bytes) or len(body) > BYTE_LIMIT:
            raise PluginArchiveError("archive_body_limit")
        metadata = PayloadMetadata(media_type, channel, archive_headers(headers))
        with (
            nullcontext(self.reservation)
            if self.reservation is not None
            else self.admission.reserve(len(body))
        ) as reservation:
            self.admission.begin_write(reservation)
            self.admission.charge(reservation, len(body))
            async with self.sessions.begin() as session:
                if self.legacy:
                    match = await self.legacy.matching_payload(
                        session, sha256(body).hexdigest(), metadata.channel
                    )
                    if match is not None:
                        return match
                return await store_payload(
                    session,
                    self.binding.plugin_id,
                    self.binding.source_code,
                    body,
                    metadata,
                )

    async def append_stream(
        self,
        chunks: AsyncIterator[bytes],
        *,
        operation: Operation,
        media_type: str = "application/octet-stream",
        channel: str = "default",
    ) -> PayloadReceipt:
        if self.reservation is None:
            raise ArchiveCapacityError("archive_reservation_required")
        if self.import_id is not None and self.import_id != operation.id:
            raise PluginArchiveError("archive_stream_owner")
        identity = StreamIdentity(
            operation.id, self.binding.plugin_id, channel, self.binding.source_code, media_type
        )
        return await append_stream(
            self.sessions, identity, chunks, operation, self.admission, self.reservation
        )

    async def append_records(self, records: Sequence[RawRecord]) -> Sequence[RecordReceipt]:
        async with self.batch() as batch:
            return await batch.append_records(records)

    def supplied_session(self, transaction: Transaction) -> AsyncSession:
        if self.transaction_session is None:
            raise PluginArchiveError("archive_transaction_unavailable")
        session = self.transaction_session(transaction)
        if not session.in_transaction():
            raise PluginArchiveError("archive_transaction_inactive")
        return session

    @asynccontextmanager
    async def batch(
        self, *, transaction: Transaction | None = None
    ) -> AsyncIterator[PluginArchiveBatch]:
        if transaction is not None:
            yield PluginArchiveBatch(self, self.supplied_session(transaction))
        else:
            async with self.sessions.begin() as session:
                yield PluginArchiveBatch(self, session)

    async def daily(self, kind: str, *, window: ReadWindow) -> Sequence[DailyRead]:
        if self.daily_reader is None:
            raise PluginArchiveError("archive_reader_unavailable")
        return await self.daily_reader(kind, window)

    async def query(
        self, kind: str, *, window: ReadWindow, limit: int = 50_000
    ) -> Sequence[JsonObject]:
        if type(limit) is not int or not 1 <= limit <= 50_000:
            raise PluginArchiveError("archive_query_limit")
        if self.record_reader is None:
            raise PluginArchiveError("archive_reader_unavailable")
        return await self.record_reader(kind, window, limit)

    async def replay(
        self, kind: str, *, since: str, transaction: Transaction, page_size: int = REPLAY_PAGE_SIZE
    ) -> AsyncIterator[Sequence[ArchivedRecord]]:
        archive_text(kind, 64)
        if type(page_size) is not int or not 1 <= page_size <= REPLAY_PAGE_SIZE:
            raise PluginArchiveError("archive_replay_page_limit")
        try:
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", since) is None:
                raise ValueError
            start = date.fromisoformat(since)
        except (TypeError, ValueError):
            raise PluginArchiveError("archive_replay_date") from None
        session = self.supplied_session(transaction)
        query = replay_query(self.binding, self.legacy, kind)
        cutoff = datetime.combine(start, datetime.min.time(), UTC)
        statement = (
            select(query)
            .where(query.c.start_time >= cutoff)
            .order_by(query.c.channel, query.c.source_key)
            .execution_options(yield_per=min(page_size, REPLAY_FETCH_SIZE))
        )
        result = await session.stream(statement)
        page: list[ArchivedRecord] = []
        size = 0
        try:
            async for row in result.mappings():
                record, record_bytes = replay_record(row, self.binding, kind)
                if page and (len(page) == page_size or size + record_bytes > BATCH_BYTES):
                    yield page
                    page = []
                    size = 0
                page.append(record)
                size += record_bytes
            if page:
                yield page
        finally:
            await result.close()


def native_replay_versions(
    binding: LegacySourceBinding,
    kind: str | None,
    order_type: TypeEngine,
    identities: Select | None,
):
    table = PluginRecord.__table__
    mapping = PluginLegacyArchive.__table__
    legacy_payload = (
        select(mapping.c.canonical_record_id)
        .where(
            mapping.c.plugin_id == table.c.plugin_id,
            mapping.c.id == table.c.legacy_payload_id,
            mapping.c.evidence_type == "payload",
        )
        .scalar_subquery()
    )
    current = select(
        table.c.id,
        table.c.kind.label("raw_kind"),
        table.c.channel,
        table.c.source_key,
        table.c.content_hash,
        cast(table.c.body, Text).label("body"),
        table.c.source_name,
        cast(table.c.device, Text).label("device"),
        table.c.source_start_time.label("start_time"),
        table.c.source_end_time.label("end_time"),
        table.c.source_timezone,
        func.coalesce(legacy_payload, table.c.payload_id).label("payload_id"),
        table.c.received_at,
        literal(False).label("legacy"),
        cast(literal(None), order_type).label("legacy_order"),
    ).where(table.c.plugin_id == binding.plugin_id)
    if kind is not None:
        current = current.where(table.c.kind == kind)
    if identities is not None:
        current = current.where(
            tuple_(table.c.kind, table.c.channel, table.c.source_key).in_(identities)
        )
    return current


def replay_query(
    binding: LegacySourceBinding,
    legacy: LegacyArchive | None,
    kind: str | None,
    *,
    identities: Select | None = None,
):
    relation = legacy.relations.get("record") if legacy is not None else None
    order_type = relation.rows.c[relation.key].type if relation is not None else Text()
    current = native_replay_versions(binding, kind, order_type, identities)
    table = PluginRecord.__table__
    statement = current
    if legacy is not None and relation is not None:
        old = relation.rows.c
        mapping = PluginLegacyArchive.__table__
        payload_mapping = mapping.alias("adopted_payload")
        payload = legacy.relations.get("payload")
        payload_receipt = (
            select(payload_mapping.c.canonical_record_id)
            .where(
                payload_mapping.c.plugin_id == binding.plugin_id,
                payload_mapping.c.evidence_type == "payload",
                payload_mapping.c.channel == old.channel,
                payload_mapping.c.legacy_table == payload.table_name,
                payload_mapping.c.legacy_pk == cast(old.payload_id, Text),
            )
            .correlate(relation.rows)
            .scalar_subquery()
            if payload is not None
            else literal(None, type_=Text())
        )
        statement = union_all(
            current,
            select(
                mapping.c.canonical_record_id,
                old.kind,
                old.channel,
                old.key,
                old.body_sha256,
                cast(old.body, Text),
                old.source_name,
                old.device,
                old.start_time,
                old.end_time,
                literal(None, type_=table.c.source_timezone.type),
                payload_receipt,
                old.first_seen_at,
                literal(True),
                old[relation.key],
            )
            .select_from(relation.rows)
            .join(mapping, legacy.mapping_join("record"))
            .where(
                (old.kind == kind) if kind is not None else literal(True),
                tuple_(old.kind, old.channel, old.key).in_(identities)
                if identities is not None
                else literal(True),
                mapping.c.kind == old.kind,
                mapping.c.channel == old.channel,
                mapping.c.source_key == old.key,
                mapping.c.content_hash == old.body_sha256,
            ),
        )
    rows = statement.subquery()
    if identities is not None:
        # Normalized window reads rank only candidate identities and receipt metadata.
        # Raw JSON stays in its archive even when the window contains many versions.
        rows = select(
            *(
                rows.c[key]
                for key in (
                    "id",
                    "raw_kind",
                    "channel",
                    "source_key",
                    "content_hash",
                    "received_at",
                    "legacy",
                    "legacy_order",
                )
            )
        ).subquery()
    return latest_replay_versions(rows)


def archive_replay_metadata(
    retained: tuple[Select, ...],
    native_filter: ColumnElement[bool] | None = None,
    *,
    target: tuple[Literal["native", "legacy"], str] | None = None,
    events: Callable[[CTE], Subquery] | None = None,
):
    """Rank the persisted versions of every owner without reading native bodies.

    With a target (store, version ID) only that version's identity is ranked: the identity is
    read from the target's own store, then its versions are ranked across every store. A record
    of another store that merely shares the UUID names a different identity and is not ranked.
    Every ranking window partitions by owner and identity, so its winner is the same as in the
    full ranking.
    events, when given, returns the versions with each version's event attached.
    """
    table = PluginRecord.__table__.c
    native = select(
        table.id,
        table.plugin_id,
        table.kind.label("raw_kind"),
        table.channel,
        table.source_key,
        table.content_hash,
        table.received_at,
        table.source_start_time,
        table.source_end_time,
        table.source_timezone,
        literal(False).label("legacy"),
        cast(literal(None), BigInteger).label("legacy_order"),
        cast(table.id, Text).label("reference"),
        literal(True).label("verified"),
        literal(None, Text).label("legacy_table"),
    )
    if native_filter is not None:
        native = native.where(native_filter)
    if target is not None:
        # Retained relations prove their digests once; the native store is reached by index.
        sources = [
            native.subquery(),
            *(
                statement.cte(f"p11_plugin_retained_{index}").prefix_with("MATERIALIZED")
                for index, statement in enumerate(retained)
            ),
        ]
        names = ("plugin_id", "raw_kind", "channel", "source_key")
        store, identifier = target
        legacy = store == "legacy"
        identity = (
            union_all(
                *(
                    select(*(rows.c[name] for name in names)).where(
                        rows.c.id == identifier, rows.c.legacy == literal(legacy)
                    )
                    for rows in sources
                )
            )
            .cte("p11_plugin_target_identity")
            .prefix_with("MATERIALIZED")
        )
        native, *retained_list = (
            select(rows).where(
                tuple_(*(rows.c[name] for name in names)).in_(
                    select(*(identity.c[name] for name in names))
                )
            )
            for rows in sources
        )
        retained = tuple(retained_list)
    versions = (
        union_all(native, *retained).cte("p11_plugin_versions")
        if retained
        else (native.cte("p11_plugin_versions"))
    )
    ranking: CTE | Subquery = versions if events is None else events(versions)
    return versions, latest_replay_versions(ranking).select().cte("p11_plugin_winners")


def latest_replay_versions(rows: Subquery | CTE):
    group = (rows.c.raw_kind, rows.c.channel, rows.c.source_key)
    owner = ("plugin_id",) if "plugin_id" in rows.c else ()
    by_version = select(
        rows,
        func.row_number()
        .over(
            partition_by=(*(rows.c[name] for name in owner), *group, rows.c.content_hash),
            order_by=(rows.c.legacy.desc(), rows.c.received_at, rows.c.legacy_order, rows.c.id),
        )
        .label("version_rank"),
    ).subquery()
    by_store = (
        select(
            by_version,
            func.row_number()
            .over(
                partition_by=(
                    *(by_version.c[name] for name in owner),
                    by_version.c.raw_kind,
                    by_version.c.channel,
                    by_version.c.source_key,
                    by_version.c.legacy,
                ),
                order_by=(
                    by_version.c.legacy_order.desc().nulls_last(),
                    by_version.c.received_at.desc(),
                    by_version.c.content_hash.desc(),
                ),
            )
            .label("store_rank"),
        )
        .where(by_version.c.version_rank == 1)
        .subquery()
    )
    # The retired archive used only its numeric ID to select the latest version.
    # Receipt times compare the winners across stores, where IDs are incomparable.
    received = by_store.c.received_at.desc()
    if owner:
        received = received.nulls_last()
    by_latest = (
        select(
            by_store,
            func.row_number()
            .over(
                partition_by=(
                    *(by_store.c[name] for name in owner),
                    by_store.c.raw_kind,
                    by_store.c.channel,
                    by_store.c.source_key,
                ),
                order_by=(
                    received,
                    by_store.c.legacy_order.desc().nulls_last(),
                    by_store.c.content_hash.desc(),
                ),
            )
            .label("latest_rank"),
        )
        .where(by_store.c.store_rank == 1)
        .subquery()
    )
    return select(by_latest).where(by_latest.c.latest_rank == 1).subquery()


def replay_record(
    row: RowMapping, binding: LegacySourceBinding, kind: str
) -> tuple[ArchivedRecord, int]:
    # Only a legacy relation can lack a body (plugin_records.body is NOT NULL): no record.
    if row["body"] is None:
        raise PluginArchiveError("archive_legacy_record_integrity")
    # Bound the raw JSON before decoding and charge the full serialized envelope afterward.
    device = row["device"] or ""
    if len(row["body"]) + len(device) > BATCH_BYTES:
        raise PluginArchiveError("archive_replay_record_limit")
    body = None
    if row["legacy"]:
        # The stored text is read once, the strict way, and checked against the retained digest
        # before the record is built from that same value.
        body = stored_body(row["body"])
        if body is READER_LIMIT:
            raise PluginArchiveError("archive_replay_record_limit")
        verify_record_digest(body, row["content_hash"])
    try:
        result = archive_record(row, binding, kind, body=body)
        envelope = canonical_json(result)
    except RecursionError:
        # Nesting past what this reader decodes or encodes: a limit, not a damaged record.
        raise PluginArchiveError("archive_replay_record_limit") from None
    size = max(4 * len(row["body"]), len(envelope.encode("utf-8")) + 2)
    if size > BATCH_BYTES:
        raise PluginArchiveError("archive_replay_record_limit")
    return result, size


def archive_record(
    row: RowMapping, binding: LegacySourceBinding, kind: str, *, body: object = None
) -> ArchivedRecord:
    """``body``: the already verified value of a legacy record's stored text."""
    result: ArchivedRecord = {
        "record_id": row["id"],
        "kind": kind,
        "key": row["source_key"],
        "content_hash": row["content_hash"],
        "body": typed(JsonValue, json.loads(row["body"]) if body is None else body),
        "channel": row["channel"],
        "source": binding.source_code,
        "provider": binding.provider,
    }
    if row["source_name"] is not None:
        result["source_name"] = row["source_name"]
    if row["source_timezone"] is not None:
        result["source_timezone"] = row["source_timezone"]
    if row["device"] is not None:
        device = {"name": row["device"]} if row["legacy"] else json.loads(row["device"])
        if device is not None:
            result["device"] = device
    if row["start_time"] is not None:
        result["start_time"] = time_text(row["start_time"])
    if row["end_time"] is not None:
        result["end_time"] = time_text(row["end_time"])
    if row["payload_id"] is not None:
        result["payload_id"] = row["payload_id"]
    return result
