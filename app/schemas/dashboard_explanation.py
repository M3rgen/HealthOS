"""Private wire contract for a captured civil-day dashboard cell."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

type Code = Annotated[str, Field(min_length=1, max_length=128)]
type Hex16 = Annotated[str, Field(pattern=r"^[0-9a-f]{16}$")]
type Hex64 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type SleepKey = Annotated[str, Field(pattern=r"^sleep\.[0-9a-f]{32}$")]
type CivilDate = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
type Instant = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")]
type Number = Annotated[int, Field(strict=True)] | Annotated[float, Field(strict=True)]
type Count = Annotated[int, Field(ge=0, strict=True)]
type Metric = Literal["steps", "sleep_seconds", "resting_bpm", "hrv_ms", "spo2"]
type Unit = Literal["count", "s", "bpm", "ms", "percent"]
type Comparison = Literal[
    "configured",
    "listed_before_unlisted",
    "google_fallback",
    "unlisted_name",
    "fit_last",
    "stable_tie",
]
type Incomplete = Literal[
    "plugin_reader_not_cached", "selected_evidence_unavailable", "input_budget_exceeded"
]
type Coverage = Literal["recorded", "partial", "unavailable", "inapplicable"]
type EventKind = Literal[
    "correction",
    "superseded",
    "quarantine_raw",
    "quarantine_normalized",
    "quarantine_both",
    "sleep_main",
    "sleep_auto",
    "budget_cached",
    "budget_history",
]
type Relation = Literal[
    "contributor", "related_record", "excluded_candidate", "owner_choice", "read_scope"
]


class ExplanationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class DisplayedMeasurement(ExplanationModel):
    value: Number | None
    source: Code | None
    provider: Code | None
    origin_kind: Literal["core", "live_plugin"] | None
    unit: Unit
    definition: Code | None
    method_version: Code | None
    observation_id: Hex64 | None

    @model_validator(mode="after")
    def consistent_origin(self) -> "DisplayedMeasurement":
        identity = (self.source, self.provider, self.origin_kind)
        if self.value is None:
            if any(
                field is not None
                for field in (*identity, self.observation_id, self.definition, self.method_version)
            ):
                raise ValueError("invalid_explanation_origin")
        elif any(field is None for field in identity) or (
            self.origin_kind == "live_plugin" and self.observation_id is not None
        ):
            raise ValueError("invalid_explanation_origin")
        return self


class ExplanationAlternative(ExplanationModel):
    source: Code
    provider: Code
    value: Number
    definition: Code | None
    rule: Comparison


class ExplanationEvidence(ExplanationModel):
    ids: Annotated[
        tuple[Annotated[str, Field(min_length=1, max_length=255)], ...], Field(max_length=64)
    ]
    count: Count | None
    digest: Hex64 | None
    complete: bool
    unavailable: Incomplete | None

    @model_validator(mode="after")
    def consistent_set(self) -> "ExplanationEvidence":
        if self.unavailable is not None:
            if self.count is not None or self.digest is not None or self.complete or self.ids:
                raise ValueError("invalid_explanation_evidence")
            return self
        if self.count is None or self.digest is None:
            raise ValueError("invalid_explanation_evidence")
        if (
            self.ids != tuple(sorted(set(self.ids)))
            or len(self.ids) != min(64, self.count)
            or self.complete != (self.count <= 64)
        ):
            raise ValueError("invalid_explanation_evidence")
        return self


class HistoryCoverage(ExplanationModel):
    corrections: Coverage
    quarantine: Coverage
    sleep_choices: Coverage
    budgets: Coverage


class ExplanationInterval(ExplanationModel):
    start: Instant
    end: Instant


class ExplanationEvent(ExplanationModel):
    kind: EventKind
    relation: Relation
    provider: Code | None
    source: Code | None
    at: Instant | None
    version: Annotated[int, Field(gt=0, strict=True)] | None
    from_hash: Hex64 | None
    to_hash: Hex64 | None
    session_key: SleepKey | None
    interval: ExplanationInterval | None


class ExplanationSleep(ExplanationModel):
    state: Literal["listed", "none", "daily_total_only", "over_limit"]
    main_by: Literal["rule", "user"] | None
    main_session_key: SleepKey | None
    main_interval: ExplanationInterval | None
    choice_stale: bool


class DashboardExplanation(ExplanationModel):
    day: CivilDate
    timezone: Code
    metric: Metric
    selection_key: Hex16
    state: Literal["selected", "empty", "displaced", "uncertain"]
    reason: Incomplete | Literal["no_selected_measurement"] | None
    displayed: DisplayedMeasurement
    rule: Comparison | Literal["empty", "single"]
    google_rivals: Count | None
    alternatives: Annotated[tuple[ExplanationAlternative, ...], Field(max_length=16)]
    alternatives_total: Count
    next_offset: Count | None
    evidence: ExplanationEvidence
    history: Annotated[tuple[ExplanationEvent, ...], Field(max_length=32)]
    history_more: bool
    history_coverage: HistoryCoverage
    sleep: ExplanationSleep | None

    @model_validator(mode="after")
    def consistent_state(self) -> "DashboardExplanation":
        if self.state == "selected":
            valid = self.reason is None and self.displayed.origin_kind == "core"
        elif self.state == "empty":
            valid = self.reason == "no_selected_measurement" and self.displayed.value is None
        elif self.state == "displaced":
            valid = (
                self.reason == "plugin_reader_not_cached"
                and self.displayed.origin_kind == "live_plugin"
            )
        else:
            valid = self.reason is not None and self.reason != "no_selected_measurement"
        if not valid or (self.sleep is not None and self.metric != "sleep_seconds"):
            raise ValueError("invalid_explanation_state")
        if self.state in ("selected", "empty") and self.evidence.unavailable is not None:
            raise ValueError("invalid_explanation_evidence")
        if self.state in ("displaced", "uncertain") and self.reason != self.evidence.unavailable:
            raise ValueError("invalid_explanation_evidence")
        return self


class DashboardExplanationError(ExplanationModel):
    detail: str
