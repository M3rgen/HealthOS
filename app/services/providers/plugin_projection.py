"""Translate validated API-1 measurements to the fourteen host-owned health tables."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import Numeric, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import class_mapper

from app.core.plugin_types import ArchivedRecord, ProjectionKind, ProjectionOutput
from app.core.plugin_validation import SLEEP_NUMBERS, projection_text
from app.db.dialect import dialect_insert
from app.models import health
from app.models.plugin_projection import PluginProjectionOutput
from app.services.archive import PluginArchiveError

TARGETS: dict[ProjectionKind, tuple[type[health.SourceMixin], str | None]] = {
    "steps": (health.Steps, "count"),
    "distance": (health.Distance, "meters"),
    "energy_expenditure": (health.EnergyExpenditure, "kcal"),
    "heart_rate": (health.HeartRate, "bpm"),
    "resting_heart_rate": (health.RestingHeartRate, "bpm"),
    "heart_rate_variability": (health.HeartRateVariability, "rmssd"),
    "oxygen_saturation": (health.OxygenSaturation, "spo2"),
    "respiratory_rate": (health.RespiratoryRate, "breaths_per_minute"),
    "vo2_max": (health.Vo2Max, "ml_per_kg_min"),
    "weight": (health.Weight, "kilograms"),
    "temperature": (health.Temperature, "celsius"),
    "sleep_sessions": (health.SleepSession, None),
    "exercise_sessions": (health.ExerciseSession, None),
    "scalar_metrics": (health.ScalarMetric, "value"),
}


def projected_fields(
    output: ProjectionOutput, record: ArchivedRecord
) -> tuple[dict[str, Any], dict[str, Any]]:
    values: dict[str, Any] = dict(output.values)
    start = values["start_time"].astimezone(UTC)
    end = values.get("end_time")
    end = end.astimezone(UTC) if end is not None else None
    kind = output.kind
    model, value_column = TARGETS[kind]
    fields: dict[str, Any] = {}
    extra: dict[str, Any] = {}
    if hasattr(model, "start_time"):
        fields.update(start_time=start, end_time=end)
    else:
        fields["timestamp"] = start
        if end is not None:
            extra["end_time"] = end.isoformat()
    if value_column is not None:
        fields[value_column] = values.get("value")
    if kind == "scalar_metrics":
        fields.update(
            unit=values["unit"],
            data_type=values["metric_type"],
            attributes=values.get("attributes", {}),
        )
    elif kind in {"temperature", "vo2_max", "respiratory_rate"}:
        fields["metric_type"] = values.get("metric_type", kind)
    elif kind == "heart_rate_variability":
        fields["metrics"] = values.get("metrics", {})
    elif kind == "sleep_sessions":
        fields.update((name, values.get(name)) for name in SLEEP_NUMBERS)
        extra["stage"] = values["stage"]
    elif kind == "exercise_sessions":
        for name in ("exercise_type", "duration_seconds", "calories_kcal", "distance_meters"):
            fields[name] = values.get(name)
        extra.update(
            (name, values[name])
            for name in ("metrics", "scalar_summary", "activity_summary")
            if name in values
        )

    # Materialize the declared NUMERIC scales once. Replay then compares storage
    # values exactly, including measurements accepted with extra fractional digits.
    mapper = class_mapper(model)
    for column in mapper.columns:
        if isinstance(column.type, Numeric) and fields.get(column.name) is not None:
            scale = column.type.scale
            if scale is None:
                raise PluginArchiveError("projection_numeric_scale")
            quantum = Decimal(1).scaleb(-scale)
            fields[column.name] = Decimal(str(fields[column.name])).quantize(
                quantum, rounding=ROUND_HALF_UP
            )
    device = record.get("device") or {}
    display = record.get("source_name") or device.get("name") or device.get("model")
    fields["device"] = display if projection_text(display, 255) else None
    fields["source_timezone"] = record.get("source_timezone")
    return fields, extra


async def store_output(
    session: AsyncSession,
    output: ProjectionOutput,
    metadata: dict[str, Any],
    fields: dict[str, Any],
    *,
    adopt_source_id: Callable[[], Awaitable[str | None]],
) -> None:
    model = TARGETS[output.kind][0]
    normalized_key = metadata["normalized_key"]
    # ScalarMetric uses a composite Google constraint. One stable plugin output can
    # change its metric type on a later version, so look up by its complete output key.
    matches = (
        (
            await session.execute(
                select(model)
                .where(model.google_data_point_id == normalized_key)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    previous = await session.get(
        PluginProjectionOutput, (output.kind, normalized_key), populate_existing=True
    )
    if len(matches) > 1:
        raise PluginArchiveError("projection_key_conflict")
    row = next(iter(matches), None)
    if previous is not None:
        owner = (
            "plugin_id",
            "provider",
            "source_code",
            "channel",
            "raw_kind",
            "source_key",
            "output_key",
        )
        if (
            any(getattr(previous, key) != metadata[key] for key in owner)
            or row is None
            or row.id != previous.row_id
            or row.provider != previous.provider
            or row.source_record_id != previous.source_record_id
        ):
            raise PluginArchiveError("projection_key_conflict")
    elif row is not None and (
        row.provider != metadata["provider"]
        or row.source_record_id is None
        or row.source_record_id != await adopt_source_id()
    ):
        raise PluginArchiveError("projection_key_conflict")

    fields = {**fields, "source_record_id": metadata["source_record_id"]}
    if row is None:
        row_id = uuid4()
        statement = (
            dialect_insert(session, model)
            .values(
                **fields,
                id=row_id,
                google_data_point_id=normalized_key,
                provider=metadata["provider"],
            )
            .on_conflict_do_nothing()
            .returning(model.id)
        )
        if await session.scalar(statement) is None:
            raise PluginArchiveError("projection_key_conflict")
    else:
        row_id = row.id
        for key, value in fields.items():
            existing = getattr(row, key)
            if isinstance(existing, datetime) and existing.tzinfo is None:
                existing = existing.replace(tzinfo=UTC)
            if existing != value:
                setattr(row, key, value)
    if previous is None:
        session.add(PluginProjectionOutput(**metadata, row_id=row_id))
    else:
        for key in ("record_id", "source_record_id", "extra_fields"):
            setattr(previous, key, metadata[key])
    await session.flush()
