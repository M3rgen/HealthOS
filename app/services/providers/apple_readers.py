"""Read the Apple projection without touching Google rows or mutating the archive."""

from collections import defaultdict
from collections.abc import Collection
from contextlib import aclosing
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from zoneinfo import ZoneInfo

from sqlalchemy import Numeric, String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from app.apple.records import QUANTITY
from app.core.daily_operands import exact_operand, json_operand
from app.core.daily_validity import eligible_daily
from app.core.providers import APPLE, HEALTH_KIT
from app.core.timeutil import as_utc
from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.health import (
    HeartRate,
    HeartRateVariability,
    OxygenSaturation,
    RestingHeartRate,
    SourceMixin,
)
from app.services import readers as boundary
from app.services.readers import (
    ArchiveBounds,
    ArchiveTrace,
    CalendarRead,
    DailyInputBudget,
    DashboardWindow,
    HistoryMetric,
    InputEvidence,
    checked_dates,
    daily_input_row,
    daily_window,
)
from app.services.shared import finite_number

from .apple_sleep import (
    apple_input_id,
    apple_origin,
    preflight_sleep_days,
    preflight_sleep_edges,
    single_raw_version,
    sleep_days,
    sleep_sessions,
)
from .apple_steps import preflight_steps, step_bounds, step_days


def _eligible(model: type[SourceMixin]) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return model.provider == APPLE, model.is_quarantined.is_(False)


# Apple reports SDNN in the normalized metrics JSON. RMSSD remains a separate definition.
_SCALARS = {
    "resting_bpm": (RestingHeartRate, RestingHeartRate.bpm),
    "hrv_ms": (HeartRateVariability, HeartRateVariability.metrics),
    "spo2": (OxygenSaturation, OxygenSaturation.spo2),
}
_SCALAR_METRICS = {model: metric for metric, (model, _) in _SCALARS.items()}


_SAMPLE_PROJECTIONS = {
    HeartRateVariability: "daily-heart-rate-variability",
    RestingHeartRate: "daily-resting-heart-rate",
    OxygenSaturation: "oxygen-saturation",
}


async def _samples(
    session: AsyncSession,
    model: type[HeartRateVariability | OxygenSaturation | RestingHeartRate],
    column: InstrumentedAttribute[Decimal] | InstrumentedAttribute[dict],
    span: tuple[datetime, datetime],
    *,
    evidence: dict[datetime, boundary.Origin] | None = None,
    ids: tuple[object, ...] | None = None,
) -> dict[datetime, Decimal]:
    adapter = database(session)
    start, stop = span
    operand = cast(column.op("->")("sdnn_ms"), String) if model is HeartRateVariability else column
    # A replay reads only the rows its window paid for.
    paid = () if ids is None else (adapter.among(model.id, ids),)
    query = (
        select(model.timestamp, operand)
        .where(*_eligible(model), model.timestamp >= start, model.timestamp < stop, *paid)
        .order_by(
            model.timestamp,
            adapter.archive_order(model.source_record_id).nulls_last(),
            adapter.archive_order(model.google_data_point_id),
        )
    )
    if evidence is not None:
        origin = AppleRawRecord
        query = query.add_columns(
            model.id, origin.id, origin.body_sha256, model.google_data_point_id
        ).outerjoin(origin, origin.id == single_raw_version(model.google_data_point_id, QUANTITY))
    rows = await session.execute(query)
    found: dict[datetime, Decimal] = {}
    metric = _SCALAR_METRICS[model]
    for moment, raw, *origin in rows:
        value = json_operand(raw) if model is HeartRateVariability else exact_operand(raw)
        if not isinstance(value, Decimal) or not eligible_daily(metric, value):
            continue
        if (metric == "spo2" and value > 100) or float(value) == 0:
            continue
        moment = as_utc(moment)
        if moment not in found:
            found[moment] = value
            if evidence is not None:
                row_id, raw_id, sha, point = origin
                kind = _SAMPLE_PROJECTIONS[model]
                field = "sdnn_ms" if model is HeartRateVariability else column.key
                witness = apple_input_id(kind, row_id, raw_id, sha, ((field, value),), moment)
                evidence[moment] = apple_origin(
                    witness, model.__tablename__, (raw_id, sha), row_id, point
                )
    return found


