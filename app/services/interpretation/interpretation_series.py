"""Definition-separated daily series with ordered, append-only evidence accumulation.

Every daily consumer reads a request's ``Publication`` (``daily_publication.publish``):
the gate verified the cached claims against the sealed replay once; consumers render
from the published days and keep no admission logic of their own."""

from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugin_evidence_codec import evidence_for
from app.core.providers import GOOGLE
from app.core.records import RecordType
from app.core.retained_identity import public_metadata
from app.core.timeutil import microseconds
from app.parsers.common import payload_for, payload_hash
from app.services import readers as boundary

from .canonical_daily import METHOD, bounds
from .canonical_types import SelectedBuildContext
from .daily_publication import (
    Publication,
    PublishedDay,
    exact,
    observation_witnesses,
    publish,
)
from .daily_replay import (
    PlanScope,
    WindowPlan,
    load_paid,
    mark_refused,
    plan_card,
    plan_current,
    replay_current,
    replay_window,
    verify_current,
    verify_window,
)
from .day_selection import DaySelection, DaySelections
from .derived import BUILD_FAILED, derived_range
from .interpretation_data import (
    DailySeries,
    EvidenceData,
    Group,
    SeriesRow,
)
from .interpretation_inputs import BudgetError, Inputs, PaidLoad, method_details
from .interpretation_types import Basis

COMPARABILITY_BLOCKERS = {
    "awake_unknown",
    "duration_from_payload",
    "missing_observations",
    "overlapping_intervals",
    "conflicting_values",
    "conflicting_session_totals",
    "source_unknown",
    "interval_coverage_unverified",
}
DAILY_KINDS = {
    "steps": "steps",
    "sleep_seconds": "sleep",
    "resting_bpm": "daily-resting-heart-rate",
    "hrv_ms": "daily-heart-rate-variability",
    "spo2": "daily-oxygen-saturation",
}


def cached_read_archives(derived: dict) -> set[str]:
    return {
        archive for day in derived["days"] for archive in day["result"]["scope"]["read_archives"]
    }


@dataclass(frozen=True)
class ScientificScope:
    metrics: Collection[str] = ()
    all_if_empty: bool = True
    sleep_choice_inputs: bool = False
    # Receives the read's plan and sealed books (request-local, never in the card).
    sealed: "SealedRead | None" = field(default=None, compare=False, repr=False)


ALL_SCIENTIFIC_METRICS = ScientificScope()


@dataclass(frozen=True)
class SealedBooks(Mapping[date, boundary.AdmissionBook]):
    """A publication's per-day books, the daily metrics it was planned for (``None``: all
    five; a consumer reads only planned streams) and each published day."""

    days: Mapping[date, PublishedDay]
    metrics: frozenset[str] | None = None

    def __getitem__(self, day: date) -> boundary.AdmissionBook:
        return self.days[day].book

    def __iter__(self) -> Iterator[date]:
        return iter(self.days)

    def __len__(self) -> int:
        return len(self.days)


def _planned(books: Mapping[date, boundary.AdmissionBook], metrics: Collection[str]):
    """The requested metrics, narrowed to the planned ones."""
    planned = books.metrics if isinstance(books, SealedBooks) else None
    if planned is None:
        return metrics
    return planned & set(metrics) if metrics else planned


@dataclass
class SealedRead:
    """A request's sealed window, filled by ``scientific_range`` or ``legacy_range`` and
    passed explicitly to every consumer. Never part of the card or any response."""

    publication: Publication | None = None
    # Whether this request publishes sleep timelines (a sleep action).
    timeline: bool = True
    # Set by the final verification only: nothing is released before it passed.
    verified: bool = False

    @property
    def plan(self) -> WindowPlan:
        if self.publication is None:
            raise BudgetError("inputs_changed_retry")
        return self.publication.plan

    @property
    def books(self) -> SealedBooks:
        if self.publication is None:
            raise BudgetError("inputs_changed_retry")
        return SealedBooks(self.publication.days, self.publication.plan.metrics)

    @property
    def exceptional(self) -> Mapping[date, boundary.AdmissionBook]:
        return self.publication.window.exceptional if self.publication is not None else {}

    def sleep_withdrawn(self, day: date) -> bool:
        """Whether the gate withdrew the day's cached selected sleep group."""
        return self.publication is None or day in self.publication.sleep_withdrawn

    def paid(self, *, verify: bool = False) -> PaidLoad:
        return PaidLoad(self.plan, verify=verify)

    async def verify(self, session: AsyncSession, context: SelectedBuildContext | None) -> None:
        """The window's verifying read, after the verifying signature read compared the
        memoized documents: revisions, candidates, direct facts and choices."""
        if context is None:
            await verify_current(session, self.plan)
        else:
            await verify_window(session, self.plan, context=context, documents=False)
        self.verified = True

    def release[T](self, answer: T) -> T:
        """The only exit of a daily-derived answer: a verified publication's rendering."""
        if self.publication is None or not self.verified:
            raise BudgetError("inputs_changed_retry")
        return answer


