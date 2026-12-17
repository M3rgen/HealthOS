"""Read daily sleep against published source signs before SQL/float rounding."""

from collections import defaultdict
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import DecimalException, InvalidOperation
from fractions import Fraction
from json import loads
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Select, String, func, literal, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import Subquery

from app.core.daily_operands import (
    bounded_json_integer,
    exact_json_loads,
    fit_numeric,
    sleep_operand,
)
from app.core.providers import GARMIN
from app.core.timeutil import as_utc, microseconds
from app.db.dialect import PostgreSQL, database
from app.models.garmin import GarminRawRecord
from app.models.health import SleepSession
from app.services import readers as boundary
from app.services.interpretation import (
    SleepAccumulator,
    SleepEstimate,
    SleepMeasure,
    normalized_sleep_number,
    sleep_measure,
)
from app.services.readers import (
    ArchiveTrace,
    InputEvidence,
    SleepInput,
    projection_id,
    raw_reference,
    sleep_wake_filter,
)
from app.services.shared import finite_scale

from .garmin_daily_input import (
    daily_input_publication,
    daily_input_rows,
    daily_raw_identity,
    native_origin,
    publication_resolves,
)
from .garmin_versions import current_row

_SLEEP_BATCH = 1000
_SLEEP_KINDS = ("sleep", "sleep-summaries")


def _raw_number(source: str | None) -> Fraction | None:
    # Decode just the selected JSON member, before the driver can round it.
    decoded = exact_json_loads(source, reject_unrepresentable=True) if source is not None else None
    operand = sleep_operand(decoded)
    if operand is not None and fit_numeric(operand, 14, 3) is None:
        raise InvalidOperation("Sleep column overflow")
    return normalized_sleep_number(operand)


def _valid_raw_sleep(row: SleepSession, total: str | None, awake: str | None) -> bool:
    try:
        duration, awake_seconds = _raw_number(total), _raw_number(awake)
    except (DecimalException, ValueError):
        return False
    elapsed = Fraction(microseconds(as_utc(row.end_time) - as_utc(row.start_time)), 1_000_000)
    period = elapsed if duration is None else duration
    return period >= awake_seconds if awake_seconds is not None else period > 0


@dataclass(frozen=True)
class SleepScope:
    """Which sessions one sleep query may return: those waking in ``wake_ranges`` (the
    window when empty) and, for a replay, only the paid ones (``ids``)."""

    wake_ranges: tuple[tuple[datetime, datetime], ...] = ()
    ids: tuple[object, ...] | None = None


_WINDOW = SleepScope()


def _query(
    start: datetime,
    stop: datetime,
    provider: str,
    *,
    traced: bool = False,
    session: AsyncSession | None = None,
    scope: SleepScope = _WINDOW,
):
    row = SleepSession
    wake_ranges, ids = scope.wake_ranges, scope.ids
    eligible = select(row).where(
        row.provider == provider,
        current_row(row),
        row.is_quarantined.is_(False),
        sleep_wake_filter(row.end_time, wake_ranges or ((start, stop),)),
        # A replay reads only the paid sessions; bindings resolve per row afterwards.
        *((database(session).among(row.id, ids),) if ids is not None else ()),
    )
    publication = daily_input_publication(row) if provider == GARMIN else literal(None, String)
    eligible = eligible.add_columns(publication.label("publication"))
    resolved = daily_input_rows(eligible, row, "sleep", _SLEEP_KINDS)
    row = aliased(SleepSession, resolved)
    adapter = database(session)
    query = _sleep_sources(
        select(row, resolved.c.publication), resolved, row, traced=traced, adapter=adapter
    )
    # Every provider (Garmin and the normalized-only DEMO rows alike) in logical record
    # order: end, start, source record, point. The local row ID only separates rows that
    # are equal in all of these, so equal-interval sessions never follow the UUID rank.
    source, point = row.source_record_id, row.google_data_point_id
    order = database(session).archive_order if session is not None else None
    return query.order_by(
        row.end_time,
        row.start_time,
        (order(source) if order is not None else source).nulls_last(),
        order(point) if order is not None else point,
        row.id,
    )


