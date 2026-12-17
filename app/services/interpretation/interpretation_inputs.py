"""Bounded, eligible source inputs and evidence-backed device continuity."""

import asyncio
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import InvalidOperation
from hashlib import sha256
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import Select, String, Text, case, cast, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import set_committed_value

from app.core.daily_operands import exact_json_loads
from app.core.normalization import canonical_json, number
from app.core.retained_identity import (
    identity_chunks,
    identity_hash,
    identity_size,
    public_metadata,
)
from app.core.timeutil import as_utc
from app.db.dialect import database
from app.models.eligibility import raw_counted
from app.models.manual import ManualMeasurement, ManualWorkout
from app.models.state import RawHealthData
from app.parsers.common import number as loose_number
from app.parsers.identity import stable_source
from app.services.archive import excluded_measurements
from app.services.shared import CivilDateRange, finite_scale

from .google_summary_values import SUMMARY_FIELDS, civil_summary_candidates
from .health_windows import input_bounds
from .interpretation_data import EvidenceData
from .interpretation_input_state import input_rows, measurement_flags, source_decisions

MAX_INPUT_RECORDS = 50_000
MAX_INPUT_BYTES = 16 * 1024 * 1024


def scaled_measurement(
    value: object, multiplier: float, divisor: float = 1
) -> tuple[float | None, list[str]]:
    """Validate a source number in its final unit, without an early float cast.

    The strict numeric parser separates absent/malformed fields from nonfinite
    numbers and exponents Decimal cannot represent. finite_scale bounds extreme
    exponents before exact arithmetic and distinguishes measured zero from a
    nonzero result too small for the response's float representation.
    Keep the caller's multiplication/division order for ordinary float rounding.
    This is a read-only conversion: normalized archive rows are never fallbacks.
    """
    numeric_reason = ["numeric_overflow:unit_conversion"]
    missing_reason = ["unsupported_or_missing_value"]
    try:
        source = number(value)
    except InvalidOperation:
        # NaN/Infinity is no measurement; only an exponent Decimal cannot hold overflows.
        loose = loose_number(value)
        nonfinite = loose is not None and not loose.is_finite()
        return None, missing_reason if nonfinite else numeric_reason
    if source is None:
        return None, missing_reason
    result = finite_scale(source, multiplier, divisor)
    return result, numeric_reason if result is None else []


def _method_fields(payload: dict[str, Any], metadata: object) -> dict[str, Any]:
    source = metadata if isinstance(metadata, dict) else {}
    return {
        "measurementMethod": payload.get("measurementMethod"),
        "measurementLocation": payload.get("measurementLocation"),
        "recordingMethod": source.get("recordingMethod"),
    }


def method_details(
    payload: dict[str, Any], metadata: object, *, retained: bool = False
) -> dict[str, Any]:
    fields = _method_fields(payload, metadata)
    return fields if retained else public_metadata(fields)


def method_key(payload: dict[str, Any], metadata: object) -> str:
    return identity_hash(list(_method_fields(payload, metadata).values()))


class BudgetError(Exception):
    pass


@dataclass
class Inputs:
    rows: list[RawHealthData]
    measurements: list[ManualMeasurement]
    workouts: list[ManualWorkout]
    devices: dict[tuple[str, str], str]
    fingerprint: str

    def source(self, kind: str, metadata: object, fallback: str) -> str:
        fingerprint = identity_hash(metadata)
        decision = self.devices.get((kind, fingerprint))
        # Device membership alone does not make recording methods equivalent.
        method = stable_source(metadata) or {}
        recording = method.get("recordingMethod") if isinstance(method, dict) else None
        return (
            "cihaz-" + identity_hash([kind, decision, recording])
            if decision is not None and isinstance(metadata, dict) and metadata
            else fallback
        )


class PaidDocuments(Protocol):
    """A daily window's paid raw documents, transferred and decoded once (``daily_replay``).

    ``load_inputs(plan=...)`` takes every paid row's document from this memo: its metadata,
    eligibility, device decisions, manual rows and flags are read fresh, never a body."""

    def paid_raw_ids(self) -> tuple[UUID, ...]: ...

    def document(self, identifier: UUID) -> dict: ...

    async def verify_documents(self, session: AsyncSession) -> None:
        """Refuse unless every memoized document still equals its stored text (in the
        database, one boolean per paid ID, never a second body)."""
        ...