def _scope_metrics(scope: ScientificScope) -> Collection[str] | None:
    if scope.metrics:
        return set(scope.metrics)
    return None if scope.all_if_empty else ()


def _dates(first: date, last: date) -> tuple[date, ...]:
    return tuple(first + timedelta(days=n) for n in range((last - first).days + 1))


async def scientific_range(
    session: AsyncSession,
    first: date,
    last: date,
    timezone: str,
    *,
    context: SelectedBuildContext | None = None,
    scope: ScientificScope = ALL_SCIENTIFIC_METRICS,
) -> dict:
    """The cached window as one sealed read: planned (revisions, scoped accounting, the
    window's own admission and, for selected sleep, the staged exceptional ranges and
    choices), its paid documents loaded and decoded once, then replayed and sealed per
    day. The card keeps the cached days; ``scope.sealed`` receives the plan and books."""
    if context is None:
        raise BudgetError("selected_cache_unavailable")
    plan, answer = await plan_card(
        session,
        _dates(first, last),
        timezone,
        context=context,
        scope=PlanScope(
            _scope_metrics(scope),
            scope.sleep_choice_inputs,
            timeline=scope.sealed.timeline if scope.sealed is not None else True,
        ),
    )
    await load_paid(session, plan)
    window = await replay_window(session, plan, context=context)
    publication = publish(plan, window, answer, selected=True, sleep=scope.sleep_choice_inputs)
    answer["raw_ids"] = set(plan.paid_raw_ids())
    answer["window_budget_refused"] = bool(plan.window_refused) and not plan.ledger.inputs
    if scope.sleep_choice_inputs:
        admitted = dict(plan.ledger.inputs)
        # The replay's own Apple groups (one paid fragment transfer), never a recovery read.
        answer["apple_sleep"] = list(window.apple_sleep)
        inputs = sorted((table, str(key), size) for (table, key), size in admitted.items())
        projected_ranges = [
            (item["date"], [(start.isoformat(), stop.isoformat()) for start, stop in ranges])
            for item in answer["days"]
            if (ranges := item.get("sleep_wake_ranges"))
        ]
        answer["sleep_input_fingerprint"] = payload_hash(
            [inputs, projected_ranges] if projected_ranges else inputs
        )
    if scope.sealed is not None:
        scope.sealed.publication = publication
    return answer


async def legacy_range(
    session: AsyncSession,
    first: date,
    last: date,
    timezone: str,
    *,
    metrics: Collection[str] | None,
    sealed: SealedRead,
) -> dict:
    """A caller without selected context: the legacy days (their standalone build
    contract) with the current Google plan of the window, loaded and replayed by the
    scientific producer alone. No selected value is invented."""
    derived = await derived_range(session, first, last, timezone)
    if any(day["state"] == "error" for day in derived["days"]):
        raise BudgetError(BUILD_FAILED)
    if any(day["state"] != "current" for day in derived["days"]):
        raise BudgetError("inputs_changed_retry")
    plan = await plan_current(
        session, _dates(first, last), timezone, metrics=metrics, timeline=sealed.timeline
    )
    await load_paid(session, plan)
    window = await replay_current(session, plan)
    publication = publish(plan, window, derived, selected=False)
    for item in derived["days"]:
        mark_refused(item, plan)
    derived["window_budget_refused"] = bool(plan.window_refused) and not plan.ledger.inputs
    sealed.publication = publication
    return derived


def scope_refused(result: dict, archive: str, metric: str) -> bool:
    return any(
        scope == f"{archive}.{metric}" and reason == "input_budget_exceeded"
        for scope, reason in result.get("scope", {}).get("skipped", ())
    )


