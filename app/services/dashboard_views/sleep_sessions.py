"""List the individual sessions behind each wake day's selected sleep value."""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from typing import Final, Literal, cast
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.timeutil import as_utc, microseconds
from app.models.identity_queries import plan_each_query
from app.models.sleep_choices import METHOD_LENGTH, PROVIDER_LENGTH, SOURCE_LENGTH
from app.schemas.dashboard import (
    SleepChoiceResult,
    SleepDay,
    SleepOtherSource,
    SleepSessionRow,
    SleepSourceRef,
    SleepView,
)
from app.schemas.reader_coverage import UnavailableReader
from app.services.archive import (
    SleepChoice,
    StoredChoice,
    choice_events,
    hold_choice_writer,
    record_choice,
)
from app.services.identities import Observation, Policy, label
from app.services.providers import active_archives
from app.services.readers import (
    MAX_SLEEP_SESSIONS,
    Archives,
    ArchiveTrace,
    CalendarRead,
    DashboardQuery,
    DashboardSources,
    DashboardWindow,
    SleepInput,
    daily_window,
    instant,
)

from .active_readers import ArchiveSelection, read_policy
from .dashboard_daily import (
    CollectedDays,
    DailyTrace,
    DayDecision,
    collect_days,
    plugin_daily_window,
)

MAIN_SLEEP_RULE: Final = "main_sleep/1"
MAIN_SLEEP_MIN_SECONDS = 3 * 3600


@dataclass(frozen=True)
class SleepItem:
    key: str
    provider: str
    source: str
    start: datetime
    end: datetime
    asleep: float | None
    assumptions: tuple[str, ...]
    method: str
    evidence_ids: tuple[str, ...] = ()
    exact_seconds: Fraction | None = field(default=None, kw_only=True)
    identity: tuple[str, ...] = field(default=(), kw_only=True)


@dataclass(frozen=True)
class SleepGroup:
    day: date
    partial: bool
    total_seconds: float | None
    source: SleepSourceRef | None
    state: Literal["listed", "none", "daily_total_only", "over_limit"]
    items: tuple[SleepItem, ...]
    other_sources: list[SleepOtherSource]


@dataclass(frozen=True)
class SleepGroups:
    days: list[SleepGroup]
    window: DashboardWindow
    zone: ZoneInfo
    unavailable_readers: list[UnavailableReader]


type Unchoosable = Literal["invalid_interval", "duplicate_key", "source_too_long"]


@dataclass(frozen=True)
class LatestChoice:
    key: str
    action: Literal["main", "auto"]


@dataclass(frozen=True, slots=True)
class SleepChoiceQuery:
    day: date
    timezone: str
    key: str
    choice: Literal["main", "auto"]


@dataclass(frozen=True)
class Roles:
    main: SleepItem | None
    main_by: Literal["rule", "user"] | None
    choice_stale: bool


class SleepSessionNotChoosable(Exception):
    """The key names a listed session that cannot be stored as a choice."""

    def __init__(self, reason: Unchoosable):
        super().__init__(reason)
        self.reason = reason


class SleepSessionNotFound(LookupError):
    """The key does not identify a listed session for the selected wake day."""


def session_key(provider: str, source: str, method: str, start: datetime, end: datetime) -> str:
    identity = f"{provider}\n{source}\n{method}\n{instant(start)}\n{instant(end)}"
    return "sleep." + hashlib.sha256(identity.encode()).hexdigest()[:32]


def _elapsed_microseconds(item: SleepItem) -> int:
    return microseconds(as_utc(item.end) - as_utc(item.start))


def elapsed(item: SleepItem) -> float:
    return (as_utc(item.end) - as_utc(item.start)).total_seconds()


def _main_rank(item: SleepItem) -> tuple[bool, Fraction, int, datetime]:
    duration = _elapsed_microseconds(item)
    measure = item.exact_seconds
    if measure is None and item.asleep is not None:
        measure = Fraction(str(item.asleep))
    return (
        measure is not None,
        Fraction(duration, 1_000_000) if measure is None else measure,
        duration,
        as_utc(item.end),
    )


def unchoosable_reason(item: SleepItem, items: Sequence[SleepItem]) -> Unchoosable | None:
    if _elapsed_microseconds(item) <= 0:
        return "invalid_interval"
    if sum(other.key == item.key for other in items) > 1:
        return "duplicate_key"
    if (
        len(item.source) > SOURCE_LENGTH
        or len(item.provider) > PROVIDER_LENGTH
        or len(item.method) > METHOD_LENGTH
    ):
        return "source_too_long"
    return None


def assign_roles(items: Sequence[SleepItem], latest: LatestChoice | None) -> Roles:
    ranked = [item for item in items if _elapsed_microseconds(item) > 0]
    stale = False
    if latest is not None and latest.action == "main":
        matches = [item for item in items if item.key == latest.key]
        if len(matches) == 1 and unchoosable_reason(matches[0], items) is None:
            return Roles(matches[0], "user", False)
        stale = True
    # max keeps the first item on ties. The source identity survives projection replay.
    ordered = sorted(
        ranked, key=lambda item: (item.key, item.method, item.start, item.end, item.identity)
    )
    main = max(ordered, key=_main_rank, default=None)
    if main is not None and _main_rank(main)[1] >= MAIN_SLEEP_MIN_SECONDS:
        return Roles(main, "rule", stale)
    return Roles(None, None, stale)


