"""Five daily adapters, separated by whole source stream and measurement definition."""

import json
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from itertools import pairwise
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Row,
    Select,
    String,
    Text,
    and_,
    case,
    column,
    func,
    literal,
    or_,
    select,
    values,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import CTE

from app.core.daily_operands import exact_json_loads
from app.core.daily_validity import publish_ratio
from app.core.providers import GOOGLE
from app.core.records import RecordType
from app.core.retained_identity import identity_hash, public_metadata
from app.core.timeutil import as_utc, microseconds
from app.db.dialect import database
from app.models.eligibility import raw_counted
from app.models.health import SleepSession, Steps
from app.models.manual import ManualMeasurement
from app.models.state import RawHealthData
from app.parsers.common import payload_for
from app.parsers.google_daily import DAILY_SPO2_FIELDS, daily_operand, daily_spo2
from app.parsers.sleep import sleep_document, sleep_measurement_payload
from app.services import readers as boundary
from app.services.readers import (
    DailyInputBudget,
    DailyInputLimit,
    DailyInputPreparation,
    PreparedDayInputs,
    StepWindow,
    admitted_step_share,
    daily_input_row,
    interval_window,
    latest_measurements,
    raw_interval_window,
    raw_reference,
    sleep_window,
    step_window,
)
from app.services.shared import finite_number

from .canonical_sleep import SleepEvidenceAccumulator, SleepFlagsAccumulator
from .canonical_types import (
    CanonicalDay,
    CanonicalSelectedDay,
    CollectSelected,
    SelectedBuildRequest,
)
from .google_summary_values import civil_summary_candidates
from .health_windows import bounds as bounds
from .interpretation_data import Group, Groups
from .interpretation_inputs import (
    MAX_INPUT_BYTES,
    MAX_INPUT_RECORDS,
    BudgetError,
    method_details,
    method_key,
)
from .sleep_estimate import SLEEP_ASSUMPTIONS, SleepAccumulator, SleepMeasure, sleep_measure

# Reject negative daily heart/HRV/oxygen summaries on their source Decimal, and let
# no alias rescue a rejected (negative or nonfinite) field of the same definition.
# Older cached days stay under their original method; rebuilding revalidates the
# raw payload without rewriting archived evidence or previous method results.
METHOD = "source-daily/14"
SELECTED_METHOD = "source-daily/15"

# Bound decoded raw documents, not the complete observation/timeline output.
_RAW_BATCH = 100
# Bound input rows independently of the required complete manual evidence output.
_MANUAL_BATCH = 1000
_MANUAL_METRICS = ("weight", "height", "body_fat", "muscle")
DAILY_FIELDS = {
    "daily-resting-heart-rate": ("resting_bpm", "bpm", {"beatsPerMinute": "daily_resting"}),
    "daily-heart-rate-variability": (
        "hrv_ms",
        "ms",
        {
            "averageHeartRateVariabilityMilliseconds": "daily_average_hrv",
            "rootMeanSquareOfSuccessiveDifferencesMilliseconds": "daily_rmssd",
            "rmssd": "daily_rmssd",
            "deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds": "deep_sleep_rmssd",
        },
    ),
    "daily-oxygen-saturation": (
        "spo2",
        "%",
        dict.fromkeys(DAILY_SPO2_FIELDS, "daily_average"),
    ),
}


@dataclass
class _Offered:
    """A scientific stream's decisions as they are offered: each member's outward
    observation, exact operand and clipped span, and each diagnostic observation. The
    finishing steps read these, never the wire values; nothing of it is published."""

    members: list[tuple[dict, boundary.Exact, boundary.Span | None]] = dc_field(
        default_factory=list
    )
    diagnostics: list[dict] = dc_field(default_factory=list)


@dataclass(frozen=True)
class _ScientificRead:
    day: date
    timezone: str
    traced: bool
    builder: boundary.AdmissionBuilder | None
    # (metric, source, definition) -> the scientific decisions offered for that stream.
    offered: dict[tuple[str, str, str], _Offered] = dc_field(default_factory=dict)

    def decisions(self, group: Group) -> _Offered:
        return self.offered.get((group["metric"], group["source"], group["definition"]), _EMPTY)


_EMPTY = _Offered()


@dataclass(frozen=True)
class _Measurement:
    family: boundary.Family
    payload: dict
    exact: boundary.Exact | None
    source_operand: boundary.Exact | None = None
    span: boundary.Span | None = None
    clipped: boundary.Span | None = None
    field: str | None = None
    reasons: tuple[str, ...] = ()
    details: dict[str, object] = dc_field(default_factory=dict)


def _offer_scientific(
    read: _ScientificRead,
    group: Group,
    raw: Row | boundary.CapturedSummary,
    observation: dict,
    measure: _Measurement,
    *,
    projected: boundary.CellKey | None = None,
) -> None:
    if projected is None:
        key = group["metric"], group["source"], group["definition"]
        offered = read.offered.setdefault(key, _Offered())
        if measure.exact is None:
            offered.diagnostics.append(observation)
        else:
            offered.members.append((observation, measure.exact, measure.clipped))
    if read.builder is None:
        return
    witness = raw_reference("google", raw.id, raw.payload_hash)
    if witness is None:
        raise ValueError("missing_admission_origin")
    source = group["source_metadata"]
    origin = boundary.Origin(
        RawHealthData.__tablename__,
        str(raw.id),
        raw.payload_hash,
        raw.google_data_point_id,
        witness,
    )
    key = boundary.StreamKey(
        read.day,
        read.timezone,
        GOOGLE,
        group["metric"],
        group["source"],
        group["definition"],
        group["time_basis"],
        group["unit"],
        group["method_version"],
    )
    term = boundary.TermKey(origin, measure.field or "", method_key(measure.payload, source), 0)
    details = method_details(measure.payload, source, retained=True) | measure.details
    read.builder.describe(key, source, group.get("measurement_metadata"))
    if measure.exact is None:
        decision = boundary.Diagnostic(term, measure.reasons, observation, details, "scientific")
    else:
        decision = boundary.Member(
            term,
            measure.family,
            measure.exact,
            measure.source_operand if measure.source_operand is not None else measure.exact,
            measure.span,
            measure.clipped,
            (origin,),
            projected is None,
            None,
            None,
            False,
            measure.reasons,
            details,
            observation,
        )
    read.builder.offer(key, decision)
    if projected is not None:
        if measure.family == "summary":
            read.builder.replace_scalar(projected, key, term)
        else:
            read.builder.link(projected, key, term)
            read.builder.use_fold(
                projected, _sleep_terms if measure.family == "sleep" else _step_terms
            )
    if measure.family == "sleep":
        read.builder.use_fold(key, _sleep_terms)