def _sleep_sources(
    query: Select,
    resolved: Subquery,
    row: type[SleepSession],
    *,
    traced: bool,
    adapter: PostgreSQL | None = None,
) -> Select:
    query = query.select_from(resolved)
    sources = []
    for index, kind in enumerate(_SLEEP_KINDS):
        raw = aliased(GarminRawRecord, name=kind.replace("-", "_"))
        identity = daily_raw_identity(raw, kind, "sleep", resolved.c.source_record_id)
        query = query.outerjoin(
            raw, (row.provider == GARMIN) & (raw.id == resolved.c[f"input_{index}"]) & identity
        )
        sources.append(raw)
    adapter = adapter or database(None)
    query = query.add_columns(
        *(raw.id for raw in sources),
        *(adapter.json_root_truth(raw.body) for raw in sources),
        # Truthy scalar and array roots block whole-record fallback but cannot supply a session.
        *(
            func.substr(func.ltrim(sql_cast(raw.body, String), " \t\r\n"), 1, 1) == "{"
            for raw in sources
        ),
        *(
            sql_cast(raw.body.op("->")(member), String)
            for raw in sources
            for member in ("sleepTimeSeconds", "awakeSleepSeconds")
        ),
    )
    return query.add_columns(*(raw.body_sha256 for raw in sources)) if traced else query


def _sleep_source(binding: Sequence[Any]) -> tuple[str | None, str | None, list] | None:
    publication, primary_id, alternate_id, primary, alternate, *members = binding
    ids: dict[str, int | None] = dict(zip(_SLEEP_KINDS, (primary_id, alternate_id), strict=True))
    if publication is not None and not publication_resolves(publication, ids):
        return None
    # Match the converter's whole-record fallback only after resolving the map.
    branch = 0 if loads(primary, parse_int=bounded_json_integer) else 1
    if publication is not None and (
        not members[branch]
        or (branch == 1 and not loads(alternate, parse_int=bounded_json_integer))
    ):
        return None
    offset = 2 + branch * 2
    total, awake = members[offset : offset + 2]
    sha = members[6 + branch] if len(members) > 6 else None
    kind = _SLEEP_KINDS[branch]
    return total, awake, [ids[kind], sha, kind, publication is not None]


def _admitted_measure(
    row: SleepSession, binding: Sequence[Any], *, legacy: bool
) -> tuple[SleepMeasure, list] | None:
    source = _sleep_source(binding)
    if source is None:
        return None
    total, awake, origin = source
    if not legacy and not _valid_raw_sleep(row, total, awake):
        return None
    measure = sleep_measure(row, None, legacy=legacy)
    return (measure, origin) if legacy or measure.seconds is not None else None


def _session_input(
    row: SleepSession, origin: list, *, measure: SleepMeasure | None = None
) -> SleepInput:
    legacy = row.provider != GARMIN
    if measure is None:
        measure = sleep_measure(row, None, legacy=legacy)
    value = float(measure.seconds) if measure.seconds is not None else None
    exact = measure.seconds
    assumptions = measure.assumptions
    if legacy:
        accumulator = SleepAccumulator()
        accumulator.add_measure(row, measure, legacy=True)
        estimate = accumulator.result(legacy=True)
        value = estimate.seconds
        assumptions = tuple(estimate.assumptions)
        exact = None
    raw_id, sha, branch, published = origin
    archive = row.provider.lower()
    start, end = as_utc(row.start_time), as_utc(row.end_time)
    identifier = raw_reference(archive, raw_id, sha) if published else None
    fields = (("duration_seconds", row.duration_seconds), ("awake_seconds", row.awake_seconds))
    identifier = identifier or projection_id(archive, "sleep", row.id, fields, start, end)
    evidence = InputEvidence(
        f"{archive}/sleep/normalized/1", (identifier,), branch if raw_id is not None else None
    )
    return SleepInput(
        start,
        end,
        value,
        assumptions,
        evidence,
        exact_seconds=exact,
        # The logical record breaks role ties for every provider, never the local row ID.
        identity=(
            "1" if row.source_record_id is None else "0",
            row.source_record_id or "",
            row.google_data_point_id,
        ),
    )


