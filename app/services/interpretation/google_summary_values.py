"""Stream and decode Google civil-day summary candidates.

Budget credit pairs a raw identity with its charged byte count in both ledgers.
Delivery requires a matching credit or a new full charge. A byte-count mismatch
blanks the entire statement's payload projection and refuses before decoding.
Heart bounds and unbudgeted reads stream eligible values by design without a
refusal gate.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from json import dumps
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    ColumnElement,
    SQLColumnExpression,
    Text,
    Uuid,
    and_,
    case,
    cast,
    func,
    inspect,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncResult, AsyncSession
from sqlalchemy.sql.selectable import FromClause

from app.core.daily_operands import exact_json_loads, json_operand
from app.core.records import RecordType
from app.db.dialect import database
from app.models.google_civil_days import GoogleSummaryDiscordantDay
from app.models.raw_seen import last_seen
from app.models.raw_versions import RawHealthDataVersion
from app.models.state import RawHealthData
from app.parsers.google_daily import DAILY_SPO2_FIELDS, daily_field, daily_spo2
from app.services.identities import google_source
from app.services.readers import (
    ArchiveTrace,
    CapturedSummary,
    DailyHrvValue,
    DailyInputBudget,
    DailyInputLimit,
    DailyValue,
    DashboardSources,
    InputEvidence,
    SummaryCapture,
    SummaryInputsChanged,
    daily_input_row,
    raw_reference,
)
from app.services.shared import finite_number

SUMMARY_FIELDS = {
    "daily-resting-heart-rate": ("resting_bpm", ("beatsPerMinute",)),
    "daily-heart-rate-variability": (
        "hrv_ms",
        (
            "averageHeartRateVariabilityMilliseconds",
            "rootMeanSquareOfSuccessiveDifferencesMilliseconds",
            "deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds",
            "rmssd",
        ),
    ),
    "daily-oxygen-saturation": ("spo2", DAILY_SPO2_FIELDS),
}


def summary_value(
    metric: str, payload: dict[str, Any], fields: tuple[str, ...]
) -> tuple[str, Decimal] | None:
    field, value = daily_spo2(payload) if metric == "spo2" else daily_field(metric, payload, fields)
    return (field, value) if field is not None and value is not None else None


def reported_platform(record: object) -> str | None:
    data_source = record.get("dataSource") if isinstance(record, dict) else None
    value = data_source.get("platform") if isinstance(data_source, dict) else None
    return value if isinstance(value, str) else None


def platform_source(record: object) -> str:
    return google_source(reported_platform(record))


@dataclass(frozen=True)
class SummaryDecoder:
    batch_size: int
    payload: Callable[[RecordType, dict], dict]
    daily_value: type[DailyValue]

    def document(
        self, spec: RecordType, keys: tuple[str, ...], values: list[Any], *, capture: bool
    ) -> dict:
        if keys:
            return _projected_record(spec, keys, values)
        if capture:
            return exact_json_loads(values[0], retain_wire_types=True)
        return exact_json_loads(values[0])


def _summary_payload(raw: type[RawHealthData] | type[RawHealthDataVersion], kinds: tuple[str, ...]):
    payloads = []
    for kind in kinds:
        spec = RecordType(kind)
        payload = func.coalesce(
            *(raw.raw_json.op("->")(k) for k in (spec.json_key, spec.payload_key, kind))
        )
        payloads.append((raw.data_type == kind, payload))
    return case(*payloads)


def google_summary_key(
    session: AsyncSession,
    raw: type[RawHealthData] | type[RawHealthDataVersion],
    kinds: tuple[str, ...],
):
    return database(session).google_summary_day(
        _summary_payload(raw, kinds), inspect(raw).selectable
    )


def _summary_projection(metrics: Mapping[str, tuple[str, tuple[str, ...]]]):
    raw = RawHealthData.raw_json
    payload = _summary_payload(RawHealthData, tuple(metrics))
    keys = tuple(dict.fromkeys(key for _, fields in metrics.values() for key in fields))
    return keys, (
        cast(raw.op("->")("dataSource").op("->")("platform"), Text),
        *(cast(payload.op("->")(key), Text) for key in keys),
    )


def _projected_record(spec: RecordType, keys: tuple[str, ...], values: list[Any]) -> dict:
    platform, *fields = values
    decoded_platform = exact_json_loads(platform) if platform is not None else None
    return {
        "dataSource": {"platform": decoded_platform if isinstance(decoded_platform, str) else None},
        spec.json_key: {
            key: json_operand(value)
            for key, value in zip(keys, fields, strict=True)
            if value is not None
        },
    }


def civil_summary_candidates(
    session: AsyncSession, first: date, following: date, kinds: tuple[str, ...]
):
    """Physical inputs to a civil summary read, including rejected timestamp inputs."""
    raw = RawHealthData
    day = google_summary_key(session, raw, kinds)
    start, stop = (datetime.combine(edge, time.min, UTC) for edge in (first, following))
    typed = select(raw.id, day.label("civil_day")).where(raw.data_type.in_(kinds))
    # Keep the civil projection from being repeated by each outer comparison.
    ordinary = (
        typed.where(raw.source_start_time >= start, raw.source_start_time < stop)
        .offset(0)
        .subquery()
    )
    # Remote candidates come from the sparse civil-day index (0063).
    side = GoogleSummaryDiscordantDay.__table__
    discordant = (
        select(side.c.raw_id.label("id"), side.c.civil_day.label("civil_day"))
        .select_from(side)
        .join(raw, raw.id == side.c.raw_id)
        .where(
            side.c.data_type.in_(kinds),
            side.c.civil_day >= first.isoformat(),
            side.c.civil_day < following.isoformat(),
            or_(
                raw.source_start_time < start,
                raw.source_start_time >= stop,
                raw.source_start_time.is_(None),
            ),
            # Only where the record itself gives the stored key: a changed index row never
            # puts a summary on another day (checked on the rows the index returned).
            day == side.c.civil_day,
        )
    )
    return union_all(select(ordinary), discordant).subquery("summary_days")


def paid_summary_day(
    session: AsyncSession, raw: Any, first: date, following: date, kinds: tuple[str, ...]
) -> tuple[ColumnElement[str], ColumnElement[bool]]:
    """``civil_summary_candidates`` tested on the raw row ``raw`` itself: its civil day, and
    whether it is a candidate. For reads of paid rows, whose work then follows the paid rows:
    joined with the window's candidates, a plan that expects one paid row (no statistics
    yet) rescans or compares every candidate for each paid row.

    Each arm's candidate of a row is the row itself (the side table is keyed by raw ID), and
    the discordant arm requires the side's day to be the row's own key, so the day is the
    row's key on either arm; the arms stay disjoint by start time."""
    day = google_summary_key(session, raw, kinds)
    start, stop = (datetime.combine(edge, time.min, UTC) for edge in (first, following))
    side = GoogleSummaryDiscordantDay.__table__
    discordant = (
        select(side.c.raw_id)
        .where(
            side.c.raw_id == raw.id,
            side.c.data_type.in_(kinds),
            side.c.civil_day >= first.isoformat(),
            side.c.civil_day < following.isoformat(),
            or_(
                raw.source_start_time < start,
                raw.source_start_time >= stop,
                raw.source_start_time.is_(None),
            ),
            day == side.c.civil_day,
        )
        .exists()
    )
    ordinary = and_(
        raw.data_type.in_(kinds), raw.source_start_time >= start, raw.source_start_time < stop
    )
    return day, or_(ordinary, discordant)


