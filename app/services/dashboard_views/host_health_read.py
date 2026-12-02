"""Project dashboard selections into the host health read contract."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal, NotRequired, TypedDict, cast
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugin_evidence_codec import (
    MAX_CIVIL_DAYS,
    CivilWindow,
    binary64,
    civil_interval,
    read_schema,
    wire_data,
)
from app.core.plugin_health_contract import (
    DAILY_METRICS,
    MEASURES,
    READER_DAILY_METHOD,
    DailyDefinition,
    DailyMetric,
    DailyUnit,
    HealthMetric,
    HealthReadError,
    HealthRow,
    ReaderOrigin,
    SelectionGroup,
    Sleep,
    coverage_groups,
    read_daily_row,
)
from app.core.plugin_types import DailyValue as PluginDailyValue
from app.core.providers import DEMO, PROVIDERS
from app.services import readers
from app.services.identities import Policy, known_source
from app.services.readers import (
    MAX_SLEEP_SESSIONS,
    CalendarRead,
    DashboardSources,
    DashboardWindow,
    InputEvidence,
    SleepInput,
    canonical_bytes,
    digest,
    evidence_summary,
    instant,
)

from .active_readers import ArchiveSelection
from .dashboard_daily import DailyTrace, DayDecision, collect_days, plugin_daily_window


class CivilWindowFields(TypedDict):
    first: str
    until: str
    timezone: str


class HostHealthRequest(TypedDict):
    metric: HealthMetric
    window: CivilWindowFields
    cutoff_at: str
    operation: NotRequired[Literal["coverage"]]


@dataclass(frozen=True)
class TracedRow:
    row: dict
    evidence: InputEvidence | None

    def health_row(self) -> HealthRow:
        data = wire_data({**self.row, "ref": "0" * 32})
        return read_schema(Sleep, data) if "wake_date" in data else read_daily_row(data)


@dataclass
class HealthTrace:
    """Private evidence for the caller's receipts, including untruncated IDs."""

    rows: tuple[TracedRow, ...] = ()


def _window(request: HostHealthRequest):
    civil = CivilWindow(**request["window"])
    try:
        cutoff = datetime.fromisoformat(request["cutoff_at"])
        start, stop = civil_interval(civil, days=MAX_CIVIL_DAYS, now=cutoff)
        zone = ZoneInfo(civil.timezone)
        today = cutoff.astimezone(zone).date()
    except (ValueError, OverflowError):
        raise ValueError("invalid_window") from None
    window = DashboardWindow(
        date.fromisoformat(civil.first), date.fromisoformat(civil.until), start, stop
    )
    return window, zone, cutoff, today


def _calendar(window: DashboardWindow, zone: ZoneInfo, metric: HealthMetric) -> CalendarRead:
    key = "sleep_seconds" if metric == "sleep_sessions" else metric
    return CalendarRead(
        end_date=window.following - timedelta(days=1),
        zone=zone,
        sources=DashboardSources(metrics=(key,)),
    )


async def prefetch_health_daily(
    request: HostHealthRequest,
    selection: ArchiveSelection,
    *,
    caller: str | None,
    deadline: float | None,
) -> list[readers.plugin_reading.BoundDailyRead]:
    if not selection.snapshot.plugins.readers:
        return []
    metric = request["metric"]
    if metric not in (*DAILY_METRICS, "sleep_sessions"):
        raise ValueError("unsupported_metric")
    window, zone, _, _ = _window(request)
    return await selection.required_daily(
        plugin_daily_window(window, _calendar(window, zone, metric)),
        caller=caller,
        deadline=deadline,
    )


def _source_code(source: str, platform: str | None = None) -> str:
    if known_source(source):
        return source
    return "OTHER." + digest("source", source if platform is None else platform)[:16]


def _provider_code(provider: str) -> str:
    if provider in PROVIDERS or provider == DEMO:
        return provider
    return "OTHER." + digest("provider", provider)[:16]


