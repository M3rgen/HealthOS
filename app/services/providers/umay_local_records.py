"""Bounded membership and admitted fields for manually stored and sample rows."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from typing import Final
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, FromClause, String, Table, case, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.fit import FIT_NORMALIZED
from app.core.normalization import canonical_json
from app.core.providers import DEMO
from app.db.base import Base
from app.db.dialect import database
from app.models.eligibility import NORMALIZED_TABLES
from app.models.manual import ManualMeasurement, ManualWorkout
from app.models.manual_flags import EXCLUDING_FLAGS, ManualMeasurementFlagEvent
from app.models.plugin_projection import PluginProjectionOutput
from app.models.state import RawHealthData
from app.services.archive import excluded_measurements
from app.services.readers import projection_id

from .umay_plugin_records import (
    ArchiveBindings,
    LedgerCell,
    plugin_archive_bindings,
    retained_output_claim,
)

MANUAL_UNITS: Final = {"height": "cm", "weight": "kg", "body_fat": "%", "muscle": "%"}
MANUAL_WORKOUT = "manual-workout"


@dataclass(frozen=True)
class SampleShape:
    table: str
    time: tuple[str, ...]
    fields: tuple[str, ...]
    evidence_fields: tuple[str, ...] = ()


_INSTANT = ("timestamp",)
_INTERVAL = ("start_time", "end_time")
SAMPLE_SHAPES: Final = {
    "steps": SampleShape("steps", _INTERVAL, ("count",)),
    "heart-rate": SampleShape("heart_rate", _INSTANT, ("bpm", "motion_context")),
    "resting-heart-rate": SampleShape(
        "resting_heart_rate", _INSTANT, ("bpm", "calculation_method")
    ),
    "hrv": SampleShape("heart_rate_variability", _INSTANT, ("rmssd", "metrics"), ("rmssd",)),
    "spo2": SampleShape("oxygen_saturation", _INSTANT, ("spo2",)),
    "sleep": SampleShape(
        "sleep_sessions",
        _INTERVAL,
        (
            "duration_seconds",
            "deep_sleep_seconds",
            "light_sleep_seconds",
            "rem_sleep_seconds",
            "awake_seconds",
            "efficiency",
        ),
        ("duration_seconds", "awake_seconds"),
    ),
    "activity": SampleShape(
        "exercise_sessions",
        _INTERVAL,
        ("exercise_type", "duration_seconds", "calories_kcal", "distance_meters"),
    ),
    "weight": SampleShape("weight", _INSTANT, ("kilograms",)),
}


def demo_marks(table: Table):
    return (table.c.provider == DEMO) & (func.substr(table.c.google_data_point_id, 1, 5) == "demo:")


def plugin_output_claim(table: Table | LedgerCell, bindings: ArchiveBindings | None = None):
    """Whether a native or host-retained ledger output names this exact cell.

    A ``LedgerCell`` states the cell through columns of an enclosing relation, so one
    correlated probe can serve a union of normalized tables."""
    cell = LedgerCell.of(table) if isinstance(table, Table) else table
    output = PluginProjectionOutput.__table__
    native = select(output.c.row_id).where(
        output.c.kind == cell.model,
        output.c.normalized_key == cell.key,
        output.c.row_id == cell.row,
    )
    claim = (native.correlate(table) if isinstance(table, Table) else native).exists()
    host = bindings if bindings is not None else plugin_archive_bindings(None)
    return claim | retained_output_claim(table, host) if host.retained else claim


def manual_archive_members(session: AsyncSession, branch: str, kind: str | None):
    db = database(session)
    if branch == MANUAL_WORKOUT:
        c = ManualWorkout.__table__.c
        fields = db.archive_object(
            exercise_type=c.exercise_type,
            calories_kcal=db.archive_decimal(c.calories_kcal),
            distance_meters=db.archive_decimal(c.distance_meters),
        )
        return select(
            c.id,
            literal(MANUAL_WORKOUT).label("data_type"),
            c.start_time.label("source_start_time"),
            c.end_time.label("source_end_time"),
            literal(None, String).label("source_timezone"),
            fields.label("permitted"),
            literal(None, BigInteger).label("flag_revision"),
        ).subquery("p11_manual_workout_members")
    c = ManualMeasurement.__table__.c
    flag = ManualMeasurementFlagEvent
    latest = (
        select(flag.id)
        .where(
            flag.measurement_id == c.id,
            flag.flag.in_(EXCLUDING_FLAGS),
        )
        .order_by(flag.created_at.desc(), flag.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    fields = db.archive_object(
        metric=c.metric,
        value=db.archive_decimal(c.value),
        unit=literal(MANUAL_UNITS[kind]) if kind else case(MANUAL_UNITS, value=c.metric),
    )
    return (
        select(
            c.id,
            c.metric.label("data_type"),
            c.measured_at.label("source_start_time"),
            literal(None, DateTime(timezone=True)).label("source_end_time"),
            literal(None, String).label("source_timezone"),
            fields.label("permitted"),
            latest.label("flag_revision"),
        )
        .where(
            c.metric == kind if kind else c.metric.in_(tuple(MANUAL_UNITS)),
            ~c.id.in_(excluded_measurements()),
        )
        .subquery("p11_manual_measurement_members")
    )


def sample_archive_members(
    session: AsyncSession, kind: str, *, ownership: FromClause | None = None, prepared: bool = False
):
    db = database(session)
    shape = SAMPLE_SHAPES[kind]
    table = Base.metadata.tables[shape.table]
    c = table.c
    successor = table.alias("p11_demo_successor")
    raw = RawHealthData.__table__.c
    types = NORMALIZED_TABLES[shape.table]
    compatible = (*types, *(name for name, parser in FIT_NORMALIZED.items() if parser in types))
    other_writer = (
        select(raw.id)
        .where(
            raw.google_data_point_id == c.google_data_point_id,
            raw.data_type.in_(compatible),
        )
        .correlate(table)
        .exists()
    )
    current = (
        ~select(successor.c.id)
        .where(
            successor.c.provider == DEMO,
            successor.c.google_data_point_id == c.google_data_point_id + ":v2",
        )
        .correlate(table)
        .exists()
    )
    fields = db.archive_object(
        **{
            name: db.archive_sample_metrics(c[name])
            if name == "metrics"
            else db.archive_decimal(c[name])
            if hasattr(c[name].type, "scale")
            else c[name]
            for name in shape.fields
        }
    )
    end = c[shape.time[1]] if len(shape.time) == 2 else literal(None, DateTime(timezone=True))
    available = c.is_quarantined.is_(False)
    if prepared:
        if ownership is None:
            available = literal(True)
        else:
            owner = ownership.c
            claim = owner.provider == "demo-" + shape.table
            available = (
                ~select(owner.raw_id)
                .where(
                    claim,
                    db.archive_uuid(case((claim, owner.raw_id))) == c.id,
                )
                .correlate(table)
                .exists()
            )
    return (
        select(
            c.id,
            literal(kind).label("data_type"),
            c[shape.time[0]].label("source_start_time"),
            end.label("source_end_time"),
            c.source_timezone,
            fields.label("permitted"),
            literal(None, BigInteger).label("flag_revision"),
        )
        .where(
            demo_marks(table),
            available,
            current,
            ~other_writer,
            ~plugin_output_claim(table),
        )
        .subquery(f"p11_demo_{shape.table}_members")
    )


def manual_witness(identifier: UUID, kind: str, start: str, end: str | None, payload: dict):
    table = "manual_workouts" if kind == MANUAL_WORKOUT else "manual_measurements"
    text = canonical_json(["manual/1", table, kind, start, end, payload])
    return f"record.manual.{identifier}.{sha256(text.encode()).hexdigest()}"


def sample_witness(identifier: UUID, kind: str, payload: dict, times: tuple[datetime, ...]):
    shape = SAMPLE_SHAPES[kind]
    c = Base.metadata.tables[shape.table].c
    fields = tuple(
        (
            name,
            Decimal(payload[name])
            if payload[name] is not None and hasattr(c[name].type, "scale")
            else payload[name],
        )
        for name in shape.evidence_fields or shape.fields
    )
    return projection_id("demo", kind, identifier, fields, *times)