def daily_evidence(group: Group, day: date, *, traced: bool = False) -> list[EvidenceData]:
    """Materialize each stream's source references once, in observation order."""
    return [
        EvidenceData(
            record=obs["evidence_id"] if traced else obs["record"],
            date=str(day),
            value=obs["value"],
            start=obs["source_start"],
            end=obs["source_end"],
            source_timezone=obs["source_timezone"],
            field=obs.get("field"),
            reason_codes=obs.get("assumptions") or [],
        )
        for obs in group["observations"]
    ]


def day_book(books: Mapping[date, boundary.AdmissionBook], day: date) -> boundary.AdmissionBook:
    """The sealed book of a promised day; a missing one is a changed window, never a
    reason to read the cached claims alone."""
    book = books.get(day)
    if book is None:
        raise BudgetError("inputs_changed_retry")
    return book


def sealed_day(books: Mapping[date, boundary.AdmissionBook], day: date) -> PublishedDay:
    """A promised day as the gate published it; a missing one is a changed window."""
    found = books.days.get(day) if isinstance(books, SealedBooks) else None
    if found is None:
        raise BudgetError("inputs_changed_retry")
    return found


def sealed_streams(sealed: PublishedDay, *, metrics: Collection[str] = ()) -> Iterator[Group]:
    """A published day's requested streams with their sealed decisions (Google: the
    observation and term pairs, spans and stream key; direct: its owning cell's spans).
    ``metrics``: the planned metrics (empty: all)."""
    for group in sealed.streams:
        if not metrics or group["metric"] in metrics:
            yield group


def legacy_streams(
    result: dict[str, Any], sealed: PublishedDay, metrics: Collection[str] = ()
) -> Iterator[Group]:
    """Keep the original method for the Google stream calculations."""
    for group in sealed_streams(sealed, metrics=metrics):
        if group.get("provider", GOOGLE) == GOOGLE and not scope_refused(
            result, "google", group["metric"]
        ):
            yield {**group, "method_version": METHOD}


def _member_spans(pairs: list) -> tuple[boundary.Span, ...]:
    """The sealed members' clipped day spans, in observation order."""
    return tuple(
        term.clipped
        for _, term in pairs
        if isinstance(term, boundary.Member) and term.clipped is not None
    )


def method_groups(group: Group, book: boundary.AdmissionBook) -> list[Group]:
    """Split a stream by the sealed method of each term, in observation order. Each
    partition's value and its own conflict or mixing come from the book's sealed method
    reduction (``admission_for(book, key, "scientific", method)``): unequal additive
    interval operands are never a scalar conflict, only the summary fold compares exact
    operands, and only methods with members vote on mixing."""
    partitions: dict[str, list] = defaultdict(list)
    for observation, term in group["sealed"]:
        partitions[term.key.method].append((observation, term))
    if len(partitions) <= 1:
        return [group]
    results = []
    for method, pairs in partitions.items():
        reduction = boundary.daily_admission.admission_for(
            book, group["stream_key"], "scientific", method
        )
        reasons = [r for r in group["uncertainties"] if r != "conflicting_values"]
        members = [(obs, term) for obs, term in pairs if isinstance(term, boundary.Member)]
        if "conflicting_values" in reduction.reasons:
            reasons.append("conflicting_values")
        if not members and DAILY_KINDS[group["metric"]] in {"steps", "sleep"}:
            # A diagnostic-only interval method is no vote: never called mixed.
            reasons = sorted({*reasons, "no_value"})
        elif "mixed_interval_methods_not_aggregated" in reduction.reasons:
            reasons.append("mixed_interval_methods_not_aggregated")
        results.append(
            {
                **group,
                "observations": [obs for obs, _ in pairs],
                "members": [obs for obs, _ in members],
                "sealed": pairs,
                "value": reduction.value,
                "uncertainties": reasons,
            }
        )
    return results


def daily_series(
    derived: dict[str, Any],
    inputs: Inputs,
    books: Mapping[date, boundary.AdmissionBook],
    *,
    basis: Basis | None = None,
    metrics: Collection[str] = (),
) -> DailySeries:
    """Keep regimes separate and accumulate collision evidence in linear work.

    Device membership does not select or aggregate a stream. On collisions the
    value remains unavailable, and metadata still comes from the last stream.
    """
    series = legacy_series(derived, inputs, books, traced=basis == "streams", metrics=metrics)
    if basis == "streams":
        streams = provider_series(derived, books, metrics)
        streams.update({(*key, GOOGLE, 0): days for key, days in series.items() if len(key) == 6})
        return streams
    return series