async def heart_rate_samples(
    session: AsyncSession, start: datetime, stop: datetime
) -> list[tuple[datetime, float]]:
    model = HeartRate
    rows = await session.execute(
        select(model.timestamp, model.bpm)
        .where(*_eligible(model), model.timestamp >= start, model.timestamp < stop)
        .order_by(model.timestamp, model.source_record_id, model.id)
    )
    found = {}
    for moment, raw in rows:
        value = finite_number(raw)
        if value is not None:
            found.setdefault(as_utc(moment), value)
    return list(found.items())


async def daily_values(
    session: AsyncSession,
    window: DashboardWindow,
    zone: ZoneInfo,
    metrics: Collection[str],
    *,
    trace: ArchiveTrace | None = None,
) -> tuple[dict[date, dict[str, float]], list[float | None] | None]:
    days: dict[date, dict[str, float]] = defaultdict(dict)
    step_hours = None
    paid = trace.paid if trace is not None else None
    if "steps" in metrics and _read_paid(paid, "steps", window):
        steps, step_hours = await step_days(session, window, zone, trace=trace)
        for day, value in steps.items():
            days[day]["steps"] = value
    if "sleep_seconds" in metrics and _read_paid(paid, "sleep_seconds", window):
        sleep = await sleep_days(session, window.start, window.stop, zone, trace=trace)
        for day, value in sleep.items():
            days[day]["sleep_seconds"] = value
    for metric in _SCALARS:
        if metric not in metrics or not _read_paid(paid, metric, window):
            continue
        model, column = _SCALARS[metric]
        evidence = {} if trace is not None else None
        scope = f"apple.{metric}"
        samples = await _samples(
            session,
            model,
            column,
            (window.start, window.stop),
            evidence=evidence,
            ids=paid.ids(scope, model.__tablename__) if paid is not None else None,
        )
        if paid is not None and evidence is not None:
            # Every paid row read must be paid on its own date: a row moved to
            # another date after planning refuses the window.
            with checked_dates():
                for moment in samples:
                    origin = evidence[moment]
                    day = moment.astimezone(zone).date()
                    paid.require(day, scope, origin.table, origin.identifier)
        with checked_dates():
            _scalar_days(samples, zone, metric, days, evidence, trace)
    return dict(days), step_hours


def _read_paid(paid: boundary.PaidReplay | None, metric: str, window: DashboardWindow) -> bool:
    """A replay reads an Apple scope only where its window paid for one of its dates."""
    return paid is None or any(
        paid.admitted(date.fromordinal(ordinal), f"apple.{metric}")
        for ordinal in range(window.first.toordinal(), window.following.toordinal())
    )


async def preflight_daily(
    session: AsyncSession, window: DashboardWindow, calendar: CalendarRead, budget: DailyInputBudget
) -> None:
    metrics = set(calendar.sources.metrics)
    if "steps" in metrics:
        with budget.scope("apple", "steps"):
            await preflight_steps(session, window, budget)
    if "sleep_seconds" in metrics:
        if calendar.edges:
            await preflight_sleep_edges(session, window.start, window.stop, budget)
        else:
            await preflight_sleep_days(session, window.start, window.stop, budget)
    for metric in _SCALARS:
        if metric not in metrics:
            continue
        model, column = _SCALARS[metric]
        with budget.scope("apple", metric):
            await _preflight_scalar(session, window, budget, model, column)


async def _preflight_scalar(
    session: AsyncSession,
    window: DashboardWindow,
    budget: DailyInputBudget,
    model: type[RestingHeartRate | HeartRateVariability | OxygenSaturation],
    column: InstrumentedAttribute[Decimal] | InstrumentedAttribute[dict],
) -> None:
    scope = (
        model.provider == APPLE,
        model.timestamp >= window.start,
        model.timestamp < window.stop,
    )
    await budget.preflight(
        session,
        daily_input_row(session, model.__tablename__, model.id, model.timestamp, column).where(
            *scope
        ),
    )
    raw = AppleRawRecord
    await budget.preflight(
        session,
        daily_input_row(session, raw.__tablename__, raw.id, raw.body)
        .select_from(model)
        .join(raw, raw.id == single_raw_version(model.google_data_point_id, QUANTITY))
        .where(*scope),
    )


