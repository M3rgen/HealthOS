"""Replay prepared daily windows from the inputs their builds paid for.

``plan_window`` reads the prepared cache and its private scoped accounting: which native
inputs each (date, archive.metric) occurrence paid for, which scopes were refused. The
paid raw documents are then transferred and decoded once (``load_paid``). ``replay_window``
runs the actual producers over that memo: the dashboard package's native adapters and
policy through the context's replay callback, then the scientific producer, into one
request-local builder whose sealed decisions are split per day.

Nothing here is serialized or cached. A plan belongs to one request and one snapshot.
"""

from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from json import dumps
from types import MappingProxyType
from typing import Any, NoReturn
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import (
    CTE,
    BigInteger,
    Boolean,
    DateTime,
    Integer,
    Select,
    String,
    Text,
    Uuid,
    and_,
    case,
    cast,
    column,
    func,
    literal,
    null,
    or_,
    select,
    type_coerce,
    values,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.daily_operands import exact_json_loads
from app.core.records import RecordType
from app.core.timeutil import as_utc
from app.db.contracts import SessionFactory
from app.db.dialect import database
from app.models.eligibility import raw_counted
from app.models.health import SleepSession, Steps
from app.models.sleep_choices import CHOICE_TABLE, SleepMainChoiceEvent
from app.models.state import RawHealthData
from app.parsers.common import payload_for
from app.services import readers as boundary
from app.services.readers import (
    DailyInputBudget,
    DailyInputLimit,
    SummaryCapture,
    daily_input_row,
    interval_window,
    raw_interval_window,
)

from . import interpretation_inputs as input_limits
from .canonical_daily import count_google_input, outward_groups, replay_scientific
from .canonical_types import (
    LiveDirect,
    ReplayedSleep,
    ReplayRequest,
    SelectedBuildContext,
    StagedChoice,
)
from .derived import (
    BUILD_FAILED,
    MAX_RANGE_DAYS,
    DailyCacheRead,
    build_range,
    daily_cache_read,
)
from .google_summary_values import SUMMARY_FIELDS, civil_summary_candidates, paid_summary_day
from .interpretation_inputs import MAX_INPUT_BYTES, MAX_INPUT_RECORDS, BudgetError

RAW = RawHealthData.__tablename__
_LOAD_BATCH = 256

type Identity = tuple[str, str]
type Occurrence = tuple[date, str]
type WakeRanges = tuple[tuple[datetime, datetime], ...]
# A raw row -> its civil summary day and whether it is a candidate (``paid_civil``).
type PaidCivil = Callable[[Any], tuple[Any, Any]]


@dataclass(frozen=True, slots=True)
class DecodedInput:
    """One paid raw document, decoded once with its wire types retained."""

    identity: Identity
    native: UUID
    kind: str
    version: str
    document: dict
    quarantined: bool
    # The exact stored Text, kept only for the verifying comparison in the database.
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PrefetchedRows:
    """The rows one replay read received as an arm of the item statement, in that read's
    own order: a cursor stand-in its reader iterates and closes as its own."""

    rows: tuple

    def __iter__(self):
        return iter(self.rows)

    async def __aiter__(self):
        for row in self.rows:
            yield row

    def all(self) -> list:
        return list(self.rows)

    async def close(self) -> None:
        return None


def statement_form(statement: Any, dialect: Any) -> tuple[str, str]:
    """A statement's compiled text and bound values: two reads are the same read only
    when both are equal."""
    compiled = statement.compile(dialect=dialect)
    return str(compiled), repr(sorted(compiled.params.items()))


def canonical_identifier(table: str, identifier: object) -> str:
    """Hyphenated UUID text for UUID keys (always for the raw table), decimal text for
    integer keys. One spelling per table, so a text and a native ID charge once."""
    if isinstance(identifier, UUID):
        return str(identifier)
    if isinstance(identifier, int) and not isinstance(identifier, bool):
        return str(identifier)
    text = str(identifier)
    if table == RAW or not text.lstrip("-").isdigit():
        return str(UUID(text))
    return str(int(text))


@dataclass
class WindowPlan:
    dates: tuple[date, ...]
    timezone: str
    revisions: Mapping[date, int]
    ledger: DailyInputBudget
    paid: Mapping[Occurrence, frozenset[Identity]]
    skipped: Mapping[Occurrence, str]
    sizes: Mapping[Identity, int] = field(default_factory=dict)
    choices: Mapping[date, StagedChoice] = field(default_factory=dict)
    documents: dict[Identity, DecodedInput] = field(default_factory=dict)
    # Staged exceptional wake ranges of selected sleep (midnight-rollback dates only).
    wake_ranges: Mapping[date, WakeRanges] = field(default_factory=dict)
    # The newest choice event waking in the window when the choices were staged.
    choice_mark: int | None = None
    # Occurrences this window's own admission refused (the cache paid for them).
    window_refused: frozenset[Occurrence] = frozenset()
    # The daily metrics the window was planned for (``None``: all five).
    metrics: frozenset[str] | None = None
    # Whether the replay builds sleep timelines (a sleep action); a baseline folds the
    # sleep estimate and its flags only.
    timeline: bool = True
    # Every (date, archive.metric) the request asked for, frozen from the configured
    # archive matrix before any cached membership was read.
    requested: frozenset[Occurrence] = frozenset()
    # Requested occurrences the cache claims no input for: each is checked against its own
    # current candidates, never taken from the card that claims the emptiness.
    checked_empty: frozenset[Occurrence] = frozenset()
    # Occurrences whose current candidates were compared in this attempt (paid and
    # checked-empty alike), recorded by each check only after it completed.
    completed: set[Occurrence] = field(default_factory=set)
    # Direct archives' normalized candidate existence by date, as arms of the descriptor
    # statement (Garmin and the sample data): their checked empties need no extra read.
    presence: Any = field(default=None, repr=False)
    # A narrowed plan's unrelated version facts: the cached accounting (identity, byte
    # cost, scopes) of every input and refusal outside its metrics, ordered by date; no
    # body, vote or spend. ``None``: nothing unrelated (or an unnarrowed plan).
    unrelated: str | None = None
    # Each paid raw input's independently described kind, version and eligibility, from
    # the descriptor statement: the transfer returns a body only where all three (and the
    # byte cost) still hold.
    facts: dict = field(default_factory=dict, repr=False)
    # Each sealed book's independent record, kept at seal time by the replay itself:
    # the ordinary book under its date, a staged exceptional book under (date, "staged").
    seals: dict = field(default_factory=dict, repr=False)
    # A daily transfer's reads, received as arms of its one item statement: by read name,
    # the compiled form of the statement each answers and its rows (``prefetched``).
    prefetch: dict[str, tuple[tuple[str, str], tuple]] = field(default_factory=dict, repr=False)
    # Set with ``prefetch``: the dialect the forms were compiled for. A plan carrying it
    # executes no replay read of its own: a read it did not receive refuses.
    prefetch_dialect: Any = field(default=None, repr=False)
    _days: dict[tuple[str, Identity], tuple[date, ...]] = field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        days: dict[tuple[str, Identity], list[date]] = defaultdict(list)
        for (day, scope), members in sorted(self.paid.items()):
            for identity in members:
                days[scope, identity].append(day)
        self._days = {key: tuple(value) for key, value in days.items()}

    # boundary.PaidReplay
    def raw_ids(self, scope: str) -> tuple[UUID, ...]:
        return tuple(
            sorted(
                {
                    UUID(identifier)
                    for (name, (table, identifier)) in self._days
                    if name == scope and table == RAW
                }
            )
        )

    def authorizes(self, day: date, scope: str, identifier: object) -> bool:
        return (RAW, canonical_identifier(RAW, identifier)) in self.paid.get((day, scope), ())

    def occurrences(self, scope: str, identifier: object) -> tuple[date, ...]:
        return self._days.get((scope, (RAW, canonical_identifier(RAW, identifier))), ())

    def admitted(self, day: date, scope: str) -> bool:
        return (day, scope) in self.paid

    def paid_archives(self) -> frozenset[str]:
        return frozenset(scope.partition(".")[0] for scope, _ in self._days)

    def document(self, identifier: UUID) -> dict:
        found = self.documents.get((RAW, canonical_identifier(RAW, identifier)))
        if found is None:
            # A paid input the load did not deliver: the window changed under the plan.
            raise BudgetError("inputs_changed_retry")
        return found.document

    # interpretation_inputs.PaidDocuments
    def paid_raw_ids(self) -> tuple[UUID, ...]:
        """Every paid raw input of the window, whatever its scope: the explicit IDs of
        both signature reads (an explicit empty set included)."""
        return tuple(
            sorted({UUID(identifier) for (_, (table, identifier)) in self._days if table == RAW})
        )

    async def verify_documents(self, session: AsyncSession) -> None:
        await _verify_documents(session, self)

    def ids(self, scope: str, table: str) -> tuple[UUID | int, ...]:
        """Native keys of one table paid for a scope on any window date, for SQL binds."""
        return tuple(
            sorted(
                {
                    _native(identifier)
                    for (name, (owner, identifier)) in self._days
                    if name == scope and owner == table
                },
                key=lambda key: (isinstance(key, UUID), str(key) if isinstance(key, UUID) else key),
            )
        )

    def require(self, day: date, scope: str, table: str, identifier: object) -> None:
        """A row read for a date must be paid for that very date and scope."""
        if (table, canonical_identifier(table, identifier)) not in self.paid.get((day, scope), ()):
            raise BudgetError("inputs_changed_retry")

    def refuse(self) -> NoReturn:
        raise BudgetError("inputs_changed_retry")

    def candidate_runs(self, archive: str) -> tuple[tuple[tuple[date, ...], tuple[str, ...]], ...]:
        """Each maximal run of consecutive window dates on which direct metrics of an
        archive were paid, with those metrics. A scope refused on some date is checked on
        the runs of dates it paid for; its current candidates there must equal the
        payment: nothing added, removed or resized."""
        checked = self._direct_empties(archive)
        scopes = sorted(
            {scope for _, scope in (*self.paid, *checked) if scope.partition(".")[0] == archive}
        )
        runs: dict[tuple[date, ...], list[str]] = defaultdict(list)
        for scope in scopes:
            run: list[date] = []
            for day in (*self.dates, None):
                if day is not None and ((day, scope) in self.paid or (day, scope) in checked):
                    run.append(day)
                elif run:
                    runs[tuple(run)].append(scope.partition(".")[2])
                    run = []
        return tuple(sorted((run, tuple(metrics)) for run, metrics in runs.items()))

    def _paid_union(
        self, archive: str, metrics: Collection[str], dates: Collection[date]
    ) -> dict[Identity, int]:
        names = {f"{archive}.{metric}" for metric in metrics}
        return {
            identity: self.sizes[identity]
            for (day, scope), members in self.paid.items()
            if scope in names and day in dates
            for identity in inputs_of(members)
        }

    def candidate_room(
        self, archive: str, metrics: Collection[str], dates: Collection[date]
    ) -> tuple[int, int]:
        """Exactly the paid rows and bytes: a recorder that overflows found more."""
        union = self._paid_union(archive, metrics, dates)
        return len(union), sum(union.values())

    def compare_candidates(
        self,
        archive: str,
        metrics: Collection[str],
        found: tuple[tuple[str, str, int, tuple[str, ...]], ...] | None,
        dates: Collection[date],
    ) -> None:
        """Refuse unless the current candidates of a run of dates are the paid ones, per
        scope."""
        if found is None:
            raise BudgetError("inputs_changed_retry")
        current: dict[str, dict[Identity, int]] = defaultdict(dict)
        for table, identifier, size, names in found:
            for name in names:
                current[name][table, canonical_identifier(table, identifier)] = size
        for metric in metrics:
            scope = f"{archive}.{metric}"
            if current.get(scope, {}) != self._paid_union(archive, (metric,), dates):
                raise BudgetError("inputs_changed_retry")
            for day in dates:
                occurrence = day, scope
                if occurrence in self.paid or occurrence in self.checked_empty:
                    self.completed.add(occurrence)

    def _direct_empties(self, archive: str) -> frozenset[Occurrence]:
        """A direct archive's checked-empty occurrences its own preflight proves (Garmin's
        and the sample data's are proven by presence arms of the descriptor statement)."""
        if archive == "google" or (self.presence is not None and archive in FOLDED):
            return frozenset()
        return frozenset(o for o in self.checked_empty if o[1].partition(".")[0] == archive)

    def prefetched(self, name: str, statement: Any) -> "PrefetchedRows | None":
        found = self.prefetch.get(name)
        if self.prefetch_dialect is None:
            return None
        if found is None or statement_form(statement, self.prefetch_dialect) != found[0]:
            # Everything a transfer replays was read in its item statement, as the
            # very statement the reader builds now; anything else is a changed window.
            raise BudgetError("inputs_changed_retry")
        return PrefetchedRows(found[1])

    def discovery_archives(self) -> frozenset[str]:
        """Archives whose current candidates must be compared: every paid archive and every
        direct archive with a checked-empty occurrence its preflight proves (delivery stays
        restricted to ``paid_archives``)."""
        # An explicit empty payment is compared too: its emptiness is proven, not paid.
        names = {scope.partition(".")[0] for _, scope in self.paid}
        names.update(
            scope.partition(".")[0]
            for _, scope in self.checked_empty
            if self._direct_empties(scope.partition(".")[0])
        )
        return frozenset(names)


def inputs_of(members: Collection[Identity]) -> tuple[Identity, ...]:
    """Archive inputs of a payment; a staged choice event is checked with its winner."""
    return tuple(identity for identity in members if identity[0] != CHOICE_TABLE)


def _native(identifier: str) -> UUID | int:
    return int(identifier) if identifier.lstrip("-").isdigit() else UUID(identifier)


@dataclass(frozen=True)
class ReplayedWindow:
    """Sealed per-day decisions and the explicit state of every planned occurrence."""

    books: Mapping[date, boundary.AdmissionBook]
    completed: frozenset[Occurrence]
    refused: Mapping[Occurrence, str]
    selection: object = field(repr=False)
    sleep: Mapping[date, ReplayedSleep] = field(default_factory=dict)
    # A staged midnight-rollback date's selected sleep, sealed from its exceptional ranges
    # (its standard read stays in ``books``, as in the native build).
    exceptional: Mapping[date, boundary.AdmissionBook] = field(default_factory=dict)
    # Each day's Google streams as the replayed producer spells them in the cached card
    # (``canonical_daily.outward_groups``): the card's streams are claims against these.
    outward: Mapping[date, Mapping[tuple[str, str, str], dict]] = field(default_factory=dict)
    # Each day's selected cells, direct streams and selected sleep as the replay publishes
    # them into a card (``ReplayedSelection.outward``): the card's own are claims.
    selected_outward: Mapping[date, Mapping[str, Any]] = field(default_factory=dict)
    # The Apple sleep groups the replay read from its one paid fragment transfer.
    apple_sleep: tuple = ()


def _room() -> tuple[int, int]:
    """A request window's ceiling: never above the interpretation input ceiling."""
    return (
        min(MAX_INPUT_RECORDS, input_limits.MAX_INPUT_RECORDS),
        min(MAX_INPUT_BYTES, input_limits.MAX_INPUT_BYTES),
    )


def check_window_dates(dates: tuple[date, ...]) -> None:
    """Entry bound of every window helper, before any SQL: 1 to 366 consecutive dates in
    order (the derived cache's own range), without materializing anything larger."""
    if not 1 <= len(dates) <= MAX_RANGE_DAYS:
        raise BudgetError("invalid_query")
    first = dates[0].toordinal()
    if any(day.toordinal() != first + offset for offset, day in enumerate(dates)):
        raise BudgetError("invalid_query")


async def prepare_window(
    sessions: SessionFactory,
    dates: tuple[date, ...],
    timezone: str,
    *,
    context: SelectedBuildContext,
) -> int:
    """Outside any read snapshot: build missing days and missing scoped accounting once.

    A failed revision is not rebuilt here; the read reports it."""
    check_window_dates(dates)
    return await build_range(
        sessions, dates[0], dates[-1], timezone, context=context, account_inputs=True
    )


@dataclass
class _Window:
    members: dict[Occurrence, set[Identity]] = field(default_factory=lambda: defaultdict(set))
    sizes: dict[Identity, int] = field(default_factory=dict)
    refused: dict[Occurrence, str] = field(default_factory=dict)
    # The scope order of a window whose collection is complete (``_transfer_plans``).
    order: tuple[str, ...] | None = None
    scopes: set[str] = field(default_factory=set)
    revisions: dict[date, int] = field(default_factory=dict)
    wake_ranges: dict[date, WakeRanges] = field(default_factory=dict)
    choice_mark: int | None = None
    # Raw documents the exceptional staging transferred and decoded in this snapshot.
    documents: dict[Identity, DecodedInput] = field(default_factory=dict)
    # Each staged day's latest choice read (``None``: none for its winner).
    choice_reads: dict = field(default_factory=dict)


_SLEEP = "sleep_seconds"


def _wanted(name: str, metrics: Collection[str] | None, sleep: bool | None = None) -> bool:
    metric = name.partition(".")[2]
    if sleep is not None and (metric == _SLEEP) != sleep:
        return False
    return "." in name and (metrics is None or metric in metrics)


def _collect_item(
    item: dict, metrics: Collection[str] | None, window: _Window, *, sleep: bool | None = None
) -> None:
    """Record a cached day's revision, refusals and paid members. ``sleep`` restricts
    the scopes to (True) or excludes (False) the sleep metric."""
    if item["state"] == "error":
        raise BudgetError(BUILD_FAILED)
    if item["state"] != "current" or "input_members" not in item:
        # Missing, dirty or unaccounted: preparation runs before the snapshot, never here.
        raise BudgetError("inputs_changed_retry")
    if not card_consistent(item):
        raise BudgetError("inputs_changed_retry")
    day = date.fromisoformat(item["date"])
    window.revisions[day] = item["revision"]
    for name, reason in card_skipped(item):
        if reason == "input_budget_exceeded" and _wanted(name, metrics, sleep):
            window.refused[day, name] = reason
            window.scopes.add(name)
    for table, identifier, size, names in item["input_members"]:
        identity = table, canonical_identifier(table, identifier)
        # A repeated input with a different size is a stale stored fact, not a budget.
        if window.sizes.setdefault(identity, size) != size:
            raise BudgetError("inputs_changed_retry")
        for name in names:
            if _wanted(name, metrics, sleep) and (day, name) not in window.refused:
                window.members[day, name].add(identity)
                window.scopes.add(name)


def card_consistent(item: dict) -> bool:
    """Whether a current cached day's own accounting can stand as a claim: a well-formed
    skipped list, and no budget refusal declared for a scope the card still accounts a
    paid member of (the card is no authority over its own exclusion)."""
    try:
        skipped = card_skipped(item)
    except BudgetError:
        return False
    members = item.get("input_members")
    if not isinstance(members, list | tuple) or not all(map(_member_form, members)):
        return False
    identities = [(entry[0], canonical_identifier(entry[0], entry[1])) for entry in members]
    if len(set(identities)) != len(identities):
        # An input is accounted once per day: a repeated member is no build's.
        return False
    refused = {name for name, reason in skipped if reason == "input_budget_exceeded"}
    return all(refused.isdisjoint(entry[3]) for entry in members)


def _member_form(entry: object) -> bool:
    """One stored accounting entry: (table, a key of that table, non-negative integer
    charge, scopes)."""
    if not (
        isinstance(entry, list | tuple)
        and len(entry) == 4
        and type(entry[0]) is str
        and type(entry[1]) in (str, int)
        and type(entry[2]) is int
        and entry[2] >= 0
        and isinstance(entry[3], list | tuple)
        and all(type(name) is str for name in entry[3])
    ):
        return False
    try:
        canonical_identifier(entry[0], entry[1])
        if entry[0] == RAW:
            # The raw table's keys are UUIDs, spelled as text (an integer of 32 digits
            # would parse as one, and is no stored spelling).
            if type(entry[1]) is not str:
                return False
            UUID(entry[1])
    except ValueError:
        return False
    return True


def card_skipped(item: dict) -> list[tuple[str, str]]:
    """A cached day's skipped scopes as (scope, reason) pairs of strings; a missing or
    malformed list is a stale stored card (a typed refusal, never an exception)."""
    result = item.get("result")
    scope = result.get("scope") if isinstance(result, dict) else None
    skipped = scope.get("skipped") if isinstance(scope, dict) else None
    if not isinstance(skipped, list) or not all(
        isinstance(entry, list | tuple)
        and len(entry) == 2
        and all(type(part) is str for part in entry)
        for entry in skipped
    ):
        raise BudgetError("inputs_changed_retry")
    return [(name, reason) for name, reason in skipped]


async def plan_window(
    session: AsyncSession,
    dates: tuple[date, ...],
    timezone: str,
    *,
    context: SelectedBuildContext,
    metrics: Collection[str] | None = None,
    sleep_choices: bool = False,
) -> WindowPlan:
    """Check every date's revision and accounting, then admit each (date, scope) once.

    Scopes are admitted from the smallest distinct union first, then by name; within a
    scope the newest date first, each date atomically. A refused occurrence keeps its
    budget reason and authorizes nothing; an empty successful scope is an explicit empty.
    For selected sleep (``sleep_choices``) exceptional wake ranges are staged first and
    each day's latest winning choice is charged with its winning scope before admission.
    """
    scope = PlanScope(metrics, sleep_choices)
    return await _plan_window(session, dates, timezone, context, scope)


@dataclass(frozen=True)
class PlanScope:
    """What a window plan reads: the daily metrics (``None``: all five) and, for selected
    sleep, the staged exceptional ranges and choices. ``card``: the request's card, which
    then keeps each cached day (a staged date's projection in its place) with the
    window's own refusals added to its skipped scopes, and the staged choices; nothing of
    the plan is attached to it."""

    metrics: Collection[str] | None = None
    sleep_choices: bool = False
    card: dict | None = field(default=None, compare=False)
    timeline: bool = True


async def plan_card(
    session: AsyncSession,
    dates: tuple[date, ...],
    timezone: str,
    *,
    context: SelectedBuildContext,
    scope: PlanScope,
) -> tuple[WindowPlan, dict]:
    """``plan_window`` that also returns the request's card of the cached days."""
    card: dict = {}
    plan = await _plan_window(session, dates, timezone, context, replace(scope, card=card))
    return plan, card


async def _plan_window(
    session: AsyncSession,
    dates: tuple[date, ...],
    timezone: str,
    context: SelectedBuildContext,
    scope: PlanScope,
) -> WindowPlan:
    metrics, sleep_choices, card = scope.metrics, scope.sleep_choices, scope.card
    check_window_dates(dates)
    cache = await daily_cache_read(session, dates[0], dates[-1], timezone, context=context)
    if cache.dates != dates:
        raise BudgetError("invalid_query")
    window = _Window()
    staged: list[dict] = []
    unrelated: list = []
    items = cache.items(session, account_inputs=True)
    try:
        async for item in items:
            if sleep_choices or card is not None:
                staged.append(item)
            if not sleep_choices:
                _collect_item(item, metrics, window)
            if metrics is not None:
                unrelated.extend(_unrelated(item, metrics))
    finally:
        await items.aclose()
    choices = (
        await _stage_sleep(session, context, timezone, staged, metrics, window)
        if sleep_choices
        else {}
    )
    plan = _admit(dates, timezone, window, choices, documents=window.documents, metrics=metrics)
    _request(plan, requested_occurrences(context, dates, metrics, window), context)
    plan.timeline = scope.timeline
    plan.unrelated = dumps(unrelated, default=str) if unrelated else None
    if card is not None:
        card.update(cache.card())
        for item in staged:
            item.pop("input_members", None)
            mark_refused(item, plan)
        card["days"] = staged
        if sleep_choices:
            card["sleep_choices"] = window.choice_reads
    return plan


def _unrelated(item: dict, metrics: Collection[str]) -> list:
    """A cached day's accounting outside the requested metrics, in stored order, each
    entry bound to the day's revision (the row the read already holds): a correction of
    an unrelated input in place, the same size included, rebuilds the day and moves it."""
    if item.get("state") != "current" or "input_members" not in item:
        return []
    if not card_consistent(item):
        raise BudgetError("inputs_changed_retry")
    day, revision = item["date"], item["revision"]
    found: list = [
        [day, revision, table, canonical_identifier(table, identifier), size, sorted(names)]
        for table, identifier, size, names in item["input_members"]
        if not any(name.partition(".")[2] in metrics for name in names)
    ]
    found.extend(
        [day, revision, name, reason]
        for name, reason in card_skipped(item)
        if "." in name and name.partition(".")[2] not in metrics
    )
    return found


FOLDED = frozenset({"garmin", "demo"})
_MANUAL = "manual"


def requested_occurrences(
    context: SelectedBuildContext | None,
    dates: Collection[date],
    metrics: Collection[str] | None,
    window: _Window,
) -> frozenset[Occurrence]:
    """Every (date, archive.metric) a request asks for, from the configured archive
    matrix alone (the context's daily archives; Google only without context), before
    any cached membership: the requested daily metrics on every collected date. A cached
    scope outside that matrix (other than the separate manual profile) contradicts it."""
    archives = context.daily_archives if context is not None else ("google",)
    wanted = tuple(_GOOGLE_KINDS) if metrics is None else tuple(sorted(metrics))
    collected = [day for day in dates if not window.revisions or day in window.revisions]
    requested = frozenset(
        (day, f"{archive}.{metric}")
        for day in collected
        for archive in archives
        for metric in wanted
    )
    names = {f"{archive}.{metric}" for archive in archives for metric in wanted}
    for found in (*window.scopes, *(scope for _, scope in window.refused)):
        if found not in names and found.partition(".")[0] != _MANUAL:
            raise BudgetError("inputs_changed_retry")
    return requested


def _request(
    plan: WindowPlan, requested: frozenset[Occurrence], context: SelectedBuildContext | None
) -> None:
    """Freeze the request's occurrences on its plan: each is paid, refused or checked
    empty, exactly once; a cached manual payment stays outside the daily matrix."""
    daily = {o for o in (*plan.paid, *plan.skipped) if o[1].partition(".")[0] != _MANUAL}
    if not daily <= requested:
        raise BudgetError("inputs_changed_retry")
    plan.requested = requested
    plan.checked_empty = frozenset(requested - set(plan.paid) - set(plan.skipped))
    plan.presence = context.presence if context is not None else None


def mark_refused(item: dict, plan: WindowPlan) -> None:
    """A scope the window refused is skipped on that day, like one the build refused."""
    day = date.fromisoformat(item["date"])
    for occurrence in sorted(plan.window_refused):
        if occurrence[0] == day:
            scope = item["result"].setdefault("scope", {})
            scope.setdefault("skipped", []).append((occurrence[1], "input_budget_exceeded"))


def _scope_order(window: _Window) -> tuple[str, ...]:
    """The window's scopes, the smallest distinct union of paid bytes first, then by name:
    one pass over the window's memberships."""
    found: dict[str, set[Identity]] = defaultdict(set)
    for (_, name), items in window.members.items():
        found[name].update(items)

    def union(scope: str) -> int:
        return sum(window.sizes[identity] for identity in found.get(scope, ()))

    return tuple(sorted(window.scopes, key=lambda name: (union(name), name)))


def _admit(
    dates: tuple[date, ...],
    timezone: str,
    window: _Window,
    choices: Mapping[date, StagedChoice],
    *,
    documents: Mapping[Identity, DecodedInput] | None = None,
    metrics: Collection[str] | None = None,
) -> WindowPlan:
    """Admit each (date, scope) once into a fresh request ledger (see ``plan_window``).

    ``documents``: decoded by the exceptional staging in this snapshot; the plan keeps
    only the paid ones (a refused group drops its staged documents)."""
    ledger = DailyInputBudget(*_room())
    paid: dict[Occurrence, frozenset[Identity]] = {}
    refused = {key: reason for key, reason in window.refused.items() if key[0] in dates}
    window_refused: set[Occurrence] = set()

    for scope in window.order if window.order is not None else _scope_order(window):
        for day in sorted(dates, reverse=True):
            if (day, scope) in refused or (window.revisions and day not in window.revisions):
                # A refused occurrence, or a day this plan did not collect (a compact
                # read's failed or changed day): no payment, not even an empty one.
                continue
            members = window.members.get((day, scope), set())
            trial = DailyInputBudget(ledger.max_rows, ledger.max_bytes, ledger)
            try:
                for identity in sorted(members):
                    trial.add(*identity, window.sizes[identity], scope=scope)
            except DailyInputLimit as exc:
                if "inconsistent_input_size" in str(exc):
                    raise BudgetError("inputs_changed_retry") from None
                refused[day, scope] = "input_budget_exceeded"
                window_refused.add((day, scope))
            else:
                trial.commit()
                paid[day, scope] = frozenset(members)
    kept = {identity for found in paid.values() for identity in found}
    return WindowPlan(
        dates,
        timezone,
        MappingProxyType(window.revisions),
        ledger,
        MappingProxyType(dict(sorted(paid.items()))),
        MappingProxyType(dict(sorted(refused.items()))),
        MappingProxyType({i: window.sizes[i] for found in paid.values() for i in found}),
        # A refused group drops its staged choice with it.
        MappingProxyType(
            {day: choice for day, choice in choices.items() if (day, choice.scope) in paid}
        ),
        documents={
            identity: found for identity, found in (documents or {}).items() if identity in kept
        },
        wake_ranges=MappingProxyType(window.wake_ranges),
        choice_mark=window.choice_mark,
        window_refused=frozenset(window_refused),
        metrics=frozenset(metrics) if metrics is not None else None,
    )


async def _stage_sleep(
    session: AsyncSession,
    context: SelectedBuildContext,
    timezone: str,
    items: list[dict],
    metrics: Collection[str] | None,
    window: _Window,
) -> dict[date, StagedChoice]:
    """Selected sleep only, after the cache cursor closed and before any admission.

    Exceptional wake ranges are staged by the context in one batch (descriptors over the
    exact ranges, each date admitted in its own request-only child, no writes and no
    credit from a persistent build); the staged documents are decoded once into the
    window's memo. The staged day replaces only its own sleep occurrences.
    The latest choice events are then read once (under the context's savepoint); each
    day's winning event is charged as one more input of its winning sleep scope, so the
    group is admitted or refused whole. Losing events cost nothing."""
    if not items:
        return {}
    exceptional: dict[date, dict] = {}
    if context.stage_sleep is not None:
        staging = _Staging(timezone, _room(), window.documents)
        exceptional = await context.stage_sleep(session, items, timezone, staging)
    for index, item in enumerate(items):
        staged = exceptional.get(date.fromisoformat(item["date"]))
        if staged is None:
            _collect_item(item, metrics, window)
            continue
        # The staged day replaces only its own sleep occurrences; its other metrics keep
        # the cached payment.
        _collect_item(item, metrics, window, sleep=False)
        _collect_item(staged, metrics, window, sleep=True)
        window.wake_ranges[date.fromisoformat(item["date"])] = tuple(staged["sleep_wake_ranges"])
        items[index] = staged
    if context.sleep_choices is None:
        return {}
    found = await context.sleep_choices(session, {"timezone": timezone, "days": items})
    window.choice_reads = found
    window.choice_mark = await _choice_mark(session, items, ZoneInfo(timezone), window)
    staged = {}
    for item in items:
        day = date.fromisoformat(item["date"])
        if (choice := found.get(day)) is None:
            continue
        provider = item["result"]["selected"]["sleep_seconds"]["selected"]["provider"]
        scope = f"{provider.lower()}.sleep_seconds"
        if not _wanted(scope, metrics) or (day, scope) in window.refused:
            continue
        identity = CHOICE_TABLE, canonical_identifier(CHOICE_TABLE, choice.event_id)
        if window.sizes.setdefault(identity, choice.size) != choice.size:
            raise BudgetError("inputs_changed_retry")
        window.members[day, scope].add(identity)
        window.scopes.add(scope)
        staged[day] = StagedChoice(scope, provider, choice)
    return staged


def _choice_range(
    dates: tuple[date, ...], zone: ZoneInfo, wake_ranges: Mapping[date, WakeRanges]
) -> tuple[datetime, datetime]:
    start, _ = _civil_bounds(dates[0], zone)
    _, stop = _civil_bounds(dates[-1], zone)
    if dates[-1] in wake_ranges:
        stop = max(stop, wake_ranges[dates[-1]][-1][1])
    return start, stop


async def _newest_choice(
    session: AsyncSession, dates: tuple[date, ...], zone: ZoneInfo, ranges: Mapping
) -> int | None:
    """The newest choice event waking in the window (0 for none), read under a savepoint
    like the lookup itself; ``None`` when the read fails (choices are then unavailable)."""
    start, stop = _choice_range(dates, zone, ranges)
    event = SleepMainChoiceEvent
    try:
        async with session.begin_nested():
            return await session.scalar(
                select(func.coalesce(func.max(event.id), 0)).where(
                    event.end_time >= start, event.end_time < stop
                )
            )
    except SQLAlchemyError:
        return None


async def _choice_mark(
    session: AsyncSession, items: list[dict], zone: ZoneInfo, window: _Window
) -> int | None:
    dates = tuple(sorted(date.fromisoformat(item["date"]) for item in items))
    return await _newest_choice(session, dates, zone, window.wake_ranges)


async def check_descriptors(session: AsyncSession, plan: WindowPlan) -> None:
    """Compare the current Google candidates of every paid occurrence with its payment.

    Candidates are collected independently of the cache, by range, with the selected
    build's own predicates and byte costs: civil and UTC-start dates for summaries, the
    normalized-or-raw step union, current wakes for sleep. Ineligible candidates count.
    Any difference in membership or size, either way, is a changed window."""
    scopes = descriptor_scopes(plan)
    if not scopes:
        return
    current: dict[Occurrence, dict[Identity, int]] = defaultdict(dict)
    for statement in _descriptor_statements(session, plan, scopes):
        for row in (await session.execute(statement)).all():
            record_descriptor(plan, current, tuple(row))
    compare_descriptors(plan, scopes, current)


def descriptor_scopes(plan: WindowPlan) -> set[str]:
    """Google's paid and checked-empty scopes, and every folded direct checked empty."""
    scopes = {scope for _, scope in plan.paid if scope.startswith("google.")}
    for _, scope in plan.checked_empty:
        archive = scope.partition(".")[0]
        if archive == "google" or (plan.presence is not None and archive in FOLDED):
            scopes.add(scope)
    return scopes


def civil_relation(session: AsyncSession, plan: WindowPlan, kinds: tuple[str, ...]):
    first, following = plan.dates[0], plan.dates[-1] + timedelta(days=1)
    return civil_summary_candidates(session, first, following, kinds)


def paid_civil(session: AsyncSession, plan: WindowPlan, kinds: tuple[str, ...]) -> PaidCivil:
    """``civil_relation`` tested on one paid raw row (``paid_summary_day``): its civil day
    and whether it is a candidate, so a read of paid rows never joins the window's."""
    first, following = plan.dates[0], plan.dates[-1] + timedelta(days=1)
    return lambda raw: paid_summary_day(session, raw, first, following, kinds)


def record_descriptor(
    plan: WindowPlan, current: dict[Occurrence, dict[Identity, int]], row: tuple
) -> None:
    civil, started, scope, table, identifier, size, *facts = row
    if facts and table == RAW and facts[0] is not None:
        identity = table, canonical_identifier(table, identifier)
        described = (facts[0], facts[1], bool(facts[2]))
        if plan.facts.setdefault(identity, described) != described:
            raise BudgetError("inputs_changed_retry")
    found = {date.fromisoformat(civil)} if isinstance(civil, str) else set()
    if started is not None:
        found.add(as_utc(started).date())
    for day in found:
        if (day, scope) in plan.paid or (day, scope) in plan.checked_empty:
            current[day, scope][table, canonical_identifier(table, identifier)] = size


def compare_descriptors(
    plan: WindowPlan, scopes: set[str], current: Mapping[Occurrence, Mapping[Identity, int]]
) -> None:
    for occurrence, members in plan.paid.items():
        if occurrence[1] not in scopes:
            continue
        expected = {identity: plan.sizes[identity] for identity in inputs_of(members)}
        if current.get(occurrence, {}) != expected:
            raise BudgetError("inputs_changed_retry")
        plan.completed.add(occurrence)
    for occurrence in plan.checked_empty:
        if occurrence[1] not in scopes:
            continue
        # A claimed emptiness is proven by its own candidates, never by the card.
        if current.get(occurrence):
            raise BudgetError("inputs_changed_retry")
        plan.completed.add(occurrence)


def _descriptor_statements(
    session: AsyncSession, plan: WindowPlan, scopes: set[str], civil: Any = None, name: str = ""
):
    """Narrow facts only: (civil date, UTC start or null, scope, table, ID, byte cost), as
    one statement of typed arms: Google's summaries, steps and sleep, and the folded
    direct presence arms of checked empties. ``civil``: the window's civil summary
    relation when the caller already holds it."""
    arms = list(_descriptor_arms(session, plan, scopes, civil, name))
    if arms:
        yield arms[0].union_all(*arms[1:]) if len(arms) > 1 else arms[0]


def _descriptor_arms(
    session: AsyncSession, plan: WindowPlan, scopes: set[str], civil: Any, name: str = ""
):
    raw = RawHealthData
    table, identifier, size = daily_input_row(session, RAW, raw.id, raw.raw_json).selected_columns
    zone = ZoneInfo(plan.timezone)
    days = (
        values(
            column("day", String),
            column("start", DateTime(timezone=True)),
            column("stop", DateTime(timezone=True)),
            name=f"replay_days{name}",
        )
        .data([(day.isoformat(), *_civil_bounds(day, zone)) for day in plan.dates])
        .cte(f"replay_days{name}")
    )
    start, stop = cast_any(days.c.start), cast_any(days.c.stop)
    kinds = tuple(
        kind for kind, (metric, _) in SUMMARY_FIELDS.items() if f"google.{metric}" in scopes
    )
    if kinds:
        if civil is None:
            civil = civil_relation(session, plan, kinds)
        scope = case(
            {kind: f"google.{SUMMARY_FIELDS[kind][0]}" for kind in kinds}, value=raw.data_type
        )
        # Both the civil date and the UTC start date of a summary are occurrences.
        yield (
            select(
                civil.c.civil_day,
                raw.source_start_time,
                scope,
                table,
                identifier,
                size,
                *_described(raw, kinds),
            )
            .select_from(raw)
            .join(civil, raw.id == civil.c.id)
        )
    for kind, model, metric in (
        ("steps", Steps, "steps"),
        ("sleep", SleepSession, "sleep_seconds"),
    ):
        if f"google.{metric}" not in scopes:
            continue
        ranges = days if kind == "steps" else _wake_days(plan, zone, name)
        keys = (
            select(ranges.c.day, raw.google_data_point_id.label("key"))
            .join(ranges, and_(*raw_interval_window(kind, raw, *_bounds(ranges))))
            .where(raw.data_type == kind)
        )
        if kind == "steps":
            normalized = interval_window(kind, model.start_time, model.end_time, start, stop)
            keys = keys.union(
                select(days.c.day, model.google_data_point_id).join(days, and_(*normalized))
            )
        found = keys.subquery()
        yield (
            select(
                found.c.day,
                # No UTC start date: an interval's occurrence is its window date only.
                cast(null(), DateTime(timezone=True)),
                literal(f"google.{metric}"),
                table,
                identifier,
                size,
                *_described(raw, (kind,)),
            )
            .select_from(raw)
            .join(found, raw.google_data_point_id == found.c.key)
            .where(raw.data_type == kind)
        )
    folded = sorted(scope for scope in scopes if not scope.startswith("google."))
    if folded and plan.presence is not None:
        for found in plan.presence(days, folded).values():
            yield from found


def _described(raw: Any, kinds: tuple[str, ...]) -> tuple[Any, Any, Any]:
    """A raw input's independently described kind, version and eligibility."""
    eligible = case((raw_counted(raw, kinds), literal(True)), else_=literal(False))
    return raw.data_type, raw.payload_hash, eligible


def _bounds(days: CTE) -> tuple[Any, Any]:
    return cast_any(days.c.start), cast_any(days.c.stop)


def _wake_days(plan: WindowPlan, zone: ZoneInfo, name: str = "") -> CTE:
    """Each date's effective wake ranges: the staged exceptional ranges of a
    midnight-rollback date, otherwise its civil bounds."""
    return (
        values(
            column("day", String),
            column("start", DateTime(timezone=True)),
            column("stop", DateTime(timezone=True)),
            name=f"replay_wakes{name}",
        )
        .data(
            [
                (day.isoformat(), left, right)
                for day in plan.dates
                for left, right in plan.wake_ranges.get(day, (_civil_bounds(day, zone),))
            ]
        )
        .cte(f"replay_wakes{name}")
    )


def cast_any(value: object) -> Any:
    """SQL bounds for predicates written for instants; they only compare."""
    return value


def _civil_bounds(day: date, zone: ZoneInfo):
    return (
        datetime.combine(day, time.min, zone).astimezone(UTC),
        datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC),
    )


