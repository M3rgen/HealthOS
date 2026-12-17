"""Compose a private selected day from one core-only traced dashboard collection."""

import asyncio
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from sqlalchemy import Date, DateTime, String, and_, case, column, literal, select, values
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.plugin_evidence_codec import evidence_for
from app.core.plugin_health_contract import MEASURES, Selection, Unit
from app.core.plugin_types import DEFAULT_BUDGETS
from app.core.providers import APPLE, DEMO, GARMIN, GOOGLE, HEALTH_KIT
from app.core.timeutil import as_utc
from app.models.eligibility import raw_counted
from app.models.state import RawHealthData
from app.parsers.common import canonical_json
from app.services import readers as boundary
from app.services.archive import SleepChoiceScope, StoredChoice, latest_choice_events
from app.services.identities import Observation, Policy, category, google_source
from app.services.interpretation import (
    SELECTED_METHOD,
    CandidateAlternative,
    CandidateCell,
    CandidateObservation,
    CandidateScope,
    CandidateSleep,
    CandidateSleepSession,
    CandidateStream,
    CanonicalSelectedDay,
    DaySelection,
    DaySelections,
    Metric,
    ReplayedSelection,
    ReplayedSleep,
    ReplayRequest,
    SelectedBuildContext,
    SelectedBuildRequest,
    SelectedDayContent,
    SleepChoiceRead,
    SleepStaging,
    StagedChoice,
    build_selected_day,
    prepare_manual_daily,
    prepared_day_inputs,
)
from app.services.providers import active_archives, direct_presence, prepare_direct_daily
from app.services.readers import (
    ArchiveTrace,
    BoundDailyRead,
    BoundReader,
    CalendarRead,
    DailyHrvValue,
    DailyInputBudget,
    DailyInputLimit,
    DailyInputPreparation,
    DailyRead,
    DailyValue,
    DashboardSources,
    DashboardWindow,
    PreparedDayInputs,
    SleepInput,
    daily_input_row,
    daily_window,
    instant,
    sleep_wake_filter,
    sleep_wake_window,
)

from .active_readers import CORE, ArchiveSelection, read_policy
from .dashboard_daily import CollectedDays, DayDecision, plugin_daily_window
from .selected_read import (
    SelectedDay,
    SelectedDays,
    SelectedReadRequest,
    provider_code,
    selected_days,
    selection_key,
    source_code,
    traced_session_id,
)
from .sleep_sessions import (
    LatestChoice,
    SleepGroup,
    SleepItem,
    assign_roles,
    group_roles,
    selected_sleep_group,
    session_key,
    sleep_choice_ranges,
)

logger = logging.getLogger(__name__)
UNVERIFIED = "selected_evidence_unavailable"


def selected_build_context(
    settings: Settings | None = None, *, policy: Policy | None = None
) -> SelectedBuildContext:
    selection = ArchiveSelection(active_archives(settings), CORE)
    policy = policy or read_policy(settings)
    key = selection_key(policy, selection.archives)

    async def build(
        session: AsyncSession,
        day: date,
        timezone: str,
        *,
        budget: DailyInputBudget | None = None,
        builder: boundary.AdmissionBuilder | None = None,
    ) -> CanonicalSelectedDay:
        staged = builder.fork() if builder is not None else boundary.AdmissionBuilder()
        prepared = prepared_day_inputs(session, day, timezone, key)
        zone = ZoneInfo(timezone)
        request = SelectedReadRequest(
            daily_window(day, 1, zone),
            CalendarRead(day, zone, DashboardSources(), prepared=prepared),
            policy,
            selection,
            trace=True,
            plugin_reads=[],
            scope_budget=budget is None,
            builder=staged,
        )

        async def collect(
            daily: DailyInputBudget,
            *,
            refused: frozenset[str] = frozenset(),
            summary_capture: boundary.SummaryCapture,
        ) -> SelectedDayContent:
            scoped = replace(request, refused_google=refused, summary_capture=summary_capture)
            return await _collect(session, scoped, daily)

        result = await build_selected_day(
            session,
            SelectedBuildRequest(day, timezone, key, prepared=prepared, builder=staged),
            collect,
            budget=budget,
        )
        if builder is not None:
            builder.adopt(staged)
        return result

    async def qualify(derived: dict, first: date, last: date, metrics: set[str]) -> DaySelections:
        cached = _requested_cache(derived, first, last)
        states = {}
        consulted = False
        async for start, stop, plugins in _live_daily(
            first, last, derived["timezone"], selection, metrics=metrics
        ):
            consulted |= plugins.consulted
            states.update(
                ((day, metric), state)
                for day, result in cached.items()
                if start <= day <= stop
                for metric, state in _qualify_day(day, result, metrics, policy, plugins).items()
            )
        record = DaySelections(first, last, frozenset(metrics), states, plugin_consulted=consulted)
        if not record.covers(first, last, metrics):
            raise RuntimeError("selection_record_incomplete")
        return record

    async def project_sleep(
        session: AsyncSession, item: dict, timezone: str, budget: DailyInputBudget
    ) -> dict:
        return await _project_sleep(session, item, ZoneInfo(timezone), selection, policy, budget)

    async def stage_sleep(
        session: AsyncSession, items: list[dict], timezone: str, staging: SleepStaging, /
    ) -> dict[date, dict]:
        read = _SleepStage(ZoneInfo(timezone), selection, policy, staging)
        return await _stage_sleep(session, items, read)

    return SelectedBuildContext(
        key,
        build,
        prepare=_prepare,
        replay=_replay(policy, selection),
        daily_archives=tuple(
            archive.name for archive in selection.archives if archive.daily is not None
        ),
        presence=direct_presence,
        verify_direct=_verify_direct(selection),
        qualify=qualify,
        sleep_choices=_sleep_choices,
        project_sleep=project_sleep,
        stage_sleep=stage_sleep,
    )