def _trace_sleep(
    row: SleepSession,
    origin: list,
    day: date,
    trace: ArchiveTrace,
    *,
    measure: SleepMeasure | None = None,
) -> SleepInput | None:
    item = None
    if row.start_time < row.end_time:
        item = _session_input(row, origin, measure=measure)
        trace.add_sleep(day, row.provider, item)
    raw_id, sha, _, published = origin
    if trace.daily_sleep_ids is not None and raw_id is not None and not published:
        # Legacy projections supply the duration; the current raw record validates the day.
        trace.daily_sleep_ids.setdefault((day, row.provider), []).append(
            raw_reference(GARMIN.lower(), raw_id, sha)
        )

    return item


def _legacy_operands(
    row: SleepSession, item: SleepInput, measure: SleepMeasure
) -> tuple[Fraction, Fraction, float] | None:
    """A legacy normalized session's exact terms: the actual finite publication (the exact
    binary fraction of its legacy result), the normalized measure's exact operand and the
    legacy ratio the result was scaled by; no new rounding."""
    if item.value is None or measure.seconds is None:
        return None
    elapsed = (as_utc(row.end_time) - as_utc(row.start_time)).total_seconds()
    ratio = finite_scale(float(measure.seconds), 1.0, elapsed)
    if ratio is None:
        return None
    return Fraction(item.value), measure.seconds, ratio


def _sleep_member(
    row: SleepSession,
    binding: list,
    item: SleepInput,
    ordinal: int,
    measure: SleepMeasure | None = None,
) -> boundary.Member | None:
    if not item.evidence.ids:
        return None
    details: dict[str, object] = {}
    if item.exact_seconds is not None:
        operand = source = item.exact_seconds
    elif row.provider != GARMIN and measure is not None:
        # The sample data's legacy normalized route (no versioned raw origin).
        legacy = _legacy_operands(row, item, measure)
        if legacy is None:
            return None
        operand, source, ratio = legacy
        details["legacy_ratio"] = ratio
    else:
        return None
    raw_id, sha, branch, published = binding
    primary = native_origin(
        SleepSession.__tablename__,
        row.id,
        row.google_data_point_id,
        item.evidence.ids[0],
        (raw_id if published else None, sha),
    )
    validator = raw_reference("garmin", raw_id, sha) if not published else None
    origins = (primary,)
    if validator is not None:
        origins += (
            boundary.Origin(
                GarminRawRecord.__tablename__,
                str(raw_id),
                sha,
                row.source_record_id or row.google_data_point_id,
                validator,
            ),
        )
    span = item.start, item.end
    key = boundary.TermKey(primary, "asleep_seconds", item.evidence.method_version, ordinal)
    return boundary.Member(
        key,
        "sleep",
        operand,
        source,
        span,
        span,
        origins,
        False,
        None,
        None,
        False,
        item.assumptions,
        {"branch": branch, "identity": item.identity, **details},
        {"value": item.value},
    )


def _record_sleep(
    builder: boundary.AdmissionBuilder,
    cell: boundary.CellKey,
    estimate: SleepEstimate,
    members: list[boundary.Member],
) -> None:
    if not members or estimate.seconds is None:
        return
    # A legacy estimate publishes a float: its exact term is that float's binary fraction.
    exact = estimate.exact_seconds
    if exact is None:
        exact = Fraction(estimate.seconds)
    origins = {origin for member in members for origin in member.origins}
    builder.record_aggregate(
        boundary.PublishedCell(cell, exact, estimate.seconds, "wake_day", "asleep_seconds"),
        boundary.daily_admission.logical_order(origins),
        sessions=tuple(members),
    )