async def load_paid(session: AsyncSession, plan: WindowPlan) -> None:
    """Transfer and decode each distinct paid raw document exactly once.

    The paid identities and byte costs are joined in SQL before any text is projected:
    a row whose current cost differs from its payment returns no body and refuses.
    The current candidates are compared with the payments first (``check_descriptors``)."""
    check_window_dates(plan.dates)
    await check_descriptors(session, plan)
    paid = {identity: size for identity, size in plan.sizes.items() if identity[0] == RAW}
    # Documents the exceptional staging already decoded in this snapshot (joined by the
    # same byte cost) are not transferred again.
    await _transfer(
        session,
        plan.documents,
        sorted(
            (key[1], size, *plan.facts.get(key, (None, None, None)))
            for key, size in paid.items()
            if key not in plan.documents
        ),
    )
    if plan.documents.keys() != paid.keys():
        raise BudgetError("inputs_changed_retry")


async def _transfer(
    session: AsyncSession,
    documents: dict[Identity, DecodedInput],
    wanted: list[tuple],
) -> None:
    """One body statement for ``wanted`` (native ID, paid byte cost and, where the
    descriptor statement described them, kind, version and eligibility): each row is
    decoded once into ``documents``; a row whose cost or any described fact differs
    returns no body and refuses."""
    if not wanted:
        return
    raw = RawHealthData
    db = database(session)
    _, _, size = daily_input_row(session, RAW, raw.id, raw.raw_json).selected_columns
    rows_in = [(*row, None, None, None)[:5] for row in wanted]
    facts = db.archive_fact_relation(
        dumps(
            [
                {"a": identifier, "b": cost, "c": kind, "d": version, "e": eligible}
                for identifier, cost, kind, version, eligible in rows_in
            ]
        ).encode(),
        (
            ("identifier", Text),
            ("byte_size", BigInteger),
            ("kind", Text),
            ("version", Text),
            ("eligible", Boolean),
        ),
    ).subquery()
    paid = select(
        cast(db.archive_uuid(facts.c.identifier), Uuid).label("raw_id"),
        facts.c.byte_size,
        facts.c.kind,
        facts.c.version,
        facts.c.eligible,
    ).subquery("paid_inputs")
    kinds = tuple(sorted({row[2] for row in rows_in if row[2] is not None}))
    _, _, eligible = _described(raw, kinds) if kinds else (None, None, literal(True))
    same = and_(
        size == paid.c.byte_size,
        or_(paid.c.kind.is_(None), raw.data_type == paid.c.kind),
        or_(paid.c.version.is_(None), raw.payload_hash == paid.c.version),
        or_(paid.c.eligible.is_(None), eligible == paid.c.eligible),
    )
    statement = (
        select(
            raw.id,
            raw.data_type,
            raw.payload_hash,
            raw.is_quarantined,
            case((same, cast(raw.raw_json, Text))),
        )
        .join(paid, raw.id == paid.c.raw_id)
        .order_by(raw.id)
    )
    rows = await session.stream(statement, execution_options={"yield_per": _LOAD_BATCH})
    expected = {row[0] for row in wanted}
    try:
        async for identifier, kind, version, quarantined, text in rows:
            identity = RAW, canonical_identifier(RAW, identifier)
            if text is None or identity in documents or identity[1] not in expected:
                raise BudgetError("inputs_changed_retry")
            document = exact_json_loads(text, retain_wire_types=True)
            documents[identity] = DecodedInput(
                identity, identifier, kind, version, document, quarantined, text
            )
    finally:
        await rows.close()
    if not expected <= {identity[1] for identity in documents}:
        raise BudgetError("inputs_changed_retry")