def _replay(policy: Policy, selection: ArchiveSelection):
    async def replay(session: AsyncSession, replayed: ReplayRequest, /) -> ReplayedSelection:
        """Collect and resolve the window once, from paid inputs only, into ``builder``,
        then assign each day's sleep roles from its paid choice. A staged
        midnight-rollback date takes its selected sleep from its exceptional wake ranges."""
        paid, dates = replayed.paid, replayed.dates
        zone = ZoneInfo(replayed.timezone)
        if dates != tuple(dates[0] + timedelta(days=n) for n in range(len(dates))):
            raise ValueError("replay_window_not_contiguous")
        window = daily_window(dates[-1], len(dates), zone)
        calendar = CalendarRead(dates[-1], zone, DashboardSources())
        if replayed.direct is None:
            await _check_direct_candidates(session, paid, calendar, selection)
        request = SelectedReadRequest(
            window,
            calendar,
            policy,
            selection,
            trace=True,
            plugin_reads=[],
            builder=replayed.builder,
            summary_capture=replayed.summary_capture,
            paid=paid,
            collected=replayed.direct,
        )
        result = await selected_days(session, request)
        exceptional = {}
        for day, ranges in sorted(replayed.wake_ranges.items()):
            result, exceptional[day], replayed.seals[day, "staged"] = await _replay_exceptional(
                session, request, result, day, ranges
            )
        choices = replayed.sleep_choices
        if replayed.choice_events is not None:
            choices = _event_choices(result, replayed.choice_events, zone)
        sleep = _replayed_sleep(result, paid, choices)
        outward = _outward(result, dates, choices)
        return ReplayedSelection(result, sleep, exceptional, outward, _apple_inputs(result))

    return replay


def _event_choices(result: SelectedDays, rows: tuple, zone: ZoneInfo) -> dict[date, StagedChoice]:
    """Each day's latest choice event for its replayed sleep winner, among a transfer's
    choice rows: the choice ``_sleep`` reads for that winner over the day's choice ranges
    (the newest matching event), read here from rows the request already received."""
    events: dict[tuple[str, str], list[StoredChoice]] = defaultdict(list)
    for row in rows:
        events[row.provider, row.source].append(
            StoredChoice(
                row.id,
                row.provider,
                row.source,
                row.method,
                as_utc(row.start_time),
                as_utc(row.end_time),
                row.action,
            )
        )
    choices = {}
    for day in result.days:
        winner = day.raw_selection
        if day.metric != "sleep_seconds" or winner is None:
            continue
        group = selected_sleep_group(day.decision, day.date, day.date)
        if group.state != "listed" or not group.items:
            continue
        ranges = sleep_choice_ranges(day.date, zone, daily_window(day.date, 1, zone))
        found = [
            event
            for event in events.get((winner.provider, winner.source), ())
            if any(start <= event.end < stop for start, stop in ranges)
        ]
        if not found:
            continue
        event = max(found, key=lambda item: item.id)
        scope = f"{event.provider.lower()}.sleep_seconds"
        choices[day.date] = StagedChoice(scope, event.provider, _choice_read(event))
    return choices


def _choice_read(event: StoredChoice) -> SleepChoiceRead:
    """A stored choice event as a read: its interval's session key, action and cost."""
    fields = (event.provider, event.source, event.method, event.start, event.end)
    size = len(canonical_json((event.id, *map(str, fields), event.action)).encode())
    return SleepChoiceRead(event.id, session_key(*fields), event.action, size)


def _apple_inputs(result: SelectedDays) -> tuple[SleepInput, ...]:
    """The Apple sleep groups each day's replayed decision read from its paid fragments
    (ordinary and staged alike), in producer order: one transfer serves the view too."""
    found: list[SleepInput] = []
    for day in result.days:
        trace = day.decision.evidence
        if day.metric == "sleep_seconds" and isinstance(trace, ArchiveTrace):
            found.extend(trace.sleeps.get((day.date, HEALTH_KIT), ()))
    return tuple(found)


def _outward(
    result: SelectedDays, dates: tuple[date, ...], choices: Mapping[date, StagedChoice]
) -> dict[date, dict]:
    """Each replayed day's selected cells, direct streams and selected sleep, spelled as
    ``_content`` publishes them into a cached card (JSON form), the sleep roles from the
    day's paid choice. A cell the replay cannot publish (no read context) is left out:
    its cached claim then has nothing to equal."""
    found: dict[date, dict] = {day: {"selected": {}} for day in dates}
    for day in result.days:
        if day.metric == "sleep_seconds":
            sleep = _replayed_candidate_sleep(day, choices.get(day.date))
            found[day.date]["sleep"] = sleep.model_dump(mode="json", exclude_unset=True)
        try:
            cell = _cell(day)
        except ValueError:
            continue
        found[day.date]["selected"][day.metric] = cell.model_dump(mode="json", exclude_unset=True)
    for day in dates:
        found[day]["streams"] = [
            stream.model_dump(mode="json", exclude_unset=True)
            for stream in _additional_streams(result, day)
        ]
    return found


