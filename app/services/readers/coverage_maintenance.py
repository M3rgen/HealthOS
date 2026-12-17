"""Fill and repair the coverage hour cells in the derived-refresh job; never in a request.

Every build is one REPEATABLE READ transaction that reads the dirty hours and the archive and
writes the cells from that one snapshot (app/models/coverage_projection.py). It deletes only
the dirty rows its snapshot saw: a write committed after the snapshot left its own dirty row
(app/models/coverage_invalidation.py), which stays, so its hour is rebuilt by a later run.
Writers append dirty rows under their own transaction id and lock nothing the builder writes;
the builder takes a try-lock so that two builders never run at once, and gives up otherwise.

Repair rebuilds the newest dirty known hours first. The fill runs per type, newest hours first,
one chunk of about a day per transaction, within a time budget per job run, and resumes at the
committed cursor; a type's hours older than its cursor are the fill's, never repair's.
"""

import logging
import time
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    Text,
    and_,
    cast,
    delete,
    func,
    literal,
    literal_column,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.contracts import SessionFactory
from app.db.dialect import database, database_operation, dialect_insert
from app.db.postgres import BIGINT_LOCKS
from app.models.coverage_projection import (
    FIRST_SQL,
    PAST_LAST_SQL,
    CoverageDirty,
    CoverageHour,
    CoverageProjectionState,
    CoverageSource,
    hour_of,
    projected,
    record_classes,
)
from app.models.state import RawHealthData

logger = logging.getLogger(__name__)
COVERAGE_LOCK = BIGINT_LOCKS["coverage_projection"]
HOUR = timedelta(hours=1)
# A fill chunk's hours: halved after a chunk that took over half the budget, doubled after
# one under an eighth, per type (recent hours are scattered on disk, old ones packed together).
CHUNK = timedelta(hours=6)
CHUNKS = (timedelta(hours=1), timedelta(days=8))
_spans: dict[str, timedelta] = {}
# (type, hour) pairs per repair transaction, newest first.
REPAIR_BATCH = 720
# Seconds of fill per job run (every five minutes): the disk stays mostly the requests'.
FILL_SECONDS = 20.0
LOCK_WAIT = "2s"
_FIRST = datetime.min.replace(tzinfo=UTC)
_LAST = datetime.max.replace(tzinfo=UTC)
Range = tuple[datetime | None, datetime | None]


@database_operation
async def available(session: AsyncSession) -> bool:
    """Cells exist on PostgreSQL only (their triggers do)."""
    return True


def _shift(moment: datetime, delta: timedelta) -> datetime:
    try:
        return moment + delta
    except OverflowError:
        return _LAST if delta > timedelta(0) else _FIRST


