"""Build Apple sleep sessions from staged fragments before assigning wake days."""

from collections import defaultdict
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import String, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from app.apple.records import CATEGORY, EXPORT, HAE, HAE_METRIC
from app.core.daily_operands import exact_json_loads
from app.core.providers import APPLE, HEALTH_KIT, apple_record_key
from app.core.timeutil import as_utc, microseconds
from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.health import SleepSession
from app.services import readers as boundary
from app.services.readers import (
    ArchiveTrace,
    DailyInputBudget,
    InputEvidence,
    SleepInput,
    checked_dates,
    daily_input_row,
    projection_id,
    raw_reference,
)

from .apple_coverage import largest_disjoint_total
from .apple_normalize_validation import RejectedRow, prepare_measurements
from .apple_normalize_values import (
    ASLEEP_STAGES,
    HAE_END_FIELDS,
    NIGHT,
    channel_of,
    night_total,
    sleep_stage,
)
from .apple_raw_reading import latest_hae_metric

SESSION_GAP = timedelta(hours=1)
_ORIGIN = datetime.min.replace(tzinfo=UTC)
_NIGHT_MEMBERS = ("totalSleep", "asleep", "core", "deep", "rem")
type SummarySource = tuple[str | None, str | None, str | None]


@dataclass
class AppleSleep:
    start: datetime
    end: datetime
    micros: int
    channel: str | None
    device: str | None
    point: str = field(default="", kw_only=True)
    summarized: bool = False
    source_seconds: Fraction | None = field(default=None, kw_only=True)
    asleep_until: datetime | None = None
    evidence_ids: set[str] | None = None
    origins: set[boundary.Origin] = field(default_factory=set)
    fragments: list[tuple[datetime, datetime, str, str]] = field(default_factory=list)
    witnesses_admitted: bool = True

    def add_stage(self, start: datetime, end: datetime, *, asleep: bool) -> None:
        self.end = max(self.end, end)
        if asleep:
            # Fragments arrive in start order. Only the uncovered tail adds sleep.
            covered = max(start, self.asleep_until or start)
            self.micros += max(0, microseconds(end - covered))
            self.asleep_until = max(covered, end)

    @property
    def seconds(self) -> float:
        return self.micros / 1_000_000

    @property
    def measured(self) -> bool:
        return self.summarized or self.asleep_until is not None

    def reaches_edge(self, since: datetime | None) -> bool:
        return since is not None and since > _ORIGIN and self.start - since < SESSION_GAP

    def closes_before(self, stop: datetime, since: datetime | None) -> bool:
        return self.end < stop and (self.measured or self.reaches_edge(since))


@dataclass(frozen=True)
class _AdmittedSleep:
    normalized: tuple[UUID, ...]
    raw: frozenset[int]

    def includes(self, raw_id: int | None) -> bool:
        # A normalized-only witness is itself an admitted input.
        return raw_id is None or raw_id in self.raw


def _summary(
    start: datetime,
    end: datetime,
    channel: str | None,
    device: str | None,
    duration: Decimal | None,
    *,
    point: str = "",
) -> AppleSleep | None:
    if duration is None or not duration.is_finite() or duration < 0:
        return None
    return AppleSleep(
        start,
        end,
        min(microseconds(end - start), int(Fraction(duration) * 1_000_000)),
        channel,
        device,
        point=point,
        summarized=True,
        source_seconds=Fraction(duration),
    )


def single_raw_version(projection_key: InstrumentedAttribute[str], export_kind: str):
    """A namespaced projection can name raw evidence only with an unambiguous version."""
    raw = AppleRawRecord.__table__.alias("apple_origin")
    matches = []
    for channel, kind in ((EXPORT, export_kind), (HAE, HAE_METRIC)):
        prefix = apple_record_key(channel, kind, "")
        matches.append(
            and_(
                func.substr(projection_key, 1, len(prefix)) == prefix,
                raw.c.channel == channel,
                raw.c.kind == kind,
                raw.c.key == func.substr(projection_key, len(prefix) + 1),
            )
        )
    versions = select(raw.c.id).where(or_(*matches)).order_by(raw.c.id).correlate_except(raw)
    return case(
        (
            versions.limit(1).offset(1).scalar_subquery().is_(None),
            versions.limit(1).scalar_subquery(),
        )
    )


def apple_input_id(
    kind: str,
    row_id: UUID,
    raw_id: int | None,
    sha: str | None,
    fields: tuple[tuple[str, object], ...],
    *times: datetime,
) -> str:
    return raw_reference("apple", raw_id, sha) or projection_id(
        "apple", kind, row_id, fields, *times
    )


