"""Version-one source daily contract, independent of the dashboard's legacy scalars."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, JsonValue, StrictFloat, StrictInt

from app.core.plugin_evidence_codec import Evidence
from app.core.plugin_health_contract import Selection, Unit

from .day_selection import DaySelections

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.readers import (
        AdmissionBook,
        AdmissionBuilder,
        DailyInputBudget,
        PaidReplay,
        PreparedDayInputs,
        SleepInput,
        SummaryCapture,
    )

Metric = Literal["steps", "sleep_seconds", "resting_bpm", "hrv_ms", "spo2"]
# The day and every nested value share the same interpretation rules.
DailyMethod = Literal["source-daily/14"]
SelectedMethod = Literal["source-daily/15"]
type Value = StrictInt | StrictFloat
type DailyTimeBasis = Literal["civil_day_summary", "interval_allocation", "wake_day"]
type CandidateTimeBasis = Literal[
    "civil_day_summary", "interval_allocation", "wake_day", "civil_day_samples"
]


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    record: str
    value: FiniteFloat | None
    source_start: str | None
    source_end: str | None
    source_timezone: str | None
    source_day: str | None = None
    field: str | None = None
    start: str | None = None
    end: str | None = None
    source_value: FiniteFloat | None = None
    assumptions: list[str] | None = None


class Span(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: str
    end: str


class TimedStage(Span):
    stage: str


class SleepSessionEvidence(Span):
    interval_seconds: FiniteFloat = Field(gt=0)
    stage_totals_seconds: dict[str, FiniteFloat | None]
    supplied_asleep_seconds: FiniteFloat | None
    payload_period_seconds: FiniteFloat | None
    timeline: list[TimedStage] | None


class TimelineCell(Span):
    state: Literal["known", "unknown", "conflict", "between_sessions"]
    stages: list[str]
    session_count: int = Field(ge=0)
    stage_count: int = Field(ge=0)


class SleepEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sessions: list[SleepSessionEvidence]
    episodes: list[Span]
    timeline: list[TimelineCell] | None
    reason_codes: list[str]
    timeline_stage_seconds: dict[str, FiniteFloat] | None
    stage_total_differences_seconds: dict[str, FiniteFloat | None] | None
    unknown_seconds: FiniteFloat = Field(ge=0)
    known_seconds: FiniteFloat = Field(ge=0)
    conflict_seconds: FiniteFloat = Field(ge=0)
    covered_session_seconds: FiniteFloat = Field(ge=0)
    session_total_seconds: FiniteFloat = Field(ge=0)
    stage_overlap_seconds: FiniteFloat | None
    session_overlap_seconds: FiniteFloat = Field(ge=0)
    between_sessions_seconds: FiniteFloat = Field(ge=0)
    estimated_asleep_seconds: FiniteFloat | None
    timed_asleep_seconds: FiniteFloat | None
    estimate_minus_timed_asleep_seconds: FiniteFloat | None


class SourceValueFields[Method, Item: Observation, TimeBasis](BaseModel):
    model_config = ConfigDict(extra="forbid")
    metric: Metric
    source: str
    source_metadata: JsonValue
    definition: str
    unit: Literal["count", "s", "bpm", "ms", "%"]
    time_basis: TimeBasis
    method_version: Method
    value: FiniteFloat | None
    state: Literal["measured", "estimated", "conflict", "no_value"]
    uncertainties: list[str]
    observations: list[Item]
    measurement_metadata: JsonValue | None = None
    sleep: SleepEvidence | None = None


class SourceValue(SourceValueFields[DailyMethod, Observation, DailyTimeBasis]):
    pass


class ManualObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    record: str
    value: FiniteFloat
    measured_at: str


class ManualProfileFields[Method](BaseModel):
    model_config = ConfigDict(extra="forbid")
    metric: str
    source: Literal["manuel"]
    method_version: Method
    time_basis: Literal["latest_before_day_stop"]
    observations: list[ManualObservation]
    unit: Literal["kg", "cm", "%"]
    value: FiniteFloat | None
    uncertainties: list[str]


class ManualProfile(ManualProfileFields[DailyMethod]):
    pass


class CanonicalDay(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: str
    timezone: str
    method_version: DailyMethod
    day_seconds: FiniteFloat = Field(ge=0)
    streams: list[SourceValue]
    manual_profile: list[ManualProfile]
    missing_metrics: list[Metric]
    source_selection: Literal["none"]
    intraday_samples: Literal["not_used_as_daily_summaries"]


class CandidateObservation(Observation):
    evidence_id: str | None = None
    evidence: Evidence | None = None
    evidence_members: tuple[str, ...] | None = None


class CandidateStream(SourceValueFields[SelectedMethod, CandidateObservation, CandidateTimeBasis]):
    provider: str


class CandidateManualProfile(ManualProfileFields[SelectedMethod]):
    pass


class CandidateAlternative(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    source: str
    provider: str
    value: Value
    definition: str | None


class CandidateCell(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    metric: Metric
    selected: Selection | None
    value: Value | None
    unit: Unit
    definition: str | None
    method_version: str | None
    missing_reason: str | None
    evidence: Evidence
    alternatives: tuple[CandidateAlternative, ...]
    rival_records: int = Field(ge=0)


class CandidateScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    read_archives: tuple[str, ...]
    skipped: tuple[tuple[str, str], ...]


class CandidateSleepSession(Span):
    key: str
    session_id: str
    selected: Selection
    method_version: str
    value: FiniteFloat | None
    assumptions: tuple[str, ...]
    evidence: Evidence
    role: Literal["main", "additional"]


class CandidateSleep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal["listed", "none", "daily_total_only", "over_limit"]
    total_seconds: FiniteFloat | None
    main_session_key: str | None
    main_by: Literal["rule", "user"] | None
    choice_stale: bool
    sessions: tuple[CandidateSleepSession, ...]


class SelectedDayContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selected: dict[Metric, CandidateCell]
    scope: CandidateScope
    sleep: CandidateSleep
    streams: list[CandidateStream]


class CanonicalSelectedDay(SelectedDayContent):
    date: str
    timezone: str
    method_version: SelectedMethod
    selection_key: str = Field(pattern=r"^[0-9a-f]{16}$")
    day_seconds: FiniteFloat = Field(ge=0)
    manual_profile: list[CandidateManualProfile]
    missing_metrics: list[Metric]
    selected_missing_metrics: list[Metric]
    source_selection: Literal["core"]
    intraday_samples: Literal["not_used_as_daily_summaries"]
    input_rows: int = Field(ge=0)
    input_bytes: int = Field(ge=0)
    input_members: tuple[tuple[str, str, int, tuple[str, ...]], ...] | None = Field(
        default=None, exclude=True
    )


@dataclass(frozen=True)
class SelectedBuildRequest:
    day: date
    timezone: str
    selection_key: str
    prepared: PreparedDayInputs | None = field(default=None, kw_only=True)
    builder: AdmissionBuilder | None = field(default=None, kw_only=True)


_prepared_day: ContextVar[tuple[AsyncSession, SelectedBuildRequest] | None] = ContextVar(
    "prepared_selected_day", default=None
)


@contextmanager
def bind_prepared_day(session: AsyncSession, request: SelectedBuildRequest):
    token = _prepared_day.set((session, request))
    try:
        yield
    finally:
        _prepared_day.reset(token)


def prepared_day_inputs(
    session: AsyncSession, day: date, timezone: str, selection_key: str
) -> PreparedDayInputs | None:
    binding = _prepared_day.get()
    if binding is None:
        return None
    owner, request = binding
    if owner is session and (request.day, request.timezone, request.selection_key) == (
        day,
        timezone,
        selection_key,
    ):
        return request.prepared
    return None


class CollectSelected(Protocol):
    def __call__(
        self,
        budget: DailyInputBudget,
        /,
        *,
        refused: frozenset[str] = frozenset(),
        summary_capture: SummaryCapture,
    ) -> Awaitable[SelectedDayContent]: ...


class SelectedDayBuilder(Protocol):
    async def __call__(
        self,
        session: AsyncSession,
        day: date,
        timezone: str,
        *,
        budget: DailyInputBudget | None = None,
        builder: AdmissionBuilder | None = None,
    ) -> CanonicalSelectedDay: ...


@dataclass(frozen=True)
class ReplayRequest:
    """One window's replay: the paid memo, its dates and zone, the request's builder and
    summary capture to fill, each day's paid winning choice and the staged exceptional
    wake ranges of midnight-rollback dates (request-local, never stored)."""

    paid: PaidReplay
    dates: tuple[date, ...]
    timezone: str
    builder: AdmissionBuilder
    summary_capture: SummaryCapture
    sleep_choices: Mapping[date, StagedChoice] = field(default_factory=dict)
    wake_ranges: Mapping[date, tuple[tuple[datetime, datetime], ...]] = field(default_factory=dict)
    # Receives each staged exceptional book's seal record under (date, "staged").
    seals: dict = field(default_factory=dict, repr=False)
    # A daily transfer's direct archives, already read (traced, into ``builder``) by its
    # own live collection: by archive name, the (read, trace) pairs to collect instead of
    # reading them again. ``None``: the replay reads its paid direct archives itself.
    direct: Mapping[str, tuple] | None = field(default=None, repr=False)
    # A daily transfer's choice events (rows of its item statement, any provider), from
    # which each day's latest choice for the replay's own sleep winner is taken.
    # ``None``: ``sleep_choices`` holds the charged choices.
    choice_events: tuple | None = field(default=None, repr=False)


@dataclass
class LiveDirect:
    """A daily transfer's request-local capture of its live collection: the dashboard
    reads every direct archive traced into ``builder`` (its own statements, no second
    read) and leaves the (read, trace) pairs here by archive name, with the archives it
    read and the scopes it skipped. The transfer's replay collects them as read."""

    builder: AdmissionBuilder
    reads: dict[str, tuple] = field(default_factory=dict)
    read_archives: tuple[str, ...] = ()
    skipped: dict[str, str] = field(default_factory=dict)
    done: bool = False

    def collected(self, reads: Mapping[str, list], read: list[str], skipped: dict) -> None:
        self.reads = {name: tuple(pairs) for name, pairs in reads.items()}
        self.read_archives = tuple(read)
        self.skipped = dict(skipped)
        self.done = True


