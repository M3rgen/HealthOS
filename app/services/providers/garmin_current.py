"""Select current Garmin versions without loading old payloads or HTTP response bodies."""

from collections.abc import Iterable
from datetime import date, datetime
from json import loads
from typing import Any

from sqlalchemy import ColumnElement, Text, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.daily_operands import bounded_json_integer, exact_json_loads
from app.db.dialect import PostgreSQL, database
from app.models.garmin import GarminRawRecord, GarminRecordObservation

from .garmin_activity_identity import activity_identifier_sql, activity_key
from .garmin_activity_state import completed_activity_versions
from .garmin_daily_numbers import parsed_leaf
from .garmin_daily_state import INPUTS, daily_projection_pending
from .garmin_membership import heart_set_pending
from .garmin_time_state import time_choice_pending

_SLEEP_KINDS = INPUTS["sleep"]
_SLEEP_FIELDS = (
    "sleepTimeSeconds",
    "deepSleepSeconds",
    "lightSleepSeconds",
    "remSleepSeconds",
    "awakeSleepSeconds",
)
_DAILY_LEAVES = {
    "daily-summaries": ("heartRate", "restingValue"),
    "heart-rate": ("restingHeartRate",),
    "steps": ("totalSteps",),
    "hrv-summaries": ("lastNightAvg",),
    "hrv": ("hrvSummary", "lastNightAvg"),
    "spo2": ("averageSpO2",),
}


def activity_identity(record=GarminRawRecord):
    """Group legacy truncated and current keys by the body's complete activity id.

    SQL selects only the newest body, including when two old versions share a raw
    key but belong to different activities. Missing ids keep their archival key.
    """
    return func.coalesce(activity_identifier_sql(record.body), record.key)


def current_activity_ids(
    *criteria: ColumnElement[bool],
    seen_since: datetime | None = None,
    include_pending: bool = False,
):
    """Rank full identities across old and new keys without scanning bodies in Python.

    Rank real sightings before the no-observation fallback. Window ordering avoids
    a correlated full-archive JSON scan for each activity in a multi-year backfill.
    Periodic pages also include identities whose last completed conversion names a
    different raw version (or is absent), regardless of their observation date.
    """
    raw, observation = GarminRawRecord, GarminRecordObservation
    identity = activity_identity()
    selected = (
        select(
            identity.label("identity"),
            raw.id.label("raw_id"),
            observation.observed_at.label("observed_at"),
            func.max(raw.first_seen_at).over(partition_by=identity).label("legacy_seen_at"),
            func.row_number()
            .over(
                partition_by=identity,
                order_by=(
                    observation.observed_at.desc().nulls_last(),
                    observation.id.desc().nulls_last(),
                    raw.id.desc(),
                ),
            )
            .label("position"),
        )
        .outerjoin(observation, observation.raw_record_id == raw.id)
        .where(raw.kind == "activities", *criteria)
        .subquery()
    )
    query = select(selected.c.raw_id).where(selected.c.position == 1)
    if seen_since is not None:
        recent = func.coalesce(selected.c.observed_at, selected.c.legacy_seen_at) >= seen_since
        if include_pending:
            completed = completed_activity_versions(identity)
            query = query.outerjoin(completed, completed.c.identity == selected.c.identity)
            recent = or_(
                recent, completed.c.raw_id.is_(None), completed.c.raw_id != selected.c.raw_id
            )
        query = query.where(recent)
    return query


def current_record_ids(
    *criteria: ColumnElement[bool],
    seen_since: datetime | None = None,
    activities: bool = False,
    include_pending: bool = False,
):
    """One raw id per key: last observation (time, id), or legacy max raw id.

    The legacy fallback is per key, not per version: once a key has observation evidence,
    only that evidence chooses its current content. No historical sightings are inferred.
    ``seen_since`` selects keys seen in this run, including returns to an older raw version.
    Activity pages can additionally recover pending versions with ``include_pending``.
    """
    if activities:
        return current_activity_ids(
            *criteria, seen_since=seen_since, include_pending=include_pending
        )
    keys = (
        select(
            GarminRawRecord.kind,
            GarminRawRecord.key,
            func.max(GarminRawRecord.id).label("legacy_id"),
            func.max(GarminRawRecord.first_seen_at).label("legacy_seen_at"),
        )
        .where(*criteria)
        .group_by(GarminRawRecord.kind, GarminRawRecord.key)
        .subquery()
    )
    version = aliased(GarminRawRecord)
    observation = GarminRecordObservation
    latest = (
        select(observation.raw_record_id)
        .join(version, version.id == observation.raw_record_id)
        .where(version.kind == keys.c.kind, version.key == keys.c.key)
        .order_by(observation.observed_at.desc(), observation.id.desc())
        .limit(1)
        .correlate(keys)
    )
    query = select(func.coalesce(latest.scalar_subquery(), keys.c.legacy_id))
    if seen_since is not None:
        observed_at = latest.with_only_columns(observation.observed_at).scalar_subquery()
        query = query.where(func.coalesce(observed_at, keys.c.legacy_seen_at) >= seen_since)
    return query


