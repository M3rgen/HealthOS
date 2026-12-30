"""Civil-day dashboard read model; never modifies source health records."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import partial
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core import plugin_types as sdk
from app.core.config import Settings
from app.core.plugin_health_contract import READER_DAILY_METHOD, DailyMetric, Selection
from app.models.health import HeartRate
from app.models.identity_queries import plan_each_query
from app.schemas.dashboard import Dashboard
from app.services.identities import Policy, label, resolve_samples
from app.services.interpretation import LiveDirect
from app.services.providers import APPLE_ARCHIVE, active_archives
from app.services.readers import (
    ArchiveReaders,
    BoundReader,
    CalendarRead,
    DailyHrvValue,
    DailyValue,
    DashboardQuery,
    DashboardSources,
    DashboardWindow,
    daily_window,
    day_rows,
    heart_selection,
)
from app.services.shared import finite_mean

from .active_readers import ArchiveSelection, read_policy
from .dashboard_daily import (
    DailyCandidate,
    DailyTrace,
    DayDecision,
    collect_days,
    fill_daily_rows,
    heart_window,
    plugin_daily_window,
    prefetch_dashboard,
    set_status,
)
from .dashboard_profile import BodyScope, dashboard_profile
from .explanation_capture import BoardCapture, BoardDecisions, ReaderOutcomes
from .explanation_history import HistoryWindow
from .selected_read import (
    displayed_source,
    plugin_daily_definition,
    provider_code,
    selection_key,
    source_code,
)


@dataclass(frozen=True)
class DailyWinner:
    """Identity and callback origin of the observation that produced the scalar."""

    selected: Selection | None
    plugin: bool = False
    definition: str | None = None
    method_version: str | None = None
    value: int | float | None = None
    alternatives: tuple["DailyWinner", ...] = ()

    def admitted(self, metric: str, refused: Collection[str]) -> "DailyWinner | None":
        if not refused:
            return self
        return next(
            (
                item
                for item in (self, *self.alternatives)
                if item.plugin
                or item.selected is None
                or f"{item.selected.provider.lower()}.{metric}" not in refused
            ),
            None,
        )


type DailyWinners = dict[tuple[date, str], DailyWinner]


def _winner(decision: DayDecision, *, metric: str | None = None) -> DailyWinner:
    if decision.resolution.selected is None or decision.measurement is None:
        return DailyWinner(None)
    alternatives = tuple(_candidate(item, metric=metric) for item in decision.alternatives)
    winner = _candidate((decision.measurement, decision.reader), metric=metric)
    return replace(winner, alternatives=alternatives)


def _candidate(candidate: DailyCandidate, *, metric: str | None) -> DailyWinner:
    item, origin = candidate
    reader = origin if isinstance(origin, BoundReader) else None
    definition = item.hrv_definition if isinstance(item, DailyHrvValue) else None
    method = None
    if isinstance(item, sdk.DailyValue):
        definition = item.definition
        if metric is not None and metric != "sleep_seconds":
            definition = plugin_daily_definition(cast(DailyMetric, metric), item)
            if definition is not None and reader and reader.verified_daily:
                method = READER_DAILY_METHOD
    return DailyWinner(
        _source_selection(item),
        reader is not None,
        definition,
        method,
        item.value,
    )


def _source_selection(item: DailyValue | sdk.DailyValue) -> Selection:
    platform = item.reported_platform() if isinstance(item, DailyValue) else None
    return Selection(source_code(item.source, platform), provider_code(item.provider))


async def _live_direct_trace(
    selection: ArchiveSelection,
    window: DashboardWindow,
    calendar: CalendarRead,
    live: LiveDirect,
    trace: DailyTrace | None,
) -> DailyTrace:
    """The daily transfer's capture: every direct archive read traced into the transfer's
    builder by this collection's own reads (Google stays the untraced host read), with the
    plugin observations the untraced read takes."""
    if trace is not None:
        raise ValueError("live_direct_with_selected_sources")
    plugin_reads = await selection.snapshot.plugins.daily_observations(
        plugin_daily_window(window, calendar)
    )
    return DailyTrace(
        plugin_reads=plugin_reads,
        capture_daily_sleep=True,
        live=live,
        builder=live.builder,
        traced_archives=frozenset(a.name for a in selection.archives if a.name != "google"),
    )


async def dashboard_data(
    session: AsyncSession,
    *,
    valid_sources_only: bool = False,
    include_source_deleted: bool = False,
    policy: Policy | None = None,
    archives: Sequence[ArchiveReaders] | None = None,
    query: DashboardQuery,
    settings: Settings | None = None,
    daily_winners: DailyWinners | None = None,
    include_selected_sources: bool = False,
    capture: BoardCapture | None = None,
    direct: LiveDirect | None = None,
    profile_origin: bool = False,  # only the dashboard's own route asks (ProfileMeasurement)
) -> Dashboard:
    """The civil-day read model: per day the five values, each the *selected* source's value
    under the precedence policy (app/services/identities/source_precedence.py) with the other
    sources' values kept as ``sources[metric].alternatives``; never a sum across sources."""
    selection = ArchiveSelection.capture(archives, active_archives(settings))
    policy = policy or read_policy(settings)
    zone = ZoneInfo(query.timezone)
    window = daily_window(query.end_date, query.days, zone)
    await plan_each_query(session)
    rows, _ = day_rows(window.first, query.days, datetime.now(zone).date())
    sources = DashboardSources(include_source_deleted and not valid_sources_only)
    calendar = CalendarRead(end_date=query.end_date, zone=zone, sources=sources)
    selection = await prefetch_dashboard(
        selection, window, calendar, capture_daily_completion=capture is not None
    )
    trace, reader_outcomes = (
        await _dashboard_trace(selection, window, calendar, capture=capture is not None)
        if include_selected_sources
        else (None, None)
    )
    if direct is not None:
        trace = await _live_direct_trace(selection, window, calendar, direct, trace)
    collected = await collect_days(
        session, window, policy, selection, calendar=calendar, trace=trace
    )
    decisions = {} if daily_winners is not None or capture is not None else None
    step_hours = fill_daily_rows(
        collected,
        rows,
        calendar,
        decisions=decisions,
        identify_source=(
            partial(displayed_source, timezone=query.timezone) if include_selected_sources else None
        ),
    )
    if daily_winners is not None and decisions is not None:
        daily_winners.update(
            (key, _winner(decision, metric=key[1])) for key, decision in decisions.items()
        )
    heart_hours, heart_sources = await _heart_chart(
        session,
        query.end_date,
        zone,
        sources.normalized(HeartRate, "heart-rate"),
        policy,
        selection,
    )
    scope = BodyScope.of(selection.archives, policy)
    profile = await dashboard_profile(session, window.stop, sources, scope, origin=profile_origin)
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
        "selection_key": selection_key(policy, selection.archives),
        "sleep_method": (
            "Uyanılan güne atanır; uyanık ve huzursuz süre çıkarılır, evre bilgisi yoksa "
            "süre üst sınırdır. Örtüşen oturumlar tek sayılır; örtüşmede süre tahminidir. "
            "Günün varsayımları sleep_assumptions alanındadır."
        ),
    }
    if missing := selection.snapshot.plugins.unavailable_readers("daily", "heart_rate"):
        result["unavailable_readers"] = missing
    if capture is not None and decisions is not None and reader_outcomes is not None:
        board = BoardDecisions(
            policy,
            HistoryWindow(window, zone),
            query.timezone,
            result["selection_key"],
            frozenset(archive.name for archive in selection.archives),
            reader_outcomes,
        )
        await capture.freeze(session, board, rows, decisions)
    return result


