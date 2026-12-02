"""Read the Apple projection without touching Google rows or mutating the archive."""

from collections import defaultdict
from collections.abc import Collection
from contextlib import aclosing
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from app.apple.records import QUANTITY
from app.core.providers import APPLE, HEALTH_KIT
from app.core.timeutil import as_utc
from app.models.apple import AppleRawRecord
from app.models.health import (
    HeartRate,
    HeartRateVariability,
    OxygenSaturation,
    RestingHeartRate,
    SourceMixin,
)
from app.services.readers import (
    ArchiveBounds,
    ArchiveTrace,
    DashboardWindow,
    HistoryMetric,
    InputEvidence,
    checked_dates,
    daily_window,
)
from app.services.shared import finite_mean, finite_number

from .apple_sleep import apple_input_id, single_raw_version, sleep_days, sleep_sessions
from .apple_steps import step_bounds, step_days


def _eligible(model: type[SourceMixin]) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return model.provider == APPLE, model.is_quarantined.is_(False)


# Apple reports SDNN in the normalized metrics JSON. RMSSD remains a separate definition.
_SCALARS = {
    "resting_bpm": (RestingHeartRate, RestingHeartRate.bpm),
    "hrv_ms": (HeartRateVariability, HeartRateVariability.metrics),
    "spo2": (OxygenSaturation, OxygenSaturation.spo2),
}


_SAMPLE_PROJECTIONS = {
    HeartRateVariability: "daily-heart-rate-variability",
    RestingHeartRate: "daily-resting-heart-rate",
    OxygenSaturation: "oxygen-saturation",
    HeartRate: "heart-rate",
}


async def _samples(
    session: AsyncSession,
    model: type[HeartRate | HeartRateVariability | OxygenSaturation | RestingHeartRate],
    column: InstrumentedAttribute[Decimal] | InstrumentedAttribute[dict],
    start: datetime,
    stop: datetime,
    *,
    evidence: dict[datetime, str] | None = None,
) -> dict[datetime, float]:
    query = (
        select(model.timestamp, column)
        .where(*_eligible(model), model.timestamp >= start, model.timestamp < stop)
        .order_by(model.timestamp, model.source_record_id, model.id)
    )
    if evidence is not None:
        origin = AppleRawRecord
        query = query.add_columns(model.id, origin.id, origin.body_sha256).outerjoin(
            origin, origin.id == single_raw_version(model.google_data_point_id, QUANTITY)
        )
    rows = await session.execute(query)
    found: dict[datetime, float] = {}
    for moment, raw, *origin in rows:
        if model is HeartRateVariability:
            raw = raw.get("sdnn_ms") if isinstance(raw, dict) else None
        value = finite_number(raw)
        if value is None:
            continue
        moment = as_utc(moment)
        if moment not in found:
            found[moment] = value
            if evidence is not None:
                row_id, raw_id, sha = origin
                kind = _SAMPLE_PROJECTIONS[model]
                field = "sdnn_ms" if model is HeartRateVariability else column.key
                evidence[moment] = apple_input_id(
                    kind, row_id, raw_id, sha, ((field, value),), moment
                )
    return found


async def heart_rate_samples(
    session: AsyncSession, start: datetime, stop: datetime
) -> list[tuple[datetime, float]]:
    return list((await _samples(session, HeartRate, HeartRate.bpm, start, stop)).items())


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
    if "steps" in metrics:
        steps, step_hours = await step_days(session, window, zone, trace=trace)
        for day, value in steps.items():
            days[day]["steps"] = value
    if "sleep_seconds" in metrics:
        sleep = await sleep_days(session, window.start, window.stop, zone, trace=trace)
        for day, value in sleep.items():
            days[day]["sleep_seconds"] = value
    for metric in _SCALARS.keys() & set(metrics):
        model, column = _SCALARS[metric]
        evidence = {} if trace is not None else None
        samples = await _samples(
            session, model, column, window.start, window.stop, evidence=evidence
        )
        with checked_dates():
            _scalar_days(samples, zone, metric, days, evidence, trace)
    return dict(days), step_hours


def _scalar_days(
    samples: dict[datetime, float],
    zone: ZoneInfo,
    metric: str,
    days: dict[date, dict[str, float]],
    evidence: dict[datetime, str] | None,
    trace: ArchiveTrace | None,
) -> None:
    values: dict[date, list[float]] = defaultdict(list)
    origins: dict[date, list[str]] = defaultdict(list)
    last = metric == "resting_bpm"
    for moment, value in samples.items():
        day = moment.astimezone(zone).date()
        values[day].append(value)
        if evidence is not None:
            origins[day].append(evidence[moment])
    for day, values_on_day in values.items():
        value = values_on_day[-1] if last else finite_mean(values_on_day)
        if value is not None:
            days[day][metric] = round(value, 3)
            if trace is not None:
                branch = "last_sample" if last else "mean_distinct_timestamps"
                ids = origins[day][-1:] if last else origins[day]
                trace.scalars[day, metric, HEALTH_KIT] = InputEvidence(
                    f"apple/{metric}/{branch}/1",
                    tuple(ids),
                    definition="mean_distinct_timestamps" if metric == "spo2" else None,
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
        first, last = (
            await session.execute(
                select(func.min(stamp), func.max(stamp)).where(
                    *_eligible(RestingHeartRate),
                    stamp < stop,
                    RestingHeartRate.bpm.is_not(None),
                )
            )
        ).one()
        return ArchiveBounds(
            as_utc(first).astimezone(zone).date() if first is not None else None,
            as_utc(last).astimezone(zone).date() if last is not None else None,
        )
