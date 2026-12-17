"""Production entry point for bounded interpretation actions, including bound v2 cursors."""

import base64
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.archive_evidence import ArchiveEvidence
from app.core.provider_scope import daily_interpretation_scope, interpretation_scope, provider_scope
from app.parsers.common import payload_hash
from app.services.shared import CivilDateRange, SeriesFilter

from .archive_query import ArchiveQuery
from .canonical_daily import METHOD, SELECTED_METHOD
from .canonical_types import SelectedBuildContext
from .daily_replay import WindowPlan
from .day_selection import DaySelections, SelectionIssues
from .health_windows import interpretation_window
from .interpretation_inputs import BudgetError, Inputs, PaidLoad, load_inputs
from .interpretation_intraday import (
    SLEEP_METRIC,
    intraday_summaries,
    selected_sleep_summaries,
    sleep_summaries,
)
from .interpretation_measures import (
    PHYSIOLOGY,
    QUANTITIES,
    measurement_summaries,
    session_summaries,
)
from .interpretation_series import (
    ScientificScope,
    SealedRead,
    cached_read_archives,
    legacy_range,
    scientific_range,
    selected_series,
)
from .interpretation_stats import (
    DAILY_KINDS,
    baselines,
    candidates,
    daily_series,
    relationships,
)
from .interpretation_types import (
    BASIS_ACTIONS,
    Candidate,
    Interpretation,
    Refusal,
    SelectedSleepSummary,
    Summary,
)

RESPONSE_BUDGET_BYTES = 64 * 1024
MAX_SUMMARIES = 1000
MAX_RELATIONSHIP_REGIMES = 16
# Fixed whole-query allocation ceilings, independent of page size and cursor.
# References count both pair sides and every reuse across summaries/lags.
MAX_RELATIONSHIP_PAIRS = 20_000
MAX_RELATIONSHIP_REFERENCES = 40_000
DERIVED_ACTIONS = frozenset({"baseline", "analyze", "relationship", "sleep"})


# Whole-query work budgets: the same ceiling holds for every page size and cursor.
SCOPE_BUDGETS = ("baseline_", "intraday_", "overlap_", "relationship_", "summary_")
SCOPE_ERROR = "Yorum sorgusu tamamlanamadı; aralığı ya da metriği daralt."


@dataclass(frozen=True)
class SelectionProjection:
    record: DaySelections | None = None
    issues: SelectionIssues | None = None
    sleep_fingerprint: str | None = None
    # The requested scientific surface has no usable scope because of a window refusal.
    budget_refused: bool = False


EMPTY_SELECTION = SelectionProjection()


@dataclass(frozen=True)
class CursorBinding:
    """What a page's cursor binds. With a signer (every Umay read, P07/P08) the snapshot is
    keyed: it hashes plain selection values a recipient could otherwise rebuild and test."""

    inputs_fingerprint: str
    signer: ArchiveEvidence | None = None

    def snapshot(self, state: list) -> str:
        plain = payload_hash(state)
        return plain if self.signer is None else self.signer.digest("cursor", plain)


def refusal(code: str) -> dict[str, Any]:
    result = Refusal(code=code, reason_codes=[code])
    if code.startswith(SCOPE_BUDGETS) and code.endswith("_budget_exceeded"):
        result.error = SCOPE_ERROR
    return result.model_dump(mode="json")


def encode_cursor(query_hash: str, snapshot: str, offset: int) -> str:
    return base64.urlsafe_b64encode(
        json.dumps(["interpretation/2", query_hash, snapshot, offset]).encode()
    ).decode()


def cursor_offset(cursor: str | None, query_hash: str, snapshot: str) -> int:
    if cursor is None:
        return 0
    try:
        version, bound, state, offset = json.loads(
            base64.b64decode(cursor, altchars=b"-_", validate=True)
        )
        if version != "interpretation/2" or bound != query_hash:
            raise BudgetError("cursor_query_mismatch")
        if state != snapshot:
            raise BudgetError("stale_cursor")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError
        return offset
    except (ValueError, TypeError, UnicodeDecodeError):
        raise BudgetError("invalid_cursor") from None