def apple_origin(
    witness: str, table: str, raw: tuple[int | None, str | None], row_id: UUID, point: str
) -> boundary.Origin:
    raw_id, sha = raw
    if raw_id is not None and sha is not None and raw_reference("apple", raw_id, sha) == witness:
        return boundary.Origin(AppleRawRecord.__tablename__, str(raw_id), sha, point, witness)
    return boundary.Origin(table, str(row_id), witness, point, witness)


def _summary_query(
    stop: datetime,
    since: datetime | None,
    *,
    traced: bool = False,
    include_ineligible: bool = False,
):
    row, raw = SleepSession, AppleRawRecord
    point = raw.body["point"]
    query = (
        select(
            row.start_time,
            row.end_time,
            row.source_record_id,
            row.device,
            row.duration_seconds,
            raw.id,
            raw.body["aggregation"].as_string(),
            point["source"].as_string(),
            point["device"].as_string(),
            row.google_data_point_id,
            raw.body["units"].as_string(),
            *(cast(point.op("->")(name), String) for name in _NIGHT_MEMBERS),
        )
        .join_from(row, raw, raw.id == latest_hae_metric(row.google_data_point_id), isouter=True)
        .where(
            row.provider == APPLE,
            *((row.is_quarantined.is_(False),) if not include_ineligible else ()),
            row.source_record_id.endswith(f":{NIGHT}"),
            *((row.end_time > row.start_time,) if not include_ineligible else ()),
            row.end_time < stop,
        )
    )
    if traced:
        query = query.add_columns(
            row.id,
            case(
                (raw.id == single_raw_version(row.google_data_point_id, CATEGORY), raw.body_sha256)
            ),
        )
    if since is not None:
        query = query.where(row.end_time >= since)
    return query


def _valid_night(unit: str | None, members: list) -> bool:
    values = {
        name: exact_json_loads(token, reject_unrepresentable=True)
        for name, token in zip(_NIGHT_MEMBERS, members[: len(_NIGHT_MEMBERS)], strict=True)
        if token is not None
    }
    duration = {"duration_seconds": night_total(values, unit)}
    try:
        prepare_measurements(SleepSession, duration)
    except RejectedRow:
        return False
    return duration["duration_seconds"] is not None


async def _sleep_summaries(
    session: AsyncSession,
    stop: datetime,
    since: datetime | None,
    *,
    traced: bool = False,
    admitted: _AdmittedSleep | None = None,
) -> AsyncGenerator[AppleSleep, None]:
    query = _summary_query(stop, since, traced=traced)
    if admitted is not None:
        query = query.where(database(session).among(SleepSession.id, admitted.normalized))
    row, order = SleepSession, database(session).archive_order
    rows = await session.stream(
        query.order_by(
            row.end_time,
            AppleRawRecord.id.desc().nulls_last(),
            row.start_time,
            order(row.source_record_id).nulls_last(),
            order(row.google_data_point_id),
        ),
        execution_options={
            "yield_per": 1000,
        },
    )
    previous_end = None
    groups: set[tuple[str | None, str | None, SummarySource]] = set()
    try:
        async for (
            left,
            right,
            key,
            device,
            duration,
            raw_id,
            aggregation,
            source,
            raw_device,
            point,
            unit,
            *members,
        ) in rows:
            start, end = as_utc(left), as_utc(right)
            if end != previous_end:
                groups.clear()
                previous_end = end
            channel = channel_of(key)
            if raw_id is not None:
                evidence = (source, raw_device, aggregation)
                # Positive intervals with the same end always overlap. Reverse raw
                # ID order selects the latest evidence even after a projection replay.
                group = (channel, device, evidence)
                if group in groups:
                    continue
                groups.add(group)
                if not _valid_night(unit, members):
                    continue
            if (
                summary := _summary(start, end, channel, device, duration, point=point)
            ) is not None:
                if traced:
                    row_id, sha = members[len(_NIGHT_MEMBERS) :]
                    if admitted is not None and not admitted.includes(raw_id):
                        continue
                    witness = apple_input_id(
                        "sleep", row_id, raw_id, sha, (("duration_seconds", duration),), start, end
                    )
                    summary.evidence_ids = {witness}
                    summary.origins.add(
                        apple_origin(witness, row.__tablename__, (raw_id, sha), row_id, point)
                    )
                yield summary
    finally:
        await rows.close()


_STAGE_GUARD = aliased(AppleRawRecord, name="sleep_interval_origin")


