"""Google civil-day reads, including identity, correction and deletion eligibility."""

from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import aclosing
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, TextClause, and_, func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.timeutil import as_utc
from app.db.dialect import database_operation
from app.models.eligibility import raw_counted_of_type
from app.models.health import SleepSession, Steps
from app.models.identity import plan_each_query
from app.models.state import RawHealthData
from app.models.step_projection import StepProjectionState
from app.parsers.common import payload_for
from app.services.readers import (
    ArchiveBounds,
    ArchiveTrace,
    CalendarRead,
    DailyRead,
    DailyValue,
    DashboardSources,
    DashboardWindow,
    HistoryMetric,
    InputEvidence,
    SleepInput,
    checked_dates,
    daily_window,
    raw_interval_window,
    raw_reference,
    sleep_window,
    step_window,
    step_window_parts,
)

from .google_step_packets import packed_steps, packed_tail
from .google_summary_values import SummaryDecoder, reported_platform, summary_candidates
from .google_summary_values import platform_source as _platform_source
from .sleep_estimate import SleepAccumulator, sleep_estimate
from .step_totals import StepEvidence, StepSweep, StepTotals

_STEP_BATCH = 1000
_SUMMARY_BATCH = 1000
_SLEEP_BATCH = 100


def platform_read(reads: dict[str, DailyRead], record: object) -> tuple[str, DailyRead]:
    """Keep one observation stream per platform, including unspecified Google records."""
    source = _platform_source(record)
    return source, reads.setdefault(source, DailyRead({}))


async def read_steps(
    session: AsyncSession,
    window: DashboardWindow,
    reads: dict[str, DailyRead],
    *,
    calendar: CalendarRead,
    trace: ArchiveTrace | None = None,
):
    totals = StepTotals(calendar.end_date)
    # Split source intervals at civil-hour boundaries, including midnight and DST.
    step_raw = aliased(RawHealthData)  # the eligibility filter probes the raw table itself
    parts = _step_window_parts(session, step_raw, window.start, window.stop)
    counted = calendar.sources.normalized(Steps, "steps")  # one eligibility tree for all parts
    query = select(step_raw.raw_json)
    if trace is not None:
        query = query.add_columns(step_raw.id, step_raw.payload_hash)
    candidates = [
        query.select_from(Steps)
        .join(
            step_raw,
            and_(
                step_raw.data_type == "steps",
                step_raw.google_data_point_id == Steps.google_data_point_id,
            ),
        )
        .where(
            *part,
            Steps.is_quarantined.is_(False),
            counted,
        )
        for part in parts
    ]
    # Streamed: a month of minute records is tens of thousands of decoded JSON documents, and
    # only their sums are kept. The parts are disjoint (at most two run). Their order is
    # unspecified, as it was: a compensated sum may differ in its last bits.
    fetch = session.stream_scalars if trace is None else session.stream
    steps = await fetch(
        candidates[0] if len(candidates) == 1 else union_all(*candidates),
        execution_options={"yield_per": _STEP_BATCH},
    )
    origins: dict[tuple[date, str], StepEvidence] = {}
    try:
        async for entry in steps:
            record, identifier, sha = entry if trace is not None else (entry, None, None)
            allocation = step_window(cast(dict[str, Any], record), window.start, window.stop)
            if allocation is None:
                continue
            source, _ = platform_read(reads, record)
            origin = raw_reference("google", identifier, sha) if trace is not None else None
            platform = reported_platform(record) if trace is not None else None
            for local, term in allocation.hourly_terms(calendar.zone):
                totals.add(source, local, term)
                if trace is not None:
                    key = (local.date(), source)
                    if key not in origins:
                        origins[key] = StepEvidence()
                    origins[key].add(origin, platform)
    finally:
        # Own only the cursor, including on failure or cancellation; the caller
        # retains the session and transaction. Exhaustion also needs explicit close.
        await steps.close()

    def note(day: date, source: str) -> None:
        if trace is not None:
            trace.scalars[day, "steps", source] = origins[day, source].evidence()

    totals.publish(reads, note)


@database_operation
def _step_window_parts(
    session: AsyncSession, raw: type[RawHealthData], start: datetime, stop: datetime
) -> tuple[tuple[ColumnElement[bool] | TextClause, ...], ...]:
    """``step_window_parts`` (app/services/readers/measurement_windows.py) for the step
    reader: two disjoint index ranges while the long steps' index is valid, else one."""
    return step_window_parts(session, raw, start, stop)


