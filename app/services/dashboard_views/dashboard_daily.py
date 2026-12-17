"""Resolve typed provider day observations without combining their values."""

from collections.abc import Callable, Collection, Mapping, Set
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import plugin_types as sdk
from app.core.daily_operands import wire_operand
from app.core.daily_validity import eligible_daily
from app.core.providers import APPLE, GARMIN, GOOGLE
from app.schemas.dashboard import DashboardDay
from app.services import identities
from app.services import readers as boundary
from app.services.identities import Observation, Policy, resolve
from app.services.interpretation import LiveDirect
from app.services.readers import (
    DAILY_METRICS,
    Archives,
    ArchiveTrace,
    BoundDailyRead,
    BoundReader,
    CalendarRead,
    DailyHrvValue,
    DailyInputBudget,
    DailyInputLimit,
    DailyRead,
    DailyValue,
    DashboardSources,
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
    return fill_daily_rows(collected, rows, calendar)


type SourceRead = DailyRead | sdk.DailyRead
type ReadOrigin = ArchiveTrace | BoundReader | None
type DailyCandidate = tuple[DailyValue | sdk.DailyValue, ReadOrigin]


@dataclass(frozen=True)
class DayDecision:
    resolution: identities.source_precedence.Resolution
    read: SourceRead | None
    measurement: DailyValue | sdk.DailyValue | None
    evidence: ArchiveTrace | None
    reader: BoundReader | None = None
    alternatives: tuple[DailyCandidate, ...] = ()


@dataclass
class DailyTrace:
    read_archives: list[str] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)
    plugin_reads: list[BoundDailyRead] | None = None
    # Scope and supplied plugin reads can be retained without tracing archives.
    capture_evidence: bool = True
    capture_daily_sleep: bool = False
    budget: DailyInputBudget | None = None
    scope_budget: bool = False
    dashboard_step_packets: bool = False
    capture_summary_rivals: bool = False
    builder: boundary.AdmissionBuilder | None = field(default=None, kw_only=True)
    summary_capture: boundary.SummaryCapture | None = field(default=None, kw_only=True, repr=False)
    paid: boundary.PaidReplay | None = field(default=None, kw_only=True, repr=False)
    # Archives already read (traced) by the request's live collection, collected as read
    # instead of reading them again (a daily transfer's replay).
    injected: Mapping[str, tuple] | None = field(default=None, kw_only=True, repr=False)
    # Only these archives are read traced (the others as untraced reads); ``None``: all.
    traced_archives: frozenset[str] | None = field(default=None, kw_only=True)
    # Each traced archive's (read, trace) pairs, by archive name, as collected.
    archive_reads: dict[str, list] = field(default_factory=dict, kw_only=True, repr=False)
    # A daily transfer's live capture, handed the collection's traced reads when it ends.
    live: LiveDirect | None = field(default=None, kw_only=True, repr=False)

    def start_archive(self, name: str) -> ArchiveTrace:
        self.read_archives.append(name)
        return ArchiveTrace(
            daily_sleep_ids={} if self.capture_daily_sleep else None,
            budget=self.budget,
            decoded_summaries=(
                {}
                if name == "google" and (self.budget is not None or self.capture_summary_rivals)
                else None
            ),
            dashboard_step_packets=self.dashboard_step_packets,
            builder=self.builder,
            summary_capture=self.summary_capture if name == "google" else None,
            paid=self.paid,
        )


@dataclass
class CollectedDays:
    policy: Policy
    reads: list[tuple[SourceRead, ReadOrigin]]

    def admitted(self, day: date, metric: str):
        for read, evidence in self.reads:
            item = read.days.get(day, {}).get(metric)
            if item is not None and _admitted_cell(metric, item):
                yield item, read, evidence

    def resolve(self, day: date, metric: str, *, include_alternatives: bool = False) -> DayDecision:
        candidates = list(self.admitted(day, metric))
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
                    self._alternative_inputs(day, metric, resolution.alternatives, observations)
                    if include_alternatives and resolution.alternatives
                    else (),
                )
        return DayDecision(resolution, None, candidates[0][0] if candidates else None, None)

    @staticmethod
    def _alternative_inputs(
        day: date,
        metric: str,
        alternatives: tuple[Observation, ...],
        observations: list[tuple[Observation, SourceRead, ReadOrigin]],
    ) -> tuple[DailyCandidate, ...]:
        inputs = {id(item): (read.days[day][metric], origin) for item, read, origin in observations}
        return tuple(inputs[id(item)] for item in alternatives)