@dataclass
class _Staging:
    """``canonical_types.SleepStaging``: the exceptional staging's room per date and its
    one transfer into the window's memo (``documents`` is the window's own dict)."""

    timezone: str
    room: tuple[int, int]
    documents: dict[Identity, DecodedInput]

    async def load(
        self,
        session: AsyncSession,
        staged: Mapping[date, tuple[tuple, ...]],
        facts: Mapping[str, tuple[str, str, bool]],
    ) -> WindowPlan:
        paid: dict[Occurrence, set[Identity]] = defaultdict(set)
        sizes: dict[Identity, int] = {}
        for day, rows in staged.items():
            for table, identifier, size, names in rows:
                identity = table, canonical_identifier(table, identifier)
                if sizes.setdefault(identity, size) != size:
                    raise BudgetError("inputs_changed_retry")
                for name in names:
                    paid[day, name].add(identity)
        await _transfer(
            session,
            self.documents,
            sorted(
                (identity[1], size, *facts.get(identity[1], (None, None, None)))
                for identity, size in sizes.items()
                if identity[0] == RAW and identity not in self.documents
            ),
        )
        return WindowPlan(
            tuple(sorted(staged)),
            self.timezone,
            {},
            DailyInputBudget(*self.room),
            MappingProxyType({key: frozenset(value) for key, value in paid.items()}),
            {},
            sizes,
            documents=self.documents,
        )


