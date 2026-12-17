"""Use the interpretation functions to compute the shown day's personal baseline.

Return the band, deviation and provider scope without the evidence list.
Report input and derived-cache refusals in the answer.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from math import ceil
from typing import Literal

from pydantic import Field, RootModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.provider_scope import daily_interpretation_scope, interpretation_scope
from app.core.providers import DEMO, GOOGLE, PROVIDERS
from app.db.contracts import SessionFactory
from app.db.dialect import database
from app.models.identity_queries import plan_each_query
from app.schemas.dashboard import BaselineRow, DashboardBaseline
from app.services.readers import AdmissionBook, displayed_observation
from app.services.shared import CivilDateRange

from .canonical_types import Metric, SelectedBuildContext
from .derived import build_range
from .health_interpretation import MAX_SUMMARIES
from .health_windows import interpretation_window
from .interpretation_inputs import BudgetError, Inputs, PaidLoad, load_inputs
from .interpretation_series import (
    ScientificScope,
    SealedRead,
    cached_read_archives,
    day_book,
    legacy_range,
    legacy_series,
    provider_series,
    scientific_range,
    scope_refused,
)
from .interpretation_stats import (
    DAILY_KINDS,
    LOOKBACK_DAYS,
    MIN_BASELINE_DAYS,
    MIN_SUPPORT_FRACTION,
    baselines,
    daily_series,
)
from .interpretation_types import Baseline, Contract

REQUIRED_DAYS = max(MIN_BASELINE_DAYS, ceil(MIN_SUPPORT_FRACTION * LOOKBACK_DAYS))
INSUFFICIENT = frozenset({"insufficient_baseline_days", "insufficient_calendar_support"})
REFERENCE_METHOD = Baseline.model_fields["reference_method"].default


class DisplayedSource(Contract):
    source: str = Field(min_length=1, max_length=128)
    provider: str = Field(min_length=1, max_length=128)
    evidence_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    observation_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class DisplayedSources(RootModel[dict[Metric, DisplayedSource]]):
    pass


@dataclass(frozen=True)
class DisplayedSelection:
    key: str
    sources: dict[Metric, DisplayedSource]


def baseline_window(day: date) -> tuple[date, date]:
    return interpretation_window("baseline", day, day, LOOKBACK_DAYS)


async def prepare_baseline(
    sessions: SessionFactory,
    day: date,
    timezone: str,
    *,
    context: SelectedBuildContext | None = None,
    account_inputs: bool = True,
) -> None:
    await build_range(
        sessions, *baseline_window(day), timezone, context=context, account_inputs=account_inputs
    )


async def dashboard_baseline(
    session: AsyncSession,
    day: date,
    timezone: str,
    *,
    context: SelectedBuildContext | None = None,
    displayed: DisplayedSelection | None = None,
    row_indices: dict[str, int] | None = None,
) -> DashboardBaseline:
    first, last = baseline_window(day)
    try:
        async with database(session).readonly(session, repeatable=True):
            await plan_each_query(session)
            sealed = SealedRead(timeline=False)
            derived = await _sealed_window(
                session, (first, last), timezone, context, displayed, sealed
            )
            if displayed is None and derived.get("window_budget_refused"):
                return _answer(day, timezone, [], "input_budget_exceeded")
            metrics = DAILY_KINDS.keys() if displayed is None else displayed.sources.keys()

            async def inputs_now(paid: PaidLoad):
                return await load_inputs(
                    session,
                    {DAILY_KINDS[metric] for metric in metrics},
                    dates=CivilDateRange(first, last, timezone),
                    raw_ids=paid,
                )

            inputs = await inputs_now(sealed.paid())
            # Row positions are published only with a verified answer.
            positions: dict[str, int] = {}
            if displayed is not None:
                issues = {}
                if context is not None and displayed.sources:
                    record = await context.qualify(derived, day, day, set(displayed.sources))
                    issues = record.issues(day, day)
                answer = _selected_answer(
                    day,
                    displayed,
                    derived,
                    inputs,
                    check=SelectionCheck(issues, positions, sealed.books),
                )
            else:
                series = daily_series(derived, inputs, sealed.books)
                summaries = baselines(series, day, day, LOOKBACK_DAYS, max_summaries=MAX_SUMMARIES)
                answer = _answer(day, timezone, [_row(item) for item in summaries])
            if (await inputs_now(sealed.paid(verify=True))).fingerprint != inputs.fingerprint:
                return _answer(day, timezone, [], "inputs_changed_retry")
            await sealed.verify(session, context)
            # Row positions and the answer leave only through the verified publication.
            released = sealed.release(answer)
            if row_indices is not None:
                row_indices.update(positions)
            return released
    except BudgetError as exc:
        return _answer(day, timezone, [], str(exc))


async def _sealed_window(
    session: AsyncSession,
    window: tuple[date, date],
    timezone: str,
    context: SelectedBuildContext | None,
    displayed: DisplayedSelection | None,
    sealed: SealedRead,
) -> dict:
    """The baseline window's card and its sealed replay: the displayed metrics only, or
    all five; a caller without selected context reads the legacy days."""
    first, last = window
    if context is None:
        if displayed is not None:
            raise BudgetError("selected_cache_unavailable")
        return await legacy_range(session, first, last, timezone, metrics=None, sealed=sealed)
    scope = (
        ScientificScope(displayed.sources.keys(), all_if_empty=False, sealed=sealed)
        if displayed is not None
        else ScientificScope(sealed=sealed)
    )
    return await scientific_range(session, first, last, timezone, context=context, scope=scope)


@dataclass(frozen=True)
class SelectionCheck:
    issues: dict[tuple[str, str], str]
    row_indices: dict[str, int] | None
    books: Mapping[date, AdmissionBook]


def _selected_answer(
    day: date,
    displayed: DisplayedSelection,
    derived: dict,
    inputs: Inputs,
    *,
    check: SelectionCheck,
) -> DashboardBaseline:
    key, timezone = derived["selection_key"], derived["timezone"]
    mismatches = {
        metric: reason
        for metric in displayed.sources
        if (reason := _mismatch(day, metric, displayed, derived, check.issues))
    }
    matching = displayed.sources.keys() - mismatches.keys()
    legacy, winners = _legacy_winners(derived, inputs, check.books, day, matching)
    refused = {
        scope
        for item in derived["days"]
        for scope, reason in item["result"]["scope"]["skipped"]
        if reason == "input_budget_exceeded"
    }
    for metric in matching:
        provider = displayed.sources[metric].provider.lower()
        if f"{provider}.{metric}" in refused:
            mismatches[metric] = "input_budget_exceeded"
    appended = {}
    for metric in sorted(matching - winners.keys() - mismatches.keys()):
        row = _stream_row(derived, check.books, day, metric)
        if row is None:
            mismatches[metric] = "selected_evidence_unavailable"
        else:
            appended[metric] = row
    rows = []
    positions = {}
    for index, row in enumerate(legacy):
        metric = row["metric"]
        if metric in mismatches or f"google.{metric}" in refused:
            continue
        if winners.get(metric) == index:
            positions[metric] = len(rows)
        rows.append(row)
    for metric, row in appended.items():
        positions[metric] = len(rows)
        rows.append(row)
    if check.row_indices is not None:
        check.row_indices.update(positions)
    answer = _answer(day, timezone, rows)
    # A presence flag only (the answer names its basis), never a value or a member.
    last = derived["days"][-1]["result"]
    has_unnamed = any(
        group.get("provider", GOOGLE) == GOOGLE
        and group["metric"] not in displayed.sources
        and not scope_refused(last, "google", group["metric"])
        for group in last["streams"]
    )
    if not mismatches and not appended and not has_unnamed:
        return answer
    answer.update(
        basis="streams",
        selection_key=key,
        not_comparable=mismatches,
        provider_scope=daily_interpretation_scope(
            cached_read_archives(derived), legacy_google=True
        ).model_dump(mode="json"),
    )
    return answer


def _mismatch(
    day: date,
    metric: Metric,
    displayed: DisplayedSelection,
    derived: dict,
    issues: dict[tuple[str, str], str],
) -> str | None:
    shown = displayed.sources[metric]
    if shown.provider not in (*PROVIDERS, DEMO):
        return "plugin_reader_not_cached"
    if reason := issues.get((day.isoformat(), metric)):
        return reason
    cell = derived["days"][-1]["result"]["selected"][metric]
    if (
        displayed.key != derived["selection_key"]
        or cell["selected"] != shown.model_dump(exclude={"evidence_digest", "observation_id"})
        or cell["value"] is None
        or cell["evidence"]["digest"] != shown.evidence_digest
        or displayed_observation(day, derived["timezone"], metric, cell) != shown.observation_id
    ):
        return "displayed_selection_changed"
    return None


def _legacy_winners(
    derived: dict,
    inputs: Inputs,
    books: Mapping[date, AdmissionBook],
    day: date,
    matching: set[Metric],
):
    if not matching:
        return [], {}
    links: dict[tuple[tuple, date], set] = {}
    series = legacy_series(derived, inputs, books, traced=True, metrics=matching, links=links)
    legacy = baselines(series, day, day, LOOKBACK_DAYS, max_summaries=MAX_SUMMARIES)
    selected = derived["days"][-1]["result"]["selected"]
    book = day_book(books, day)
    all_rows = []
    matches: dict[str, list[int]] = {}
    for item in legacy:
        row = _row(item)
        row.pop("evidence_digest", None)
        cell = selected[item.metric]
        key = (item.metric, item.source, item.definition, item.unit)
        found = links.get(((*key, item.method_version, item.time_basis), day))
        if item.metric in matching and _is_displayed_legacy(item, cell, found, book):
            matches.setdefault(item.metric, []).append(len(all_rows))
        all_rows.append(row)
    winners = {metric: indices[0] for metric, indices in matches.items() if len(indices) == 1}
    return all_rows, winners


def _stream_row(
    derived: dict, books: Mapping[date, AdmissionBook], day: date, metric: str
) -> BaselineRow | None:
    cell = derived["days"][-1]["result"]["selected"][metric]
    winner = cell["selected"]
    if winner["provider"] == GOOGLE:
        return None
    series = provider_series(derived, books, {metric})
    rows = [
        item
        for item in baselines(series, day, day, LOOKBACK_DAYS, max_summaries=MAX_SUMMARIES)
        if item.provider == winner["provider"]
        and item.source == winner["source"]
        and item.value == cell["value"]
        and item.evidence_digest == cell["evidence"]["digest"]
    ]
    return _row(rows[0]) if len(rows) == 1 else None


def _is_displayed_legacy(
    item: Baseline, cell: dict, found: set | None, book: AdmissionBook
) -> bool:
    """The legacy scientific row of the shown day that the displayed Google winner is:
    the same published value and digest, and exactly the winner's sealed links (its
    contributing terms, stream by stream), in the winner's own field."""
    if (
        cell["selected"]["provider"] != GOOGLE
        or item.value != cell["value"]
        or item.evidence_digest != cell["evidence"]["digest"]
    ):
        return False
    winner = book.winners.get((date.fromisoformat(item.date), item.metric))
    if winner is None or winner.provider != GOOGLE:
        return False
    expected = {
        ((key.metric, key.source, key.definition), term) for key, term in book.cells[winner]
    }
    if not expected or found != expected:
        return False
    if item.metric in {"hrv_ms", "spo2", "resting_bpm"}:
        fields = {term.field for _, term in expected}
        method = cell["method_version"]
        return len(fields) == 1 and method == f"google/{item.metric}/{next(iter(fields))}/1"
    return True


