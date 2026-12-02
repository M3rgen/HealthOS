"""Write Apple Health projections into the shared normalized tables.

Every row uses the APPLE provider and an apple_record_key. Imports normalize
the versions they just archived. Replays page through the newest raw version
of each key. Both operations leave transaction control to the caller.
"""

import logging
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from decimal import Decimal, DecimalException
from typing import Any, cast

from sqlalchemy import Table, and_, exists, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.apple.records import AppleRecord
from app.core.ingestion_stats import NormalizeStats
from app.core.logging import event
from app.core.providers import APPLE
from app.core.timeutil import as_utc
from app.db.dialect import dialect_insert
from app.models.apple import AppleRawRecord

from .apple_archive import record_from_row
from .apple_normalize_rows import Model, Row, candidate_rows, short_type, target_of
from .apple_normalize_validation import RejectedRow, prepare_row
from .apple_normalize_values import (
    ASLEEP_STAGES,
    NIGHT,
    celsius,
    channel_of,
    convert,
    offset_of,
    percent,
    sleep_stage,
)
from .apple_projection_sets import remove_obsolete

__all__ = [
    "ASLEEP_STAGES",
    "NIGHT",
    "build_rows",
    "celsius",
    "channel_of",
    "convert",
    "normalize_archive",
    "normalize_records",
    "offset_of",
    "percent",
    "prepare_record",
    "rows_for_record",
    "short_type",
    "sleep_stage",
    "target_of",
    "write_rows",
]

logger = logging.getLogger(__name__)
_SKIP_COMPARE = {"id", "created_at", "updated_at", "is_quarantined", "quarantine_reason"}


def prepare_record(record: AppleRecord) -> tuple[list[Row], tuple[str, ...]]:
    """Return validated rows and value-free reasons for discarded records or parts."""
    try:
        candidates = candidate_rows(record)
    except (DecimalException, OverflowError):
        return [], ("unrepresentable_measurement",)
    except RejectedRow as exc:
        return [], (str(exc),)
    if not candidates:
        return [], ("no_projection",)
    rows = []
    reasons = []
    for model, values in candidates:
        try:
            rows.append((model, prepare_row(model, values)))
        except RejectedRow as exc:
            reasons.append(str(exc))
    return rows, tuple(reasons)


def rows_for_record(record: AppleRecord) -> list[Row]:
    """Rows of a record that satisfy the core projection contract."""
    return prepare_record(record)[0]


def build_rows(records: Iterable[AppleRecord]) -> tuple[dict[Model, list[dict[str, Any]]], int]:
    """Group rows by model and count each rejected candidate or unmapped record."""
    rows: dict[Model, list[dict[str, Any]]] = {}
    skipped = 0
    for record in records:
        prepared, reasons = prepare_record(record)
        skipped += len(reasons)
        for model, values in prepared:
            rows.setdefault(model, []).append(values)
    return rows, skipped


def _comparable(value: Any) -> Any:
    if isinstance(value, datetime):
        return as_utc(value)
    if isinstance(value, Decimal):
        return value.normalize()
    return value