def pending_daily_days(*criteria: ColumnElement[bool], adapter: PostgreSQL | None = None):
    """Select pending calendar keys in SQL without loading any archived bodies.

    A changed projection, heart set or nearest time choice makes the whole day pending.
    Select current versions first: sightings choose A again even if B has a larger
    raw id; keys without observation evidence retain the legacy max-id fallback.
    A normalized-only historical day has no raw candidate and is left untouched.
    """
    raw = GarminRawRecord
    kinds = {kind for inputs in INPUTS.values() for kind in inputs}
    ids = current_record_ids(
        raw.kind.in_(kinds), func.length(raw.key) == 10, raw.key.like("____-__-__"), *criteria
    )
    return (
        select(raw.key)
        .where(
            raw.id.in_(ids),
            or_(
                daily_projection_pending(adapter=adapter),
                heart_set_pending(),
                time_choice_pending(current_record_ids(raw.kind == "heart-rate")),
            ),
        )
        .distinct()
        .order_by(raw.key)
    )


def _daily_columns(adapter: PostgreSQL, names: list[str]):
    raw = GarminRawRecord
    leaves = []
    bodies = []
    for kind, path in _DAILY_LEAVES.items():
        if kind not in names:
            continue
        member = raw.body
        for field in path:
            member = member.op("->")(field)
        present = (raw.kind == kind) & member.is_not(None)
        leaves.append((present, member))
        bodies.append((present, adapter.json_without_member(raw.body, *path)))
    if not leaves:
        return (raw.body,)
    return case(*bodies, else_=raw.body).label("body"), cast(case(*leaves), Text).label(
        "daily_leaf"
    )


def _exact_daily_body(kind: str, body: Any, leaf: str | None) -> Any:
    if leaf is None or not isinstance(body, dict):
        return body
    field, *nested = _DAILY_LEAVES[kind]
    if not nested:
        return {**body, field: parsed_leaf(leaf)}
    if isinstance(body.get(field), dict):
        return {**body, field: {**body[field], nested[0]: parsed_leaf(leaf)}}
    return body


def _exact_sleep_body(document: str) -> Any:
    # Keep epoch milliseconds and the remaining metadata in their original types.
    body = loads(document, parse_int=bounded_json_integer)
    if isinstance(body, dict):
        decoded = exact_json_loads(document, reject_unrepresentable=True)
        body.update((name, decoded[name]) for name in _SLEEP_FIELDS if name in decoded)
    return body


def _normalization_columns(session: AsyncSession, names: list[str]):
    raw = GarminRawRecord
    body, *daily = _daily_columns(database(session), names)
    if not set(_SLEEP_KINDS).intersection(names):
        return (body, *daily)
    sleep = raw.kind.in_(_SLEEP_KINDS)
    return (
        case((sleep, None), else_=body).label("body"),
        *daily,
        cast(case((sleep, raw.body)), Text).label("sleep_body"),
    )


async def newest_records(
    session: AsyncSession,
    kinds: Iterable[str],
    start: date,
    end: date,
    *,
    seen_since: datetime | None = None,
    record_ids: dict[tuple[str, str], int] | None = None,
) -> dict[str, dict[str, Any]]:
    """kind -> key -> last observed body; activities use observation time, days key range."""
    wanted = tuple(kinds)
    latest: dict[str, dict[str, Any]] = {kind: {} for kind in wanted}
    for activities in (False, True):
        names = [kind for kind in wanted if (kind == "activities") == activities]
        if not names:
            continue
        criteria = [GarminRawRecord.kind.in_(names)]
        if not activities:
            criteria += [
                GarminRawRecord.key >= start.isoformat(),
                GarminRawRecord.key <= end.isoformat(),
            ]
        ids = current_record_ids(
            *criteria, seen_since=seen_since if activities else None, activities=activities
        )
        raw = GarminRawRecord
        body, *operand_columns = _normalization_columns(session, names)
        query = select(raw.kind, raw.key, body, raw.id, *operand_columns).where(raw.id.in_(ids))
        rows = await session.execute(query)
        for result in rows:
            kind, key, body, identifier, *operands = tuple(result)
            if activities:
                key = activity_key(body) or key
            if kind in _SLEEP_KINDS:
                body = _exact_sleep_body(operands[-1])
            elif operands:
                body = _exact_daily_body(kind, body, operands[0])
            latest[kind][key] = body
            if record_ids is not None:
                record_ids[kind, key] = identifier
    return latest
