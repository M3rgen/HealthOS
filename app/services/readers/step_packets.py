"""Read step hour packets only when every hour a read reaches is current; else raw data.

One statement decides and reads, so the decision and the packets share a snapshot. Its
first column (``ok``) is a gate: the long steps' index is valid (else the unpacked-row probe
below could not use it), the fill has reached the window's first hour, no hour of the window
is dirty (revision, method, missing body), and no unpacked step row (unmeasurable or longer
than ``PACKED_SPAN``) can reach the window. Every packet row also proves its SHA-256. Any
failure raises ``PacketsUnusable`` and the caller reads raw data with its own statement.

Only the default eligibility (``DashboardSources().normalized(Steps, "steps")``) is
packed: callers keep source-deleted and traced reads on the raw reader.
"""

from collections.abc import AsyncGenerator, Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    ColumnElement,
    Text,
    Uuid,
    and_,
    case,
    cast,
    false,
    func,
    literal_column,
    or_,
    select,
)
from sqlalchemy import true as sql_true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import QueryableAttribute, aliased

from app.core.daily_operands import exact_json_loads
from app.core.timeutil import as_utc
from app.db.dialect import database_operation
from app.models.state import RawHealthData
from app.models.step_projection import StepHour, StepProjectionState, packable

from .health_evidence import raw_reference
from .measurement_windows import LONG_STEPS_VALID, step_is_long, utc_hour

METHOD = "google-steps-raw/1"
HOUR = timedelta(hours=1)
# Hour packets per fetch: one hour holds about a hundred documents.
_BATCH = 24


class PacketsUnusable(Exception):
    """The packets cannot serve this read; the raw reader can."""


def sha256_hex(value: ColumnElement[Any] | QueryableAttribute[Any]):
    """SHA-256 of a jsonb value's canonical text, as the builder stores it."""
    text = cast(value, Text)
    return func.encode(
        func.sha256(func.convert_to(text, literal_column("'UTF8'"))), literal_column("'hex'")
    )


def dirty(packet: type[StepHour]):
    """A packet that does not hold its hour's current revision in this method."""
    return or_(
        packet.built_revision != packet.revision,
        packet.method.is_distinct_from(METHOD),
        packet.samples.is_(None),
        packet.digest.is_(None),
    )


def _probes(lo: datetime, hi: datetime, start: datetime, stop: datetime):
    """The gate's probes: the fill reached ``lo``, a dirty hour of ``[lo, hi)``, an unpacked
    row (unmeasurable or longer than ``PACKED_SPAN``) reaching ``[start, stop)``."""
    hours, raw = aliased(StepHour), aliased(RawHealthData)
    filled = (
        select(StepProjectionState.id)
        .where(
            StepProjectionState.id == 1,
            or_(StepProjectionState.ready, StepProjectionState.filled_from <= lo),
        )
        .exists()
    )
    stale = select(hours.bucket).where(hours.bucket >= lo, hours.bucket < hi, dirty(hours))
    unpacked = select(raw.id).where(
        raw.data_type == "steps",
        step_is_long(raw),
        raw.source_start_time < stop,
        raw.source_end_time >= start,
        ~packable(raw.source_start_time, raw.source_end_time),
    )
    return filled, stale, unpacked


def _gate(lo: datetime, hi: datetime, start: datetime, stop: datetime):
    """True when the packets of ``[lo, hi)`` hold every row a read of ``[start, stop)`` needs.

    CASE fixes the order: the probes run only after the cheaper ones passed, and the
    unpacked-row probe only on a valid long steps' index (its rows' own partial index).
    """
    filled, stale, unpacked = _probes(lo, hi, start, stop)
    valid = literal_column(LONG_STEPS_VALID, Boolean)
    return case(
        (~valid, false()),
        (~filled, false()),
        (stale.exists(), false()),
        (unpacked.exists(), false()),
        else_=sql_true(),
    )


def raw_by_design(start: datetime, stop: datetime):
    """One boolean: the packets of ``[start, stop)`` are filled, current and intact, yet an
    unpacked row reaches the window, so the gate refuses them for good and every read takes
    the raw reader. A failed, pending or damaged fill is never this."""
    filled, stale, unpacked = _probes(start, stop, start, stop)
    hours = aliased(StepHour)
    damaged = select(hours.bucket).where(
        hours.bucket >= start, hours.bucket < stop, hours.digest != sha256_hex(hours.samples)
    )
    valid = literal_column(LONG_STEPS_VALID, Boolean)
    return select(
        case(
            (~valid, false()),
            (~filled, false()),
            (stale.exists(), false()),
            (damaged.exists(), false()),
            else_=unpacked.exists(),
        )
    )


def unpacked_reaching(start: datetime, stop: datetime):
    """One boolean: an unpacked step row (unmeasurable or longer than ``PACKED_SPAN``) reaches
    ``[start, stop)``, so the gate refuses the window's packets whatever their state."""
    _filled, _stale, unpacked = _probes(start, stop, start, stop)
    return select(unpacked.exists())