def _step_terms(members: tuple[boundary.Member, ...]) -> boundary.Total:
    total = sum((Fraction(member.operand) for member in members), Fraction())
    if publish_ratio(total) is None:
        return total, None, ("numeric_overflow:daily_total",)
    end = None
    reasons = ()
    for left, right in sorted(member.clipped for member in members if member.clipped is not None):
        if end is not None and left < end:
            reasons = ("overlapping_intervals",)
            break
        end = right
    return total, round(total), reasons


@dataclass(frozen=True)
class ProjectedGoogleTerm:
    row: Row
    metadata: object
    payload: dict
    span: boundary.Span
    clipped: boundary.Span


def projected_google_step(
    builder: boundary.AdmissionBuilder,
    cell: boundary.CellKey,
    row: Row,
    document: dict,
    allocation: StepWindow,
    day_share: tuple[boundary.Span, int],
) -> None:
    """The UTC hull of this date's pieces and their included microseconds
    (``StepWindow.day_shares``): a rollback across midnight leaves a hole in the hull."""
    day_span, included = day_share
    count, _, duration = allocation.term
    share = admitted_step_share((count, included, duration))
    if share is None or count is None:
        return
    record = ProjectedGoogleTerm(
        row,
        document.get("dataSource"),
        payload_for(RecordType("steps"), document),
        (allocation.left, allocation.right),
        day_span,
    )
    _offer_projected_google(
        builder,
        cell,
        record,
        _Measurement(
            "steps",
            record.payload,
            share,
            Fraction(count) if isinstance(count, int) else count,
            record.span,
            record.clipped,
            allocation.field,
        ),
    )


def projected_google_sleep(
    builder: boundary.AdmissionBuilder,
    cell: boundary.CellKey,
    record: ProjectedGoogleTerm,
    measure: SleepMeasure,
) -> None:
    _offer_projected_google(
        builder,
        cell,
        record,
        _Measurement(
            "sleep",
            record.payload,
            measure.seconds,
            measure.source_seconds,
            span=record.span,
            clipped=record.clipped,
            field=measure.basis,
            reasons=measure.assumptions,
            details=measure.facts,
        ),
    )


def _offer_projected_google(
    builder: boundary.AdmissionBuilder,
    cell: boundary.CellKey,
    record: ProjectedGoogleTerm,
    measure: _Measurement,
) -> None:
    sleep = measure.family == "sleep"
    group = _base(
        record.row,
        cell.metric,
        "s" if sleep else "count",
        "session_asleep_estimate" if sleep else "interval_count_prorated",
        "wake_day" if sleep else "interval_allocation",
        source=record.metadata,
    )
    read = _ScientificRead(cell.day, cell.timezone, True, builder)
    exact = measure.exact
    if exact is not None:
        _offer_scientific(
            read,
            group,
            record.row,
            {"value": publish_ratio(Fraction(exact))},
            measure,
            projected=cell,
        )


def _sleep_terms(members: tuple[boundary.Member, ...]) -> boundary.Total:
    accumulator = SleepAccumulator()
    for member in members:
        if member.span is not None:
            start, end = member.span
            row = SleepSession(start_time=start, end_time=end)
            accumulator.add_measure(row, SleepMeasure(Fraction(member.operand), member.assumptions))
    result = accumulator.result()
    return result.exact_seconds, result.seconds, tuple(result.assumptions)


def _base(
    raw: Row[*tuple[Any, ...]] | boundary.CapturedSummary,
    metric: str,
    unit: str,
    definition: str,
    basis: str,
    *,
    source: object = None,
) -> Group:
    known = isinstance(source, dict) and bool(source)
    # An absent source is not evidence that unrelated records share a stream.
    fingerprint = identity_hash(
        source if known else {"unknown_source_record": raw.google_data_point_id}
    )
    return {
        "metric": metric,
        "source": "kaynak-" + fingerprint,
        "source_metadata": source,
        "definition": definition,
        "unit": unit,
        "time_basis": basis,
        "method_version": METHOD,
        "value": None,
        "uncertainties": [] if known else ["source_unknown"],
        "observations": [],
    }


def _observation(
    raw: Row[*tuple[Any, ...]] | boundary.CapturedSummary,
    value: float | None,
    *,
    traced: bool,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "record": raw.google_data_point_id,
        "value": value,
        "source_start": as_utc(raw.source_start_time).isoformat()
        if raw.source_start_time
        else None,
        "source_end": as_utc(raw.source_end_time).isoformat() if raw.source_end_time else None,
        "source_timezone": raw.source_timezone,
        **({"evidence_id": raw_reference("google", raw.id, raw.payload_hash)} if traced else {}),
        **extra,
    }


def summary_fields(data_type: str, payload: dict[str, Any]) -> dict[str, str]:
    """The measured fields (field -> definition) a daily summary record contributes.

    Keep an explicitly missing definition visible without inventing a zero: a field the payload
    does not hold contributes nothing. Empty: the record is never an observation."""
    metric, _, fields = DAILY_FIELDS[data_type]
    if metric == "spo2":
        field, _ = daily_spo2(payload)
        # One definition and one selected alias per daily oxygen record.
        fields = {field: fields[field]} if field is not None else {}
    return {field: definition for field, definition in fields.items() if field in payload}


def finite(value: object) -> float | None:
    return finite_number(value)


def _summary_value(
    payload: dict, field: str, *, metric: str = "resting_bpm"
) -> tuple[Decimal | None, float | None, list[str], bool]:
    """Keep sign diagnostics separate from representation barriers."""
    exact, rejection, barrier = daily_operand(metric, payload.get(field))
    value = float(exact) if exact is not None else None
    return exact, value, [f"{rejection}_measurement:{field}"] if rejection else [], barrier