async def verify_window(
    session: AsyncSession,
    plan: WindowPlan,
    *,
    context: SelectedBuildContext,
    documents: bool = True,
) -> None:
    """The second, verifying read, in the snapshot of the first and before publication.

    Every date's revision must still be the planned one, the current Google candidates
    must still be the paid ones, and every paid raw document must still equal the text
    that was decoded: compared in the database per paid ID (kind, hash, byte cost and
    stored Text), returning one boolean per ID and never a second body. ``documents`` is
    False only when the verifying ``load_inputs(plan=..., verify=True)`` already compared
    them in this snapshot."""
    check_window_dates(plan.dates)
    cache = await daily_cache_read(
        session, plan.dates[0], plan.dates[-1], plan.timezone, context=context
    )
    if cache.dates != plan.dates or cache.stale():
        raise BudgetError("inputs_changed_retry")
    if any(cache.revisions[day][0] != plan.revisions.get(day) for day in plan.dates):
        raise BudgetError("inputs_changed_retry")
    await check_descriptors(session, plan)
    if context.verify_direct is not None:
        await context.verify_direct(session, plan, plan.dates, plan.timezone)
    if plan.choice_mark is not None:
        zone = ZoneInfo(plan.timezone)
        if await _newest_choice(session, plan.dates, zone, plan.wake_ranges) != plan.choice_mark:
            raise BudgetError("inputs_changed_retry")
    if documents:
        await _verify_documents(session, plan)


