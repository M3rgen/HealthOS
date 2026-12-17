"""Append-only daily projection results, published with their normalized values.

An observed raw input can produce no prepared row. Record that outcome without changing
old measurements or user quarantine. Missing inputs alone never invalidate anything. The
converter still owns all precedence and fallback choices; this module records its result.
"""

import json
from typing import Any

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    String,
    Table,
    case,
    cast,
    exists,
    func,
    insert,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase

from app.core.providers import GARMIN
from app.db.dialect import PostgreSQL, database
from app.models.garmin import GarminDailyProjection, GarminRawRecord

from .garmin_time_state import write_day_times

# Projection source kind -> all raw kinds the existing converter may use for its value.
INPUTS = {
    "steps": ("steps",),
    "distance": ("steps",),
    "resting-heart-rate": ("daily-summaries", "heart-rate"),
    "sleep": ("sleep", "sleep-summaries"),
    "hrv": ("hrv-summaries", "hrv"),
    "spo2": ("spo2",),
    "stress": ("stress", "daily-summaries"),
    "body-battery": ("daily-summaries",),
}
DAILY_TABLES = {
    "steps",
    "distance",
    "resting_heart_rate",
    "sleep_sessions",
    "heart_rate_variability",
    "oxygen_saturation",
    "scalar_metrics",
}


def published_input_id(raw_kind: str):
    # Keep the JSON token until validation so a string or boolean cannot become an id.
    # Guard the cast even for a numeric token outside the raw primary key's range.
    spelling = cast(GarminDailyProjection.raw_record_ids.op("->")(raw_kind), String)
    return case((_bigint_spelling(spelling), spelling.cast(BigInteger)))


def _bigint_spelling(spelling: ColumnElement[str]) -> ColumnElement[bool]:
    magnitude = func.ltrim(spelling, "-")
    maximum = case((spelling.startswith("-"), str(2**63)), else_=str(2**63 - 1))
    integer = spelling.regexp_match(r"^-?(0|[1-9][0-9]{0,18})$")
    fits = (func.length(magnitude) < 19) | (magnitude <= maximum)
    return integer & fits


def _valid_publication_map(
    adapter: PostgreSQL, record: type[GarminRawRecord], kinds: tuple[str, ...]
):
    is_object, members, spelling = adapter.json_object_members(GarminDailyProjection.raw_record_ids)
    raw = GarminRawRecord.__table__.alias("publication_member")
    identifier = case((_bigint_spelling(spelling), spelling.cast(BigInteger)))
    resolves = (
        select(1)
        .select_from(raw)
        .where(
            raw.c.id == identifier,
            raw.c.kind == members.c.key,
            raw.c.key == record.key,
        )
        .correlate(record, members)
        .exists()
    )
    invalid = (
        select(1)
        .select_from(members)
        .where(or_(~members.c.key.in_(kinds), ~resolves))
        .correlate_except(members)
        .exists()
    )
    return is_object & ~invalid


def _publication_integer(spelling: str) -> int:
    if len(spelling.removeprefix("-")) > 19:
        raise ValueError("Publication id exceeds bigint spelling")
    value = int(spelling)
    if not -(2**63) <= value < 2**63:
        raise ValueError("Publication id exceeds bigint range")
    return value


def decode_publication_ids(publication: str) -> dict[str, int] | None:
    try:
        requested = json.loads(publication, parse_int=_publication_integer)
    except (ValueError, RecursionError):
        return None
    if isinstance(requested, dict) and all(type(value) is int for value in requested.values()):
        return requested
    return None


def daily_projection_pending(
    record: type[GarminRawRecord] = GarminRawRecord, *, adapter: PostgreSQL | None = None
):
    """Compare each current input with the last completed outcome, including NULL.

    All alternate inputs matter, even when the converter preferred another one.
    Looking at only the latest outcome also detects A -> B -> A observations;
    finding an older successful conversion of A would incorrectly leave B visible.
    Raw-only kinds have no projections and therefore cannot create pending work.
    """
    pending = []
    adapter = adapter or database(None)
    for projection, kinds in INPUTS.items():
        valid_map = _valid_publication_map(adapter, record, kinds)
        for kind in kinds:
            completed = (
                select(case((valid_map, published_input_id(kind))))
                .where(GarminDailyProjection.source_record_id == projection + ":" + record.key)
                .order_by(GarminDailyProjection.id.desc())
                .limit(1)
                .correlate(record)
                .scalar_subquery()
            )
            pending.append((record.kind == kind) & completed.is_distinct_from(record.id))
    return or_(*pending)


def daily_projection_current(table: Table):
    """Use the last completed projection; keep legacy rows until evidence is built."""
    states = GarminDailyProjection.__table__
    latest = (
        select(func.max(states.c.id))
        .where(states.c.source_record_id == table.c.source_record_id)
        .correlate(table)
        .scalar_subquery()
    )
    return or_(
        table.c.provider != GARMIN,
        latest.is_(None),
        exists(
            select(1).where(
                states.c.id == latest,
                states.c.normalized_key == table.c.google_data_point_id,
            )
        ).correlate(table),
    )


def _outcomes(record_ids, rows):
    prepared = {
        row["source_record_id"]: row["google_data_point_id"]
        for model, values in rows.items()
        if model.__tablename__ in DAILY_TABLES
        for row in values
    }
    days: dict[str, dict[str, int]] = {}
    for (kind, day), identifier in record_ids.items():
        if kind != "activities":
            days.setdefault(day, {})[kind] = identifier
    for day, records in sorted(days.items()):
        for projection, kinds in INPUTS.items():
            inputs = {kind: records[kind] for kind in kinds if kind in records}
            if inputs:
                source = f"{projection}:{day}"
                yield {
                    "source_record_id": source,
                    "raw_record_ids": inputs,
                    "normalized_key": prepared.get(source),
                }


async def write_daily_projections(
    session: AsyncSession,
    record_ids: dict[tuple[str, str], int],
    rows: dict[type[DeclarativeBase], list[dict[str, Any]]],
    *,
    time_choices: dict[str, int | None] | None = None,
) -> None:
    """Append changed outcomes only, including absence after numeric preparation."""
    outcomes = list(_outcomes(record_ids, rows))
    for offset in range(0, len(outcomes), 1000):
        batch = outcomes[offset : offset + 1000]
        latest = (
            select(func.max(GarminDailyProjection.id))
            .where(
                GarminDailyProjection.source_record_id.in_([r["source_record_id"] for r in batch])
            )
            .group_by(GarminDailyProjection.source_record_id)
        )
        previous = {
            source: (decode_publication_ids(ids), key)
            for source, ids, key in await session.execute(
                select(
                    GarminDailyProjection.source_record_id,
                    cast(GarminDailyProjection.raw_record_ids, String).label("raw_record_ids"),
                    GarminDailyProjection.normalized_key,
                ).where(GarminDailyProjection.id.in_(latest))
            )
        }
        changed = [
            row
            for row in batch
            if previous.get(row["source_record_id"])
            != (row["raw_record_ids"], row["normalized_key"])
        ]
        if changed:
            await session.execute(insert(GarminDailyProjection), changed)

    if time_choices is not None:
        await write_day_times(session, time_choices)
