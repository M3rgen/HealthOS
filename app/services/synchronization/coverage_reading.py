"""Coverage card of the ``health_archive`` tool (``coverage`` action, schema 2).

Per metric it answers one question: on how many *closed* civil days of the window do the
records every reader counts (app/models/eligibility.py; manual measurements flagged as test
records left out, app/services/archive/manual_flags.py) give a value. That is presence and
nothing
more:

* a day with a value is not a fully measured day (``sampling.basis = "presence_only"``): ten
  minutes of steps make a value day. The dashboard's ``status: "complete"`` only says that
  five fields are not null; it is not coverage and is not used here;
* a day without a value is "no value" (``days_without_value``), never zero. Why it has none
  comes from retrieval receipts alone (app/services/synchronization/coverage_retrieval.py): Google
  returned
  nothing, returned records without a value, was never asked, was asked incompletely, or
  unknown (before receipts). Mutable job tables are never retrieval evidence;
* today is still filling up: it is never a closed day and is reported as ``partial_today``.

Distinct source streams (a phone and a band, a Google and a manual weight) are separate
``source_regimes`` rows: never merged, summed into one value or ranked. Exclusion counts are
records, not days; unknown counts are ``null``. Nothing here writes.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import Text, and_, case, cast, func, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.core.daily_operands import exact_json_loads
from app.core.providers import GOOGLE
from app.core.retained_identity import identity_hash
from app.core.timeutil import as_utc
from app.models import identity_queries
from app.models.coverage_projection import record_classes
from app.models.eligibility import raw_counted_of_type
from app.models.health import SleepSession, Steps, Weight
from app.models.manual import ManualMeasurement
from app.models.state import RawHealthData
from app.parsers.sleep import sleep_asleep_seconds, sleep_document
from app.parsers.text import optional_text
from app.services.archive import excluded_measurements
from app.services.interpretation import SUMMARY_FIELDS
from app.services.readers import (
    StepWindow,
    read_current_sleep,
    read_current_steps,
    read_current_weight,
    sleep_wake_window,
    step_window_parts,
)

from .coverage_raw import raw_value_days, summary_coverage_candidates
from .coverage_types import Metric, Window

SCHEMA_VERSION = "2"
# A full source fingerprint to the form a reader may send (Umay: its keyed label).
type SourceKey = Callable[[str], str]
# UTF-8 JSON, as app/api/codex.py sends it; larger cards are refused, never clipped.
COVERAGE_BUDGET_BYTES = 12 * 1024
# Exclusion classes never overlap: a record counts in the first one it matches.
EXCLUSION_POLICY = "first_match: quarantined > without_raw_record > source_deleted > superseded"
_EXCLUSION_KEYS = ("quarantined", "without_raw_record", "source_deleted", "superseded")
NOTE = (
    "Değeri olan gün tam ölçülmüş gün değildir; değeri olmayan gün sıfır değil, değer yok "
    "demektir. Değersiz günün nedeni yalnız çekim fişinden okunur: empty_response Google boş "
    "döndü, not_retrieved hiç istenmedi, incomplete eksik çekim, unknown fişlerden önce. "
    "Bugün kapalı günlere katılmaz. Kaynak "
    "akışları ayrı satırlardır, toplanmaz. Dışlamalar kayıt sayısıdır, gün değil; her kayıt "
    "yalnız ilk uyan sınıfta sayılır, toplamları örtüşmez. null: bilinmiyor."
)


METRICS = (
    Metric("steps", "steps", "steps"),
    Metric("sleep_seconds", "sleep", "sleep"),
    *(
        Metric(SUMMARY_FIELDS[kind][0], kind, "raw_daily", SUMMARY_FIELDS[kind][1])
        for kind in (
            "daily-resting-heart-rate",
            "daily-heart-rate-variability",
            "daily-oxygen-saturation",
        )
    ),
    Metric("weight", "weight", "weight", manual="weight"),
    Metric("height", "height", "raw_sample", ("heightMillimeters",), manual="height"),
    Metric("body_fat", "body-fat", "raw_sample", ("percentage",), manual="body_fat"),
    Metric("muscle", None, "manual", manual="muscle"),
)
_NORMALIZED_BATCH = 1000
_MANUAL_BATCH = 1000
NORMALIZED = {"steps": Steps, "sleep": SleepSession, "weight": Weight}


class Sampling(BaseModel):
    basis: Literal["presence_only"] = "presence_only"
    sample_count: int
    supported_seconds: None = None
    target_seconds: None = None
    longest_gap_seconds: None = None


class Gap(BaseModel):
    start_date: date
    end_date: date
    days: int
    state: str  # one of app.services.synchronization.coverage_retrieval.WITHOUT_VALUE


class Retrieval(BaseModel):
    """Closed days by retrieval state, then the days without a value by why."""

    state: Literal["receipts", "unknown"] = "unknown"
    completed_with_records_days: int | None = None
    completed_empty_days: int | None = None
    incomplete_days: int | None = None
    not_attempted_days: int | None = None
    unknown_days: int
    without_value: dict[str, int] | None = None
    # Only when the card is narrowed to one metric; left out of the JSON otherwise.
    gaps: list[Gap] | None = Field(default=None, exclude_if=lambda value: value is None)
    gaps_omitted: int | None = Field(default=None, exclude_if=lambda value: value is None)


class Exclusions(BaseModel):
    policy: str = EXCLUSION_POLICY
    quarantined: int | None
    without_raw_record: int | None
    source_deleted: int | None
    superseded: int | None
    manually_excluded: int | None
    invalid_shape: int | None


class SourceRegime(BaseModel):
    source: str  # opaque: a short hash of the whole dataSource, or "manuel"
    origin: Literal["google", "manual"]
    device: str | None = None
    form_factor: str | None = None
    platform: str | None = None
    first_date: date
    last_date: date
    value_days: int  # closed days with a value from this stream
    partial_today: bool
    record_count: int


class MetricCoverage(BaseModel):
    metric_key: str
    data_type: str | None
    value_days: int
    days_without_value: int
    partial_today: bool
    sampling: Sampling
    retrieval: Retrieval
    exclusions: Exclusions
    source_regimes: list[SourceRegime]
    reason_codes: list[str]


class CoverageCard(BaseModel):
    schema_version: Literal["2"] = SCHEMA_VERSION
    start_date: date
    end_date: date
    timezone: str
    computed_at: datetime
    requested_days: int
    closed_days: int
    retrieval_receipts_since: datetime | None  # the first receipt; earlier days are unknown
    metrics: list[MetricCoverage]
    reason_codes: list[str]
    note: str = NOTE


# --- eligibility: every count follows the shared definition (app/models/eligibility.py) and
# the manual exclusion flags (app/services/archive/manual_flags.py), as the dashboard does.


# --- reading


@dataclass
class Stream:
    source: str
    origin: Literal["google", "manual"]
    device: str | None
    form_factor: str | None
    platform: str | None
    days: set[date]
    records: int = 0


def stream_of(
    data_source: object, streams: dict[str, Stream], key: SourceKey | None = None
) -> Stream:
    """Group original sources while preparing optional labels for both coverage readers.

    Raw JSON is not constrained by the text fields of SourceRegime. Each selected
    label must therefore be checked independently: bad metadata must not discard a
    valid measurement, its day, or any other label on the same source.

    Device selection precedes validation. A truthy non-text displayName wins over
    model and becomes None; it must not expose the fallback or a stringified object.
    Valid strings have no coverage-specific length limit and are kept verbatim.
    Neither these labels nor the guarded containers replace the original source
    used for identity, so two malformed sources can still have separate regimes.

    ``key`` (Umay, P12a round 13) replaces the full fingerprint by its keyed form before it is
    shortened or sorted on, so no plain fingerprint characters, and no order of them, leave.
    """
    # Hash before guarding containers or labels: presentation is not source identity.
    fingerprint = identity_hash(data_source)
    if key is not None:
        fingerprint = key(fingerprint)
    if fingerprint not in streams:
        source = data_source if isinstance(data_source, dict) else {}
        device = source.get("device")
        device = device if isinstance(device, dict) else {}
        # Keep the existing truthiness/fallback rule, then validate only its result.
        selected_device = device.get("displayName") or device.get("model")
        streams[fingerprint] = Stream(
            source=f"kaynak-{fingerprint[:8]}",
            origin="google",
            device=optional_text(selected_device),
            form_factor=optional_text(device.get("formFactor")),
            platform=optional_text(source.get("platform")),
            days=set(),
        )
    return streams[fingerprint]


def in_order(streams: dict[str, Stream], first: dict[int, datetime]) -> dict[str, Stream]:
    """The streams by their earliest row's start, then by fingerprint: one order whatever plan
    read the rows (an index scan meets them in start order, a heap or hash scan in storage
    order) and whether they came from raw rows or from the coverage hour cells."""
    last = datetime.max.replace(tzinfo=UTC)
    return dict(sorted(streams.items(), key=lambda item: (first.get(id(item[1]), last), item[0])))


def _normalized_value_days(
    record: dict, metric: Metric, window: Window, sleep_payload: dict | None
):
    if metric.read == "steps":
        step = read_current_steps(record, True)
        if step is None:
            return ()
        left, right, count = step
        allocation = StepWindow(
            left, right, count, max(left, window.start), min(right, window.stop)
        )
        return tuple(local.date() for local, _, _ in allocation.day_terms(window.zone))
    measurement = _current_sleep(record, exact_payload=sleep_payload)
    if measurement is None or measurement[1] <= measurement[0]:
        return ()
    return (window.local(as_utc(measurement[1])),)


async def google_streams(
    session: AsyncSession, metric: Metric, window: Window, key: SourceKey | None = None
):
    """Per source stream, the days with a value; and the counted rows without one."""
    streams: dict[str, Stream] = {}
    first: dict[int, datetime] = {}
    invalid = 0
    start, stop = window.start, window.stop
    if metric.read in NORMALIZED:
        async with aclosing(_normalized_records(session, metric, window)) as rows:
            async for record, normalized, started, sleep_payload in rows:
                # SQL scalar extraction can turn booleans into 0/1, changing the fingerprint.
                data_source = record.get("dataSource")
                if metric.read == "weight":
                    measurement = read_current_weight(record)
                    if measurement is None or not normalized:  # the dashboard has no value
                        invalid += 1
                        continue
                    timestamp, _ = measurement
                    if start <= timestamp < stop:
                        stream = stream_of(data_source, streams, key)
                        stream.records += 1
                        stream.days.add(window.local(timestamp))
                    continue
                days = _normalized_value_days(record, metric, window, sleep_payload)
                if not days or not normalized:
                    invalid += 1
                    continue
                stream = stream_of(data_source, streams, key)
                if started is not None:  # the row that met the stream first, by start
                    at = as_utc(started)
                    first[id(stream)] = min(first.get(id(stream), at), at)
                stream.records += 1
                stream.days.update(days)
        # Steps read their window in index parts (``step_window_parts``), meeting the sources
        # in no fixed order: list them by their earliest start, as one start range did.
        return (in_order(streams, first) if metric.read == "steps" else streams), invalid
    # These generators own live cursors; close them even if source grouping fails.
    async with aclosing(raw_value_days(session, metric, window)) as rows:
        async for source, day in rows:
            if day is None:
                invalid += 1
            else:
                stream = stream_of(source, streams, key)
                stream.records += 1
                stream.days.add(day)
    return streams, invalid


def _current_sleep(
    record: dict, *, exact_payload: dict | None = None
) -> tuple[datetime, datetime, dict] | None:
    """The current interval of a session whose asleep time the dashboard can show.

    A valid interval is not enough: the dashboard's estimate also rejects invalid
    duration evidence (``SleepAsleep`` without a period), so a negative or NaN
    duration has no value here either, whether it arrived first or as a correction.
    """
    measurement = read_current_sleep(record)
    if measurement is None:
        return None
    left, right, payload = measurement
    if exact_payload is not None:
        payload = exact_payload
    return measurement if sleep_asleep_seconds(payload, left, right).period is not None else None


async def _normalized_records(
    session: AsyncSession, metric: Metric, window: Window
) -> AsyncGenerator[tuple[dict, bool, datetime | None, dict | None], None]:
    """Yield current raw payloads and whether their normalized row exists, one batch at a time.

    Steps, sleep and weight read every counted raw record of the window, so a record
    that never normalized is judged as well (maintainer, 2026-11-13). The consumer
    owns this generator via aclosing, so a processing failure or early exit
    also releases its cursor instead of waiting for finalization.
    """
    start, stop = window.start, window.stop
    model = NORMALIZED[metric.read]
    if metric.data_type is None:
        raise ValueError("Normalized coverage metric requires a Google data type")
    raw = aliased(RawHealthData)  # normalized_counted probes the raw table itself
    if metric.read == "steps":
        # The intervals meeting the window (end > start, start < stop), in index ranges
        # closed on both sides: one start range would read every older step row.
        parts = step_window_parts(session, raw, start, stop)
    elif metric.read == "sleep":
        parts = (sleep_wake_window(raw.source_end_time, start, stop),)
    else:
        parts = ((raw.source_start_time >= start, raw.source_start_time < stop),)
    # Aliased: raw_counted's quarantine probe of the normalized table must not correlate.
    row = aliased(model)
    found: ColumnElement[bool] = row.google_data_point_id.is_not(None)
    document = cast(raw.raw_json, Text) if metric.read == "sleep" else raw.raw_json
    if metric.read == "steps":
        document = cast(raw.raw_json, Text).label("step_json")
    query = (
        select(document, found, raw.source_start_time)
        .select_from(raw)
        .outerjoin(row, raw.google_data_point_id == row.google_data_point_id)
    )
    counted = raw_counted_of_type(raw, metric.data_type)
    statements = [query.where(raw.data_type == metric.data_type, *part, counted) for part in parts]
    statement = statements[0] if len(statements) == 1 else union_all(*statements)
    rows = await session.stream(statement, execution_options={"yield_per": _NORMALIZED_BATCH})
    try:
        async for record, exists, started in rows:
            if metric.read == "steps" and isinstance(record, str):
                yield exact_json_loads(record, retain_wire_types=True), bool(exists), started, None
            elif isinstance(record, str):
                decoded, exact = (
                    sleep_document(record) if metric.read == "sleep" else (json.loads(record), None)
                )
                yield decoded, bool(exists), started, exact
            else:
                yield record, bool(exists), started, None
    finally:
        await rows.close()


async def manual_stream(
    session: AsyncSession, metric: Metric, window: Window
) -> tuple[Stream, int]:
    """Count manual presence with one bounded scalar cursor, without loading ids.

    The shared flag subquery decides exclusion in SQL, including event-time ties.
    Only timestamps and that decision cross into Python; values, ids and the full
    flag archive are unnecessary. Keep one day set for eligible presence and a
    separate excluded-record count, so a fully excluded day has no source regime.
    Local day conversion stays in Window to retain civil midnight and DST rules.
    Neither excluded nor eligible rows accumulate, even on a densely sampled day.
    """
    stream = Stream("manuel", "manual", None, None, None, set())
    dropped = 0
    # The consumer owns the generator: grouping failures also close its live cursor.
    async with aclosing(_manual_records(session, metric, window)) as rows:
        async for measured_at, excluded in rows:
            if excluded:  # flagged as a test record: no value, counted apart
                dropped += 1
                continue
            stream.records += 1
            stream.days.add(window.local(measured_at))
    return stream, dropped


async def _manual_records(
    session: AsyncSession, metric: Metric, window: Window
) -> AsyncGenerator[tuple[datetime, bool], None]:
    """Yield window timestamps and shared exclusion decisions in fixed-size batches.

    Selecting scalar columns avoids ORM identity-map retention. The database keeps
    the flag-id subquery; neither an id list nor one query per measurement is needed.
    The cursor is scoped to this generator, including errors between batch fetches.
    """
    rows = await session.stream(
        select(
            ManualMeasurement.measured_at,
            ManualMeasurement.id.in_(excluded_measurements()),
        ).where(
            ManualMeasurement.metric == metric.manual,
            ManualMeasurement.measured_at >= window.start,
            ManualMeasurement.measured_at < window.stop,
        ),
        execution_options={"yield_per": _MANUAL_BATCH},
    )
    try:
        async for measured_at, excluded in rows:
            yield measured_at, excluded
    finally:
        # Also release the server cursor on conversion failures or task cancellation.
        await rows.close()


async def step_rows(session: AsyncSession, start: datetime, stop: datetime) -> int:
    """How many raw step rows meet ``[start, stop)`` (end after start, start before stop), read
    from the step window's closed index ranges: one start range would read every older row."""
    raw = RawHealthData
    parts = step_window_parts(session, raw, start, stop)
    counts = [
        select(func.count().label("rows")).where(raw.data_type == "steps", *part) for part in parts
    ]
    union = (counts[0] if len(counts) == 1 else union_all(*counts)).subquery("parts")
    return int(await session.scalar(select(func.coalesce(func.sum(union.c.rows), 0))) or 0)


