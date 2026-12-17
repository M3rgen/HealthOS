"""Fill and repair step hour packets in the derived-refresh job; never in a request.

Every build reads in a REPEATABLE READ, READ ONLY snapshot: the packets and the hour
revisions come from the same snapshot, and a short write transaction stores each packet with
the revision it was built from (``write``). A change committed after the snapshot has bumped
its hours, so their packets stay dirty and are rebuilt: no lock is held while the archive is
read. The short write holds the step fence exclusively (writers take it shared,
app/models/step_invalidation.py): a writer bumps hours in its rows' order, a builder writes
them in its own, and without the fence the two could deadlock and abort the writer. The
fence is tried, never queued for, for about ``LOCK_WAIT`` while writers hold it; then the run
gives up and the next one retries. A writer waits at most for that short write.

The fill runs newest hours first, one chunk of about a day per snapshot, within a time budget
per job run, and resumes at the committed cursor. Hours that no step row can touch are
skipped by index lookups, not read. Repair rebuilds the newest dirty hours first.
"""

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta

from sqlalchemy import Text, and_, cast, func, literal, literal_column, select, text, true
from sqlalchemy import union_all as sql_union_all
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import Subquery

from app.db.contracts import SessionFactory
from app.db.dialect import database, database_operation, dialect_insert
from app.models.health import Steps
from app.models.state import RawHealthData
from app.models.step_invalidation import STEP_LOCK
from app.models.step_projection import (
    PACKED_SPAN,
    StepHour,
    StepProjectionState,
    packable,
    touched_hours,
)

from .dashboard_sources import DashboardSources
from .measurement_windows import LONG_STEPS_VALID, raw_interval_window, raw_step_window_parts
from .step_packets import HOUR, METHOD, dirty, sha256_hex, utc_hour

logger = logging.getLogger(__name__)
CHUNK = timedelta(days=1)
REPAIR_BATCH = 48
# Seconds of fill per job run (every five minutes): the disk stays mostly the requests'.
FILL_SECONDS = 20.0
LOCK_WAIT = "2s"
# A writer holding the fence is polled for about LOCK_WAIT (tries x seconds).
FENCE_TRIES = 20
FENCE_WAIT = 0.1
EMPTY = ("[]", hashlib.sha256(b"[]").hexdigest())
_LAST = datetime.max.replace(tzinfo=UTC)
_FIRST = datetime.min.replace(tzinfo=UTC)
_UTC_TEXT = literal_column("""'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"'""")


@database_operation
async def available(session: AsyncSession) -> bool:
    """Packets exist on PostgreSQL only (their triggers do)."""
    return True


def _shift(moment: datetime, delta: timedelta) -> datetime:
    try:
        return moment + delta
    except OverflowError:
        return _LAST if delta > timedelta(0) else _FIRST


def _rows(lo: datetime, hi: datetime):
    """Every packable eligible step row touching an hour of ``[lo, hi)``.

    The eligibility and the window parts are ``read_steps``'s (the same index ranges, gated
    on the long steps' index), plus the rows that end at or before ``lo`` and start in the
    range: their only hour is the start's.
    """
    raw = aliased(RawHealthData)
    query = (
        select(
            raw.id.label("id"),
            raw.google_data_point_id.label("key"),
            raw.source_start_time.label("s"),
            raw.source_end_time.label("e"),
            raw.raw_json.label("doc"),
        )
        .select_from(Steps)
        .join(
            raw,
            and_(raw.data_type == "steps", raw.google_data_point_id == Steps.google_data_point_id),
        )
        .where(
            Steps.is_quarantined.is_(False),
            DashboardSources().normalized(Steps, "steps"),
            packable(raw.source_start_time, raw.source_end_time),
        )
    )
    valid = text(LONG_STEPS_VALID)
    short, long = raw_step_window_parts(raw, lo, hi)
    parts = (
        (*short, valid),
        (*long, valid),
        (*raw_interval_window("steps", raw, lo, hi), text(f"NOT {LONG_STEPS_VALID}")),
        (raw.source_start_time >= lo, raw.source_start_time < hi, raw.source_end_time <= lo),
    )
    return sql_union_all(*(query.where(*part) for part in parts)).subquery("step_rows")


def _hours(rows: Subquery):
    return touched_hours(rows.c.s, rows.c.e).table_valued("bucket").render_derived("h").lateral()


def _entry(rows: Subquery):
    return func.jsonb_build_array(
        cast(rows.c.id, Text),
        rows.c.key,
        func.to_char(func.timezone(literal_column("'UTC'"), rows.c.s), _UTC_TEXT),
        func.to_char(func.timezone(literal_column("'UTC'"), rows.c.e), _UTC_TEXT),
        rows.c.doc,
    )