async def _dashboard_trace(
    selection: ArchiveSelection, window: DashboardWindow, calendar: CalendarRead, *, capture: bool
) -> tuple[DailyTrace, ReaderOutcomes | None]:
    plugin_window = plugin_daily_window(window, calendar)
    plugins = selection.snapshot.plugins
    completed: set[int] = set()
    observed = (
        await plugins.daily_observations(plugin_window, completed=completed)
        if capture
        else await plugins.daily_observations(plugin_window)
    )
    outcomes = None
    if capture:
        unavailable = []
        discarded = []
        for reader in plugins.for_window(plugin_window):
            if id(reader) in completed or not reader.covers_daily(plugin_window):
                continue
            cells = plugins.prefetched_daily_cells(plugin_window, reader)
            if cells is None:
                unavailable.append(reader)
            elif cells:
                discarded.append((reader, cells))
        outcomes = ReaderOutcomes(tuple(unavailable), tuple(discarded))
    return DailyTrace(
        plugin_reads=observed,
        capture_daily_sleep=True,
        dashboard_step_packets=True,
        capture_summary_rivals=capture,
    ), outcomes


def _chart_source(source: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value for key, value in source.items() if key not in {"alternatives", "selected"}
    } | {
        "alternatives": [
            {key: value for key, value in item.items() if key != "value"}
            for item in source["alternatives"]
        ]
    }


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
            "label": label(source),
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
        "label": label(ranked[0]),
        "alternatives": [{"source": code, "label": label(code)} for code in ranked[1:]],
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