def _counts(*conditions: ColumnElement[bool]):
    return (func.coalesce(func.sum(case((condition, 1), else_=0)), 0) for condition in conditions)


async def _normalized_exclusions(session: AsyncSession, read: str, data_type: str, window: Window):
    """Classify the single-type join once, with a separate time range for true orphans."""
    model, raw = NORMALIZED[read], RawHealthData
    start, stop = window.start, window.stop
    if read == "steps":
        parts = step_window_parts(session, raw, start, stop)
        retained = (model.end_time > start, model.start_time < stop)
    elif read == "sleep":
        # A wake date in range is present, so the freshness index has that same date.
        wake = sleep_wake_window(raw.source_end_time, start, stop)
        indexed = func.coalesce(raw.source_end_time, raw.source_start_time)
        parts = ((*wake, indexed >= start, indexed < stop),)
        retained = sleep_wake_window(model.end_time, start, stop)
    else:
        parts = ((raw.source_start_time >= start, raw.source_start_time < stop),)
        retained = (model.timestamp >= start, model.timestamp < stop)

    # normalized_counted for one type: (type, key) is unique, so the joined row answers
    # both raw probes. Keep the explicit false tests too: a malformed flag that matches
    # neither true nor false still falls into the residual class, as before.
    match = and_(raw.data_type == data_type, raw.google_data_point_id == model.google_data_point_id)
    quarantine = model.is_quarantined.is_(True)
    exclusion = case(
        (or_(quarantine, raw.is_quarantined.is_(True)), "quarantined"),
        (raw.source_deleted_at.is_not(None), "source_deleted"),
        (
            or_(
                model.is_quarantined.is_not(False),
                raw.is_quarantined.is_not(False),
                identity_queries.key_held_elsewhere(data_type, model.google_data_point_id),
            ),
            "superseded",
        ),
    )
    joined = (
        select(exclusion.label("reason"))
        .select_from(raw)
        .join(model, match)
        .where(model.provider == GOOGLE)
    )
    # Probe the entire raw key space, even for corrections outside the window or lacking
    # dates. Only a missing key permits the normalized row's retained dates. The offset
    # keeps one key probe per row of the window: planned as an anti-join, an overestimated
    # window hashes against every raw row of the type.
    has_raw = select(raw.id).where(match).offset(0).exists()
    orphans = select(case((quarantine, "quarantined"), else_="without_raw_record")).where(
        model.provider == GOOGLE, *retained, ~has_raw
    )
    # The disjoint ranges emit just one class per row. Group even the NULL (eligible)
    # class so no WHERE or second aggregate needs to repeat the holder predicate.
    classes = union_all(*(joined.where(*part) for part in parts), orphans).subquery()
    reason = classes.c.reason
    rows = await session.execute(select(reason, func.count()).group_by(reason))
    totals = {key: count for key, count in rows}
    return {key: totals.get(key, 0) for key in _EXCLUSION_KEYS}


