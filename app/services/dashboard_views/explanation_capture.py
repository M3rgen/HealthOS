"""Assemble a bounded explanation directly from the decisions that painted one board."""

import logging
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType
from typing import cast

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import event as log_event
from app.core.plugin_evidence_codec import WireError, evidence_for
from app.core.plugin_health_contract import MEASURES, READER_DAILY_METHOD, HealthReadError
from app.core.providers import APPLE, GARMIN
from app.schemas.dashboard import DashboardDay
from app.schemas.dashboard_explanation import (
    DashboardExplanation,
    DisplayedMeasurement,
    ExplanationAlternative,
    ExplanationEvent,
    ExplanationEvidence,
    HistoryCoverage,
    Incomplete,
    Metric,
)
from app.services.identities import HEALTH, Policy
from app.services.interpretation import CandidateScope, DaySelection
from app.services.readers import ArchiveTrace, BoundReader, DailyValue, InputEvidence

from .dashboard_daily import DayDecision
from .explanation_cache import MAX_BOARD_BYTES, FrozenBoard, FrozenCell
from .explanation_history import (
    HistoryWindow,
    direct_quarantine,
    direct_versions,
    google_quarantine,
    google_supersessions,
    google_versions,
    raw_witnesses,
)
from .explanation_metadata import CellKey, Metadata, Timeline, cache_scopes
from .explanation_sleep import sleep_history
from .selected_build import qualify_decision
from .selected_read import daily_definition, decision_input, provider_code, source_code
from .sleep_sessions import SleepGroup, selected_sleep_group

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReaderOutcomes:
    unavailable: tuple[BoundReader, ...]
    discarded: tuple[tuple[BoundReader, frozenset[tuple[date, str]]], ...]


@dataclass(frozen=True)
class BoardDecisions:
    policy: Policy
    scope: HistoryWindow
    timezone: str
    selection: str
    archives: frozenset[str]
    reader_outcomes: ReaderOutcomes


@dataclass
class BoardCapture:
    board: FrozenBoard | None = None

    async def freeze(
        self,
        session: AsyncSession,
        board: BoardDecisions,
        rows: dict[date, DashboardDay],
        decisions: dict[tuple[date, str], DayDecision],
    ) -> None:
        selected: dict[CellKey, CellFacts] = {
            (day, cast(Metric, metric)): CellFacts(
                decision, rows[day]["sources"][metric].get("selected")
            )
            for (day, metric), decision in decisions.items()
        }
        self.board = await _collect(session, board, selected)


@dataclass(frozen=True)
class CellFacts:
    decision: DayDecision
    displayed: dict[str, str] | None

    def input(self, key: CellKey) -> InputEvidence | None:
        try:
            return decision_input(*key, self.decision)
        except HealthReadError:
            return None

    @property
    def source(self) -> str | None:
        return self.displayed.get("source") if self.displayed else None

    @property
    def observation(self) -> str | None:
        return self.displayed.get("observation_id") if self.displayed else None

    def measurement(self, metric: Metric, inputs: InputEvidence | None) -> DisplayedMeasurement:
        unit = MEASURES["sleep_sessions" if metric == "sleep_seconds" else metric][0]
        if self.displayed is None:
            return DisplayedMeasurement(
                value=None,
                source=None,
                provider=None,
                origin_kind=None,
                unit=unit,
                definition=None,
                method_version=None,
                observation_id=None,
            )
        reader = self.decision.reader
        value = self.decision.resolution.value
        definition = (
            None
            if reader and metric == "sleep_seconds"
            else daily_definition(metric, self.decision.measurement, inputs)
        )
        verified_plugin = reader and reader.verified_daily and definition is not None
        return DisplayedMeasurement(
            value=value if metric == "steps" else float(value),
            source=self.displayed["source"],
            provider=self.displayed["provider"],
            origin_kind="live_plugin" if reader else "core",
            unit=unit,
            definition=definition,
            method_version=inputs.method_version
            if inputs
            else READER_DAILY_METHOD
            if verified_plugin
            else None,
            observation_id=self.observation,
        )

    def state(self, key: CellKey, board: BoardDecisions, refused: set[str]) -> DaySelection:
        if self.displayed is not None and self.decision.reader is None and self.observation is None:
            return DaySelection.uncertain("selected_evidence_unavailable")
        return qualify_decision(
            key[1],
            self.decision,
            board.policy,
            refused,
            board.reader_outcomes.unavailable,
            discarded=(reader for reader, cells in board.reader_outcomes.discarded if key in cells),
        )

    def rivals(self, key: CellKey) -> int | None:
        winner = self.decision.resolution.selected
        trace = self.decision.evidence
        if winner is None or trace is None or trace.decoded_summaries is None:
            return None
        count = trace.decoded_summaries.get((*key, winner.source))
        return count - 1 if count is not None else None


