"""Archive bounds and thirty-day dashboard history pages."""

from dataclasses import dataclass
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.schemas.dashboard import History
from app.services.providers import ARCHIVES, active_archives
from app.services.readers import (
    Archives,
    CalendarRead,
    DashboardSources,
    HistoryMetric,
    checked_dates,
    daily_window,
    day_rows,
)

from .active_readers import ArchiveSelection, read_policy
from .dashboard_daily import plugin_daily_window, read_days
from .history_bounds import bounds_window, read_bounds

__all__ = ["ARCHIVES", "DEFAULT_READING", "HistoryPageNotFound", "HistoryReading", "history_data"]


class HistoryPageNotFound(ValueError):
    """The requested page lies outside the valid archive."""


@dataclass(frozen=True, slots=True)
class HistoryReading:
    """Where a history page reads from and whether the default readers may use the bounds cache."""

    archives: Archives | None = None
    use_bounds_cache: bool = True
    settings: Settings | None = None


DEFAULT_READING = HistoryReading()


async def history_data(
    session: AsyncSession,
    metric: HistoryMetric,
    page: int,
    timezone: str,
    today: date,
    *,
    reading: HistoryReading = DEFAULT_READING,
) -> History:
    archives = ArchiveSelection.capture(reading.archives, active_archives(reading.settings))
    zone = ZoneInfo(timezone)
    with checked_dates():
        end_date = today - timedelta(days=30 * (page - 1))
    # Even the oldest page is a full thirty-day window, not a clipped archive tail.
    window = daily_window(end_date, 30, zone)
    value_key = {"steps": "steps", "sleep": "sleep_seconds", "heart": "resting_bpm"}[metric]
    calendar = CalendarRead(
        end_date=end_date, zone=zone, sources=DashboardSources(metrics=(value_key,))
    )
    if archives.snapshot.plugins.remote:
        archives = await archives.prefetch(
            ("archive_bounds", bounds_window(metric, today, zone)),
            ("daily", plugin_daily_window(window, calendar)),
        )
    bounds = await read_bounds(
        session,
        metric,
        today,
        zone,
        archives,
        use_cache=reading.use_bounds_cache,
    )
    earliest_date, latest_date = bounds.earliest, bounds.latest
    total_pages = ((today - earliest_date).days // 30 + 1) if earliest_date else 1
    if page > total_pages:
        raise HistoryPageNotFound("Bu geçmiş sayfası bulunamadı.")
    # The values the dashboard shows for these days, under the same precedence policy, read
    # for this metric alone (never the profile, the charts or the other metrics).
    rows, _ = day_rows(window.first, 30, today)
    await read_days(
        session,
        window,
        read_policy(reading.settings),
        rows,
        archives,
        calendar=calendar,
    )
    return {
        "metric": metric,
        "page": page,
        "total_pages": total_pages,
        "start_date": window.first,
        "end_date": end_date,
        "earliest_date": earliest_date,
        "latest_date": latest_date,
        "timezone": timezone,
        "days": [
            {"date": row["date"], "value": row[value_key], "partial": row["partial"]}
            for row in reversed(rows.values())
        ],
    }