def _stage_query(
    stop: datetime,
    since: datetime | None,
    *,
    traced: bool = False,
    include_ineligible: bool = False,
):
    row = SleepSession
    lookahead = stop + min(SESSION_GAP, datetime.max.replace(tzinfo=UTC) - stop)
    guard = _STAGE_GUARD
    query = (
        select(
            row.start_time,
            row.end_time,
            row.source_record_id,
            row.device,
            row.google_data_point_id,
            guard.start_time,
            guard.end_time,
            or_(*(guard.body["point"].op("->")(name).is_not(None) for name in HAE_END_FIELDS)),
        )
        .join_from(
            row, guard, guard.id == latest_hae_metric(row.google_data_point_id), isouter=True
        )
        .where(
            row.provider == APPLE,
            *((row.is_quarantined.is_(False),) if not include_ineligible else ()),
            row.start_time < lookahead,
            *((row.end_time > row.start_time,) if not include_ineligible else ()),
            ~row.source_record_id.endswith(f":{NIGHT}"),
        )
    )
    if traced or include_ineligible:
        raw = AppleRawRecord
        query = query.add_columns(row.id, raw.id, raw.body_sha256, guard.id).join_from(
            row,
            raw,
            raw.id == single_raw_version(row.google_data_point_id, CATEGORY),
            isouter=True,
        )
    if since is not None:
        query = query.where(row.end_time >= since)
    return query


def _stage_order(session: AsyncSession) -> tuple:
    row, dialect = SleepSession, database(session)
    source = row.source_record_id
    separator = dialect.archive_separator(func.coalesce(source, ""), ":")
    channel = case((separator > 0, func.substr(source, 1, separator - 1)), else_=source)
    stage = case(
        *((source.endswith(f":{name}"), name) for name in (*ASLEEP_STAGES, "awake")),
        else_=source,
    )
    order = dialect.archive_order
    return (
        row.start_time,
        row.end_time,
        order(channel).nulls_last(),
        order(row.device).nulls_last(),
        order(stage).nulls_last(),
        order(source).nulls_last(),
        order(row.google_data_point_id),
    )


async def sleep_sessions(
    session: AsyncSession,
    stop: datetime,
    *,
    since: datetime | None = None,
    traced: bool = False,
    budget: DailyInputBudget | None = None,
    admitted: _AdmittedSleep | None = None,
) -> AsyncGenerator[AppleSleep, None]:
    """Read completed sessions with UTC end before stop, one open stage group per source.

    Include lookahead so a group continuing past stop cannot appear to end in the window.
    A supplied since cuts off fragments ending earlier; callers can widen it for groups
    that touch that edge. Summary revisions are resolved independently of stage groups.
    """
    if budget is not None:
        await _preflight_range(session, stop, since, budget)
    query = _stage_query(stop, since, traced=traced)
    if admitted is not None:
        query = query.where(database(session).among(SleepSession.id, admitted.normalized))
    rows = await session.stream(
        query.order_by(*_stage_order(session)),
        execution_options={"yield_per": 1000},
    )
    groups: dict[tuple[str | None, str | None], AppleSleep] = {}
    try:
        async for left, right, key, device, point, raw_start, raw_end, supplied, *origin in rows:
            if (raw_end is None and supplied) or (raw_end is not None and raw_start == raw_end):
                continue
            start, end = as_utc(left), as_utc(right)
            stage, channel = sleep_stage(key), channel_of(key)
            if stage in ASLEEP_STAGES or stage == "awake":
                group = groups.get((channel, device))
                if group is None or start - group.end >= SESSION_GAP:
                    if group is not None and group.closes_before(stop, since):
                        yield group
                    group = groups[channel, device] = AppleSleep(
                        start,
                        end,
                        0,
                        channel,
                        device,
                        point=point,
                        evidence_ids=set() if traced else None,
                    )
                group.add_stage(start, end, asleep=stage in ASLEEP_STAGES)
                if group.evidence_ids is not None:
                    row_id, raw_id, sha, guard_id = origin
                    witness = apple_input_id(
                        "sleep", row_id, raw_id, sha, (("stage", stage),), start, end
                    )
                    group.evidence_ids.add(witness)
                    group.origins.add(
                        apple_origin(
                            witness, SleepSession.__tablename__, (raw_id, sha), row_id, point
                        )
                    )
                    if stage is not None:
                        group.fragments.append((start, end, stage, witness))
                    if admitted is not None:
                        group.witnesses_admitted &= admitted.includes(raw_id) and admitted.includes(
                            guard_id
                        )
        for group in groups.values():
            if group.closes_before(stop, since):
                yield group
    finally:
        await rows.close()
    async with aclosing(
        _sleep_summaries(session, stop, since, traced=traced, admitted=admitted)
    ) as summaries:
        async for summary in summaries:
            yield summary