@dataclass
class _PendingSleep:
    trace: ArchiveTrace
    provider: str
    timezone: str
    staged: ArchiveTrace = field(init=False)
    members: dict[date, list[boundary.Member]] = field(default_factory=lambda: defaultdict(list))

    def __post_init__(self) -> None:
        self.staged = ArchiveTrace(
            daily_sleep_ids={} if self.trace.daily_sleep_ids is not None else None
        )

    def add(self, row: SleepSession, origin: list, day: date, measure: SleepMeasure) -> None:
        item = _trace_sleep(row, origin, day, self.staged, measure=measure)
        if self.trace.builder is not None and item is not None:
            group = self.members[day]
            member = _sleep_member(row, origin, item, len(group), measure)
            if member is not None:
                group.append(member)

    def finish(self, day: date, estimate: SleepEstimate) -> None:
        if self.trace.builder is not None:
            cell = boundary.CellKey(
                day,
                self.timezone,
                self.provider,
                "sleep_seconds",
                self.provider,
                "estimated_asleep_duration",
                "selected_sleep_duration/1",
            )
            _record_sleep(self.trace.builder, cell, estimate, self.members.pop(day, []))
        key = day, self.provider
        group = self.staged.sleeps.pop(key, [])
        if estimate.seconds is not None:
            self.trace.sleeps[key] = group
        if self.trace.daily_sleep_ids is not None and self.staged.daily_sleep_ids is not None:
            ids = self.staged.daily_sleep_ids.pop(key, [])
            if estimate.seconds is not None:
                self.trace.daily_sleep_ids[key] = ids


async def iter_sleep_days(
    session: AsyncSession,
    start: datetime,
    stop: datetime,
    zone: ZoneInfo,
    provider: str = GARMIN,
    *,
    trace: ArchiveTrace | None = None,
) -> AsyncGenerator[tuple[date, float], None]:
    """One query, only two raw members, no raw bodies or per-night queries.

    Completed projections own immutable inputs; only pre-projection archives use
    current observation/legacy selection. Normalized-only and DEMO rows retain
    their existing calculation. Garmin bodies never enter Google's sleep parser.
    Reject unusable Garmin sessions before they enter the wake-day sweep.

    Rows are ordered by UTC end time across all driver batches. Local
    dates need not be monotone (an offset rollback can cross midnight). Every
    Python UTC offset is strictly within +/-24 hours: once UTC reaches day D,
    no future row can wake before D-1. Finalize only days strictly before D-1.
    Thus at most three civil days retain events, even across date-line changes;
    empty calendar days require neither iteration nor queries. Ordinals avoid
    subtracting past datetime.min. The caller must close this iterator on exit.
    """
    days: dict[date, SleepAccumulator] = {}
    legacy = provider != GARMIN
    pending = _PendingSleep(trace, provider, zone.key) if trace is not None else None

    def finish(day: date) -> float | None:
        estimate = days.pop(day).result(legacy=legacy)
        if pending is not None:
            pending.finish(day, estimate)
        return estimate.seconds

    wake_ranges = trace.wake_ranges if trace is not None else ()
    paid = trace.paid if trace is not None else None
    scope = f"{provider.lower()}.sleep_seconds"
    query = _query(
        start,
        stop,
        provider,
        traced=trace is not None,
        session=session,
        scope=SleepScope(
            wake_ranges, paid.ids(scope, SleepSession.__tablename__) if paid is not None else None
        ),
    )
    rows = await session.stream(query.execution_options(yield_per=_SLEEP_BATCH))
    try:
        async for row, *binding in rows:
            end = as_utc(row.end_time)
            for day in sorted(days):
                if day.toordinal() >= end.date().toordinal() - 1:
                    break
                if (seconds := finish(day)) is not None:
                    yield day, seconds
            day = end.astimezone(zone).date()
            if paid is not None:
                # A paid session must be paid on its own wake date.
                paid.require(day, scope, SleepSession.__tablename__, row.id)
            admitted = _admitted_measure(row, binding, legacy=legacy)
            if admitted is None:
                continue
            measure, origin = admitted
            accumulator = days.get(day)
            if accumulator is None:
                accumulator = days[day] = SleepAccumulator()
            if legacy:
                accumulator.add_measure(row, measure, legacy=True)
            else:
                accumulator.add_measure(row, measure)
            if pending is not None:
                pending.add(row, origin, day, measure)
            del accumulator  # a yielded result must not keep a completed day's events alive
    finally:
        await rows.close()
    for day in sorted(days):
        if (seconds := finish(day)) is not None:
            yield day, seconds


async def sleep_days(
    session: AsyncSession, start: datetime, stop: datetime, zone: ZoneInfo, provider: str = GARMIN
) -> dict[date, float]:
    """Collect only daily values; completed days' session events are released."""
    async with aclosing(iter_sleep_days(session, start, stop, zone, provider)) as days:
        return {day: seconds async for day, seconds in days}