def _in_civil_range(day: ColumnElement[str], first: date, following: date):
    return (day >= first.isoformat()) & (day < following.isoformat())


async def _admitted_rows(
    rows: AsyncResult, budget: DailyInputBudget | None, capture: SummaryCapture | None = None
):
    if budget is None:
        async for row in rows:
            yield row
        return
    # Admit the complete set from the same statement snapshot before decoding values.
    admitted = []
    with budget.atomic() as staged:
        async for *row, table, identifier, size, scope, eligible, fits in rows:
            if not fits:
                raise DailyInputLimit("input_budget_exceeded")
            staged.add(table, identifier, size, scope=scope)
            if capture is not None:
                capture.pending.discard((table, identifier, size, scope))
            if eligible:
                admitted.append(row)
        if capture is not None and capture.pending:
            raise SummaryInputsChanged
    for row in admitted:
        yield row


def _summary_admission(
    session: AsyncSession,
    candidates: FromClause,
    metrics: Mapping[str, tuple[str, tuple[str, ...]]],
    eligible: ColumnElement[bool],
):
    raw = RawHealthData
    table, identifier, size = daily_input_row(
        session, raw.__tablename__, raw.id, raw.raw_json
    ).selected_columns
    scope = case(
        {kind: f"google.{metric}" for kind, (metric, _) in metrics.items()}, value=raw.data_type
    )
    return (
        select(
            table.label("table_name"),
            identifier.label("raw_id"),
            size.label("byte_size"),
            scope.label("scope"),
            eligible.label("eligible"),
            candidates.c.civil_day,
        )
        .join(candidates, raw.id == candidates.c.id)
        .cte("summary_admission")
        .prefix_with("MATERIALIZED")
    )