async def recover_apple_sleep(
    session: AsyncSession, stop: datetime, members: dict[tuple[str, object], int]
) -> list[SleepInput]:
    admitted = _AdmittedSleep(
        tuple(UUID(str(key)) for table, key in members if table == SleepSession.__tablename__),
        frozenset(int(str(key)) for table, key in members if table == AppleRawRecord.__tablename__),
    )
    items = [
        group for group in await _paid_groups(session, stop, admitted) if group.witnesses_admitted
    ]
    return [_sleep_input(group) for group in sorted(items, key=_group_order)]


async def _paid_groups(
    session: AsyncSession, stop: datetime, admitted: _AdmittedSleep
) -> list[AppleSleep]:
    """The paid fragment read: only admitted sessions, grouped once, never widened."""
    if not admitted.normalized:
        return []
    async with aclosing(sleep_sessions(session, stop, traced=True, admitted=admitted)) as groups:
        return [group async for group in groups]


async def _replayed_sleep_days(
    session: AsyncSession, start: datetime, stop: datetime, zone: ZoneInfo, trace: ArchiveTrace
) -> dict[date, float]:
    """A replay reuses the recovery read of the window's paid fragments once.

    Each group belongs wholly to its wake date: every one of its inputs must be paid
    there, so a neighbouring date's payment cannot complete it."""
    paid, scope = trace.paid, "apple.sleep_seconds"
    if paid is None:
        raise ValueError("replay_without_paid_inputs")
    admitted = _AdmittedSleep(
        tuple(UUID(str(key)) for key in paid.ids(scope, SleepSession.__tablename__)),
        frozenset(int(str(key)) for key in paid.ids(scope, AppleRawRecord.__tablename__)),
    )
    days: dict[date, list[AppleSleep]] = defaultdict(list)
    for item in await _paid_groups(session, stop, admitted):
        if item.end < start or not item.measured:
            continue
        with checked_dates():
            day = item.end.astimezone(zone).date()
        if not paid.admitted(day, scope):
            continue
        if not item.witnesses_admitted:
            paid.refuse()
        for origin in item.origins:
            paid.require(day, scope, origin.table, origin.identifier)
        days[day].append(item)
    return {day: _sleep_day(day, zone, items, trace) for day, items in days.items()}


def _group_order(item: AppleSleep) -> tuple:
    if item.summarized:
        return (True,)
    return (
        False,
        item.start,
        item.end,
        item.channel is None,
        item.channel or "",
        item.device is None,
        item.device or "",
        item.point,
    )


def _sleep_input(item: AppleSleep) -> SleepInput:
    branch = "summary" if item.summarized else "stages"
    evidence = InputEvidence(f"apple/sleep/{branch}/1", tuple(sorted(item.evidence_ids or ())))
    return SleepInput(
        item.start,
        item.end,
        item.seconds,
        ("from_normalized_columns",),
        evidence,
        tuple(item.fragments),
        exact_seconds=Fraction(item.micros, 1_000_000),
        identity=(
            "1" if item.channel is None else "0",
            item.channel or "",
            "1" if item.device is None else "0",
            item.device or "",
            item.point,
        ),
    )


async def _preflight_range(
    session: AsyncSession, stop: datetime, since: datetime | None, budget: DailyInputBudget
) -> None:
    row, raw = SleepSession, AppleRawRecord
    normalized = daily_input_row(
        session,
        row.__tablename__,
        row.id,
        row.start_time,
        row.end_time,
        row.source_record_id,
        row.device,
        row.duration_seconds,
    )
    origin = daily_input_row(session, raw.__tablename__, raw.id, raw.body)
    guard = _STAGE_GUARD
    guard_input = daily_input_row(session, raw.__tablename__, guard.id, guard.body)
    stages = _stage_query(stop, since, include_ineligible=True)
    summaries = _summary_query(stop, since, include_ineligible=True)
    stage_origins = stages.with_only_columns(*origin.selected_columns).union_all(
        stages.where(guard.id.is_not(None), guard.id.is_distinct_from(raw.id)).with_only_columns(
            *guard_input.selected_columns
        )
    )
    with budget.scope("apple", "sleep_seconds"):
        for probe in (
            stages.with_only_columns(*normalized.selected_columns),
            select(stage_origins.subquery()),
            summaries.with_only_columns(*normalized.selected_columns),
            summaries.with_only_columns(*origin.selected_columns),
        ):
            await budget.preflight(session, probe)