async def _verify_documents(session: AsyncSession, plan: WindowPlan) -> None:
    documents = sorted(plan.documents.values(), key=lambda found: found.identity)
    if not documents:
        return
    raw = RawHealthData
    db = database(session)
    _, _, size = daily_input_row(session, RAW, raw.id, raw.raw_json).selected_columns
    facts = db.archive_fact_relation(
        dumps(
            [
                {
                    "a": found.identity[1],
                    "b": plan.sizes[found.identity],
                    "c": found.kind,
                    "d": found.version,
                    "e": found.text,
                    "f": found.quarantined,
                }
                for found in documents
            ]
        ).encode(),
        (
            ("identifier", Text),
            ("byte_size", BigInteger),
            ("kind", Text),
            ("version", Text),
            ("document", Text),
            ("quarantined", Boolean),
        ),
    ).subquery()
    paid = select(
        cast(db.archive_uuid(facts.c.identifier), Uuid).label("raw_id"),
        facts.c.byte_size,
        facts.c.kind,
        facts.c.version,
        facts.c.document,
        facts.c.quarantined,
    ).subquery("verified_inputs")
    same = and_(
        raw.data_type == paid.c.kind,
        raw.payload_hash == paid.c.version,
        size == paid.c.byte_size,
        cast(raw.raw_json, Text) == paid.c.document,
        raw.is_quarantined == paid.c.quarantined,
    )
    rows = (
        await session.execute(
            select(raw.id, case((same, literal(True)), else_=literal(False))).join(
                paid, raw.id == paid.c.raw_id
            )
        )
    ).all()
    verified = {canonical_identifier(RAW, identifier) for identifier, equal in rows if equal}
    if len(rows) != len(documents) or verified != {found.identity[1] for found in documents}:
        raise BudgetError("inputs_changed_retry")