def _summary_window(day: date, *, kinds: tuple[str, ...] = tuple(DAILY_FIELDS)):
    first, stop = bounds(day, "UTC")  # payload date is a civil date, not a UTC instant
    return (
        RawHealthData.data_type.in_(kinds),
        RawHealthData.source_start_time >= first,
        RawHealthData.source_start_time < stop,
    )


async def _summaries(
    session: AsyncSession,
    read: _ScientificRead,
    groups: Groups,
    *,
    refused: frozenset[str] = frozenset(),
):
    day = read.day
    kinds = tuple(kind for kind, (metric, _, _) in DAILY_FIELDS.items() if metric not in refused)
    if not kinds:
        return
    candidates = civil_summary_candidates(session, day, day + timedelta(days=1), kinds)
    query = select(
        RawHealthData.data_type,
        RawHealthData.google_data_point_id,
        sql_cast(RawHealthData.raw_json, Text).label("summary_json"),
        RawHealthData.source_start_time,
        RawHealthData.source_end_time,
        RawHealthData.source_timezone,
        RawHealthData.id,
        RawHealthData.payload_hash,
    )
    rows = await session.stream(
        query.join(candidates, RawHealthData.id == candidates.c.id)
        .where(candidates.c.civil_day == day.isoformat(), raw_counted(data_types=kinds))
        # A total order: the day is built from the rows in one order whatever the plan.
        .order_by(RawHealthData.data_type, RawHealthData.google_data_point_id, RawHealthData.id),
        execution_options={"yield_per": _RAW_BATCH},
    )
    try:
        async for raw in rows:
            spec = RecordType(raw.data_type)
            record = exact_json_loads(raw.summary_json, retain_wire_types=True)
            payload = payload_for(spec, record)
            _summary_observations(read, groups, raw, record.get("dataSource"), payload)
    finally:
        await rows.close()
    _finish_summaries(groups, read)


def _finish_summaries(groups: Groups, read: _ScientificRead) -> None:
    for group in groups.values():
        offered = read.decisions(group)
        values = set()
        for _, operand, _ in offered.members:
            values.add(operand)
            if len(values) == 2:
                break
        if offered.diagnostics:
            group["uncertainties"].append("missing_observations")
        if len(values) == 1:
            group["value"] = offered.members[0][0]["value"]
        elif len(values) > 1:
            group["uncertainties"].append("conflicting_values")
        else:
            group["uncertainties"].append("no_value")


def _summary_group(
    raw: Row | boundary.CapturedSummary, field: str, payload: dict, source: object
) -> Group:
    metric, unit, definitions = DAILY_FIELDS[raw.data_type]
    base = _base(raw, metric, unit, definitions[field], "civil_day_summary", source=source)
    metadata = payload.get("dailyRestingHeartRateMetadata")
    if metadata:
        base["measurement_metadata"] = metadata
        # Distinct calculation methods must not be silently made equivalent.
        base["definition"] += ":" + identity_hash(metadata)
    return base


def _summary_observations(
    read: _ScientificRead,
    groups: Groups,
    raw: Row | boundary.CapturedSummary,
    source: object,
    payload: dict,
) -> None:
    rejected = set()
    metric, _, _ = DAILY_FIELDS[raw.data_type]
    for field, definition in summary_fields(raw.data_type, payload).items():
        if definition in rejected:
            continue
        exact, value, reasons, invalid = _summary_value(payload, field, metric=metric)
        if invalid:
            rejected.add(definition)
        base = _summary_group(raw, field, payload, source)
        key = metric, base["source"], base["definition"]
        group = groups.setdefault(key, base)
        group["uncertainties"].extend(reasons)
        observation = _observation(
            raw,
            value,
            traced=read.traced,
            source_day=read.day.isoformat(),
            field=field,
            **({"assumptions": reasons} if reasons else {}),
        )
        _offer_scientific(
            read,
            group,
            raw,
            observation,
            _Measurement("summary", payload, exact, field=field, reasons=tuple(reasons)),
        )
    if read.builder is not None:
        _claim_summary(read, raw, source, payload, read.builder)


def _claim_summary(
    read: _ScientificRead,
    raw: Row | boundary.CapturedSummary,
    source: object,
    payload: dict,
    builder: boundary.AdmissionBuilder,
) -> None:
    witness = raw_reference("google", raw.id, raw.payload_hash)
    if witness is None:
        return
    claim = builder.claim_scalar(read.day, read.timezone, witness)
    if claim is None:
        return
    field = claim.field
    exact, value, _, _ = _summary_value(payload, field, metric=claim.cell.metric)
    if exact != claim.operand:
        raise ValueError("inconsistent_admission_scalar")
    group = _summary_group(raw, field, payload, source)
    _offer_scientific(
        read,
        group,
        raw,
        _observation(raw, value, traced=True, source_day=read.day.isoformat(), field=field),
        _Measurement("summary", payload, exact, field=field),
        projected=claim.cell,
    )


def _interval_candidates(
    model: type[Steps] | type[SleepSession],
    kind: str,
    first: datetime,
    stop: datetime,
):
    source_candidates = select(RawHealthData.google_data_point_id).where(
        RawHealthData.data_type == kind,
        *raw_interval_window(kind, RawHealthData, first, stop),
    )
    # Sleep belongs only to its current wake day, including raw-only arrivals.
    # Preserve the step candidate union; bound both sides before joining.
    return (
        source_candidates
        if kind == "sleep"
        else select(model.google_data_point_id)
        .where(*interval_window(kind, model.start_time, model.end_time, first, stop))
        .union(source_candidates)
    ).subquery()


async def _interval_records(
    session: AsyncSession,
    model: type[Steps] | type[SleepSession],
    kind: str,
    first: datetime,
    stop: datetime,
    *,
    paid_ids: tuple[UUID, ...] | None = None,
):
    return await session.stream(
        interval_statement(session, model, kind, first, stop, paid_ids=paid_ids),
        execution_options={"yield_per": _RAW_BATCH},
    )


