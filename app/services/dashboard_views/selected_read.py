"""Internal daily selections and their originating archive evidence."""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from typing import cast
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.plugin_evidence_codec import Evidence, WireError, binary64, evidence_for
from app.core.plugin_health_contract import (
    MEASURES,
    READER_DAILY_METHOD,
    DailyDefinition,
    DailyMetric,
    DailyUnit,
    HealthReadError,
    ReaderOrigin,
    ReaderSelection,
    Selection,
)
from app.core.plugin_types import DailyValue as PluginDailyValue
from app.core.providers import APPLE, DEMO, GARMIN, GOOGLE, PROVIDERS
from app.models.identity_queries import plan_each_query
from app.services import readers as boundary
from app.services.identities import Observation, Policy
from app.services.identities import source_alias as source_code
from app.services.interpretation import Metric
from app.services.providers import active_archives
from app.services.readers import (
    Archives,
    ArchiveTrace,
    BoundDailyRead,
    CalendarRead,
    DailyHrvValue,
    DailyInputBudget,
    DailyValue,
    DashboardQuery,
    DashboardSources,
    DashboardWindow,
    InputEvidence,
    ReaderDailyValue,
    build_reader_evidence,
    canonical_bytes,
    daily_window,
    digest,
    displayed_observation,
)

from .active_readers import ArchiveSelection, read_policy
from .dashboard_daily import (
    CollectedDays,
    DailyTrace,
    DayDecision,
    ReadOrigin,
    collect_days,
    plugin_daily_window,
    prefetch_dashboard,
)


@dataclass(frozen=True)
class SelectedReadRequest:
    window: DashboardWindow
    calendar: CalendarRead
    policy: Policy
    selection: ArchiveSelection
    trace: bool = False
    plugin_reads: list[BoundDailyRead] | None = None
    scope_budget: bool = False
    refused_google: frozenset[str] = field(default_factory=frozenset, kw_only=True)
    builder: boundary.AdmissionBuilder | None = field(default=None, kw_only=True)
    summary_capture: boundary.SummaryCapture | None = field(default=None, kw_only=True, repr=False)
    paid: boundary.PaidReplay | None = field(default=None, kw_only=True, repr=False)
    # Archives a request already read (traced) in its live collection: collected as read.
    collected: Mapping[str, tuple] | None = field(default=None, kw_only=True, repr=False)

    @property
    def dates(self) -> tuple[date, ...]:
        return tuple(
            date.fromordinal(ordinal)
            for ordinal in range(self.window.first.toordinal(), self.window.following.toordinal())
        )


@dataclass(frozen=True)
class SelectedScope:
    read_archives: tuple[str, ...]
    skipped: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class SelectedAlternative:
    source: str
    provider: str
    value: int | float
    definition: str | None


@dataclass(frozen=True)
class SelectedDay:
    date: date
    metric: Metric
    selected: Selection | None
    value: int | float | None
    unit: str
    definition: str | None
    method_version: str | None
    missing_reason: str | None
    scope: SelectedScope
    _decision: DayDecision = field(repr=False)
    _input: InputEvidence | None = field(default=None, repr=False)
    _summary: Evidence | None = field(default=None, repr=False)
    reader_origin: ReaderOrigin | None = field(default=None, repr=False)
    evidence_unavailable_reason: str | None = None

    @property
    def raw_selection(self) -> Observation | None:
        return self._decision.resolution.selected

    @property
    def input_evidence(self) -> InputEvidence | None:
        return self._input

    @property
    def evidence(self) -> Evidence | None:
        return self._summary

    @property
    def decision(self) -> DayDecision:
        return self._decision

    @property
    def alternatives(self) -> tuple[SelectedAlternative, ...]:
        alternatives = []
        for cell, origin in self._decision.alternatives:
            inputs = _scalar_input(origin, self.date, self.metric, cell.source)
            alternatives.append(
                SelectedAlternative(
                    source_code(cell.source, _platform(cell)),
                    provider_code(cell.provider),
                    cast(int | float, cell.value),
                    daily_definition(self.metric, cell, inputs),
                )
            )
        return tuple(alternatives)