def fill_daily_rows(
    collected: CollectedDays,
    rows: dict[date, DashboardDay],
    calendar: CalendarRead,
    *,
    decisions: dict[tuple[date, str], DayDecision] | None = None,
    identify_source: Callable[[date, str, DayDecision], dict[str, str]] | None = None,
) -> list[float | None]:
    step_hours: list[float | None] = [None] * 24
    for day, values in rows.items():
        for metric in calendar.sources.metrics:
            decision = collected.resolve(day, metric, include_alternatives=decisions is not None)
            if decisions is not None:
                decisions[day, metric] = decision
            resolution, selected_read = decision.resolution, decision.read
            values[metric] = resolution.value
            values["sources"][metric] = _source_details(metric, resolution)
            if (
                identify_source
                and resolution.selected is not None
                and decision.measurement is not None
            ):
                values["sources"][metric]["selected"] = identify_source(day, metric, decision)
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


def _metric_retry_order(metrics: Collection[str]) -> Collection[str]:
    if isinstance(metrics, Set):
        return tuple(metric for metric in DAILY_METRICS if metric in metrics)
    return metrics


async def _admit_archive(
    session: AsyncSession,
    archive: TracedArchiveReaders,
    window: DashboardWindow,
    calendar: CalendarRead,
    trace: DailyTrace,
) -> CalendarRead:
    preflight, budget = archive.preflight_daily, trace.budget
    if preflight is None or budget is None:
        return calendar
    if not trace.scope_budget:
        await preflight(session, window, calendar, budget)
        return calendar
    trial = DailyInputBudget(budget.max_rows, budget.max_bytes, budget)
    try:
        await preflight(session, window, calendar, trial)
    except DailyInputLimit:
        pass
    else:
        trial.commit()
        return calendar
    # Keep one shared ceiling. A refused metric does not reserve the room
    # that another metric can still use.
    accepted = []
    for metric in _metric_retry_order(calendar.sources.metrics):
        trial = DailyInputBudget(budget.max_rows, budget.max_bytes, budget)
        try:
            await preflight(
                session,
                window,
                replace(calendar, sources=DashboardSources(metrics=(metric,))),
                trial,
            )
        except DailyInputLimit:
            trace.skipped[f"{archive.name}.{metric}"] = "input_budget_exceeded"
        else:
            trial.commit()
            accepted.append(metric)
    return replace(calendar, sources=DashboardSources(metrics=tuple(accepted)))


async def _try_scoped_apple(
    session: AsyncSession,
    archive: TracedArchiveReaders,
    window: DashboardWindow,
    calendar: CalendarRead,
    trace: DailyTrace,
    budget: DailyInputBudget,
) -> list[tuple[DailyRead, ArchiveTrace]] | None:
    trial = DailyInputBudget(budget.max_rows, budget.max_bytes, budget)
    evidence = ArchiveTrace(
        daily_sleep_ids={} if trace.capture_daily_sleep else None,
        budget=trial,
        builder=trace.builder.fork() if trace.builder is not None else None,
    )
    try:
        if archive.preflight_daily is not None:
            await archive.preflight_daily(session, window, calendar, trial)
        reads = await archive.traced_daily(session, window, calendar, trace=evidence)
    except DailyInputLimit:
        return None
    trial.commit()
    if trace.builder is not None and evidence.builder is not None:
        trace.builder.adopt(evidence.builder)
        evidence.builder = trace.builder
    return [(read, evidence) for read in reads]