def _replayed_candidate_sleep(day: SelectedDay, staged: StagedChoice | None) -> CandidateSleep:
    """``_sleep``'s content over replayed inputs: the group, its sessions in their exact
    correspondence with the winner's traced inputs, and roles from the paid choice."""
    group = selected_sleep_group(day.decision, day.date, day.date)
    winner, trace = day.raw_selection, day.decision.evidence
    if group.state == "listed" and not group.items and group.total_seconds is not None:
        group = replace(group, state="daily_total_only")
    latest = None
    if staged is not None and group.items and winner is not None and trace is not None:
        # As ``_sleep``: a choice applies only to a group whose sessions are listed.
        latest = LatestChoice(staged.read.key, cast(Literal["main", "auto"], staged.read.action))
    roles = assign_roles(group.items, latest)
    sessions: tuple[CandidateSleepSession, ...] = ()
    if group.items and winner is not None and trace is not None:
        inputs = trace.sleeps[day.date, winner.source]
        sessions = tuple(
            _sleep_session(item, raw, main=item is roles.main)
            for item, raw in zip(group.items, inputs, strict=True)
        )
    return CandidateSleep(
        state=group.state,
        total_seconds=group.total_seconds,
        main_session_key=roles.main.key if roles.main is not None else None,
        main_by=roles.main_by,
        choice_stale=roles.choice_stale,
        sessions=sessions,
    )


async def _replay_exceptional(
    session: AsyncSession,
    request: SelectedReadRequest,
    result: SelectedDays,
    day: date,
    ranges: tuple[tuple[datetime, datetime], ...],
) -> tuple[SelectedDays, boundary.AdmissionBook, boundary.AdmissionBook]:
    """The selected sleep of one staged midnight-rollback date, read from paid inputs over
    its exact wake ranges (the projection the staging admitted), into a scratch book that
    is sealed on its own: the window's book keeps the date's standard read, as the native
    build does."""
    zone = request.calendar.zone
    window = daily_window(day, 1, zone)
    scratch = boundary.AdmissionBuilder()
    staged = replace(
        request,
        window=replace(window, stop=ranges[-1][1], wake_ranges=ranges),
        calendar=CalendarRead(day, zone, DashboardSources(metrics=("sleep_seconds",))),
        builder=scratch,
        summary_capture=None,
    )
    projected = await selected_days(session, staged)
    [sleep] = [cell for cell in projected.days if cell.metric == "sleep_seconds"]
    book = scratch.seal()
    return (
        replace(
            result,
            days=tuple(
                sleep if (cell.date, cell.metric) == (day, "sleep_seconds") else cell
                for cell in result.days
            ),
        ),
        book,
        scratch.sealed,
    )


def _verify_direct(selection: ArchiveSelection):
    async def verify(
        session: AsyncSession, paid: boundary.PaidReplay, dates: tuple[date, ...], timezone: str
    ) -> None:
        calendar = CalendarRead(dates[-1], ZoneInfo(timezone), DashboardSources())
        await _check_direct_candidates(session, paid, calendar, selection)

    return verify


def _replayed_sleep(
    result: SelectedDays, paid: boundary.PaidReplay, choices: Mapping[date, StagedChoice]
) -> dict[date, ReplayedSleep]:
    """Each day's sleep group with its roles. A choice was paid against the cached winner:
    the replay must still name that winner's provider, else the window changed (no
    runner-up is promoted, nothing is re-collected). As ``_sleep`` and ``_event_choices``,
    the choice applies only to a group that lists its sessions; an over-limit or
    total-only night keeps its rule roles (the lookup itself never depends on the
    stored session list)."""
    sleep = {}
    for day in result.days:
        if day.metric != "sleep_seconds":
            continue
        group = selected_sleep_group(day.decision, day.date, day.date)
        provider = group.source["provider"] if group.source is not None else None
        staged, latest = choices.get(day.date), None
        if staged is not None:
            if provider != staged.provider:
                paid.refuse()
            if group.state == "listed" and group.items:
                action = cast(Literal["main", "auto"], staged.read.action)
                latest = LatestChoice(staged.read.key, action)
        roles = assign_roles(group.items, latest)
        sleep[day.date] = ReplayedSleep(
            group.state,
            provider,
            roles.main.key if roles.main is not None else None,
            roles.main_by,
            roles.choice_stale,
            tuple((item.key, item.asleep) for item in group.items),
        )
    return sleep


async def _check_direct_candidates(
    session: AsyncSession,
    paid: boundary.PaidReplay,
    calendar: CalendarRead,
    selection: ArchiveSelection,
) -> None:
    """Before any direct read, compare each paid direct scope's current candidates (the
    archive's own preflight over each run of dates the scope paid for: normalized rows,
    raw versions, guards and bindings) with its payment. A recorder holds exactly the
    paid room, so a new candidate overflows it; a removed or resized one differs. A date
    whose occurrence was refused is never in a run (its members are unknown)."""
    # Discovery covers checked empties too; delivery stays with the paid archives.
    discovered = paid.discovery_archives()
    zone = calendar.zone
    for archive in selection.archives:
        preflight = getattr(archive, "preflight_daily", None)
        if archive.name == "google" or archive.name not in discovered or preflight is None:
            continue
        for run, metrics in paid.candidate_runs(archive.name):
            recorder = DailyInputBudget(*paid.candidate_room(archive.name, metrics, run))
            # The candidates of a widened group are what the build widened to.
            scoped = CalendarRead(run[-1], zone, DashboardSources(metrics=metrics), edges=True)
            try:
                await preflight(session, daily_window(run[-1], len(run), zone), scoped, recorder)
            except DailyInputLimit:
                found = None
            else:
                found = recorder.member_rows()
            paid.compare_candidates(archive.name, metrics, found, run)