def _summary_fits(session: AsyncSession, probe: FromClause, budget: DailyInputBudget):
    db = database(session)
    credit, rows, size = budget.admission_credit(RawHealthData.__tablename__)
    facts = [
        {"a": str(identifier), "b": current, "c": charged_size}
        for identifier, (current, charged_size) in credit.items()
        if isinstance(identifier, UUID)
    ]
    if facts:
        facts_table = db.archive_fact_relation(
            dumps(facts).encode(),
            (("identifier", Text), ("current", Boolean), ("byte_size", BigInteger)),
        ).subquery()
        # Give the materialized key a SQL type so the join can index it.
        charged = (
            select(
                cast(db.archive_uuid(facts_table.c.identifier), Uuid).label("raw_id"),
                facts_table.c.current,
                facts_table.c.byte_size,
            )
            .cte("summary_credit")
            .prefix_with("MATERIALIZED")
        )
        accounted = charged.c.current
        source = probe.outerjoin(charged, probe.c.raw_id == charged.c.raw_id)
        new_rows = func.count().filter(accounted.is_(None))
        new_bytes = func.sum(probe.c.byte_size).filter(accounted.is_(None))
        all_current = func.count().filter(accounted.is_distinct_from(True)) == 0
        matches = func.count().filter(charged.c.byte_size != probe.c.byte_size) == 0
    else:
        source = probe
        new_rows = func.count()
        new_bytes = func.sum(probe.c.byte_size)
        all_current = new_rows == 0
        matches = true()
    room = (new_rows <= rows) & (func.coalesce(new_bytes, 0) <= size)
    return select((matches & (all_current | room)).label("fits")).select_from(source).subquery()


def _budgeted_summary_query(
    session: AsyncSession,
    probe: FromClause,
    columns: tuple[SQLColumnExpression[Any], ...],
    budget: DailyInputBudget,
):
    raw = RawHealthData
    # The statement snapshot includes the entire admission set. Project no
    # payload text for a refused read, even when the cursor prefetches.
    capacity = _summary_fits(session, probe, budget)
    deliver = capacity.c.fits & probe.c.eligible
    return (
        select(
            raw.data_type,
            *(case((deliver, column)) for column in columns),
            probe.c.civil_day,
            raw.id,
            raw.payload_hash,
            probe.c.table_name,
            probe.c.raw_id,
            probe.c.byte_size,
            probe.c.scope,
            probe.c.eligible,
            capacity.c.fits,
        )
        .join(probe, raw.id == probe.c.raw_id)
        .join(capacity, true())
    )


def _capture_columns() -> tuple[SQLColumnExpression[Any], ...]:
    raw = RawHealthData
    return (
        raw.google_data_point_id,
        raw.source_start_time,
        raw.source_end_time,
        raw.source_timezone,
        func.row_number().over(order_by=(raw.data_type, raw.google_data_point_id, raw.id)),
    )


def _capture_summary(
    capture: SummaryCapture, kind: str, day: date, values: list[Any], record: dict, payload: dict
) -> None:
    _, point, start, end, zone, ordinal, _, identifier, version = values
    capture.rows.append(
        CapturedSummary(
            kind, point, start, end, zone, ordinal, day, identifier, version, record, payload
        )
    )


def _summary_order(session: AsyncSession, raw: type[RawHealthData], day_key: ColumnElement[str]):
    # Only rivals for the same metric and civil day need the sighting lookup.
    rivals = func.count().over(partition_by=(raw.data_type, day_key))
    recency = case((rivals > 1, last_seen(raw)))
    return (
        day_key,
        recency.nulls_last(),
        database(session).archive_order(RawHealthData.google_data_point_id).nulls_last(),
        RawHealthData.id,
    )