@dataclass(frozen=True)
class SelectedDays:
    collected: CollectedDays
    days: tuple[SelectedDay, ...]
    scope: SelectedScope


def selection_key(policy: Policy, archives: Archives) -> str:
    document = ["selection", 1, [policy.as_dict(), [archive.name for archive in archives]]]
    return hashlib.sha256(canonical_bytes(document)).hexdigest()[:16]


def provider_code(provider: str) -> str:
    if provider in PROVIDERS or provider == DEMO:
        return provider
    return "OTHER." + digest("provider", provider)[:16]


def traced_session_id(
    selected: Selection, start: str, end: str, evidence_digest: str, method: str
) -> str:
    return "s." + digest(
        "session", [selected.provider, selected.source, start, end, evidence_digest, method]
    )


def _platform(cell: DailyValue | PluginDailyValue | None) -> str | None:
    return cell.reported_platform() if isinstance(cell, DailyValue) else None


def _scalar_input(
    origin: ReadOrigin, day: date, metric: Metric, source: str
) -> InputEvidence | None:
    return origin.scalars.get((day, metric, source)) if isinstance(origin, ArchiveTrace) else None


def _daily_sleep_input(origin: ArchiveTrace | None, day: date, source: str) -> InputEvidence:
    ids = origin.daily_sleep_ids.get((day, source)) if origin and origin.daily_sleep_ids else None
    if not ids or None in ids:
        raise HealthReadError("read_context_unavailable")
    return InputEvidence("selected_sleep_duration/1", cast(tuple[str, ...], tuple(ids)))


def decision_input(day: date, metric: Metric, decision: DayDecision) -> InputEvidence | None:
    winner = decision.resolution.selected
    if winner is None or decision.evidence is None:
        return None
    if metric == "sleep_seconds":
        return _daily_sleep_input(decision.evidence, day, winner.source)
    return _scalar_input(decision.evidence, day, metric, winner.source)


def displayed_source(
    day: date, metric: str, decision: DayDecision, *, timezone: str
) -> dict[str, str]:
    cell = decision.measurement
    if cell is None:
        raise ValueError("read_context_unavailable")
    selected = {
        "source": source_code(cell.source, _platform(cell)),
        "provider": provider_code(cell.provider),
    }
    if decision.evidence is not None:
        try:
            inputs = decision_input(day, cast(Metric, metric), decision)
            if inputs is not None and inputs.ids:
                evidence = evidence_for(inputs.ids).digest
                selected["evidence_digest"] = evidence
                selected["observation_id"] = displayed_observation(
                    day,
                    timezone,
                    metric,
                    {
                        "selected": selected,
                        "value": decision.resolution.value,
                        "method_version": inputs.method_version,
                        "evidence": {"digest": evidence},
                    },
                )
        except (HealthReadError, WireError):
            pass
    return selected


def daily_definition(
    metric: Metric, cell: DailyValue | PluginDailyValue | None, inputs: InputEvidence | None
) -> str | None:
    if isinstance(cell, PluginDailyValue) and metric != "sleep_seconds":
        return plugin_daily_definition(metric, cell)
    if metric == "hrv_ms":
        return cell.hrv_definition if isinstance(cell, DailyHrvValue) else None
    if metric == "spo2":
        if inputs is not None:
            return inputs.definition
        if cell is not None and cell.provider == APPLE:
            return "mean_distinct_timestamps"
        return (
            "daily_average"
            if cell is not None and cell.provider in (GOOGLE, GARMIN, DEMO)
            else None
        )
    return MEASURES["sleep_sessions" if metric == "sleep_seconds" else metric][1][0]


