"""Manual and device workout reads, writes and source placement for the dashboard."""

from collections.abc import Sequence
from datetime import date
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.plugin_sdk import DuplicatePolicy
from app.core.plugin_types import CandidateKey, ReadWindow, SourceSelection, WorkoutRecord
from app.core.providers import APPLE
from app.core.timeutil import as_utc
from app.models.health import ExerciseSession
from app.models.identity_queries import plan_each_query
from app.models.manual import ManualWorkout
from app.schemas.dashboard import Workout
from app.services import readers
from app.services.identities import (
    MANUAL,
    PRIMARY,
    SECONDARY,
    Observation,
    Policy,
    label,
    resolve_sessions,
)
from app.services.providers import active_archives, relayed_workouts
from app.services.readers import (
    Archives,
    monthly_window,
    validate_workout,
    workout_choices,
)

from .active_readers import ArchiveSelection, read_policy


def workout_dict(row: ManualWorkout | ExerciseSession, source: str) -> Workout:
    """A manual workout as the API lists it (``source`` is the display label, "Manuel")."""
    duration = getattr(row, "duration_seconds", None)
    return {
        "id": str(row.id),
        "exercise_type": row.exercise_type,
        "start_time": as_utc(row.start_time),
        "end_time": as_utc(row.end_time),
        "duration_seconds": (
            float(duration)
            if source != "Manuel" and duration is not None
            else (as_utc(row.end_time) - as_utc(row.start_time)).total_seconds()
        ),
        "calories_kcal": float(row.calories_kcal) if row.calories_kcal is not None else None,
        "distance_meters": float(row.distance_meters) if row.distance_meters is not None else None,
        "source": source,
        "source_code": MANUAL,
        "provider": MANUAL,
        "priority": PRIMARY,
        "group": None,
        "alternatives": [],
        "has_track": False,
    }


def place_workouts(rows: list[dict], policy: Policy | None = None) -> list[dict]:
    """Label every row's source and place the device rows under the activity policy: a
    session that overlaps a higher-ranked source's session is ``secondary`` and listed among
    that session's ``alternatives``; nothing is merged or summed. Manual rows stay as they are.
    """
    policy = policy or Policy.from_settings()
    if any(row["provider"] == APPLE for row in rows):
        place_plugin_workouts(rows, policy, ())
        return rows
    placements = resolve_sessions(
        [
            Observation(
                row["source_code"],
                row,
                provider=row["provider"],
                record_id=f"{row['source_code']}:{row['id']}",
                start=row["start_time"],
                end=row["end_time"],
            )
            for row in rows
        ],
        policy,
    )
    by_key = {f"{row['source_code']}:{row['id']}": row for row in rows}
    for key, row in by_key.items():
        placement = placements[key]
        row["source"] = label(row["source_code"])
        row["priority"] = placement.priority
        row["group"] = (
            by_key[placement.group]["id"] if placement.group in by_key else placement.group
        )
        row["alternatives"] = [
            {
                "id": item.value["id"],
                "source": label(item.source),
                "source_code": item.source,
                "start_time": item.value["start_time"],
                "end_time": item.value["end_time"],
            }
            for item in placement.alternatives
        ]
    return rows


def place_plugin_workouts(
    rows: list[dict[str, Any]], policy: Policy, matchers: Sequence[DuplicatePolicy]
) -> None:
    if any(row["provider"] == APPLE for row in rows):
        matchers = (relayed_workouts, *matchers)
    place_workout_selection(
        rows, workout_choices(cast(Sequence[WorkoutRecord], rows), policy, matchers)
    )


def place_workout_selection(rows: list[dict[str, Any]], selection: SourceSelection) -> None:
    by_key = {CandidateKey(row["source_code"], row["provider"], row["id"]): row for row in rows}
    for row in rows:
        row.update(source=label(row["source_code"]), priority=PRIMARY, group=None, alternatives=[])
    for child, holder in selection.holders:
        row = by_key[child]
        row.update(priority=SECONDARY, group=holder.record_id)
        by_key[holder]["alternatives"].append(
            {
                key: row[key]
                for key in ("id", "source", "source_code", "provider", "start_time", "end_time")
            }
        )


async def create_workout(session: AsyncSession, values: dict[str, Any]) -> Workout:
    validate_workout(values)
    item = ManualWorkout(**values)
    session.add(item)
    await session.flush()
    await session.refresh(item)
    return workout_dict(item, "Manuel")


async def list_workouts(
    session: AsyncSession,
    first: date,
    zone: ZoneInfo,
    *,
    archives: Archives | None = None,
    settings: Settings | None = None,
) -> list[Workout]:
    selection = ArchiveSelection.capture(archives, active_archives(settings))
    snapshot = selection.snapshot
    window = monthly_window(first, zone)
    start, stop = window.start, window.stop
    await plan_each_query(session)
    rows = []
    for archive in selection.archives:
        if archive.workouts is not None:
            rows.extend(await archive.workouts(session, start, stop))
    plugin_window = ReadWindow(start, stop, zone.key)
    extra = await snapshot.plugins.read(plugin_window, "workouts", Sequence[WorkoutRecord])
    manual = (
        await session.scalars(
            select(ManualWorkout).where(
                ManualWorkout.start_time >= start,
                ManualWorkout.start_time < stop,
            )
        )
    ).all()
    selected, candidates, policies = await snapshot.plugins.workout_inputs(
        plugin_window,
        rows,
        reads=extra,
        manual_rows=cast(Sequence[WorkoutRecord], [workout_dict(row, "Manuel") for row in manual]),
        relay_match=relayed_workouts,
    )
    rows = cast(list[dict[str, Any]], selected)
    for row in rows:
        row.setdefault("has_track", False)  # Only FIT-backed readers can have a track.
    policy = read_policy(settings)
    if candidates is not None:
        place_workout_selection(
            rows, readers.plugin_reading.resolve_workout_choices(candidates, policy, policies)
        )
    else:
        place_workouts(rows, policy)
    return sorted(cast(list[Workout], rows), key=lambda row: row["start_time"], reverse=True)