async def _project_sleep(
    session: AsyncSession,
    item: dict,
    zone: ZoneInfo,
    selection: ArchiveSelection,
    policy: Policy,
    budget: DailyInputBudget,
) -> dict:
    day = date.fromisoformat(item["date"])
    window = daily_window(day, 1, zone)
    ranges = sleep_choice_ranges(day, zone)
    if ranges == ((window.start, window.stop),):
        return item
    # Refresh the exceptional projection inside the read snapshot. The dashboard's
    # cache and its invalidation window keep their existing civil boundaries.
    window = replace(window, stop=ranges[-1][1], wake_ranges=ranges)
    request = SelectedReadRequest(
        window,
        CalendarRead(day, zone, DashboardSources(metrics=("sleep_seconds",))),
        policy,
        selection,
        trace=True,
        plugin_reads=[],
        scope_budget=True,
        refused_google=await _admit_projected_google(session, request_ranges=ranges, budget=budget),
        builder=boundary.AdmissionBuilder(),
    )
    groups: dict[date, SleepGroup] = {}
    content = await _collect(session, request, budget, projected=groups)
    return item | {
        "projected_sleep": groups.get(day),
        "sleep_wake_ranges": ranges,
        "result": content.model_dump(mode="json", exclude_unset=True),
        "input_members": budget.member_rows(),
    }


@dataclass(frozen=True)
class _SleepStage:
    zone: ZoneInfo
    selection: ArchiveSelection
    policy: Policy
    staging: SleepStaging


async def _stage_sleep(
    session: AsyncSession, items: list[dict], read: _SleepStage
) -> dict[date, dict]:
    """Stage every midnight-rollback date of a window at once (``StageSleep``).

    One Google descriptor statement covers the exact exceptional wake ranges of all
    those dates (``sleep_wake_window``, identities and byte costs only); each date is then
    admitted on its own, Google and each direct archive's own preflight in separate trials
    of a request-only child, before any transfer. The admitted Google documents are
    transferred and decoded once into the window's memo (``staging.load``), and each
    date's projection is replayed from that memo over its exact ranges, with the
    dashboard's own adapters and policy. Nothing is written."""
    zone = read.zone
    exceptional: dict[date, tuple[dict, tuple[tuple[datetime, datetime], ...]]] = {}
    for item in items:
        day = date.fromisoformat(item["date"])
        window = daily_window(day, 1, zone)
        ranges = sleep_choice_ranges(day, zone)
        if item["state"] == "current" and ranges != ((window.start, window.stop),):
            exceptional[day] = (item, ranges)
    if not exceptional:
        return {}
    wakes = {day: ranges for day, (_, ranges) in exceptional.items()}
    google, facts = await _staged_google(session, wakes)
    admitted = {}
    for day, (_, ranges) in exceptional.items():
        child = DailyInputBudget(*read.staging.room)
        refused = _admit_staged_google(child, google.get(day, ()))
        window = _staged_window(day, zone, ranges)
        skipped = await _admit_staged_direct(session, read, window, child)
        admitted[day] = child, refused, skipped
    paid = await read.staging.load(
        session, {day: child.member_rows() for day, (child, _, _) in admitted.items()}, facts
    )
    staged = {}
    for day, (item, ranges) in exceptional.items():
        child, refused, skipped = admitted[day]
        request = SelectedReadRequest(
            _staged_window(day, zone, ranges),
            CalendarRead(day, zone, DashboardSources(metrics=("sleep_seconds",))),
            read.policy,
            read.selection,
            trace=True,
            plugin_reads=[],
            refused_google=refused,
            builder=boundary.AdmissionBuilder(),
            paid=paid,
        )
        groups: dict[date, SleepGroup] = {}
        result = await selected_days(session, request)
        content = await _content(session, request, result, skipped=skipped, projected=groups)
        staged[day] = item | {
            "projected_sleep": groups.get(day),
            "sleep_wake_ranges": ranges,
            "result": content.model_dump(mode="json", exclude_unset=True),
            "input_members": child.member_rows(),
        }
    return staged


def _staged_window(
    day: date, zone: ZoneInfo, ranges: tuple[tuple[datetime, datetime], ...]
) -> DashboardWindow:
    return replace(daily_window(day, 1, zone), stop=ranges[-1][1], wake_ranges=ranges)


