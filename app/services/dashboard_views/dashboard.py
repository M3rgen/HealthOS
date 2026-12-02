"""Civil-day dashboard read model; never modifies source health records."""

from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core import plugin_types as sdk
from app.core.config import Settings
from app.models.health import HeartRate
from app.models.identity_queries import plan_each_query
from app.schemas.dashboard import Dashboard
from app.services.identities import Policy, label, resolve_samples
from app.services.providers import APPLE_ARCHIVE, active_archives
from app.services.readers import (
    ArchiveReaders,
    CalendarRead,
    DashboardQuery,
    DashboardSources,
    daily_window,
    day_rows,
    heart_selection,
)
from app.services.shared import finite_mean

from .active_readers import ArchiveSelection, read_policy
from .dashboard_daily import (
    plugin_daily_window,
    read_days,
    set_status,
)
from .dashboard_profile import dashboard_profile


async def dashboard_data(
    session: AsyncSession,
    *,
    valid_sources_only: bool = False,
    include_source_deleted: bool = False,
    policy: Policy | None = None,
    archives: Sequence[ArchiveReaders] | None = None,
    query: DashboardQuery,
    settings: Settings | None = None,
) -> Dashboard:
    """The civil-day read model: per day the five values, each the *selected* source's value
    under the precedence policy (app/services/identities/source_precedence.py) with the other
    sources'
    values kept as ``sources[metric].alternatives``; never a sum across sources."""
    selection = ArchiveSelection.capture(archives, active_archives(settings))
    policy = policy or read_policy(settings)
    zone = ZoneInfo(query.timezone)
    window = daily_window(query.end_date, query.days, zone)
    await plan_each_query(session)
    rows, _ = day_rows(window.first, query.days, datetime.now(zone).date())
    sources = DashboardSources(include_source_deleted and not valid_sources_only)
    calendar = CalendarRead(end_date=query.end_date, zone=zone, sources=sources)
    selection = await selection.prefetch(
        ("daily", plugin_daily_window(window, calendar)),
        ("heart_rate", heart_window(query.end_date, zone)),
    )
    step_hours = await read_days(
        session,
        window,
        policy,
        rows,
        selection,
        calendar=calendar,
    )
    heart_hours, heart_sources = await _heart_chart(
        session,
        query.end_date,
        zone,
        sources.normalized(HeartRate, "heart-rate"),
        policy,
        selection,
    )
    profile = await dashboard_profile(
        session, window.stop, sources, apple_enabled=APPLE_ARCHIVE in selection.archives
    )
    set_status(rows)
    result: Dashboard = {
        "timezone": query.timezone,
        "start_date": window.first,
        "end_date": query.end_date,
        "days": list(reversed(rows.values())),
        "profile": profile,
        "charts": {
            "steps": step_hours,
            "heart_rate": heart_hours,
            "sources": {
                "steps": _chart_source(rows[query.end_date]["sources"]["steps"]),
                "heart_rate": heart_sources,
            },
        },
        "precedence": policy.as_dict(),
        "sleep_method": (
            "Uyanılan güne atanır; uyanık ve huzursuz süre çıkarılır, evre bilgisi yoksa "
            "süre üst sınırdır. Örtüşen oturumlar tek sayılır; örtüşmede süre tahminidir. "
            "Günün varsayımları sleep_assumptions alanındadır."
        ),
    }
    if missing := selection.snapshot.plugins.unavailable_readers("daily", "heart_rate"):
        result["unavailable_readers"] = missing
    return result


def _chart_source(source: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in source.items() if key != "alternatives"} | {
        "alternatives": [
            {key: value for key, value in item.items() if key != "value"}
            for item in source["alternatives"]
        ]
    }


def heart_window(day: date, zone: ZoneInfo) -> sdk.ReadWindow:
    start = datetime.combine(day, time.min, zone).astimezone(UTC)
    stop = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
    return sdk.ReadWindow(start, stop, zone.key)


async def _heart_chart(
    session: AsyncSession,
    day: date,
    zone: ZoneInfo,
    source_filter: ColumnElement[bool],
    policy: Policy,
    selection: ArchiveSelection,
) -> tuple[list[float | None], dict[str, Any]]:
    """The day's hourly means of original samples selected per minute slice: inside a
    selected workout window the activity policy picks (Garmin first), outside it the
    health policy (Fitbit first). Exact window boundaries split minutes before selection;
    hourly means use all surviving samples without first averaging sources or slices.
    Returns the 24 means and the sources card (``source``, ``label``, ``alternatives``,
    ``activity_windows`` and ``minutes_by_source``)."""
    window = heart_window(day, zone)
    start, stop = window.start, window.stop
    reads = []
    apple_samples = False
    for archive in selection.archives:
        if archive.heart_rate is not None:
            result = await archive.heart_rate(session, start, stop, source_filter)
            if result.samples:
                reads.append(result)
                apple_samples |= archive is APPLE_ARCHIVE
    extra = [read for read in await selection.snapshot.plugins.heart(window) if read.samples]
    combined = [*reads, *extra]
    # Archive count is not source count: a single reader may carry several platforms.
    # Build the source series before taking the historical single-source shortcut.
    series: dict[str, list[tuple[datetime, float]]] = {}
    for read in combined:
        for moment, bpm, source in read.samples:
            series.setdefault(source, []).append((moment, bpm))
    if not combined or (
        len(combined) == 1 and len(series) == 1 and not combined[0].resolve_minutes
    ):
        samples = combined[0].samples if combined else []
        hours = hourly_means([(moment, bpm) for moment, bpm, _ in samples], zone)
        source = combined[0].summary_source if combined else None
        return hours, {
            "source": source,
            "label": _label(source),
            "alternatives": [],
            "activity_windows": None,
        }
    windows = [window for read in reads for window in read.activity_windows]
    if extra or apple_samples:
        host = [
            sdk.HeartRead(
                r.samples,
                r.summary_source,
                r.resolve_minutes,
                r.activity_windows,
                r.activity_source,
            )
            for r in reads
        ]
        selected, chosen = heart_selection([*host, *extra], policy)
        kept = selected.samples
    else:
        kept, chosen = resolve_samples(series, windows, policy)
    hours = hourly_means([(moment, bpm) for moment, bpm, _ in kept], zone)
    ranked = sorted(series, key=lambda code: (policy.rank(code, "health"), code))
    return hours, {
        "source": ranked[0],
        "label": _label(ranked[0]),
        "alternatives": [{"source": code, "label": _label(code)} for code in ranked[1:]],
        "activity_windows": next(
            (read.activity_source for read in combined if read.activity_windows), None
        ),
        "minutes_by_source": chosen,
    }


def hourly_means(samples: list[tuple[datetime, float]], zone: ZoneInfo) -> list[float | None]:
    """Mean per local hour (24 values, None for an hour without a sample)."""
    buckets: dict[int, list[float]] = {}
    for moment, bpm in samples:
        buckets.setdefault(moment.astimezone(zone).hour, []).append(bpm)
    means = [finite_mean(buckets.get(hour, [])) for hour in range(24)]
    return [round(value, 1) if value is not None else None for value in means]


def _label(source: str | None) -> str | None:
    return label(source)