def plugin_daily_definition(metric: DailyMetric, cell: PluginDailyValue) -> DailyDefinition | None:
    if metric in ("hrv_ms", "spo2"):
        return cell.definition
    return cast(DailyDefinition, MEASURES[metric][1][0])


def _reader_input(
    day: date, metric: DailyMetric, decision: DayDecision
) -> tuple[ReaderSelection, int | float, DailyDefinition, InputEvidence, Evidence]:
    reader, cell = decision.reader, decision.measurement
    if reader is None or not isinstance(cell, PluginDailyValue):
        raise HealthReadError("read_context_unavailable")
    unit, _ = MEASURES[metric]
    definition = plugin_daily_definition(metric, cell)
    if definition is None:
        raise HealthReadError("reader_scope_unsupported")
    registration = reader.verified_daily
    if registration is None:
        raise HealthReadError("read_context_unavailable")
    origin = ReaderOrigin(
        "plugin_reader", reader.binding.plugin_id, reader.readers.name, registration.release_digest
    )
    value = binary64(decision.resolution.value, signed_zero=True)
    selected, evidence = build_reader_evidence(
        origin,
        ReaderDailyValue(day, metric, cast(DailyUnit, unit), definition, value),
        registration=registration,
    )
    return selected, value, definition, InputEvidence(READER_DAILY_METHOD, evidence.ids), evidence


def _selected_day(
    day: date, metric: Metric, decision: DayDecision, scope: SelectedScope, traced: bool
) -> SelectedDay:
    sleep = metric == "sleep_seconds"
    unit, definitions = MEASURES["sleep_sessions" if sleep else metric]
    winner = decision.resolution.selected
    if winner is None:
        return SelectedDay(
            day,
            metric,
            None,
            None,
            unit,
            None,
            None,
            "no_selected_measurement",
            scope,
            decision,
            _summary=evidence_for(()) if traced else None,
        )
    if traced and decision.reader is not None and not sleep:
        reader, value, definition, inputs, summary = _reader_input(day, metric, decision)
        return SelectedDay(
            day,
            metric,
            Selection(reader.source, reader.provider),
            value,
            unit,
            definition,
            inputs.method_version,
            None,
            scope,
            decision,
            inputs,
            summary,
            reader.origin,
        )
    archive = decision.evidence
    inputs = _scalar_input(archive, day, metric, winner.source) if traced and not sleep else None
    definition = daily_definition(metric, decision.measurement, inputs)
    reason = None
    if traced and sleep:
        if decision.reader is None:
            inputs = _daily_sleep_input(archive, day, winner.source)
        else:
            reason = "reader_scope_unsupported"
    if traced and not sleep:
        if inputs is None or not inputs.ids:
            raise ValueError("read_context_unavailable")
        if metric == "hrv_ms":
            definition = winner.extra["hrv_definition"]
        elif metric != "resting_bpm":
            definition = inputs.definition
            if definition not in definitions:
                raise ValueError("read_context_unavailable")
    platform = _platform(decision.measurement)
    return SelectedDay(
        day,
        metric,
        Selection(source_code(winner.source, platform), provider_code(winner.provider)),
        winner.value,
        unit,
        definition,
        inputs.method_version if inputs else None,
        None,
        scope,
        decision,
        inputs,
        evidence_for(inputs.ids) if inputs else None,
        evidence_unavailable_reason=reason,
    )


