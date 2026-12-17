"""Umay's daily transfer as a streaming form of the publication gate.

The daily read makes the statements it always made and no other: the revision projection
with the cached accounting (the plan), the dashboard's live collection, and one ordered
item statement. The dashboard reads every direct archive traced into the transfer's own
builder (``LiveDirect``). The item statement carries, as tagged arms before the per-day
results: the descriptors (each paid Google input's described facts first), the paid
Google bodies (each decoded once, counted and kept for the replay), every read the
window's Google replay makes (by name, the very statements its readers build), each
date's latest manual entries and the window's sleep choice events.

Before the first day the window is replayed from those rows alone (no read of its own)
and its seal is checked; each day is then a claim against its own production, compared
whole (``daily_publication.transfer_day``). A cached card is never the authority.
"""

from collections import defaultdict, namedtuple
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import BigInteger, Integer, Select, case, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import UnaryExpression
from sqlalchemy.sql.sqltypes import NullType

from app.models.manual import ManualMeasurement
from app.models.sleep_choices import SleepMainChoiceEvent
from app.services import readers as boundary
from app.services.readers import DailyRead, daily_window

from . import daily_publication
from .canonical_daily import (
    SELECTED_METHOD,
    bounds,
    manual_group,
    manual_metrics,
    manual_observation,
    manual_statements,
    replay_interval_statements,
)
from .canonical_types import CanonicalSelectedDay, LiveDirect, SelectedBuildContext
from .daily_replay import (
    COUNT_COLUMNS,
    DESCRIPTOR_ARM,
    INPUT_ARM,
    RAW,
    DecodedInput,
    Identity,
    PaidCivil,
    ReplayedWindow,
    WindowCounts,
    WindowPlan,
    canonical_identifier,
    civil_relation,
    compare_descriptors,
    count_arm,
    descriptor_arms,
    descriptor_scopes,
    input_arm,
    paid_civil,
    record_descriptor,
    replay_window,
    statement_form,
    transfer_plans,
)
from .derived import DailyCacheRead
from .google_daily_readers import replay_statements
from .google_summary_values import SUMMARY_FIELDS
from .interpretation_inputs import BudgetError

# Arm tags after the descriptor and input arms, one per named read.
_FIRST_READ = INPUT_ARM + 1
_METRICS = ("steps", "sleep_seconds", "resting_bpm", "hrv_ms", "spo2")


@dataclass
class _Batch:
    """One run of consecutive dates: its own plan (ledger, payments, requested
    occurrences), descriptor comparison, replay reads and, once its arm rows are in, its
    sealed replay. Released when its days have been sent."""

    index: int
    plan: WindowPlan
    current: dict = field(default_factory=lambda: defaultdict(dict))
    reads: dict[str, Select] = field(default_factory=dict)
    received: dict[str, list] = field(default_factory=dict)
    window: ReplayedWindow | None = None
    manual: dict[tuple[str, str], list] = field(default_factory=dict)
    done: bool = False
    released: bool = False
    # The live direct reads this batch replayed (its build refusals removed).
    direct: Mapping[str, tuple] = field(default_factory=dict)