async def _collect(
    session: AsyncSession,
    board: BoardDecisions,
    cells: dict[CellKey, CellFacts],
) -> FrozenBoard | None:
    try:
        return await _assemble(session, board, cells)
    except (ValidationError, WireError):
        # A fact the closed wire models refuse keeps the ordinary board: capture_unavailable.
        # Database errors, a cancelled read among them, still propagate (HTTP 504).
        log_event(logger, "DASHBOARD_EXPLANATION_CAPTURE_INVALID")
        return None


async def _assemble(
    session: AsyncSession,
    board: BoardDecisions,
    cells: dict[CellKey, CellFacts],
) -> FrozenBoard | None:
    meta = Metadata()
    scopes = await cache_scopes(
        session, meta, {day for day, _ in cells}, board.timezone, board.selection
    )
    inputs = {
        key: evidence for key, cell in cells.items() if (evidence := cell.input(key)) is not None
    }
    witnesses = raw_witnesses(inputs, meta.budget)
    aliases = {key: cell.source for key, cell in cells.items()}
    for key in witnesses.unlinked:
        if witnesses.refused:
            meta.refused.add(("corrections", key))
    if "google" in board.archives:
        await google_versions(session, meta, witnesses, board.scope, aliases)
        await google_supersessions(session, meta, witnesses, board.scope, aliases)
        await google_quarantine(session, meta, board.scope)
    for provider in (GARMIN, APPLE):
        if provider.lower() in board.archives:
            await direct_versions(session, meta, witnesses, provider, aliases)
    await direct_quarantine(session, meta, board.scope, board.archives)
    groups = {
        day: selected_sleep_group(cell.decision, day, day)
        for (day, metric), cell in cells.items()
        if metric == "sleep_seconds"
    }
    sleep = await sleep_history(session, meta, groups, board.scope, aliases)
    frozen = {}
    byte_count = 0
    for key, cell in cells.items():
        coverage = CellCoverage(
            meta,
            key,
            key in witnesses.unlinked,
            scopes.get(key[0]),
            board.archives,
            # Main-sleep choices belong to the sleep cell only, not to the day's other metrics.
            groups.get(key[0]) if key[1] == "sleep_seconds" else None,
            proof_refused=witnesses.refused and key in inputs,
        )
        result = _header(board, key, cell, inputs.get(key), coverage)
        if key[1] == "sleep_seconds" and result.state != "uncertain":
            result = result.model_copy(update={"sleep": sleep.get(key[0])})
        packed = result.model_dump_json().encode()
        byte_count += len(packed)
        alternatives = []
        for candidate in _alternatives(cell.decision, key, board.policy):
            raw = candidate.model_dump_json().encode()
            byte_count += len(raw)
            if byte_count > MAX_BOARD_BYTES:
                return None
            alternatives.append(raw)
        if byte_count > MAX_BOARD_BYTES:
            return None
        frozen[key] = FrozenCell(packed, tuple(alternatives))
    return FrozenBoard(board.timezone, board.selection, MappingProxyType(frozen), byte_count)