def _midnight_rollback(boundary: datetime, zone: ZoneInfo) -> tuple[datetime, datetime] | None:
    local = boundary.astimezone(zone)
    repeated = local.replace(fold=1).astimezone(UTC)
    last = repeated - datetime.resolution if repeated > boundary else boundary
    if last.astimezone(zone).date() == local.date():
        return None
    # Between the two midnights the clock may briefly return to the preceding date.
    first = boundary
    while last - first > datetime.resolution:
        middle = first + (last - first) // 2
        if middle.astimezone(zone).date() == local.date():
            first = middle
        else:
            last = middle
    return last, repeated


def sleep_choice_ranges(
    day: date, zone: ZoneInfo, window: DashboardWindow | None = None
) -> tuple[tuple[datetime, datetime], ...]:
    bounds = daily_window(day, 1, zone)
    opening = _midnight_rollback(bounds.start, zone)
    closing = _midnight_rollback(bounds.stop, zone)
    if opening is None:
        ranges = [(bounds.start, bounds.stop)]
    else:
        ranges = [(bounds.start, opening[0]), (opening[1], bounds.stop)]
    if closing is not None and (window is None or closing[0] < window.stop):
        ranges.append((closing[0], min(closing[1], window.stop) if window else closing[1]))
    return tuple(ranges)


def _latest_choice(
    events: Sequence[StoredChoice], group: SleepGroup, zone: ZoneInfo
) -> LatestChoice | None:
    source = group.source
    if group.state != "listed" or source is None:
        return None
    candidates = (
        event
        for event in events
        if event.provider == source["provider"]
        and event.source == source["source"]
        and event.end.astimezone(zone).date() == group.day
    )
    latest = max(candidates, key=lambda event: event.id, default=None)
    if latest is None:
        return None
    return LatestChoice(
        session_key(latest.provider, latest.source, latest.method, latest.start, latest.end),
        cast(Literal["main", "auto"], latest.action),
    )


def _sleep_item(winner: Observation, item: SleepInput) -> SleepItem:
    start, end = as_utc(item.start), as_utc(item.end)
    return SleepItem(
        session_key(winner.provider, winner.source, item.evidence.method_version, start, end),
        winner.provider,
        winner.source,
        start,
        end,
        item.value,
        item.assumptions,
        item.evidence.method_version,
        tuple(sorted(item.evidence.ids)),
        exact_seconds=item.exact_seconds,
        identity=item.identity,
    )


def _session_count(collected: CollectedDays, day: date, source: Observation) -> int | None:
    for read, evidence in collected.reads:
        value = read.days.get(day, {}).get("sleep_seconds")
        if (
            isinstance(evidence, ArchiveTrace)
            and value is not None
            and (value.source, value.provider) == (source.source, source.provider)
        ):
            count = len(evidence.sleeps.get((day, source.source), []))
            return count if count <= MAX_SLEEP_SESSIONS else None
    return None


def _source_ref(item: Observation) -> SleepSourceRef:
    return {
        "source": item.source,
        "label": label(item.source) or item.source,
        "provider": item.provider,
    }


def selected_sleep_group(
    decision: DayDecision,
    day: date,
    today: date,
    other_sources: list[SleepOtherSource] | None = None,
) -> SleepGroup:
    resolution = decision.resolution
    winner = resolution.selected
    if winner is None:
        return SleepGroup(day, day == today, None, None, "none", (), [])
    state: Literal["listed", "daily_total_only", "over_limit"] = "listed"
    items: tuple[SleepItem, ...] = ()
    if decision.reader is not None:
        state = "daily_total_only"
    elif decision.evidence is not None:
        evidence = decision.evidence.sleeps.get((day, winner.source), [])
        if len(evidence) > MAX_SLEEP_SESSIONS:
            state = "over_limit"
        else:
            items = tuple(_sleep_item(winner, item) for item in evidence)
    return SleepGroup(
        day, day == today, resolution.value, _source_ref(winner), state, items, other_sources or []
    )


def _sleep_group(collected: CollectedDays, day: date, today: date) -> SleepGroup:
    decision = collected.resolve(day, "sleep_seconds")
    other_sources: list[SleepOtherSource] = [
        {
            **_source_ref(item),
            "value": item.value,
            "sessions": _session_count(collected, day, item),
        }
        for item in decision.resolution.alternatives
    ]
    return selected_sleep_group(decision, day, today, other_sources)


