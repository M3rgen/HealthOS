"""Google civil-day reads, including identity, correction and deletion eligibility."""

from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Text,
    TextClause,
    and_,
    func,
    select,
    type_coerce,
    union_all,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.daily_operands import exact_json_loads
from app.core.records import RecordType
from app.core.timeutil import as_utc
from app.db.dialect import database, database_operation
from app.models.eligibility import raw_counted_of_type
from app.models.health import SleepSession, Steps
from app.models.identity import plan_each_query
from app.models.state import RawHealthData
from app.models.step_projection import StepProjectionState
from app.parsers.common import payload_for
from app.parsers.google_daily import daily_operand
from app.parsers.sleep import sleep_document, sleep_measurement_payload
from app.services import readers as boundary
from app.services.identities import google_source
from app.services.readers import (
    ArchiveBounds,
    ArchiveTrace,
    CalendarRead,
    DailyHrvValue,
    DailyRead,
    DailyValue,
    DashboardSources,
    DashboardWindow,
    HistoryMetric,
    InputEvidence,
    SleepInput,
    StepWindow,
    admitted_step_share,
    checked_dates,
    daily_window,
    raw_interval_window,
    raw_reference,
    sleep_wake_filter,
    sleep_window,
    step_window,
    step_window_parts,
)
from app.services.shared import finite_number

from .canonical_daily import ProjectedGoogleTerm, projected_google_sleep, projected_google_step
from .google_step_packets import packed_steps, packed_tail
from .google_summary_values import (
    SUMMARY_FIELDS,
    SummaryDecoder,
    paid_summary_day,
    paid_summary_ranks,
    plan_rank_statement,
    prefetched_summary_ranks,
    reported_platform,
    summary_candidates,
    summary_value,
)
from .google_summary_values import platform_source as _platform_source
from .sleep_estimate import SleepAccumulator, sleep_measure
from .step_totals import StepEvidence, StepSweep, StepTotals

_STEP_BATCH = 1000
_SUMMARY_BATCH = 1000
_SLEEP_BATCH = 100


def _step_query(
    session: AsyncSession,
    window: DashboardWindow,
    calendar: CalendarRead,
    trace: ArchiveTrace | None,
):
    """The step reader's statement; a replay's projects paid metadata only (or ``None``)."""
    # Split source intervals at civil-hour boundaries, including midnight and DST.
    step_raw = aliased(RawHealthData)  # the eligibility filter probes the raw table itself
    parts = _step_window_parts(session, step_raw, window.start, window.stop)
    counted = calendar.sources.normalized(Steps, "steps")  # one eligibility tree for all parts
    paid = trace.paid if trace is not None else None
    restrict = ()
    if paid is None:
        query = select(sql_cast(step_raw.raw_json, Text).label("raw_json"))
        if trace is not None:
            query = query.add_columns(step_raw.id, step_raw.payload_hash)
    else:
        # A replay reads metadata of paid inputs only; documents come from the memo.
        paid_ids = paid.raw_ids("google.steps")
        if not paid_ids:
            return None
        restrict = (database(session).among(step_raw.id, paid_ids),)
        query = select(step_raw.id, step_raw.payload_hash)
    # The hour packets' entry order (start, key, id): a total order, so a compensated sum
    # meets the rows in one order whichever plan reads them.
    query = query.add_columns(
        step_raw.source_start_time.label("order_start"),
        step_raw.google_data_point_id.label("order_key"),
        step_raw.id.label("order_id"),
    )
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
            *restrict,
        )
        for part in parts
    ]
    # Streamed: a month of minute records is tens of thousands of decoded JSON documents, and
    # only their sums are kept. The parts are disjoint (at most two run); the rows come in the
    # packets' order, so the compensated sums are the packets' to the last bit.
    rows = (candidates[0] if len(candidates) == 1 else union_all(*candidates)).subquery()
    columns = [rows.c.raw_json] if paid is None else []
    if trace is not None:
        columns += [rows.c.id, rows.c.payload_hash]
    if trace is not None and trace.builder is not None:
        columns.append(rows.c.order_key.label("google_data_point_id"))
    return select(*columns).order_by(rows.c.order_start, rows.c.order_key, rows.c.order_id)