def derived_window(query: ArchiveQuery):
    """The derived days an action reads, so they can be built before its snapshot."""
    if query.action not in DERIVED_ACTIONS or query.data_type:
        return None  # a data_type is refused by these actions before any read
    first, last = query.date_range()
    return interpretation_window(query.action, first, last, query.lookback_days)


type _Build = SelectedBuildContext | None
# Every Umay read passes its signer: the cursor snapshot then leaves keyed (P07/P08).
type _Seal = ArchiveEvidence | None


@dataclass(frozen=True)
class _Read:
    """One interpretation request: its query, read window, context and signer."""

    session: AsyncSession
    query: ArchiveQuery
    context: _Build
    evidence: _Seal
    first: date
    last: date

    async def inputs(self, raw_ids: Collection[UUID] | PaidLoad | None = None) -> Inputs:
        query = self.query
        return await load_inputs(
            self.session,
            _derived_kinds(query, legacy=self.context is None)
            if query.action in DERIVED_ACTIONS
            else _input_kinds(query),
            manual=query.action == "longitudinal",
            workouts=query.action == "sessions",
            dates=CivilDateRange(self.first, self.last, query.timezone),
            raw_ids=raw_ids,
        )


async def interpret(
    session: AsyncSession, query: ArchiveQuery, *, context: _Build = None, evidence: _Seal = None
) -> dict[str, Any]:
    if query.data_type:
        if query.data_type not in _accepted_data_types(query):
            return refusal("unsupported_data_type")
    first, last = interpretation_window(query.action, *query.date_range(), query.lookback_days)
    if query.basis is not None and context is None:
        return refusal("selected_cache_unavailable")
    read = _Read(session, query, context, evidence, first, last)
    try:
        if query.action in DERIVED_ACTIONS:
            return await _derived_answer(read)
        return await _raw_answer(read)
    except BudgetError as exc:
        return refusal(_drift(query, str(exc)))


def _drift(query: ArchiveQuery, code: str) -> str:
    """A changed window is a retry, or an expired cursor on a continuation."""
    return "stale_cursor" if code == "inputs_changed_retry" and query.cursor else code


async def _raw_answer(read: _Read) -> dict[str, Any]:
    query = read.query
    first, last = query.date_range()
    inputs = await read.inputs()
    summaries, _, _ = _summaries(query, None, inputs, books={})
    summaries = _filtered(query, summaries)
    if len(summaries) > MAX_SUMMARIES:
        return refusal("summary_budget_exceeded")
    if (await read.inputs()).fingerprint != inputs.fingerprint:
        return refusal(_drift(query, "inputs_changed_retry"))
    binding = CursorBinding(inputs.fingerprint, read.evidence)
    return _interpretation_page(query, summaries, [], binding, None)


def _filtered(query: ArchiveQuery, summaries: Sequence[Summary]) -> list[Summary]:
    return [
        row
        for row in summaries
        if (not query.source or getattr(row, "source", None) == query.source)
        and (not query.definition or getattr(row, "definition", None) == query.definition)
    ]


async def _derived_answer(read: _Read) -> dict[str, Any]:
    """Plan, load and replay the window once; answer from its sealed books; verify the
    snapshot twice (the signature read, then the window) before anything is published."""
    query, context = read.query, read.context
    first, last = query.date_range()
    # Only the sleep action publishes sleep timelines; every other read folds totals.
    sealed = SealedRead(timeline=query.action == "sleep")
    derived = await _read_derived_window(read, sealed)
    inputs = await read.inputs(sealed.paid())
    selection_action = query.action in BASIS_ACTIONS or query.selected_sleep
    active_selection = derived if selection_action and context is not None else None
    record = None
    if query.basis == "selected":
        record = await _qualify(context, active_selection, query, read.first)
    summaries, recommendations, projection = _summaries(
        query, derived, inputs, record=record, books=sealed
    )
    if not selection_action:
        summaries = _filtered(query, summaries)
    if len(summaries) > MAX_SUMMARIES:
        return refusal("summary_budget_exceeded")
    if query.basis is None:
        # Qualified before the final verification, so the whole answer is verified.
        projection = await _default_projection(context, active_selection, query)
    if not selection_action and derived.get("window_budget_refused"):
        projection = replace(projection, budget_refused=True)
    if not summaries and query.basis != "selected" and _surface_refused(query, sealed.plan):
        projection = replace(projection, budget_refused=True)
    if (await read.inputs(sealed.paid(verify=True))).fingerprint != inputs.fingerprint:
        return refusal(_drift(query, "inputs_changed_retry"))
    await sealed.verify(read.session, context)
    return sealed.release(
        _interpretation_page(
            query,
            summaries,
            recommendations,
            CursorBinding(_cursor_inputs(query, sealed, inputs), read.evidence),
            active_selection,
            projection=projection,
        )
    )