def utc_hour(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def runs(buckets: Iterable[datetime]) -> list[tuple[datetime, datetime]]:
    """Consecutive hours as [first, after last) ranges, one index range each."""
    ranges: list[tuple[datetime, datetime]] = []
    for bucket in sorted(buckets):
        if ranges and ranges[-1][1] == bucket:
            ranges[-1] = (ranges[-1][0], _shift(bucket, HOUR))
        else:
            ranges.append((bucket, _shift(bucket, HOUR)))
    return ranges


def _within(column: Any, ranges: Iterable[Range]):
    parts = []
    for lo, hi in ranges:
        bounds = []
        if lo is not None:
            bounds.append(column >= lo)
        if hi is not None:
            bounds.append(column < hi)
        parts.append(and_(*bounds) if bounds else literal(True))
    return or_(*parts)


def source_digest(source: Any):
    """The digest a source is filed under: SHA-256 of its jsonb text, a missing source (SQL
    NULL) as the empty text, so a JSON null and a missing source stay apart."""
    return func.encode(
        func.sha256(func.convert_to(func.coalesce(source, ""), literal_column("'UTF8'"))),
        literal_column("'hex'"),
    )


async def dictionary_mismatch(session: AsyncSession) -> bool:
    """Whether some dictionary entry, used by a cell or not, is filed under a digest its own
    stored source does not give (the fill writes each entry from the source text it digests;
    an entry no current cell uses stays valid, as a retired source must). A missing source is
    stored as JSON null under the empty text's digest, as ``_rebuild`` writes it."""
    entry = CoverageSource
    text = cast(entry.source, Text)
    missing = and_(func.coalesce(text, "null") == "null", entry.digest == source_digest(None))
    wrong = select(1).where(entry.digest != source_digest(text), ~missing).limit(1)
    return bool(await session.scalar(wrong))


def cells(data_type: str, ranges: Iterable[Range]):
    """The cells of ``data_type`` for raw starts in ``ranges``: (hour, digest, source text,
    earliest counted start, counted, quarantined, source-deleted, superseded).

    The classes are the coverage exclusions' (``record_classes``) on the same rows the raw
    reader selects; the source is grouped by its jsonb text, the key it decodes from.
    """
    raw = RawHealthData
    start = raw.source_start_time
    counted, quarantined, deleted, held = record_classes(raw, data_type)
    source = cast(raw.raw_json.op("->", return_type=JSONB)("dataSource"), Text)
    digest = source_digest(source)
    bucket = hour_of(start)
    return (
        select(
            bucket.label("bucket"),
            digest.label("digest"),
            source.label("source"),
            func.min(start).filter(counted).label("first_counted"),
            func.count().filter(counted).label("counted"),
            func.count().filter(quarantined).label("quarantined"),
            func.count().filter(deleted).label("source_deleted"),
            func.count().filter(held).label("superseded"),
        )
        .where(
            raw.data_type == data_type,
            start >= literal_column(FIRST_SQL),
            start < literal_column(PAST_LAST_SQL),
            _within(start, ranges),
        )
        .group_by(bucket, source)
    )


async def _begin(session: AsyncSession) -> bool:
    """A REPEATABLE READ snapshot holding the builder lock; False when another builder runs."""
    await database(session).control(
        session, text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    )
    await database(session).control(session, text(f"SET LOCAL lock_timeout = '{LOCK_WAIT}'"))
    return bool(await session.scalar(text(f"SELECT pg_try_advisory_xact_lock({COVERAGE_LOCK})")))


async def _rebuild(session: AsyncSession, data_type: str, ranges: list[Range]) -> int:
    """Rewrite the cells of ``ranges`` from this snapshot and clear their dirty rows."""
    hours = _within(CoverageHour.bucket, ranges)
    await session.execute(
        update(CoverageHour)
        .where(CoverageHour.data_type == data_type, hours)
        .values(first_counted=None, counted=0, quarantined=0, source_deleted=0, superseded=0)
    )
    found = (await session.execute(cells(data_type, ranges))).all()
    sources = {row.digest: row.source for row in found}
    if sources:
        await session.execute(
            dialect_insert(session, CoverageSource)
            .values(
                [
                    {
                        "digest": digest,
                        # The stored text itself: jsonb of its own text is the same jsonb.
                        "source": None if text_ is None else cast(literal(text_, Text), JSONB),
                    }
                    for digest, text_ in sorted(sources.items())
                ]
            )
            .on_conflict_do_nothing()
        )
    if found:
        insert = dialect_insert(session, CoverageHour).values(
            [
                {
                    "data_type": data_type,
                    "bucket": row.bucket,
                    "source_digest": row.digest,
                    "first_counted": row.first_counted,
                    "counted": row.counted,
                    "quarantined": row.quarantined,
                    "source_deleted": row.source_deleted,
                    "superseded": row.superseded,
                }
                for row in found
            ]
        )
        await session.execute(
            insert.on_conflict_do_update(
                index_elements=[
                    CoverageHour.data_type,
                    CoverageHour.bucket,
                    CoverageHour.source_digest,
                ],
                set_={
                    column: insert.excluded[column]
                    for column in (
                        "first_counted",
                        "counted",
                        "quarantined",
                        "source_deleted",
                        "superseded",
                    )
                },
            )
        )
    # Only the rows this snapshot saw: a later writer's row keeps its hour dirty.
    await session.execute(
        delete(CoverageDirty).where(
            CoverageDirty.data_type == data_type, _within(CoverageDirty.bucket, ranges)
        )
    )
    return len(found)


async def _repair(sessions: SessionFactory, limit: int) -> int | None:
    """Rebuild the newest dirty known hours; the hours rebuilt, None when locked out."""
    async with sessions.begin() as session:
        if not await _begin(session):
            return None
        states = {
            row.data_type: row
            for row in (await session.execute(select(CoverageProjectionState))).scalars()
        }
        known = [
            and_(
                CoverageDirty.data_type == name,
                literal(True) if state.ready else CoverageDirty.bucket >= state.filled_from,
            )
            for name, state in states.items()
            if state.ready or state.filled_from is not None
        ]
        if not known:
            return 0
        found = await session.execute(
            select(CoverageDirty.data_type, CoverageDirty.bucket)
            .where(or_(*known))
            .group_by(CoverageDirty.data_type, CoverageDirty.bucket)
            # Newest first: the report reads recent hours; an old backlog waits.
            .order_by(CoverageDirty.bucket.desc(), CoverageDirty.data_type)
            .limit(limit)
        )
        hours: dict[str, list[datetime]] = defaultdict(list)
        for data_type, bucket in found.all():
            hours[data_type].append(bucket)
        for data_type, buckets in sorted(hours.items()):
            await _rebuild(session, data_type, list(runs(buckets)))
        return sum(len(buckets) for buckets in hours.values())


def effective_hours(data_type: str):
    """The hours of ``data_type`` whose raw rows give a reader at least one cell with a
    record in any class (what the proof counts as an effective hour), in hour order."""
    found = cells(data_type, [(None, None)]).subquery()
    total = found.c.counted + found.c.quarantined + found.c.source_deleted + found.c.superseded
    return (
        select(found.c.bucket)
        .group_by(found.c.bucket)
        .having(func.sum(total) > 0)
        .order_by(found.c.bucket)
    )


async def projected_types(session: AsyncSession) -> list[str]:
    """Every projected data type the archive holds."""
    return await _types(session)


async def _types(session: AsyncSession) -> list[str]:
    """Every projected data type the archive holds, by one index descent each."""
    raw = RawHealthData
    first = select(func.min(raw.data_type).label("name")).cte("names", recursive=True)
    following = select(
        select(func.min(raw.data_type))
        .where(raw.data_type > first.c.name)
        .scalar_subquery()
        .label("name")
    ).where(first.c.name.is_not(None))
    names = first.union_all(following)
    found = await session.scalars(select(names.c.name).where(names.c.name.is_not(None)))
    return [name for name in found if projected(name)]


async def _newest_start(
    session: AsyncSession, data_type: str, before: datetime | None
) -> datetime | None:
    """The latest start in the years 1-9999 of a ``data_type`` row before ``before``."""
    start = RawHealthData.source_start_time
    query = select(func.max(start)).where(
        RawHealthData.data_type == data_type,
        start >= literal_column(FIRST_SQL),
        start < literal_column(PAST_LAST_SQL),
    )
    if before is not None:
        query = query.where(start < before)
    return await session.scalar(query)


async def _fill_once(sessions: SessionFactory) -> bool | None:
    """One chunk of the type with the newest unfilled hours; True when more remains, None
    when locked out."""
    async with sessions.begin() as session:
        if not await _begin(session):
            return None
        states = {
            row.data_type: row
            for row in (await session.execute(select(CoverageProjectionState))).scalars()
        }
        pending: list[tuple[datetime | None, str]] = []
        for name in await _types(session):
            state = states.get(name)
            if state is not None and state.ready:
                continue
            cursor = state.filled_from if state is not None else None
            pending.append((await _newest_start(session, name, cursor), name))
        if not pending:
            return False
        # The newest unfilled hours of any type first: recent windows become readable first.
        newest, data_type = max(pending, key=lambda item: (item[0] or _FIRST, item[1]))
        state = states.get(data_type)
        cursor = state.filled_from if state is not None else None
        # The span of hours up to the newest unfilled start's, and every hour from there to
        # the cursor (they hold no row); none below the newest: every hour is known.
        span = _spans.get(data_type, CHUNK)
        lo = None if newest is None else _shift(utc_hour(newest), HOUR - span)
        began = time.monotonic()
        await _rebuild(session, data_type, [(lo, cursor)])
        _spans[data_type] = _next_span(span, time.monotonic() - began)
        await session.execute(
            dialect_insert(session, CoverageProjectionState)
            .values(data_type=data_type)
            .on_conflict_do_nothing()
        )
        await session.execute(
            update(CoverageProjectionState)
            .where(CoverageProjectionState.data_type == data_type)
            .values(filled_from=lo, ready=lo is None)
        )
        return len(pending) > 1 or lo is not None


def _next_span(span: timedelta, seconds: float) -> timedelta:
    if seconds > FILL_SECONDS / 2:
        span = span // 2
    elif seconds < FILL_SECONDS / 8:
        span = span * 2
    # Whole hours: a cursor always lies on an hour.
    span = timedelta(hours=max(1, round(span / HOUR)))
    return min(max(span, CHUNKS[0]), CHUNKS[1])


async def refresh_coverage_hours(
    sessions: SessionFactory, *, limit: int = REPAIR_BATCH, budget: float = FILL_SECONDS
) -> int:
    """Repair dirty hours, then fill one chunk and more for about ``budget`` seconds; returns
    the hours repaired.

    A failure is logged by type only (it may quote no value) and leaves its hours dirty or
    unfilled: their reads use raw data, and the derived refresh still runs.
    """
    if not 1 <= limit <= 10_000:
        raise ValueError("Saat sınırı 1–10000 arasında olmalı.")
    async with sessions() as session:
        if not await available(session):
            return 0
    repaired = 0
    try:
        deadline = time.monotonic() + budget
        while (done := await _repair(sessions, limit)) and time.monotonic() < deadline:
            repaired += done
            if done < limit:
                break
        # At least one chunk per run, then more while the budget lasts.
        while await _fill_once(sessions) and time.monotonic() < deadline:
            pass
    except Exception as exc:
        logger.warning("Coverage hour refresh failed: %s", type(exc).__name__)
    return repaired


async def fill_is_ready(sessions: SessionFactory, data_type: str) -> bool:
    async with sessions() as session:
        return bool(
            await session.scalar(
                select(CoverageProjectionState.ready).where(
                    CoverageProjectionState.data_type == data_type
                )
            )
        )