async def _staged_google(
    session: AsyncSession, ranges: Mapping[date, tuple[tuple[datetime, datetime], ...]]
) -> tuple[dict[date, list[tuple[str, object, int]]], dict[str, tuple[str, str, bool]]]:
    """Identities and byte costs of the Google sleep inputs waking in each date's exact
    exceptional ranges, for every staged date in one statement (no body), and each one's
    described kind, version and eligibility, which its transfer must find again."""
    raw = RawHealthData
    table, identifier, size = daily_input_row(
        session, raw.__tablename__, raw.id, raw.raw_json
    ).selected_columns
    wakes = (
        values(
            column("day", String),
            column("start", DateTime(timezone=True)),
            column("stop", DateTime(timezone=True)),
            name="staged_wakes",
        )
        .data([(day.isoformat(), *pair) for day, found in ranges.items() for pair in found])
        .cte("staged_wakes")
    )
    # The wake predicate is written for instants; here its bounds are the batch's columns.
    start: Any = wakes.c.start
    stop: Any = wakes.c.stop
    eligible = case((raw_counted(raw, ("sleep",)), literal(True)), else_=literal(False))
    statement = (
        select(wakes.c.day, table, identifier, size, raw.data_type, raw.payload_hash, eligible)
        .select_from(raw)
        .join(wakes, and_(*sleep_wake_window(raw.source_end_time, start, stop)))
        .where(raw.data_type == "sleep")
    )
    found: dict[date, list[tuple[str, object, int]]] = defaultdict(list)
    facts: dict[str, tuple[str, str, bool]] = {}
    for day, name, key, cost, kind, version, counted in (await session.execute(statement)).all():
        found[date.fromisoformat(day)].append((name, key, cost))
        facts[str(key)] = (kind, version, bool(counted))
    return found, facts


def _admit_staged_google(
    child: DailyInputBudget, rows: Iterable[tuple[str, object, int]]
) -> frozenset[str]:
    """One date's Google sleep, admitted whole (as ``_admit_projected_google`` does)."""
    trial = DailyInputBudget(child.max_rows, child.max_bytes, child)
    try:
        for name, key, cost in rows:
            trial.add(name, key, cost, scope="google.sleep_seconds")
    except DailyInputLimit:
        return frozenset({"sleep_seconds"})
    trial.commit()
    return frozenset()


async def _admit_staged_direct(
    session: AsyncSession, read: _SleepStage, window: DashboardWindow, child: DailyInputBudget
) -> tuple[tuple[str, str], ...]:
    """Each direct archive's own sleep preflight over one date's exact ranges, in its own
    trial (``dashboard_daily._admit_archive``'s rule for a single metric)."""
    calendar = CalendarRead(
        window.first, read.zone, DashboardSources(metrics=("sleep_seconds",)), edges=True
    )
    skipped = []
    for archive in read.selection.archives:
        preflight = getattr(archive, "preflight_daily", None)
        if archive.name == "google" or preflight is None:
            continue
        trial = DailyInputBudget(child.max_rows, child.max_bytes, child)
        try:
            await preflight(session, window, calendar, trial)
        except DailyInputLimit:
            skipped.append((f"{archive.name}.sleep_seconds", "input_budget_exceeded"))
        else:
            trial.commit()
    return tuple(skipped)


async def _admit_projected_google(
    session: AsyncSession,
    *,
    request_ranges: tuple[tuple[datetime, datetime], ...],
    budget: DailyInputBudget,
) -> frozenset[str]:
    raw = RawHealthData
    probe = daily_input_row(session, raw.__tablename__, raw.id, raw.raw_json).where(
        raw.data_type == "sleep", sleep_wake_filter(raw.source_end_time, request_ranges)
    )
    trial = DailyInputBudget(budget.max_rows, budget.max_bytes, budget)
    try:
        with trial.scope("google", "sleep_seconds"):
            await trial.preflight(session, probe)
    except DailyInputLimit:
        return frozenset({"sleep_seconds"})
    trial.commit()
    return frozenset()


def _requested_cache(derived: dict, first: date, last: date) -> dict[date, dict]:
    left, right = first.isoformat(), last.isoformat()
    return {
        date.fromisoformat(item["date"]): item["result"]
        for item in derived["days"]
        if left <= item["date"] <= right
    }


@dataclass(frozen=True)
class LiveDaily:
    observed: tuple[BoundDailyRead, ...] = ()
    unavailable: tuple[BoundReader, ...] = ()
    consulted: bool = False


async def _live_daily(
    first: date, last: date, timezone: str, selection: ArchiveSelection, *, metrics: set[str]
) -> AsyncIterator[tuple[date, date, LiveDaily]]:
    plugins = ArchiveSelection.capture(None, selection.archives).snapshot.plugins
    if not metrics or not any(
        reader.readers.daily and any(_covers_metric(reader, metric) for metric in metrics)
        for reader in plugins.readers
    ):
        yield first, last, LiveDaily()
        return
    zone = ZoneInfo(timezone)
    sources = DashboardSources(metrics=sorted(metrics))
    deadline = asyncio.get_running_loop().time() + 1.0
    limit = DEFAULT_BUDGETS.metric_days
    for ordinal in range(first.toordinal(), last.toordinal() + 1, limit):
        start = date.fromordinal(ordinal)
        stop = min(last, start + timedelta(days=limit - 1))
        window = daily_window(stop, (stop - start).days + 1, zone)
        plugin_window = plugin_daily_window(window, CalendarRead(stop, zone, sources))
        observed = await plugins.qualification_daily(plugin_window, deadline=deadline)
        completed = {id(reader) for reader, _ in observed}
        covering = tuple(
            reader
            for reader in plugins.for_window(plugin_window)
            if reader.covers_daily(plugin_window)
        )
        yield (
            start,
            stop,
            LiveDaily(
                tuple((reader, row) for reader, rows in observed for row in rows),
                tuple(reader for reader in covering if id(reader) not in completed),
                consulted=bool(covering or observed),
            ),
        )


