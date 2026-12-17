"""Reconcile Apple projection sets using their existing archive-derived identities."""

from collections import defaultdict
from collections.abc import Collection
from typing import cast

from sqlalchemy import Table, Text, delete, select, tuple_
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.apple.records import (
    ACTIVITY_SUMMARY,
    HAE_METRIC,
    HAE_WORKOUT,
    QUANTITY,
    WORKOUT,
    AppleRecord,
)
from app.core.daily_operands import exact_json_loads
from app.core.providers import APPLE, apple_record_key
from app.models.apple import AppleRawRecord
from app.models.health import (
    Distance,
    EnergyExpenditure,
    ExerciseSession,
    HeartRate,
    HeartRateVariability,
    OxygenSaturation,
    RespiratoryRate,
    RestingHeartRate,
    ScalarMetric,
    SleepSession,
    Steps,
    Temperature,
    Vo2Max,
    Weight,
)

from .apple_normalize_rows import (
    DISTANCE,
    ENERGY,
    HEART,
    HRV,
    RESPIRATORY,
    RESTING,
    SLEEP,
    SPO2,
    STEPS,
    TEMPERATURE,
    VO2,
    WEIGHT,
    Model,
    scalar_data_type,
    target_of,
)

_MEASUREMENT_MODELS: dict[str, Model] = {
    STEPS: Steps,
    DISTANCE: Distance,
    ENERGY: EnergyExpenditure,
    HEART: HeartRate,
    RESTING: RestingHeartRate,
    HRV: HeartRateVariability,
    SPO2: OxygenSaturation,
    RESPIRATORY: RespiratoryRate,
    VO2: Vo2Max,
    WEIGHT: Weight,
    TEMPERATURE: Temperature,
}


def _projection_models(record: AppleRecord) -> tuple[Model, ...]:
    """Tables that can hold an existing base projection for this raw identity."""
    if record.kind in (WORKOUT, HAE_WORKOUT):
        return (ExerciseSession,)
    target = target_of(record.type)
    if target == SLEEP:
        return (SleepSession,)
    if target in _MEASUREMENT_MODELS and record.kind in (QUANTITY, HAE_METRIC):
        return _MEASUREMENT_MODELS[target], ScalarMetric
    return (ScalarMetric,)


async def remove_obsolete(
    session: AsyncSession,
    records: Collection[AppleRecord],
    rows_by_model: dict[Model, list[dict]],
) -> None:
    """Remove only unquarantined projections absent from the latest complete set."""
    possible: dict[Model, set[tuple[str, ...]]] = defaultdict(set)
    multipart = {}
    for record in records:
        identity = (record.channel, record.kind, record.key)
        key = apple_record_key(*identity)
        for model in _projection_models(record):
            row_key = (scalar_data_type(record.type), key) if model is ScalarMetric else (key,)
            possible[model].add(row_key)
        if record.kind in (HAE_METRIC, ACTIVITY_SUMMARY):
            multipart[identity] = record
    if multipart:
        await _previous_parts(session, multipart, possible[ScalarMetric])
    for model in sorted(possible, key=lambda item: item.__tablename__):
        columns = (
            ("data_type", "google_data_point_id")
            if model is ScalarMetric
            else ("google_data_point_id",)
        )
        kept = {tuple(row[name] for name in columns) for row in rows_by_model.get(model, [])}
        keys = sorted(possible[model] - kept)
        table = cast(Table, model.__table__)
        for offset in range(0, len(keys), 500):
            block = keys[offset : offset + 500]
            match = (
                tuple_(*(table.c[name] for name in columns)).in_(block)
                if model is ScalarMetric
                else table.c.google_data_point_id.in_([key[0] for key in block])
            )
            await session.execute(
                delete(table).where(
                    table.c.provider == APPLE,
                    table.c.is_quarantined.is_(False),
                    match,
                )
            )


async def _previous_parts(
    session: AsyncSession,
    latest: dict[tuple[str, str, str], AppleRecord],
    keys: set[tuple[str, ...]],
) -> None:
    # Only scalar metrics can emit suffixed rows. Enumerate historical field names
    # even if their old values would be rejected by today's normalizer.
    raw = AppleRawRecord
    incoming = aliased(raw)
    versions = [(*identity, record.digest) for identity, record in latest.items()]
    for offset in range(0, len(versions), 200):
        rows = await session.stream(
            select(raw.channel, raw.kind, raw.key, sql_cast(raw.body, Text))
            .join(
                incoming,
                (incoming.channel == raw.channel)
                & (incoming.kind == raw.kind)
                & (incoming.key == raw.key)
                & (raw.id < incoming.id),
            )
            .where(
                tuple_(incoming.channel, incoming.kind, incoming.key, incoming.body_sha256).in_(
                    versions[offset : offset + 200]
                )
            ),
            execution_options={"yield_per": 500},
        )
        try:
            async for channel, kind, key, body_text in rows:
                record = latest[channel, kind, key]
                body = exact_json_loads(body_text)
                if not isinstance(body, dict):
                    continue
                fields = body.get("point") if kind == HAE_METRIC else body
                if isinstance(fields, dict):
                    keys.update(
                        (
                            scalar_data_type(record.type, name),
                            apple_record_key(channel, kind, key, name),
                        )
                        for name in fields
                        if len(name) <= 512
                    )
        finally:
            await rows.close()