def replay_entries(lo: datetime, hi: datetime):
    """The packet proof reads the same ordered entries without building the SQL packet."""
    rows = _rows(lo, hi)
    hours = _hours(rows)
    return (
        select(cast(_entry(rows), Text))
        .select_from(rows)
        .join(hours, true())
        .where(hours.c.bucket >= lo, hours.c.bucket < hi)
        .order_by(rows.c.s, rows.c.key, rows.c.id)
    )


async def packet_missing(session: AsyncSession) -> bool:
    """Whether an hour some packable eligible step row touches has no packet (a filled
    projection holds one for each)."""
    rows = _rows(_FIRST, _LAST)
    hours = _hours(rows)
    expected = select(hours.c.bucket).select_from(rows).join(hours, true()).distinct().subquery()
    held = select(1).where(StepHour.bucket == expected.c.bucket).exists()
    return bool(await session.scalar(select(1).select_from(expected).where(~held).limit(1)))


def contents(lo: datetime, hi: datetime):
    """(hour, packet as jsonb text, its SHA-256) for every hour of ``[lo, hi)`` holding a row.

    An entry is ``[raw id, key, start, end, current raw document]``, the bounds as UTC text
    with microseconds; a packet lists its entries in (start, key, id) order, the raw reader's
    order (the key in the column's own collation). The document is copied as jsonb, so a
    packet read decodes exactly what a raw read decodes.
    """
    rows = _rows(lo, hi)
    hours = _hours(rows)
    entry = _entry(rows)
    grouped = (
        select(
            hours.c.bucket.label("bucket"),
            func.jsonb_agg(aggregate_order_by(entry, rows.c.s, rows.c.key, rows.c.id)).label(
                "packet"
            ),
        )
        .select_from(rows)
        .join(hours, true())
        .where(hours.c.bucket >= lo, hours.c.bucket < hi)
        .group_by(hours.c.bucket)
        .subquery("packets")
    )
    return select(grouped.c.bucket, cast(grouped.c.packet, Text), sha256_hex(grouped.c.packet))


async def _snapshot(session: AsyncSession) -> None:
    await database(session).control(
        session, text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    )


async def _briefly(session: AsyncSession) -> None:
    """A write never queues behind an open sync page: it gives up and the next run retries
    (the uncommitted page has bumped those hours; they stay dirty either way)."""
    await database(session).control(session, text(f"SET LOCAL lock_timeout = '{LOCK_WAIT}'"))


@database_operation
async def fence(session: AsyncSession) -> bool:
    """The step fence, exclusive for this transaction, tried and never queued for: a builder
    waiting in the lock queue would make every new step writer wait behind it."""
    return bool(await session.scalar(text(f"SELECT pg_try_advisory_xact_lock({STEP_LOCK})")))


async def _fenced[T](
    sessions: SessionFactory, store: Callable[[AsyncSession], Awaitable[T]]
) -> T | None:
    """``store`` in one short transaction holding the fence; None when writers kept it.

    Holding the fence, no open writer has bumped an hour (writers take it shared before their
    first bump and keep it to commit), so the packet writes wait for no writer, and a writer
    waits only for this short transaction.
    """
    for attempt in range(FENCE_TRIES):
        async with sessions.begin() as session:
            await _briefly(session)
            if await fence(session):
                return await store(session)
        if attempt + 1 < FENCE_TRIES:
            await asyncio.sleep(FENCE_WAIT)
    return None


async def _read(session: AsyncSession, lo: datetime, hi: datetime) -> dict:
    found = await session.execute(contents(lo, hi))
    return {bucket: (packet, digest) for bucket, packet, digest in found.all()}


async def _revisions(session: AsyncSession, lo: datetime, hi: datetime) -> dict[datetime, int]:
    found = await session.execute(
        select(StepHour.bucket, StepHour.revision).where(
            StepHour.bucket >= lo, StepHour.bucket < hi
        )
    )
    return dict(found.all())


async def write(
    session: AsyncSession, bucket: datetime, packet: str, digest: str, seen: int | None
) -> None:
    """Store a packet built from a snapshot in which the hour had revision ``seen``.

    A writer that committed after that snapshot has bumped the hour, so the packet stays
    dirty (built != revision) and repair rebuilds it. An hour without a row in the snapshot
    that has one now was touched since: built 0 (dirty).
    """
    values = {
        "method": METHOD,
        "samples": cast(literal(packet, Text), JSONB),
        "digest": digest,
    }
    insert = dialect_insert(session, StepHour).values(
        bucket=bucket,
        revision=1 if seen is None else seen + 1,
        built_revision=1 if seen is None else seen,
        **values,
    )
    await session.execute(
        insert.on_conflict_do_update(
            index_elements=[StepHour.bucket],
            set_={**values, "built_revision": 0 if seen is None else seen},
        )
    )


async def _newest_start(session: AsyncSession, before: datetime | None) -> datetime | None:
    """The latest packable-range start of any step row before ``before`` (index endpoint)."""
    start = RawHealthData.source_start_time
    query = select(func.max(start)).where(
        RawHealthData.data_type == "steps",
        start >= _FIRST,
        start < literal_column("'10000-01-01 00:00:00+00'::timestamptz"),
    )
    if before is not None:
        query = query.where(start < before)
    return await session.scalar(query)