async def read_sleep(
    session: AsyncSession,
    window: DashboardWindow,
    zone: ZoneInfo,
    sources: DashboardSources,
    reads: dict[str, DailyRead],
    trace: ArchiveTrace | None = None,
):
    async with aclosing(_sleep_days(session, window, zone, sources, trace=trace)) as days:
        async for day, measurement in days:
            read = reads.setdefault(measurement.source, DailyRead({}))
            read.days.setdefault(day, {})["sleep_seconds"] = measurement


def _finish_sleep_days(
    days: dict[date, dict[str, SleepAccumulator]], before: int
) -> Iterator[tuple[date, DailyValue]]:
    """Release completed days, including their events, before yielding measurements."""
    for day in sorted(days):
        if day.toordinal() >= before:
            break
        accumulators = days.pop(day)
        for source in tuple(accumulators):
            estimate = accumulators.pop(source).result()
            yield day, DailyValue(estimate.seconds, source, "GOOGLE", tuple(estimate.assumptions))


def _sleep_query(window: DashboardWindow, sources: DashboardSources, *, traced: bool = False):
    """Current raw wake-window candidates under the daily eligibility policy."""
    # Each session's own raw record (same key; storage keys both alike) carries the shape
    # asleep time is read from, so rows normalized before a rule change need no rewrite.
    # Joined under an alias: the eligibility subqueries must not correlate to it.
    sleep_raw = aliased(RawHealthData)
    query = select(sleep_raw.raw_json)
    if traced:
        query = query.add_columns(sleep_raw.id, sleep_raw.payload_hash)
    return (
        query.select_from(SleepSession)
        .join(
            sleep_raw,
            and_(
                sleep_raw.data_type == "sleep",
                sleep_raw.google_data_point_id == SleepSession.google_data_point_id,
            ),
        )
        .where(
            *raw_interval_window("sleep", sleep_raw, window.start, window.stop),
            SleepSession.is_quarantined.is_(False),
            sources.normalized(SleepSession, "sleep"),
        )
        .order_by(sleep_raw.source_end_time)
    )


async def _sleep_days(
    session: AsyncSession,
    window: DashboardWindow,
    zone: ZoneInfo,
    sources: DashboardSources,
    *,
    trace: ArchiveTrace | None = None,
) -> AsyncGenerator[tuple[date, DailyValue], None]:
    """Shared eligibility, wake days and per-platform estimates in bounded batches.

    UTC end order need not imply local date order: a rollback can cross midnight.
    Offsets are strictly within +/-24 hours, so at UTC day D no later session
    can wake before D-1. Only up to three civil days need overlap events; completed
    days and raw documents never accumulate across the archive. No per-day query.
    Consumers must close this iterator, including when processing a yield fails.
    """
    fetch = session.stream_scalars if trace is None else session.stream
    sleep = await fetch(
        _sleep_query(window, sources, traced=trace is not None),
        execution_options={"yield_per": _SLEEP_BATCH},
    )
    by_day: dict[date, dict[str, SleepAccumulator]] = {}
    try:
        async for entry in sleep:
            raw_json, identifier, sha = entry if trace is not None else (entry, None, None)
            measurement = sleep_window(cast(dict[str, Any], raw_json), window.start, window.stop)
            if measurement is None:
                continue
            span, payload = measurement
            for value in _finish_sleep_days(by_day, span.end_time.date().toordinal() - 1):
                yield value
            with checked_dates():
                day = span.end_time.astimezone(zone).date()
            if window.first <= day < window.following:
                accumulators = by_day.setdefault(day, {})
                source = _platform_source(raw_json)
                if source not in accumulators:
                    accumulators[source] = SleepAccumulator()
                accumulators[source].add(span, payload)
                if trace is not None:
                    estimate = sleep_estimate([(span, payload)])
                    evidence = InputEvidence.single(
                        "google/sleep/estimate/1",
                        raw_reference("google", identifier, sha),
                        platform=reported_platform(raw_json),
                    )
                    trace.add_sleep(
                        day,
                        source,
                        SleepInput(
                            span.start_time,
                            span.end_time,
                            estimate.seconds,
                            tuple(estimate.assumptions),
                            evidence,
                        ),
                    )
                del accumulators  # do not retain a completed day's events across yields
    finally:
        # Own only the cursor: the caller retains its session and transaction.
        await sleep.close()
    for value in _finish_sleep_days(by_day, date.max.toordinal() + 1):
        yield value