_INITIAL_REACH = timedelta(days=1)


async def preflight_sleep_days(
    session: AsyncSession, start: datetime, stop: datetime, budget: DailyInputBudget
) -> None:
    since = start - min(_INITIAL_REACH, start - _ORIGIN)
    await _preflight_range(session, stop, since, budget)


async def preflight_sleep_edges(
    session: AsyncSession, start: datetime, stop: datetime, budget: DailyInputBudget
) -> None:
    """The real read's guarded edge expansion (``sleep_days``) as a preflight, for a
    replay's preparation: charge the initial reach, and while a stage group of the window
    starts within an hour of the reach's lower edge, double the reach and charge the
    wider range. Only metadata is read; nothing widens when no group touches the edge."""
    reach = _INITIAL_REACH
    while True:
        since = start - min(reach, start - _ORIGIN)
        await _preflight_range(session, stop, since, budget)
        if not await _reaches_edge(session, start, stop, since):
            return
        reach *= 2


async def _reaches_edge(
    session: AsyncSession, start: datetime, stop: datetime, since: datetime
) -> bool:
    async with aclosing(sleep_sessions(session, stop, since=since)) as groups:
        async for item in groups:
            if item.end >= start and not item.summarized and item.reaches_edge(since):
                return True
    return False


async def sleep_days(
    session: AsyncSession,
    start: datetime,
    stop: datetime,
    zone: ZoneInfo,
    *,
    trace: ArchiveTrace | None = None,
) -> dict[date, float]:
    """Assign sessions to their ending day and combine only disjoint coverage."""
    if trace is not None and trace.paid is not None:
        return await _replayed_sleep_days(session, start, stop, zone, trace)
    reach = _INITIAL_REACH
    while True:
        since = start - min(reach, start - _ORIGIN)
        days: dict[date, list[AppleSleep]] = defaultdict(list)
        widen = False
        async with aclosing(
            sleep_sessions(
                session,
                stop,
                since=since,
                traced=trace is not None,
                # The initial range was charged before any archive read.
                budget=trace.budget if trace is not None and reach > _INITIAL_REACH else None,
            )
        ) as sessions:
            async for item in sessions:
                if item.end < start:
                    continue
                if not item.summarized and item.reaches_edge(since):
                    widen = True
                    break
                if not item.measured:
                    continue
                with checked_dates():
                    day = item.end.astimezone(zone).date()
                days[day].append(item)
        if not widen:
            break
        reach *= 2
    return {day: _sleep_day(day, zone, items, trace) for day, items in days.items()}


def _sleep_day(day: date, zone: ZoneInfo, items: list[AppleSleep], trace: ArchiveTrace | None):
    micros = largest_disjoint_total(((item.start, item.end, item.micros) for item in items), zero=0)
    if trace is None:
        return micros / 1_000_000
    items = sorted(items, key=_group_order)
    sessions = []
    for ordinal, item in enumerate(items):
        session = _sleep_input(item)
        trace.add_sleep(day, HEALTH_KIT, session)
        if trace.builder is not None:
            sessions.append(_sleep_term(item, session, ordinal))
    if trace.builder is not None:
        cell = boundary.CellKey(
            day,
            zone.key,
            APPLE,
            "sleep_seconds",
            HEALTH_KIT,
            "estimated_asleep_duration",
            "selected_sleep_duration/1",
        )
        published = boundary.PublishedCell(
            cell, Fraction(micros, 1_000_000), micros / 1_000_000, "wake_day", "asleep_seconds"
        )
        origins = _ordered_origins({origin for session in sessions for origin in session.origins})
        trace.builder.record_aggregate(published, origins, sessions=tuple(sessions))
    return micros / 1_000_000


def _ordered_origins(origins: set[boundary.Origin]) -> tuple[boundary.Origin, ...]:
    return boundary.daily_admission.logical_order(origins)


def _sleep_term(item: AppleSleep, session: SleepInput, ordinal: int) -> boundary.Member:
    origins = _ordered_origins(item.origins)
    exact = Fraction(item.micros, 1_000_000)
    span = session.start, session.end
    field = "duration_seconds" if item.summarized else "asleep_stages"
    key = boundary.TermKey(origins[0], field, session.evidence.method_version, ordinal)
    return boundary.Member(
        key,
        "sleep",
        exact,
        item.source_seconds if item.source_seconds is not None else exact,
        span,
        span,
        origins,
        False,
        None,
        None,
        False,
        session.assumptions,
        {"fragments": session.fragments, "identity": session.identity},
        {"value": session.value},
    )