def _scalar_days(
    samples: dict[datetime, Decimal],
    zone: ZoneInfo,
    metric: str,
    days: dict[date, dict[str, float]],
    evidence: dict[datetime, boundary.Origin] | None,
    trace: ArchiveTrace | None,
) -> None:
    totals: dict[date, Fraction] = defaultdict(Fraction)
    counts: dict[date, int] = defaultdict(int)
    origins: dict[date, list[boundary.Origin]] = defaultdict(list)
    last = metric == "resting_bpm"
    for moment, value in samples.items():
        day = moment.astimezone(zone).date()
        totals[day] = Fraction(value) if last else totals[day] + Fraction(value)
        counts[day] += 1
        if evidence is not None:
            origins[day].append(evidence[moment])
    for day, total in totals.items():
        value = total if last else total / counts[day]
        rounded = round(value, 3)
        if rounded > 0:
            days[day][metric] = float(rounded)
            if trace is not None:
                branch = "last_sample" if last else "mean_distinct_timestamps"
                proofs = origins[day][-1:] if last else origins[day]
                input_evidence = InputEvidence(
                    f"apple/{metric}/{branch}/1",
                    tuple(origin.witness for origin in proofs),
                    definition="mean_distinct_timestamps" if metric == "spo2" else None,
                )
                trace.scalars[day, metric, HEALTH_KIT] = input_evidence
                if trace.builder is not None and proofs:
                    _record_scalar(
                        trace.builder,
                        day,
                        zone.key,
                        metric,
                        (value, float(rounded), input_evidence),
                        proofs,
                    )


def _record_scalar(
    builder: boundary.AdmissionBuilder,
    day: date,
    timezone: str,
    metric: str,
    measured: tuple[Fraction, float, InputEvidence],
    proofs: list[boundary.Origin],
) -> None:
    exact, value, evidence = measured
    definition = evidence.definition or ("SDNN" if metric == "hrv_ms" else "resting_heart_rate")
    key = boundary.CellKey(
        day, timezone, APPLE, metric, HEALTH_KIT, definition, evidence.method_version
    )
    field = "sdnn_ms" if metric == "hrv_ms" else _SCALARS[metric][1].key
    builder.record_aggregate(
        boundary.PublishedCell(key, exact, value, "civil_day_samples", field),
        boundary.daily_admission.logical_order(proofs),
    )


async def _sleep_bounds(session: AsyncSession, stop: datetime, zone: ZoneInfo) -> ArchiveBounds:
    first = last = None
    async with aclosing(sleep_sessions(session, stop)) as sessions:
        async for item in sessions:
            day = item.end.astimezone(zone).date()
            first = day if first is None else min(first, day)
            last = day if last is None else max(last, day)
    return ArchiveBounds(first, last)


async def archive_bounds(
    session: AsyncSession, metric: HistoryMetric, today: date, zone: ZoneInfo
) -> ArchiveBounds:
    stop = daily_window(today, 1, zone).stop
    with checked_dates():
        if metric == "sleep":
            return await _sleep_bounds(session, stop, zone)
        if metric == "steps":
            return await step_bounds(session, today, stop, zone)
        stamp = RestingHeartRate.timestamp
        storage = RestingHeartRate.__table__.c.bpm.type
        if not isinstance(storage, Numeric) or storage.precision is None or storage.scale is None:
            raise RuntimeError("Resting heart rate requires explicit numeric precision and scale")
        upper = 10 ** (storage.precision - storage.scale)
        first, last = (
            await session.execute(
                select(func.min(stamp), func.max(stamp)).where(
                    *_eligible(RestingHeartRate),
                    stamp < stop,
                    RestingHeartRate.bpm > 0,
                    RestingHeartRate.bpm < upper,
                )
            )
        ).one()
        return ArchiveBounds(
            as_utc(first).astimezone(zone).date() if first is not None else None,
            as_utc(last).astimezone(zone).date() if last is not None else None,
        )
