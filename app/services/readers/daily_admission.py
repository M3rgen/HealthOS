"""Request-local decisions over native archive terms and resolved daily cells."""

from collections.abc import Callable, Collection, Iterable, Mapping
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from types import MappingProxyType
from typing import Literal, cast

from app.core.daily_validity import publish_ratio
from app.core.plugin_health_contract import MEASURES, HealthMetric

type Exact = Decimal | Fraction
type Span = tuple[datetime, datetime]
type Basis = Literal["scientific", "projected", "selected", "intraday"]
type Family = Literal["summary", "steps", "sleep"]
type Wire = Mapping[str, object]


@dataclass(frozen=True, slots=True)
class StreamKey:
    day: date
    timezone: str
    provider: str
    metric: str
    source: str
    definition: str
    time_basis: str
    unit: str
    method_version: str


@dataclass(frozen=True, slots=True)
class Origin:
    table: str
    identifier: str
    version: str
    record: str
    witness: str


def logical_key(origin: Origin) -> tuple[str, bool, str, str, str]:
    """An origin's stable logical provenance: its point record, then a raw version (a
    content digest) before a local projection, then the table. A projection's version is
    its own witness, which embeds a local row ID; that witness separates only origins
    that are otherwise indistinguishable, so no primary follows a UUID or row rank."""
    local = origin.version == origin.witness
    return (origin.record, local, "" if local else origin.version, origin.table, origin.witness)


def logical_order(origins: Iterable[Origin]) -> tuple[Origin, ...]:
    """Distinct origins in stable logical order; element zero is the primary."""
    return tuple(sorted(set(origins), key=logical_key))


@dataclass(frozen=True, slots=True)
class TermKey:
    origin: Origin
    field: str
    method: str
    ordinal: int


@dataclass(frozen=True, slots=True)
class CellKey:
    day: date
    timezone: str
    provider: str
    metric: str
    native_source: str
    definition: str
    method_version: str


@dataclass(frozen=True, slots=True)
class Member:
    key: TermKey
    family: Family
    operand: Exact
    source_operand: Exact
    span: Span | None
    clipped: Span | None
    origins: tuple[Origin, ...]
    scientific: bool
    projected: CellKey | None
    selected: CellKey | None
    intraday: bool
    assumptions: tuple[str, ...]
    details: Wire
    observation: Wire


@dataclass(frozen=True, slots=True)
class Diagnostic:
    key: TermKey
    reasons: tuple[str, ...]
    observation: Wire
    details: Wire
    basis: Basis


@dataclass(frozen=True, slots=True)
class DailyAdmission:
    key: StreamKey
    source_metadata: object
    measurement_metadata: object
    order: tuple[TermKey, ...]
    members: tuple[Member, ...]
    diagnostics: tuple[Diagnostic, ...]


@dataclass(frozen=True, slots=True)
class Reduction:
    members: tuple[Member, ...]
    diagnostics: tuple[Diagnostic, ...]
    exact: Exact | None
    value: int | float | None
    reasons: tuple[str, ...]
    witnesses: tuple[str, ...]
    spans: tuple[Span, ...]
    comparable: bool
    observation_count: int
    signatures: tuple[tuple[str, str], ...]
    display_reasons: tuple[str, ...]


type Link = tuple[StreamKey, TermKey]
type Slice = tuple[StreamKey | CellKey, Basis, str | None]
type Total = tuple[Exact | None, int | float | None, tuple[str, ...]]
type Fold = Callable[[tuple[Member, ...]], Total]


@dataclass(frozen=True, slots=True)
class ScalarClaim:
    cell: CellKey
    witness: str
    field: str
    operand: Decimal


def _scalar_scope(cell: CellKey) -> tuple[date, str, str, str, str]:
    return cell.day, cell.timezone, cell.provider, cell.metric, cell.native_source


@dataclass(frozen=True, slots=True)
class NativeMeasurement:
    exact: Exact
    field: str
    origins: tuple[Origin, ...]


@dataclass(frozen=True, slots=True)
class PublishedCell:
    key: CellKey
    exact: Exact
    value: int | float
    time_basis: str
    field: str


@dataclass(frozen=True, slots=True)
class AdmissionBook:
    streams: Mapping[StreamKey, DailyAdmission]
    cells: Mapping[CellKey, tuple[Link, ...]]
    winners: Mapping[tuple[date, str], CellKey]
    reductions: Mapping[Slice, Reduction]


def admission_for(
    book: AdmissionBook, key: StreamKey | CellKey, basis: Basis, method: str | None = None
) -> Reduction:
    return book.reductions[key, basis, method]