async def read_summaries(
    session: AsyncSession,
    window: DashboardWindow,
    sources: DashboardSources,
    reads: dict[str, DailyRead],
    trace: ArchiveTrace | None = None,
):
    async with aclosing(
        _summary_candidates(session, window.first, window.following, sources, trace=trace)
    ) as daily:
        async for day, key, measurement in daily:
            read = reads.setdefault(measurement.source, DailyRead({}))
            read.days.setdefault(day, {})[key] = measurement


def _summary_candidates(
    session: AsyncSession,
    first: date,
    following: date,
    sources: DashboardSources,
    *,
    trace: ArchiveTrace | None = None,
):
    decoder = SummaryDecoder(_SUMMARY_BATCH, payload_for, DailyValue)
    return summary_candidates(session, first, following, sources, decoder=decoder, trace=trace)


async def daily_values(
    session: AsyncSession,
    window: DashboardWindow,
    end_date: date,
    zone: ZoneInfo,
    sources: DashboardSources,
    trace: ArchiveTrace | None = None,
) -> tuple[DailyRead, ...]:
    """Read requested metrics separately per platform for the shared policy resolver."""
    reads: dict[str, DailyRead] = {}
    if "steps" in sources.metrics:
        calendar = CalendarRead(end_date=end_date, zone=zone, sources=sources)
        # Hour packets serve the default read; source-deleted and traced reads stay raw.
        if trace is not None or not await packed_steps(session, window, reads, calendar):
            await read_steps(session, window, reads, calendar=calendar, trace=trace)
    if "sleep_seconds" in sources.metrics:
        await read_sleep(session, window, zone, sources, reads, trace)
    await read_summaries(session, window, sources, reads, trace)
    return tuple(reads[source] for source in sorted(reads))


async def archive_bounds(
    session: AsyncSession, metric: HistoryMetric, today: date, zone: ZoneInfo
) -> ArchiveBounds:
    """Eligible Google dates supported by current daily measurements."""
    await plan_each_query(session)
    if metric == "steps":
        return await _step_archive_bounds(session, today, zone)
    if metric == "heart":
        return await _heart_archive_bounds(session, today)
    return await _sleep_archive_bounds(session, today, zone)


async def _sleep_archive_bounds(
    session: AsyncSession, today: date, zone: ZoneInfo
) -> ArchiveBounds:
    """Reduce the shared daily stream to extrema, retaining no archive-wide results."""
    end = daily_window(today, 1, zone)
    window = DashboardWindow(date.min, end.following, datetime.min.replace(tzinfo=UTC), end.stop)
    earliest = latest = None
    async with aclosing(_sleep_days(session, window, zone, DashboardSources())) as days:
        async for day, measurement in days:
            # One invalid session invalidates its platform's day. Another platform
            # can still support the bounds, including a measured zero.
            if measurement.value is not None:
                earliest = min(earliest, day) if earliest is not None else day
                latest = max(latest, day) if latest is not None else day
    return ArchiveBounds(earliest, latest)


async def _step_archive_bounds(session: AsyncSession, today: date, zone: ZoneInfo) -> ArchiveBounds:
    """Only representable per-platform daily totals establish contribution days.

    The archive's two ends are read in widening windows (see ``_windowed_step_bounds``), not
    the whole archive: every step row's payload and eligibility probes made a cold read
    exceed the request statement limit. The result equals the full sweep's (``_full_step_bounds``),
    which remains the fallback whenever a read contradicts the order the windows rely on.
    """
    stop = daily_window(today, 1, zone).stop
    # Positions the windows only: every row of the type, eligible or not. Both extrema
    # come from the ends of ix_raw_health_data_type_start (a subquery each, so each keeps
    # that plan); the step packets' fill state rides along, without a statement of its own.
    of_type = (RawHealthData.data_type == "steps", RawHealthData.source_start_time < stop)
    state = select(StepProjectionState).where(StepProjectionState.id == 1).subquery()
    first, last, ready, filled_from = (
        await session.execute(
            select(
                select(func.min(RawHealthData.source_start_time)).where(*of_type).scalar_subquery(),
                select(func.max(RawHealthData.source_start_time)).where(*of_type).scalar_subquery(),
                select(state.c.ready).scalar_subquery(),
                select(state.c.filled_from).scalar_subquery(),
            )
        )
    ).one()
    if first is None or last is None:
        return ArchiveBounds(None, None)  # the full sweep's candidates are a subset: none
    packed = _ORIGIN if ready else filled_from  # packets are known from this hour on
    try:
        return await _windowed_step_bounds(
            session, zone, stop, (as_utc(first).date(), as_utc(last).date()), packed
        )
    except _UnorderedSteps:
        return await _full_step_bounds(session, today, zone)


