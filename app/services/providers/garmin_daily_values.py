"""Read daily scalars against committed source signs before SQL/float rounding."""

import json
from collections.abc import AsyncGenerator, Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, Select, SQLColumnExpression, String, false, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.providers import GARMIN
from app.core.timeutil import as_utc
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import HeartRateVariability, OxygenSaturation, RestingHeartRate
from app.parsers.common import number
from app.services.readers import InputEvidence, projection_id, raw_reference
from app.services.shared import finite_number

from .garmin_daily_input import daily_input_rows
from .garmin_versions import current_row

# Read only these source members, never samples, metrics metadata or whole bodies.
SCALARS = {
    "resting_bpm": (
        RestingHeartRate,
        RestingHeartRate.bpm,
        "resting-heart-rate",
        (("daily-summaries", ("heartRate", "restingValue")), ("heart-rate", ("restingHeartRate",))),
    ),
    "hrv_ms": (
        HeartRateVariability,
        HeartRateVariability.rmssd,
        "hrv",
        (("hrv-summaries", ("lastNightAvg",)), ("hrv", ("hrvSummary", "lastNightAvg"))),
    ),
    "spo2": (
        OxygenSaturation,
        OxygenSaturation.spo2,
        "spo2",
        (("spo2", ("averageSpO2",)),),
    ),
}


def _parsed(value: object) -> Decimal | None:
    # Decode only the selected member, before default JSON floats erase its sign.
    parsed = number(
        json.loads(value, parse_float=Decimal, parse_int=Decimal)
        if isinstance(value, str)
        else None
    )
    return parsed if parsed is not None and parsed.is_finite() else None


def _source_value(metric: str, sources: Sequence[object]) -> tuple[Decimal | None, int]:
    # Resting uses the first parseable field. HRV instead chooses a whole record:
    # a nonempty primary with a missing/broken average still blocks the alternate.
    if metric == "hrv_ms":
        primary, present, alternate = sources
        return (_parsed(primary), 0) if present else (_parsed(alternate), 1)
    primary = _parsed(sources[0])
    if primary is None and metric == "resting_bpm":
        return _parsed(sources[1]), 1
    return primary, 0


def published_projection(source_record_id: SQLColumnExpression[str | None]):
    # The eligibility predicate already requires the newest projection to point to
    # this row when a projection exists. This probe only distinguishes legacy rows.
    return (
        select(GarminDailyProjection.id)
        .where(GarminDailyProjection.source_record_id == source_record_id)
        .exists()
    )


def _query(
    metric: str, first: date, last: date, provider: str, *, traced: bool = False
) -> Select[*tuple[Any, ...]]:
    model, column, kind, inputs = SCALARS[metric]
    eligible = select(model.source_record_id, column, model.provider).where(
        model.provider == provider,
        current_row(model),
        model.is_quarantined.is_(False),
        model.source_record_id >= f"{kind}:{first.isoformat()}",
        model.source_record_id <= f"{kind}:{last.isoformat()}",
    )
    if traced:
        eligible = eligible.add_columns(model.id, model.timestamp)
    resolved = daily_input_rows(
        eligible, model, kind, [raw_kind for raw_kind, _ in inputs], first, last
    )
    query = select(resolved.c.source_record_id, resolved.c[column.key]).select_from(resolved)
    origins = []
    for index, (_raw_kind, path) in enumerate(inputs):
        raw = aliased(GarminRawRecord, name=f"daily_input_{index}")
        query = query.outerjoin(
            raw, (resolved.c.provider == GARMIN) & (raw.id == resolved.c[f"input_{index}"])
        )
        # Cast the final JSON member to text, bypassing the driver's JSON decoder.
        member = raw.body
        for name in path:
            member = member.op("->")(name)
        query = query.add_columns(sql_cast(member, String))
        if metric == "hrv_ms" and index == 0:
            query = query.add_columns(
                raw.id.is_not(None) & (raw.body != {}) & (raw.body != []) & (raw.body != JSON.NULL)
            )
        if traced:
            origins.extend((raw.id, raw.body_sha256))
    if traced:
        query = query.add_columns(
            resolved.c.id,
            resolved.c.timestamp,
            published_projection(resolved.c.source_record_id) if provider == GARMIN else false(),
            *origins,
        )
    return query


def _scalar_evidence(metric: str, provider: str, normalized: object, branch: int, origin: list):
    identifier, timestamp, published, *raw = origin
    _, column, kind, inputs = SCALARS[metric]
    archive = provider.lower()
    source_id = None
    if published:
        source_id = raw_reference(archive, *raw[branch * 2 : branch * 2 + 2])
    raw_kind, path = inputs[branch]
    validation = ".".join((raw_kind, *path)) if raw[branch * 2] is not None else None
    return InputEvidence(
        f"{archive}/{metric}/{'published_normalized' if published else 'legacy_normalized'}/1",
        (
            source_id
            or projection_id(
                archive, kind, identifier, ((column.key, normalized),), as_utc(timestamp)
            ),
        ),
        validation,
        definition="daily_average" if metric == "spo2" else None,
    )


async def scalar_values(
    session: AsyncSession,
    metric: str,
    first: date,
    last: date,
    provider: str = GARMIN,
    *,
    evidence: dict[str, InputEvidence] | None = None,
) -> AsyncGenerator[tuple[str, float], None]:
    """Stream current values; pending observations cannot replace published inputs.

    Without projection evidence, retain observation/legacy version choice. Without
    raw evidence, keep normalized-only rows readable. Never rescue a negative from
    an older version or an alternate field, and retain the existing numeric bounds.
    """
    rows = await session.stream(
        _query(metric, first, last, provider, traced=evidence is not None).execution_options(
            yield_per=1000
        )
    )
    try:
        async for key, normalized, *sources in rows:
            count = len(SCALARS[metric][3]) + (metric == "hrv_ms")
            branch = 0
            if provider == GARMIN:
                source, branch = _source_value(metric, sources[:count])
                if (source is not None and source < 0) or (
                    normalized is not None and normalized < 0
                ):
                    continue
            value = finite_number(normalized)
            if key is not None and value is not None:
                if evidence is not None:
                    evidence[key] = _scalar_evidence(
                        metric, provider, normalized, branch, sources[count:]
                    )
                yield key, value
    finally:
        await rows.close()