async def _read_scoped_apple(
    session: AsyncSession,
    archive: TracedArchiveReaders,
    window: DashboardWindow,
    calendar: CalendarRead,
    trace: DailyTrace,
    budget: DailyInputBudget,
) -> list[tuple[DailyRead, ArchiveTrace]]:
    reads = await _try_scoped_apple(session, archive, window, calendar, trace, budget)
    if reads is not None:
        trace.read_archives.append(archive.name)
        return reads
    # Sleep can widen its window while reading. Re-admit in metric order so
    # neither a failed sleep trial nor a later metric can reserve its budget.
    accepted = []
    read_archive = False
    for metric in _metric_retry_order(calendar.sources.metrics):
        single = replace(calendar, sources=DashboardSources(metrics=(metric,)))
        reads = await _try_scoped_apple(session, archive, window, single, trace, budget)
        if reads is None:
            trace.skipped[f"{archive.name}.{metric}"] = "input_budget_exceeded"
        else:
            read_archive = True
            accepted.extend(reads)
    if read_archive:
        trace.read_archives.append(archive.name)
    return accepted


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
    admitted = {}
    if trace is not None and trace.budget is not None:
        for archive in selection.archives:
            if isinstance(archive, TracedArchiveReaders) and not (
                trace.scope_budget and archive.name == "apple"
            ):
                admitted[archive.name] = await _admit_archive(
                    session, archive, window, calendar, trace
                )
    plugin_reads = trace.plugin_reads if trace is not None else None
    if trace is not None and trace.capture_evidence and plugin_reads is None:
        plugin_reads = await selection.required_daily(
            plugin_daily_window(window, calendar), caller=None
        )
    for archive in _read_archives(selection, trace):
        if archive.daily is None:
            if trace is not None:
                trace.skipped[archive.name] = "no_daily_reader"
            continue
        args = session, window, calendar.end_date, calendar.zone, calendar.sources
        evidence = None
        if trace is not None and trace.injected is not None and archive.name in trace.injected:
            trace.read_archives.append(archive.name)
            collected.reads.extend(trace.injected[archive.name])
            continue
        if trace is not None and _traced(trace, archive.name):
            if not isinstance(archive, TracedArchiveReaders):
                raise ValueError("read_context_unavailable")
            if trace.scope_budget and trace.budget is not None and archive.name == "apple":
                collected.reads.extend(
                    await _read_scoped_apple(
                        session, archive, window, calendar, trace, trace.budget
                    )
                )
                continue
            archive_calendar = _archive_calendar(calendar, admitted, archive, trace)
            if not archive_calendar.sources.metrics:
                continue
            evidence = trace.start_archive(archive.name)
            reads = await archive.traced_daily(session, window, archive_calendar, trace=evidence)
            trace.archive_reads[archive.name] = [(read, evidence) for read in reads]
        else:
            if trace is not None:
                trace.read_archives.append(archive.name)
            reads = await archive.daily(*args)
        collected.reads.extend((read, evidence) for read in reads)
    if plugin_reads is None:
        plugin_reads = await selection.snapshot.plugins.daily_observations(
            plugin_daily_window(window, calendar)
        )
    collected.reads.extend((read, reader) for reader, read in plugin_reads)
    _hand_over(trace)
    return collected


def _hand_over(trace: DailyTrace | None) -> None:
    """A daily transfer's capture receives what this collection read traced."""
    if trace is not None and trace.live is not None:
        trace.live.collected(trace.archive_reads, trace.read_archives, trace.skipped)


def _archive_calendar(
    calendar: CalendarRead,
    admitted: Mapping[str, CalendarRead],
    archive: TracedArchiveReaders,
    trace: DailyTrace,
) -> CalendarRead:
    """An archive's admitted calendar; Google's metrics without those already refused."""
    if archive.name != "google" or not trace.skipped:
        return admitted.get(archive.name, calendar)
    metrics = tuple(
        metric for metric in calendar.sources.metrics if f"google.{metric}" not in trace.skipped
    )
    if len(metrics) == len(calendar.sources.metrics):
        return calendar
    return replace(calendar, sources=DashboardSources(metrics=metrics))


def _traced(trace: DailyTrace, name: str) -> bool:
    return trace.capture_evidence and (
        trace.traced_archives is None or name in trace.traced_archives
    )


def _read_archives(selection: ArchiveSelection, trace: DailyTrace | None):
    """A replay reads only archives its window paid for (and collects those its live
    collection already read): nothing else can publish."""
    if trace is None or trace.paid is None:
        return selection.archives
    paid = trace.paid.paid_archives() | set(trace.injected or ())
    return tuple(archive for archive in selection.archives if archive.name in paid)


def plugin_daily_window(window: DashboardWindow, calendar: CalendarRead) -> sdk.ReadWindow:
    return sdk.ReadWindow(
        window.start, window.stop, calendar.zone.key, tuple(calendar.sources.metrics)
    )


def heart_window(day: date, zone: ZoneInfo) -> sdk.ReadWindow:
    start = datetime.combine(day, time.min, zone).astimezone(UTC)
    stop = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
    return sdk.ReadWindow(start, stop, zone.key)


async def prefetch_dashboard(
    selection: ArchiveSelection,
    window: DashboardWindow,
    calendar: CalendarRead,
    *,
    capture_daily_completion: bool = False,
) -> ArchiveSelection:
    return await selection.prefetch(
        ("daily", plugin_daily_window(window, calendar)),
        ("heart_rate", heart_window(calendar.end_date, calendar.zone)),
        capture_daily_completion=capture_daily_completion,
    )


def set_status(rows: dict[date, DashboardDay]):
    for values in rows.values():
        present = sum(
            values[key] is not None
            for key in ("steps", "sleep_seconds", "resting_bpm", "hrv_ms", "spo2")
        )
        values["status"] = day_status(present, values["partial"])


def day_status(present: int, partial: bool) -> str:
    return (
        "empty"
        if not present
        else "partial"
        if partial
        else "complete"
        if present == 5
        else "missing"
    )


def _admitted_cell(metric: str, item: DailyValue | sdk.DailyValue) -> bool:
    if not isinstance(item, DailyValue) or item.provider not in (APPLE, GARMIN, GOOGLE):
        return True
    operand = wire_operand(item.value)
    return isinstance(operand, Decimal) and eligible_daily(metric, operand)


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