class ReplaySelected(Protocol):
    """Replay the selected collection of a window from paid inputs into its builder.

    Policy and the native adapters belong to the dashboard package; interpretation only
    supplies the paid memo, the request's builder and the summary capture to fill."""

    def __call__(
        self, session: AsyncSession, request: ReplayRequest, /
    ) -> Awaitable[ReplayedSelection]: ...


type MemberRows = tuple[tuple[str, str, int, tuple[str, ...]], ...]


class SleepStaging(Protocol):
    """The window's side of selected sleep staging (midnight-rollback dates only).

    ``room`` is the request-only room of each staged date. ``load`` transfers and decodes
    the admitted staged raw documents once, into the window's own memo, and returns the
    staged payment that the exceptional reads replay from: the window's later load then
    transfers none of them again."""

    room: tuple[int, int]

    def load(
        self,
        session: AsyncSession,
        staged: Mapping[date, MemberRows],
        facts: Mapping[str, tuple[str, str, bool]],
        /,
    ) -> Awaitable[PaidReplay]:
        """``facts``: each staged raw input's described kind, version and eligibility (by
        native ID): its body is transferred only where all of them, and its cost, hold."""
        ...


class StageSleep(Protocol):
    """Stage the exceptional wake ranges of a window's midnight-rollback dates: one
    descriptor batch over those exact ranges, each date admitted on its own before any
    transfer, then the accepted projections replayed from ``staging``'s memo. Returns
    the staged cache item of each exceptional date."""

    def __call__(
        self, session: AsyncSession, items: list[dict], timezone: str, staging: SleepStaging, /
    ) -> Awaitable[dict[date, dict]]: ...