def _qualify_day(
    day: date, result: dict, metrics: set[str], policy: Policy, plugins: LiveDaily
) -> dict[str, DaySelection]:
    refused = {
        key for key, reason in result["scope"]["skipped"] if reason == "input_budget_exceeded"
    }
    observed: dict[str, DailyValue] = {}
    collected = CollectedDays(
        policy,
        [
            (DailyRead({day: observed}), None),
            *((read, reader) for reader, read in plugins.observed),
        ],
    )
    states = {}
    for metric in metrics:
        cell = result["selected"][metric]
        winner = cell["selected"]
        if cell.get("missing_reason") == UNVERIFIED:
            # Withdrawn by the publication gate (the claim differs from the replay, a null
            # winner included): checked before any cached absence.
            states[metric] = DaySelection.uncertain(UNVERIFIED)
            continue
        if winner is not None and cell["value"] is None:
            # A refused winner the gate withheld (its own provider was refused), or a
            # winner without a value: never qualified from the card.
            reason = cell.get("missing_reason")
            states[metric] = DaySelection.uncertain(
                reason if reason == "input_budget_exceeded" else UNVERIFIED
            )
            continue
        if winner is not None:
            source = _cached_source(cell, result["streams"])
            if source is None:
                states[metric] = DaySelection.uncertain("selected_evidence_unavailable")
                continue
            observed[metric] = DailyValue(cell["value"], source, winner["provider"])
        states[metric] = _qualify_metric(day, metric, collected, refused, plugins.unavailable)
    return states


def _qualify_metric(
    day: date,
    metric: str,
    collected: CollectedDays,
    refused: set[str],
    unavailable: tuple[BoundReader, ...],
) -> DaySelection:
    return qualify_decision(
        metric, collected.resolve(day, metric), collected.policy, refused, unavailable
    )


def qualify_decision(
    metric: str,
    decision: DayDecision,
    policy: Policy,
    refused: set[str],
    unavailable: tuple[BoundReader, ...],
    *,
    discarded: Iterable[BoundReader] = (),
) -> DaySelection:
    preferred = decision.resolution.selected
    if _refused_can_win(refused, metric, preferred, policy):
        return DaySelection.uncertain("input_budget_exceeded")
    if any(_unavailable_can_win(reader, metric, preferred, policy) for reader in unavailable):
        return DaySelection.uncertain("plugin_reader_not_cached")
    if any(_unavailable_can_win(reader, metric, preferred, policy) for reader in discarded):
        return DaySelection.uncertain("selected_evidence_unavailable")
    if decision.reader is not None:
        return DaySelection("displaced", "plugin_reader_not_cached")
    return DaySelection("selected" if preferred is not None else "empty")


def _covers_metric(reader: BoundReader, metric: str) -> bool:
    return reader.daily_metrics is None or metric in reader.daily_metrics


def _unavailable_can_win(
    reader: BoundReader, metric: str, preferred: Observation | None, policy: Policy
) -> bool:
    if not _covers_metric(reader, metric):
        return False
    source, kind = reader.binding.source_code, category(metric)
    return preferred is None or policy.sort_key(source, kind) < policy.sort_key(
        preferred.source, kind
    )


def _cached_source(cell: dict, streams: list) -> str | None:
    """The native source a cached winner's emitted source names, solely to address a
    lookup. A known source is itself. An ``OTHER.`` alias maps to the native source of
    the cached Google streams of the metric whose platform emits exactly that alias
    (``source_code(google_source(platform), platform)``); spellings of one native code
    collapse. No such stream, or two native codes, is unavailable."""
    source = cell["selected"]["source"]
    if not source.startswith("OTHER."):
        return source
    found = set()
    for stream in streams:
        if stream["metric"] != cell["metric"] or stream["provider"] != GOOGLE:
            continue
        metadata = stream["source_metadata"]
        platform = metadata.get("platform") if isinstance(metadata, dict) else None
        platform = platform if isinstance(platform, str) else None
        native = google_source(platform)
        if source_code(native, platform) == source:
            found.add(native)
    return found.pop() if len(found) == 1 else None


async def _sleep_choices(
    session: AsyncSession, derived: dict
) -> dict[date, SleepChoiceRead | None]:
    zone = ZoneInfo(derived["timezone"])
    winners = {}
    scopes = []
    for item in derived["days"]:
        result = item.get("result")
        if item["state"] != "current":
            continue
        # Looked up for every claimed winner, never by the card's own session list: a
        # stored card that withholds its sessions cannot also hide its choice.
        cell = (result.get("selected") or {}).get("sleep_seconds")
        if not isinstance(cell, dict):
            continue
        winner = cell.get("selected")
        if not isinstance(winner, dict) or not isinstance(result.get("streams"), list):
            # No claimed winner, or a malformed one the publication gate refuses.
            continue
        try:
            source = _cached_source(cell, result["streams"])
        except (KeyError, TypeError, AttributeError):
            # A malformed stored stream or source: no lookup; the gate refuses the card.
            continue
        if source is None or not isinstance(winner.get("provider"), str):
            continue
        day = date.fromisoformat(item["date"])
        provider = winner["provider"]
        winners[day] = (provider, source)
        ranges = item.get("sleep_wake_ranges") or sleep_choice_ranges(day, zone)
        scopes.append(SleepChoiceScope(provider, source, ranges))
    if not scopes:
        return {}
    try:
        # A statement failure must leave the outer scientific snapshot readable.
        async with session.begin_nested():
            events = await latest_choice_events(session, scopes)
    except SQLAlchemyError:
        logger.warning("SELECTED_SLEEP_CHOICE_READ_FAILED %d", len(winners))
        return {}
    _apply_projected_choices(derived, zone, events)
    choices: dict[date, SleepChoiceRead | None] = dict.fromkeys(winners)
    for event in events:
        day = event.end.astimezone(zone).date()
        if winners.get(day) != (event.provider, event.source):
            continue
        choices[day] = _choice_read(event)
    return choices