async def _full_step_bounds(session: AsyncSession, today: date, zone: ZoneInfo) -> ArchiveBounds:
    """Every candidate in one sweep: the reference the windows reproduce, and their fallback."""
    earliest = latest = None
    async with aclosing(_step_days(session, today, zone)) as days:
        async for day, measurement in days:
            if measurement.value is not None:
                earliest = min(earliest, day) if earliest is not None else day
                latest = max(latest, day) if latest is not None else day
    return ArchiveBounds(earliest, latest)


# The first window at each end spans this many UTC days; each retry doubles it.
_BOUNDS_FIRST_DAYS = 4
_ORIGIN = datetime.min.replace(tzinfo=UTC)


class _UnorderedSteps(Exception):
    """A current payload starts out of the order its row's indexed start was read in."""


def _step_candidates(stop: datetime, *window: ColumnElement[bool]):
    """Eligible step rows with an indexed interval before ``stop``, in sweep order."""
    return (
        select(RawHealthData.raw_json)
        .where(
            RawHealthData.data_type == "steps",
            raw_counted_of_type(RawHealthData, "steps"),
            RawHealthData.source_start_time < stop,
            RawHealthData.source_end_time > RawHealthData.source_start_time,
            select(Steps.id)
            .where(
                Steps.google_data_point_id == RawHealthData.google_data_point_id,
                Steps.is_quarantined.is_(False),
            )
            .exists(),
            *window,
        )
        .order_by(RawHealthData.source_start_time, RawHealthData.google_data_point_id)
    )


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, UTC)


class _StepPass:
    """One ``StepSweep`` over successive ordered reads, keeping only valid-day extrema.

    The sweep is the full reader's: the same payload validation, hourly allocation and
    day completion. ``complete_from`` (an ordinal) ignores days that rows left out of the
    reads could still reach. ``floor`` is the latest start the sweep has relied on: a
    current payload starting before it would make the sweep order differ from the rows'.
    """

    def __init__(self, zone: ZoneInfo, stop: datetime, complete_from: int | None = None):
        self.sweep = StepSweep(zone)
        self.stop = stop
        self.complete_from = complete_from
        self.floor = _ORIGIN
        self.earliest: date | None = None
        self.latest: date | None = None

    def _note(self, days: Iterator[tuple[date, str, int | None]]) -> None:
        for day, source, value in days:
            measurement = DailyValue(value, source, "GOOGLE")
            if measurement.value is None:
                continue
            if self.complete_from is not None and day.toordinal() < self.complete_from:
                continue
            self.earliest = min(self.earliest, day) if self.earliest is not None else day
            self.latest = max(self.latest, day) if self.latest is not None else day

    async def read(self, session: AsyncSession, *window: ColumnElement[bool]) -> None:
        records = await session.stream_scalars(
            _step_candidates(self.stop, *window),
            execution_options={"yield_per": _STEP_BATCH},
        )
        try:
            await self.consume(records)
        finally:
            # Each window owns only its cursor, on success, failure and cancellation.
            await records.close()

    async def consume(self, records: AsyncIterator[Any]) -> None:
        """Sweep current documents given in the candidates' (start, key) order."""
        with checked_dates():
            async for record in records:
                allocation = step_window(record, _ORIGIN, self.stop)
                if allocation is None:
                    continue
                if allocation.start < self.floor:
                    raise _UnorderedSteps
                self.floor = allocation.start
                self._note(self.sweep.advance(allocation.start))
                self.sweep.add(_platform_source(record), allocation)

    def release(self, before: datetime | None) -> None:
        """Complete the days no interval starting at or after ``before`` can reach.

        The full sweep performs the same pops before its next row (which starts at or
        after ``before``) and completes these days with the same totals, only later.
        """
        with checked_dates():
            self._note(self.sweep.advance(before))
        if before is not None:
            self.floor = max(self.floor, before)