def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _wire(value: Wire) -> Wire:
    return MappingProxyType({key: _freeze(item) for key, item in value.items()})


@dataclass
class _Stream:
    metadata: tuple[object, object] = (None, None)
    order: dict[TermKey, None] = field(default_factory=dict)
    scientific_order: dict[TermKey, None] = field(default_factory=dict)
    members: dict[TermKey, Member] = field(default_factory=dict)
    diagnostics: dict[tuple[TermKey, Basis], Diagnostic] = field(default_factory=dict)

    def fork(self) -> "_Stream":
        return _Stream(
            self.metadata,
            self.order.copy(),
            self.scientific_order.copy(),
            self.members.copy(),
            self.diagnostics.copy(),
        )


def _merge_member(previous: Member, term: Member) -> Member:
    if (
        previous.operand,
        previous.source_operand,
        previous.span,
        previous.clipped,
        previous.origins,
    ) != (term.operand, term.source_operand, term.span, term.clipped, term.origins):
        raise ValueError("inconsistent_admission_term")
    scientific = term if term.scientific else previous
    return replace(scientific, intraday=previous.intraday or term.intraday)


def _member_total(members: tuple[Member, ...]) -> Total:
    if not members:
        return None, None, ("no_value",)
    first = members[0]
    if first.family == "summary":
        if any(member.operand != first.operand for member in members):
            return None, None, ("conflicting_values",)
        return first.operand, publish_ratio(Fraction(first.operand)), ()
    right = None
    for start, end in sorted(member.clipped for member in members if member.clipped is not None):
        if right is not None and start < right:
            return None, None, ("overlapping_intervals",)
        right = end
    total = sum((Fraction(member.operand) for member in members), Fraction())
    value = publish_ratio(total)
    return total, value, ("numeric_overflow:daily_total",) if value is None else ()


def _reduce(
    key: StreamKey | CellKey,
    members: tuple[Member, ...],
    diagnostics: tuple[Diagnostic, ...],
    *,
    fold: Fold = _member_total,
    mixed: bool = False,
) -> Reduction:
    if not members:
        exact, value, reasons = None, None, ("no_value",)
    elif mixed:
        exact, value, reasons = None, None, ("mixed_interval_methods_not_aggregated",)
    else:
        exact, value, reasons = fold(members)
    proofs = {origin.witness for member in members for origin in member.origins if origin.witness}
    spans = tuple(member.clipped for member in members if member.clipped is not None)
    signatures = {(key.definition, member.key.method) for member in members}
    display = {*reasons, *(code for term in diagnostics for code in term.reasons)}
    return Reduction(
        members,
        diagnostics,
        exact,
        value,
        reasons,
        tuple(sorted(proofs)),
        spans,
        value is not None and not reasons,
        len(members),
        tuple(sorted(signatures)),
        tuple(sorted(display)),
    )


