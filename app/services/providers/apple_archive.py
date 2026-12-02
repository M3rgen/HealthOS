"""Write Apple Health records into the raw archive (app/models/apple.py).

``write_records`` stores each record version once (unique ``(channel, kind, key,
body_sha256)``), returns the versions that were new and keeps ``apple_sources`` current;
``store_payload`` keeps a Health Auto Export request body once per SHA-256; the
``*_import`` helpers keep the bookkeeping row of an upload, CLI import or receiver request.
Nothing here deletes or rewrites an archived record; the caller commits.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import Select, String, Table, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.expression import Exists

from app.apple.records import HAE, HAE_METRIC, HAE_WORKOUT, WORKOUT, AppleRecord, clip, device_name
from app.core.timeutil import as_utc
from app.db.dialect import dialect_insert
from app.models.apple import AppleImport, ApplePayload, AppleRawRecord, AppleSource

BATCH = 500
RUNNING, DONE, FAILED = "running", "done", "failed"
# Health Auto Export's descriptive request headers kept with a body (never Authorization).
KEPT_HEADERS = (
    "automation-name",
    "automation-id",
    "automation-aggregation",
    "automation-period",
    "session-id",
    "content-type",
    "user-agent",
)


def kept_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """The descriptive headers of a receiver request, each cut to 255 characters."""
    lowered = {name.lower(): value for name, value in headers.items()}
    return {name: lowered[name][:255] for name in KEPT_HEADERS if name in lowered}


def has_receiver_receipt(payload_id: int | InstrumentedAttribute[int]) -> Exists:
    key = str(payload_id) if isinstance(payload_id, int) else payload_id.cast(String)
    return (
        select(AppleImport.id)
        .where(
            AppleImport.channel == HAE,
            AppleImport.origin == "receiver",
            AppleImport.status.in_((DONE, FAILED)),
            AppleImport.summary["payload_id"].as_string().cast(String) == key,
        )
        .correlate(ApplePayload)
        .exists()
    )


def pending_receiver_payloads() -> Select[int]:
    return select(ApplePayload.id).where(
        ApplePayload.channel == HAE, ~has_receiver_receipt(ApplePayload.id)
    )


async def store_payload(
    session: AsyncSession,
    body: bytes,
    headers: Mapping[str, str],
    *,
    channel: str = "hae",
    now: datetime | None = None,
) -> tuple[int, bool]:
    """The id of the payload row holding ``body`` and whether this call stored it (a body
    received before is not stored again).

    "Stored" comes from the insert itself (``RETURNING``), never from a later look-up: when
    two transactions insert the same body at once, PostgreSQL makes the second wait for the
    first; if the first commits, the second inserts nothing and reports a duplicate (the
    first one's row is left as it is); if it rolls back, the second stores the body."""
    digest = hashlib.sha256(body).hexdigest()
    found = await session.scalar(select(ApplePayload.id).where(ApplePayload.body_sha256 == digest))
    if found is not None:
        return found, False
    statement = (
        dialect_insert(session, ApplePayload.__table__)
        .on_conflict_do_nothing(index_elements=["body_sha256"])
        .returning(ApplePayload.__table__.c.id)
    )
    inserted = await session.scalar(
        statement,
        {
            "received_at": now or datetime.now(UTC),
            "channel": channel,
            "headers": kept_headers(headers),
            "body": body,
            "body_sha256": digest,
            "body_size": len(body),
        },
    )
    if inserted is not None:
        return inserted, True
    existing = await session.scalar(
        select(ApplePayload.id).where(ApplePayload.body_sha256 == digest)
    )
    if existing is None:
        raise RuntimeError("an Apple payload neither inserted nor found by its digest")
    return existing, False


async def write_records(
    session: AsyncSession,
    records: Iterable[AppleRecord],
    *,
    payload_id: int | None = None,
    import_id: int | None = None,
    now: datetime | None = None,
) -> list[AppleRecord]:
    """Return versions inserted by this transaction in input order, once per version.

    The same returned versions advance the source counters. The caller commits the
    raw rows and counters together and retries the whole transaction on a database
    deadlock or serialization failure.
    """
    now = now or datetime.now(UTC)
    unique: dict[tuple[str, str, str, str], AppleRecord] = {}
    for item in records:
        unique.setdefault((item.channel, item.kind, item.key, item.digest), item)
    if not unique:
        return []
    table = AppleRawRecord.__table__
    identity_columns = [table.c[name] for name in ("channel", "kind", "key", "body_sha256")]
    statement = (
        dialect_insert(session, table)
        .on_conflict_do_nothing(index_elements=identity_columns)
        .returning(*identity_columns)
    )
    items = list(unique.values())
    inserted = set()
    for offset in range(0, len(items), BATCH):
        rows = [
            _archive_values(item, payload_id, import_id, now)
            for item in items[offset : offset + BATCH]
        ]
        for row in await session.execute(statement, rows):
            inserted.add((row.channel, row.kind, row.key, row.body_sha256))
    new = [item for identity, item in unique.items() if identity in inserted]
    await note_sources(session, new, now)
    return new


def _archive_values(
    item: AppleRecord, payload_id: int | None, import_id: int | None, now: datetime
) -> dict[str, Any]:
    return {
        "channel": item.channel,
        "kind": item.kind,
        "type": item.type[:128],
        "key": item.key,
        "body": item.body,
        "body_sha256": item.digest,
        "source_name": clip(item.source_name),
        "device": clip(item.device),
        "start_time": item.start,
        "end_time": item.end,
        "payload_id": payload_id,
        "import_id": import_id,
        "first_seen_at": now,
    }


@dataclass
class _SourceBatch:
    device: str | None = None
    last_data_at: datetime | None = None
    data_types: set[str] = field(default_factory=set)
    channels: set[str] = field(default_factory=set)
    records: int = 0


async def note_sources(
    session: AsyncSession, records: Sequence[AppleRecord], now: datetime
) -> None:
    """Count each supplied new version once and merge metadata under a row lock.

    A concurrent first insert waits on the source key. Under READ COMMITTED the
    next statement then reads and locks the committed row before merging. The
    caller keeps this in the archive transaction and retries the whole transaction
    on a database deadlock or serialization failure.
    """
    seen: dict[str, _SourceBatch] = {}
    for item in records:
        name = clip(item.source_name)
        if name is None:
            continue
        entry = seen.setdefault(name, _SourceBatch())
        entry.device = clip(item.device) or entry.device
        moment = item.end or item.start
        if moment is not None and (entry.last_data_at is None or moment > entry.last_data_at):
            entry.last_data_at = moment
        entry.data_types.add(item.type[:128])
        entry.channels.add(item.channel)
        entry.records += 1
    for name, entry in sorted(seen.items()):
        await _merge_source(session, name, entry, now)


async def _merge_source(
    session: AsyncSession, name: str, entry: _SourceBatch, now: datetime
) -> None:
    table = cast(Table, AppleSource.__table__)
    inserted = await session.scalar(
        dialect_insert(session, table)
        .values(
            source_name=name,
            device=entry.device,
            first_seen_at=now,
            last_seen_at=now,
            last_data_at=entry.last_data_at,
            data_types=sorted(entry.data_types),
            channels=sorted(entry.channels),
            records=entry.records,
        )
        .on_conflict_do_nothing(index_elements=[table.c.source_name])
        .returning(table.c.source_name)
    )
    if inserted is not None:
        return
    source = table.c.source_name == name
    row = (await session.execute(select(table).where(source).with_for_update())).one()
    last_seen = as_utc(row.last_seen_at)
    last_data = as_utc(row.last_data_at) if row.last_data_at is not None else None
    if entry.last_data_at is not None and (last_data is None or entry.last_data_at > last_data):
        last_data = entry.last_data_at
    device = entry.device if entry.device and (not row.device or now >= last_seen) else row.device
    await session.execute(
        update(table)
        .where(source)
        .values(
            device=device,
            first_seen_at=min(now, as_utc(row.first_seen_at)),
            last_seen_at=max(now, last_seen),
            last_data_at=last_data,
            data_types=sorted(entry.data_types.union(row.data_types)),
            channels=sorted(entry.channels.union(row.channels)),
            records=row.records + entry.records,
        )
    )


def record_from_row(row: AppleRawRecord) -> AppleRecord:
    """The archived version as an ``AppleRecord`` (for normalizing the archive again)."""
    body = row.body if isinstance(row.body, dict) else {"value": row.body}
    record_type, source, device = _raw_descriptors(row.kind, body)
    return AppleRecord(
        channel=row.channel,
        kind=row.kind,
        type=record_type
        if isinstance(record_type, str) and record_type[:128] == row.type
        else row.type,
        key=row.key,
        body=body,
        start=as_utc(row.start_time) if row.start_time is not None else None,
        end=as_utc(row.end_time) if row.end_time is not None else None,
        source_name=_restore_text(row.source_name, source),
        device=_restore_text(row.device, device),
        digest=row.body_sha256,
    )


def _restore_text(indexed: str | None, raw: object) -> str | None:
    # The body retains the complete parser input; the indexed column is clipped.
    return raw if isinstance(raw, str) and clip(raw) == indexed else indexed


def _raw_descriptors(kind: str, body: dict) -> tuple[object, object, object]:
    if kind == HAE_METRIC:
        point = body.get("point")
        source = point.get("source") if isinstance(point, dict) else None
        return body.get("metric"), source, None
    if kind == HAE_WORKOUT:
        workout = body.get("workout")
        if isinstance(workout, dict):
            source = workout.get("source")
            return (
                workout.get("name"),
                source.get("name") if isinstance(source, dict) else source,
                None,
            )
        return None, None, None
    type_field = "workoutActivityType" if kind == WORKOUT else "type"
    return body.get(type_field), body.get("sourceName"), device_name(body.get("device"))


# -- import bookkeeping ---------------------------------------------------------------------


async def start_import(
    session: AsyncSession,
    *,
    channel: str,
    origin: str,
    filename: str | None = None,
    now: datetime | None = None,
) -> int:
    """A new ``running`` import row; returns its id (flushed, not committed)."""
    item = AppleImport(
        channel=channel,
        origin=origin,
        status=RUNNING,
        filename=clip(filename),
        started_at=now or datetime.now(UTC),
        bytes_read=0,
        records_read=0,
        records_new=0,
        rows_written=0,
        summary={},
    )
    session.add(item)
    await session.flush()
    return item.id


async def update_import(session: AsyncSession, import_id: int, **values: Any) -> None:
    """Set progress fields of an import row (``bytes_read``, ``records_read``, ...)."""
    await session.execute(
        update(AppleImport)
        .where(AppleImport.id == import_id)
        .values(**values, updated_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )


async def finish_import(
    session: AsyncSession,
    import_id: int,
    *,
    error: str | None = None,
    now: datetime | None = None,
    **values: Any,
) -> None:
    """Mark an import ``done`` (or ``failed`` with ``error``, cut to 2000 characters)."""
    await update_import(
        session,
        import_id,
        status=FAILED if error else DONE,
        error=error[:2000] if error else None,
        finished_at=now or datetime.now(UTC),
        **values,
    )


def import_as_dict(item: AppleImport) -> dict[str, Any]:
    """The status shape of an import row (no record content)."""

    def stamp(value: datetime | None) -> str | None:
        return as_utc(value).isoformat() if value is not None else None

    return {
        "id": item.id,
        "channel": item.channel,
        "origin": item.origin,
        "status": item.status,
        "filename": item.filename,
        "started_at": stamp(item.started_at),
        "finished_at": stamp(item.finished_at),
        "bytes_read": item.bytes_read,
        "records_read": item.records_read,
        "records_new": item.records_new,
        "rows_written": item.rows_written,
        "export_date": stamp(item.export_date),
        "error": item.error,
        "summary": item.summary or {},
    }
