"""One publication gate for every daily-derived consumer.

Nothing reaches the wire except through the seal. A request's plan freezes what it asked
for; its replay seals one book per day (and keeps an independent record of that seal);
the cached card is only a claim. ``publish`` checks, after the last mutable handoff and
before any consumer reads anything:

* the occurrences, both ways: requested = completed + refused, completed = paid +
  checked empty, every refusal with its own reason;
* each handed-out book against its seal's record, and every book's decisions both ways
  (stream <-> terms, cell <-> nonempty links <-> projected terms, winner <-> cell);
* the claims against the replay: every Google stream of a requested, unrefused scope as
  a bijection with its sealed stream and terms, every direct stream with its own sealed
  cell, every selected cell whole (a refused provider removes only its own claims), and
  the selected sleep group whole.

It alone constructs a ``Publication``: the verified day by day decisions consumers render
from. A mismatch is a typed refusal of the whole read (``inputs_changed_retry``, or
``stale_cursor`` on a continuation); a wrong local selected cell of an intact seal is
withdrawn (value-free) for that selection only.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import date
from json import dumps
from types import MappingProxyType
from typing import Any

from pydantic import ValidationError

from app.core.providers import GOOGLE
from app.services import readers as boundary

from .canonical_types import CandidateStream
from .daily_replay import ReplayedWindow, WindowPlan
from .interpretation_data import Group
from .interpretation_inputs import BudgetError

UNVERIFIED = "selected_evidence_unavailable"
BUDGET = "input_budget_exceeded"


class PublicationMismatch(BudgetError):
    """The seal, its occurrences or a claim did not hold: the whole read refuses."""

    def __init__(self, reason: str) -> None:
        super().__init__("inputs_changed_retry")
        self.reason = reason


class TransferRefused(BudgetError):
    """A streamed day the read's own ledger refused: over budget, not changed (no retry
    heals it)."""

    def __init__(self) -> None:
        super().__init__(BUDGET)


_GATE = object()


@dataclass(frozen=True)
class PublishedDay:
    """One promised day as the gate verified it: the sealed book, the replay's own Google
    streams, and every requested stream of the card with its sealed decisions (Google:
    observation and term pairs and the stream key; direct: its owning cell and spans)."""

    book: boundary.AdmissionBook
    outward: Mapping[tuple[str, str, str], Group]
    streams: tuple[Group, ...]
    timeline: bool = True


@dataclass(frozen=True)
class Publication:
    """A request's verified decision. Only ``publish`` constructs one."""

    plan: WindowPlan
    window: ReplayedWindow
    days: Mapping[date, PublishedDay]
    # Days whose cached selected sleep group differs from the replay's own (withdrawn).
    sleep_withdrawn: frozenset[date] = frozenset()
    gate: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.gate is not _GATE:
            raise TypeError("a publication is constructed only by the publication gate")


def publish(
    plan: WindowPlan,
    window: ReplayedWindow,
    card: dict,
    *,
    selected: bool,
    sleep: bool = False,
) -> Publication:
    """The single gate. ``card``: the request-local cached days (a withdrawn selected
    cell is rewritten there, value-free); ``selected``: a selected-context read (cells,
    direct streams and their claims exist); ``sleep``: the read publishes selected sleep
    groups."""
    check_occurrences(plan, window)
    check_seals(plan, window)
    check_winners(plan, window)
    withdrawn: set[date] = set()
    days = {}
    items = {item["date"]: item for item in card.get("days", ())}
    for day in plan.dates:
        item = items.get(day.isoformat())
        result = item.get("result") if item is not None else None
        staged = day in plan.wake_ranges
        if result and item is not None and item.get("state") == "current" and selected:
            _verify_cells(result, day, plan, window)
            if not staged:
                _verify_direct(result, day, plan, window)
            if sleep and not _verify_sleep(result, window.selected_outward.get(day, {})):
                withdrawn.add(day)
        book, outward = window.books[day], window.outward[day]
        streams = () if staged or not result else _verify_streams(result, day, plan, window)
        days[day] = PublishedDay(book, outward, streams, plan.timeline)
    return Publication(plan, window, MappingProxyType(days), frozenset(withdrawn), gate=_GATE)


