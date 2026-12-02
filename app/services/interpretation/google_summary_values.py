"""Stream and decode Google civil-day summary candidates."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.records import RecordType
from app.models.raw_seen import last_seen
from app.models.state import RawHealthData
from app.parsers.common import number, parse_date
from app.parsers.google_daily import DAILY_SPO2_FIELDS, daily_spo2
from app.services.identities import google_source
from app.services.readers import (
    ArchiveTrace,
    DailyHrvValue,
    DailyValue,
    DashboardSources,
    InputEvidence,
    raw_reference,
)
from app.services.shared import finite_number

SUMMARY_FIELDS = {
    "daily-resting-heart-rate": ("resting_bpm", ("beatsPerMinute",)),
    "daily-heart-rate-variability": (
        "hrv_ms",
        (
            "averageHeartRateVariabilityMilliseconds",
            "rootMeanSquareOfSuccessiveDifferencesMilliseconds",
            "deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds",
            "rmssd",
        ),
    ),
    "daily-oxygen-saturation": ("spo2", DAILY_SPO2_FIELDS),
}


def summary_value(
    metric: str, payload: dict[str, Any], fields: tuple[str, ...]
) -> tuple[str, Decimal] | None:
    if metric == "spo2":
        field, value = daily_spo2(payload)
        return (field, value) if field is not None and value is not None else None
    for field in fields:
        if (value := number(payload.get(field))) is not None:
            return field, value
    return None


def reported_platform(record: object) -> str | None:
    data_source = record.get("dataSource") if isinstance(record, dict) else None
    value = data_source.get("platform") if isinstance(data_source, dict) else None
    return value if isinstance(value, str) else None


def platform_source(record: object) -> str:
    return google_source(reported_platform(record))


@dataclass(frozen=True)
class SummaryDecoder:
    batch_size: int
    payload: Callable[[RecordType, dict], dict]
    daily_value: Callable[[float | None, str, str], DailyValue]


async def summary_candidates(
    session: AsyncSession,
    first: date,
    following: date,
    sources: DashboardSources,
    *,
    decoder: SummaryDecoder,
    trace: ArchiveTrace | None = None,
):
    """Stream decisive candidates in day order, then by recency and id within each day."""
    metrics = {kind: read for kind, read in SUMMARY_FIELDS.items() if read[0] in sources.metrics}
    if not metrics:
        return
    # Only payloads and their kinds are needed; keep no ORM objects or candidate
    # lists. yield_per bounds decoding even when many candidates share a day.
    query = select(RawHealthData.data_type, RawHealthData.raw_json)
    # Within a day, the candidate returned last wins (its sighting: app/models/raw_seen.py).
    # Only a day with rival candidates of one data type needs that order, so only their
    # sightings are looked up (CASE evaluates the lookup for those rows alone), not every
    # candidate's: on a cold cache each lookup is a disk read.
    rivals = func.count().over(
        partition_by=(RawHealthData.data_type, RawHealthData.source_start_time)
    )
    recency = case((rivals > 1, last_seen(RawHealthData)))
    if trace is not None:
        query = query.add_columns(RawHealthData.id, RawHealthData.payload_hash)
    daily = await session.stream(
        query.where(
            RawHealthData.data_type.in_(metrics),
            RawHealthData.source_start_time >= datetime.combine(first, time.min, UTC),
            RawHealthData.source_start_time < datetime.combine(following, time.min, UTC),
            sources.raw(tuple(metrics)),
        )
        # Storage derives source_start_time from the payload's civil date at UTC
        # midnight. Group days while preserving the existing candidate order within
        # each day/platform, even when a day has more candidates than the batch.
        .order_by(
            RawHealthData.source_start_time,
            recency,
            RawHealthData.google_data_point_id,
        ),
        execution_options={"yield_per": decoder.batch_size},
    )
    try:
        async for kind, record, *origin in daily:
            payload = decoder.payload(RecordType(kind), record)
            day = parse_date(payload.get("date"))
            if day is not None and first <= day < following:
                key, fields = metrics[kind]
                decoded = summary_value(key, payload, fields)
                # Unparseable candidates leave the prior value. Parsed nonfinite or
                # negative values replace it with None. Keep true and signed zero.
                if decoded is not None:
                    field, value = decoded
                    measured = None if value.is_finite() and value < 0 else finite_number(value)
                    source = platform_source(record)
                    measurement = (
                        DailyHrvValue(measured, source, "GOOGLE", hrv_definition="RMSSD")
                        if key == "hrv_ms"
                        else decoder.daily_value(measured, source, "GOOGLE")
                    )
                    if trace is not None:
                        trace.scalars[day, key, source] = InputEvidence.single(
                            f"google/{key}/{field}/1",
                            raw_reference("google", *origin),
                            platform=reported_platform(record),
                            definition="daily_average" if key == "spo2" else None,
                        )
                    yield day, key, measurement
    finally:
        # Exhaustion alone does not close an interrupted server-side cursor.
        await daily.close()
