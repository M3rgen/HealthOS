"""API-1 unified health read values and call-scoped evidence receipts."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from secrets import token_hex
from typing import ClassVar, Literal, cast
from zoneinfo import ZoneInfo

from app.core import plugin_evidence_codec as codec
from app.core.plugin_evidence_codec import (
    MAX_CIVIL_DAYS,
    MAX_TREE_BYTES,
    REF,
    WireError,
    WireValue,
    canonical_digest,
    check_evidence,
    civil_interval,
    decode_json,
    encode_json,
    evidence_for,
    number_atom,
    parse_date,
    parse_instant,
    read_schema,
    sorted_unique,
    wire_data,
)
from app.core.plugin_paths import tool_name
from app.core.plugin_validation import PluginValidationError
from app.core.providers import APPLE, DEMO, GARMIN, GOOGLE, PROVIDERS, known_source

CivilWindow = codec.CivilWindow
Evidence = codec.Evidence
MAX_EVIDENCE_IDS = codec.MAX_EVIDENCE_IDS
instant_text = codec.instant_text
instant_us = codec.instant_us

HEALTH_RESPONSE_BYTES = 256 * 1024
MAX_SLEEP_ROWS = 256
MAX_READS = 32
HEALTH_CONTEXTS = ("metric", "job", "route", "read_tool")
READER_DAILY_METHOD = "plugin/daily/1"
DailyMetric = Literal["resting_bpm", "hrv_ms", "steps", "spo2"]
HealthMetric = Literal[DailyMetric, "sleep_sessions"]
DAILY_METRICS = ("resting_bpm", "hrv_ms", "steps", "spo2")
_PROVIDER_ORIGIN_METRICS = ("steps", "spo2")
HealthContext = Literal["metric", "job", "route", "read_tool"]
Ref = str
HealthErrorCode = Literal[
    "unsupported_contract",
    "invalid_window",
    "window_outside_metric",
    "unsupported_metric",
    "health_declaration_required",
    "read_context_unavailable",
    "reader_scope_unsupported",
    "recursive_call",
    "metric_input_budget",
    "metric_output_budget",
    "plugin_unavailable",
    "runtime_capacity",
    "callback_timeout",
]
ResultCode = Literal[
    "insufficient_input",
    "partial_coverage",
    "mixed_definition",
    "unavailable",
    "estimated",
]
MissingCode = Literal["no_selected_measurement", "unavailable", "insufficient_input"]
SleepAssumption = Literal[
    "invalid_sessions_skipped",
    "numeric_overflow:sleep_estimate",
    "from_normalized_columns",
    "duration_from_payload",
    "awake_unknown",
    "overlap_estimated",
]
ArchiveCode = Literal["google", "garmin", "demo", "apple", "fit"]
DailyDefinition = Literal[
    "resting_heart_rate",
    "RMSSD",
    "SDNN",
    "daily_step_total",
    "daily_average",
    "mean_distinct_timestamps",
]
Definition = Literal[DailyDefinition, "estimated_asleep_duration"]
DailyUnit = Literal["bpm", "ms", "count", "percent"]
Unit = Literal[DailyUnit, "s"]
MEASURES: dict[HealthMetric, tuple[Unit, tuple[Definition, ...]]] = {
    "resting_bpm": ("bpm", ("resting_heart_rate",)),
    "hrv_ms": ("ms", ("RMSSD", "SDNN")),
    "sleep_sessions": ("s", ("estimated_asleep_duration",)),
    "steps": ("count", ("daily_step_total",)),
    "spo2": ("percent", ("daily_average", "mean_distinct_timestamps")),
}
_SPO2_DEFINITIONS = {
    APPLE: "mean_distinct_timestamps",
    GOOGLE: "daily_average",
    GARMIN: "daily_average",
    DEMO: "daily_average",
}
_REDACTED_SOURCE = re.compile(r"OTHER\.[0-9a-f]{16}")
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_RAW_IDS = {
    "GOOGLE": re.compile(rf"raw\.google\.{_UUID}\.[0-9a-f]{{64}}"),
    "GARMIN": re.compile(r"raw\.garmin\.[1-9][0-9]{0,18}\.[0-9a-f]{64}"),
    "APPLE": re.compile(r"raw\.apple\.[1-9][0-9]{0,18}\.[0-9a-f]{64}"),
}
_PROJECTED_IDS = {
    (provider, metric): re.compile(
        rf"projection\.{provider.lower()}\.{kind}\.{_UUID}\.[0-9a-f]{{64}}"
    )
    for provider, spo2_kind in (
        ("APPLE", "oxygen-saturation"),
        ("GARMIN", "spo2"),
        ("DEMO", "spo2"),
    )
    for metric, kind in (("steps", "steps"), ("spo2", spo2_kind))
}
_GARMIN_DAILY_BRANCHES = {"steps": "steps.totalSteps", "spo2": "spo2.averageSpO2"}
ValidationBranch = Literal[
    "daily-summaries.heartRate.restingValue",
    "heart-rate.restingHeartRate",
    "hrv-summaries.lastNightAvg",
    "hrv.hrvSummary.lastNightAvg",
    "sleep",
    "sleep-summaries",
    "steps.totalSteps",
    "spo2.averageSpO2",
]


class HealthReadError(ValueError):
    def __init__(self, code: HealthErrorCode):
        self.code: HealthErrorCode = read_schema(HealthErrorCode, code)
        super().__init__(self.code)


def window_bounds(
    window: CivilWindow, *, now: datetime | None = None, days: int = MAX_CIVIL_DAYS
) -> tuple[datetime, datetime]:
    try:
        return civil_interval(window, now=now, days=days)
    except WireError:
        raise HealthReadError("invalid_window") from None


@dataclass(frozen=True, slots=True)
class SkippedArchive(WireValue):
    archive: ArchiveCode
    reason: Literal["no_daily_reader", "disabled"]


@dataclass(frozen=True, slots=True)
class Scope(WireValue):
    reader: Literal["dashboard_daily", "dashboard_sleep_sessions"]
    read_archives: tuple[ArchiveCode, ...]
    skipped: tuple[SkippedArchive, ...]


@dataclass(frozen=True, slots=True)
class Policy(WireValue):
    version: Literal["source_precedence/1"]
    category: Literal["health"]
    order: tuple[str, ...]
    tie: Literal["reader_order"]


@dataclass(frozen=True, slots=True)
class Coverage(WireValue):
    kind: Literal["selected_value_presence"]
    requested_days: int
    closed_days: int
    closed_with_value: int
    partial_today: bool
    today_with_value: bool | None
    missing_days: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Selection(WireValue):
    source: str
    provider: str


@dataclass(frozen=True, slots=True)
class ReaderOrigin(WireValue):
    kind: Literal["plugin_reader"]
    plugin_id: str
    reader_id: str
    release_digest: str


@dataclass(frozen=True, slots=True)
class ReaderSelection(Selection):
    origin: ReaderOrigin


@dataclass(frozen=True, slots=True)
class Day(WireValue):
    date: str
    selected: Selection | ReaderSelection | None
    value: float | None
    unit: DailyUnit
    definition: DailyDefinition | None
    method_version: str | None
    missing_reason: MissingCode | None
    evidence: Evidence
    ref: Ref


@dataclass(frozen=True, slots=True)
class Sleep(WireValue):
    _wire_optional_nulls: ClassVar[tuple[str, ...]] = ("role", "main_by")

    session_id: str
    start: str
    end: str
    wake_date: str
    selected: Selection
    value: float | None
    unit: Literal["s"]
    definition: Literal["estimated_asleep_duration"]
    method_version: str
    assumptions: tuple[SleepAssumption, ...]
    missing_reason: MissingCode | None
    evidence: Evidence
    ref: Ref
    role: Literal["main", "additional"] | None = None
    main_by: Literal["rule", "user"] | None = None


@dataclass(frozen=True, slots=True)
class SelectionGroup(WireValue):
    selected: Selection | ReaderSelection
    definition: Definition
    method_version: str
    unit: Unit
    days: int


@dataclass(frozen=True, slots=True, kw_only=True)
class ReadHeader(WireValue):
    contract_version: Literal[1]
    metric: HealthMetric
    window: CivilWindow
    cutoff_at: str
    scope: Scope
    policy: Policy
    coverage: Coverage
    ref: Ref


@dataclass(frozen=True, slots=True, kw_only=True)
class Page[T: (Day, Sleep)](ReadHeader):
    rows: tuple[T, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class CoverageRead(ReadHeader):
    selections: tuple[SelectionGroup, ...]
    evidence: Evidence


HealthResponse = Page[Day] | Page[Sleep] | CoverageRead
HealthRow = Day | Sleep


def _check_source(source: str) -> None:
    if not known_source(source) and _REDACTED_SOURCE.fullmatch(source) is None:
        raise WireError("invalid_wire")


def check_policy(policy: Policy) -> None:
    for source in policy.order:
        _check_source(source)


def check_measure(
    metric: HealthMetric, unit: Unit, definition: Definition | None, selected: Selection | None
) -> None:
    expected_unit, definitions = MEASURES[metric]
    if unit != expected_unit:
        raise WireError("invalid_wire")
    if selected is None:
        if metric == "sleep_sessions" or definition is not None:
            raise WireError("invalid_wire")
        return
    _check_source(selected.source)
    if definition not in definitions:
        raise WireError("invalid_wire")
    if isinstance(selected, ReaderSelection):
        _check_reader_selection(metric, selected)
    elif metric == "spo2" and definition != _SPO2_DEFINITIONS.get(selected.provider):
        raise WireError("invalid_wire")


def _check_reader_selection(metric: HealthMetric, selected: ReaderSelection) -> None:
    origin = selected.origin
    if (
        metric == "sleep_sessions"
        or origin.kind != "plugin_reader"
        or type(origin.plugin_id) is not str
        or type(origin.reader_id) is not str
        or type(origin.release_digest) is not str
        or not codec.HEX64.fullmatch(origin.release_digest)
        or (
            selected.provider not in (*PROVIDERS, DEMO)
            and _REDACTED_SOURCE.fullmatch(selected.provider) is None
        )
    ):
        raise WireError("invalid_wire")
    try:
        tool_name(origin.plugin_id, origin.reader_id)
    except PluginValidationError:
        raise WireError("invalid_wire") from None


def check_selection_method(selected: Selection | None, method: str | None) -> None:
    if isinstance(selected, ReaderSelection) and method != READER_DAILY_METHOD:
        raise WireError("invalid_wire")


def reader_witness(
    origin: ReaderOrigin,
    day: str,
    metric: DailyMetric,
    unit: Unit,
    definition: Definition | None,
    value: int | float,
) -> str:
    parse_date(day)
    return "reader." + canonical_digest(
        "reader",
        (
            origin.plugin_id,
            origin.reader_id,
            origin.release_digest,
            day,
            metric,
            unit,
            definition,
            READER_DAILY_METHOD,
            number_atom(value),
        ),
    )


def _check_row_witnesses(metric: HealthMetric, day: str, row: "Day | Member") -> None:
    if not isinstance(row.selected, ReaderSelection):
        _check_core_witnesses(metric, row.selected, row.evidence.ids)
        return
    check_selection_method(row.selected, row.method_version)
    if metric == "sleep_sessions" or row.value is None:
        raise WireError("invalid_wire")
    key = reader_witness(row.selected.origin, day, metric, row.unit, row.definition, row.value)
    if row.evidence != evidence_for((key,)):
        raise WireError("invalid_wire")


def _check_coverage(header: ReadHeader) -> None:
    coverage, window = header.coverage, header.window
    days = (parse_date(window.until) - parse_date(window.first)).days
    today = parse_instant(header.cutoff_at).astimezone(ZoneInfo(window.timezone)).date().isoformat()
    partial = window.first <= today < window.until
    missing = coverage.missing_days
    if (
        coverage.requested_days != days
        or coverage.partial_today != partial
        or (coverage.today_with_value is None) == partial
        or coverage.closed_days != days - partial
        or not 0 <= coverage.closed_with_value <= coverage.closed_days
        or len(missing) != coverage.closed_days - coverage.closed_with_value
        or missing != sorted_unique(missing)
        or any(
            not window.first <= parse_date(day).isoformat() < min(today, window.until)
            for day in missing
        )
    ):
        raise WireError("invalid_wire")


def _check_sleep_days(header: ReadHeader, rows: tuple[Sleep, ...]) -> None:
    coverage = header.coverage
    first = parse_date(header.window.first)
    closed = {(first + timedelta(days=index)).isoformat() for index in range(coverage.closed_days)}
    present = {row.wake_date for row in rows if row.value is not None}
    if closed - present != set(coverage.missing_days):
        raise WireError("invalid_wire")
    if coverage.partial_today:
        today = (first + timedelta(days=coverage.closed_days)).isoformat()
        if (today in present) != coverage.today_with_value:
            raise WireError("invalid_wire")


def _check_rows(header: ReadHeader, rows: tuple[HealthRow, ...]) -> None:
    if header.metric == "sleep_sessions":
        if len(rows) > MAX_SLEEP_ROWS:
            raise WireError("metric_output_budget")
        sleeps = cast(tuple[Sleep, ...], rows)
        keys = tuple((row.wake_date, row.end, row.start, row.session_id) for row in sleeps)
        if keys != tuple(sorted(set(keys))):
            raise WireError("invalid_wire")
        _check_sleep_days(header, sleeps)
    else:
        first = parse_date(header.window.first)
        days = cast(tuple[Day, ...], rows)
        expected = tuple(
            (first + timedelta(days=index)).isoformat()
            for index in range(header.coverage.requested_days)
        )
        closed = days[:-1] if header.coverage.partial_today else days
        if (
            tuple(row.date for row in days) != expected
            or tuple(row.date for row in closed if row.value is None)
            != header.coverage.missing_days
            or (
                header.coverage.partial_today
                and (days[-1].value is not None) != header.coverage.today_with_value
            )
        ):
            raise WireError("invalid_wire")
    for row in rows:
        check_evidence(row.evidence)
        if not REF.fullmatch(row.ref) or (row.value is not None and not row.evidence.count):
            raise WireError("invalid_wire")
        if isinstance(row, Day):
            _check_day(header.metric, row)
        else:
            _check_sleep(header.window, row)


def _check_day(metric: HealthMetric, row: Day) -> None:
    if row.value is None:
        valid = (
            row.selected is None
            and row.definition is None
            and row.method_version is None
            and row.missing_reason == "no_selected_measurement"
            and not row.evidence.count
        )
    else:
        valid = (
            bool(row.method_version) and row.missing_reason is None and row.definition is not None
        )
    if not valid:
        raise WireError("invalid_wire")
    check_measure(metric, row.unit, row.definition, row.selected)
    _check_row_witnesses(metric, row.date, row)


def _check_sleep(window: CivilWindow, row: Sleep) -> None:
    _check_source(row.selected.source)
    _check_core_witnesses("sleep_sessions", row.selected, row.evidence.ids)
    start, end = parse_instant(row.start), parse_instant(row.end)
    try:
        wake = end.astimezone(ZoneInfo(window.timezone)).date().isoformat()
    except OverflowError:
        raise WireError("invalid_wire") from None
    if (
        start >= end
        or wake != row.wake_date
        or not window.first <= wake < window.until
        or not row.method_version
        or (row.value is None) != (row.missing_reason is not None)
        or row.session_id != session_id(row)
    ):
        raise WireError("invalid_wire")


def _reader_zero(row: Day, value: object) -> Day:
    # Validate through the usual schema first. Only a reader's delivered day keeps the sign.
    if isinstance(row.selected, ReaderSelection) and row.value == 0.0 and type(value) is float:
        return replace(row, value=value)
    return row


def read_daily_row(data: dict) -> Day:
    return _reader_zero(read_schema(Day, data), data["value"])


def read_daily_page(data: dict) -> Page[Day]:
    page: Page[Day] = read_schema(Page[Day], data)
    rows = tuple(
        _reader_zero(row, raw["value"]) for row, raw in zip(page.rows, data["rows"], strict=True)
    )
    return replace(page, rows=rows)


def _read_response(data: dict, *, coverage: bool) -> HealthResponse:
    sleeping = data.get("metric") == "sleep_sessions"
    response: HealthResponse
    if coverage or sleeping:
        response = read_schema(CoverageRead if coverage else Page[Sleep], data)
    else:
        response = read_daily_page(data)
    window_bounds(response.window, now=parse_instant(response.cutoff_at))
    _check_coverage(response)
    check_policy(response.policy)
    skipped = tuple(entry.archive for entry in response.scope.skipped)
    if (
        not REF.fullmatch(response.ref)
        or response.scope.reader != ("dashboard_sleep_sessions" if sleeping else "dashboard_daily")
        or skipped != sorted_unique(skipped)
        or set(skipped).intersection(response.scope.read_archives)
    ):
        raise WireError("invalid_wire")
    if isinstance(response, CoverageRead):
        check_evidence(response.evidence)
        _check_groups(response)
    else:
        _check_rows(response, response.rows)
    return response


def _check_groups(response: CoverageRead) -> None:
    check_coverage_groups(response.metric, response.coverage, response.selections)
    _check_coverage_witnesses(response)
    if response.metric != "sleep_sessions" and response.selections and not response.evidence.count:
        raise WireError("invalid_wire")


def check_coverage_groups(
    metric: HealthMetric, coverage: Coverage, groups: tuple[SelectionGroup, ...]
) -> None:
    present = coverage.closed_with_value + (coverage.today_with_value is True)
    limit = min(coverage.requested_days, present)
    keys = {(g.selected, g.definition, g.method_version, g.unit) for g in groups}
    if len(keys) != len(groups) or any(
        not 1 <= group.days <= limit or not group.method_version for group in groups
    ):
        raise WireError("invalid_wire")
    for group in groups:
        check_measure(metric, group.unit, group.definition, group.selected)
        check_selection_method(group.selected, group.method_version)
    if metric != "sleep_sessions" and sum(group.days for group in groups) != present:
        raise WireError("invalid_wire")


def _check_coverage_witnesses(response: CoverageRead) -> None:
    groups = response.selections
    reader_days = sum(group.days for group in groups if isinstance(group.selected, ReaderSelection))
    evidence = response.evidence
    # Daily witnesses are distinct by civil date and may fall beyond the visible sample.
    visible = sum(key.startswith("reader.") for key in evidence.ids)
    if not visible <= reader_days <= visible + evidence.count - len(evidence.ids):
        raise WireError("invalid_wire")
    if any(not isinstance(group.selected, ReaderSelection) for group in groups):
        # Core days can share evidence, but none of it is a reader witness.
        if evidence.count <= reader_days:
            raise WireError("invalid_wire")
    elif reader_days and reader_days != evidence.count:
        raise WireError("invalid_wire")


def coverage_groups(rows: Iterable[HealthRow]) -> tuple[SelectionGroup, ...]:
    """Count each measured date once per selection, definition, method and unit."""
    groups: dict[tuple[Selection, Definition, str, Unit], set[str]] = {}
    for row in rows:
        if (
            row.value is None
            or row.selected is None
            or row.definition is None
            or row.method_version is None
        ):
            continue
        key = (row.selected, row.definition, row.method_version, row.unit)
        day = row.date if isinstance(row, Day) else row.wake_date
        groups.setdefault(key, set()).add(day)
    return tuple(
        sorted((SelectionGroup(*key, len(days)) for key, days in groups.items()), key=encode_json)
    )


def _read_error(error: WireError) -> HealthReadError:
    return HealthReadError(
        "metric_output_budget" if str(error) == "metric_output_budget" else "unsupported_contract"
    )


def decode_health(data: bytes | str) -> HealthResponse:
    try:
        raw = decode_json(data, limit=HEALTH_RESPONSE_BYTES)
        if type(raw) is not dict:
            raise WireError("invalid_wire")
        return _read_response(raw, coverage="selections" in raw)
    except WireError as exc:
        raise _read_error(exc) from None


def encode_health(value: HealthResponse) -> bytes:
    try:
        data = encode_json(value, limit=HEALTH_RESPONSE_BYTES)
    except WireError as exc:
        raise _read_error(exc) from None
    decode_health(data)
    return data


def session_id(row: Sleep) -> str:
    return "s." + canonical_digest(
        "session",
        (
            row.selected.provider,
            row.selected.source,
            row.start,
            row.end,
            row.evidence.digest,
            row.method_version,
        ),
    )


@dataclass(frozen=True, slots=True)
class Invocation:
    owner: str
    generation: int
    invocation_id: str
    context: HealthContext
    metric_bounds: tuple[datetime, datetime] | None = None


@dataclass(frozen=True, slots=True)
class Member(WireValue):
    _wire_optional_nulls: ClassVar[tuple[str, ...]] = ("role", "main_by")

    metric: HealthMetric
    window: CivilWindow
    scope: Scope
    policy: Policy
    key: str
    start: str | None
    end: str | None
    wake_date: str | None
    selected: Selection | ReaderSelection | None
    value: float | None
    definition: Definition | None
    method_version: str | None
    unit: Unit
    assumptions: tuple[SleepAssumption, ...]
    missing_reason: MissingCode | None
    evidence: Evidence
    validation_branch: ValidationBranch | None = None
    role: Literal["main", "additional"] | None = None
    main_by: Literal["rule", "user"] | None = None


def _check_core_witnesses(
    metric: HealthMetric, selected: Selection | None, ids: tuple[str, ...]
) -> None:
    if metric not in _PROVIDER_ORIGIN_METRICS:
        if any(key.startswith("reader.") for key in ids):
            raise WireError("invalid_wire")
        return
    provider = selected.provider if selected is not None else ""
    raw = _RAW_IDS.get(provider)
    projection = _PROJECTED_IDS.get((provider, metric))
    for key in ids:
        if not (
            (raw is not None and raw.fullmatch(key))
            or (projection is not None and projection.fullmatch(key))
        ):
            raise WireError("invalid_wire")


def _check_branch(
    metric: HealthMetric, selected: Selection | None, branch: ValidationBranch | None
) -> None:
    if branch is None:
        return
    read_schema(ValidationBranch, branch)
    if selected is None or isinstance(selected, ReaderSelection) or selected.provider != "GARMIN":
        raise WireError("invalid_wire")
    if metric in _PROVIDER_ORIGIN_METRICS or branch in _GARMIN_DAILY_BRANCHES.values():
        if _GARMIN_DAILY_BRANCHES.get(metric) != branch:
            raise WireError("invalid_wire")


def check_member(member: Member) -> None:
    check_evidence(member.evidence)
    check_policy(member.policy)
    check_measure(member.metric, member.unit, member.definition, member.selected)
    if member.metric != "sleep_sessions" and (member.value is None) != (member.definition is None):
        raise WireError("invalid_wire")
    _check_row_witnesses(member.metric, member.key, member)
    if (
        member.metric in _PROVIDER_ORIGIN_METRICS
        and member.value is not None
        and not member.evidence.count
    ):
        raise WireError("invalid_wire")
    if (
        member.metric in _PROVIDER_ORIGIN_METRICS
        or member.validation_branch in _GARMIN_DAILY_BRANCHES.values()
        or isinstance(member.selected, ReaderSelection)
    ):
        _check_branch(member.metric, member.selected, member.validation_branch)


def _member(header: ReadHeader, row: HealthRow, branch: ValidationBranch | None) -> Member:
    _check_branch(header.metric, row.selected, branch)
    sleep = row if isinstance(row, Sleep) else None
    return Member(
        header.metric,
        header.window,
        header.scope,
        header.policy,
        row.session_id if isinstance(row, Sleep) else row.date,
        sleep.start if sleep else None,
        sleep.end if sleep else None,
        sleep.wake_date if sleep else None,
        row.selected,
        0.0 if row.value == 0.0 else row.value,
        row.definition,
        row.method_version,
        row.unit,
        sleep.assumptions if sleep else (),
        row.missing_reason,
        row.evidence,
        branch,
        sleep.role if sleep else None,
        sleep.main_by if sleep else None,
    )


def member_digest(member: Member) -> str:
    data = wire_data(member)
    data["value"] = number_atom(member.value)
    if member.validation_branch is None:
        del data["validation_branch"]
    return canonical_digest("member", data)


@dataclass(frozen=True, slots=True)
class ReceiptRead:
    response: HealthResponse
    members: tuple[Member, ...]
    evidence_ids: tuple[tuple[str, ...], ...]


class ReceiptLedger:
    """Keep full evidence behind opaque refs during exactly one invocation."""

    def __init__(self, invocation: Invocation, *, byte_limit: int = MAX_TREE_BYTES):
        self.invocation = invocation
        self.failure: Literal["metric_input_budget", "metric_output_budget"] | None = None
        self.closed = False
        self._remaining = min(byte_limit, MAX_TREE_BYTES)
        self._count = 0
        self._refs: dict[Ref, tuple[ReceiptRead, int | None]] = {}

    @property
    def exhausted(self) -> bool:
        return self.failure is not None

    def request(
        self, *, window: CivilWindow, now: datetime, metric: HealthMetric, contract_version: int
    ) -> None:
        self._check_request(window, now, metric, contract_version)
        if self.failure is not None:
            raise HealthReadError(self.failure)
        if self._count >= MAX_READS:
            self.failure = "metric_input_budget"
            raise HealthReadError("metric_input_budget")
        self._count += 1

    def _check_request(
        self, window: CivilWindow, now: datetime, metric: HealthMetric, contract_version: int
    ) -> None:
        if self.closed or self.invocation.context not in HEALTH_CONTEXTS:
            raise HealthReadError("read_context_unavailable")
        if type(contract_version) is not int or contract_version != 1:
            raise HealthReadError("unsupported_contract")
        if metric not in (*DAILY_METRICS, "sleep_sessions"):
            raise HealthReadError("unsupported_metric")
        start, stop = window_bounds(window, now=now)
        bounds = self.invocation.metric_bounds
        if self.invocation.context == "metric" and (
            bounds is None or start < bounds[0] or stop > bounds[1]
        ):
            raise HealthReadError("window_outside_metric")

    def issue(
        self,
        response: HealthResponse,
        *,
        rows: tuple[HealthRow, ...] | None = None,
        evidence_ids: Iterable[Iterable[str]] | None = None,
        validation_branches: tuple[ValidationBranch | None, ...] | None = None,
        reserved: bool = False,
    ) -> HealthResponse:
        """Issue atomically after a read; coverage supplies its underlying selected rows."""
        try:
            now = parse_instant(response.cutoff_at)
            if reserved:
                self._check_request(
                    response.window, now, response.metric, response.contract_version
                )
            else:
                self.request(
                    window=response.window,
                    now=now,
                    metric=response.metric,
                    contract_version=response.contract_version,
                )
            return self._issue(response, rows, evidence_ids, validation_branches)
        except WireError as exc:
            error = _read_error(exc)
            if error.code == "metric_output_budget":
                self.failure = "metric_output_budget"
            raise error from None
        except HealthReadError as exc:
            if exc.code in ("metric_input_budget", "metric_output_budget"):
                self.failure = exc.code
            raise

    def _issue(
        self,
        response: HealthResponse,
        rows: tuple[HealthRow, ...] | None,
        evidence_ids: Iterable[Iterable[str]] | None,
        validation_branches: tuple[ValidationBranch | None, ...] | None,
    ) -> HealthResponse:
        underlying = tuple(rows or ()) if isinstance(response, CoverageRead) else response.rows
        if len(underlying) > (
            MAX_SLEEP_ROWS if response.metric == "sleep_sessions" else MAX_CIVIL_DAYS
        ):
            raise HealthReadError("metric_output_budget")
        # Each token is scoped by this private map; no row ever retains the map itself.
        row_refs = tuple(token_hex(16) for _ in underlying)
        top = token_hex(16)
        identified = tuple(
            replace(row, ref=ref) for row, ref in zip(underlying, row_refs, strict=True)
        )
        if isinstance(response, Page):
            response = replace(response, rows=identified, ref=top)
        else:
            response = replace(response, ref=top)
        data = encode_json(response, limit=HEALTH_RESPONSE_BYTES)
        response = decode_health(data)
        retained_size = len(data)
        if isinstance(response, CoverageRead):
            schema = tuple[Sleep, ...] if response.metric == "sleep_sessions" else tuple[Day, ...]
            rows_json = encode_json(identified)
            retained_size += len(rows_json)
            if retained_size > self._remaining:
                raise HealthReadError("metric_input_budget")
            identified = read_schema(schema, decode_json(rows_json))
            _check_rows(response, identified)
        else:
            identified = response.rows
        ids, retained_bytes = self._full_evidence(
            response.metric, identified, evidence_ids, retained_size
        )
        if isinstance(response, CoverageRead):
            if evidence_for(key for group in ids for key in group) != response.evidence or set(
                coverage_groups(identified)
            ) != set(response.selections):
                raise WireError("invalid_wire")
        branches = (None,) * len(identified) if validation_branches is None else validation_branches
        if len(branches) != len(identified):
            raise WireError("invalid_wire")
        members = tuple(
            _member(response, row, branch) for row, branch in zip(identified, branches, strict=True)
        )
        self._remaining -= retained_bytes
        if self.invocation.context == "metric":
            read = ReceiptRead(response, members, ids)
            self._refs[top] = (read, None)
            if isinstance(response, Page):
                self._refs.update({ref: (read, i) for i, ref in enumerate(row_refs)})
        return response

    def _full_evidence(
        self,
        metric: HealthMetric,
        rows: tuple[HealthRow, ...],
        supplied: Iterable[Iterable[str]] | None,
        response_size: int,
    ) -> tuple[tuple[tuple[str, ...], ...], int]:
        size = response_size
        sources = (row.evidence.ids for row in rows) if supplied is None else supplied
        complete = []
        pending = iter(sources)
        for row in rows:
            keys = next(pending, None)
            if keys is None:
                raise WireError("invalid_wire")
            bounded = set()
            if supplied is None and not row.evidence.complete:
                raise WireError("invalid_wire")
            for key in keys:
                if type(key) is not str or len(key) > 255:
                    raise WireError("invalid_wire")
                size += len(key) + 4
                if size > self._remaining:
                    raise HealthReadError("metric_input_budget")
                bounded.add(key)
            ids = sorted_unique(bounded)
            if evidence_for(ids) != row.evidence:
                raise WireError("invalid_wire")
            if not isinstance(row.selected, ReaderSelection):
                _check_core_witnesses(metric, row.selected, ids)
            complete.append(ids)
        if next(pending, None) is not None:
            raise WireError("invalid_wire")
        if size > self._remaining:
            raise HealthReadError("metric_input_budget")
        return tuple(complete), size

    def lookup(self, ref: Ref, *, invocation: Invocation) -> tuple[ReceiptRead, int | None] | None:
        if self.closed or self.invocation != invocation or invocation.context != "metric":
            return None
        return self._refs.get(ref)

    def close(self) -> None:
        self.closed = True
        self._refs.clear()