def _reader_day_row(day: date, metric: DailyMetric, decision: DayDecision) -> TracedRow:
    reader = decision.reader
    cell = decision.measurement
    if reader is None or not isinstance(cell, PluginDailyValue):
        raise HealthReadError("read_context_unavailable")
    unit, definitions = MEASURES[metric]
    definition = (
        cell.definition if metric in ("hrv_ms", "spo2") else cast(DailyDefinition, definitions[0])
    )
    if definition is None:
        raise HealthReadError("reader_scope_unsupported")
    registration = reader.verified_daily
    if registration is None:
        raise HealthReadError("read_context_unavailable")
    origin = ReaderOrigin(
        "plugin_reader",
        reader.binding.plugin_id,
        reader.readers.name,
        registration.release_digest,
    )
    value = binary64(decision.resolution.value, signed_zero=True)
    selected, evidence = readers.health_evidence.build_reader_evidence(
        origin,
        readers.health_evidence.ReaderDailyValue(
            day, metric, cast(DailyUnit, unit), definition, value
        ),
        registration=registration,
    )
    return TracedRow(
        {
            "date": day.isoformat(),
            "selected": wire_data(selected),
            "value": value,
            "unit": unit,
            "definition": definition,
            "method_version": READER_DAILY_METHOD,
            "missing_reason": None,
            "evidence": evidence_summary(evidence.ids),
        },
        InputEvidence(READER_DAILY_METHOD, evidence.ids),
    )


def _day_row(day: date, metric: DailyMetric, decision: DayDecision) -> TracedRow:
    if decision.reader is not None:
        return _reader_day_row(day, metric, decision)
    unit, definitions = MEASURES[metric]
    winner = decision.resolution.selected
    evidence = None
    selected = definition = None
    if winner is not None:
        archive = decision.evidence
        evidence = (
            archive.scalars.get((day, metric, winner.source)) if archive is not None else None
        )
        if evidence is None or not evidence.ids:
            raise ValueError("read_context_unavailable")
        selected = {
            "source": _source_code(winner.source, evidence.platform),
            "provider": _provider_code(winner.provider),
        }
        if metric == "hrv_ms":
            definition = winner.extra["hrv_definition"]
        elif metric == "resting_bpm":
            definition = definitions[0]
        else:
            definition = evidence.definition
            if definition not in definitions:
                raise ValueError("read_context_unavailable")
    return TracedRow(
        {
            "date": day.isoformat(),
            "selected": selected,
            "value": decision.resolution.value,
            "unit": unit,
            "definition": definition,
            "method_version": evidence.method_version if evidence is not None else None,
            "missing_reason": None if winner is not None else "no_selected_measurement",
            "evidence": evidence_summary(evidence.ids if evidence is not None else ()),
        },
        evidence,
    )


def _sleep_row(day: date, source: str, provider: str, item: SleepInput) -> TracedRow:
    if not item.evidence.ids:
        raise ValueError("read_context_unavailable")
    source, provider = _source_code(source, item.evidence.platform), _provider_code(provider)
    start, end = instant(item.start), instant(item.end)
    evidence = evidence_summary(item.evidence.ids)
    method = item.evidence.method_version
    session_id = "s." + digest(
        "session", [provider, source, start, end, evidence["digest"], method]
    )
    return TracedRow(
        {
            "session_id": session_id,
            "start": start,
            "end": end,
            "wake_date": day.isoformat(),
            "selected": {"source": source, "provider": provider},
            "value": item.value,
            "unit": "s",
            "definition": "estimated_asleep_duration",
            "method_version": method,
            "assumptions": item.assumptions,
            "missing_reason": None if item.value is not None else "no_selected_measurement",
            "evidence": evidence,
        },
        item.evidence,
    )


def _coverage(days: tuple[date, ...], present: set[date], today: date) -> dict:
    closed = tuple(day for day in days if day < today)
    missing = tuple(day.isoformat() for day in closed if day not in present)
    return {
        "kind": "selected_value_presence",
        "requested_days": len(days),
        "closed_days": len(closed),
        "closed_with_value": len(closed) - len(missing),
        "partial_today": today in days,
        "today_with_value": today in present if today in days else None,
        "missing_days": missing,
    }