async def read_sleep_groups(
    session: AsyncSession,
    *,
    query: DashboardQuery,
    settings: Settings | None = None,
    policy: Policy | None = None,
    archives: Archives | None = None,
) -> SleepGroups:
    selection = ArchiveSelection.capture(archives, active_archives(settings))
    policy = policy or read_policy(settings)
    zone = ZoneInfo(query.timezone)
    window = daily_window(query.end_date, query.days, zone)
    await plan_each_query(session)
    calendar = CalendarRead(query.end_date, zone, DashboardSources(metrics=("sleep_seconds",)))
    plugin_window = plugin_daily_window(window, calendar)
    selection = await selection.prefetch(("daily", plugin_window))
    plugin_reads = await selection.snapshot.plugins.daily_observations(plugin_window)
    collected = await collect_days(
        session,
        window,
        policy,
        selection,
        calendar=calendar,
        trace=DailyTrace(plugin_reads=plugin_reads),
    )
    today = datetime.now(zone).date()
    days = [
        _sleep_group(collected, query.end_date - timedelta(days=offset), today)
        for offset in range(query.days)
    ]
    return SleepGroups(days, window, zone, selection.snapshot.plugins.unavailable_readers("daily"))


def _sleep_row(
    item: SleepItem, items: Sequence[SleepItem], main: SleepItem | None, zone: ZoneInfo
) -> SleepSessionRow:
    reason = unchoosable_reason(item, items)
    return {
        "key": item.key,
        "start": instant(item.start),
        "end": instant(item.end),
        "start_local": item.start.astimezone(zone).isoformat(timespec="seconds"),
        "end_local": item.end.astimezone(zone).isoformat(timespec="seconds"),
        "asleep_seconds": item.asleep,
        "elapsed_seconds": elapsed(item),
        "role": "main" if item is main else "additional",
        "overlaps_main": main is not None
        and item is not main
        and item.start < main.end
        and main.start < item.end,
        "choosable": reason is None,
        "unchoosable_reason": reason,
        "assumptions": list(item.assumptions),
        "method_version": item.method,
    }


def group_roles(group: SleepGroup, zone: ZoneInfo, events: Sequence[StoredChoice]) -> Roles:
    return assign_roles(group.items, _latest_choice(events, group, zone))


def _sleep_day(group: SleepGroup, zone: ZoneInfo, events: Sequence[StoredChoice]) -> SleepDay:
    roles = group_roles(group, zone, events)
    main = roles.main
    items = sorted(group.items, key=lambda item: (item is not main, item.start, item.end, item.key))
    return {
        "date": group.day.isoformat(),
        "partial": group.partial,
        "total_seconds": group.total_seconds,
        "source": group.source,
        "sessions_state": group.state,
        "main_by": roles.main_by,
        "choice_stale": roles.choice_stale,
        "sessions": [_sleep_row(item, group.items, main, zone) for item in items],
        "other_sources": group.other_sources,
    }


async def sleep_view(
    session: AsyncSession,
    *,
    query: DashboardQuery,
    settings: Settings | None = None,
    policy: Policy | None = None,
    archives: Archives | None = None,
) -> SleepView:
    groups = await read_sleep_groups(
        session, query=query, settings=settings, policy=policy, archives=archives
    )
    events = await choice_events(session, groups.window.start, groups.window.stop)
    result: SleepView = {
        "timezone": query.timezone,
        "start_date": groups.window.first,
        "end_date": query.end_date,
        "main_sleep_rule": MAIN_SLEEP_RULE,
        "main_sleep_min_seconds": MAIN_SLEEP_MIN_SECONDS,
        "days": [_sleep_day(group, groups.zone, events) for group in groups.days],
    }
    if groups.unavailable_readers:
        result["unavailable_readers"] = groups.unavailable_readers
    return result


async def choose_main_sleep(
    session: AsyncSession,
    *,
    query: SleepChoiceQuery,
    settings: Settings | None = None,
    policy: Policy | None = None,
    archives: Archives | None = None,
) -> SleepChoiceResult:
    await hold_choice_writer(session)
    groups = await read_sleep_groups(
        session,
        query=DashboardQuery(query.day, 1, query.timezone),
        settings=settings,
        policy=policy,
        archives=archives,
    )
    [group] = groups.days
    key = query.key
    if group.state != "listed" or not any(item.key == key for item in group.items):
        raise SleepSessionNotFound("Bu uyku oturumu bulunamadı.")
    item = next(item for item in group.items if item.key == key)
    if (reason := unchoosable_reason(item, group.items)) is not None:
        raise SleepSessionNotChoosable(reason)
    events = await choice_events(session, groups.window.start, groups.window.stop)
    roles = group_roles(group, groups.zone, events)
    unchanged = (
        roles.main_by == "user" and roles.main is not None and roles.main.key == key
        if query.choice == "main"
        else roles.main_by != "user" and not roles.choice_stale
    )
    if not unchanged:
        await record_choice(
            session,
            choice=SleepChoice(
                item.provider, item.source, item.method, item.start, item.end, query.choice
            ),
        )
        events = await choice_events(session, groups.window.start, groups.window.stop)
    return {"changed": not unchanged, "day": _sleep_day(group, groups.zone, events)}
