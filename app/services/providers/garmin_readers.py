"""Read the Garmin rows of the shared normalized tables (``provider = 'GARMIN'``).

The Google readers find a normalized row through its ``raw_health_data`` row and so never see
a Garmin row; these readers select by provider and so never see a Google row. What they return
is fed to the precedence resolver (app/services/identities/source_precedence.py) next to the Google
values; they never sum across providers. Read-only.
"""

from __future__ import annotations

from collections.abc import Collection
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import (
    BigInteger,
    Boolean,
    ColumnElement,
    DateTime,
    Select,
    SQLColumnExpression,
    String,
    and_,
    func,
    literal,
    null,
    select,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.selectable import CTE

from app.core.providers import DEMO, GARMIN
from app.core.timeutil import as_utc
from app.models.garmin import GarminPullState, GarminRawRecord
from app.models.health import (
    ExerciseSession,
    HeartRate,
    HeartRateVariability,
    OxygenSaturation,
    RestingHeartRate,
    SleepSession,
    Steps,
)
from app.services import readers as boundary
from app.services.readers import (
    DAILY_METRICS,
    ArchiveBounds,
    ArchiveTrace,
    DailyInputBudget,
    DailyInputPreparation,
    HistoryMetric,
    InputEvidence,
    PreparedDayInputs,
    WorkoutRecord,
    checked_dates,
    daily_input_row,
    daily_window,
    sleep_wake_filter,
)
from app.services.shared import finite_number

from .garmin_daily_input import binding_day, daily_input_rows, preflight_daily_inputs
from .garmin_daily_values import SCALARS, paid_scalar_values, scalar_values
from .garmin_file_archive import file_counts
from .garmin_heart_values import heart_values
from .garmin_sleep_values import iter_sleep_days
from .garmin_steps import step_values
from .garmin_versions import current_row
from .garmin_workout_values import workout_values

_DAILY_SCALARS = {"steps": (Steps, Steps.count, "steps", (("steps", ()),)), **SCALARS}


def _float(value: Decimal | None) -> float | None:
    return finite_number(value) if value is not None else None


@dataclass(frozen=True)
class DailyReading:
    metrics: Collection[str]
    provider: str
    trace: ArchiveTrace | None = None
    prepared: PreparedDayInputs | None = field(default=None, kw_only=True)
    wake_ranges: tuple[tuple[datetime, datetime], ...] = field(default=(), kw_only=True)


async def daily_values(
    session: AsyncSession,
    first: date,
    last: date,
    zone: ZoneInfo,
    *,
    metrics: Collection[str] = DAILY_METRICS,
    provider: str = GARMIN,
) -> dict[date, dict[str, float]]:
    return await read_daily_values(session, first, last, zone, DailyReading(metrics, provider))


async def preflight_daily(
    session: AsyncSession,
    first: date,
    last: date,
    zone: ZoneInfo,
    reading: DailyReading,
    budget: DailyInputBudget,
) -> None:
    provider = reading.provider
    for metric in reading.metrics:
        if metric not in _DAILY_SCALARS:
            continue
        with budget.scope(provider.lower(), metric):
            prepared = reading.prepared
            if prepared is not None:
                if not prepared.occupied(provider, metric):
                    continue
                prepared.charge(budget, provider, metric)
            model, column, kind, sources = _DAILY_SCALARS[metric]
            scope = (
                model.provider == provider,
                model.source_record_id >= _scalar_key(kind, first),
                model.source_record_id <= _scalar_key(kind, last),
            )
            normalized = (
                _scalar_candidates(session, model, column).where(*scope)
                if prepared is None
                else None
            )
            inputs = (
                daily_input_rows(
                    select(model.source_record_id).where(*scope),
                    model,
                    kind,
                    [source for source, _ in sources],
                    first,
                    last,
                )
                if provider == GARMIN
                else None
            )
            await preflight_daily_inputs(session, budget, normalized, inputs)
    if "sleep_seconds" in reading.metrics:
        ranges = reading.wake_ranges or (
            (daily_window(first, 1, zone).start, daily_window(last, 1, zone).stop),
        )
        with budget.scope(provider.lower(), "sleep_seconds"):
            await _preflight_sleep(session, budget, ranges, provider, prepared=reading.prepared)


async def _preflight_sleep(
    session: AsyncSession,
    budget: DailyInputBudget,
    ranges: tuple[tuple[datetime, datetime], ...],
    provider: str,
    *,
    prepared: PreparedDayInputs | None = None,
) -> None:
    row = SleepSession
    scope = row.provider == provider, sleep_wake_filter(row.end_time, ranges)
    if prepared is not None:
        if not prepared.occupied(provider, "sleep_seconds"):
            return
        prepared.charge(budget, provider, "sleep_seconds")
    normalized = _sleep_candidates(session).where(*scope) if prepared is None else None
    inputs = (
        daily_input_rows(
            select(row.source_record_id).where(*scope), row, "sleep", ("sleep", "sleep-summaries")
        )
        if provider == GARMIN
        else None
    )
    await preflight_daily_inputs(session, budget, normalized, inputs)


def _scalar_candidates(
    session: AsyncSession,
    model: type[Steps | RestingHeartRate | HeartRateVariability | OxygenSaturation],
    column: SQLColumnExpression,
):
    return daily_input_row(session, model.__tablename__, model.id, model.source_record_id, column)


def _scalar_key(kind: str, day: date | ColumnElement[str]):
    prefix = f"{kind}:"
    return prefix + day.isoformat() if isinstance(day, date) else literal(prefix) + day


def _wake_scope(
    start: datetime | ColumnElement[datetime], stop: datetime | ColumnElement[datetime]
):
    return SleepSession.end_time >= start, SleepSession.end_time < stop


def _sleep_candidates(session: AsyncSession):
    row = SleepSession
    return daily_input_row(
        session,
        row.__tablename__,
        row.id,
        row.start_time,
        row.end_time,
        row.duration_seconds,
        row.awake_seconds,
    )


async def prepare_direct_daily(
    session: AsyncSession, days: CTE, preparation: DailyInputPreparation
) -> bool:
    for metric, (model, column, kind, _) in _DAILY_SCALARS.items():
        statement = (
            _scalar_candidates(session, model, column)
            .join_from(model, days, model.source_record_id == _scalar_key(kind, days.c.day_key))
            .where(model.provider.in_((GARMIN, DEMO)))
            .add_columns(days.c.day, model.provider, literal(metric))
        )
        if not await preparation.collect(session, statement):
            return False
    row = SleepSession
    statement = (
        _sleep_candidates(session)
        .join_from(row, days, and_(*_wake_scope(days.c.start, days.c.stop)))
        .where(row.provider.in_((GARMIN, DEMO)))
        .add_columns(days.c.day, row.provider, literal("sleep_seconds"))
    )
    return await preparation.collect(session, statement)


def direct_presence(days: Any, scopes: list[str]) -> dict[str, list[Select]]:
    """Garmin's and the sample data's normalized candidates of each requested scope by
    window date, as descriptor arms (date, no start, scope, table, ID, zero cost): a date
    without a normalized candidate has no bound raw input either. ``days`` carries the
    window's (day, start, stop) relation."""
    providers = {"garmin": GARMIN, "demo": DEMO}
    found: dict[str, list[Select]] = {}
    for scope in scopes:
        archive, _, metric = scope.partition(".")
        provider = providers.get(archive)
        if provider is None:
            continue
        if metric == "sleep_seconds":
            row = SleepSession
            arm = (
                _presence_row(scope, row.__tablename__, days.c.day, row.id)
                .select_from(row)
                .join(days, and_(*_wake_scope(days.c.start, days.c.stop)))
                .where(row.provider == provider)
            )
        else:
            model, _, kind, _ = _DAILY_SCALARS[metric]
            arm = (
                _presence_row(scope, model.__tablename__, days.c.day, model.id)
                .select_from(model)
                .join(days, model.source_record_id == _scalar_key(kind, days.c.day))
                .where(model.provider == provider)
            )
        found.setdefault(metric, []).append(arm)
    return found


def _presence_row(scope: str, table: str, day: Any, identifier: Any) -> Select:
    return select(
        day,
        sql_cast(null(), DateTime(timezone=True)),
        literal(scope),
        literal(table),
        identifier,
        literal(0, BigInteger),
        # No raw kind, version or eligibility: a presence arm proves absence only.
        sql_cast(null(), String),
        sql_cast(null(), String),
        sql_cast(null(), Boolean),
    )


async def read_daily_values(
    session: AsyncSession,
    first: date,
    last: date,
    zone: ZoneInfo,
    reading: DailyReading,
) -> dict[date, dict[str, float]]:
    """day -> {metric: value} from Garmin's daily rows: ``steps`` (the civil day's total),
    ``resting_bpm``, ``hrv_ms`` and ``spo2`` by the record's calendar day, ``sleep_seconds``
    by the night's wake-up day in ``zone`` (the dashboard's rule), asleep time estimated as
    the dashboard does from the stage columns (``sleep_estimate``). Only ``metrics`` are read.
    ``provider`` reads another provider's rows of the same shape (the sample data, ``DEMO``)."""
    metrics, provider, trace = reading.metrics, reading.provider, reading.trace
    paid = trace.paid if trace is not None else None
    archive = provider.lower()
    days: dict[date, dict[str, float]] = {}
    for metric in ("steps", *SCALARS):
        if metric not in metrics:
            continue
        if paid is not None and not _paid_in(paid, archive, metric, first, last):
            continue
        evidence = {} if trace is not None else None
        # A replay reads only the rows its window paid for.
        model = _DAILY_SCALARS[metric][0]
        ids = paid.ids(f"{archive}.{metric}", model.__tablename__) if paid is not None else None
        stream = (
            step_values(session, first, last, provider, evidence=evidence, ids=ids)
            if metric == "steps"
            else scalar_values(session, metric, first, last, provider, evidence=evidence)
            if ids is None
            else paid_scalar_values(
                session, metric, (first, last), provider, evidence=evidence, ids=ids
            )
        )
        async with aclosing(stream) as values:
            async for key, value in values:
                day = binding_day(key, _DAILY_SCALARS[metric][2])
                origin = evidence.pop(key) if evidence is not None else None
                if paid is not None and (
                    day is None or not paid.admitted(day, f"{archive}.{metric}")
                ):
                    continue
                if day is not None and first <= day <= last:
                    days.setdefault(day, {})[metric] = value
                    if trace is not None and origin is not None:
                        trace.scalars[day, metric, provider] = origin
        if trace is not None and trace.builder is not None:
            _record_final_daily(trace.builder, days, metric, (provider, zone.key), trace.scalars)
    if "sleep_seconds" not in metrics or (
        paid is not None and not _paid_in(paid, archive, "sleep_seconds", first, last)
    ):
        return days
    # Sleep by wake-up day: the nights that end inside the window's civil days.
    if reading.wake_ranges:
        start, stop = reading.wake_ranges[0][0], reading.wake_ranges[-1][1]
    else:
        start = datetime.combine(first, time.min, zone).astimezone(UTC)
        stop = datetime.combine(last + timedelta(days=1), time.min, zone).astimezone(UTC)
    async with aclosing(
        iter_sleep_days(session, start, stop, zone, provider, trace=trace)
    ) as values:
        async for day, seconds in values:
            if first <= day <= last:
                days.setdefault(day, {})["sleep_seconds"] = seconds
    return days


def _paid_in(paid: boundary.PaidReplay, archive: str, metric: str, first: date, last: date) -> bool:
    """A replay reads a direct scope only where its window paid for one of its dates."""
    return any(
        paid.admitted(date.fromordinal(ordinal), f"{archive}.{metric}")
        for ordinal in range(first.toordinal(), last.toordinal() + 1)
    )


def _record_final_daily(
    builder: boundary.AdmissionBuilder,
    days: dict[date, dict[str, float]],
    metric: str,
    adapter: tuple[str, str],
    evidence: dict[tuple[date, str, str], InputEvidence],
) -> None:
    provider, timezone = adapter
    for day, metrics in days.items():
        if metric in metrics:
            _record_daily(
                builder,
                (day, timezone),
                metric,
                provider,
                metrics[metric],
                evidence[day, metric, provider],
            )


def _record_daily(
    builder: boundary.AdmissionBuilder,
    day: tuple[date, str],
    metric: str,
    provider: str,
    value: float,
    evidence: InputEvidence,
) -> None:
    native = evidence.native_measurement()
    if native is None:
        return
    definition = evidence.definition or ("RMSSD" if metric == "hrv_ms" else "resting_heart_rate")
    key = boundary.CellKey(*day, provider, metric, provider, definition, evidence.method_version)
    builder.record_aggregate(
        boundary.PublishedCell(key, native.exact, value, "civil_day_summary", native.field),
        native.origins,
    )


async def heart_rate_samples(
    session: AsyncSession, start: datetime, stop: datetime, provider: str = GARMIN
) -> list[tuple[datetime, float]]:
    """Current Garmin samples in ``[start, stop)``, including daily set and FIT eligibility."""
    return await heart_values(session, start, stop, provider)


async def workouts(
    session: AsyncSession, start: datetime, stop: datetime, provider: str = GARMIN
) -> list[WorkoutRecord]:
    """Garmin's exercise sessions starting in ``[start, stop)`` as workout rows (the shape of
    ``app.services.readers.current_workouts.read_current_workouts``, source ``GARMIN``)."""
    found: list[WorkoutRecord] = []
    async for row, calories, distance, duration in workout_values(session, start, stop, provider):
        begin, end = as_utc(row.start_time), as_utc(row.end_time)
        if end <= begin:
            continue
        found.append(
            {
                "id": str(row.id),
                "exercise_type": row.exercise_type,
                "start_time": begin,
                "end_time": end,
                "duration_seconds": duration,
                "calories_kcal": calories,
                "distance_meters": distance,
                "source_code": provider,
                "provider": provider,
            }
        )
    return found


async def activity_windows(
    session: AsyncSession, start: datetime, stop: datetime, provider: str = GARMIN
) -> list[tuple[datetime, datetime]]:
    """Current positive exercise intervals overlapping ``[start, stop)`` for heart policy.

    Sessions can span any number of days: select by intersection, independently of the
    start-based sports list. Read only endpoints and apply the same provider, version,
    quarantine and FIT eligibility rules as the workout reader.
    """
    rows = await session.execute(
        select(ExerciseSession.start_time, ExerciseSession.end_time)
        .where(
            ExerciseSession.provider == provider,
            current_row(ExerciseSession),
            ExerciseSession.is_quarantined.is_(False),
            ExerciseSession.start_time < stop,
            ExerciseSession.end_time > start,
            ExerciseSession.end_time > ExerciseSession.start_time,
        )
        .order_by(ExerciseSession.start_time)
    )
    return [(as_utc(begin), as_utc(end)) for begin, end in rows]


# The physical time of a Garmin record in each normalized table Cihazlarım reads.
NEWEST_COLUMNS = (
    (HeartRate, HeartRate.timestamp),
    (Steps, Steps.end_time),
    (SleepSession, SleepSession.end_time),
    (ExerciseSession, ExerciseSession.end_time),
)
# How far back the ordered walk looks before the exact whole-archive maximum is asked.
RECENT = timedelta(days=30)
type Dated = type[HeartRate | Steps | SleepSession | ExerciseSession]


def _current(model: Dated) -> tuple[ColumnElement[bool], ...]:
    return model.provider == GARMIN, current_row(model), model.is_quarantined.is_(False)


def newest_since(
    model: Dated, column: InstrumentedAttribute[datetime], since: datetime
) -> Select[datetime]:
    """The newest ``column`` at or after ``since`` of a current, non-quarantined Garmin row,
    as an ordered walk that stops at the first qualifying row. ``max()`` cannot do this:
    ``current_row``'s ``NOT EXISTS`` becomes an anti-join, which keeps PostgreSQL from
    answering ``max()`` from an index, so it checked every Garmin row of the table first;
    the walk down ``ix_heart_rate_timestamp`` checks only rows newer than the answer."""
    return select(column).where(*_current(model), column >= since).order_by(column.desc()).limit(1)


async def newest_current(
    session: AsyncSession, model: Dated, column: InstrumentedAttribute[datetime], now: datetime
) -> datetime | None:
    """The newest ``column`` of a current, non-quarantined Garmin row: the walk over the
    last ``RECENT`` (the usual answer), else the whole-archive ``max()`` (a source silent for
    longer, or none). Either way the same rows qualify, so the result is exact."""
    found = await session.scalar(newest_since(model, column, now - RECENT))
    if found is not None:
        return found
    return await session.scalar(select(func.max(column)).where(*_current(model)))


async def archive_summary(
    session: AsyncSession, now: datetime | None = None
) -> dict[str, Any] | None:
    """What Cihazlarım shows for the Garmin source: the kinds with records, the first archive
    time, the last successful pull and the newest normalized data time; None when the archive
    has no Garmin record at all."""
    kinds = (
        await session.execute(
            select(GarminRawRecord.kind, func.min(GarminRawRecord.first_seen_at)).group_by(
                GarminRawRecord.kind
            )
        )
    ).all()
    if not kinds:
        return None
    pulls = (await session.scalars(select(GarminPullState.last_success_at))).all()
    now = now or datetime.now(UTC)
    newest = [await newest_current(session, *pair, now) for pair in NEWEST_COLUMNS]
    dated = [as_utc(value) for value in newest if value is not None]
    successes = [as_utc(value) for value in pulls if value is not None]
    return {
        "data_types": sorted(kind for kind, _ in kinds),
        "first_seen": min(as_utc(first) for _, first in kinds),
        "last_pull": max(successes) if successes else None,
        "last_data": max(dated) if dated else None,
        "activity_files": await file_counts(session),
    }


async def archive_bounds(
    session: AsyncSession, metric: HistoryMetric, today: date, zone: ZoneInfo
) -> ArchiveBounds:
    """Aggregate only the selected metric's current, non-quarantined archive dates."""
    if metric != "sleep":
        first = last = None
        values = (
            step_values(session, date.min, today)
            if metric == "steps"
            else scalar_values(session, "resting_bpm", date.min, today)
        )
        async for key, _ in values:
            day = binding_day(key, "steps" if metric == "steps" else "resting-heart-rate")
            if day is not None:
                first = min(first, day) if first is not None else day
                last = max(last, day) if last is not None else day
        return ArchiveBounds(first, last)
    stop = daily_window(today, 1, zone).stop
    with checked_dates():
        first = last = None
        async with aclosing(
            iter_sleep_days(session, datetime.min.replace(tzinfo=UTC), stop, zone)
        ) as values:
            async for day, _ in values:
                first = min(first, day) if first is not None else day
                last = max(last, day) if last is not None else day
        return ArchiveBounds(first, last)
