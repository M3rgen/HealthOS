"""Adapt provider archive reads to the shared capabilities used by projections.

Reading an archive never constructs an HTTP client or requires credentials.
"""

from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.config import Settings, get_settings
from app.core.providers import APPLE, DEMO, FIT, HEALTH_KIT
from app.services.identities import GARMIN, google_source_of
from app.services.interpretation import archive_bounds as google_bounds
from app.services.interpretation import daily_values as google_days
from app.services.readers import (
    ArchiveReaders,
    ArchiveTrace,
    BoundsReader,
    CalendarRead,
    DailyHrvValue,
    DailyRead,
    DailyValue,
    DashboardSources,
    DashboardWindow,
    HeartRead,
    TracedArchiveReaders,
    TracedDailyReader,
    WorkoutRecord,
    read_current_workouts,
)
from app.services.readers import chart_heart_rate_samples as heart_rate_samples

from . import apple_readers, apple_workouts
from .garmin_readers import DailyReading, activity_windows, read_daily_values, workouts
from .garmin_readers import archive_bounds as garmin_bounds
from .garmin_readers import heart_rate_samples as provider_heart
from .garmin_track_sources import mark_tracks


async def google_heart(
    session: AsyncSession, start: datetime, stop: datetime, source_filter: ColumnElement[bool]
) -> HeartRead:
    """Keep each platform's samples intact for the projection's minute selection.

    Google is one archive, but it can deliver several competing source platforms.
    A genuinely single-platform read retains its historical hourly aggregation.
    """
    samples = [
        (moment, bpm, google_source_of((platform,)))
        for moment, bpm, platform in await heart_rate_samples(session, start, stop, source_filter)
    ]
    platforms = {source for _, _, source in samples}
    return HeartRead(
        samples,
        google_source_of(platforms) if samples else None,
        resolve_minutes=len(platforms) > 1,
    )


type TraceableDays = Callable[
    [AsyncSession, DashboardWindow, date, ZoneInfo, DashboardSources, ArchiveTrace | None],
    Awaitable[Sequence[DailyRead]],
]


def _with_trace(reader: TraceableDays) -> TracedDailyReader:
    async def read(
        session: AsyncSession,
        window: DashboardWindow,
        calendar: CalendarRead,
        *,
        trace: ArchiveTrace,
    ) -> Sequence[DailyRead]:
        return await reader(
            session, window, calendar.end_date, calendar.zone, calendar.sources, trace
        )

    return read


def provider_archive(
    name: str, provider: str, bounds: BoundsReader | None = None, *, daily: bool = True
) -> ArchiveReaders:
    """The readers of a provider whose rows carry the Garmin shape (``garmin_readers``):
    Garmin, other FIT manufacturers, and synthetic sample data (``DEMO``), each with its
    own source code so precedence and every label keep them apart. Activity-only FIT
    imports have no daily totals, sleep sessions or resting heart rate to read."""

    async def provider_workouts(
        session: AsyncSession, start: datetime, stop: datetime
    ) -> list[WorkoutRecord]:
        return await mark_tracks(session, await workouts(session, start, stop, provider))

    async def samples(
        session: AsyncSession, start: datetime, stop: datetime, source_filter: ColumnElement[bool]
    ) -> HeartRead:
        found = await provider_heart(session, start, stop, provider)
        windows = await activity_windows(session, start, stop, provider) if found else []
        return HeartRead(
            [(moment, bpm, provider) for moment, bpm in found],
            provider if found else None,
            bool(found),
            windows,
            provider if windows else None,
        )

    async def days(
        session: AsyncSession,
        window: DashboardWindow,
        end_date: date,
        zone: ZoneInfo,
        sources: DashboardSources,
        trace: ArchiveTrace | None = None,
    ) -> tuple[DailyRead, ...]:
        values = await read_daily_values(
            session, window.first, end_date, zone, DailyReading(sources.metrics, provider, trace)
        )
        return (
            DailyRead(
                {
                    day: {
                        metric: DailyHrvValue(value, provider, provider, hrv_definition="RMSSD")
                        if metric == "hrv_ms"
                        else DailyValue(
                            value,
                            provider,
                            provider,
                            ("from_normalized_columns",) if metric == "sleep_seconds" else (),
                        )
                        for metric, value in metrics.items()
                    }
                    for day, metrics in values.items()
                }
            ),
        )

    if not daily:
        return ArchiveReaders(name, samples, provider_workouts, archive_bounds=bounds)
    return TracedArchiveReaders(
        name, samples, provider_workouts, days, bounds, traced_daily=_with_trace(days)
    )


GOOGLE_ARCHIVE = TracedArchiveReaders(
    "google",
    google_heart,
    read_current_workouts,
    google_days,
    google_bounds,
    traced_daily=_with_trace(google_days),
)
GARMIN_ARCHIVE = provider_archive("garmin", GARMIN, garmin_bounds)
FIT_ARCHIVE = provider_archive("fit", FIT, daily=False)
# The sample archive pages no history beyond its own window: no bounds reader.
DEMO_ARCHIVE = provider_archive("demo", DEMO)
ARCHIVES = (GOOGLE_ARCHIVE, GARMIN_ARCHIVE, FIT_ARCHIVE, DEMO_ARCHIVE)


async def apple_samples(
    session: AsyncSession, start: datetime, stop: datetime, source_filter: ColumnElement[bool]
) -> HeartRead:
    samples = await apple_readers.heart_rate_samples(session, start, stop)
    return HeartRead(
        [(moment, bpm, HEALTH_KIT) for moment, bpm in samples],
        HEALTH_KIT if samples else None,
        resolve_minutes=bool(samples),
    )


async def apple_days(
    session: AsyncSession,
    window: DashboardWindow,
    end_date: date,
    zone: ZoneInfo,
    sources: DashboardSources,
    trace: ArchiveTrace | None = None,
) -> tuple[DailyRead, ...]:
    days, hours = await apple_readers.daily_values(
        session, window, zone, sources.metrics, trace=trace
    )
    return (
        DailyRead(
            {
                day: {
                    metric: DailyHrvValue(value, HEALTH_KIT, APPLE, hrv_definition="SDNN")
                    if metric == "hrv_ms"
                    else DailyValue(
                        value,
                        HEALTH_KIT,
                        APPLE,
                        ("from_normalized_columns",) if metric == "sleep_seconds" else (),
                    )
                    for metric, value in values.items()
                }
                for day, values in days.items()
            },
            step_hours=hours,
        ),
    )


APPLE_ARCHIVE = TracedArchiveReaders(
    "apple",
    apple_samples,
    apple_workouts.workouts,
    apple_days,
    apple_readers.archive_bounds,
    traced_daily=_with_trace(apple_days),
)
ARCHIVES_WITH_APPLE = (*ARCHIVES, APPLE_ARCHIVE)


def active_archives(settings: Settings | None = None) -> tuple[ArchiveReaders, ...]:
    """Google's relay is read before Apple's fallback for equal source codes."""
    return ARCHIVES_WITH_APPLE if (settings or get_settings()).apple_enabled else ARCHIVES