def _step_record(entry: Any, trace: ArchiveTrace | None) -> tuple[dict, Any, Any]:
    """The decoded document of one step row: from the memo on replay, else decoded here."""
    if trace is not None and trace.paid is not None:
        identifier, sha = entry[:2]
        return trace.paid.document(identifier), identifier, sha
    document, identifier, sha = entry[:3] if trace is not None else (entry, None, None)
    if trace is not None and trace.builder is not None:
        return exact_json_loads(document, retain_wire_types=True), identifier, sha
    return exact_json_loads(document), identifier, sha


async def read_steps(
    session: AsyncSession,
    window: DashboardWindow,
    reads: dict[str, DailyRead],
    *,
    calendar: CalendarRead,
    trace: ArchiveTrace | None = None,
):
    totals = StepTotals(calendar.end_date)
    paid = trace.paid if trace is not None else None
    builder = trace.builder if trace is not None else None
    ordered = _step_query(session, window, calendar, trace)
    if ordered is None:
        return
    steps: Any = paid.prefetched("google.steps", ordered) if paid is not None else None
    if steps is None:
        fetch = session.stream_scalars if trace is None else session.stream
        steps = await fetch(ordered, execution_options={"yield_per": _STEP_BATCH})
    origins: dict[tuple[date, str], StepEvidence] = {}
    civil: dict[date, tuple[datetime, datetime]] = {}
    try:
        async for entry in steps:
            record, identifier, sha = _step_record(entry, trace)
            allocation = step_window(record, window.start, window.stop)
            if allocation is None:
                continue
            platform = reported_platform(record)
            source = google_source(platform)
            reads.setdefault(source, DailyRead({}))
            origin = raw_reference("google", identifier, sha) if trace is not None else None
            shares = allocation.day_shares(calendar.zone, bucket_day=calendar.end_date)
            if paid is not None:
                shares = _civil_shares(record, allocation, calendar, civil)
            for parts, term in shares:
                local, hours = parts.local, parts.hours
                if paid is not None and not paid.authorizes(
                    local.date(), "google.steps", identifier
                ):
                    continue
                totals.add(source, local, term, platform=platform, hours=hours)
                if trace is not None:
                    key = (local.date(), source)
                    if key not in origins:
                        origins[key] = StepEvidence()
                    origins[key].add(origin)
                if builder is not None:
                    cell = boundary.CellKey(
                        local.date(),
                        calendar.zone.key,
                        "GOOGLE",
                        "steps",
                        source,
                        "daily_step_total",
                        "google/steps/interval_prorated/1",
                    )
                    projected_google_step(
                        builder, cell, entry, record, allocation, (parts.span, term[1])
                    )
    finally:
        # Own only the cursor, including on failure or cancellation; the caller
        # retains the session and transaction. Exhaustion also needs explicit close.
        await steps.close()

    def note(day: date, source: str, platform: str | None) -> None:
        if trace is not None:
            trace.scalars[day, "steps", source] = origins[day, source].evidence(platform)

    totals.publish(reads, note)