def legacy_series(
    derived: dict[str, Any],
    inputs: Inputs,
    books: Mapping[date, boundary.AdmissionBook],
    *,
    traced: bool,
    metrics: Collection[str] = (),
    links: dict[tuple[tuple, date], set] | None = None,
) -> DailySeries:
    """``links`` (private, never in an output): each row's contributing sealed links by
    series key and date, ((metric, source, definition), term key) as a book cell spells
    them."""
    series: DailySeries = defaultdict(dict)
    contributing = set()
    witnesses: dict[tuple[tuple, date], set[str]] = defaultdict(set)
    kwargs = {"traced": True} if traced else {}
    rows = {str(row.id): row for row in inputs.rows}
    for item in derived["days"]:
        result = item.get("result")
        if not result:
            continue
        day = date.fromisoformat(item["date"])
        sealed = sealed_day(books, day)
        for group in (
            part
            for original in legacy_streams(result, sealed, _planned(books, metrics))
            for part in method_groups(original, sealed.book)
        ):
            kind = DAILY_KINDS[group["metric"]]
            metadata = group["source_metadata"]
            methods = set()
            details = {}
            members = [pair for pair in group["sealed"] if isinstance(pair[1], boundary.Member)]
            for _, term in members or group["sealed"]:
                row = rows.get(term.key.origin.identifier)
                if row:
                    payload = payload_for(RecordType(kind), row.raw_json)
                    metadata = row.raw_json.get("dataSource")
                    methods.add(term.key.method)
                    details = method_details(payload, metadata)
                    if group.get("measurement_metadata") is not None:
                        details["dailyRestingHeartRateMetadata"] = public_metadata(
                            payload.get("dailyRestingHeartRateMetadata")
                        )
            source = inputs.source(kind, metadata, group["source"])
            definition = group["definition"] + ":" + payload_hash(sorted(methods))
            key = (
                group["metric"],
                source,
                definition,
                group["unit"],
                group["method_version"],
                group["time_basis"],
            )
            reasons = list(group["uncertainties"])
            if day >= datetime.now(ZoneInfo(derived["timezone"])).date():
                reasons.append("partial_day")
            if group["metric"] == "steps":
                # Legacy integer clipped microsecond sum over the sealed members' spans.
                left, stop = bounds(day, derived["timezone"])
                covered = 0
                for a, b in _member_spans(group["sealed"]):
                    covered += max(0, microseconds(min(b, stop) - max(a, left)))
                if covered < microseconds(stop - left):
                    reasons.append("incomplete_interval_coverage")
            comparable = not set(reasons) & (
                _scientific_blockers(group) | {"partial_day", "incomplete_interval_coverage"}
            )
            entry = SeriesRow(
                value=group["value"],
                reasons=reasons,
                comparable=comparable,
                method_details=details,
                evidence=daily_evidence(group, day, **kwargs),
            )
            _append_stream(series[key], entry, day, contributing, key, bool(group["members"]))
            if links is not None:
                stream = group["metric"], group["source"], group["definition"]
                links.setdefault((key, day), set()).update((stream, t.key) for _, t in members)
            if traced:
                witnesses[key, day].update(term.key.origin.witness for _, term in members)
    if traced:
        _digest_streams(series, witnesses)
    return series


def _append_stream(
    days: dict, entry: SeriesRow, day: date, contributing: set, key: tuple, admitted: bool
):
    identity = key, day
    if previous := days.get(day):
        # Each key/day owns one accumulator. Only the new stream is
        # copied; revisiting the accumulated prefix would be quadratic.
        previous["evidence"].extend(entry["evidence"])
        entry["evidence"] = previous["evidence"]
        if identity in contributing:
            if not admitted:
                return
            entry.update(value=None, comparable=False, reasons=["same_device_multiple_streams"])
    if admitted:
        contributing.add(identity)
    days[day] = entry


def _digest_streams(series: DailySeries, witnesses: dict[tuple[tuple, date], set[str]]) -> None:
    for key, days in series.items():
        for day, row in days.items():
            row["evidence_digest"] = evidence_for(witnesses[key, day]).digest