@dataclass(frozen=True, slots=True)
class PaidLoad:
    """The explicit inputs of a daily window's signature read: the paid IDs and their
    documents from ``plan``. ``verify`` makes it the verifying second read of the same
    snapshot (memo against stored text, then the fingerprint over fresh facts)."""

    plan: PaidDocuments
    verify: bool = False


@dataclass(frozen=True, slots=True)
class MeasurementSnapshot:
    measurements: Sequence[dict[str, Any]]
    excluded: Collection[UUID]
    flags: Sequence[tuple[int, str]]


async def load_inputs(
    session: AsyncSession,
    kinds: Collection[str],
    *,
    manual: bool = False,
    workouts: bool = False,
    dates: CivilDateRange,
    raw_ids: Collection[UUID] | PaidLoad | None = None,
) -> Inputs:
    """``raw_ids``: explicit IDs, or a ``PaidLoad`` whose plan's paid IDs are the explicit
    IDs and whose memo supplies their documents. A verifying ``PaidLoad`` compares the
    memo with the stored text first, then recomputes the fingerprint over the verified
    memo and freshly read metadata, eligibility, decisions and flags."""
    plan = None
    if isinstance(raw_ids, PaidLoad):
        plan = raw_ids.plan
        if raw_ids.verify:
            await plan.verify_documents(session)
        raw_ids = plan.paid_raw_ids()
    left, stop = input_bounds(dates.first, dates.last, dates.timezone)
    window = _raw_input_window(session, kinds, dates, (left, stop), raw_ids)
    found, eligible, count = await _load_raw_inputs(session, window, kinds, plan)
    raw_values = await _snapshot_fields(found, _RAW_FIELDS)
    keys = await asyncio.to_thread(_raw_keys, raw_values)
    measurement_window = (
        literal(manual),
        ManualMeasurement.measured_at >= left,
        ManualMeasurement.measured_at < stop,
    )
    measurements = await input_rows(
        session,
        select(ManualMeasurement)
        .where(*measurement_window)
        .order_by(ManualMeasurement.measured_at, ManualMeasurement.id)
        .limit(MAX_INPUT_RECORDS + 1)
        .execution_options(populate_existing=True),
    )
    workout_rows = await input_rows(
        session,
        select(ManualWorkout)
        .where(ManualWorkout.start_time < stop, ManualWorkout.end_time > left, literal(workouts))
        .order_by(ManualWorkout.start_time, ManualWorkout.id)
        .limit(MAX_INPUT_RECORDS + 1)
        .execution_options(populate_existing=True),
    )
    if len(measurements) + len(workout_rows) + count > MAX_INPUT_RECORDS:
        raise BudgetError("input_budget_exceeded")
    excluded = set(
        await session.scalars(
            select(ManualMeasurement.id).where(
                *measurement_window, ManualMeasurement.id.in_(excluded_measurements())
            )
        )
    )
    # Hash append-only events as well as effective state: mark then unmark also expires a cursor.
    flags = await measurement_flags(session, measurement_window, MAX_INPUT_RECORDS)
    if len(flags) > MAX_INPUT_RECORDS:
        raise BudgetError("input_budget_exceeded")
    decisions = await source_decisions(session, keys)
    devices = {(r.data_type, r.fingerprint): r.device for r in decisions}
    measurement_values = await _snapshot_fields(measurements, _MEASUREMENT_FIELDS)
    workout_values = await _snapshot_fields(workout_rows, _WORKOUT_FIELDS)
    flag_values = [(event_id, action) for event_id, action in flags]
    decision_values = await _snapshot_fields(decisions, _DEVICE_FIELDS)
    fingerprint = await asyncio.to_thread(
        _input_fingerprint,
        raw_values,
        eligible,
        workout_values,
        decision_values,
        manual=MeasurementSnapshot(measurement_values, excluded, flag_values),
    )
    return Inputs(
        [r for r in found if r.id in eligible],
        [r for r in measurements if r.id not in excluded],
        workout_rows,
        devices,
        fingerprint,
    )