# The daily transfer: the same gate, one streamed day at a time -------------------------


@dataclass(frozen=True)
class TransferredDay:
    """One streamed day as the gate verified it: its card result (equal, whole, to this
    request's own production) and the aligned member count vector of its streams
    (``None``: a stream whose count the window refused). Only ``transfer_day`` constructs
    one."""

    result: Mapping[str, Any]
    counts: tuple[int | None, ...]
    gate: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.gate is not _GATE:
            raise TypeError("a transferred day is constructed only by the publication gate")

    def wire(self) -> dict:
        """A fresh JSON copy of the verified result, in its cached spelling and order."""
        return _thawed(self.result)


def check_window(plan: WindowPlan, window: ReplayedWindow) -> None:
    """A streamed window's own checks, once, before its first day: the occurrences both
    ways, every book against its seal record, every replayed winner sealed."""
    check_occurrences(plan, window)
    check_seals(plan, window)
    check_winners(plan, window)


def build_refusals(plan: WindowPlan, day: date) -> frozenset[str]:
    """The scopes a day's own build refused (a value refusal); the window's own refusals
    of paid occurrences withhold a count only."""
    return frozenset(
        scope
        for found, scope in plan.skipped
        if found == day and (found, scope) not in plan.window_refused
    )


@dataclass(frozen=True)
class DayProduction:
    """A day as this request produced it: the result its build would cache, the ordered
    member count of each of its streams (``None``: a count the window refused) and each
    Google stream's sealed key, in the same order (``None`` for the others)."""

    result: Mapping[str, Any]
    counts: tuple[int | None, ...]
    keys: tuple[boundary.StreamKey | None, ...]


def produced_counts(
    result: dict, day: date, plan: WindowPlan, window: ReplayedWindow
) -> tuple[tuple[int | None, ...], tuple[boundary.StreamKey | None, ...]]:
    """A produced day's count vector, from its sealed book: each Google stream is a
    bijection with its sealed stream (its scientific members counted), each direct
    stream owned by exactly one sealed cell (one aggregate observation)."""
    verified = _verify_streams(result, day, plan, window)
    refused = refused_scopes(plan, day)
    counts: list[int | None] = []
    keys: list[boundary.StreamKey | None] = []
    for group in verified:
        scope = f"{str(group.get('provider', GOOGLE)).lower()}.{group['metric']}"
        if scope in refused:
            counts.append(None)
            keys.append(None)
        elif group.get("provider", GOOGLE) == GOOGLE:
            counts.append(len(group["members"]))
            keys.append(group["stream_key"])
        else:
            counts.append(len(group["observations"]))
            keys.append(None)
    return tuple(counts), tuple(keys)


def transfer_day(
    plan: WindowPlan,
    item: Mapping[str, Any],
    production: DayProduction,
    counted: Mapping[boundary.StreamKey, int],
) -> TransferredDay:
    """A current cached day is a claim: it is transferred only when it equals, whole and
    in order (value spelling, key sets, losers, reasons, roles, proofs, sessions, manual
    entries and group cardinality), this request's own production of the day. The count
    vector is the production's, and each Google stream's count must equal the count arm's
    for the same sealed key: every key once, nothing more."""
    day = date.fromisoformat(item["date"])
    result = item.get("result")
    if not isinstance(result, dict):
        raise PublicationMismatch("transfer_without_result")
    for scope in sorted(_window_refused(plan, day)):
        if scope.startswith("google."):
            # A refused paid Google occurrence has no production here to prove it: the
            # day is over this read's budget (a direct one is proven by the live read).
            raise TransferRefused()
    if _canonical(result) != _canonical(production.result):
        raise PublicationMismatch("transfer_differs")
    if len(production.counts) != len(result["streams"]) or len(production.keys) != len(
        production.counts
    ):
        raise PublicationMismatch("transfer_count_vector")
    keyed = [
        (key, count) for key, count in zip(production.keys, production.counts, strict=True) if key
    ]
    if {key for key, _ in keyed} != set(counted) or len(keyed) != len(counted):
        raise PublicationMismatch("transfer_count_arm")
    if any(counted[key] != count for key, count in keyed):
        raise PublicationMismatch("transfer_count_arm")
    return TransferredDay(_frozen(result), production.counts, gate=_GATE)