def _cursor_inputs(query: ArchiveQuery, sealed: SealedRead, inputs: Inputs) -> str:
    """What a page's cursor binds of the inputs: the paid signature read and, for a
    default read narrowed to its own metrics, the window's unrelated version facts (the
    cached accounting outside its metrics, bound to the verified revisions; no body, vote
    or spend), so an unrelated metric's change still expires the cursor. Nothing is
    appended when nothing unrelated exists."""
    unrelated = sealed.plan.unrelated if query.basis is None else None
    if unrelated is None:
        return inputs.fingerprint
    return payload_hash([inputs.fingerprint, unrelated])


async def _read_derived_window(read: _Read, sealed: SealedRead) -> dict:
    query = read.query
    if read.context is None:
        return await legacy_range(
            read.session,
            read.first,
            read.last,
            query.timezone,
            # The legacy read requests every Google kind (its cursor binds them all).
            metrics=None if query.basis is None else _query_metrics(query),
            sealed=sealed,
        )
    derived = await scientific_range(
        read.session,
        read.first,
        read.last,
        query.timezone,
        context=read.context,
        scope=replace(_scientific_scope(query), sealed=sealed),
    )
    if query.basis is None:
        # The default card stays the cached days: its paid IDs live in the plan only.
        derived.pop("raw_ids", None)
    return derived


def _input_budget_refused(
    query: ArchiveQuery, derived: dict, summaries: Sequence[Summary], issues: dict | None
) -> bool:
    if derived.get("window_budget_refused"):
        return True
    if query.basis != "selected" or summaries or not issues:
        return False
    first, last = map(date.isoformat, query.date_range())
    return any(
        first <= day <= last and reason == "input_budget_exceeded"
        for (day, _), reason in issues.items()
    )


def _surface_refused(query: ArchiveQuery, plan: WindowPlan) -> bool:
    """Whether the budget refused an input of the surface the request asked for (a
    scope of one of its metrics, in the read's window): an empty answer then says the
    budget, whatever another provider of the window was paid for."""
    metrics = _requested_metrics(query)
    return any(
        reason == "input_budget_exceeded"
        and (metrics is None or scope.partition(".")[2] in metrics)
        for (_, scope), reason in plan.skipped.items()
    )


def _query_metrics(query: ArchiveQuery) -> set[str]:
    if query.selected_sleep:
        return {SLEEP_METRIC}
    metrics = {m for m in (query.metric, query.other_metric) if m}
    return (metrics or set(DAILY_KINDS)) & DAILY_KINDS.keys()


def _requested_metrics(query: ArchiveQuery) -> set[str] | None:
    """The one request specification both signature reads and the plan share: the sleep
    actions their sleep, a relationship its two ends, a filtered baseline or analysis its
    metric, an unfiltered one every daily metric (``None``)."""
    if query.action == "sleep" or query.selected_sleep:
        return {SLEEP_METRIC}
    metrics = {m for m in (query.metric, query.other_metric) if m} & DAILY_KINDS.keys()
    return metrics or None


def _scientific_scope(query: ArchiveQuery) -> ScientificScope:
    if query.selected_sleep:
        return ScientificScope({SLEEP_METRIC}, sleep_choice_inputs=True)
    metrics = _requested_metrics(query)
    return ScientificScope(metrics) if metrics else ScientificScope()


