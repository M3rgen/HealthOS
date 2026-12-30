"""Body measurements of a civil-day window: every counted record, never an estimate."""

from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.identity_queries import plan_each_query
from app.schemas.dashboard import BodyMeasurements, BodyMetrics, BodySeries
from app.services.providers import active_archives
from app.services.readers import DashboardQuery, DashboardSources, daily_window

from .active_readers import read_policy
from .dashboard_profile import BodyScope, body_readers, body_series
from .dashboard_profile import BodySeries as SeriesRead

# Measurement times listed per metric at most; the response holds at most four times this
# many points. Twice a day for the longest window (366 days) fits.
POINT_LIMIT = 1000


async def body_measurements(
    session: AsyncSession,
    query: DashboardQuery,
    *,
    settings: Settings | None = None,
    limit: int = POINT_LIMIT,
) -> BodyMeasurements:
    """Per metric the profile's counted measurements in the window, oldest first, and the
    newest one before it (``app/services/dashboard_views/dashboard_profile.py``).

    The newest of ``before``, ``points`` and ``unreadable`` at a day's end says what the
    dashboard profile shows for that day: the point, or the unreadable entry's ``profile``.
    """
    window = daily_window(query.end_date, query.days, ZoneInfo(query.timezone))
    await plan_each_query(session)
    scope = BodyScope.of(active_archives(settings), read_policy(settings))
    readers = body_readers(DashboardSources(), scope)
    series = await body_series(session, window.start, window.stop, readers, limit)
    metrics: BodyMetrics = {
        "height": _series(series["height"]),
        "weight": _series(series["weight"]),
        "body_fat": _series(series["body_fat"]),
        "muscle": _series(series["muscle"]),
    }
    return {
        "timezone": query.timezone,
        "start_date": window.first,
        "end_date": query.end_date,
        "point_limit": limit,
        "metrics": metrics,
    }


def _series(read: SeriesRead) -> BodySeries:
    return {
        "points": [value.point() for value in read.points],
        "before": read.before.point() if read.before is not None else None,
        "unreadable": [
            {
                "measured_at": hidden.record.measured_at,
                "source": hidden.record.source,
                "origin": hidden.record.origin,
                "profile": hidden.profile.point() if hidden.profile is not None else None,
            }
            for hidden in read.unreadable
        ],
        "truncated": read.truncated,
    }