def _civil_shares(
    record: dict,
    allocation: StepWindow,
    calendar: CalendarRead,
    civil: dict[date, tuple[datetime, datetime]],
) -> Iterator[tuple[Any, Any]]:
    """A paid replay's day shares, each date's clipped to that date's own civil window, as
    the per-day build and the scientific replay take them (``_step_observation``). They
    are the window's shares unless a rollback across midnight puts a date's repeated hour
    inside the next date's window: that piece then belongs to no date, as in the build."""

    def bounds(day: date) -> tuple[datetime, datetime]:
        if day not in civil:
            window = daily_window(day, 1, calendar.zone)
            civil[day] = window.start, window.stop
        return civil[day]

    shares = list(allocation.day_shares(calendar.zone, bucket_day=calendar.end_date))
    if all(
        bounds(parts.local.date())[0] <= parts.span[0]
        and parts.span[1] <= bounds(parts.local.date())[1]
        for parts, _ in shares
    ):
        yield from shares
        return
    for parts, _ in shares:
        day = parts.local.date()
        start, stop = bounds(day)
        clipped = step_window(record, start, stop)
        if clipped is None:
            continue
        own = next(
            (
                found
                for found in clipped.day_portions(calendar.zone, bucket_day=calendar.end_date)
                if found.local.date() == day
            ),
            None,
        )
        if own is None:
            continue
        term = clipped.day_term(own)
        if admitted_step_share(term) is not None:
            yield own, term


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
    days: dict[date, dict[str, tuple[SleepAccumulator, str | None]]], before: int
) -> Iterator[tuple[date, DailyValue]]:
    """Release completed days, including their events, before yielding measurements."""
    for day in sorted(days):
        if day.toordinal() >= before:
            break
        accumulators = days.pop(day)
        for source in tuple(accumulators):
            accumulator, platform = accumulators.pop(source)
            estimate = accumulator.result()
            yield (
                day,
                DailyValue(
                    estimate.seconds, source, "GOOGLE", tuple(estimate.assumptions), platform
                ),
            )


def _sleep_query(
    window: DashboardWindow,
    sources: DashboardSources,
    *,
    traced: bool = False,
    session: AsyncSession | None = None,
    paid_ids: tuple[UUID, ...] | None = None,
):
    """Current raw wake-window candidates under the daily eligibility policy."""
    # Each session's own raw record (same key; storage keys both alike) carries the shape
    # asleep time is read from, so rows normalized before a rule change need no rewrite.
    # Joined under an alias: the eligibility subqueries must not correlate to it.
    sleep_raw = aliased(RawHealthData)
    point = sleep_raw.google_data_point_id
    point_order = database(session).archive_order(point) if session is not None else point
    restrict = ()
    if paid_ids is None:
        query = select(sql_cast(sleep_raw.raw_json, Text))
        if traced:
            query = query.add_columns(
                sleep_raw.id, sleep_raw.payload_hash, sleep_raw.google_data_point_id
            )
    else:
        # A replay reads metadata of paid inputs only; documents come from the memo.
        restrict = (database(session).among(sleep_raw.id, paid_ids),)
        query = select(sleep_raw.id, sleep_raw.payload_hash, sleep_raw.google_data_point_id)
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
            *(
                (sleep_wake_filter(sleep_raw.source_end_time, window.wake_ranges),)
                if window.wake_ranges
                else raw_interval_window("sleep", sleep_raw, window.start, window.stop)
            ),
            SleepSession.is_quarantined.is_(False),
            sources.normalized(SleepSession, "sleep"),
            *restrict,
        )
        .order_by(
            sleep_raw.source_end_time,
            sleep_raw.source_start_time.nulls_last(),
            point_order,
            sleep_raw.id,
        )
    )


def _sleep_record(
    entry: Any, paid: boundary.PaidReplay | None
) -> tuple[dict, dict, UUID | None, str | None, str | None]:
    """The document and measurement view of one sleep row: from the memo on replay."""
    if paid is not None:
        identifier, sha, point = cast(tuple[UUID, str, str], tuple(entry))
        raw_json = paid.document(identifier)
        return raw_json, sleep_measurement_payload(raw_json), identifier, sha, point
    if isinstance(entry, str):
        raw_json, payload = sleep_document(entry)
        return raw_json, payload, None, None, None
    document, identifier, sha, point = cast(tuple[str, UUID, str, str], tuple(entry))
    raw_json, payload = sleep_document(document)
    return raw_json, payload, identifier, sha, point