async def replay_window(
    session: AsyncSession,
    plan: WindowPlan,
    *,
    context: SelectedBuildContext,
    live: LiveDirect | None = None,
    choice_events: tuple | None = None,
) -> ReplayedWindow:
    """Run the native producers over the paid memo and seal one book per day. ``live``:
    a daily transfer's direct archives, already read traced into its builder; its
    ``choice_events``: the rows each day's latest choice is taken from."""
    check_window_dates(plan.dates)
    if context.replay is None:
        raise BudgetError("selected_cache_unavailable")
    builder = boundary.AdmissionBuilder() if live is None else live.builder
    # Without a paid Google input no summary read runs: an empty capture is complete.
    capture = SummaryCapture(set(), complete="google" not in plan.paid_archives())
    selection = await context.replay(
        session,
        ReplayRequest(
            plan,
            plan.dates,
            plan.timezone,
            builder,
            capture,
            plan.choices,
            plan.wake_ranges,
            seals=plan.seals,
            direct=live.reads if live is not None else None,
            choice_events=choice_events,
        ),
    )
    groups = await replay_scientific(session, plan, builder=builder, capture=capture)
    book = builder.seal()
    record = builder.sealed
    plan.seals.update(day_books(record, plan.dates))
    return ReplayedWindow(
        MappingProxyType(day_books(book, plan.dates)),
        frozenset(plan.completed),
        plan.skipped,
        selection.days,
        selection.sleep,
        selection.exceptional,
        _outward(groups, selected=True),
        MappingProxyType(dict(selection.outward)),
        selection.apple_sleep,
    )


def _outward(groups: Mapping[date, Any], *, selected: bool) -> Mapping[date, Mapping]:
    return MappingProxyType(
        {
            day: MappingProxyType(outward_groups(found, selected=selected))
            for day, found in groups.items()
        }
    )


async def plan_current(
    session: AsyncSession,
    dates: tuple[date, ...],
    timezone: str,
    *,
    metrics: Collection[str] | None = None,
    timeline: bool = True,
) -> WindowPlan:
    """The legacy (Google-only) plan of a caller without selected context: the current
    Google candidates of every requested (date, google.metric), collected by range with
    the selected build's own predicates and byte costs (``_descriptor_statements``), then
    admitted once like a cached window. No cache is read or written; an empty scope is an
    explicit empty."""
    check_window_dates(dates)
    names = {f"google.{metric}" for metric in _GOOGLE_KINDS if metrics is None or metric in metrics}
    probe = WindowPlan(
        dates,
        timezone,
        {},
        DailyInputBudget(*_room()),
        {(day, name): frozenset() for day in dates for name in names},
        {},
    )
    current: dict[Occurrence, dict[Identity, int]] = defaultdict(dict)
    for statement in _descriptor_statements(session, probe, names):
        for row in (await session.execute(statement)).all():
            record_descriptor(probe, current, tuple(row))
    window = _Window(scopes=set(names))
    for occurrence, members in current.items():
        for identity, size in members.items():
            if window.sizes.setdefault(identity, size) != size:
                raise BudgetError("inputs_changed_retry")
            window.members[occurrence].add(identity)
    plan = _admit(dates, timezone, window, {}, metrics=metrics)
    _request(plan, requested_occurrences(None, dates, metrics, window), None)
    plan.timeline = timeline
    return plan


async def replay_current(session: AsyncSession, plan: WindowPlan) -> ReplayedWindow:
    """The scientific producer alone over a legacy plan's paid memo: summaries in the
    producer's canonical database order on their civil date, intervals as in a replay."""
    check_window_dates(plan.dates)
    builder = boundary.AdmissionBuilder()
    capture = await _current_capture(session, plan)
    groups = await replay_scientific(session, plan, builder=builder, capture=capture)
    book = builder.seal()
    record = builder.sealed
    plan.seals.update(day_books(record, plan.dates))
    return ReplayedWindow(
        MappingProxyType(day_books(book, plan.dates)),
        frozenset(plan.completed),
        plan.skipped,
        None,
        outward=_outward(groups, selected=False),
    )