def _row_key(row: dict[str, Any], identity: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(row[column] for column in identity)


async def _existing_rows(
    session: AsyncSession, table: Table, identity: tuple[str, ...], keys: list[tuple[str, ...]]
) -> dict[tuple[str, ...], dict[str, Any]]:
    columns = [column for column in table.columns if column.name not in _SKIP_COMPARE]
    key_columns = [table.c[name] for name in identity]
    found: dict[tuple[str, ...], dict[str, Any]] = {}
    for offset in range(0, len(keys), 1000):
        block = keys[offset : offset + 1000]
        match = (
            key_columns[0].in_([key[0] for key in block])
            if len(identity) == 1
            else tuple_(*key_columns).in_(block)
        )
        result = await session.execute(select(table.c.id, *columns).where(match))
        for current in result.mappings():
            row = dict(current)
            found[_row_key(row, identity)] = row
    return found


async def write_rows(
    session: AsyncSession, model: Model, rows: list[dict[str, Any]]
) -> tuple[int, int, int]:
    """Write prepared Apple rows; return the inserted, updated and unchanged counts."""
    if any(row["provider"] != APPLE for row in rows):
        raise ValueError("Apple normalization requires Apple rows")
    table = cast(Table, model.__table__)
    identity = (
        ("data_type", "google_data_point_id")
        if "data_type" in table.c
        else ("google_data_point_id",)
    )
    unique = {_row_key(row, identity): row for row in rows}
    keys = sorted(unique)
    existing = await _existing_rows(session, table, identity, keys)
    inserts = []
    updated = 0
    now = datetime.now(UTC)
    for key in keys:
        row = unique[key]
        current = existing.get(key)
        if current is None:
            inserts.append(row)
        elif current["provider"] == APPLE:
            changed = {
                name: value
                for name, value in row.items()
                if name in current and _comparable(current[name]) != _comparable(value)
            }
            if changed:
                changed_id = await session.scalar(
                    update(table)
                    .where(table.c.id == current["id"], table.c.provider == APPLE)
                    .values(**changed, updated_at=now)
                    .returning(table.c.id)
                )
                updated += int(changed_id is not None)
    inserted = 0
    if inserts:
        statement = (
            dialect_insert(session, table)
            .on_conflict_do_nothing(index_elements=identity)
            .returning(table.c.id)
        )
        for offset in range(0, len(inserts), 1000):
            inserted += len(
                (await session.scalars(statement, inserts[offset : offset + 1000])).all()
            )
    return inserted, updated, len(unique) - inserted - updated


async def normalize_records(
    session: AsyncSession, records: Sequence[AppleRecord]
) -> NormalizeStats:
    """Normalize the given records (several versions of one key: the last one wins) into the
    shared tables; idempotent (see the module docstring). The caller commits."""
    latest: dict[tuple[str, str, str], AppleRecord] = {}
    for record in records:
        latest[(record.channel, record.kind, record.key)] = record
    rows, skipped = build_rows(latest.values())
    await remove_obsolete(session, latest.values(), rows)
    stats = NormalizeStats(skipped=skipped)
    for model in sorted(rows, key=lambda item: item.__tablename__):
        inserted, updated, unchanged = await write_rows(session, model, rows[model])
        stats.note(model.__tablename__, inserted, updated, unchanged)
    return stats


async def normalize_archive(
    session: AsyncSession,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    channel: str | None = None,
    batch: int = 5000,
) -> NormalizeStats:
    """Normalize the raw archive again: the newest version of every ``(channel, kind, key)``
    (a record with no newer row of its key), optionally only records starting in ``[since,
    until)`` (a record without a start time is then left out) and of one channel. Reads in
    pages of ``batch`` rows by id, never the whole archive at once; idempotent."""
    if batch <= 0:
        raise ValueError("Apple normalization batch must be positive")
    newer = aliased(AppleRawRecord)
    newest = ~exists(
        select(newer.id).where(
            and_(
                newer.channel == AppleRawRecord.channel,
                newer.kind == AppleRawRecord.kind,
                newer.key == AppleRawRecord.key,
                newer.id > AppleRawRecord.id,
            )
        )
    )
    filters = [newest]
    if since is not None:
        filters.append(AppleRawRecord.start_time >= since)
    if until is not None:
        filters.append(AppleRawRecord.start_time < until)
    if channel is not None:
        filters.append(AppleRawRecord.channel == channel)
    columns = (
        AppleRawRecord.id,
        AppleRawRecord.channel,
        AppleRawRecord.kind,
        AppleRawRecord.type,
        AppleRawRecord.key,
        AppleRawRecord.body,
        AppleRawRecord.body_sha256,
        AppleRawRecord.source_name,
        AppleRawRecord.device,
        AppleRawRecord.start_time,
        AppleRawRecord.end_time,
    )
    total = NormalizeStats()
    last_id = 0
    pages = 0
    while True:
        found = (
            await session.execute(
                select(*columns)
                .where(*filters, AppleRawRecord.id > last_id)
                .order_by(AppleRawRecord.id)
                .limit(batch)
            )
        ).all()
        if not found:
            break
        last_id = found[-1].id
        records = [
            # A transient row (never added to the session): the identity map stays empty.
            record_from_row(
                AppleRawRecord(
                    channel=row.channel,
                    kind=row.kind,
                    type=row.type,
                    key=row.key,
                    body=row.body,
                    body_sha256=row.body_sha256,
                    source_name=row.source_name,
                    device=row.device,
                    start_time=row.start_time,
                    end_time=row.end_time,
                )
            )
            for row in found
        ]
        total.add(await normalize_records(session, records))
        pages += 1
        if len(found) < batch:
            break
    event(
        logger,
        "APPLE_NORMALIZED",
        channel=channel,
        pages=pages,
        inserted=total.inserted,
        updated=total.updated,
        unchanged=total.unchanged,
        skipped=total.skipped,
    )
    return total