def _coverage_order(group: SelectionGroup) -> tuple[str, ...]:
    return (
        group.selected.source,
        group.selected.provider,
        group.definition,
        group.method_version,
        group.unit,
    )


def _coverage_rows(rows: tuple[TracedRow, ...]) -> dict:
    groups = coverage_groups(traced.health_row() for traced in rows)
    ids = tuple(
        key for traced in rows if traced.evidence is not None for key in traced.evidence.ids
    )
    return {
        # Preserve the original order of core groups.
        "selections": tuple(map(wire_data, sorted(groups, key=_coverage_order))),
        "evidence": evidence_summary(ids),
    }


async def read_host_health(
    session: AsyncSession,
    request: HostHealthRequest,
    *,
    selection: ArchiveSelection,
    policy: Policy,
    trace: HealthTrace,
    plugin_reads: list[readers.plugin_reading.BoundDailyRead] | None = None,
) -> dict:
    """Read through the supplied transaction and snapshot. The caller issues receipts."""
    trace.rows = ()
    metric = request["metric"]
    if metric not in (*DAILY_METRICS, "sleep_sessions"):
        raise ValueError("unsupported_metric")
    window, zone, cutoff, today = _window(request)
    sleep = metric == "sleep_sessions"
    days = tuple(
        date.fromordinal(ordinal)
        for ordinal in range(window.first.toordinal(), window.following.toordinal())
    )
    calendar = _calendar(window, zone, metric)
    daily_trace = DailyTrace(plugin_reads=plugin_reads)
    collected = await collect_days(
        session, window, policy, selection, calendar=calendar, trace=daily_trace
    )
    key = next(iter(calendar.sources.metrics))
    decisions = [(day, collected.resolve(day, key)) for day in days]
    if sleep and any(decision.reader is not None for _, decision in decisions):
        raise HealthReadError("reader_scope_unsupported")
    present: set[date] = set()
    rows: list[TracedRow] = []
    for day, decision in decisions:
        winner = decision.resolution.selected
        if winner is not None:
            present.add(day)
        if metric != "sleep_sessions":
            rows.append(_day_row(day, metric, decision))
        elif winner is not None:
            archive = decision.evidence
            if archive is None or not (sessions := archive.sleeps.get((day, winner.source))):
                raise ValueError("read_context_unavailable")
            if len(rows) + len(sessions) > MAX_SLEEP_SESSIONS:
                raise ValueError("metric_output_budget")
            rows.extend(_sleep_row(day, winner.source, winner.provider, item) for item in sessions)

    if sleep:
        rows.sort(
            key=lambda item: tuple(
                item.row[key] for key in ("wake_date", "end", "start", "session_id")
            )
        )
    if "apple" not in daily_trace.read_archives and "apple" not in daily_trace.skipped:
        daily_trace.skipped["apple"] = "disabled"
    traced_rows = tuple(rows)
    output = {
        "contract_version": 1,
        "metric": metric,
        "window": {
            "first": window.first.isoformat(),
            "until": window.following.isoformat(),
            "timezone": zone.key,
        },
        "cutoff_at": instant(cutoff),
        "scope": {
            "reader": "dashboard_sleep_sessions" if sleep else "dashboard_daily",
            "read_archives": tuple(daily_trace.read_archives),
            "skipped": tuple(
                {"archive": archive, "reason": reason}
                for archive, reason in sorted(daily_trace.skipped.items())
            ),
        },
        "policy": {
            "version": "source_precedence/1",
            "category": "health",
            "order": tuple(_source_code(source) for source in policy.health),
            "tie": "reader_order",
        },
        "coverage": _coverage(days, present, today),
    }
    if request.get("operation") == "coverage":
        output.update(_coverage_rows(traced_rows))
    else:
        output["rows"] = tuple(item.row for item in traced_rows)
    if len(canonical_bytes(output)) > 256 * 1024:
        raise ValueError("metric_output_budget")
    trace.rows = traced_rows
    return output