def interval_statement(
    session: AsyncSession,
    model: type[Steps] | type[SleepSession],
    kind: str,
    first: datetime,
    stop: datetime,
    *,
    paid_ids: tuple[UUID, ...] | None = None,
):
    """The scientific interval read: current eligible raw rows joined with their
    normalized candidates in ``[first, stop)``; a replay's projects paid metadata only."""
    raw = aliased(RawHealthData)
    columns = [
        raw.google_data_point_id,
        raw.source_start_time,
        raw.source_end_time,
        raw.source_timezone,
        raw.id,
        raw.payload_hash,
    ]
    if paid_ids is None:
        name = "step_json" if kind == "steps" else "sleep_json"
        columns.insert(1, sql_cast(raw.raw_json, Text).label(name))
        candidates = _interval_candidates(model, kind, first, stop)
        query = select(*columns).join(
            candidates, raw.google_data_point_id == candidates.c.google_data_point_id
        )
        restrict = ()
    else:
        # A replay reads metadata of paid inputs only; documents come from the memo.
        query = select(*columns)
        restrict = (
            database(session).among(raw.id, paid_ids),
            _paid_candidate(raw, model, kind, first, stop),
        )
    return (
        query.where(
            raw.data_type == kind,
            raw_counted(raw, (kind,)),
            # Retained normalized evidence cannot supply missing current dates.
            raw.source_start_time.is_not(None),
            raw.source_end_time.is_not(None),
            *restrict,
        )
        # A total order (the step packets' own: start, key, id), so order-sensitive sums and
        # accumulators meet the rows in one order whatever the plan.
        .order_by(raw.source_start_time, raw.google_data_point_id, raw.id)
    )


def _paid_candidate(
    raw: Any,
    model: type[Steps] | type[SleepSession],
    kind: str,
    first: datetime,
    stop: datetime,
) -> ColumnElement[bool]:
    """``_interval_candidates`` as a test on one paid row, so a replay's work grows with its
    paid rows and never with paid rows times the window's candidates.

    The join keeps a raw row whose key is a candidate. On the raw side the candidate of that
    key and type is the row itself (``(data_type, google_data_point_id)`` is unique), so its
    own window decides; on the normalized side one probe by the unique key does. Joined, a
    plan that expects one paid row (no statistics yet: after a restore, a large import, or
    before autoanalyze) compares every paid row with every candidate of the whole window."""
    own = and_(*raw_interval_window(kind, raw, first, stop))
    if kind == "sleep":
        return own
    normalized = (
        select(model.id)
        .where(
            model.google_data_point_id == raw.google_data_point_id,
            *interval_window(kind, model.start_time, model.end_time, first, stop),
        )
        .exists()
    )
    return or_(own, normalized)


def replay_interval_bounds(paid: boundary.ReplayPlan) -> tuple[datetime, datetime]:
    """The scientific replay's interval range: the first date's start to the last's stop."""
    first, _ = bounds(paid.dates[0], paid.timezone)
    _, stop = bounds(paid.dates[-1], paid.timezone)
    return first, stop


def replay_interval_statements(session: AsyncSession, paid: boundary.ReplayPlan) -> dict:
    """The scientific replay's interval reads (``_replay_steps``, ``_replay_sleep``) by
    the names they ask the plan for."""
    window = replay_interval_bounds(paid)
    found = {}
    for scope, model, kind in (
        ("google.steps", Steps, "steps"),
        ("google.sleep_seconds", SleepSession, "sleep"),
    ):
        if ids := paid.raw_ids(scope):
            found[f"scientific.{kind}"] = interval_statement(
                session, model, kind, *window, paid_ids=ids
            )
    return found


async def _replay_records(
    session: AsyncSession,
    paid: boundary.PaidReplay,
    model: type[Steps] | type[SleepSession],
    kind: str,
    window: tuple[datetime, datetime],
    ids: tuple[UUID, ...],
):
    statement = interval_statement(session, model, kind, *window, paid_ids=ids)
    found = paid.prefetched(f"scientific.{kind}", statement)
    if found is not None:
        return found
    return await session.stream(statement, execution_options={"yield_per": _RAW_BATCH})


def _step_observation(
    record: Row[*tuple[Any, ...]],
    first: datetime,
    stop: datetime,
    groups: Groups,
    read: _ScientificRead,
    *,
    document: dict | None = None,
):
    if document is None:
        document = cast(dict, exact_json_loads(record.step_json, retain_wire_types=True))
    allocation = step_window(
        document,
        first,
        stop,
        missing_bounds=(as_utc(record.source_start_time), as_utc(record.source_end_time)),
    )
    if allocation is None:
        return
    left, right, count = allocation.left, allocation.right, allocation.count
    term, clipped = allocation.term, (allocation.start, allocation.stop)
    if right > left:
        # Only the pieces whose local date is this day belong to it: a rollback
        # across midnight puts the repeated hour inside the window but on the
        # previous date (the shares of StepWindow.day_terms).
        portion = allocation.civil_portion(ZoneInfo(read.timezone), read.day)
        if portion is None:
            return
        term, clipped = allocation.day_term(portion), portion.span
    definition = "interval_count_prorated"
    base = _base(
        record,
        "steps",
        "count",
        definition,
        "interval_allocation",
        source=document.get("dataSource"),
    )
    key = ("steps", base["source"], definition)
    group = groups.setdefault(key, base)
    reasons, extra = [], {}
    value = share = None
    if right <= left:
        reasons.append("invalid_interval")
    elif count is None:
        reasons.extend(("no_value", "missing_observations"))
    else:
        share = admitted_step_share(term)
        value = publish_ratio(share) if share is not None else None
        extra["source_value"] = float(count) if count else 0.0
        if value is None:
            reasons.append("numeric_overflow:interval_allocation")
            extra["assumptions"] = reasons
    group["uncertainties"].extend(reasons)
    observation = _observation(
        record, value, traced=read.traced, start=left.isoformat(), end=right.isoformat(), **extra
    )
    payload = payload_for(RecordType("steps"), document)
    _, sign, barrier = daily_operand("steps", payload.get(allocation.field))
    diagnostic = tuple(reasons) + (
        (f"{sign}_measurement:{allocation.field}",)
        if sign
        else ("unsupported_or_missing_value",)
        if barrier
        else ()
    )
    _offer_scientific(
        read,
        group,
        record,
        observation,
        _Measurement(
            "steps",
            payload,
            share,
            Decimal(count) if isinstance(count, int) else count,
            (left, right),
            clipped,
            allocation.field,
            diagnostic,
        ),
    )