PaidSummaryFact = tuple[date, str, str, UUID, str, date | None, str]
_PAID_SUMMARY_BATCH = 256


def _paid_civil_summaries(
    paid: tuple[PaidSummaryFact, ...],
) -> dict[tuple[date, UUID], dict[str, str]]:
    civil = {}
    metadata = {}
    for day, scope, table, identifier, kind, civil_day, version in paid:
        fields = SUMMARY_FIELDS.get(kind)
        if (
            table != RawHealthData.__tablename__
            or fields is None
            or scope != f"google.{fields[0]}"
            or not isinstance(identifier, UUID)
            or not isinstance(version, str)
            or len(version) != 64
            or any(digit not in "0123456789abcdef" for digit in version)
        ):
            raise SummaryInputsChanged
        descriptor = kind, civil_day, version
        if metadata.setdefault(identifier, descriptor) != descriptor:
            raise SummaryInputsChanged
        if day == civil_day:
            civil[day, identifier] = {
                "a": day.isoformat(),
                "b": str(identifier),
                "c": kind,
                "d": scope,
                "e": version,
            }
    return civil


async def paid_summary_ranks(
    session: AsyncSession, paid: tuple[PaidSummaryFact, ...]
) -> dict[tuple[date, UUID], int]:
    """Order the checked civil occurrences without transferring their bodies."""
    civil = _paid_civil_summaries(paid)
    if not civil:
        return {}
    relation = _rank_relation(session, list(civil.values()))
    statement = _rank_statement(session, relation)
    rows = await session.stream(statement, execution_options={"yield_per": _PAID_SUMMARY_BATCH})
    try:
        found = [(civil_day, identifier) async for civil_day, identifier in rows]
    finally:
        await rows.close()
    return _ranks(found, civil)


def prefetched_summary_ranks(
    rows: Any, paid: tuple[PaidSummaryFact, ...]
) -> dict[tuple[date, UUID], int]:
    """``paid_summary_ranks`` over the rows of ``plan_rank_statement`` that a request
    already received: the same order, each checked civil occurrence exactly once."""
    return _ranks(rows, _paid_civil_summaries(paid))


def _ranks(rows: Any, civil: Mapping[tuple[date, UUID], object]) -> dict[tuple[date, UUID], int]:
    ranks: dict[tuple[date, UUID], int] = {}
    previous_day = None
    ordinal = 0
    for civil_day, identifier in rows:
        day = date.fromisoformat(civil_day)
        key = day, identifier
        if key not in civil or key in ranks:
            raise SummaryInputsChanged
        ordinal = ordinal + 1 if day == previous_day else 1
        ranks[key] = ordinal
        previous_day = day
    if ranks.keys() != civil.keys():
        raise SummaryInputsChanged
    return ranks


def plan_rank_statement(
    session: AsyncSession,
    first: date,
    following: date,
    kinds: tuple[str, ...],
    paid: Mapping[str, Mapping[UUID, tuple[date, ...]]],
):
    """The rank read of a plan's paid civil summary occurrences, built from the plan
    alone (``paid``: scope -> ID -> its paid dates): the population is every paid (date,
    ID) whose civil date is that date, ordered as ``paid_summary_ranks`` orders the
    checked facts. ``None`` when nothing is paid."""
    rows = [
        {"a": day.isoformat(), "b": str(identifier), "c": kind, "d": scope, "e": None}
        for kind in kinds
        for scope in (f"google.{SUMMARY_FIELDS[kind][0]}",)
        for identifier, days in sorted(paid.get(scope, {}).items())
        for day in days
    ]
    if not rows:
        return None
    civil = civil_summary_candidates(session, first, following, kinds)
    return _rank_statement(session, _rank_relation(session, rows), civil)


def _rank_relation(session: AsyncSession, rows: list[dict]):
    db = database(session)
    facts = db.archive_fact_relation(
        dumps(rows).encode(),
        (
            ("civil_day", Text),
            ("identifier", Text),
            ("kind", Text),
            ("scope", Text),
            ("version", Text),
        ),
    ).subquery()
    return select(
        facts.c.civil_day,
        cast(db.archive_uuid(facts.c.identifier), Uuid).label("raw_id"),
        facts.c.kind,
        facts.c.scope,
        facts.c.version,
    ).subquery("paid_summary")