class AdmissionBuilder:
    """Stage membership separately from observations and publish only sealed decisions."""

    def __init__(self) -> None:
        self._streams: dict[StreamKey, _Stream] = {}
        self._cells: dict[CellKey, dict[Link, None]] = {}
        self._winners: dict[tuple[date, str], CellKey] = {}
        self._origins: dict[tuple[str, str], Origin] = {}
        self._folds: dict[StreamKey | CellKey, Fold] = {}
        self._scalar_claims: dict[tuple[date, str, str, str, str], ScalarClaim] = {}
        self._scalar_witnesses: dict[tuple[date, str, str], ScalarClaim] = {}
        self._record: AdmissionBook | None = None

    def fork(self, days: Collection[date] | None = None) -> "AdmissionBuilder":
        """A staged copy; ``days``: only those civil days' streams, cells, winners, folds
        and scalar claims (a batch of a longer window), the origins whole."""
        staged = copy(self)

        def kept(day: date) -> bool:
            return days is None or day in days

        staged._streams = {
            key: stream.fork() for key, stream in self._streams.items() if kept(key.day)
        }
        staged._cells = {key: links.copy() for key, links in self._cells.items() if kept(key.day)}
        staged._winners = {key: cell for key, cell in self._winners.items() if kept(key[0])}
        staged._origins = self._origins.copy()
        staged._folds = {key: fold for key, fold in self._folds.items() if kept(key.day)}
        staged._scalar_claims = {
            key: claim for key, claim in self._scalar_claims.items() if kept(key[0])
        }
        staged._scalar_witnesses = {
            key: claim for key, claim in self._scalar_witnesses.items() if kept(key[0])
        }
        return staged

    def adopt(self, staged: "AdmissionBuilder") -> None:
        self._streams = staged._streams
        self._cells = staged._cells
        self._winners = staged._winners
        self._origins = staged._origins
        self._folds = staged._folds
        self._scalar_claims = staged._scalar_claims
        self._scalar_witnesses = staged._scalar_witnesses

    def describe(
        self, key: StreamKey, source_metadata: object, measurement_metadata: object
    ) -> None:
        self._streams.setdefault(key, _Stream()).metadata = (
            _freeze(source_metadata),
            _freeze(measurement_metadata),
        )

    def use_fold(self, key: StreamKey | CellKey, fold: Fold) -> None:
        self._folds[key] = fold

    def offer(self, key: StreamKey, term: Member | Diagnostic) -> None:
        origins = term.origins if isinstance(term, Member) else ()
        self._register_origins((term.key.origin, *origins))
        stream = self._streams.setdefault(key, _Stream())
        stream.order.setdefault(term.key, None)
        scientific = term.scientific if isinstance(term, Member) else term.basis == "scientific"
        if scientific:
            stream.scientific_order.setdefault(term.key, None)
        term = replace(term, observation=_wire(term.observation), details=_wire(term.details))
        if isinstance(term, Diagnostic):
            if stream.diagnostics.setdefault((term.key, term.basis), term) != term:
                raise ValueError("inconsistent_admission_diagnostic")
            return
        if term.selected is not None or term.projected is not None:
            raise ValueError("admission_links_must_be_explicit")
        previous = stream.members.get(term.key)
        stream.members[term.key] = _merge_member(previous, term) if previous is not None else term

    def _register_origins(self, origins: tuple[Origin, ...]) -> None:
        pending: dict[tuple[str, str], Origin] = {}
        for origin in origins:
            key = origin.table, origin.identifier
            previous = pending.get(key, self._origins.get(key))
            if previous is not None and previous != origin:
                raise ValueError("inconsistent_admission_origin")
            pending[key] = origin
        self._origins.update(pending)

    def link(self, cell: CellKey, key: StreamKey, term: TermKey) -> None:
        self._require_member(cell, key, term)
        self._cells.setdefault(cell, {}).setdefault((key, term), None)

    def replace_scalar(self, cell: CellKey, key: StreamKey, term: TermKey) -> None:
        self._require_member(cell, key, term)
        self._cells[cell] = {(key, term): None}

    def _require_member(self, cell: CellKey, key: StreamKey, term: TermKey) -> None:
        member = self._streams[key].members[term]
        if (
            (cell.day, cell.timezone, cell.provider, cell.metric)
            != (key.day, key.timezone, key.provider, key.metric)
            or not member.origins
            or any(not item.witness for item in member.origins)
        ):
            raise ValueError("invalid_admission_link")

    def stage_scalar(self, claim: ScalarClaim) -> None:
        scope = _scalar_scope(claim.cell)
        if previous := self._scalar_claims.get(scope):
            self._scalar_witnesses.pop(
                (previous.cell.day, previous.cell.timezone, previous.witness)
            )
        self._scalar_claims[scope] = claim
        self._scalar_witnesses[claim.cell.day, claim.cell.timezone, claim.witness] = claim

    def claim_scalar(self, day: date, timezone: str, witness: str) -> ScalarClaim | None:
        claim = self._scalar_witnesses.pop((day, timezone, witness), None)
        if claim is not None:
            self._scalar_claims.pop(_scalar_scope(claim.cell))
        return claim

    def select(self, cell: CellKey) -> None:
        if not self.contains(cell):
            raise ValueError("missing_admission_cell")
        scope = cell.day, cell.metric
        if self._winners.setdefault(scope, cell) != cell:
            raise ValueError("inconsistent_admission_winner")

    def record_aggregate(
        self,
        published: PublishedCell,
        origins: tuple[Origin, ...],
        *,
        sessions: tuple[Member, ...] = (),
    ) -> None:
        if not origins:
            return
        # The aggregate's primary is chosen here by logical provenance, whatever the order.
        origins = logical_order(origins)
        cell = published.key
        metric = cell.metric if cell.metric != "sleep_seconds" else "sleep_sessions"
        unit, _ = MEASURES[cast(HealthMetric, metric)]
        key = StreamKey(
            cell.day,
            cell.timezone,
            cell.provider,
            cell.metric,
            cell.native_source,
            cell.definition,
            published.time_basis,
            "%" if unit == "percent" else unit,
            cell.method_version,
        )
        aggregate = TermKey(origins[0], published.field, cell.method_version, 0)
        self.offer(
            key,
            Member(
                aggregate,
                "summary",
                published.exact,
                published.exact,
                None,
                None,
                origins,
                True,
                None,
                None,
                False,
                (),
                {},
                {"value": published.value},
            ),
        )
        for member in sessions:
            self.offer(key, member)
            self.link(cell, key, member.key)
        if not sessions:
            self.link(cell, key, aggregate)
        self.use_fold(cell, lambda _: (published.exact, published.value, ()))
        self.use_fold(key, lambda _: (published.exact, published.value, ()))

    def contains(self, cell: CellKey) -> bool:
        claim = self._scalar_claims.get(_scalar_scope(cell))
        return cell in self._cells or (claim is not None and claim.cell == cell)

    def projected(self, cell: CellKey) -> Reduction:
        members = tuple(self._streams[key].members[term] for key, term in self._cells[cell])
        return _reduce(cell, members, (), fold=self._folds.get(cell, _member_total))

    def stream(self, key: StreamKey) -> DailyAdmission:
        return self._seal_stream(key, self._streams[key], {})

    def require_scalar_claims_consumed(self) -> None:
        if self._scalar_claims:
            raise ValueError("unreconciled_admission_scalar")

    @property
    def sealed(self) -> AdmissionBook:
        """The independent record of the last seal: the same frozen terms and reductions in
        separate immutable indices, kept before the book was handed out. A book returned
        by ``seal`` is a claim that must equal it (``check_sealed``)."""
        if self._record is None:
            raise ValueError("admission_not_sealed")
        return self._record

    def seal(self) -> AdmissionBook:
        self.require_scalar_claims_consumed()
        projected = {link: cell for cell, links in self._cells.items() for link in links}
        streams = {
            key: self._seal_stream(key, item, projected) for key, item in self._streams.items()
        }
        cells = {key: tuple(links) for key, links in self._cells.items()}
        members = {
            (key, term.key): term for key, stream in streams.items() for term in stream.members
        }
        reductions: dict[Slice, Reduction] = {}
        for stream in streams.values():
            self._stream_reductions(stream, reductions)
        for key, links in cells.items():
            terms = tuple(members[link] for link in links)
            reduction = _reduce(key, terms, (), fold=self._folds.get(key, _member_total))
            reductions[key, "projected", None] = reduction
            if self._winners.get((key.day, key.metric)) == key:
                reductions[key, "selected", None] = reduction
        book = AdmissionBook(
            MappingProxyType(streams),
            MappingProxyType(cells),
            MappingProxyType(self._winners.copy()),
            MappingProxyType(reductions),
        )
        check_book(book)
        self._record = AdmissionBook(
            MappingProxyType(dict(streams)),
            MappingProxyType(dict(cells)),
            MappingProxyType(self._winners.copy()),
            MappingProxyType(dict(reductions)),
        )
        return book

    def _seal_stream(
        self, key: StreamKey, stream: _Stream, projected: Mapping[Link, CellKey]
    ) -> DailyAdmission:
        members = []
        winner = self._winners.get((key.day, key.metric))
        order = tuple(stream.scientific_order | stream.order)
        for link in order:
            term = stream.members.get(link)
            if term is not None:
                cell = projected.get((key, link))
                members.append(
                    replace(term, projected=cell, selected=cell if cell == winner else None)
                )
        return DailyAdmission(
            key, *stream.metadata, order, tuple(members), tuple(stream.diagnostics.values())
        )

    def _stream_reductions(self, stream: DailyAdmission, output: dict[Slice, Reduction]) -> None:
        key = stream.key
        for basis in ("scientific", "intraday"):
            members = tuple(term for term in stream.members if getattr(term, basis))
            diagnostics = tuple(term for term in stream.diagnostics if term.basis == basis)
            if basis == "intraday" and not (members or diagnostics):
                continue
            fold = self._folds.get(key, _member_total)
            output[key, basis, None] = _reduce(key, members, diagnostics, fold=fold)
            if basis == "scientific":
                mixed = (
                    bool(members)
                    and members[0].family != "summary"
                    and len({term.key.method for term in members}) > 1
                )
                for method, (terms, rejected) in _methods(members, diagnostics).items():
                    output[key, basis, method] = _reduce(
                        key, tuple(terms), tuple(rejected), fold=fold, mixed=mixed
                    )