Packets = dict[datetime, tuple[str, str]]
Plan = tuple[datetime | None, datetime | None, bool, Packets, dict[datetime, int]]


async def _plan_fill(session: AsyncSession) -> Plan | None:
    """In the snapshot: (cursor seen, next cursor, ready, packets, revisions), or None."""
    state = await session.get(StepProjectionState, 1)
    if state is not None and state.ready:
        return None
    cursor = state.filled_from if state is not None else None
    newest = await _newest_start(session, cursor)
    if newest is None:  # no step row starts before the cursor: none touches an hour below it
        return cursor, cursor, True, {}, {}
    # A packable row touches hours up to PACKED_SPAN after its start's hour: the hours from
    # there to the cursor hold none (no row starts in them, none reaches them).
    top = _shift(_shift(utc_hour(newest), PACKED_SPAN), HOUR)
    hi = top if cursor is None else min(cursor, top)
    lo = min(_shift(hi, -CHUNK), utc_hour(newest))
    return cursor, lo, False, await _read(session, lo, hi), await _revisions(session, lo, hi)


async def _fill_once(sessions: SessionFactory) -> bool:
    """One chunk; True when more remains (the cursor moved and the fill is not ready)."""
    async with sessions() as session:
        await _snapshot(session)
        plan = await _plan_fill(session)
    if plan is None:
        return False
    expected, cursor, ready, packets, seen = plan

    async def store(session: AsyncSession) -> bool:
        await session.execute(
            dialect_insert(session, StepProjectionState).values(id=1).on_conflict_do_nothing()
        )
        state = await session.get(
            StepProjectionState, 1, with_for_update=True, populate_existing=True
        )
        if state is None or state.ready or state.filled_from != expected:
            return False  # another builder moved the cursor first
        for bucket in sorted(packets.keys() | seen.keys()):
            await write(session, bucket, *packets.get(bucket, EMPTY), seen.get(bucket))
        state.filled_from, state.ready = cursor, ready
        return True

    return bool(await _fenced(sessions, store)) and not ready


def runs(buckets: Iterable[datetime]) -> list[tuple[datetime, datetime]]:
    """Consecutive hours as [first, after last) ranges, one packet read each."""
    ranges: list[tuple[datetime, datetime]] = []
    for bucket in sorted(buckets):
        if ranges and ranges[-1][1] == bucket:
            ranges[-1] = (ranges[-1][0], _shift(bucket, HOUR))
        else:
            ranges.append((bucket, _shift(bucket, HOUR)))
    return ranges


async def _repair(sessions: SessionFactory, limit: int) -> int:
    """Rebuild the newest dirty known hours from one snapshot; returns the hours written."""
    async with sessions() as session:
        await _snapshot(session)
        state = await session.get(StepProjectionState, 1)
        if state is None or (not state.ready and state.filled_from is None):
            return 0
        query = select(StepHour.bucket, StepHour.revision).where(dirty(StepHour))
        if not state.ready:  # unfilled hours are the fill's
            query = query.where(StepHour.bucket >= state.filled_from)
        # Newest first: the dashboard reads recent hours; an old backlog waits.
        found = await session.execute(query.order_by(StepHour.bucket.desc()).limit(limit))
        seen = dict(found.all())
        packets: Packets = {}
        for lo, hi in runs(seen):
            packets.update(await _read(session, lo, hi))
    if not seen:
        return 0

    async def store(session: AsyncSession) -> int:
        for bucket in sorted(seen):
            await write(session, bucket, *packets.get(bucket, EMPTY), seen[bucket])
        return len(seen)

    return await _fenced(sessions, store) or 0


async def refresh_step_hours(
    sessions: SessionFactory, *, limit: int = REPAIR_BATCH, budget: float = FILL_SECONDS
) -> int:
    """Repair dirty hours, then fill one chunk and more for about ``budget`` seconds; returns
    the hours repaired.

    A failure is logged by type only (it may quote no value) and leaves its hours dirty or
    unfilled: their reads use raw data, and the daily refresh still runs.
    """
    if not 1 <= limit <= 168:
        raise ValueError("Saat sınırı 1–168 arasında olmalı.")
    async with sessions() as session:
        if not await available(session):
            return 0
    repaired = 0
    try:
        repaired = await _repair(sessions, limit)
        deadline = time.monotonic() + budget
        # At least one chunk per run, then more while the budget lasts.
        while await _fill_once(sessions) and time.monotonic() < deadline:
            pass
    except Exception as exc:
        logger.warning("Step hour refresh failed: %s", type(exc).__name__)
    return repaired


async def fill_is_ready(sessions: SessionFactory) -> bool:
    async with sessions() as session:
        return bool(
            await session.scalar(
                select(StepProjectionState.ready).where(StepProjectionState.id == 1)
            )
        )