def _sleep_observation(
    record: Row[*tuple[Any, ...]],
    window: tuple[datetime, datetime],
    groups: Groups,
    spans: dict[tuple[str, str, str], Any],
    read: _ScientificRead,
    *,
    document: dict | None = None,
):
    if document is None:
        document, payload = sleep_document(record.sleep_json)
    else:
        payload = sleep_measurement_payload(document)
    first, stop = window
    measurement = sleep_window(
        document,
        first,
        stop,
        identifier=record.google_data_point_id,
    )
    if measurement is None:
        return
    item, _ = measurement
    # A session belongs wholly to its local wake date. A rollback across midnight puts
    # wakes of the previous date inside this window (the dashboard's _sleep_days rule).
    if as_utc(item.end_time).astimezone(ZoneInfo(read.timezone)).date() != read.day:
        return
    definition = "session_asleep_estimate"
    base = _base(
        record, "sleep_seconds", "s", definition, "wake_day", source=document.get("dataSource")
    )
    key = ("sleep_seconds", base["source"], definition)
    group = groups.setdefault(key, base)
    measure = sleep_measure(item, payload, retain_facts=read.builder is not None)
    spans[key].add(item, payload, measure=measure)
    value = publish_ratio(measure.seconds) if measure.seconds is not None else None
    assumptions = [code for code in SLEEP_ASSUMPTIONS if code in measure.assumptions]
    observation = _observation(
        record,
        value,
        traced=read.traced,
        start=item.start_time.isoformat(),
        end=item.end_time.isoformat(),
        assumptions=assumptions,
    )
    span = item.start_time, item.end_time
    _offer_scientific(
        read,
        group,
        record,
        observation,
        _Measurement(
            "sleep",
            payload,
            measure.seconds if value is not None else None,
            measure.source_seconds,
            span=span,
            clipped=span,
            field=measure.basis,
            reasons=tuple(assumptions),
            details=measure.facts,
        ),
    )


def _finish_sleep_flags(group: Group, values: SleepFlagsAccumulator) -> None:
    """A baseline's sleep stream: the estimate and every flag ``_finish_sleep`` sets, in
    its order, without the timeline or its session detail."""
    estimate = values.estimate.result()
    group["value"] = estimate.seconds
    group["uncertainties"].extend(estimate.assumptions)
    if values.conflicting_totals:
        group["uncertainties"].append("conflicting_session_totals")
    if values.session_overlap():
        group["uncertainties"].append("overlap_estimated")
    if values.conflicting_stages():
        group["uncertainties"].append("conflicting_stages")


def _finish_sleep(group: Group, values: SleepEvidenceAccumulator):
    estimate, timeline = values.result()
    group.update(value=estimate.seconds, sleep=timeline)
    group["uncertainties"].extend(estimate.assumptions)
    cells = timeline["timeline"]
    timed_asleep = (
        None
        if cells is None
        else Fraction(
            sum(
                microseconds(
                    datetime.fromisoformat(cell["end"]) - datetime.fromisoformat(cell["start"])
                )
                for cell in cells
                if cell["state"] == "known"
                and cell["stages"][0] in {"asleep", "light", "deep", "rem"}
            ),
            1_000_000,
        )
    )
    timeline.update(
        estimated_asleep_seconds=estimate.seconds,
        timed_asleep_seconds=publish_ratio(timed_asleep) if timed_asleep is not None else None,
        estimate_minus_timed_asleep_seconds=(
            publish_ratio(estimate.exact_seconds - timed_asleep)
            if estimate.exact_seconds is not None and timed_asleep is not None
            else None
        ),
    )
    if values.conflicting_totals:
        group["uncertainties"].append("conflicting_session_totals")
    if group["sleep"].get("session_overlap_seconds", 0):
        group["uncertainties"].append("overlap_estimated")
    if any(cell["state"] == "conflict" for cell in group["sleep"]["timeline"] or []):
        group["uncertainties"].append("conflicting_stages")


def _finish_steps(group: Group, offered: _Offered):
    members = offered.members
    bounds = sorted(span for _, _, span in members if span is not None)
    if any(b > c for (_, b), (c, _) in pairwise(bounds)):
        group["uncertainties"].append("overlapping_intervals")
    elif members:
        group["value"] = publish_ratio(
            sum((Fraction(operand) for _, operand, _ in members), Fraction())
        )
        if group["value"] is None:
            group["uncertainties"].append("numeric_overflow:daily_total")
    group["uncertainties"].append("uniform_interval_allocation")


async def _intervals(
    session: AsyncSession,
    read: _ScientificRead,
    groups: Groups,
    *,
    refused: frozenset[str] = frozenset(),
):
    first, stop = bounds(read.day, read.timezone)
    if "steps" not in refused:
        records = await _interval_records(session, Steps, "steps", first, stop)
        try:
            async for record in records:
                _step_observation(record, first, stop, groups, read)
        finally:
            await records.close()
        _finish_step_groups(groups, read)

    if "sleep_seconds" in refused:
        return
    sleep_spans = defaultdict(SleepEvidenceAccumulator)
    records = await _interval_records(session, SleepSession, "sleep", first, stop)
    try:
        async for record in records:
            _sleep_observation(record, (first, stop), groups, sleep_spans, read)
    finally:
        await records.close()
    for key, accumulator in sleep_spans.items():
        _finish_sleep(groups[key], accumulator)


def _finish_step_groups(groups: Groups, read: _ScientificRead) -> None:
    for key, group in groups.items():
        offered = read.decisions(group)
        if key[0] == "steps" and (
            offered.members or "numeric_overflow:interval_allocation" in group["uncertainties"]
        ):
            _finish_steps(group, offered)