def unpacked_bounds(start: datetime, stop: datetime):
    """(start, end) of every unpacked row the gate finds reaching ``[start, stop)``: a read of
    a window none of them reaches can still be served from the packets."""
    _filled, _stale, unpacked = _probes(start, stop, start, stop)
    rows = unpacked.subquery()
    raw = aliased(RawHealthData)
    return select(raw.source_start_time, raw.source_end_time).where(raw.id.in_(select(rows.c.id)))


async def unpacked_intervals(
    session: AsyncSession, start: datetime, stop: datetime
) -> list[tuple[datetime, datetime]]:
    rows = await session.execute(unpacked_bounds(start, stop))
    return sorted(
        (as_utc(left), as_utc(right))
        for left, right in rows
        if left is not None and right is not None
    )


async def serves_raw_by_design(session: AsyncSession, start: datetime, stop: datetime) -> bool:
    return bool(await session.scalar(raw_by_design(start, stop)))


def statement(
    lo: datetime, hi: datetime, start: datetime, stop: datetime, *, with_evidence: bool = False
):
    """One row per packet of ``[lo, hi)`` in hour order, or one row of NULLs, each with the
    gate's answer; ``intact`` compares the stored digest with the body's."""
    gate = select(_gate(lo, hi, start, stop).label("ok")).subquery("gate")
    packet = aliased(StepHour)
    intact = packet.digest == sha256_hex(packet.samples)
    query = (
        select(
            gate.c.ok,
            packet.bucket,
            intact.label("intact"),
            cast(packet.samples, Text).label("samples"),
        )
        .select_from(gate)
        .outerjoin(packet, and_(gate.c.ok, packet.bucket >= lo, packet.bucket < hi))
        .order_by(packet.bucket)
    )
    if with_evidence:
        # A JSON round trip can change a number's spelling. Use the archived
        # payload hash, including when a correction reused the same raw row ID.
        entries = func.jsonb_array_elements(packet.samples).table_valued("entry").render_derived()
        raw_id = cast(entries.c.entry.op("->>")(0), Uuid)
        raw = RawHealthData
        key = cast(raw.id, Text)
        hashes = (
            select(func.jsonb_object_agg(key, raw.payload_hash))
            .select_from(entries)
            .correlate(packet)
        )
        # A digest proves the packet body, not its raw references. Use the original
        # UUID lookup for carry-in and whenever the range misses any entry.
        by_id = hashes.join(raw, raw.id == raw_id).scalar_subquery()
        hourly = (
            hashes.join(raw, key == entries.c.entry.op("->>")(0))
            .where(
                raw.data_type == "steps",
                raw.source_start_time >= packet.bucket,
                raw.source_start_time < packet.bucket + HOUR,
            )
            .having(func.count() == func.jsonb_array_length(packet.samples))
            .scalar_subquery()
        )
        current = func.coalesce(case((packet.bucket != lo, hourly)), by_id)
        query = query.add_columns(case((intact, current)).label("hashes"))
    return query


@database_operation
async def packed_documents(
    session: AsyncSession,
    lo: datetime,
    start: datetime,
    stop: datetime,
    keep: Callable[[datetime, datetime], bool],
    *,
    with_evidence: bool = False,
) -> AsyncGenerator[Any]:
    """The current raw documents of the packed rows that ``keep(start, end)`` accepts.

    ``lo`` (a UTC hour) is the first packet read and ``stop`` ends both the packets and the
    rows a row may start before; ``[start, stop)`` is the window unpacked rows are probed
    in. Each row is yielded once, from the first packet read that holds it, in raw
    (start, key) order: a packet lists its rows in that order, a row first held by a later
    packet starts in that packet's hour. Raises ``PacketsUnusable`` before the first document or
    part way; consumers discard what they read and use the raw reader.
    """
    query = statement(lo, stop, start, stop, with_evidence=with_evidence)
    result = await session.stream(query, execution_options={"yield_per": _BATCH})
    try:
        async for row in result:
            ok, bucket, intact, samples = row[:4]
            if not ok or (bucket is not None and not intact):
                raise PacketsUnusable
            if bucket is None:
                continue
            try:
                rows = [
                    (datetime.fromisoformat(left), datetime.fromisoformat(right), record, raw_id)
                    for raw_id, _key, left, right, record in exact_json_loads(samples or "[]")
                ]
            except (TypeError, ValueError) as exc:
                raise PacketsUnusable from exc
            for left, right, record, raw_id in rows:
                if bucket == max(utc_hour(left), lo) and keep(left, right):
                    if with_evidence:
                        try:
                            witness = raw_reference("google", UUID(raw_id), row.hashes.get(raw_id))
                        except (TypeError, ValueError, AttributeError) as exc:
                            raise PacketsUnusable from exc
                        if witness is None:
                            raise PacketsUnusable
                        yield record, witness
                    else:
                        yield record
    finally:
        await result.close()