@dataclass(frozen=True)
class CellCoverage:
    meta: Metadata
    key: CellKey
    unlinked: bool
    scope: CandidateScope | None
    archives: frozenset[str]
    sleep_group: SleepGroup | None
    proof_refused: bool = False

    def refused(self) -> set[str]:
        if self.scope is None:
            return set()
        return {
            code
            for code, reason in self.scope.skipped
            if reason == "input_budget_exceeded"
            and code.partition(".")[2] == self.key[1]
            and code.partition(".")[0] in self.archives
        }

    def history(self, refused: set[str]) -> Timeline:
        timeline = self.meta.timelines.get(self.key, Timeline())
        for code in sorted(refused):
            provider = code.partition(".")[0].upper()
            timeline.add(_budget_event(provider, cached=True), code)
        for section in sorted(section for section, cell in self.meta.refused if cell == self.key):
            timeline.add(_budget_event(None, cached=False), section)
        return timeline

    def coverage(self, facts: CellFacts) -> HistoryCoverage:
        failed = {section for section, cell in self.meta.refused if cell == self.key}
        group = self.sleep_group
        sleep = (
            "unavailable"
            if "sleep_choices" in failed
            else "recorded"
            if group and group.items
            else "unavailable"
            if group and group.state == "over_limit"
            else "inapplicable"
        )
        corrections = (
            "unavailable"
            if "corrections" in failed
            else "partial"
            if self.unlinked
            or self.key in self.meta.partial_corrections
            or facts.displayed
            and facts.observation is None
            else "recorded"
        )
        return HistoryCoverage(
            corrections=corrections,
            quarantine="unavailable" if "quarantine" in failed else "partial",
            sleep_choices=sleep,
            budgets="partial" if self.scope is not None else "unavailable",
        )


def _budget_event(provider: str | None, *, cached: bool) -> ExplanationEvent:
    return ExplanationEvent(
        kind="budget_cached" if cached else "budget_history",
        relation="read_scope",
        provider=provider_code(provider) if provider else None,
        source=None,
        at=None,
        version=None,
        from_hash=None,
        to_hash=None,
        session_key=None,
        interval=None,
    )


def _evidence(inputs: InputEvidence | None, status: DaySelection) -> ExplanationEvidence:
    if status.state in ("selected", "empty"):
        try:
            evidence = evidence_for(inputs.ids if inputs else ())
            return ExplanationEvidence(
                ids=evidence.ids,
                count=evidence.count,
                digest=evidence.digest,
                complete=evidence.complete,
                unavailable=None,
            )
        except WireError:
            pass
    return ExplanationEvidence(
        ids=(),
        count=None,
        digest=None,
        complete=False,
        unavailable=cast(Incomplete, status.reason or "selected_evidence_unavailable"),
    )


def _header(
    board: BoardDecisions,
    key: CellKey,
    cell: CellFacts,
    inputs: InputEvidence | None,
    coverage: CellCoverage,
) -> DashboardExplanation:
    day, metric = key
    refused = coverage.refused()
    status = (
        DaySelection.uncertain("input_budget_exceeded")
        if coverage.proof_refused
        else cell.state(key, board, refused)
    )
    evidence = _evidence(inputs, status)
    timeline = coverage.history(refused)
    resolution = cell.decision.resolution
    rule = "empty" if resolution.selected is None else "single"
    if resolution.selected is not None and resolution.alternatives:
        rule = board.policy.comparison(
            resolution.selected.source, resolution.alternatives[0].source, HEALTH
        )
    return DashboardExplanation(
        day=day.isoformat(),
        timezone=board.timezone,
        metric=metric,
        selection_key=board.selection,
        state=status.state,
        reason=cast("Incomplete | None", status.reason)
        if status.state != "empty"
        else "no_selected_measurement",
        displayed=cell.measurement(metric, inputs),
        rule=rule,
        google_rivals=cell.rivals(key),
        alternatives=(),
        alternatives_total=len(resolution.alternatives),
        next_offset=None,
        evidence=evidence,
        history=timeline.output(),
        history_more=timeline.more,
        history_coverage=coverage.coverage(cell),
        sleep=None,
    )


def _alternatives(decision: DayDecision, key: CellKey, policy: Policy):
    winner = decision.resolution.selected
    if winner is None:
        return
    for (item, origin), observation in zip(
        decision.alternatives, decision.resolution.alternatives, strict=True
    ):
        platform = item.reported_platform() if isinstance(item, DailyValue) else None
        inputs = (
            origin.scalars.get((*key, item.source)) if isinstance(origin, ArchiveTrace) else None
        )
        yield ExplanationAlternative(
            source=source_code(item.source, platform),
            provider=provider_code(item.provider),
            value=observation.value,
            definition=(
                None
                if isinstance(origin, BoundReader) and key[1] == "sleep_seconds"
                else daily_definition(key[1], item, inputs)
            ),
            rule=policy.comparison(winner.source, observation.source, HEALTH),
        )