async def _manual_observations(session: AsyncSession, metric: str, stop: datetime):
    """Retain all latest evidence, with only a fixed batch of projected input rows.

    UUID order agrees with the canonical string order. Replace entry-time ordering
    in SQL so the output needs neither an ORM input list nor a second sorted list.
    Eligibility and latest-time selection stay with the shared measurement query.
    """
    statement = (
        latest_measurements(metric, stop)
        .with_only_columns(
            ManualMeasurement.id, ManualMeasurement.value, ManualMeasurement.measured_at
        )
        .order_by(None)
        .order_by(ManualMeasurement.id)
    )
    rows = await session.stream(statement, execution_options={"yield_per": _MANUAL_BATCH})
    observations = []
    try:
        async for row in rows:
            observations.append(manual_observation(row))
    finally:
        await rows.close()
    return observations


async def _manual_profile(
    session: AsyncSession, stop: datetime, *, prepared: PreparedDayInputs | None = None
):
    result = []
    for metric in _MANUAL_METRICS:
        if prepared is not None and not prepared.occupied("manual", metric):
            continue
        observations = await _manual_observations(session, metric, stop)
        if observations:
            result.append(manual_group(metric, observations))
    return result


def manual_group(metric: str, observations: list[dict]) -> dict:
    """One manual metric's latest group, from its observations in ID order."""
    # Two distinct float values prove a conflict; retain no growing value set.
    values = set()
    for item in observations:
        values.add(item["value"])
        if len(values) > 1:
            break
    return {
        "metric": metric,
        "source": "manuel",
        "unit": {"weight": "kg", "height": "cm", "body_fat": "%", "muscle": "%"}[metric],
        "method_version": METHOD,
        "time_basis": "latest_before_day_stop",
        "observations": observations,
        "value": next(iter(values)) if len(values) == 1 else None,
        "uncertainties": ["conflicting_values"] if len(values) > 1 else [],
    }


def manual_observation(row: Any) -> dict:
    return {
        "record": str(row.id),
        "value": float(row.value),
        "measured_at": as_utc(row.measured_at).isoformat(),
    }


def manual_statements(dates: tuple[date, ...], timezone: str, name: str = "") -> dict[str, Select]:
    """Every window date's latest manual group per metric (``_manual_observations`` for
    each date's stop), one read per metric: rows of (day, ID, value, time) in date and ID
    order, the profile's own eligibility and latest-time selection."""
    days = (
        values(
            column("day", String),
            column("stop", DateTime(timezone=True)),
            name=f"manual_days{name}",
        )
        .data([(day.isoformat(), bounds(day, timezone)[1]) for day in dates])
        .cte(f"manual_days{name}")
    )
    row = ManualMeasurement
    return {
        f"manual.{metric}": latest_measurements(metric, days.c.stop, days=days)
        .with_only_columns(days.c.day, row.id, row.value, row.measured_at)
        .order_by(None)
        .order_by(days.c.day, row.id)
        for metric in _MANUAL_METRICS
    }


def manual_metrics() -> tuple[str, ...]:
    return _MANUAL_METRICS


async def _daily_groups(
    session: AsyncSession,
    read: _ScientificRead,
    *,
    refused: frozenset[str] = frozenset(),
    summary_capture: boundary.SummaryCapture | None = None,
) -> Groups:
    groups = {}
    if summary_capture is None:
        await _summaries(session, read, groups, refused=refused)
    else:
        _captured_summaries(summary_capture, read, groups)
    await _intervals(session, read, groups, refused=refused)
    _settle_groups(groups, read)
    return groups


def _settle_groups(groups: Groups, read: _ScientificRead) -> None:
    for group in groups.values():
        offered = read.decisions(group)
        group["observations"] = sorted(
            [*(observation for observation, _, _ in offered.members), *offered.diagnostics],
            key=lambda item: (item["source_start"] or "", item["record"], item.get("field", "")),
        )
        group["uncertainties"] = sorted(set(group["uncertainties"]))
        codes = group["uncertainties"]
        group["state"] = (
            "conflict"
            if any(
                code.startswith("conflicting_") or code == "overlapping_intervals" for code in codes
            )
            else "no_value"
            if group["value"] is None
            else "estimated"
            if group["time_basis"] != "civil_day_summary"
            else "measured"
        )


def _captured_summaries(
    capture: boundary.SummaryCapture, read: _ScientificRead, groups: Groups
) -> None:
    if not capture.complete or capture.pending:
        raise BudgetError("inputs_changed_retry")
    for raw in sorted(capture.rows, key=lambda row: row.ordinal):
        if raw.civil_day != read.day:
            raise BudgetError("inputs_changed_retry")
        _summary_observations(read, groups, raw, raw.record.get("dataSource"), raw.payload)
    if read.builder is not None:
        read.builder.require_scalar_claims_consumed()
    _finish_summaries(groups, read)


async def replay_scientific(
    session: AsyncSession,
    paid: boundary.ReplayPlan,
    *,
    builder: boundary.AdmissionBuilder,
    capture: boundary.SummaryCapture,
) -> dict[date, Groups]:
    """The scientific producer over a window of paid inputs, without a body read.

    Summaries come from the replayed selected read's capture in its canonical order;
    intervals from one metadata query per kind over the window, dispatched to every day
    the input is paid for, in the producer's own (start, key, ID) order. A plan without
    ``timeline`` (a baseline): sleep streams carry their estimate and flags only."""
    if not capture.complete or capture.pending:
        raise BudgetError("inputs_changed_retry")
    dates, timezone, timeline = paid.dates, paid.timezone, paid.timeline
    reads = {day: _ScientificRead(day, timezone, True, builder) for day in dates}
    groups: dict[date, Groups] = {day: {} for day in dates}
    for raw in sorted(capture.rows, key=lambda row: (row.civil_day, row.ordinal)):
        if raw.civil_day not in reads:
            raise BudgetError("inputs_changed_retry")
        read = reads[raw.civil_day]
        _summary_observations(
            read, groups[read.day], raw, raw.record.get("dataSource"), raw.payload
        )
    builder.require_scalar_claims_consumed()
    for day in dates:
        _finish_summaries(groups[day], reads[day])
    await _replay_steps(session, paid, reads, groups)
    await _replay_sleep(session, paid, reads, groups, timeline=timeline)
    for day in dates:
        _settle_groups(groups[day], reads[day])
    return groups