@dataclass
class DailyTransfer(WindowCounts):
    """The daily read's item arms and its gate, in consecutive date batches. ``live`` is
    filled by the dashboard's collection before the item statement runs; the statement
    delivers each batch's rows before its days, and ``ready`` replays a batch from them
    before its first day (releasing the batches and bodies no later day needs)."""

    context: SelectedBuildContext | None = None
    cache: DailyCacheRead | None = None
    live: LiveDirect = field(default_factory=lambda: LiveDirect(boundary.AdmissionBuilder()))
    session: AsyncSession | None = field(default=None, repr=False)
    batches: tuple[_Batch, ...] = ()
    _batch_of: dict[date, int] = field(default_factory=dict, repr=False)
    _reach: dict[str, tuple[int, int]] = field(default_factory=dict, repr=False)
    # Inputs by the batch they are first and last paid in (``_reach``, indexed once).
    _first_at: dict[int, list[str]] = field(default_factory=dict, repr=False)
    _last_at: dict[int, list[str]] = field(default_factory=dict, repr=False)
    # The batch whose rows the statement is delivering (``consume``).
    _arriving: int = field(default=0, repr=False)
    _memo: dict[Identity, DecodedInput] = field(default_factory=dict, repr=False)
    _shapes: dict[int, tuple[str, tuple[str, ...], Any]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._batch_of = {day: batch.index for batch in self.batches for day in batch.plan.dates}

    @property
    def lead(self) -> tuple[str, ...]:
        return ("batch",)

    def result_values(self, day: Any) -> Mapping[str, Any]:
        whens = [(day <= batch.plan.dates[-1], batch.index) for batch in self.batches[:-1]]
        last = literal(self.batches[-1].index, Integer)
        return {"batch": case(*whens, else_=last) if whens else last}

    def arms(self, session: AsyncSession) -> list[Select]:
        for batch in self.batches:
            batch.reads = self._reads(session, batch.plan, batch.index)
        slots: list[tuple[str, Any]] = []
        layout: dict[str, tuple[int, tuple[str, ...], tuple[str, ...]]] = {}
        for name in sorted({name for batch in self.batches for name in batch.reads}):
            statement = next(b.reads[name] for b in self.batches if name in b.reads)
            columns = list(statement.selected_columns)
            if any(isinstance(column.type, NullType) for column in columns):
                # Every arm's column keeps its own type in the one statement.
                raise TypeError(f"untyped column in read {name}")
            tag = _FIRST_READ + len(layout)
            names = tuple(f"r{tag}_{position}" for position in range(len(columns)))
            slots.extend((slot, column.type) for slot, column in zip(names, columns, strict=True))
            kinds = tuple(repr(column.type) for column in columns)
            keys = [column.key or f"c{position}" for position, column in enumerate(columns)]
            self._shapes[tag] = (name, names, namedtuple("Row", keys, rename=True))
            layout[name] = tag, names, kinds
        self.columns = (*COUNT_COLUMNS, ("batch", Integer()), ("ord", BigInteger()), *slots)
        self.order = ("ord", "rid")
        self._inputs = wanted = self._wanted()
        self._reach = {key: self._input_reach(key, scope) for key, (_, _, scope) in wanted.items()}
        for key, (first, last) in self._reach.items():
            self._first_at.setdefault(first, []).append(key)
            self._last_at.setdefault(last, []).append(key)
        arms = []
        for batch in self.batches:
            scopes = descriptor_scopes(batch.plan)
            civil = _civil(session, batch.plan, scopes)
            arms += descriptor_arms(session, batch.plan, scopes, civil, self.columns, batch.index)
        if wanted:
            paid = _paid_civil(session, self.plan, self.scopes())
            first = {key: reach[0] for key, reach in self._reach.items()}
            arms.append(input_arm(session, wanted, paid, self.columns, batches=first))
        for batch in self.batches:
            for name, statement in sorted(batch.reads.items()):
                tag, names, kinds = layout[name]
                if tuple(repr(column.type) for column in statement.selected_columns) != kinds:
                    raise TypeError(f"read {name} changes shape between batches")
                arms.append(self._read_arm(tag, names, statement, batch.index))
        return arms

    def _input_reach(self, key: str, scope: str) -> tuple[int, int]:
        """The first and last batch an input's paid dates fall in."""
        found = [self._batch_of[day] for day in self.plan.occurrences(scope, key)]
        return min(found), max(found)

    def _reads(self, session: AsyncSession, plan: WindowPlan, index: int) -> dict[str, Select]:
        zone = ZoneInfo(plan.timezone)
        window = daily_window(plan.dates[-1], len(plan.dates), zone)
        reads = dict(replay_statements(session, plan, window, zone))
        reads |= replay_interval_statements(session, plan)
        reads |= manual_statements(plan.dates, plan.timezone, f"_{index}" if index else "")
        reads["choices"] = _choice_statement(plan.dates, zone)
        return reads

    def _read_arm(self, tag: int, names: tuple[str, ...], statement: Select, batch: int) -> Select:
        """One named read as an arm: its own rows, numbered in its own order (each order
        term projected first, so a window function may order it)."""
        terms = [_term(clause) for clause in statement._order_by_clauses]  # noqa: SLF001
        inner = (
            statement.order_by(None)
            .add_columns(*(term.label(f"read_key_{n}") for n, (term, _) in enumerate(terms)))
            .subquery()
        )
        columns = list(inner.c)
        keys = columns[len(names) :]
        order = [_applied(key, modifiers) for key, (_, modifiers) in zip(keys, terms, strict=True)]
        values: dict[str, Any] = dict(zip(names, columns[: len(names)], strict=True))
        values["ord"] = func.row_number().over(order_by=order)
        values["batch"] = literal(batch, Integer)
        return count_arm(tag, values, self.columns).select_from(inner)

    def consume(self, row: Any) -> None:
        if row.batch > self._arriving:
            # The first row of a later batch: every day of the earlier ones has been sent.
            for index in range(self._arriving, row.batch):
                self._release(index)
            self._arriving = row.batch
        if row.tag == DESCRIPTOR_ARM:
            batch = self.batches[row.batch]
            facts = (row.civil, row.started, row.scope, RAW, row.rid, row.size)
            described = (row.kind, row.version, row.eligible) if row.kind is not None else ()
            record_descriptor(batch.plan, batch.current, (*facts, *described))
            return
        shape = self._shapes.get(row.tag)
        if shape is None:
            super().consume(row)
            return
        name, names, kind = shape
        batch = self.batches[row.batch]
        batch.received.setdefault(name, []).append(kind(*(getattr(row, n) for n in names)))

    def keep(self, record: Any, document: dict) -> None:
        # The replay's memo: each paid, eligible body decoded once, by the count arm, kept
        # until the last batch it is paid in has been replayed.
        identity = RAW, str(record.id)
        self._memo[identity] = DecodedInput(
            identity, record.id, record.data_type, record.payload_hash, document, False, ""
        )

    async def ready(self, day: date) -> None:
        index = self._batch_of[day]
        for batch in self.batches[: index + 1]:
            if not batch.done:
                await self._replay(batch)

    async def _replay(self, batch: _Batch) -> None:
        """A batch's arm rows are in: release what no later day needs, compare its
        descriptors, replay it from its rows alone and check its seal."""
        plan, live = batch.plan, self.live
        if not live.done or self.session is None or self.context is None:
            raise BudgetError("inputs_changed_retry")
        for index in range(batch.index):
            self._release(index)
        # Batches replay in order: the bodies first reached in earlier batches were
        # checked there, those first reached here must have arrived now.
        if not all(key in self._seen for key in self._first_at.get(batch.index, ())):
            raise BudgetError("inputs_changed_retry")
        compare_descriptors(plan, descriptor_scopes(plan), batch.current)
        # The live collection read every direct archive's whole window in this snapshot:
        # each of their paid and checked-empty occurrences is established by that read.
        plan.completed.update(
            occurrence
            for occurrence in (*plan.paid, *plan.checked_empty)
            if occurrence[1].partition(".")[0] in live.read_archives
            and not occurrence[1].startswith(("google.", "manual."))
        )
        dialect = self.session.get_bind().dialect
        plan.prefetch = {
            name: (statement_form(statement, dialect), tuple(batch.received.get(name, ())))
            for name, statement in batch.reads.items()
            if not name.startswith(("manual.", "choices"))
        }
        plan.prefetch_dialect = dialect
        plan.documents = {i: self._memo[i] for i in plan.sizes if i in self._memo}
        # Each batch seals its own book: the live direct terms are shared, its Google terms
        # its own.
        reads = _without_refused(plan, live.reads)
        batch.direct = reads
        # The live direct terms of this batch's own dates only.
        direct = LiveDirect(
            live.builder.fork(frozenset(plan.dates)), reads, live.read_archives, done=True
        )
        batch.window = await replay_window(
            self.session,
            plan,
            context=self.context,
            live=direct,
            choice_events=tuple(batch.received.get("choices", ())),
        )
        daily_publication.check_window(plan, batch.window)
        plan.documents = {}
        for metric in manual_metrics():
            for row in batch.received.get(f"manual.{metric}", ()):
                batch.manual.setdefault((metric, row.day), []).append(row)
        batch.received.clear()
        batch.done = True
        self._finished = True

    def _release(self, index: int) -> None:
        """A batch whose days have been sent: its replay, manual rows, received reads,
        seal records and the bodies no later batch is paid for go."""
        batch = self.batches[index]
        if batch.released:
            return
        batch.window = None
        batch.manual.clear()
        batch.direct = {}
        batch.received.clear()
        batch.plan.prefetch = {}
        batch.plan.seals.clear()
        batch.plan.documents = {}
        for key in self._last_at.get(index, ()):
            self._memo.pop((RAW, key), None)
        batch.released = True

    async def finish(self) -> None:
        # Batches finish one by one (``ready``); nothing is checked for the window at once.
        return None

    def publish(self, item: dict) -> "daily_publication.TransferredDay":
        """The day's claim against its whole production (``transfer_day``)."""
        day = date.fromisoformat(item["date"])
        plan = self.batches[self._batch_of[day]].plan
        if day not in plan.revisions:
            # A current day the plans did not collect: its stored accounting contradicts
            # itself (``card_consistent``), so it is no claim.
            raise daily_publication.PublicationMismatch("transfer_uncollected")
        if not self._accounts(day, self.batches[self._batch_of[day]]):
            raise daily_publication.PublicationMismatch("transfer_unaccounted")
        return daily_publication.transfer_day(plan, item, self.production(day), self.of(day))

    def _accounts(self, day: date, batch: _Batch) -> bool:
        """Whether the day's stored accounting names what this request read on its own:
        every manual row the manual arm delivered for the day is a member, and every
        direct archive's metric the live collection found a value for (unrefused) has
        a member of its scope. Identity only: the charges stay the card's statement."""
        if self.cache is None:
            return False
        found = cast(list, (self.cache.accounting.get(day) or ((), None, False))[0] or [])
        scopes = {name for _, _, _, names in found for name in names}
        manual = {
            canonical_identifier(table, identifier)
            for table, identifier, _, _ in found
            if table == ManualMeasurement.__tablename__
        }
        for metric in manual_metrics():
            for row in batch.manual.get((metric, day.isoformat()), ()):
                if canonical_identifier(ManualMeasurement.__tablename__, row.id) not in manual:
                    return False
        for archive, pairs in batch.direct.items():
            for read, _ in pairs:
                values = getattr(read, "days", {}).get(day, {})
                if any(f"{archive}.{metric}" not in scopes for metric in values):
                    return False
        return True

    def production(self, day: date) -> daily_publication.DayProduction:
        """The day as this request produces it: composed from its batch's replay, the
        live direct reads, manual rows and accounting, and its count vector from the
        batch's sealed book."""
        batch = self.batches[self._batch_of[day]]
        if batch.window is None or self.cache is None or self.context is None:
            raise BudgetError("inputs_changed_retry")
        expected = self._expected(day, batch, self.context, self.cache)
        counts, keys = daily_publication.produced_counts(expected, day, batch.plan, batch.window)
        return daily_publication.DayProduction(expected, counts, keys)

    def _expected(
        self, day: date, batch: _Batch, context: SelectedBuildContext, cache: DailyCacheRead
    ) -> dict:
        """The day as the selected build composes it, from this request's productions."""
        plan, window, timezone = batch.plan, batch.window, batch.plan.timezone
        if window is None:
            raise BudgetError("inputs_changed_retry")
        selected = window.selected_outward.get(day, {})
        refused = daily_publication.build_refusals(plan, day)
        metrics = {scope.partition(".")[2] for scope in refused}
        cells = {}
        for metric, cell in selected.get("selected", {}).items():
            if cell.get("selected") is None and metric in metrics:
                cell = cell | {"missing_reason": "input_budget_exceeded"}
            cells[metric] = cell
        google = [window.outward[day][key] for key in sorted(window.outward.get(day, {}))]
        streams = [*google, *selected.get("streams", ())]
        available = {group["metric"] for group in streams if group.get("value") is not None}
        first, stop = bounds(day, timezone)
        members = cast(list, (cache.accounting.get(day) or ((), None, False))[0] or [])
        composed = {
            "selected": cells,
            "scope": {
                "read_archives": [*self._read_archives(refused), "manual"],
                "skipped": sorted(
                    (
                        *((name, reason) for name, reason in self._skipped().items()),
                        *((scope, "input_budget_exceeded") for scope in refused),
                        ("plugin_readers", "not_cached"),
                    )
                ),
            },
            "sleep": selected.get("sleep"),
            "streams": streams,
            "date": day.isoformat(),
            "timezone": timezone,
            "method_version": SELECTED_METHOD,
            "selection_key": context.selection_key,
            "day_seconds": (stop - first).total_seconds(),
            "manual_profile": self._manual(day, batch),
            "missing_metrics": sorted(set(cells) - available),
            "selected_missing_metrics": sorted(
                metric for metric, cell in cells.items() if cell.get("value") is None
            ),
            "source_selection": "core",
            "intraday_samples": "not_used_as_daily_summaries",
            "input_rows": len(members),
            "input_bytes": sum(size for _, _, size, _ in members),
        }
        # Spelled as the build spells its card: through the same model.
        validated = CanonicalSelectedDay.model_validate(composed)
        return validated.model_dump(mode="json", exclude_unset=True)

    def _skipped(self) -> dict[str, str]:
        """The live collection's skipped archives, and a selection without Apple marked as
        the selected read marks it."""
        skipped = dict(self.live.skipped)
        if "apple" not in self.live.read_archives and "apple" not in skipped:
            skipped["apple"] = "disabled"
        return skipped

    def _read_archives(self, refused: frozenset[str]) -> list[str]:
        """The live collection's archives, without one a day's build refused whole."""
        return [
            name
            for name in self.live.read_archives
            if not all(f"{name}.{metric}" in refused for metric in _METRICS)
        ]

    def _manual(self, day: date, batch: _Batch) -> list[dict]:
        groups = []
        for metric in manual_metrics():
            rows = batch.manual.get((metric, day.isoformat()), ())
            if rows:
                group = manual_group(metric, [manual_observation(row) for row in rows])
                groups.append(group | {"method_version": SELECTED_METHOD})
        return groups


def _summary_kinds(scopes: set[str]) -> tuple[str, ...]:
    return tuple(
        kind for kind, (metric, _) in SUMMARY_FIELDS.items() if f"google.{metric}" in scopes
    )


def _civil(session: AsyncSession, plan: WindowPlan, scopes: set[str]) -> Any:
    """The civil relation of a plan's paid summary kinds (``None`` without any)."""
    kinds = _summary_kinds(scopes)
    return civil_relation(session, plan, kinds) if kinds else None


def _paid_civil(session: AsyncSession, plan: WindowPlan, scopes: set[str]) -> PaidCivil | None:
    """The paid inputs' civil days, tested row by row (``None`` without summary kinds)."""
    kinds = _summary_kinds(scopes)
    return paid_civil(session, plan, kinds) if kinds else None


_MODIFIERS = {
    operators.desc_op: lambda term: term.desc(),
    operators.asc_op: lambda term: term.asc(),
    operators.nulls_first_op: lambda term: term.nulls_first(),
    operators.nulls_last_op: lambda term: term.nulls_last(),
}


def _term(clause: Any) -> tuple[Any, tuple]:
    """An order clause's expression and its direction and null placement, outermost first."""
    modifiers = []
    while isinstance(clause, UnaryExpression) and clause.modifier in _MODIFIERS:
        modifiers.append(clause.modifier)
        clause = clause.element
    return clause, tuple(modifiers)


def _applied(column: Any, modifiers: tuple) -> Any:
    for modifier in reversed(modifiers):
        column = _MODIFIERS[modifier](column)
    return column


def _without_refused(plan: Any, reads: Mapping[str, tuple]) -> dict[str, tuple]:
    """The live direct reads without what a day's build refused (a value refusal: the
    build never read it). A window refusal only withheld a count: its value stays."""
    found = {}
    for name, pairs in reads.items():
        kept = []
        for read, origin in pairs:
            days = {
                day: {
                    metric: cell
                    for metric, cell in cells.items()
                    if f"{name}.{metric}" not in daily_publication.build_refusals(plan, day)
                }
                for day, cells in read.days.items()
            }
            kept.append((DailyRead(days, read.step_hours), origin))
        found[name] = tuple(kept)
    return found


def _choice_statement(dates: tuple[date, ...], zone: ZoneInfo) -> Select:
    """Every choice event waking near the window (a day either side covers any rollback
    range, within the calendar's own ends); each day's latest for its own replayed winner
    is taken from these rows."""
    first = date.fromordinal(max(1, dates[0].toordinal() - 1))
    last = date.fromordinal(min(date.max.toordinal(), dates[-1].toordinal() + 1))
    try:
        start = datetime.combine(first, time.min, zone).astimezone(UTC)
    except OverflowError:
        start = datetime.min.replace(tzinfo=UTC)
    try:
        stop = datetime.combine(last + timedelta(days=1), time.min, zone).astimezone(UTC)
    except OverflowError:
        stop = datetime.max.replace(tzinfo=UTC)
    event = SleepMainChoiceEvent
    return (
        select(
            event.id,
            event.provider,
            event.source,
            event.method,
            event.start_time,
            event.end_time,
            event.action,
        )
        .where(event.end_time >= start, event.end_time < stop)
        .order_by(event.id)
    )


async def transfer_window(
    session: AsyncSession,
    dates: tuple[date, ...],
    timezone: str,
    *,
    context: SelectedBuildContext,
) -> tuple[DailyCacheRead, DailyTransfer | None]:
    """The daily read's plans (``transfer_plans``: consecutive batches within the ledger)
    and its transfer arms. Pass ``transfer.live`` to the dashboard's collection, then the
    transfer to ``cache.items(session, counts=transfer)``. ``None``: no plan stands on
    the stored accounting (the attempt is changed)."""
    cache, union, plans = await transfer_plans(session, dates, timezone, context=context)
    if union is None:
        return cache, None
    batches = tuple(_Batch(index, plan) for index, plan in enumerate(plans))
    transfer = DailyTransfer(union, context=context, cache=cache, session=session, batches=batches)
    return cache, transfer


__all__ = ["DailyTransfer", "transfer_window"]
