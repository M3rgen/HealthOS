"""Resolve typed provider day observations without combining their values."""

from dataclasses import dataclass, field
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import plugin_types as sdk
from app.core.providers import APPLE
from app.schemas.dashboard import DashboardDay
from app.services import identities, readers
from app.services.identities import Observation, Policy, resolve
from app.services.readers import (
    Archives,
    ArchiveTrace,
    BoundReader,
    CalendarRead,
    DailyHrvValue,
    DailyRead,
    DailyValue,
    DashboardWindow,
    TracedArchiveReaders,
)

from .active_readers import CORE, ArchiveSelection


async def read_days(
    session: AsyncSession,
    window: DashboardWindow,
    policy: Policy,
    rows: dict[date, DashboardDay],
    archives: Archives | ArchiveSelection,
    *,
    calendar: CalendarRead,
) -> list[float | None]:
    """Resolve ``calendar.sources.metrics`` of ``rows``; only their records are read."""
    selected = (
        archives if isinstance(archives, ArchiveSelection) else ArchiveSelection(archives, CORE)
    )
    collected = await collect_days(session, window, policy, selected, calendar=calendar)
    step_hours: list[float | None] = [None] * 24
    for day, values in rows.items():
        for metric in calendar.sources.metrics:
            decision = collected.resolve(day, metric)
            resolution, selected_read = decision.resolution, decision.read
            values[metric] = resolution.value
            values["sources"][metric] = _source_details(metric, resolution)
            if metric == "hrv_ms" and resolution.selected is not None:
                values["hrv_definition"] = resolution.selected.extra.get("hrv_definition")
            if day == calendar.end_date and metric == "steps" and selected_read is not None:
                step_hours = (
                    selected_read.step_hours
                    if selected_read.step_hours is not None
                    else [None] * 24
                )
            if metric == "sleep_seconds" and decision.measurement is not None:
                values["sleep_assumptions"] = list(decision.measurement.sleep_assumptions)
    return step_hours


type SourceRead = DailyRead | sdk.DailyRead


@dataclass(frozen=True)
class DayDecision:
    resolution: identities.source_precedence.Resolution
    read: SourceRead | None
    measurement: DailyValue | sdk.DailyValue | None
    evidence: ArchiveTrace | None
    reader: BoundReader | None = None


@dataclass
class DailyTrace:
    read_archives: list[str] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)
    plugin_reads: list[readers.plugin_reading.BoundDailyRead] | None = None

    def start_archive(self, name: str) -> ArchiveTrace:
        self.read_archives.append(name)
        return ArchiveTrace()


@dataclass
class CollectedDays:
    policy: Policy
    reads: list[tuple[SourceRead, ArchiveTrace | BoundReader | None]]

    def resolve(self, day: date, metric: str) -> DayDecision:
        candidates = [
            (item, read, evidence)
            for read, evidence in self.reads
            if (item := read.days.get(day, {}).get(metric)) is not None
        ]
        # Keep the originating read even when two providers share a source code.
        observations = [
            (_daily_observation(item), read, evidence) for item, read, evidence in candidates
        ]
        resolution = resolve(metric, (item for item, _, _ in observations), self.policy)
        for item, read, origin in observations:
            if item is resolution.selected:
                return DayDecision(
                    resolution,
                    read,
                    read.days[day][metric],
                    origin if isinstance(origin, ArchiveTrace) else None,
                    origin if isinstance(origin, BoundReader) else None,
                )
        return DayDecision(resolution, None, candidates[0][0] if candidates else None, None)


async def collect_days(
    session: AsyncSession,
    window: DashboardWindow,
    policy: Policy,
    selection: ArchiveSelection,
    *,
    calendar: CalendarRead,
    trace: DailyTrace | None = None,
) -> CollectedDays:
    """Read archives once, then resolve each requested cell with its originating read."""
    collected = CollectedDays(policy, [])
    plugin_reads = trace.plugin_reads if trace is not None else None
    if trace is not None and plugin_reads is None:
        plugin_reads = await selection.required_daily(
            plugin_daily_window(window, calendar), caller=None
        )
    for archive in selection.archives:
        if archive.daily is None:
            if trace is not None:
                trace.skipped[archive.name] = "no_daily_reader"
            continue
        args = session, window, calendar.end_date, calendar.zone, calendar.sources
        evidence = None
        if trace is not None:
            if not isinstance(archive, TracedArchiveReaders):
                raise ValueError("read_context_unavailable")
            evidence = trace.start_archive(archive.name)
            reads = await archive.traced_daily(session, window, calendar, trace=evidence)
        else:
            reads = await archive.daily(*args)
        collected.reads.extend((read, evidence) for read in reads)
    if plugin_reads is None:
        plugin_reads = await selection.snapshot.plugins.daily_observations(
            plugin_daily_window(window, calendar)
        )
    collected.reads.extend((read, reader) for reader, read in plugin_reads)
    return collected


def plugin_daily_window(window: DashboardWindow, calendar: CalendarRead) -> sdk.ReadWindow:
    return sdk.ReadWindow(
        window.start, window.stop, calendar.zone.key, tuple(calendar.sources.metrics)
    )


def set_status(rows: dict[date, DashboardDay]):
    for values in rows.values():
        present = sum(
            values[key] is not None
            for key in ("steps", "sleep_seconds", "resting_bpm", "hrv_ms", "spo2")
        )
        values["status"] = (
            "empty"
            if not present
            else "partial"
            if values["partial"]
            else "complete"
            if present == 5
            else "missing"
        )


def _daily_observation(item: DailyValue | sdk.DailyValue) -> Observation:
    evidence = {"hrv_definition": item.hrv_definition} if isinstance(item, DailyHrvValue) else {}
    return Observation(item.source, item.value, provider=item.provider, extra=evidence)


def _source_details(metric: str, resolution: identities.source_precedence.Resolution) -> dict:
    details = resolution.as_dict()
    winner = resolution.selected
    show_provider = winner is not None and any(
        item.provider == APPLE for item in (winner, *resolution.alternatives)
    )
    if winner is not None and show_provider:
        details["provider"] = winner.provider
    for item, evidence in zip(resolution.alternatives, details["alternatives"], strict=True):
        if show_provider:
            evidence["provider"] = item.provider
        if metric == "hrv_ms":
            evidence["hrv_definition"] = item.extra.get("hrv_definition")
    return details