def _methods(
    members: tuple[Member, ...], diagnostics: tuple[Diagnostic, ...]
) -> dict[str, tuple[list[Member], list[Diagnostic]]]:
    methods: dict[str, tuple[list[Member], list[Diagnostic]]] = {}
    for member in members:
        methods.setdefault(member.key.method, ([], []))[0].append(member)
    for diagnostic in diagnostics:
        methods.setdefault(diagnostic.key.method, ([], []))[1].append(diagnostic)
    return methods


class InconsistentBook(ValueError):
    """A book whose decisions do not hold both ways (or differ from its seal's record)."""


def _refuse(reason: str) -> None:
    raise InconsistentBook(reason)


def check_sealed(book: AdmissionBook, record: AdmissionBook) -> None:
    """A handed-out book equals its seal's independent record exactly: every stream with
    its ordered terms, every cell with its ordered links, every winner and every slice
    with its contents. Removing, adding, reordering or replacing any part is a mismatch."""
    for name in ("streams", "cells", "winners", "reductions"):
        found, expected = getattr(book, name), getattr(record, name)
        if list(found) != list(expected) or dict(found) != dict(expected):
            _refuse(f"sealed_{name}_changed")
    check_book(book)


def _expected_slices(book: AdmissionBook) -> set[Slice]:
    slices: set[Slice] = set()
    for key, stream in book.streams.items():
        scientific = [term.key.method for term in stream.members if term.scientific]
        scientific += [term.key.method for term in stream.diagnostics if term.basis == "scientific"]
        slices.add((key, "scientific", None))
        slices.update((key, "scientific", method) for method in scientific)
        if any(term.intraday for term in stream.members) or any(
            term.basis == "intraday" for term in stream.diagnostics
        ):
            slices.add((key, "intraday", None))
    slices.update((cell, "projected", None) for cell in book.cells)
    slices.update((cell, "selected", None) for cell in book.winners.values())
    return slices