@dataclass(frozen=True)
class SleepChoiceRead:
    event_id: int
    key: str
    action: str
    size: int


@dataclass(frozen=True)
class StagedChoice:
    """The latest winning choice event of a day, charged with that day's winning sleep
    scope before the window's admission. ``provider`` is the cached winner it addresses."""

    scope: str
    provider: str
    read: SleepChoiceRead


@dataclass(frozen=True)
class ReplayedSleep:
    """A replayed day's selected sleep group and its roles (request-local, never stored)."""

    state: str
    provider: str | None
    main_key: str | None
    main_by: str | None
    choice_stale: bool
    sessions: tuple[tuple[str, float | None], ...]


@dataclass(frozen=True)
class ReplayedSelection:
    days: object = field(repr=False)
    sleep: Mapping[date, ReplayedSleep]
    # Each staged midnight-rollback date's selected sleep, sealed from its exact ranges.
    exceptional: Mapping[date, AdmissionBook] = field(default_factory=dict)
    # Each day's replayed selected cells and direct streams exactly as a cached card spells
    # them ({"selected": {metric: cell}, "streams": [direct stream]}, JSON form; a cell the
    # replay cannot publish is absent). The card's cells and direct streams are claims.
    outward: Mapping[date, Mapping[str, Any]] = field(default_factory=dict)
    # The Apple sleep groups the replay itself read and validated from its paid fragment
    # transfer, in producer order (each group's inputs once): the selected sleep view's
    # session evidence, never a second recovery read.
    apple_sleep: tuple[SleepInput, ...] = ()