async def _windowed_step_bounds(
    session: AsyncSession,
    zone: ZoneInfo,
    stop: datetime,
    ends: tuple[date, date],
    packed: datetime | None = None,
) -> ArchiveBounds:
    """The full sweep's extrema from windows at both ends of the archive.

    Window edges are UTC midnights. UTC offsets lie strictly within +/-24 hours, so an
    interval part at or after edge ``T`` falls on civil days from ``T``'s date - 1, and one
    before ``T`` on civil days up to ``T``'s date. Assumes, as the full sweep's order does,
    that a row's indexed bounds are its current payload's (storage writes both from
    ``temporal``); rows read out of that order fall back to the full read.

    Earliest: consecutive start ranges from the archive's beginning, read into one sweep,
    are a prefix of the full sweep's rows. After releasing ``T`` (the end of the ranges read
    so far), every day before ``T``'s date - 1 is complete, and no later day can be earlier.

    Latest: the rows whose interval ends at or after ``U`` include every part on days from
    ``U``'s date + 1. A sweep over them alone (still in the full order) gives those days the
    full sweep's totals; earlier days are ignored. Each miss doubles the window, until it
    holds the earliest valid day. These newest windows read hour packets (the same documents
    in the same order) while every hour they reach is known from ``packed`` on and current.
    """
    first, last = ends
    start, end = RawHealthData.source_start_time, RawHealthData.source_end_time
    head = _StepPass(zone, stop)
    lower: datetime | None = None
    span = _BOUNDS_FIRST_DAYS
    while head.earliest is None:
        # No upper edge once it would pass the newest start: this read takes the rest.
        upper = _midnight(first + timedelta(span)) if span <= (last - first).days else None
        await head.read(
            session,
            *((start >= lower,) if lower is not None else ()),
            *((start < upper,) if upper is not None else ()),
        )
        head.release(upper)
        if upper is None:  # every candidate was read: the full sweep's result
            return ArchiveBounds(head.earliest, head.latest)
        lower, span = upper, span * 2
    earliest = head.earliest
    span = _BOUNDS_FIRST_DAYS
    while True:
        # Never further back than the day before the earliest valid day: from that edge on,
        # that day is complete, and so valid, in the window.
        edge = max(last.toordinal() - span, earliest.toordinal() - 1)
        bound = _midnight(date.fromordinal(edge)) if edge >= 1 else None
        tail = _StepPass(zone, stop, edge + 1)
        if bound is None or packed is None or not await packed_tail(session, tail, bound, packed):
            packed, tail = None, _StepPass(zone, stop, edge + 1)  # a wider window is no better
            # COALESCE matches ix_raw_health_data_type_freshness; candidates have an end.
            await tail.read(
                session, *((func.coalesce(end, start) >= bound,) if bound is not None else ())
            )
        tail.release(None)
        if tail.latest is not None:
            return ArchiveBounds(earliest, tail.latest)
        if edge + 1 <= earliest.toordinal():
            # Only a write between the reads can hide the earliest day here. Read every
            # candidate in one statement instead.
            raise _UnorderedSteps
        span *= 2


async def _step_days(session: AsyncSession, today: date, zone: ZoneInfo):
    start = _ORIGIN
    stop = daily_window(today, 1, zone).stop
    records = await session.stream_scalars(
        _step_candidates(stop),
        execution_options={"yield_per": _STEP_BATCH},
    )
    sweep = StepSweep(zone)
    try:
        with checked_dates():
            async for record in records:
                # Current payload validation, including corrections with retained old
                # Steps rows, stays identical to the daily reader's step_window path.
                allocation = step_window(record, start, stop)
                if allocation is None:
                    continue
                for day, source, value in sweep.advance(allocation.start):
                    yield day, DailyValue(value, source, "GOOGLE")
                sweep.add(_platform_source(record), allocation)
    finally:
        # Close on exhaustion, processing/consumer failure and cancellation, while
        # leaving the caller's session and transaction intact.
        await records.close()
    with checked_dates():
        for day, source, value in sweep.advance(None):
            yield day, DailyValue(value, source, "GOOGLE")


async def _heart_archive_bounds(session: AsyncSession, today: date) -> ArchiveBounds:
    sources = DashboardSources(metrics=("resting_bpm",))
    following = daily_window(today, 1, ZoneInfo("UTC")).following
    earliest = latest = current = None
    values: dict[str, float | None] = {}
    # No all-archive DailyRead or list of documents: only a batch of payloads and
    # the current day's platform values survive. aclosing also covers consumer errors.
    async with aclosing(_summary_candidates(session, date.min, following, sources)) as daily:
        async for day, _, measurement in daily:
            if day != current:
                if current is not None and any(value is not None for value in values.values()):
                    earliest = earliest or current
                    latest = current
                current = day
                values.clear()
            # A decisive invalid correction hides this platform's prior value, but
            # cannot erase another platform's valid candidate. Zero is a measurement.
            values[measurement.source] = measurement.value
    if current is not None and any(value is not None for value in values.values()):
        earliest = earliest or current
        latest = current
    return ArchiveBounds(earliest, latest)