def _derived_kinds(query: ArchiveQuery, *, legacy: bool) -> set[str]:
    """The signature reads' kinds: exactly the requested metrics' inputs (the legacy read
    of a default request: every Google kind, as its plan)."""
    metrics = None if legacy and query.basis is None else _requested_metrics(query)
    return {DAILY_KINDS[metric] for metric in (metrics or DAILY_KINDS)}


async def _qualify(
    context: SelectedBuildContext | None,
    derived: dict | None,
    query: ArchiveQuery,
    first: date,
) -> DaySelections | None:
    if derived is None or context is None:
        return None
    _, last = query.date_range()
    return await context.qualify(derived, first, last, _query_metrics(query))


async def _default_projection(
    context: SelectedBuildContext | None, derived: dict | None, query: ArchiveQuery
) -> SelectionProjection:
    first, last = query.date_range()
    record = await _qualify(context, derived, query, first)
    return SelectionProjection(issues=record.issues(first, last) if record is not None else None)


def _interpretation_page(
    query: ArchiveQuery,
    summaries: Sequence[Summary],
    recommendations: list[Candidate],
    binding: CursorBinding,
    active_selection: dict | None,
    *,
    projection: SelectionProjection = EMPTY_SELECTION,
) -> dict:
    first, last = query.date_range()
    issues = projection.issues
    budget_refused = projection.budget_refused or (
        not query.selected_sleep
        and active_selection is not None
        and _input_budget_refused(query, active_selection, summaries, issues)
    )
    if budget_refused and query.basis != "selected":
        return refusal("input_budget_exceeded")
    # Limit may vary between pages. All scientific inputs and action parameters are bound.
    query_hash = payload_hash(query.model_dump(mode="json", exclude={"cursor", "limit"}))
    state = [binding.inputs_fingerprint, [s.model_dump(mode="json") for s in summaries]]
    if query.action in DERIVED_ACTIONS or (
        query.action == "intraday" and query.data_type in (None, "steps")
    ):
        state.append((METHOD, SELECTED_METHOD))
    if query.basis is not None and active_selection is not None:
        if projection.record is not None:
            state.append(_qualified_fingerprint(active_selection, projection.record))
        else:
            state.append(_selection_fingerprint(active_selection))
    if projection.sleep_fingerprint is not None:
        state.append(projection.sleep_fingerprint)
    snapshot = binding.snapshot(state)
    offset = cursor_offset(query.cursor, query_hash, snapshot)
    if budget_refused and active_selection is not None:
        answer = refusal("input_budget_exceeded")
        _attach_selection(answer, active_selection, query, issues=issues)
        return answer
    if offset > len(summaries):
        return refusal("invalid_cursor")
    stop = min(offset + query.limit, len(summaries))
    # Candidate references use absolute indices into the full, stable summary sequence.
    result = Interpretation(
        action=query.action,
        timezone=query.timezone,
        start_date=str(first),
        end_date=str(last),
        summaries=list(summaries[offset:stop]),
        candidates=recommendations,
        total_summaries=len(summaries),
        summary_offset=offset,
        next_cursor=encode_cursor(query_hash, snapshot, stop) if stop < len(summaries) else None,
        reason_codes=[] if summaries else ["no_eligible_evidence_in_window"],
        basis=query.basis,
        source_selection="core" if query.basis == "selected" else "none",
        selection_key=active_selection["selection_key"]
        if query.basis and active_selection
        else None,
        provider_scope=_page_scope(query, active_selection, projection.record),
    )
    encoded = result.model_dump(mode="json", exclude={"provider_scope"})
    response = encoded | {"provider_scope": result.provider_scope.model_dump(mode="json")}
    if not _fits_response(response if query.basis is not None else encoded):
        return refusal("response_budget_exceeded")
    if (
        not query.selected_sleep
        and active_selection is not None
        and (query.basis is None or query.basis == "selected" and issues)
    ):
        _attach_selection(response, active_selection, query, issues=issues)
    return response