def _window_refused(plan: WindowPlan, day: date) -> frozenset[str]:
    return frozenset(scope for found, scope in plan.window_refused if found == day)


def _canonical(value: object) -> str:
    """Exact key sets, positional sequences and scalar spelling (an integer is not its
    float, a boolean is not its number); key order alone is free."""
    return dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def _thawed(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thawed(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thawed(item) for item in value]
    return value


def _frozen(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _frozen(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return tuple(_frozen(item) for item in value)
    return value


# Occurrences ---------------------------------------------------------------------------


def check_occurrences(plan: WindowPlan, window: ReplayedWindow) -> None:
    """requested = completed + refused (disjoint), completed = paid + checked empty, and
    every refusal keeps the plan's own reason. Nothing is inferred from absence."""
    completed, refused = set(window.completed), dict(window.refused)
    daily = {o for o in plan.paid if not o[1].startswith("manual.")}
    if completed & set(refused):
        raise PublicationMismatch("completed_and_refused")
    requested = {o for o in plan.requested}
    if (completed | {o for o in refused if not o[1].startswith("manual.")}) != requested:
        raise PublicationMismatch("occurrences_not_accounted")
    if completed != daily | set(plan.checked_empty):
        raise PublicationMismatch("completion_not_paid_or_checked")
    if refused != dict(plan.skipped):
        raise PublicationMismatch("refusal_changed")


# Seals ---------------------------------------------------------------------------------


def check_seals(plan: WindowPlan, window: ReplayedWindow) -> None:
    """One book per planned date, each equal to its seal's record (and so with its
    decisions holding both ways); a staged exceptional book likewise."""
    if set(window.books) != set(plan.dates) or not set(plan.dates) <= set(window.outward):
        raise PublicationMismatch("book_missing")
    try:
        for day in plan.dates:
            record = plan.seals.get(day)
            if record is None:
                raise PublicationMismatch("seal_record_missing")
            boundary.daily_admission.check_sealed(window.books[day], record)
        for day, book in window.exceptional.items():
            record = plan.seals.get((day, "staged"))
            if record is None:
                raise PublicationMismatch("seal_record_missing")
            boundary.daily_admission.check_sealed(book, record)
    except boundary.daily_admission.InconsistentBook as error:
        raise PublicationMismatch(str(error)) from None


def check_winners(plan: WindowPlan, window: ReplayedWindow) -> None:
    """Every Google stream the replay spelled has its sealed stream, and every selected
    winner the replay published has its sealed winner (a staged date's selected sleep in
    its exceptional book)."""
    for day in plan.dates:
        book = window.books[day]
        if not set(window.outward[day]) <= set(scientific_google(book)):
            raise PublicationMismatch("outward_stream_unsealed")
        replayed = window.selected_outward.get(day, {}).get("selected", {})
        for metric, cell in replayed.items():
            if cell.get("selected") is None:
                continue
            owner = book
            if metric == "sleep_seconds" and day in window.exceptional:
                owner = window.exceptional[day]
            if (day, metric) not in owner.winners:
                raise PublicationMismatch("winner_unsealed")


# Streams -------------------------------------------------------------------------------


def _identity(observation: Mapping[str, Any]) -> tuple[str, object]:
    return observation["record"], observation.get("field")


def scientific_google(
    book: boundary.AdmissionBook,
) -> dict[tuple[str, str, str], tuple[boundary.StreamKey, dict[tuple[str, object], Any]]]:
    """Each Google scientific stream's sealed key and terms, by (metric, source,
    definition) and by the identity (record, field) of their outward observation."""
    found: dict = {}
    for key, stream in book.streams.items():
        if key.provider != GOOGLE:
            continue
        terms = {
            _identity(term.observation): term
            for term in (
                *(member for member in stream.members if member.scientific),
                *(term for term in stream.diagnostics if term.basis == "scientific"),
            )
        }
        if terms:
            identity = key.metric, key.source, key.definition
            if identity in found:
                raise PublicationMismatch("stream_identity_repeated")
            found[identity] = key, terms
    return found


def refused_scopes(plan: WindowPlan, day: date) -> frozenset[str]:
    """The (archive.metric) scopes refused on a day, by the build or the window."""
    return frozenset(scope for found, scope in plan.skipped if found == day)


def _requested(plan: WindowPlan, metric: str) -> bool:
    return plan.metrics is None or metric in plan.metrics


def observation_witnesses(observation: Mapping[str, Any]) -> tuple[str, ...]:
    members = observation.get("evidence_members")
    if members is not None:
        return tuple(members)
    identity = observation.get("evidence_id")
    return (identity,) if identity else ()


def _stored_spelling(stream: object) -> object:
    """A replayed Google stream as the card stores it: through the card's stream model
    (``CandidateStream``), the scalar spelling only; a stream the model refuses stays as
    it is (and so differs from any stored claim)."""
    if not isinstance(stream, dict):
        return stream
    try:
        return CandidateStream.model_validate(stream).model_dump(mode="json", exclude_unset=True)
    except ValidationError:
        return stream


def _claimed(group: Group, timeline: bool) -> Group:
    """A cached stream as its replay spells it: without a timeline (a baseline) a sleep
    stream is compared without its sleep detail object, every flag kept."""
    if timeline or group["metric"] != "sleep_seconds":
        return group
    return {name: value for name, value in group.items() if name != "sleep"}


def _verify_streams(
    result: dict, day: date, plan: WindowPlan, window: ReplayedWindow
) -> tuple[Group, ...]:
    """Every requested Google stream of an unrefused scope is a bijection with its sealed
    stream: equal to the replay's own spelling, each observation exactly one sealed term,
    every sealed stream claimed. Every direct stream is owned by exactly one sealed cell
    of its provider and metric with the same complete proof set."""
    book, outward = window.books[day], window.outward[day]
    refused = refused_scopes(plan, day)
    google = {
        identity: found
        for identity, found in scientific_google(book).items()
        if _requested(plan, identity[0])
    }
    verified: list[Group] = []
    owned: set[boundary.CellKey] = set()
    _check_order(result["streams"])
    for group in result["streams"]:
        metric = group["metric"]
        if not _requested(plan, metric):
            continue
        provider = group.get("provider", GOOGLE)
        if f"{provider.lower()}.{metric}" in refused:
            # A refused scope authorizes nothing: its cached stream is not read.
            verified.append({**group, "members": [], "sealed": [], "spans": ()})
            continue
        if provider != GOOGLE:
            cell = _owning_cell(group, book)
            if cell in owned:
                raise PublicationMismatch("direct_cell_owned_twice")
            owned.add(cell)
            spans = book.reductions[cell, "projected", None].spans
            members = group["observations"]
            verified.append(
                {**group, "members": members, "sealed": [], "spans": spans, "cell": cell}
            )
            continue
        identity = metric, group["source"], group["definition"]
        stream, terms = google.pop(identity, (None, None))
        # Type-exact against the replay in the stored spelling (the card's own model:
        # a clean stored sleep stream keeps ``known_seconds`` 0.0 where the replay has 0).
        if terms is None or not exact(
            _stored_spelling(outward.get(identity)), _claimed(group, plan.timeline)
        ):
            raise PublicationMismatch("google_stream_differs")
        terms = dict(terms)
        pairs = []
        for observation in group["observations"]:
            term = terms.pop(_identity(observation), None)
            if term is None:
                raise PublicationMismatch("observation_without_term")
            pairs.append((observation, term))
        if terms:
            raise PublicationMismatch("term_without_observation")
        members = [obs for obs, term in pairs if isinstance(term, boundary.Member)]
        spans = tuple(
            term.clipped
            for _, term in pairs
            if isinstance(term, boundary.Member) and term.clipped is not None
        )
        verified.append(
            {**group, "members": members, "sealed": pairs, "spans": spans, "stream_key": stream}
        )
    if any(f"google.{identity[0]}" not in refused for identity in google):
        raise PublicationMismatch("sealed_stream_unclaimed")
    return tuple(verified)


def _check_order(groups: list) -> None:
    """The producer's order: the Google streams by sorted (metric, source, definition),
    then the direct streams; a reordered or interleaved card is a changed claim."""
    google = [
        (group["metric"], group["source"], group["definition"])
        for group in groups
        if group.get("provider", GOOGLE) == GOOGLE
    ]
    providers = [group.get("provider", GOOGLE) == GOOGLE for group in groups]
    if google != sorted(google) or providers != sorted(providers, reverse=True):
        raise PublicationMismatch("stream_order_changed")


def _owning_cell(group: Group, book: boundary.AdmissionBook) -> boundary.CellKey:
    """The one sealed projected cell of a direct stream's provider and metric whose
    complete proof set is the stream's own."""
    members = {member for obs in group["observations"] for member in observation_witnesses(obs)}
    cells = [
        key
        for (key, basis, _), found in book.reductions.items()
        if basis == "projected"
        and isinstance(key, boundary.CellKey)
        and key.metric == group["metric"]
        and key.provider == group.get("provider")
        and set(found.witnesses) == members
    ]
    if len(cells) != 1:
        raise PublicationMismatch("direct_stream_without_cell")
    return cells[0]


# Selected claims -----------------------------------------------------------------------


def _archive(provider: object) -> str:
    return str(provider).lower()


def _without_refused(cell: Mapping[str, Any], refused: Collection[str]) -> dict | None:
    """A cached cell with a refused provider's own claims removed: its losing
    alternatives; ``None`` when the cached winner itself was refused."""
    winner = cell.get("selected")
    if winner is not None and _archive(winner.get("provider")) in refused:
        return None
    alternatives = [
        item
        for item in cell.get("alternatives") or ()
        if _archive(item.get("provider")) not in refused
    ]
    return {**cell, "alternatives": alternatives} if "alternatives" in cell else dict(cell)


def _alternative(cell: Mapping[str, Any]) -> dict:
    winner = cell["selected"]
    return {
        "source": winner["source"],
        "provider": winner["provider"],
        "value": cell["value"],
        "definition": cell["definition"],
    }


def _verify_cells(result: dict, day: date, plan: WindowPlan, window: ReplayedWindow) -> None:
    """Each requested cached selected cell equals the replay's own cell whole, with only
    the refused providers' claims removed from both sides. A refused cached winner is
    withheld (budget uncertainty), its remaining paid candidates compared in order with
    the replay's head and alternatives, never promoted. A differing claim is withdrawn
    value-free."""
    replayed = window.selected_outward.get(day)
    if replayed is None:
        raise PublicationMismatch("selection_not_replayed")
    staged = day in plan.wake_ranges
    cells = result.get("selected")
    if not isinstance(cells, dict) or not isinstance(replayed.get("selected"), dict):
        raise PublicationMismatch("selected_cells_malformed")
    requested = plan.metrics or replayed["selected"].keys()
    metrics = {"sleep_seconds"} if staged else set(requested) | set(cells)
    for metric in sorted(metrics):
        cell = cells.get(metric)
        if cell is None and (staged or metric in replayed["selected"]):
            # A requested cell the replay produced is missing from the stored card: the
            # card is not the build's (drift), never an absence.
            raise PublicationMismatch("selected_cell_missing")
        if cell is None:
            continue
        if not _cell_form(cell):
            raise PublicationMismatch("selected_cell_malformed")
        refused = {
            scope.partition(".")[0]
            for scope in refused_scopes(plan, day)
            if scope.partition(".")[2] == metric
        }
        expected = replayed["selected"].get(metric)
        if refused and expected is not None and expected.get("selected") is None:
            # The producer's own rule for a refused metric without a winner (``_content``).
            expected = expected | {"missing_reason": BUDGET}
        claim = _without_refused(cell, refused)
        if claim is None:
            if expected is None or expected.get("selected") is None:
                remaining = []
            else:
                remaining = [_alternative(expected), *(expected.get("alternatives") or ())]
            paid = [
                item
                for item in cell.get("alternatives") or ()
                if _archive(item.get("provider")) not in refused
            ]
            reason = BUDGET if exact(paid, remaining) else UNVERIFIED
            result["selected"][metric] = cell | {"value": None, "missing_reason": reason}
        elif not exact(claim, expected):
            result["selected"][metric] = cell | {"value": None, "missing_reason": UNVERIFIED}


def _cell_form(cell: object) -> bool:
    """A stored cell the gate can compare at all: a mapping whose winner is a mapping or
    null and whose alternatives (when kept) are mappings."""
    if not isinstance(cell, dict) or "selected" not in cell or "value" not in cell:
        return False
    winner, alternatives = cell.get("selected"), cell.get("alternatives")
    return (winner is None or isinstance(winner, dict)) and (
        alternatives is None
        or (isinstance(alternatives, list) and all(isinstance(i, dict) for i in alternatives))
    )


def _verify_direct(result: dict, day: date, plan: WindowPlan, window: ReplayedWindow) -> None:
    """The card's direct streams of requested metrics equal the replay's own, in order,
    per provider and metric: a refused provider removes only its own streams."""
    refused = refused_scopes(plan, day)
    replayed = window.selected_outward.get(day, {}).get("streams", [])

    def kept(groups: list) -> list:
        return [
            group
            for group in groups
            if group.get("provider", GOOGLE) != GOOGLE
            and _requested(plan, group["metric"])
            and f"{_archive(group['provider'])}.{group['metric']}" not in refused
        ]

    if not exact(kept(result["streams"]), kept(replayed)):
        raise PublicationMismatch("direct_stream_differs")


def _verify_sleep(result: dict, replayed: Mapping[str, Any]) -> bool:
    """The cached selected sleep claims exactly the replay's group: the same state, total,
    roles and, session by session in producer order, the same identity, interval,
    provider, method, assumptions and proofs. A claim may only withhold: an explicitly
    unknown session value, or a ``daily_total_only`` view without sessions or main."""
    cached, expected = result.get("sleep"), replayed.get("sleep")
    if not isinstance(cached, dict) or not isinstance(expected, dict):
        return False
    if cached.get("state") == "daily_total_only" and expected.get("state") == "listed":
        # The producer's withheld view of the replayed group, every field it keeps
        # (``choice_stale`` and the total included), generated, never a chosen list.
        withheld = expected | {
            "state": "daily_total_only",
            "sessions": [],
            "main_session_key": None,
            "main_by": None,
        }
        return exact(cached, withheld)
    rows, own = cached.get("sessions"), expected.get("sessions")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        # A malformed stored session list is no claim of the replayed group.
        return False
    if (
        not exact(
            {key: value for key, value in cached.items() if key != "sessions"},
            {key: value for key, value in expected.items() if key != "sessions"},
        )
        or not isinstance(rows, list)
        or not isinstance(own, list)
        or len(rows) != len(own)
    ):
        return False
    return all(
        exact(row, mine)
        or (row.get("value") is None and exact(row | {"value": mine.get("value")}, mine))
        for row, mine in zip(rows, own, strict=True)
    )


def exact(stored: Any, replayed: Any) -> bool:
    """Type-exact equality of a stored claim and the replay's value: the same types at
    every level (``true`` is not ``1``, ``1.0`` is not ``1``, a list is not a tuple),
    equal keys, positions and scalars."""
    if type(stored) is not type(replayed):
        return False
    if isinstance(stored, dict):
        return stored.keys() == replayed.keys() and all(
            exact(value, replayed[key]) for key, value in stored.items()
        )
    if isinstance(stored, list | tuple):
        return len(stored) == len(replayed) and all(
            exact(left, right) for left, right in zip(stored, replayed, strict=True)
        )
    return bool(stored == replayed)


__all__ = [
    "UNVERIFIED",
    "Publication",
    "PublicationMismatch",
    "PublishedDay",
    "DayProduction",
    "TransferRefused",
    "TransferredDay",
    "build_refusals",
    "check_window",
    "exact",
    "produced_counts",
    "transfer_day",
    "observation_witnesses",
    "publish",
    "refused_scopes",
    "scientific_google",
]