async def _replay_steps(
    session: AsyncSession,
    paid: boundary.ReplayPlan,
    reads: dict[date, _ScientificRead],
    groups: dict[date, Groups],
) -> None:
    ids = paid.raw_ids("google.steps")
    if not ids:
        return
    window = replay_interval_bounds(paid)
    records = await _replay_records(session, paid, Steps, "steps", window, ids)
    try:
        async for record in records:
            document = paid.document(record.id)
            for day in paid.occurrences("google.steps", record.id):
                if day in reads:
                    left, right = bounds(day, reads[day].timezone)
                    _step_observation(
                        record, left, right, groups[day], reads[day], document=document
                    )
    finally:
        await records.close()
    for day, read in reads.items():
        _finish_step_groups(groups[day], read)


async def _replay_sleep(
    session: AsyncSession,
    paid: boundary.ReplayPlan,
    reads: dict[date, _ScientificRead],
    groups: dict[date, Groups],
    *,
    timeline: bool,
) -> None:
    ids = paid.raw_ids("google.sleep_seconds")
    if not ids:
        return
    kind = SleepEvidenceAccumulator if timeline else SleepFlagsAccumulator
    spans: dict[date, dict] = {day: defaultdict(kind) for day in reads}
    window = replay_interval_bounds(paid)
    records = await _replay_records(session, paid, SleepSession, "sleep", window, ids)
    try:
        async for record in records:
            document = paid.document(record.id)
            for day in paid.occurrences("google.sleep_seconds", record.id):
                if day in reads:
                    left, right = bounds(day, reads[day].timezone)
                    _sleep_observation(
                        record,
                        (left, right),
                        groups[day],
                        spans[day],
                        reads[day],
                        document=document,
                    )
    finally:
        await records.close()
    finish = _finish_sleep if timeline else _finish_sleep_flags
    for day in reads:
        for key, accumulator in spans[day].items():
            finish(groups[day][key], accumulator)


class _CountingBuilder(boundary.AdmissionBuilder):
    """The scientific kernels' sink for a count: one stream key per offered decision and
    one member per scientific term; nothing else is kept (no terms, folds or claims)."""

    def __init__(self, counts: dict[boundary.StreamKey, int]) -> None:
        super().__init__()
        self._counts = counts

    def describe(
        self, key: boundary.StreamKey, source_metadata: object, measurement_metadata: object
    ) -> None:
        self._counts.setdefault(key, 0)

    def use_fold(self, key: object, fold: object) -> None:
        return None

    def claim_scalar(self, day: date, timezone: str, witness: str) -> None:
        return None

    def offer(self, key: boundary.StreamKey, term: boundary.Member | boundary.Diagnostic) -> None:
        member = isinstance(term, boundary.Member) and term.scientific
        self._counts[key] = self._counts.get(key, 0) + member


def count_google_input(
    counts: dict[boundary.StreamKey, int], day: date, timezone: str, record: Any, document: dict
) -> None:
    """Count one paid, eligible Google input's scientific members on one of its paid
    dates, through the producer's own field, share and sleep kernels (no session,
    timeline or retained document). ``record`` carries the raw row's metadata."""
    read = _ScientificRead(day, timezone, True, _CountingBuilder(counts))
    kind = record.data_type
    if kind in DAILY_FIELDS:
        payload = payload_for(RecordType(kind), document)
        _summary_observations(read, {}, record, document.get("dataSource"), payload)
    elif kind == "steps":
        first, stop = bounds(day, timezone)
        _step_observation(record, first, stop, {}, read, document=document)
    elif kind == "sleep":
        spans = defaultdict(SleepEvidenceAccumulator)
        _sleep_observation(record, bounds(day, timezone), {}, spans, read, document=document)


def _wire_group(group: Group) -> Group:
    return {
        name: public_metadata(value)
        if name in {"source_metadata", "measurement_metadata"}
        else value
        for name, value in group.items()
    }


def outward_groups(groups: Groups, *, selected: bool) -> dict[tuple[str, str, str], Group]:
    """A replayed day's Google streams exactly as its cached card spells them: the selected
    method's traced streams (``build_selected_day``) or the legacy untraced ones
    (``canonical_day``), in JSON form. A cached stream is a claim that must equal these."""
    found = {}
    for key, group in groups.items():
        wire = _wire_group(group)
        if selected:
            wire = {**wire, "provider": GOOGLE, "method_version": SELECTED_METHOD}
        else:
            wire["observations"] = [
                {name: value for name, value in item.items() if name != "evidence_id"}
                for item in wire["observations"]
            ]
        found[key] = json.loads(json.dumps(wire, allow_nan=False))
    return found


async def scientific_admission(
    session: AsyncSession, day: date, timezone: str, *, metrics: Collection[str]
) -> boundary.AdmissionBook:
    builder = boundary.AdmissionBuilder()
    await _daily_groups(
        session,
        _ScientificRead(day, timezone, True, builder),
        refused=frozenset(
            {"resting_bpm", "steps", "hrv_ms", "spo2", "sleep_seconds"} - set(metrics)
        ),
    )
    return builder.seal()


async def canonical_day(session: AsyncSession, day: date, timezone: str) -> dict:
    groups = await _daily_groups(session, _ScientificRead(day, timezone, False, None))
    first, stop = bounds(day, timezone)
    result = {
        "date": day.isoformat(),
        "timezone": timezone,
        "method_version": METHOD,
        "day_seconds": (stop - first).total_seconds(),
        "streams": [_wire_group(groups[key]) for key in sorted(groups)],
        "manual_profile": await _manual_profile(session, stop),
        "missing_metrics": sorted(
            {"steps", "sleep_seconds", "resting_bpm", "hrv_ms", "spo2"}
            - {group["metric"] for group in groups.values() if group["value"] is not None}
        ),
        "source_selection": "none",
        "intraday_samples": "not_used_as_daily_summaries",
    }

    return CanonicalDay.model_validate(result).model_dump(mode="json", exclude_unset=True)