def _raw_input_window(
    session: AsyncSession,
    kinds: Collection[str],
    dates: CivilDateRange,
    physical: tuple[datetime, datetime],
    raw_ids: Collection[UUID] | None,
) -> tuple:
    raw = RawHealthData
    kind = raw.data_type.in_(kinds)
    if raw_ids is not None:
        return kind, database(session).among(raw.id, sorted(raw_ids))
    left, stop = physical
    window = (
        raw.source_start_time < stop,
        func.coalesce(raw.source_end_time, raw.source_start_time) >= left,
    )
    summaries = tuple(name for name in SUMMARY_FIELDS if name in kinds)
    if not summaries:
        return kind, *window
    civil = civil_summary_candidates(
        session, dates.first, dates.last + timedelta(days=1), summaries
    )
    summary = raw.id.in_(select(civil.c.id))
    if len(summaries) == len(kinds):
        return kind, summary
    return kind, or_(summary, ~raw.data_type.in_(summaries) & window[0] & window[1])


_EXACT_DOCUMENTS = (
    "steps",
    "sleep",
    "daily-resting-heart-rate",
    "daily-heart-rate-variability",
    "daily-oxygen-saturation",
)


async def _read_raw_inputs(
    session: AsyncSession, window: tuple, kinds: Collection[str], plan: PaidDocuments | None
):
    query = select(RawHealthData).where(*window).order_by(RawHealthData.id)
    query = query.execution_options(populate_existing=True)
    if plan is not None:
        return await _memo_raw_inputs(session, query, plan)
    if not set(kinds).intersection(_EXACT_DOCUMENTS):
        return await input_rows(session, query)
    exact = RawHealthData.data_type.in_(_EXACT_DOCUMENTS)
    query = query.options(defer(RawHealthData.raw_json)).add_columns(
        case((exact, cast(RawHealthData.raw_json, Text))),
        case((~exact, RawHealthData.raw_json)),
    )
    found = []
    rows = await session.stream(query, execution_options={"yield_per": 256})
    try:
        async for batch in rows.partitions(256):
            for row, retained, ordinary in batch:
                document = (
                    exact_json_loads(retained, retain_wire_types=True)
                    if retained is not None
                    else ordinary
                )
                set_committed_value(row, "raw_json", document)
                found.append(row)
            await asyncio.sleep(0)
    finally:
        await rows.close()
    return found


async def _memo_raw_inputs(session: AsyncSession, query: Select, plan: PaidDocuments):
    """Metadata rows of the paid IDs; each document is the memo's, decoded once."""
    found = []
    rows = await session.stream(
        query.options(defer(RawHealthData.raw_json)), execution_options={"yield_per": 256}
    )
    try:
        async for batch in rows.partitions(256):
            for (row,) in batch:
                set_committed_value(row, "raw_json", plan.document(row.id))
                found.append(row)
            await asyncio.sleep(0)
    finally:
        await rows.close()
    return found


async def _load_raw_inputs(
    session: AsyncSession,
    window: tuple,
    kinds: Collection[str],
    plan: PaidDocuments | None = None,
):
    """Preflight SQL size/count and load rows without one large ORM hydration stall."""
    count, size = (
        await session.execute(
            select(func.count(), func.sum(func.length(cast(RawHealthData.raw_json, String)))).where(
                *window
            )
        )
    ).one()
    if count > MAX_INPUT_RECORDS or (size or 0) > MAX_INPUT_BYTES:
        raise BudgetError("input_budget_exceeded")
    found = await _read_raw_inputs(session, window, kinds, plan)
    eligible = set(
        await session.scalars(
            select(RawHealthData.id).where(*window, raw_counted(data_types=tuple(kinds)))
        )
    )
    return found, eligible, count