async def metric_exclusions(session: AsyncSession, metric: Metric, window: Window) -> dict:
    """The rows of the window the shared definition does not count, broken down into classes
    (``EXCLUSION_POLICY``): each class is part of that complement, and the last one is the
    rest of it, so the classes always add up to every row left out and never overlap."""
    if metric.data_type is None:
        return dict.fromkeys(_EXCLUSION_KEYS, 0)
    if metric.read in NORMALIZED:
        return await _normalized_exclusions(session, metric.read, metric.data_type, window)
    else:
        start, stop = window.start, window.stop
        if metric.read == "raw_daily":
            start = datetime.combine(window.first, time.min, UTC)
            stop = datetime.combine(window.end + timedelta(days=1), time.min, UTC)
        raw = RawHealthData
        # The same classes the coverage hour cells count (app/models/coverage_projection.py).
        _, quarantined, deleted, held = record_classes(raw, metric.data_type)
        statement = select(*_counts(quarantined, deleted, held))
        candidates = summary_coverage_candidates(session, metric.data_type, window)
        statement = (
            statement.join(candidates, raw.id == candidates.c.id)
            if candidates is not None
            else statement.where(
                raw.data_type == metric.data_type,
                raw.source_start_time >= start,
                raw.source_start_time < stop,
            )
        )
        counts = tuple((await session.execute(statement)).one())
        counts = (counts[0], 0, counts[1], counts[2])
    return dict(zip(_EXCLUSION_KEYS, counts, strict=True))


def source_regime(stream: Stream, window: Window) -> SourceRegime | None:
    if not stream.days:
        return None
    return SourceRegime(
        source=stream.source,
        origin=stream.origin,
        device=stream.device,
        form_factor=stream.form_factor,
        platform=stream.platform,
        first_date=min(stream.days),
        last_date=max(stream.days),
        value_days=sum(day < window.today for day in stream.days),
        partial_today=window.today in stream.days,
        record_count=stream.records,
    )