async def _sleep_rows(
    session: AsyncSession,
    window: DashboardWindow,
    sources: DashboardSources,
    trace: ArchiveTrace | None,
    paid_ids: tuple[UUID, ...] | None,
) -> Any:
    """The sleep reader's rows: received earlier by a transfer's plan, else streamed."""
    query = _sleep_query(
        window, sources, traced=trace is not None, session=session, paid_ids=paid_ids
    )
    paid = trace.paid if trace is not None else None
    found = paid.prefetched("google.sleep", query) if paid is not None else None
    if found is not None:
        return found
    fetch = session.stream_scalars if trace is None else session.stream
    return await fetch(query, execution_options={"yield_per": _SLEEP_BATCH})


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
    paid = trace.paid if trace is not None else None
    paid_ids = paid.raw_ids("google.sleep_seconds") if paid is not None else None
    if paid_ids == ():
        return
    sleep = await _sleep_rows(session, window, sources, trace, paid_ids)
    by_day: dict[date, dict[str, tuple[SleepAccumulator, str | None]]] = {}
    try:
        async for entry in sleep:
            raw_json, payload, identifier, sha, point = _sleep_record(entry, paid)
            measurement = sleep_window(raw_json, window.start, window.stop)
            if measurement is None:
                continue
            span, _ = measurement
            for value in _finish_sleep_days(by_day, span.end_time.date().toordinal() - 1):
                yield value
            with checked_dates():
                day = span.end_time.astimezone(zone).date()
            if window.first <= day < window.following and (
                paid is None or paid.authorizes(day, "google.sleep_seconds", identifier)
            ):
                measure = sleep_measure(
                    span, payload, retain_facts=trace is not None and trace.builder is not None
                )
                if measure.seconds is None:
                    continue
                accumulators = by_day.setdefault(day, {})
                platform = reported_platform(raw_json)
                source = google_source(platform)
                if source not in accumulators:
                    accumulators[source] = SleepAccumulator(), platform
                accumulator, spelling = accumulators[source]
                if platform is not None and (spelling is None or platform < spelling):
                    accumulators[source] = accumulator, platform
                accumulator.add_measure(span, measure)
                if trace is not None:
                    evidence = InputEvidence.single(
                        "google/sleep/estimate/1",
                        raw_reference("google", identifier, sha),
                        platform=platform,
                    )
                    if trace.builder is not None and not isinstance(entry, str):
                        cell = boundary.CellKey(
                            day,
                            zone.key,
                            "GOOGLE",
                            "sleep_seconds",
                            source,
                            "estimated_asleep_duration",
                            "selected_sleep_duration/1",
                        )
                        interval = span.start_time, span.end_time
                        projected_google_sleep(
                            trace.builder,
                            cell,
                            ProjectedGoogleTerm(
                                entry, raw_json.get("dataSource"), payload, interval, interval
                            ),
                            measure,
                        )
                    trace.add_sleep(
                        day,
                        source,
                        SleepInput(
                            span.start_time,
                            span.end_time,
                            float(measure.seconds),
                            measure.assumptions,
                            evidence,
                            exact_seconds=measure.seconds,
                            identity=(point, str(identifier))
                            if point is not None and identifier is not None
                            else (),
                        ),
                    )
                del accumulators  # do not retain a completed day's events across yields
    finally:
        # Own only the cursor: the caller retains its session and transaction.
        await sleep.close()
    for value in _finish_sleep_days(by_day, date.max.toordinal() + 1):
        yield value


@dataclass
class _SummaryCapture:
    builder: boundary.AdmissionBuilder
    timezone: str
    selected_payload: dict = field(default_factory=dict)

    def decode(self, spec: RecordType, record: dict) -> dict:
        self.selected_payload = payload_for(spec, record)
        return self.selected_payload

    def record(self, day: date, metric: str, measurement: DailyValue, trace: ArchiveTrace) -> None:
        evidence = trace.scalars[day, metric, measurement.source]
        if len(evidence.ids) != 1:
            return
        field = evidence.method_version.split("/")[-2]
        payload = (
            trace.summary_capture.rows[-1].payload
            if trace.summary_capture is not None
            else self.selected_payload
        )
        exact, _, _ = daily_operand(metric, payload.get(field))
        if exact is None:
            raise ValueError("inconsistent_admission_scalar")
        definition = evidence.definition or (
            "RMSSD" if metric == "hrv_ms" else "resting_heart_rate"
        )
        cell = boundary.CellKey(
            day,
            self.timezone,
            "GOOGLE",
            metric,
            measurement.source,
            definition,
            evidence.method_version,
        )
        self.builder.stage_scalar(boundary.ScalarClaim(cell, evidence.ids[0], field, exact))