async def _current_capture(session: AsyncSession, plan: WindowPlan) -> SummaryCapture:
    kinds = tuple(
        kind for kind, (metric, _) in SUMMARY_FIELDS.items() if plan.raw_ids(f"google.{metric}")
    )
    capture = SummaryCapture(set(), complete=True)
    if not kinds:
        return capture
    ids = sorted({i for kind in kinds for i in plan.raw_ids(f"google.{SUMMARY_FIELDS[kind][0]}")})
    raw = RawHealthData
    day, candidate = paid_civil(session, plan, kinds)(raw)
    statement = (
        select(
            raw.id,
            raw.data_type,
            raw.google_data_point_id,
            raw.source_start_time,
            raw.source_end_time,
            raw.source_timezone,
            raw.payload_hash,
            day.label("civil_day"),
        )
        .where(database(session).among(raw.id, ids), candidate, raw_counted(data_types=kinds))
        # The producer's own total order (``canonical_daily._summaries``).
        .order_by(raw.data_type, raw.google_data_point_id, raw.id)
    )
    for ordinal, row in enumerate((await session.execute(statement)).all()):
        if not isinstance(row.civil_day, str):
            continue
        day = date.fromisoformat(row.civil_day)
        scope = f"google.{SUMMARY_FIELDS[row.data_type][0]}"
        if day not in plan.dates or not plan.authorizes(day, scope, row.id):
            continue
        record = plan.document(row.id)
        capture.rows.append(
            boundary.CapturedSummary(
                row.data_type,
                row.google_data_point_id,
                row.source_start_time,
                row.source_end_time,
                row.source_timezone,
                ordinal,
                day,
                row.id,
                row.payload_hash,
                record,
                payload_for(RecordType(row.data_type), record),
            )
        )
    return capture


async def verify_current(session: AsyncSession, plan: WindowPlan) -> None:
    """The verifying read of a legacy plan: the current Google candidates are still the
    paid ones and every memoized document still equals its stored text."""
    check_window_dates(plan.dates)
    await check_descriptors(session, plan)
    await _verify_documents(session, plan)


def day_book(book: boundary.AdmissionBook, day: date) -> boundary.AdmissionBook:
    """The decisions of one civil day, in the book's own order."""
    return day_books(book, (day,))[day]


def day_books(
    book: boundary.AdmissionBook, days: Collection[date]
) -> dict[date, boundary.AdmissionBook]:
    """Each civil day's decisions, in the book's own order: one pass over each index."""
    parts: dict[date, tuple[dict, dict, dict, dict]] = {day: ({}, {}, {}, {}) for day in days}
    for key, value in book.streams.items():
        if (part := parts.get(key.day)) is not None:
            part[0][key] = value
    for key, value in book.cells.items():
        if (part := parts.get(key.day)) is not None:
            part[1][key] = value
    for key, value in book.winners.items():
        if (part := parts.get(key[0])) is not None:
            part[2][key] = value
    for key, value in book.reductions.items():
        if (part := parts.get(key[0].day)) is not None:
            part[3][key] = value
    return {
        day: boundary.AdmissionBook(*(MappingProxyType(index) for index in part))
        for day, part in parts.items()
    }


# The count arm (S2.07): columns after the integer tag, shared by every arm of the item
# statement. The input arm fills the raw facts, the descriptor arm the candidate facts.
COUNT_COLUMNS = (
    ("rid", String()),
    ("kind", String()),
    ("version", String()),
    ("start", DateTime(timezone=True)),
    ("stop", DateTime(timezone=True)),
    ("zone", String()),
    ("point", String()),
    ("body", Text()),
    ("eligible", Boolean()),
    ("civil", String()),
    ("started", DateTime(timezone=True)),
    ("scope", String()),
    ("size", BigInteger()),
)
# The descriptor arm comes first: each input's described facts are known before its body.
DESCRIPTOR_ARM, INPUT_ARM = 0, 1
_GOOGLE_KINDS = {
    "steps": "steps",
    "sleep_seconds": "sleep",
    **{metric: kind for kind, (metric, _) in SUMMARY_FIELDS.items()},
}


@dataclass(frozen=True, slots=True)
class _CountedInput:
    """The raw metadata the scientific kernels read, from one input arm row."""

    id: UUID
    data_type: str
    payload_hash: str
    google_data_point_id: str
    source_start_time: datetime | None
    source_end_time: datetime | None
    source_timezone: str | None


def count_arm(
    tag: int, values: Mapping[str, Any], columns: tuple[tuple[str, Any], ...] = COUNT_COLUMNS
) -> Select:
    """One arm row shape: the tag, then every count column (typed NULL where absent)."""
    return select(
        literal(tag, Integer).label("tag"),
        *(
            (type_coerce(values[name], kind) if name in values else cast(null(), kind)).label(name)
            for name, kind in columns
        ),
    )


