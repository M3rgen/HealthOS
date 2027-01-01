"""Dashboard projections; optional keys preserve create/list and source variants."""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from .reader_coverage import UnavailableReader


class Measurement(TypedDict):
    id: str
    metric: str
    value: Decimal
    measured_at: datetime
    source: str
    flags: NotRequired[list[str]]


class MeasurementFlag(TypedDict):
    id: str
    flags: list[str]
    changed: bool


class Workout(TypedDict):
    id: str
    exercise_type: str | None
    start_time: datetime
    end_time: datetime
    duration_seconds: float | None
    calories_kcal: float | None
    distance_meters: float | None
    source: str | None
    source_code: str
    provider: str
    priority: str
    group: str | None
    alternatives: list[dict[str, Any]]
    # A ready FIT track exists; the track endpoint takes this row's ``id``.
    has_track: bool


class WorkoutTrackSummary(TypedDict):
    """Seconds, meters and m/s; ``bounds`` is [south, west, north, east] in degrees."""

    start_time: str | None
    elapsed_seconds: float
    moving_seconds: float
    distance: float
    average_speed: float | None
    maximum_speed: float | None
    ascent: float | None
    descent: float | None
    bounds: list[float] | None


class WorkoutTrackBody(TypedDict):
    """Columns are equal-length arrays per field; a channel without data is absent."""

    workout_id: str
    exercise_type: str | None
    method_version: int
    summary: WorkoutTrackSummary
    source_point_count: int
    point_count: int
    samples: dict[str, list[float | None]]
    laps: dict[str, list[float | None]]
    events: dict[str, list[float | str | None]]


class WorkoutTrackView(TypedDict):
    track: WorkoutTrackBody | None


HrvDefinition = Literal["SDNN", "RMSSD"]


class DashboardDay(TypedDict):
    date: str
    steps: int | float | None
    sleep_seconds: float | None
    sleep_assumptions: list[str]
    resting_bpm: float | None
    hrv_ms: float | None
    hrv_definition: HrvDefinition | None
    spo2: float | None
    partial: bool
    sources: dict[str, Any]
    status: str


# Where a body measurement came from: entered by hand, read from a device archive (Google,
# Apple), or the sample data. A closed set; ``source`` stays the display label.
BodyOrigin = Literal["manual", "device", "sample"]


class ProfileMeasurement(TypedDict):
    metric: str
    value: float | None
    measured_at: datetime
    source: str
    # Only in the dashboard's own HTTP response (``dashboard_data(profile_origin=True)``):
    # what Umay's daily read receives is a privacy-relevant transfer and stays without it.
    origin: NotRequired[BodyOrigin]
    uncertainties: NotRequired[list[str]]


class BodyPoint(TypedDict):
    measured_at: datetime
    value: float | None
    source: str
    origin: BodyOrigin
    uncertainties: list[str]


class BodyUnreadable(TypedDict):
    """A record without a readable value: from its time until the next point, the profile
    leaves its source's older values out and shows ``profile`` (null: nothing)."""

    measured_at: datetime
    source: str
    origin: BodyOrigin
    profile: BodyPoint | None


class BodySeries(TypedDict):
    """Points in the window, oldest first; ``before`` is the newest point earlier than it."""

    points: list[BodyPoint]
    before: BodyPoint | None
    # Oldest first; the first may be earlier than the window, when it is newer than ``before``.
    unreadable: list[BodyUnreadable]
    # More measurement times than ``point_limit`` in the window itself, or more rows of one
    # source than the read may fetch: only the newest are listed and ``before`` is null, because
    # the older part of the window was not read.
    truncated: bool


class BodyMetrics(TypedDict):
    height: BodySeries
    weight: BodySeries
    body_fat: BodySeries
    muscle: BodySeries


class BodyMeasurements(TypedDict):
    timezone: str
    start_date: date
    end_date: date
    point_limit: int
    metrics: BodyMetrics


class Dashboard(TypedDict):
    unavailable_readers: NotRequired[list[UnavailableReader]]
    timezone: str
    start_date: date
    end_date: date
    days: list[DashboardDay]
    profile: dict[str, ProfileMeasurement]
    charts: dict[str, Any]
    precedence: dict[str, Any]
    selection_key: str
    sleep_method: str


class HistoryDay(TypedDict):
    date: str
    value: int | float | None
    partial: bool


class History(TypedDict):
    metric: str
    page: int
    total_pages: int
    start_date: date
    end_date: date
    earliest_date: date | None
    latest_date: date | None
    timezone: str
    days: list[HistoryDay]


class SleepSessionRow(TypedDict):
    key: str
    start: str
    end: str
    start_local: str
    end_local: str
    asleep_seconds: float | None
    elapsed_seconds: float
    role: Literal["main", "additional"]
    overlaps_main: bool
    choosable: bool
    unchoosable_reason: Literal["invalid_interval", "duplicate_key", "source_too_long"] | None
    assumptions: list[str]
    method_version: str


class SleepSourceRef(TypedDict):
    source: str
    label: str
    provider: str


class SleepOtherSource(SleepSourceRef):
    value: float
    sessions: int | None


class SleepDay(TypedDict):
    date: str
    partial: bool
    total_seconds: float | None
    source: SleepSourceRef | None
    sessions_state: Literal["listed", "none", "daily_total_only", "over_limit"]
    main_by: Literal["rule", "user"] | None
    choice_stale: bool
    sessions: list[SleepSessionRow]
    other_sources: list[SleepOtherSource]


class SleepView(TypedDict):
    timezone: str
    start_date: date
    end_date: date
    main_sleep_rule: Literal["main_sleep/1"]
    main_sleep_min_seconds: Literal[10800]
    days: list[SleepDay]
    unavailable_readers: NotRequired[list[UnavailableReader]]


class SleepChoiceResult(TypedDict):
    changed: bool
    day: SleepDay


class BaselineStatistics(TypedDict):
    count: int
    median: float | None
    mad: float | None
    minimum: float | None
    maximum: float | None
    p10: float | None
    p90: float | None


class BaselineRow(TypedDict):
    state: Literal["insufficient", "unavailable", "available"]
    provider: NotRequired[str]
    evidence_digest: NotRequired[str]
    metric: str
    source: str
    definition: str
    unit: str
    method_version: str
    method_details: dict[str, Any]
    time_basis: str
    reason_codes: list[str]
    date: str
    value: float | None
    eligible: bool
    support_days: int
    expected_days: int
    minimum_support: int
    statistics: BaselineStatistics
    percentile: float | None
    robust_z: float | None


class DashboardBaseline(TypedDict):
    date: str
    timezone: str
    state: Literal["ready", "refused"]
    refusal: str | None
    method: Literal["median-mad-linear-quantile-midrank/2"]
    band: Literal["p10_p90"]
    lookback_days: int
    required_days: int
    basis: NotRequired[Literal["streams"]]
    selection_key: NotRequired[str]
    not_comparable: NotRequired[dict[str, str]]
    rows: list[BaselineRow]
    provider_scope: dict[str, Any]
