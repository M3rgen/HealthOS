"""Project dashboard selections into the host health read contract."""

from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Literal, NotRequired, TypedDict
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugin_evidence_codec import (
    MAX_CIVIL_DAYS,
    CivilWindow,
    civil_interval,
    read_schema,
    wire_data,
)
from app.core.plugin_health_contract import (
    DAILY_METRICS,
    HealthMetric,
    HealthReadError,
    HealthRow,
    ReaderSelection,
    Selection,
    SelectionGroup,
    Sleep,
    coverage_groups,
    read_daily_row,
)
from app.services.archive import SleepChoiceScope, StoredChoice, latest_choice_events
from app.services.identities import Policy
from app.services.readers import (
    MAX_SLEEP_SESSIONS,
    BoundDailyRead,
    CalendarRead,
    DashboardSources,
    DashboardWindow,
    InputEvidence,
    SleepInput,
    canonical_bytes,
    evidence_summary,
    instant,
)

from .active_readers import ArchiveSelection
from .dashboard_daily import CollectedDays, DayDecision, plugin_daily_window
from .selected_read import (
    SelectedDay,
    SelectedReadRequest,
    collect_selected_days,
    provider_code,
    selected_days,
    source_code,
    traced_session_id,
)
from .sleep_sessions import SleepGroup, group_roles, selected_sleep_group, sleep_choice_ranges


class CivilWindowFields(TypedDict):
    first: str
    until: str
    timezone: str


class HostHealthRequest(TypedDict):
    metric: HealthMetric
    window: CivilWindowFields
    cutoff_at: str
    operation: NotRequired[Literal["coverage"]]
    include_roles: NotRequired[bool]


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
) -> list[BoundDailyRead]:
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


def _day_row(day: SelectedDay) -> TracedRow:
    selected = day.selected
    if day.reader_origin is not None and selected is not None:
        selected = ReaderSelection(selected.source, selected.provider, day.reader_origin)
    evidence = day.evidence
    if evidence is None:
        raise ValueError("read_context_unavailable")
    return TracedRow(
        {
            "date": day.date.isoformat(),
            "selected": wire_data(selected),
            "value": day.value,
            "unit": day.unit,
            "definition": day.definition,
            "method_version": day.method_version,
            "missing_reason": day.missing_reason,
            "evidence": asdict(evidence),
        },
        day.input_evidence,
    )


def _sleep_row(day: date, source: str, provider: str, item: SleepInput) -> TracedRow:
    if not item.evidence.ids:
        raise ValueError("read_context_unavailable")
    source, provider = source_code(source, item.evidence.platform), provider_code(provider)
    start, end = instant(item.start), instant(item.end)
    evidence = evidence_summary(item.evidence.ids)
    method = item.evidence.method_version
    session_id = traced_session_id(
        Selection(source, provider), start, end, evidence["digest"], method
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


def _sleep_rows_with_roles(
    group: SleepGroup,
    sessions: Sequence[SleepInput],
    zone: ZoneInfo,
    choices: Sequence[StoredChoice],
) -> Iterator[TracedRow]:
    roles = group_roles(group, zone, choices)
    for raw, item in zip(sessions, group.items, strict=True):
        row = _sleep_row(group.day, item.source, item.provider, raw)
        row.row.update(role="main" if item is roles.main else "additional", main_by=roles.main_by)
        yield row


def _choice_scopes(
    decisions: Sequence[tuple[date, DayDecision]], zone: ZoneInfo, window: DashboardWindow
) -> list[SleepChoiceScope]:
    scopes = []
    for day, decision in decisions:
        winner = decision.resolution.selected
        archive = decision.evidence
        if winner is not None and archive is not None and archive.sleeps.get((day, winner.source)):
            scopes.append(
                SleepChoiceScope(
                    winner.provider, winner.source, sleep_choice_ranges(day, zone, window)
                )
            )
    return scopes


async def _sleep_rows(
    session: AsyncSession,
    collected: CollectedDays,
    read: SelectedReadRequest,
    today: date,
    *,
    include_roles: bool,
) -> tuple[tuple[TracedRow, ...], set[date]]:
    decisions = [(day, collected.resolve(day, "sleep_seconds")) for day in read.dates]
    if any(decision.reader is not None for _, decision in decisions):
        raise HealthReadError("reader_scope_unsupported")
    zone = read.calendar.zone
    choices = (
        await latest_choice_events(session, _choice_scopes(decisions, zone, read.window))
        if include_roles
        else None
    )
    present: set[date] = set()
    rows: list[TracedRow] = []
    for day, decision in decisions:
        winner = decision.resolution.selected
        if winner is None:
            continue
        present.add(day)
        archive = decision.evidence
        if archive is None or not (sessions := archive.sleeps.get((day, winner.source))):
            raise ValueError("read_context_unavailable")
        if len(rows) + len(sessions) > MAX_SLEEP_SESSIONS:
            raise ValueError("metric_output_budget")
        if choices is None:
            rows.extend(_sleep_row(day, winner.source, winner.provider, item) for item in sessions)
            continue
        group = selected_sleep_group(decision, day, today)
        rows.extend(_sleep_rows_with_roles(group, sessions, zone, choices))
    rows.sort(
        key=lambda item: tuple(item.row[key] for key in ("wake_date", "end", "start", "session_id"))
    )
    return tuple(rows), present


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
    plugin_reads: list[BoundDailyRead] | None = None,
) -> dict:
    """Read through the supplied transaction and snapshot. The caller issues receipts."""
    trace.rows = ()
    metric = request["metric"]
    if metric not in (*DAILY_METRICS, "sleep_sessions"):
        raise ValueError("unsupported_metric")
    window, zone, cutoff, today = _window(request)
    sleep = metric == "sleep_sessions"
    calendar = _calendar(window, zone, metric)
    read = SelectedReadRequest(
        window, calendar, policy, selection, trace=True, plugin_reads=plugin_reads
    )
    if sleep:
        collected, scope = await collect_selected_days(session, read)
        traced_rows, present = await _sleep_rows(
            session,
            collected,
            read,
            today,
            include_roles=request.get("include_roles", False)
            and request.get("operation") != "coverage",
        )
    else:
        selected = await selected_days(session, read)
        scope = selected.scope
        traced_rows = tuple(_day_row(day) for day in selected.days)
        present = {day.date for day in selected.days if day.raw_selection is not None}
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
            "read_archives": scope.read_archives,
            "skipped": tuple(
                {"archive": archive, "reason": reason} for archive, reason in scope.skipped
            ),
        },
        "policy": {
            "version": "source_precedence/1",
            "category": "health",
            "order": tuple(source_code(source) for source in policy.health),
            "tie": "reader_order",
        },
        "coverage": _coverage(read.dates, present, today),
    }
    if request.get("operation") == "coverage":
        output.update(_coverage_rows(traced_rows))
    else:
        output["rows"] = tuple(item.row for item in traced_rows)
    if len(canonical_bytes(output)) > 256 * 1024:
        raise ValueError("metric_output_budget")
    trace.rows = traced_rows
    return output