@dataclass
class WindowCounts:
    """Stream member counts of a compact window, consumed from the paid input arm of the
    cache's own item statement (``DailyCacheRead.items(counts=...)``).

    Each paid Google input is returned once (joined by kind and byte cost, its retained
    text guarded in SQL), decoded once and passed through the scientific kernels on each
    of its paid dates; only the counts per stream remain. A refused occurrence has no
    count (``omitted``). A missing, changed or unexpected input discards the attempt."""

    plan: WindowPlan
    columns: tuple[tuple[str, Any], ...] = COUNT_COLUMNS
    # The arm columns the item statement is ordered by, after the tag.
    order: tuple[str, ...] = ("rid",)
    counts: dict[date, dict[boundary.StreamKey, int]] = field(default_factory=dict)
    _seen: set[str] = field(default_factory=set)
    _current: dict[Occurrence, dict[Identity, int]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    _finished: bool = False
    _inputs: dict[str, tuple[int, str, str]] = field(default_factory=dict)

    @property
    def omitted(self) -> frozenset[Occurrence]:
        return frozenset(self.plan.skipped)

    def of(self, day: date) -> Mapping[boundary.StreamKey, int]:
        if not self._finished:
            raise BudgetError("inputs_changed_retry")
        return MappingProxyType(self.counts.get(day, {}))

    def _wanted(self) -> dict[str, tuple[int, str, str]]:
        """Native ID -> (paid byte cost, kind, scope) of every paid Google raw input."""
        return {
            identifier: (self.plan.sizes[table, identifier], _GOOGLE_KINDS[scope[7:]], scope)
            for (_, scope), members in self.plan.paid.items()
            if scope.startswith("google.") and scope[7:] in _GOOGLE_KINDS
            for table, identifier in inputs_of(members)
            if table == RAW
        }

    def scopes(self) -> set[str]:
        """The descriptor statement's scopes: the paid Google ones."""
        return {scope for _, scope in self.plan.paid if scope.startswith("google.")}

    def arms(self, session: AsyncSession) -> list[Select]:
        self._inputs = wanted = self._wanted()
        scopes = self.scopes()
        kinds = tuple(
            kind for kind, (metric, _) in SUMMARY_FIELDS.items() if f"google.{metric}" in scopes
        )
        civil = civil_relation(session, self.plan, kinds) if kinds else None
        arms = descriptor_arms(session, self.plan, scopes, civil, self.columns)
        if wanted:
            paid = paid_civil(session, self.plan, kinds) if kinds else None
            arms.append(input_arm(session, wanted, paid, self.columns))
        return arms

    async def ready(self, day: date) -> None:
        """Before the first day: every arm row has been consumed."""
        if not self._finished:
            await self.finish()

    def result_values(self, day: Any) -> Mapping[str, Any]:
        """Column values of the per-day result rows (beyond the blank arm columns)."""
        return {}

    @property
    def lead(self) -> tuple[str, ...]:
        """The columns the item statement is ordered by before the tag."""
        return ()

    def consume(self, row: Any) -> None:
        if row.tag == DESCRIPTOR_ARM:
            facts = (row.civil, row.started, row.scope, RAW, row.rid, row.size)
            described = (row.kind, row.version, row.eligible) if row.kind is not None else ()
            record_descriptor(self.plan, self._current, (*facts, *described))
            return
        identifier = canonical_identifier(RAW, row.rid)
        wanted = self._inputs.get(identifier)
        if wanted is None or identifier in self._seen or row.body is None:
            raise BudgetError("inputs_changed_retry")
        self._seen.add(identifier)
        _, kind, scope = wanted
        # The body's own kind, version and eligibility are the ones described for it in this
        # statement: anything else is withheld before any decode.
        described = self.plan.facts.get((RAW, identifier))
        if described is not None and described != (row.kind, row.version, bool(row.eligible)):
            raise BudgetError("inputs_changed_retry")
        if row.kind != kind or not row.eligible:
            return
        document = exact_json_loads(row.body, retain_wire_types=True)
        record = _CountedInput(
            UUID(identifier), row.kind, row.version, row.point, row.start, row.stop, row.zone
        )
        for day in self.plan.occurrences(scope, identifier):
            # A summary counts only on its civil date (its UTC start date only pays).
            if kind not in SUMMARY_FIELDS or row.civil == day.isoformat():
                count_google_input(
                    self.counts.setdefault(day, {}), day, self.plan.timezone, record, document
                )
        self.keep(record, document)
        del document

    def keep(self, record: _CountedInput, document: dict) -> None:
        """A counted document after counting (the count arm alone keeps nothing)."""
        return None

    async def finish(self) -> None:
        if self._seen != set(self._inputs):
            raise BudgetError("inputs_changed_retry")
        compare_descriptors(self.plan, self.scopes(), self._current)
        self._finished = True


def descriptor_arms(
    session: AsyncSession,
    plan: WindowPlan,
    scopes: set[str],
    civil: Any,
    columns: tuple[tuple[str, Any], ...],
    batch: int | None = None,
) -> list[Select]:
    """The descriptor statement of a plan as tagged arms (described facts included);
    ``batch``: a batched statement's batch, its relations named apart from another's."""
    arms = []
    extra = {} if batch is None else {"batch": literal(batch, Integer)}
    name = f"_{batch}" if batch else ""
    for statement in _descriptor_statements(session, plan, scopes, civil, name):
        found = statement.subquery()
        day, started, scope, _, identifier, size, *described = found.c
        values: dict[str, Any] = {"civil": day, "started": started, "scope": scope}
        # The native ID as text, like the input arm's (a UUID column on PostgreSQL).
        values["rid"] = cast(identifier, String)
        values |= dict(zip(("kind", "version", "eligible"), described, strict=False))
        values |= extra
        arms.append(count_arm(DESCRIPTOR_ARM, values | {"size": size}, columns).select_from(found))
    return arms


def input_arm(
    session: AsyncSession,
    wanted: Mapping[str, tuple[int, str, str]],
    civil: PaidCivil | None,
    columns: tuple[tuple[str, Any], ...] = COUNT_COLUMNS,
    batches: Mapping[str, int] | None = None,
) -> Select:
    """Distinct paid Google IDs joined with their raw rows: the retained text only where
    kind and byte cost still equal the payment; a missing row keeps its paid ID. ``civil``
    (``paid_civil``) gives a summary candidate its civil day, tested on its own row."""
    raw = RawHealthData
    db = database(session)
    _, _, size = daily_input_row(session, RAW, raw.id, raw.raw_json).selected_columns
    order = batches or {}
    facts = db.archive_fact_relation(
        dumps(
            [
                {"a": key, "b": cost, "c": kind, "d": order.get(key, 0)}
                for key, (cost, kind, _) in sorted(wanted.items())
            ]
        ).encode(),
        (("identifier", Text), ("byte_size", BigInteger), ("kind", Text), ("batch", Integer)),
    ).subquery()
    paid = select(
        cast(db.archive_uuid(facts.c.identifier), Uuid).label("raw_id"),
        facts.c.identifier,
        facts.c.byte_size,
        facts.c.kind,
        facts.c.batch,
    ).subquery("counted_inputs")
    kinds = tuple(sorted({kind for _, kind, _ in wanted.values()}))
    same = and_(raw.data_type == paid.c.kind, size == paid.c.byte_size)
    values = {
        "rid": paid.c.identifier,
        "kind": raw.data_type,
        "version": raw.payload_hash,
        "start": raw.source_start_time,
        "stop": raw.source_end_time,
        "zone": raw.source_timezone,
        "point": raw.google_data_point_id,
        "body": case((same, cast(raw.raw_json, Text))),
        "eligible": case((raw_counted(raw, kinds), literal(True)), else_=literal(False)),
        "size": paid.c.byte_size,
    }
    if civil is not None:
        day, candidate = civil(raw)
        values["civil"] = case((candidate, day))
    if batches is not None:
        # The batch whose days the input reaches first: it arrives before them.
        values["batch"] = paid.c.batch
    return (
        count_arm(INPUT_ARM, values, columns)
        .select_from(paid)
        .outerjoin(raw, raw.id == paid.c.raw_id)
    )


async def count_window(
    session: AsyncSession,
    dates: tuple[date, ...],
    timezone: str,
    *,
    context: SelectedBuildContext,
    metrics: Collection[str] | None = None,
    current_only: bool = False,
) -> tuple[DailyCacheRead, WindowCounts]:
    """Plan a compact window from the revision projection alone (scoped accounting,
    skipped scopes and state, no result document), admitted into the same bounded
    ledger as ``plan_window``. Pass the counts to ``cache.items(session, counts=...)``.
    ``current_only``: a failed or changed day pays nothing and is delivered as its own
    state (the compact read); otherwise it refuses the window."""
    check_window_dates(dates)
    cache = await daily_cache_read(
        session, dates[0], dates[-1], timezone, context=context, accounting=True
    )
    if cache.dates != dates:
        raise BudgetError("invalid_query")
    window = _Window()
    for day in dates:
        item = _accounted(cache, day)
        if current_only and item["state"] != "current":
            continue
        _collect_item(item, metrics, window)
    return cache, WindowCounts(_admit(dates, timezone, window, {}))


async def transfer_plans(
    session: AsyncSession,
    dates: tuple[date, ...],
    timezone: str,
    *,
    context: SelectedBuildContext,
) -> tuple[DailyCacheRead, WindowPlan | None, tuple[WindowPlan, ...]]:
    """A daily transfer's plans from the revision projection alone: consecutive date
    batches, each admitted into its own ledger and holding its requested occurrences,
    and the window's union of their payments (for the count arm). A batch closes before
    the union of its paid inputs would exceed the ledger's rows or bytes; a single date
    that alone exceeds them is a batch of its own, admitted (and refused) as always.
    Stored accounting the planning cannot stand on gives no plans (``None``): the
    attempt is then changed, never an exception before it starts."""
    check_window_dates(dates)
    cache = await daily_cache_read(
        session, dates[0], dates[-1], timezone, context=context, accounting=True
    )
    if cache.dates != dates:
        raise BudgetError("invalid_query")
    try:
        union, plans = _transfer_plans(cache, dates, timezone, context)
    except BudgetError:
        return cache, None, ()
    return cache, union, plans


def _transfer_plans(
    cache: DailyCacheRead,
    dates: tuple[date, ...],
    timezone: str,
    context: SelectedBuildContext,
) -> tuple[WindowPlan, tuple[WindowPlan, ...]]:
    window = _Window()
    claims = {}
    for day in dates:
        item = _accounted(cache, day)
        if item["state"] == "current" and card_consistent(item):
            claims[day] = item
    charges: dict[Identity, set[int]] = defaultdict(set)
    for item in claims.values():
        for table, identifier, size, _ in item["input_members"]:
            charges[table, canonical_identifier(table, identifier)].add(size)
    for item in claims.values():
        # A contradictory stored card, or one charging a shared input differently from
        # another date's, is not collected: its day is never published
        # (``DailyTransfer.publish`` refuses it), the others are.
        if all(
            len(charges[table, canonical_identifier(table, identifier)]) == 1
            for table, identifier, _, _ in item["input_members"]
        ):
            _collect_item(item, None, window)
    plans = []
    # One scope order for every batch of the window (its collection is complete).
    window.order = _scope_order(window)
    for batch in _batches(dates, window):
        plan = _admit(batch, timezone, window, {})
        plan.revisions = MappingProxyType(
            {day: revision for day, revision in window.revisions.items() if day in batch}
        )
        _request(plan, requested_occurrences(context, batch, None, window), context)
        plans.append(plan)
    union = WindowPlan(
        dates,
        timezone,
        MappingProxyType(window.revisions),
        DailyInputBudget(*_room()),
        MappingProxyType(dict(sorted(o for p in plans for o in p.paid.items()))),
        MappingProxyType(dict(sorted(o for p in plans for o in p.skipped.items()))),
        MappingProxyType({i: s for p in plans for i, s in p.sizes.items()}),
        window_refused=frozenset(o for p in plans for o in p.window_refused),
    )
    for plan in plans:
        # One record of described facts: an input described in one batch is the same
        # input in the next.
        plan.facts = union.facts
    return union, tuple(plans)


def _batches(dates: tuple[date, ...], window: _Window) -> list[tuple[date, ...]]:
    """Consecutive dates, each run closed before its paid inputs' union (charged once
    within the run) would exceed the ledger's rows or bytes."""
    rows, size = _room()
    members: dict[date, set[Identity]] = defaultdict(set)
    for (day, _), found in window.members.items():
        members[day].update(found)
    batches: list[tuple[date, ...]] = []
    current: list[date] = []
    union: set[Identity] = set()
    total = 0
    for day in dates:
        added = members[day] - union
        cost = sum(window.sizes[identity] for identity in added)
        if current and (len(union) + len(added) > rows or total + cost > size):
            batches.append(tuple(current))
            current, union, total = [], set(), 0
            added = set(members[day])
            cost = sum(window.sizes[identity] for identity in added)
        current.append(day)
        union |= added
        total += cost
    batches.append(tuple(current))
    return batches


def request_compact(plan: WindowPlan, context: SelectedBuildContext) -> None:
    """A compact plan's requested occurrences and checked empties (a daily transfer),
    from its collected dates and its own payments and refusals."""
    window = _Window(
        revisions=dict(plan.revisions),
        scopes={scope for _, scope in (*plan.paid, *plan.skipped)},
        refused=dict(plan.skipped),
    )
    _request(plan, requested_occurrences(context, plan.dates, plan.metrics, window), context)


def _accounted(cache: DailyCacheRead, day: date) -> dict:
    members, skipped, failed = cache.accounting.get(day, (None, None, False))
    revision = cache.revision_of(day)
    if failed:
        return {"date": day.isoformat(), "state": "error"}
    if revision is None or members is None:
        return {"date": day.isoformat(), "state": "stale"}
    return {
        "date": day.isoformat(),
        "state": "current",
        "revision": revision,
        "result": {"scope": {"skipped": skipped or []}},
        "input_members": members,
    }
