"""Read and append the owner's main sleep choices."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, or_, select, text, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timeutil import as_utc
from app.db.dialect import database_operation
from app.db.postgres import SLEEP_CHOICE_LOCK
from app.models.sleep_choices import SleepMainChoiceEvent


@dataclass(frozen=True, slots=True)
class SleepChoice:
    provider: str
    source: str
    method: str
    start: datetime
    end: datetime
    action: str


@dataclass(frozen=True)
class StoredChoice:
    id: int
    provider: str
    source: str
    method: str
    start: datetime  # aware UTC
    end: datetime  # aware UTC
    action: str


@dataclass(frozen=True, slots=True)
class SleepChoiceScope:
    provider: str
    source: str
    ranges: tuple[tuple[datetime, datetime], ...]


@database_operation
async def hold_choice_writer(session: AsyncSession) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, 0)"), {"namespace": SLEEP_CHOICE_LOCK}
    )


async def choice_events(
    session: AsyncSession, start: datetime, stop: datetime
) -> list[StoredChoice]:
    event = SleepMainChoiceEvent
    rows = await session.scalars(
        select(event).where(event.end_time >= start, event.end_time < stop).order_by(event.id)
    )
    return _stored_choices(rows)


async def latest_choice_events(
    session: AsyncSession, scopes: Sequence[SleepChoiceScope]
) -> list[StoredChoice]:
    if not scopes:
        return []
    event = SleepMainChoiceEvent
    latest = union_all(
        *(
            select(func.max(event.id)).where(
                or_(
                    *(
                        and_(event.end_time >= start, event.end_time < stop)
                        for start, stop in scope.ranges
                    )
                ),
                event.provider == scope.provider,
                event.source == scope.source,
            )
            for scope in scopes
        )
    )
    rows = await session.scalars(select(event).where(event.id.in_(latest)))
    return _stored_choices(rows)


def _stored_choices(rows: Iterable[SleepMainChoiceEvent]) -> list[StoredChoice]:
    return [
        StoredChoice(
            row.id,
            row.provider,
            row.source,
            row.method,
            as_utc(row.start_time),
            as_utc(row.end_time),
            row.action,
        )
        for row in rows
    ]


async def record_choice(
    session: AsyncSession,
    *,
    choice: SleepChoice,
) -> None:
    session.add(
        SleepMainChoiceEvent(
            provider=choice.provider,
            source=choice.source,
            method=choice.method,
            start_time=choice.start,
            end_time=choice.end,
            action=choice.action,
        )
    )
    await session.flush()