def _dated_results(derived: dict):
    for item in derived["days"]:
        if result := item.get("result"):
            yield date.fromisoformat(item["date"]), result


def provider_series(
    derived: dict, books: Mapping[date, boundary.AdmissionBook], metrics: Collection[str]
) -> DailySeries:
    series: DailySeries = defaultdict(dict)
    for day, result in _dated_results(derived):
        planned = _planned(books, metrics)
        for group in sealed_streams(sealed_day(books, day), metrics=planned):
            if (
                group["provider"] == GOOGLE
                or (metrics and group["metric"] not in metrics)
                or scope_refused(result, group["provider"].lower(), group["metric"])
            ):
                continue
            key = (
                group["metric"],
                group["source"],
                group["definition"],
                group["unit"],
                group["method_version"],
                group["time_basis"],
                group["provider"],
                0,
            )
            members = {member for obs in group["members"] for member in observation_witnesses(obs)}
            series[key][day] = _scientific_row(group, day, derived["timezone"], members)
    return series


def _scientific_blockers(group: Group) -> set[str]:
    if group["value"] is not None:
        return COMPARABILITY_BLOCKERS - {"missing_observations"}
    return COMPARABILITY_BLOCKERS


def _scientific_row(group: Group, day: date, timezone: str, members: set[str]) -> SeriesRow:
    reasons = list(group["uncertainties"])
    if day >= datetime.now(ZoneInfo(timezone)).date():
        reasons.append("partial_day")
    if group["metric"] == "steps" and group["time_basis"] == "interval_allocation":
        # Sorted clipped union of the sealed spans (the proven cell's, or the selected
        # winner's), running maximum end; touching endpoints cover.
        left, stop = bounds(day, timezone)
        spans = [(max(a, left), min(b, stop)) for a, b in group["spans"]]
        for a, b in sorted(spans):
            if a > left:
                break
            left = max(left, b)
        if not spans and members:
            reasons.append("interval_coverage_unverified")
        elif left < stop:
            reasons.append("incomplete_interval_coverage")
    return {
        "value": group["value"],
        "reasons": reasons,
        "comparable": not set(reasons)
        & (_scientific_blockers(group) | {"partial_day", "incomplete_interval_coverage"}),
        "method_details": {},
        "evidence": [
            EvidenceData(
                record=member,
                date=str(day),
                value=None,
                start=None,
                end=None,
                field=None,
                reason_codes=[],
            )
            for member in sorted(members)
        ],
        "evidence_digest": evidence_for(members).digest,
    }


def selected_series(
    derived: dict,
    inputs: Inputs,
    metrics: Collection[str],
    *,
    record: DaySelections,
    books: Mapping[date, boundary.AdmissionBook] = MappingProxyType({}),
) -> tuple[DailySeries, DaySelections]:
    """Selected series from the sealed winners only (``inputs`` stays the request's
    signature read; no value or member is taken from it)."""
    del inputs
    days = derived["days"]
    first, last = (date.fromisoformat(item["date"]) for item in (days[0], days[-1]))
    if not record.covers(first, last, metrics):
        raise RuntimeError("selection_record_incomplete")
    series: DailySeries = defaultdict(dict)
    active: dict[str, object] = {}
    segments: dict[str, int] = defaultdict(int)
    corrections: dict[tuple[date, str], DaySelection] = {}
    for day, result in _dated_results(derived):
        sealed = sealed_day(books, day)
        book = sealed.book
        groups = list(sealed_streams(sealed, metrics=_planned(books, metrics)))
        for metric in metrics:
            qualification = record.get(day, metric)
            if qualification.state == "empty":
                continue
            if qualification.state != "selected":
                active.pop(metric, None)
                continue
            found = _selected_observation(result["selected"][metric], groups, book, day, derived)
            if found is None:
                # The cell's claimed proof is not the sealed winner's: no observation, and
                # the run breaks there.
                corrections[day, metric] = DaySelection.uncertain("selected_evidence_unavailable")
                active.pop(metric, None)
                continue
            frame, row, signatures = found
            identity = frame, signatures
            if active.get(metric) != identity:
                segments[metric] += 1
            active[metric] = identity
            series[(*frame, segments[metric])][day] = row
    if corrections:
        record = replace(record, states=dict(record.states) | corrections)
    return series, record