async def collect_selected_days(
    session: AsyncSession,
    request: SelectedReadRequest,
    *,
    daily_sleep: bool = False,
    budget: DailyInputBudget | None = None,
) -> tuple[CollectedDays, SelectedScope]:
    trace = DailyTrace(
        skipped={f"google.{metric}": "input_budget_exceeded" for metric in request.refused_google},
        plugin_reads=request.plugin_reads,
        capture_evidence=request.trace,
        capture_daily_sleep=daily_sleep,
        budget=budget,
        scope_budget=request.scope_budget,
        builder=request.builder,
        summary_capture=request.summary_capture,
        paid=request.paid,
        injected=request.collected,
        # A replay counts its same-source summary rivals as the budgeted build does.
        capture_summary_rivals=request.paid is not None,
    )
    collected = await collect_days(
        session,
        request.window,
        request.policy,
        request.selection,
        calendar=request.calendar,
        trace=trace,
    )
    if not any(archive.name == "apple" for archive in request.selection.archives):
        trace.skipped["apple"] = "disabled"
    scope = SelectedScope(tuple(trace.read_archives), tuple(sorted(trace.skipped.items())))
    return collected, scope


async def selected_days(
    session: AsyncSession, request: SelectedReadRequest, *, budget: DailyInputBudget | None = None
) -> SelectedDays:
    """Keep the original reads and project each requested cell in civil-day order."""
    metrics = cast("tuple[Metric, ...]", tuple(request.calendar.sources.metrics))
    collected, scope = await collect_selected_days(
        session, request, daily_sleep=request.trace and "sleep_seconds" in metrics, budget=budget
    )
    days = tuple(
        _selected_day(
            day,
            metric,
            collected.resolve(day, metric, include_alternatives=True),
            scope,
            request.trace,
        )
        for day in request.dates
        for metric in metrics
    )
    if request.builder is not None:
        for day in days:
            _select_recorded(request.builder, day, request.calendar.zone.key)
    return SelectedDays(collected, days, scope)


def _select_recorded(builder: boundary.AdmissionBuilder, day: SelectedDay, timezone: str) -> None:
    item = day.decision.measurement
    if day.selected is None or not isinstance(item, DailyValue) or day.definition is None:
        return
    method = "selected_sleep_duration/1" if day.metric == "sleep_seconds" else day.method_version
    if method is None:
        return
    cell = boundary.CellKey(
        day.date, timezone, item.provider, day.metric, item.source, day.definition, method
    )
    if item.admitted_cell() == cell:
        builder.select(cell)


def _dashboard_read(
    query: DashboardQuery, settings: Settings | None, *, trace: bool
) -> SelectedReadRequest:
    zone = ZoneInfo(query.timezone)
    return SelectedReadRequest(
        daily_window(query.end_date, query.days, zone),
        CalendarRead(query.end_date, zone, DashboardSources()),
        read_policy(settings),
        ArchiveSelection.capture(None, active_archives(settings)),
        trace=trace,
    )


async def _prefetch_dashboard_read(
    session: AsyncSession, request: SelectedReadRequest
) -> SelectedReadRequest:
    await plan_each_query(session)
    selection = await prefetch_dashboard(request.selection, request.window, request.calendar)
    plugin_reads = (
        await selection.snapshot.plugins.daily_observations(
            plugin_daily_window(request.window, request.calendar)
        )
        if request.trace
        else None
    )
    return replace(request, selection=selection, plugin_reads=plugin_reads)


async def dashboard_cells(
    session: AsyncSession, query: DashboardQuery, *, settings: Settings | None, trace: bool
) -> SelectedDays:
    request = _dashboard_read(query, settings, trace=trace)
    return await selected_days(session, await _prefetch_dashboard_read(session, request))


async def traced_dashboard_cell(
    session: AsyncSession,
    query: DashboardQuery,
    day: date,
    metric: Metric,
    *,
    settings: Settings | None = None,
) -> SelectedDay:
    """Trace one cell with the callback window and policy of the dashboard it belongs to."""
    request = _dashboard_read(query, settings, trace=True)
    if not request.window.first <= day < request.window.following:
        raise ValueError("invalid_dashboard_cell")
    request = await _prefetch_dashboard_read(session, request)
    collected, scope = await collect_selected_days(
        session, request, daily_sleep=metric == "sleep_seconds"
    )
    return _selected_day(
        day, metric, collected.resolve(day, metric, include_alternatives=True), scope, True
    )
