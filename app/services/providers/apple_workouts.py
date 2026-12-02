"""Read Apple workouts and describe the two archive-copy relationships."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.apple.records import EXPORT, HAE
from app.core.plugin_types import SourceCandidate, SourceSelection
from app.core.providers import APPLE, GOOGLE, HEALTH_KIT
from app.core.timeutil import as_utc
from app.models.health import ExerciseSession
from app.services.readers import WorkoutRecord, match_workout_copies
from app.services.shared import finite_number

from .apple_normalize_values import channel_of


def relayed_workouts(candidates: Sequence[SourceCandidate]) -> SourceSelection:
    return match_workout_copies(candidates, HEALTH_KIT, APPLE, GOOGLE)


def _workout(row: ExerciseSession) -> WorkoutRecord:
    begin, end = as_utc(row.start_time), as_utc(row.end_time)
    return {
        "id": str(row.id),
        "exercise_type": row.exercise_type,
        "start_time": begin,
        "end_time": end,
        "duration_seconds": (
            finite_number(row.duration_seconds)
            if row.duration_seconds is not None
            else (end - begin).total_seconds()
        ),
        "calories_kcal": finite_number(row.calories_kcal),
        "distance_meters": finite_number(row.distance_meters),
        "source_code": HEALTH_KIT,
        "provider": APPLE,
    }


async def workouts(session: AsyncSession, start: datetime, stop: datetime) -> list[WorkoutRecord]:
    row = ExerciseSession
    rows = await session.scalars(
        select(row)
        .where(
            row.provider == APPLE,
            row.is_quarantined.is_(False),
            row.start_time >= start,
            row.start_time < stop,
            row.end_time > row.start_time,
        )
        .order_by(row.start_time, row.id)
    )
    items = rows.all()
    candidates = [
        SourceCandidate(
            str(item.id),
            channel_of(item.source_record_id) or APPLE,
            HEALTH_KIT,
            {},
            as_utc(item.start_time),
            as_utc(item.end_time),
        )
        for item in items
    ]
    selected = match_workout_copies(candidates, HEALTH_KIT, HAE, EXPORT)
    kept = {key.record_id for key in selected.selected}
    return [_workout(item) for item in items if str(item.id) in kept]