def _selected_observation(
    cell: dict, groups: list[Group], book: boundary.AdmissionBook, day: date, derived: dict
):
    """The published selected cell's frame and row, from the sealed winner's own links
    (Google) or the published direct stream its winning cell owns."""
    winner = book.winners.get((day, cell["metric"]))
    if winner is None or cell["selected"] is None:
        raise BudgetError("inputs_changed_retry")
    links = {((key.metric, key.source, key.definition), term) for key, term in book.cells[winner]}
    matches = []
    for group in groups:
        if group["metric"] != cell["metric"]:
            continue
        if winner.provider == GOOGLE and group.get("provider", GOOGLE) == GOOGLE:
            stream = group["metric"], group["source"], group["definition"]
            matches.extend(
                (group, obs, term)
                for obs, term in group["sealed"]
                if isinstance(term, boundary.Member) and (stream, term.key) in links
            )
        elif group.get("cell") == winner:
            matches.extend((group, obs, None) for obs in group["members"])
    proven = [
        ((group["metric"], group["source"], group["definition"]), term.key)
        for group, _, term in matches
        if term is not None
    ]
    if not matches or (
        winner.provider == GOOGLE and sorted(map(repr, proven)) != sorted(map(repr, links))
    ):
        # The gate published every link of the winner exactly once.
        raise BudgetError("inputs_changed_retry")
    selected = boundary.daily_admission.admission_for(book, winner, "selected")
    if not _proves(cell.get("evidence"), selected.witnesses):
        return None
    return _selected_frame(
        cell, matches, day, derived["timezone"], selected, google=winner.provider == GOOGLE
    )


def _proves(claimed: object, witnesses: Collection[str]) -> bool:
    """Whether a cell's claimed evidence is exactly the sealed winner's selected proof set
    (count, digest, first IDs, completeness, in their JSON types): bound to the sealed
    reduction, no second admission."""
    proof = evidence_for(witnesses)
    expected = {
        "ids": list(proof.ids),
        "count": proof.count,
        "digest": proof.digest,
        "complete": proof.complete,
    }
    return isinstance(claimed, dict) and exact(claimed, expected)


def _selected_frame(
    cell: dict,
    matches: list[tuple[Group, dict, boundary.Member | None]],
    day: date,
    timezone: str,
    selected: boundary.daily_admission.Reduction,
    *,
    google: bool,
):
    """The selected row from the winner's selected slice: its proofs, its clipped spans
    and, for a Google winner, its own reasons (the selected links' fold), never the
    scientific union of the stream."""
    members = set(selected.witnesses)
    selected_reasons = selected.reasons if google else None
    metric = cell["metric"]
    source, provider = cell["selected"]["source"], cell["selected"]["provider"]
    definition = cell["definition"] or "unknown"
    unit = "%" if cell["unit"] == "percent" else cell["unit"]
    method = cell["method_version"] or METHOD
    time_basis = "wake_day" if metric == "sleep_seconds" else "civil_day_summary"
    reasons, signatures = set(), set()
    observations = []
    for group, obs, term in matches:
        time_basis = group["time_basis"]
        observations.append(obs)
        reasons.update(obs.get("assumptions") or [])
        if selected_reasons is not None:
            reasons.update(selected_reasons)
            reasons.update(term.assumptions if term is not None else ())
            if group["time_basis"] == "interval_allocation":
                # The step adapter's own fact for every prorated interval.
                reasons.add("uniform_interval_allocation")
            if "source_unknown" in group["uncertainties"]:
                reasons.add("source_unknown")
        elif metric in {"steps", "sleep_seconds"}:
            reasons.update(group["uncertainties"])
        elif "source_unknown" in group["uncertainties"]:
            reasons.add("source_unknown")
        if term is not None and provider == GOOGLE:
            signatures.add((group["definition"], term.key.method))
    frame: tuple[str, str, str, str, str, str, str] = (
        metric,
        source,
        definition,
        unit,
        method,
        time_basis,
        provider,
    )
    observation = dict(
        metric=metric,
        value=cell["value"],
        uncertainties=sorted(reasons),
        time_basis=time_basis,
        members=observations,
        spans=selected.spans,
    )
    row = _scientific_row(observation, day, timezone, members)
    # Extra definition metadata identifies scientific methods even when the
    # dashboard uses the same display definition for both.
    return frame, row, tuple(sorted(signatures))
