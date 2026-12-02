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
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    Boolean,
    ColumnElement,
    Text,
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

from app.db.dialect import database_operation
from app.models.state import RawHealthData
from app.models.step_projection import StepHour, StepProjectionState, packable

from .measurement_windows import LONG_STEPS_VALID, step_is_long

METHOD = "google-steps-raw/1"
TABLES = {StepHour.__tablename__, StepProjectionState.__tablename__}
HOUR = timedelta(hours=1)
# Hour packets per fetch: one hour holds about a hundred documents.
_BATCH = 24


class PacketsUnusable(Exception):
    """The packets cannot serve this read; the raw reader can."""


def utc_hour(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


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


def _gate(lo: datetime, hi: datetime, start: datetime, stop: datetime):
    """True when the packets of ``[lo, hi)`` hold every row a read of ``[start, stop)`` needs.

    CASE fixes the order: the probes run only after the cheaper ones passed, and the
    unpacked-row probe only on a valid long steps' index (its rows' own partial index).
    """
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
    valid = literal_column(LONG_STEPS_VALID, Boolean)
    return case(
        (~valid, false()),
        (~filled, false()),
        (stale.exists(), false()),
        (unpacked.exists(), false()),
        else_=sql_true(),
    )


def statement(lo: datetime, hi: datetime, start: datetime, stop: datetime):
    """One row per packet of ``[lo, hi)`` in hour order, or one row of NULLs, each with the
    gate's answer; ``intact`` compares the stored digest with the body's."""
    gate = select(_gate(lo, hi, start, stop).label("ok")).subquery("gate")
    packet = aliased(StepHour)
    intact = packet.digest == sha256_hex(packet.samples)
    return (
        select(gate.c.ok, packet.bucket, intact.label("intact"), packet.samples)
        .select_from(gate)
        .outerjoin(packet, and_(gate.c.ok, packet.bucket >= lo, packet.bucket < hi))
        .order_by(packet.bucket)
    )


@database_operation
async def packed_documents(
    session: AsyncSession,
    lo: datetime,
    start: datetime,
    stop: datetime,
    keep: Callable[[datetime, datetime], bool],
) -> AsyncGenerator[dict]:
    """The current raw documents of the packed rows that ``keep(start, end)`` accepts.

    ``lo`` (a UTC hour) is the first packet read and ``stop`` ends both the packets and the
    rows a row may start before; ``[start, stop)`` is the window unpacked rows are probed
    in. Each row is yielded once, from the first packet read that holds it, in raw
    (start, key) order: a packet lists its rows in that order, a row first held by a later
    packet starts in that packet's hour. Raises ``PacketsUnusable`` before the first document or
    part way; consumers discard what they read and use the raw reader.
    """
    result = await session.stream(
        statement(lo, stop, start, stop), execution_options={"yield_per": _BATCH}
    )
    try:
        async for ok, bucket, intact, samples in result:
            if not ok or (bucket is not None and not intact):
                raise PacketsUnusable
            if bucket is None:
                continue
            try:
                rows = [
                    (datetime.fromisoformat(left), datetime.fromisoformat(right), record)
                    for _raw_id, _key, left, right, record in samples or ()
                ]
            except (TypeError, ValueError) as exc:
                raise PacketsUnusable from exc
            for left, right, record in rows:
                if bucket == max(utc_hour(left), lo) and keep(left, right):
                    yield record
    finally:
        await result.close()