def _rank_statement(session: AsyncSession, paid_relation: Any, civil: Any = None):
    """Checked facts carry their version; a plan's population is its civil occurrences."""
    raw = RawHealthData
    matching = (raw.id == paid_relation.c.raw_id) & (raw.data_type == paid_relation.c.kind)
    statement = select(paid_relation.c.civil_day, raw.id).select_from(paid_relation)
    if civil is None:
        statement = statement.join(raw, matching & (raw.payload_hash == paid_relation.c.version))
    else:
        statement = statement.join(raw, matching).join(
            civil,
            (civil.c.id == raw.id) & (civil.c.civil_day == paid_relation.c.civil_day),
        )
    return statement.order_by(*_summary_order(session, raw, paid_relation.c.civil_day))


async def summary_candidates(
    session: AsyncSession,
    first: date,
    following: date,
    sources: DashboardSources,
    *,
    decoder: SummaryDecoder,
    trace: ArchiveTrace | None = None,
):
    """Stream candidates in civil day, effective sighting, byte key and raw ID order."""
    metrics = {kind: read for kind, read in SUMMARY_FIELDS.items() if read[0] in sources.metrics}
    if not metrics:
        return
    # Package checks can span the whole archive. Project the fields used for
    # the decision so wide unrelated source data stays out of their cursor.
    keys, columns = (
        _summary_projection(metrics)
        if sources.project_google_summaries
        else ((), (cast(RawHealthData.raw_json, Text),))
    )
    candidates = civil_summary_candidates(session, first, following, tuple(metrics))
    day_key = candidates.c.civil_day
    raw = RawHealthData
    budget = trace.budget if trace is not None else None
    capture = (
        trace.summary_capture if trace is not None and budget is not None and not keys else None
    )
    if capture is not None:
        columns += _capture_columns()
    eligible = _in_civil_range(day_key, first, following) & sources.raw(tuple(metrics))
    if budget is not None:
        probe = _summary_admission(session, candidates, metrics, eligible)
        day_key = probe.c.civil_day
        query = _budgeted_summary_query(session, probe, columns, budget)
    else:
        projected = (*columns, day_key)
        if trace is not None:
            projected += (raw.id, raw.payload_hash)
        query = (
            select(raw.data_type, *projected)
            .where(eligible)
            .join(candidates, raw.id == candidates.c.id)
        )
    daily = await session.stream(
        query.order_by(*_summary_order(session, raw, day_key)),
        execution_options={"yield_per": decoder.batch_size},
    )
    try:
        async for kind, *values in _admitted_rows(daily, budget, capture):
            spec = RecordType(kind)
            record = decoder.document(
                spec, keys, values[: len(columns)], capture=capture is not None
            )
            civil_day, *origin = values[len(columns) :]
            payload = decoder.payload(spec, record)
            day = date.fromisoformat(civil_day)
            if capture is not None:
                _capture_summary(capture, kind, day, values, record, payload)
            key, fields = metrics[kind]
            decoded = summary_value(key, payload, fields)
            if decoded is not None:
                field, value = decoded
                measured = finite_number(value)
                platform = reported_platform(record)
                source = google_source(platform)
                measurement = (
                    DailyHrvValue(
                        measured, source, "GOOGLE", hrv_definition="RMSSD", platform=platform
                    )
                    if key == "hrv_ms"
                    else decoder.daily_value(measured, source, "GOOGLE", (), platform)
                )
                if trace is not None:
                    if trace.decoded_summaries is not None:
                        rival_key = day, key, source
                        trace.decoded_summaries[rival_key] = (
                            trace.decoded_summaries.get(rival_key, 0) + 1
                        )
                    trace.scalars[day, key, source] = InputEvidence.single(
                        f"google/{key}/{field}/1",
                        raw_reference("google", *origin),
                        platform=platform,
                        definition="daily_average" if key == "spo2" else None,
                    )
                yield day, key, measurement
        if capture is not None:
            capture.complete = True
    finally:
        # Exhaustion alone does not close an interrupted server-side cursor.
        await daily.close()