async def read_summaries(
    session: AsyncSession,
    window: DashboardWindow,
    sources: DashboardSources,
    reads: dict[str, DailyRead],
    trace: ArchiveTrace | None = None,
    *,
    timezone: str = "UTC",
):
    capture = (
        _SummaryCapture(trace.builder, timezone)
        if trace is not None and trace.builder is not None
        else None
    )
    payload_capture = capture if trace is None or trace.summary_capture is None else None
    candidates = (
        _paid_summary_candidates(
            session, window.first, window.following, sources, trace, capture=payload_capture
        )
        if trace is not None and trace.paid is not None
        else _summary_candidates(
            session, window.first, window.following, sources, trace=trace, capture=payload_capture
        )
    )
    async with aclosing(candidates) as daily:
        async for day, key, measurement in daily:
            read = reads.setdefault(measurement.source, DailyRead({}))
            read.days.setdefault(day, {})[key] = measurement
            if capture is not None and trace is not None:
                capture.record(day, key, measurement, trace)


def _summary_candidates(
    session: AsyncSession,
    first: date,
    following: date,
    sources: DashboardSources,
    *,
    trace: ArchiveTrace | None = None,
    capture: _SummaryCapture | None = None,
):
    decoder = SummaryDecoder(
        _SUMMARY_BATCH, capture.decode if capture is not None else payload_for, DailyValue
    )
    return summary_candidates(session, first, following, sources, decoder=decoder, trace=trace)


async def _paid_summary_candidates(
    session: AsyncSession,
    first: date,
    following: date,
    sources: DashboardSources,
    trace: ArchiveTrace,
    *,
    capture: _SummaryCapture | None = None,
) -> AsyncGenerator[tuple[date, str, DailyValue], None]:
    """Replay the selected summary read over paid civil occurrences, without bodies.

    The display order is G's own order over the paid population (``paid_summary_ranks``);
    the canonical ordinal is the capture's. Values fold as ``summary_candidates`` folds
    them: the last valid record of a day, metric and source wins.
    """
    paid = cast(boundary.PaidReplay, trace.paid)
    metrics = {kind: read for kind, read in SUMMARY_FIELDS.items() if read[0] in sources.metrics}
    ids = sorted({i for kind, (key, _) in metrics.items() for i in paid.raw_ids(f"google.{key}")})
    if not ids:
        if trace.summary_capture is not None:
            trace.summary_capture.complete = True
        return
    facts, rows = await _paid_summary_descriptors(
        session, (first, following), sources, tuple(metrics), paid, ids
    )
    ranked = plan_rank_statement(session, first, following, tuple(metrics), paid_days(paid))
    prefetched = paid.prefetched("google.summary.ranks", ranked) if ranked is not None else None
    if prefetched is not None:
        ranks = prefetched_summary_ranks(prefetched, tuple(facts))
    else:
        ranks = await paid_summary_ranks(session, tuple(facts))
    ordered = sorted(
        (row for row in rows if (row.civil_day, row.id) in ranks and row.eligible),
        key=lambda row: (row.civil_day, ranks[row.civil_day, row.id]),
    )
    for row in ordered:
        spec = RecordType(row.data_type)
        record = paid.document(row.id)
        payload = capture.decode(spec, record) if capture is not None else payload_for(spec, record)
        if trace.summary_capture is not None:
            trace.summary_capture.rows.append(
                boundary.CapturedSummary(
                    row.data_type,
                    row.google_data_point_id,
                    row.source_start_time,
                    row.source_end_time,
                    row.source_timezone,
                    row.ordinal,
                    row.civil_day,
                    row.id,
                    row.payload_hash,
                    record,
                    payload,
                )
            )
        key, fields = metrics[row.data_type]
        decoded = summary_value(key, payload, fields)
        if decoded is None:
            continue
        field, value = decoded
        platform = reported_platform(record)
        source = google_source(platform)
        measured = finite_number(value)
        measurement = (
            DailyHrvValue(measured, source, "GOOGLE", hrv_definition="RMSSD", platform=platform)
            if key == "hrv_ms"
            else DailyValue(measured, source, "GOOGLE", (), platform)
        )
        if trace.decoded_summaries is not None:
            rival = row.civil_day, key, source
            trace.decoded_summaries[rival] = trace.decoded_summaries.get(rival, 0) + 1
        trace.scalars[row.civil_day, key, source] = InputEvidence.single(
            f"google/{key}/{field}/1",
            raw_reference("google", row.id, row.payload_hash),
            platform=platform,
            definition="daily_average" if key == "spo2" else None,
        )
        yield row.civil_day, key, measurement
    if trace.summary_capture is not None:
        trace.summary_capture.complete = True