def _apply_projected_choices(derived: dict, zone: ZoneInfo, events: Sequence[StoredChoice]) -> None:
    for item in derived["days"]:
        group = item.get("projected_sleep")
        if group is None:
            continue
        roles = group_roles(group, zone, events)
        sleep = item["result"]["sleep"]
        sleep["main_session_key"] = roles.main.key if roles.main is not None else None
        sleep["main_by"] = roles.main_by
        sleep["choice_stale"] = roles.choice_stale
        for row, interval in zip(sleep["sessions"], group.items, strict=True):
            row["role"] = "main" if interval is roles.main else "additional"


def _refused_can_win(
    refused: set[str], metric: str, preferred: Observation | None, policy: Policy
) -> bool:
    kind_category = category(metric)
    archive_sources = {"apple": HEALTH_KIT, "garmin": GARMIN, "demo": DEMO}
    for key in refused:
        archive, _, kind = key.partition(".")
        if kind != metric:
            continue
        candidate = archive_sources.get(archive)
        # A refused Google input can be relayed from any platform. A known direct
        # source cannot displace an earlier Google observation of the same source.
        if preferred is None or candidate is None:
            return True
        if candidate == preferred.source and preferred.provider == GOOGLE:
            continue
        if policy.sort_key(candidate, kind_category) <= policy.sort_key(
            preferred.source, kind_category
        ):
            return True
    return False


async def _prepare(
    session: AsyncSession, days: tuple[date, ...], timezone: str
) -> dict[date, PreparedDayInputs] | None:
    zone = ZoneInfo(timezone)
    windows = (daily_window(day, 1, zone) for day in days)
    requested = (
        values(
            column("day", Date),
            column("day_key", String),
            column("start", DateTime(timezone=True)),
            column("stop", DateTime(timezone=True)),
        )
        .data(
            [
                (window.first, window.first.isoformat(), window.start, window.stop)
                for window in windows
            ]
        )
        .cte("prepared_days")
    )
    preparation = DailyInputPreparation({day: PreparedDayInputs() for day in days})
    if not await prepare_manual_daily(session, requested, preparation):
        return None
    if not await prepare_direct_daily(session, requested, preparation):
        return None
    return preparation.days


def _cell(day: SelectedDay) -> CandidateCell:
    origin = day.decision.evidence
    winner = day.raw_selection
    rivals = 0
    if winner is not None and winner.provider == GOOGLE and origin and origin.decoded_summaries:
        rivals = max(0, origin.decoded_summaries.get((day.date, day.metric, winner.source), 0) - 1)
    if day.evidence is None:
        raise ValueError("read_context_unavailable")
    return CandidateCell(
        metric=day.metric,
        selected=day.selected,
        value=day.value,
        unit=cast(Unit, day.unit),
        definition=day.definition,
        method_version=day.method_version,
        missing_reason=day.missing_reason,
        evidence=day.evidence,
        alternatives=tuple(
            CandidateAlternative(
                source=item.source,
                provider=item.provider,
                value=item.value,
                definition=item.definition,
            )
            for item in day.alternatives
        ),
        rival_records=rivals,
    )


def _sleep_session(item: SleepItem, raw: SleepInput, *, main: bool) -> CandidateSleepSession:
    if not raw.evidence.ids:
        raise ValueError("read_context_unavailable")
    start, end = instant(item.start), instant(item.end)
    evidence = evidence_for(raw.evidence.ids)
    selected = Selection(
        source_code(item.source, raw.evidence.platform), provider_code(item.provider)
    )
    return CandidateSleepSession(
        key=item.key,
        session_id=traced_session_id(selected, start, end, evidence.digest, item.method),
        selected=selected,
        start=start,
        end=end,
        value=item.asleep,
        method_version=item.method,
        assumptions=item.assumptions,
        evidence=evidence,
        role="main" if main else "additional",
    )


async def _sleep(
    session: AsyncSession,
    request: SelectedReadRequest,
    day: SelectedDay,
    *,
    projected: dict[date, SleepGroup] | None = None,
) -> CandidateSleep:
    group = selected_sleep_group(day.decision, day.date, day.date)
    winner, trace = day.raw_selection, day.decision.evidence
    if group.state == "listed" and not group.items and group.total_seconds is not None:
        group = replace(group, state="daily_total_only")
    sessions: tuple[CandidateSleepSession, ...] = ()
    zone = request.calendar.zone
    choices = []
    if projected is not None:
        projected[day.date] = group
    elif group.items and winner is not None and trace is not None:
        choices = await latest_choice_events(
            session,
            [
                SleepChoiceScope(
                    winner.provider,
                    winner.source,
                    sleep_choice_ranges(day.date, zone, request.window),
                )
            ],
        )
    roles = group_roles(group, zone, choices)
    if group.items and winner is not None and trace is not None:
        # The group creates one item in trace order, from this exact winner and UTC interval.
        inputs = trace.sleeps[day.date, winner.source]
        sessions = tuple(
            _sleep_session(item, raw, main=item is roles.main)
            for item, raw in zip(group.items, inputs, strict=True)
        )
    return CandidateSleep(
        state=group.state,
        total_seconds=group.total_seconds,
        main_session_key=roles.main.key if roles.main is not None else None,
        main_by=roles.main_by,
        choice_stale=roles.choice_stale,
        sessions=sessions,
    )