def _row(item: Baseline) -> BaselineRow:
    stats = item.statistics
    state: Literal["insufficient", "unavailable", "available"]
    if INSUFFICIENT.intersection(item.reason_codes):
        state = "insufficient"
    elif stats.median is None or stats.p10 is None or stats.p90 is None:
        state = "unavailable"
    else:
        state = "available"
    row: BaselineRow = {
        "state": state,
        "metric": item.metric,
        "source": item.source,
        "definition": item.definition,
        "unit": item.unit,
        "method_version": item.method_version,
        "method_details": item.method_details,
        "time_basis": item.time_basis,
        "reason_codes": item.reason_codes,
        "date": item.date,
        "value": item.value,
        "eligible": item.eligible,
        "support_days": item.support_days,
        "expected_days": item.expected_days,
        "minimum_support": item.minimum_support,
        "statistics": {
            "count": stats.count,
            "median": stats.median,
            "mad": stats.mad,
            "minimum": stats.minimum,
            "maximum": stats.maximum,
            "p10": stats.p10,
            "p90": stats.p90,
        },
        "percentile": item.percentile,
        "robust_z": item.robust_z,
    }
    if item.provider is not None:
        row["provider"] = item.provider
    if item.evidence_digest is not None:
        row["evidence_digest"] = item.evidence_digest
    return row


def _answer(
    day: date, timezone: str, rows: list[BaselineRow], refusal: str | None = None
) -> DashboardBaseline:
    return {
        "date": day.isoformat(),
        "timezone": timezone,
        "state": "ready" if refusal is None else "refused",
        "refusal": refusal,
        "method": REFERENCE_METHOD,
        "band": "p10_p90",
        "lookback_days": LOOKBACK_DAYS,
        "required_days": REQUIRED_DAYS,
        "rows": rows,
        "provider_scope": interpretation_scope("baseline").model_dump(mode="json"),
    }