@dataclass(frozen=True)
class _PaidSummary:
    id: UUID
    data_type: str
    payload_hash: str
    google_data_point_id: str
    source_start_time: datetime | None
    source_end_time: datetime | None
    source_timezone: str | None
    civil_day: date
    ordinal: int
    eligible: bool


async def _paid_summary_descriptors(
    session: AsyncSession,
    dates: tuple[date, date],
    sources: DashboardSources,
    kinds: tuple[str, ...],
    paid: boundary.PaidReplay,
    ids: list[UUID],
) -> tuple[list[tuple], list[_PaidSummary]]:
    """Narrow facts of the paid summary inputs in this snapshot: kind, version, civil day,
    display eligibility and the capture's canonical ordinal. No body, no decoder."""
    statement = paid_summary_statement(session, dates, sources, kinds, ids)
    found: Any = paid.prefetched("google.summary", statement)
    if found is None:
        found = (await session.execute(statement)).all()
    facts = []
    rows = []
    scopes = {kind: f"google.{SUMMARY_FIELDS[kind][0]}" for kind in kinds}
    for row in found:
        civil = date.fromisoformat(row.civil_day)
        item = _PaidSummary(
            row.id,
            row.data_type,
            row.payload_hash,
            row.google_data_point_id,
            row.source_start_time,
            row.source_end_time,
            row.source_timezone,
            civil,
            row.ordinal,
            bool(row.eligible),
        )
        scope = scopes[item.data_type]
        # Only an occurrence paid on its own civil day can publish there.
        if not paid.authorizes(civil, scope, item.id):
            continue
        rows.append(item)
        facts.append((civil, scope, RAW_TABLE, item.id, item.data_type, civil, item.payload_hash))
    return facts, rows


def paid_summary_statement(
    session: AsyncSession,
    dates: tuple[date, date],
    sources: DashboardSources,
    kinds: tuple[str, ...],
    ids: list[UUID],
):
    """The narrow facts read of paid summary inputs (``_paid_summary_descriptors``)."""
    raw = RawHealthData
    first, following = dates
    # Each paid row is tested for candidacy itself (``paid_summary_day``), not joined with
    # the window's candidates.
    day, candidate = paid_summary_day(session, raw, first, following, kinds)
    return select(
        raw.id,
        raw.data_type,
        raw.payload_hash,
        raw.google_data_point_id,
        raw.source_start_time,
        raw.source_end_time,
        raw.source_timezone,
        day.label("civil_day"),
        sources.raw(kinds).label("eligible"),
        type_coerce(
            func.row_number().over(order_by=(raw.data_type, raw.google_data_point_id, raw.id)),
            BigInteger,
        ).label("ordinal"),
    ).where(
        database(session).among(raw.id, ids),
        candidate,
        day >= first.isoformat(),
        day < following.isoformat(),
    )


RAW_TABLE = RawHealthData.__tablename__


def paid_days(paid: boundary.PaidReplay) -> dict[str, dict[UUID, tuple[date, ...]]]:
    """Each paid summary scope's raw IDs with their paid dates."""
    return {
        scope: {identifier: paid.occurrences(scope, identifier) for identifier in ids}
        for kind, (metric, _) in SUMMARY_FIELDS.items()
        for scope in (f"google.{metric}",)
        if (ids := paid.raw_ids(scope))
    }