def _stream(day: date, metric: Metric, cell: DailyValue, trace: ArchiveTrace) -> CandidateStream:
    measure = "sleep_sessions" if metric == "sleep_seconds" else metric
    unit, definitions = MEASURES[measure]
    inputs = trace.scalars.get((day, metric, cell.source))
    if metric == "sleep_seconds":
        sleep_ids = (trace.daily_sleep_ids or {}).get((day, cell.source), [])
        ids = tuple(key for key in sleep_ids if key is not None) if None not in sleep_ids else ()
    else:
        ids = inputs.ids if inputs else ()
    if not ids:
        raise ValueError("read_context_unavailable")
    members = tuple(sorted(set(ids)))
    native = cell.admitted_cell()
    if trace.builder is not None and native is not None:
        reduction = trace.builder.projected(native)
        if reduction.value != cell.value or reduction.witnesses != members:
            raise ValueError("inconsistent_admission_projection")
        members = reduction.witnesses
    summary = evidence_for(members)
    sole_member = members[0] if len(members) == 1 else None
    basis = "civil_day_summary"
    if metric == "sleep_seconds":
        basis = "wake_day"
    elif cell.provider == APPLE:
        if metric != "steps":
            basis = "civil_day_samples"
        elif day not in trace.undivided_steps:
            basis = "interval_allocation"
    definition = (
        cell.hrv_definition
        if isinstance(cell, DailyHrvValue)
        else (inputs.definition if inputs and inputs.definition else definitions[0])
    )
    return CandidateStream(
        metric=metric,
        source=source_code(cell.source, cell.reported_platform()),
        provider=provider_code(cell.provider),
        source_metadata=None,
        definition=definition,
        unit="%" if unit == "percent" else unit,
        time_basis=basis,
        method_version=SELECTED_METHOD,
        value=cell.value,
        state="measured" if basis in ("civil_day_summary", "civil_day_samples") else "estimated",
        uncertainties=list(cell.sleep_assumptions),
        observations=[
            CandidateObservation(
                record=sole_member or "evidence." + summary.digest,
                value=cell.value,
                source_start=None,
                source_end=None,
                source_timezone=None,
                source_day=day.isoformat(),
                evidence_id=sole_member,
                evidence=summary,
                evidence_members=members,
            )
        ],
    )


def _additional_streams(result: SelectedDays, day: date) -> list[CandidateStream]:
    metrics = {metric for read, _ in result.collected.reads for metric in read.days.get(day, {})}
    streams = [
        _stream(day, cast(Metric, metric), cell, trace)
        for metric in sorted(metrics)
        for cell, _, trace in result.collected.admitted(day, metric)
        if isinstance(trace, ArchiveTrace)
        and isinstance(cell, DailyValue)
        and cell.provider != GOOGLE
    ]
    return sorted(streams, key=lambda stream: (stream.metric, stream.provider, stream.source))


async def _collect(
    session: AsyncSession,
    request: SelectedReadRequest,
    budget: DailyInputBudget,
    *,
    projected: dict[date, SleepGroup] | None = None,
) -> SelectedDayContent:
    result = await selected_days(session, request, budget=budget)
    return await _content(session, request, result, projected=projected)


async def _content(
    session: AsyncSession,
    request: SelectedReadRequest,
    result: SelectedDays,
    *,
    skipped: tuple[tuple[str, str], ...] = (),
    projected: dict[date, SleepGroup] | None = None,
) -> SelectedDayContent:
    """A selected day's content from its read; ``skipped``: scopes refused before it."""
    day = request.calendar.end_date
    sleep = next(cell for cell in result.days if cell.metric == "sleep_seconds")
    skipped = (*result.scope.skipped, *skipped)
    refused = {key.split(".", 1)[1] for key, reason in skipped if reason == "input_budget_exceeded"}
    return SelectedDayContent(
        selected={
            cell.metric: _cell(
                replace(cell, missing_reason="input_budget_exceeded")
                if cell.selected is None and cell.metric in refused
                else cell
            )
            for cell in result.days
        },
        scope=CandidateScope(
            read_archives=(*result.scope.read_archives, "manual"),
            skipped=tuple(sorted((*skipped, ("plugin_readers", "not_cached")))),
        ),
        sleep=await _sleep(session, request, sleep, projected=projected),
        streams=(
            _projected_sleep_streams(result, sleep)
            if request.window.wake_ranges
            else _additional_streams(result, day)
        ),
    )


def _projected_sleep_streams(result: SelectedDays, sleep: SelectedDay) -> list[CandidateStream]:
    streams = _additional_streams(result, sleep.date)
    decision = sleep.decision
    cell, trace = decision.measurement, decision.evidence
    if isinstance(cell, DailyValue) and cell.provider == GOOGLE and trace is not None:
        stream = _stream(sleep.date, "sleep_seconds", cell, trace)
        streams.append(
            stream.model_copy(update={"source_metadata": {"platform": cell.reported_platform()}})
        )
    return streams