@dataclass(frozen=True)
class SelectedBuildContext:
    selection_key: str
    build: SelectedDayBuilder
    account_inputs: bool = field(default=False, kw_only=True)
    qualify: Callable[[dict, date, date, set[str]], Awaitable[DaySelections]] = field(kw_only=True)
    project_sleep: Callable[[AsyncSession, dict, str, DailyInputBudget], Awaitable[dict]] | None = (
        field(default=None, kw_only=True)
    )
    stage_sleep: StageSleep | None = field(default=None, kw_only=True)
    sleep_choices: (
        Callable[[AsyncSession, dict], Awaitable[dict[date, SleepChoiceRead | None]]] | None
    ) = field(default=None, kw_only=True)
    prepare: (
        Callable[
            [AsyncSession, tuple[date, ...], str],
            Awaitable[dict[date, PreparedDayInputs] | None],
        ]
        | None
    ) = field(default=None, kw_only=True)
    replay: ReplaySelected | None = field(default=None, kw_only=True)
    # The configured archives that publish daily values (Google first): with the request's
    # metrics, the matrix every requested occurrence is frozen from before membership.
    daily_archives: tuple[str, ...] = field(default=("google",), kw_only=True)
    # Direct archives' normalized candidate existence by date, as arms of the window's
    # descriptor statement: (days relation, scopes) -> {metric: [select]}.
    presence: Callable[[Any, list[str]], Mapping[str, list[Any]]] | None = field(
        default=None, kw_only=True
    )
    # The verifying read's recheck of the direct candidates a replay compared with its
    # payment (normalized rows, raw versions, guards and bindings), in the same snapshot.
    verify_direct: (
        Callable[[AsyncSession, PaidReplay, tuple[date, ...], str], Awaitable[None]] | None
    ) = field(default=None, kw_only=True)
