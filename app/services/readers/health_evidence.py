"""Evidence captured alongside core daily observations, before source resolution."""

from collections.abc import Collection
from contextlib import contextmanager
from copy import copy
from dataclasses import InitVar, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from re import fullmatch
from typing import Any, NoReturn, Protocol, cast
from uuid import UUID

from sqlalchemy import Select, SQLColumnExpression, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugin_evidence_codec import (
    Evidence,
    WireError,
    binary64,
    encode_json,
    evidence_for,
    number_atom,
    read_schema,
)
from app.core.plugin_evidence_codec import (
    canonical_digest as digest,
)
from app.core.plugin_evidence_codec import (
    instant_text as instant,
)
from app.core.plugin_health_contract import (
    DailyDefinition,
    DailyMetric,
    DailyUnit,
    ReaderOrigin,
    ReaderSelection,
    check_measure,
    reader_witness,
)
from app.core.plugin_types import LegacySourceBinding
from app.core.providers import DEMO, PROVIDERS, known_source
from app.db.dialect import text_bytes

from .daily_admission import AdmissionBuilder, NativeMeasurement

MAX_SLEEP_SESSIONS = 256
canonical_bytes = encode_json


def displayed_observation(day: date, timezone: str, metric: str, cell: dict) -> str:
    selection = cell["selected"]
    return sha256(
        canonical_bytes(
            (
                "displayed-daily",
                1,
                day.isoformat(),
                timezone,
                metric,
                selection["source"],
                selection["provider"],
                cell["method_version"],
                number_atom(float(cell["value"])),
                cell["evidence"]["digest"],
            )
        )
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class VerifiedDailyReader:
    """The registration binding and release digest verified by the caller on the host."""

    binding: LegacySourceBinding
    reader_id: str
    release_digest: str


@dataclass(frozen=True, slots=True)
class ReaderDailyValue:
    day: date
    metric: DailyMetric
    unit: DailyUnit
    definition: DailyDefinition | None
    value: int | float


def build_reader_evidence(
    origin: ReaderOrigin, observation: ReaderDailyValue, *, registration: VerifiedDailyReader
) -> tuple[ReaderSelection, Evidence]:
    """Bind a winning daily observation to its verified host registration."""
    owner, source, provider = (
        registration.binding.plugin_id,
        registration.binding.source_code,
        registration.binding.provider,
    )
    if (origin.plugin_id, origin.reader_id, origin.release_digest) != (
        owner,
        registration.reader_id,
        registration.release_digest,
    ):
        raise WireError("invalid_wire")
    selected = ReaderSelection(
        source if known_source(source) else "OTHER." + digest("source", source)[:16],
        provider
        if provider in (*PROVIDERS, DEMO)
        else "OTHER." + digest("provider", provider)[:16],
        origin,
    )
    metric = read_schema(DailyMetric, observation.metric)
    check_measure(metric, observation.unit, observation.definition, selected)
    witness = reader_witness(
        origin,
        observation.day.isoformat(),
        metric,
        observation.unit,
        observation.definition,
        binary64(observation.value),
    )
    return selected, evidence_for((witness,))


def raw_reference(archive: str, identifier: int | UUID | None, sha: str | None) -> str | None:
    if identifier is None or sha is None or fullmatch(r"[0-9a-f]{64}", sha) is None:
        return None
    return f"raw.{archive}.{identifier}.{sha}"


def _atom(value: object) -> object:
    if isinstance(value, Decimal):
        return number_atom(float(value))
    if type(value) in (int, float):
        return number_atom(cast(int | float, value))
    return value


def projection_id(
    archive: str,
    kind: str,
    identifier: UUID,
    fields: tuple[tuple[str, object], ...],
    *times: datetime,
) -> str:
    key = str(identifier)
    version = digest(
        "projection",
        [
            archive,
            kind,
            key,
            [(name, _atom(value)) for name, value in fields],
            list(map(instant, times)),
        ],
    )
    return f"projection.{archive}.{kind}.{key}.{version}"


@dataclass(frozen=True)
class InputEvidence:
    method_version: str
    ids: tuple[str, ...]
    validation_branch: str | None = None
    platform: str | None = field(default=None, repr=False)
    definition: DailyDefinition | None = None

    native: InitVar[NativeMeasurement | None] = field(default=None, kw_only=True)

    def __post_init__(self, native: NativeMeasurement | None) -> None:
        self._native: NativeMeasurement | None
        object.__setattr__(self, "_native", native)

    def native_measurement(self) -> NativeMeasurement | None:
        return self._native

    @classmethod
    def single(
        cls,
        method: str,
        identifier: str | None,
        *,
        platform: str | None = None,
        definition: DailyDefinition | None = None,
    ) -> "InputEvidence":
        return cls(
            method,
            (identifier,) if identifier is not None else (),
            platform=platform,
            definition=definition,
        )


@dataclass(frozen=True)
class SleepInput:
    start: datetime
    end: datetime
    value: float | None
    assumptions: tuple[str, ...]
    evidence: InputEvidence
    fragments: tuple[tuple[datetime, datetime, str, str], ...] = ()
    exact_seconds: Fraction | None = field(default=None, kw_only=True)
    identity: tuple[str, ...] = field(default=(), kw_only=True)


class DailyInputLimit(Exception):
    """The candidate read exceeds the interpretation input budget."""


# The refusal keeps its budget code and names the ledger reason.
_INCONSISTENT_INPUT_SIZE = "input_budget_exceeded: inconsistent_input_size"


@dataclass
class DailyInputBudget:
    max_rows: int
    max_bytes: int
    previous: "DailyInputBudget | None" = field(default=None, repr=False)
    inputs: dict[tuple[str, object], int] = field(default_factory=dict, init=False)
    size: int = field(default=0, init=False)
    _new_rows: int = field(default=0, init=False)
    _new_bytes: int = field(default=0, init=False)
    _encodings: dict[tuple[str, object], int] = field(default_factory=dict, init=False)
    _active_scope: str | None = field(default=None, init=False)
    memberships: dict[tuple[str, object], set[str]] = field(default_factory=dict, init=False)

    @contextmanager
    def scope(self, archive: str, metric: str):
        previous, self._active_scope = self._active_scope, f"{archive}.{metric}"
        try:
            yield
        finally:
            self._active_scope = previous

    def add(self, table: str, identifier: object, size: int, *, scope: str | None = None) -> None:
        key = table, identifier
        recorded = self.inputs.get(key)
        inherited, prior_rows, prior_bytes = self._inherited_charge(key)
        if (recorded is not None and recorded != size) or (
            inherited is not None and inherited != size
        ):
            # A credit is (identity, charged byte count). Another count for a charged
            # identity refuses like the SQL admission gate and never reuses the credit.
            raise DailyInputLimit(_INCONSISTENT_INPUT_SIZE)
        if recorded is None:
            new_rows = self._new_rows + (inherited is None)
            new_bytes = self._new_bytes + (size if inherited is None else 0)
            if new_rows + prior_rows > self.max_rows or new_bytes + prior_bytes > self.max_bytes:
                raise DailyInputLimit("input_budget_exceeded")
            self._new_rows, self._new_bytes = new_rows, new_bytes
            self.inputs[key] = size
            self.size += size
        if scope := scope or self._active_scope:
            self.memberships.setdefault(key, set()).add(scope)

    def add_encoding(self, table: str, identifier: object, size: int) -> None:
        """Charge a second encoding of an input without spending a second row."""
        key = table, identifier
        inherited, _, prior_bytes = self._inherited_charge(key)
        if key not in self.inputs and inherited is None:
            raise ValueError("input_not_reserved")
        ledger: DailyInputBudget | None = self
        while ledger is not None:
            if key in ledger._encodings:
                if ledger._encodings[key] != size:
                    raise DailyInputLimit(_INCONSISTENT_INPUT_SIZE)
                return
            ledger = ledger.previous
        if self._new_bytes + prior_bytes + size > self.max_bytes:
            raise DailyInputLimit("input_budget_exceeded")
        self._encodings[key] = size
        self._new_bytes += size
        self.size += size

    def _ancestors(self) -> list["DailyInputBudget"]:
        chain = []
        prior = self.previous
        while prior is not None:
            chain.append(prior)
            prior = prior.previous
        return chain

    def _inherited_charge(self, key: tuple[str, object]) -> tuple[int | None, int, int]:
        chain = self._ancestors()
        size = next((prior.inputs[key] for prior in chain if key in prior.inputs), None)
        rows = sum(prior._new_rows for prior in chain)
        return size, rows, sum(prior._new_bytes for prior in chain)

    def member_rows(self) -> tuple[tuple[str, str, int, tuple[str, ...]], ...]:
        return tuple(
            sorted(
                (
                    table,
                    str(identifier),
                    size,
                    tuple(sorted(self.memberships.get((table, identifier), ()))),
                )
                for (table, identifier), size in self.inputs.items()
            )
        )

    def admission_credit(self, table: str) -> tuple[dict[object, tuple[bool, int]], int, int]:
        """Rows already charged and the remaining room for new inputs.

        Count as add does: every ancestor's credit (the nearest charge wins) and each
        ledger's own new rows and bytes, so an input re-reserved down the chain counts once.
        Two ledgers of the chain that charged one identity with different byte counts
        refuse here, before any statement is issued.
        """
        chain = self._ancestors()
        credit: dict[object, tuple[bool, int]] = {}
        for ledger in (*reversed(chain), self):
            for (name, identifier), size in ledger.inputs.items():
                if name != table:
                    continue
                if identifier in credit and credit[identifier][1] != size:
                    raise DailyInputLimit(_INCONSISTENT_INPUT_SIZE)
                credit[identifier] = (ledger is self, size)
        rows = self.max_rows - self._new_rows - sum(prior._new_rows for prior in chain)
        size = self.max_bytes - self._new_bytes - sum(prior._new_bytes for prior in chain)
        return credit, rows, size

    def commit(self) -> None:
        if self.previous is not None:
            for (table, identifier), size in self.inputs.items():
                self.previous.add(table, identifier, size)
                if scopes := self.memberships.get((table, identifier)):
                    self.previous.memberships.setdefault((table, identifier), set()).update(scopes)
            for (table, identifier), size in self._encodings.items():
                self.previous.add_encoding(table, identifier, size)

    @contextmanager
    def atomic(self):
        """Keep the caller's prior budget and publish this batch only on admission."""
        staged = copy(self)
        staged.inputs = self.inputs.copy()
        staged._encodings = self._encodings.copy()
        staged.memberships = {item: scopes.copy() for item, scopes in self.memberships.items()}
        yield staged
        self.inputs = staged.inputs
        self._encodings = staged._encodings
        self.memberships = staged.memberships
        self.size = staged.size
        self._new_rows = staged._new_rows
        self._new_bytes = staged._new_bytes

    async def preflight(self, session: AsyncSession, query: Select) -> None:
        # The cursor carries only identities and byte lengths, before any body is decoded.
        rows = await session.stream(query.order_by(None), execution_options={"yield_per": 1000})
        try:
            async for table, identifier, size, *scopes in rows:
                if identifier is not None:
                    self.add(table, identifier, size, scope=scopes[0] if scopes else None)
        finally:
            await rows.close()


def daily_input_row(
    session: AsyncSession,
    table: str,
    identifier: SQLColumnExpression[Any],
    *payload: SQLColumnExpression[Any],
):
    size = func.coalesce(text_bytes(session, identifier), 0)
    for value in payload:
        size = size + func.coalesce(text_bytes(session, value), 0)
    return select(literal(table), identifier, size)


@dataclass(frozen=True)
class PreparedDayInputs:
    members: dict[tuple[str, str], list[tuple[str, object, int]]] = field(default_factory=dict)

    def occupied(self, family: str, metric: str) -> bool:
        return (family, metric) in self.members

    def charge(self, budget: DailyInputBudget, family: str, metric: str) -> None:
        for table, identifier, size in self.members.get((family, metric), ()):
            budget.add(table, identifier, size)


@dataclass
class DailyInputPreparation:
    days: dict[date, PreparedDayInputs]
    count: int = 0

    async def collect(self, session: AsyncSession, query: Select) -> bool:
        rows = await session.stream(query, execution_options={"yield_per": 1000})
        try:
            async for table, identifier, size, day, family, metric in rows:
                if self.count == 4096:
                    return False
                self.days[day].members.setdefault((family, metric), []).append(
                    (table, identifier, size)
                )
                self.count += 1
        finally:
            await rows.close()
        return True


class SummaryInputsChanged(Exception):
    """A reserved physical summary no longer belongs to the candidate union."""


@dataclass(frozen=True, slots=True)
class CapturedSummary:
    data_type: str
    google_data_point_id: str
    source_start_time: datetime | None
    source_end_time: datetime | None
    source_timezone: str | None
    ordinal: int
    civil_day: date
    id: UUID
    payload_hash: str
    record: dict
    payload: dict


@dataclass
class SummaryCapture:
    pending: set[tuple[str, object, int, str]]
    rows: list[CapturedSummary] = field(default_factory=list)
    complete: bool = False

    def fork(self) -> "SummaryCapture":
        return SummaryCapture(self.pending.copy(), self.rows.copy(), self.complete)

    def adopt(self, staged: "SummaryCapture") -> None:
        self.pending, self.rows, self.complete = staged.pending, staged.rows, staged.complete


class PaidReplay(Protocol):
    """A request's paid daily inputs, already loaded and decoded once.

    Readers replaying from it restrict their metadata to the paid native IDs of a
    scope, never transfer a body and take each document from this memo. An ID paid
    for one day authorizes no other day."""

    def raw_ids(self, scope: str) -> tuple[UUID, ...]: ...

    def authorizes(self, day: date, scope: str, identifier: object) -> bool: ...

    def occurrences(self, scope: str, identifier: object) -> tuple[date, ...]: ...

    def paid_archives(self) -> frozenset[str]: ...

    def admitted(self, day: date, scope: str) -> bool:
        """Whether this window paid for the occurrence (an empty payment included)."""
        ...

    def document(self, identifier: UUID) -> dict: ...

    def ids(self, scope: str, table: str) -> tuple[UUID | int, ...]:
        """Native keys of ``table`` paid for ``scope`` on any window date."""
        ...

    def require(self, day: date, scope: str, table: str, identifier: object) -> None:
        """Refuse a row read for a date that did not pay for it there."""
        ...

    def refuse(self) -> NoReturn:
        """The window changed under the plan: an input the read needs was not paid."""
        ...

    def candidate_runs(self, archive: str) -> tuple[tuple[tuple[date, ...], tuple[str, ...]], ...]:
        """Maximal runs of consecutive dates with the direct metrics paid (or checked
        empty) on each."""
        ...

    def discovery_archives(self) -> frozenset[str]:
        """Archives whose current candidates must be compared before any direct read:
        every paid archive and every one with a checked-empty occurrence to prove."""
        ...

    def prefetched(self, name: str, statement: Any) -> Any:
        """The rows of ``statement`` when this request already received them as one arm
        of an earlier statement (an iterable, closable cursor stand-in); ``None`` when the
        reader must execute it. A different statement under the same name refuses."""
        ...

    def candidate_room(
        self, archive: str, metrics: Collection[str], dates: Collection[date]
    ) -> tuple[int, int]: ...

    def compare_candidates(
        self,
        archive: str,
        metrics: Collection[str],
        found: tuple[tuple[str, str, int, tuple[str, ...]], ...] | None,
        dates: Collection[date],
    ) -> None:
        """Refuse unless a direct archive's current candidates equal its payment."""
        ...


class ReplayPlan(PaidReplay, Protocol):
    """A window plan the scientific producer replays: its paid memo, dates and zone, and
    whether sleep timelines are built (a sleep action) or only totals and flags."""

    @property
    def dates(self) -> tuple[date, ...]: ...

    @property
    def timezone(self) -> str: ...

    @property
    def timeline(self) -> bool: ...


@dataclass
class ArchiveTrace:
    """Retain only evidence needed to identify any winner from this archive."""

    scalars: dict[tuple[date, str, str], InputEvidence] = field(default_factory=dict)
    sleeps: dict[tuple[date, str], list[SleepInput]] = field(default_factory=dict)
    daily_sleep_ids: dict[tuple[date, str], list[str | None]] | None = None
    budget: DailyInputBudget | None = None
    decoded_summaries: dict[tuple[date, str, str], int] | None = None
    undivided_steps: set[date] = field(default_factory=set)
    dashboard_step_packets: bool = False
    wake_ranges: tuple[tuple[datetime, datetime], ...] = ()
    builder: AdmissionBuilder | None = field(default=None, kw_only=True, repr=False)
    summary_capture: SummaryCapture | None = field(default=None, kw_only=True, repr=False)
    paid: PaidReplay | None = field(default=None, kw_only=True, repr=False)

    @contextmanager
    def atomic(self):
        """Publish evidence and budget together after a mixed archive read."""
        staged = copy(self)
        if self.builder is not None:
            staged.builder = self.builder.fork()
        if self.summary_capture is not None:
            staged.summary_capture = self.summary_capture.fork()
        staged.scalars = self.scalars.copy()
        staged.sleeps = {key: items.copy() for key, items in self.sleeps.items()}
        staged.undivided_steps = self.undivided_steps.copy()
        if self.daily_sleep_ids is not None:
            staged.daily_sleep_ids = {key: ids.copy() for key, ids in self.daily_sleep_ids.items()}
        if self.decoded_summaries is not None:
            staged.decoded_summaries = self.decoded_summaries.copy()
        if self.budget is None:
            yield staged
        else:
            with self.budget.atomic() as budget:
                staged.budget = budget
                yield staged
        if self.builder is not None and staged.builder is not None:
            self.builder.adopt(staged.builder)
        if self.summary_capture is not None and staged.summary_capture is not None:
            self.summary_capture.adopt(staged.summary_capture)
        self.scalars.update(staged.scalars)
        self.sleeps.update(staged.sleeps)
        self.undivided_steps.update(staged.undivided_steps)
        if self.daily_sleep_ids is not None and staged.daily_sleep_ids is not None:
            self.daily_sleep_ids.update(staged.daily_sleep_ids)
        if self.decoded_summaries is not None and staged.decoded_summaries is not None:
            self.decoded_summaries.update(staged.decoded_summaries)

    def add_sleep(self, day: date, source: str, item: SleepInput) -> None:
        key = day, source
        if self.daily_sleep_ids is not None:
            self.daily_sleep_ids.setdefault(key, []).extend(item.evidence.ids or (None,))
        group = self.sleeps.setdefault(key, [])
        # One extra row proves a winning group exceeds the delivery limit. The
        # reader still evaluates all its inputs, including day-invalidating ones.
        if len(group) <= MAX_SLEEP_SESSIONS:
            group.append(item)


def evidence_summary(ids: tuple[str, ...]) -> dict:
    evidence = evidence_for(ids)
    return {
        "ids": evidence.ids,
        "count": evidence.count,
        "digest": evidence.digest,
        "complete": evidence.complete,
    }