def _page_scope(query: ArchiveQuery, derived: dict | None, record: DaySelections | None):
    if query.basis is None or derived is None:
        return interpretation_scope(query.action)
    archives = cached_read_archives(derived)
    if not query.selected_sleep:
        return daily_interpretation_scope(archives, legacy_google=True)
    core = daily_interpretation_scope(archives, legacy_google=False)
    if record is not None and record.plugin_consulted:
        archives.add("plugin")
    qualification = daily_interpretation_scope(archives, legacy_google=False, selection=True)
    return provider_scope(*core.parts, *qualification.parts)


def _fits_response(response: dict) -> bool:
    return (
        len(json.dumps(response, ensure_ascii=False, allow_nan=False).encode())
        <= RESPONSE_BUDGET_BYTES
    )


def _selection_fingerprint(derived: dict) -> list:
    return [
        derived["selection_key"],
        [(day["date"], day["revision"], day["result"]["selected"]) for day in derived["days"]],
    ]


def _qualified_fingerprint(derived: dict, record: DaySelections) -> list:
    metrics = sorted(record.metrics)
    result = [
        derived["selection_key"],
        [
            (day["date"], [(metric, day["result"]["selected"][metric]) for metric in metrics])
            for day in derived["days"]
        ],
        [
            (day.isoformat(), metric, cell.state, cell.reason)
            for (day, metric), cell in sorted(record.states.items())
        ],
    ]
    if "sleep_choices" in derived:
        result.append(
            [
                derived["sleep_input_fingerprint"],
                [
                    (str(day), choice.event_id if choice else None)
                    for day, choice in sorted(derived["sleep_choices"].items())
                ],
                record.plugin_consulted,
            ]
        )
    return result


def _attach_selection(
    encoded: dict,
    derived: dict,
    query: ArchiveQuery,
    *,
    issues: dict[tuple[str, str], str] | None = None,
) -> None:
    first, last = map(date.isoformat, query.date_range())
    metrics = {metric for metric in (query.metric, query.other_metric) if metric is not None}
    cells = []
    for day in derived["days"]:
        if not first <= day["date"] <= last:
            continue
        day_cells: dict[str, dict] = day["result"]["selected"]
        for metric, cell in sorted(day_cells.items()):
            if metrics and metric not in metrics:
                continue
            identity = {"date": day["date"], "metric": metric}
            if issues and (reason := issues.get((day["date"], metric))):
                cells.append(identity | {"missing_reason": reason})
            elif query.basis is None and cell["selected"] is not None and cell["value"] is not None:
                cells.append(
                    identity
                    | {
                        "selected": cell["selected"],
                        "value": cell["value"],
                        "definition": cell["definition"],
                        "evidence_digest": cell["evidence"]["digest"],
                        "evidence_count": cell["evidence"]["count"],
                    }
                )
    archives = cached_read_archives(derived)
    if issues and "plugin_reader_not_cached" in issues.values():
        archives.add("plugin")
    selection = {
        "selection_key": derived["selection_key"],
        "provider_scope": daily_interpretation_scope(
            archives, legacy_google=False, selection=True
        ).model_dump(mode="json"),
        "cells": cells,
        "state": "complete",
    }
    encoded["selected_interpretation"] = selection
    if not _fits_response(encoded):
        selection.update(cells=[], state="omitted_for_budget")
        if not _fits_response(encoded):
            del encoded["selected_interpretation"]


def _selected_sleep_projection(
    query: ArchiveQuery,
    derived: dict,
    inputs: Inputs,
    *,
    record: DaySelections,
    sealed: SealedRead | Mapping,
) -> tuple[Sequence[Summary], list[Candidate], SelectionProjection]:
    if not isinstance(sealed, SealedRead):
        raise RuntimeError("selection_record_incomplete")
    first, last = query.date_range()
    rows, record = selected_sleep_summaries(
        derived, inputs, first, last, record=record, sealed=sealed
    )
    projection = SelectionProjection(
        record, sleep_fingerprint=payload_hash([row.model_dump(mode="json") for row in rows])
    )
    return (
        [
            row
            for row in rows
            if not isinstance(row, SelectedSleepSummary)
            or (
                (not query.source or query.source == row.source)
                and (not query.definition or query.definition == row.definition)
            )
        ],
        [],
        projection,
    )