def check_book(book: AdmissionBook) -> None:
    """Both directions of every sealed decision: stream <-> ordered term keys, cell <->
    nonempty ordered links <-> projected terms, winner <-> cell <-> selected terms, and
    the complete expected slice key set with each slice's own terms."""
    by_link = {
        (key, term.key): term for key, stream in book.streams.items() for term in stream.members
    }
    projected = _check_cells(book, by_link)
    _check_streams(book, projected)
    _check_slices(book, by_link)


def _check_cells(book: AdmissionBook, by_link: Mapping[Link, Member]) -> dict[Link, CellKey]:
    projected: dict[Link, CellKey] = {}
    for cell, links in book.cells.items():
        if not links or len(set(links)) != len(links):
            _refuse("hollow_or_repeated_cell")
        for key, term in links:
            scope = key.day, key.timezone, key.provider, key.metric
            if (key, term) not in by_link or scope != (
                cell.day,
                cell.timezone,
                cell.provider,
                cell.metric,
            ):
                _refuse("cell_link_without_stream")
            if (key, term) in projected:
                _refuse("term_in_two_cells")
            projected[key, term] = cell
    for (day, metric), cell in book.winners.items():
        if cell not in book.cells or (cell.day, cell.metric) != (day, metric):
            _refuse("winner_without_cell")
    return projected


def _check_streams(book: AdmissionBook, projected: Mapping[Link, CellKey]) -> None:
    linked = 0
    for key, stream in book.streams.items():
        keys = [term.key for term in stream.members]
        diagnostics = {term.key for term in stream.diagnostics}
        if stream.key != key or len(set(keys)) != len(keys):
            _refuse("stream_terms_changed")
        if set(stream.order) != set(keys) | diagnostics:
            _refuse("stream_order_changed")
        winner = book.winners.get((key.day, key.metric))
        for term in stream.members:
            cell = projected.get((key, term.key))
            if term.projected != cell or term.selected != (
                cell if cell is not None and cell == winner else None
            ):
                _refuse("projected_term_changed")
            linked += cell is not None
    if linked != len(projected):
        _refuse("cell_link_without_term")


def _check_slices(book: AdmissionBook, by_link: Mapping[Link, Member]) -> None:
    if set(book.reductions) != _expected_slices(book):
        _refuse("slices_changed")
    for (key, basis, method), reduction in book.reductions.items():
        if isinstance(key, CellKey):
            if reduction.members != tuple(by_link[link] for link in book.cells[key]):
                _refuse("cell_slice_changed")
            continue
        stream = book.streams[key]
        members = tuple(
            term
            for term in stream.members
            if getattr(term, basis) and (method is None or term.key.method == method)
        )
        diagnostics = tuple(
            term
            for term in stream.diagnostics
            if term.basis == basis and (method is None or term.key.method == method)
        )
        if reduction.members != members or reduction.diagnostics != diagnostics:
            _refuse("stream_slice_changed")