def replay_statements(
    session: AsyncSession, paid: boundary.PaidReplay, window: DashboardWindow, zone: ZoneInfo
) -> dict[str, Any]:
    """The reads the traced Google collection makes when it replays ``paid`` over
    ``window`` (``daily_values`` with every metric), by the names its readers ask the
    plan for (``PaidReplay.prefetched``): a request that receives them earlier, as arms
    of one statement, replays without a read of its own."""
    sources = DashboardSources()
    trace = ArchiveTrace(builder=boundary.AdmissionBuilder(), paid=paid)
    found: dict[str, Any] = {}
    kinds = tuple(SUMMARY_FIELDS)
    ids = sorted({i for kind in kinds for i in paid.raw_ids(f"google.{SUMMARY_FIELDS[kind][0]}")})
    if ids:
        dates = window.first, window.following
        found["google.summary"] = paid_summary_statement(session, dates, sources, kinds, ids)
        ranked = plan_rank_statement(session, *dates, kinds, paid_days(paid))
        if ranked is not None:
            found["google.summary.ranks"] = ranked
    last = window.following - timedelta(days=1)
    calendar = CalendarRead(end_date=last, zone=zone, sources=sources)
    if (steps := _step_query(session, window, calendar, trace)) is not None:
        found["google.steps"] = steps
    if paid_ids := paid.raw_ids("google.sleep_seconds"):
        found["google.sleep"] = _sleep_query(
            window, sources, traced=True, session=session, paid_ids=paid_ids
        )
    return found


async def daily_values(
    session: AsyncSession,
    window: DashboardWindow,
    end_date: date,
    zone: ZoneInfo,
    sources: DashboardSources,
    trace: ArchiveTrace | None = None,
) -> tuple[DailyRead, ...]:
    """Read requested metrics separately per platform for the shared policy resolver."""
    mixed = {"steps", "sleep_seconds"}.intersection(sources.metrics) and any(
        metric in sources.metrics for metric, _ in SUMMARY_FIELDS.values()
    )
    if trace is not None and (trace.builder is not None or (mixed and trace.budget is not None)):
        with trace.atomic() as staged:
            return await _daily_values(session, window, end_date, zone, sources, staged)
    return await _daily_values(session, window, end_date, zone, sources, trace)


async def _daily_values(
    session: AsyncSession,
    window: DashboardWindow,
    end_date: date,
    zone: ZoneInfo,
    sources: DashboardSources,
    trace: ArchiveTrace | None,
) -> tuple[DailyRead, ...]:
    reads: dict[str, DailyRead] = {}
    # A replay reads in the selected build's (budgeted) order: summaries first.
    budgeted = trace is not None and (trace.budget is not None or trace.paid is not None)
    if budgeted:
        await read_summaries(session, window, sources, reads, trace, timezone=zone.key)
    if "steps" in sources.metrics:
        calendar = CalendarRead(end_date=end_date, zone=zone, sources=sources)
        # Hour packets serve the default read; source-deleted and traced reads stay raw.
        if trace is None:
            packed = await packed_steps(session, window, reads, calendar)
        else:
            packed = trace.dashboard_step_packets and await packed_steps(
                session, window, reads, calendar, trace=trace
            )
        if not packed:
            await read_steps(session, window, reads, calendar=calendar, trace=trace)
    if "sleep_seconds" in sources.metrics:
        await read_sleep(session, window, zone, sources, reads, trace)
    if not budgeted:
        await read_summaries(session, window, sources, reads, trace, timezone=zone.key)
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
        select(sql_cast(RawHealthData.raw_json, Text))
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
            await self.consume(exact_json_loads(record) async for record in records)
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
                record = exact_json_loads(record)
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
    earliest = latest = None
    # The candidate reader yields eligible measurements in civil day order.
    async with aclosing(_summary_candidates(session, date.min, following, sources)) as daily:
        async for day, _, measurement in daily:
            if measurement.value is not None:
                earliest = earliest or day
                latest = day
    return ArchiveBounds(earliest, latest)