async def _preflight_google(
    session: AsyncSession,
    request: SelectedBuildRequest,
    budget: DailyInputBudget,
    *,
    metric: str | None = None,
) -> None:
    first, stop = bounds(request.day, request.timezone)
    raw = RawHealthData
    probe = daily_input_row(session, raw.__tablename__, raw.id, raw.raw_json)
    kinds = tuple(kind for kind, (name, _, _) in DAILY_FIELDS.items() if metric in (None, name))
    if kinds:
        archive_metric = case(
            {kind: f"google.{DAILY_FIELDS[kind][0]}" for kind in kinds}, value=raw.data_type
        )
        await budget.preflight(
            session,
            probe.where(*_summary_window(request.day, kinds=kinds)).add_columns(archive_metric),
        )
    for kind, model, name in (("steps", Steps, "steps"), ("sleep", SleepSession, "sleep_seconds")):
        if metric is not None and metric != name:
            continue
        candidates = _interval_candidates(model, kind, first, stop)
        await budget.preflight(
            session,
            probe.join(candidates, raw.google_data_point_id == candidates.c.google_data_point_id)
            .where(raw.data_type == kind)
            .add_columns(literal(f"google.{name}")),
        )


async def _admit_google(
    session: AsyncSession, request: SelectedBuildRequest, budget: DailyInputBudget
) -> frozenset[str]:
    trial = DailyInputBudget(budget.max_rows, budget.max_bytes, budget)
    try:
        await _preflight_google(session, request, trial)
    except DailyInputLimit:
        pass
    else:
        trial.commit()
        return frozenset()
    refused = set()
    for metric in (*(details[0] for details in DAILY_FIELDS.values()), "steps", "sleep_seconds"):
        trial = DailyInputBudget(budget.max_rows, budget.max_bytes, budget)
        try:
            await _preflight_google(session, request, trial, metric=metric)
        except DailyInputLimit:
            refused.add(metric)
        else:
            trial.commit()
    return frozenset(refused)


async def _preflight_manual(
    session: AsyncSession,
    stop: datetime,
    budget: DailyInputBudget,
    *,
    prepared: PreparedDayInputs | None = None,
) -> None:
    for metric in _MANUAL_METRICS:
        if prepared is None:
            await budget.preflight(session, _manual_candidates(session, metric, stop))
        else:
            prepared.charge(budget, "manual", metric)


def _manual_candidates(
    session: AsyncSession,
    metric: str,
    stop: datetime | ColumnElement[datetime],
    *,
    days: CTE | None = None,
):
    row = ManualMeasurement
    latest = (
        latest_measurements(metric, stop, days=days)
        .with_only_columns(row.measured_at)
        .order_by(None)
        .limit(1)
        .scalar_subquery()
    )
    # Charge the winning group and excluded rows at or after it. With no eligible
    # group, every row before the day stop was a rejected candidate.
    return daily_input_row(session, row.__tablename__, row.id, row.value, row.measured_at).where(
        row.metric == metric,
        row.measured_at < stop,
        row.measured_at >= func.coalesce(latest, row.measured_at),
    )


async def prepare_manual_daily(
    session: AsyncSession, days: CTE, preparation: DailyInputPreparation
) -> bool:
    for metric in _MANUAL_METRICS:
        statement = _manual_candidates(session, metric, days.c.stop, days=days).add_columns(
            days.c.day, literal("manual"), literal(metric)
        )
        if not await preparation.collect(session, statement):
            return False
    return True


def _summary_capture(daily: DailyInputBudget, refused: frozenset[str]) -> boundary.SummaryCapture:
    scopes = {f"google.{metric}" for metric, _, _ in DAILY_FIELDS.values() if metric not in refused}
    pending = {
        (table, identifier, size, scope)
        for (table, identifier), size in daily.inputs.items()
        if table == RawHealthData.__tablename__
        for scope in daily.memberships.get((table, identifier), ())
        if scope in scopes
    }
    return boundary.SummaryCapture(pending, complete=not scopes)


async def build_selected_day(
    session: AsyncSession,
    request: SelectedBuildRequest,
    collect: CollectSelected,
    *,
    budget: DailyInputBudget | None = None,
) -> CanonicalSelectedDay:
    """Build the private candidate with the same Google/manual streams as the legacy day."""
    daily = DailyInputBudget(
        min(MAX_INPUT_RECORDS, budget.max_rows) if budget else MAX_INPUT_RECORDS,
        min(MAX_INPUT_BYTES, budget.max_bytes) if budget else MAX_INPUT_BYTES,
        budget,
    )
    first, stop = bounds(request.day, request.timezone)
    refused = frozenset()
    try:
        if budget is None:
            refused = await _admit_google(session, request, daily)
        else:
            daily.admission_credit(RawHealthData.__tablename__)
            await _preflight_google(session, request, daily)
        summary_capture = _summary_capture(daily, refused)
        await _preflight_manual(session, stop, daily, prepared=request.prepared)
        content = await collect(daily, refused=refused, summary_capture=summary_capture)
    except DailyInputLimit:
        raise BudgetError("input_budget_exceeded") from None
    except boundary.SummaryInputsChanged:
        raise BudgetError("inputs_changed_retry") from None
    groups = await _daily_groups(
        session,
        _ScientificRead(request.day, request.timezone, True, request.builder),
        refused=refused,
        summary_capture=summary_capture,
    )
    google = [
        {**_wire_group(groups[key]), "provider": GOOGLE, "method_version": SELECTED_METHOD}
        for key in sorted(groups)
    ]
    manual = await _manual_profile(session, stop, prepared=request.prepared)
    available = {group["metric"] for group in google if group["value"] is not None}
    available.update(stream.metric for stream in content.streams if stream.value is not None)
    result = CanonicalSelectedDay.model_validate(
        {
            **content.model_dump(exclude_unset=True),
            "date": request.day.isoformat(),
            "timezone": request.timezone,
            "method_version": SELECTED_METHOD,
            "selection_key": request.selection_key,
            "day_seconds": (stop - first).total_seconds(),
            "streams": [*google, *content.streams],
            "manual_profile": [{**group, "method_version": SELECTED_METHOD} for group in manual],
            "missing_metrics": sorted(content.selected.keys() - available),
            "selected_missing_metrics": sorted(
                metric for metric, cell in content.selected.items() if cell.value is None
            ),
            "source_selection": "core",
            "intraday_samples": "not_used_as_daily_summaries",
            "input_rows": len(daily.inputs),
            "input_bytes": daily.size,
            "input_members": daily.member_rows(),
        }
    )
    daily.commit()
    return result