_RAW_FIELDS = (
    "id",
    "data_type",
    "raw_json",
    "source_start_time",
    "source_end_time",
    "source_timezone",
    "source_deleted_at",
    "is_quarantined",
)
_MEASUREMENT_FIELDS = ("id", "metric", "value", "measured_at")
_WORKOUT_FIELDS = (
    "id",
    "start_time",
    "end_time",
    "exercise_type",
    "calories_kcal",
    "distance_meters",
)
_DEVICE_FIELDS = ("data_type", "fingerprint", "device", "id")


async def _snapshot_fields(rows: Sequence, fields: tuple[str, ...]) -> list[dict[str, Any]]:
    """Copy loaded scalar values on the session's thread, yielding between small batches.

    Workers receive only plain values; no ORM instances, session, lazy attributes or
    database calls cross the boundary. JSON payloads are read-only throughout this load.
    """
    values = []
    for offset in range(0, len(rows), 256):
        values.extend(
            {field: getattr(row, field) for field in fields} for row in rows[offset : offset + 256]
        )
        await asyncio.sleep(0)
    return values


def _raw_keys(rows: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
    if sum(identity_size(row["raw_json"]) for row in rows) > MAX_INPUT_BYTES:
        raise BudgetError("input_budget_exceeded")
    return sorted(
        {(row["data_type"], identity_hash(row["raw_json"].get("dataSource"))) for row in rows}
    )


def _input_fingerprint(
    found: Sequence[dict[str, Any]],
    eligible: Collection[UUID],
    workout_rows: Sequence[dict[str, Any]],
    decisions: Sequence[dict[str, Any]],
    *,
    manual: MeasurementSnapshot,
) -> str:
    """Include excluded rows and append-only decisions so round trips expire cursors too."""
    signature = {
        "raw": (
            [
                str(r["id"]),
                r["raw_json"],
                str(r["source_start_time"]),
                str(r["source_end_time"]),
                r["source_timezone"],
                str(r["source_deleted_at"]),
                r["is_quarantined"],
                r["id"] in eligible,
            ]
            for r in found
        ),
        "manual": (
            [
                str(r["id"]),
                r["metric"],
                str(r["value"]),
                str(r["measured_at"]),
                r["id"] in manual.excluded,
            ]
            for r in manual.measurements
        ),
        "workouts": (
            [
                str(r["id"]),
                str(r["start_time"]),
                str(r["end_time"]),
                r["exercise_type"],
                str(r["calories_kcal"]),
                str(r["distance_meters"]),
            ]
            for r in workout_rows
        ),
        "flags": ([str(key), action] for key, action in manual.flags),
        "devices": ([r["data_type"], r["fingerprint"], r["device"], r["id"]] for r in decisions),
    }
    return _signature_hash(signature)


def _signature_hash(signature: dict[str, Iterable[list[Any]]]) -> str:
    """Hash the same canonical JSON one row at a time.

    A single large json.dumps holds the GIL even inside to_thread. Streaming rows
    avoids that pause and the temporary signature lists and giant encoded string.
    """
    digest = sha256(b"{")
    for position, key in enumerate(sorted(signature)):
        if position:
            digest.update(b",")
        digest.update(canonical_json(key).encode() + b":[")
        for offset, row in enumerate(signature[key]):
            if offset:
                digest.update(b",")
            for chunk in identity_chunks(row):
                digest.update(chunk)
        digest.update(b"]")
    digest.update(b"}")
    return digest.hexdigest()


def evidence(
    raw: RawHealthData,
    day: date,
    value: float | None = None,
    field: str | None = None,
    reasons: Sequence[str] = (),
) -> EvidenceData:
    return EvidenceData(
        record=raw.google_data_point_id,
        date=str(day),
        value=value,
        start=as_utc(raw.source_start_time).isoformat() if raw.source_start_time else None,
        end=as_utc(raw.source_end_time).isoformat() if raw.source_end_time else None,
        source_timezone=raw.source_timezone,
        field=field,
        reason_codes=list(reasons),
    )


def fallback_source(raw: RawHealthData) -> str:
    metadata = raw.raw_json.get("dataSource")
    return "kaynak-" + identity_hash(
        metadata
        if isinstance(metadata, dict) and metadata
        else {"record": raw.google_data_point_id}
    )