def _summaries(
    query: ArchiveQuery,
    derived: dict[str, Any] | None,
    inputs: Inputs,
    *,
    record: DaySelections | None = None,
    books: SealedRead | Mapping,
):
    first, last = query.date_range()
    recommendations = []
    projection = EMPTY_SELECTION
    summaries: Sequence[Summary]
    if query.selected_sleep:
        if derived is None or record is None:
            raise RuntimeError("selection_record_incomplete")
        return _selected_sleep_projection(query, derived, inputs, record=record, sealed=books)
    if query.action in BASIS_ACTIONS:
        if derived is None:
            raise RuntimeError("Derived interpretation window is missing")
        if query.basis == "selected":
            if record is None:
                raise RuntimeError("selection_record_incomplete")
            series, record = selected_series(
                derived, inputs, _query_metrics(query), record=record, books=_books(books)
            )
            issues = (
                record.issues(first, last)
                if query.action == "relationship"
                else record.lookback_issues(first, last, query.lookback_days)
            )
            projection = SelectionProjection(record, issues)
        elif query.basis == "streams":
            series = daily_series(
                derived,
                inputs,
                _books(books),
                basis=query.basis,
                metrics={m for m in (query.metric, query.other_metric) if m},
            )
        else:
            series = daily_series(derived, inputs, _books(books))
        if query.action == "relationship":
            if len(series) > MAX_RELATIONSHIP_REGIMES:
                raise BudgetError("relationship_regime_budget_exceeded")
            summaries = relationships(
                series,
                query,
                max_summaries=MAX_SUMMARIES,
                max_pairs=MAX_RELATIONSHIP_PAIRS,
                max_references=MAX_RELATIONSHIP_REFERENCES,
            )
        else:
            rows = baselines(
                series,
                first,
                last,
                query.lookback_days,
                max_summaries=MAX_SUMMARIES,
                selection=SeriesFilter(query.metric, query.source, query.definition),
            )
            if projection.issues:
                rows = [row for row in rows if (row.date, row.metric) not in projection.issues]
            summaries = rows
            if query.action == "analyze":
                recommendations = candidates(rows)
    elif query.action == "sleep":
        if derived is None:
            raise RuntimeError("Derived interpretation window is missing")
        summaries = sleep_summaries(derived, _books(books), first, last)
    elif query.action == "intraday":
        summaries = intraday_summaries(inputs, query, max_summaries=MAX_SUMMARIES)
    elif query.action == "sessions":
        summaries = session_summaries(inputs, query, max_summaries=MAX_SUMMARIES)
    else:
        summaries = measurement_summaries(inputs, query, max_summaries=MAX_SUMMARIES)
    return summaries, recommendations, projection


def _books(books: SealedRead | Mapping) -> Mapping:
    return books.books if isinstance(books, SealedRead) else books


def _accepted_data_types(query: ArchiveQuery) -> Collection[str]:
    return (
        PHYSIOLOGY
        if query.action == "physiology"
        else {*QUANTITIES, "muscle"}
        if query.action == "longitudinal"
        else {"steps", "heart-rate"}
        if query.action == "intraday"
        else set()
    )


def _input_kinds(query: ArchiveQuery) -> set[str]:
    if query.selected_sleep:
        return {"sleep"}
    if query.basis is not None and query.metric:
        return {
            DAILY_KINDS[metric]
            for metric in (query.metric, query.other_metric)
            if metric in DAILY_KINDS
        }
    return (
        set(DAILY_KINDS.values())
        if query.action in {"baseline", "analyze", "sleep", "relationship"}
        else {query.data_type}
        if query.data_type
        else {"steps", "heart-rate"}
        if query.action == "intraday"
        else {"exercise"}
        if query.action == "sessions"
        else set(PHYSIOLOGY)
        if query.action == "physiology"
        else set(QUANTITIES)
    )
