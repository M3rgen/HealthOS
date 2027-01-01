"""Read current Google weight measurements without reviving preserved archive columns."""

from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.core.records import RecordType
from app.models.health import Weight
from app.models.state import RawHealthData
from app.parsers.common import number, payload_for, temporal
from app.services.identities import Policy
from app.services.shared import finite_scale

from .rows_by_instant import TiedReadings, newest_rows


def read_current_weight(record: object) -> tuple[datetime, float] | None:
    """Use ingestion's payload, value and time parsers, then finite unit conversion.

    Invalid corrections can leave a Weight row in the archive. Its kilograms and
    timestamp are evidence of an older payload, never fallback measurement fields.
    Eligibility (quarantine, deletion and identity) remains the caller's responsibility.
    Numeric strings and measured zero follow the production parser's existing rules.
    """
    if not isinstance(record, dict):
        return None
    spec = RecordType("weight")
    grams = number(payload_for(spec, record).get("weightGrams"))
    timestamp, _, _ = temporal(spec, record)
    if grams is None or timestamp is None:
        return None
    # Check the finite source Decimal before scaling: a tiny negative can round
    # to signed zero in storage or underflow during float conversion. Signed
    # source zero remains valid; malformed/nonfinite numbers keep their policy.
    if grams.is_finite() and grams < 0:
        return None
    kilograms = finite_scale(grams, 1, 1000)
    return (timestamp, kilograms) if kilograms is not None else None


async def latest_weight(
    session: AsyncSession, stop: datetime, eligibility: ColumnElement[bool], policy: Policy
) -> tuple[datetime, float | None] | None:
    """The newest valid time group before ``stop``; a missing value denotes conflicting values.

    The first group of ``weight_groups``, the stream the profile and the body series read.
    """
    async with aclosing(weight_groups(session, stop, eligibility, policy=policy)) as groups:
        async for group in groups:
            return group
    return None


async def weight_groups(
    session: AsyncSession,
    stop: datetime,
    eligibility: ColumnElement[bool],
    *,
    policy: Policy,
    start: datetime | None = None,
    limit: int | None = None,
) -> AsyncGenerator[tuple[datetime, float | None]]:
    """Stream valid time groups in ``[start, stop)``, newest first; a missing value is a conflict.

    Only memory per batch is bounded; the scan has no total cap. It reaches older rows
    only past invalid corrections, and a cap would hide the valid measurement behind
    them. The caller stops the stream after the groups it needs: the profile after the
    first, the body series after its point limit. A ``limit`` of rows spares the database
    sorting the whole history for the first group (``newest_rows``). Source times
    are refreshed by store_records even when normalization is skipped. Ordering and the
    bounds must use those times, so an invalid correction cannot retain its old position or
    hide another valid Google/manual measurement. Of the sources with a valid value at one
    instant the one that ``TiedReadings`` counts makes the group, from all of its values.
    """
    raw = aliased(RawHealthData)  # eligibility probes the raw table itself
    bounds = [raw.source_start_time < stop]
    if start is not None:
        bounds.append(raw.source_start_time >= start)
    # Keep the lookup correlated so the planner starts with the raw type/time range.
    # A join can scan both tables in key order and discard the out-of-window rows.
    projected = (
        select(Weight.id)
        .where(
            Weight.google_data_point_id == raw.google_data_point_id,
            Weight.is_quarantined.is_(False),
            eligibility,
        )
        .correlate(raw)
        .offset(0)
        .exists()
    )
    statement = select(raw.source_start_time, raw.google_data_point_id, raw.raw_json).where(
        raw.data_type == "weight", *bounds, projected
    )
    rows = newest_rows(
        session, statement, raw.source_start_time, raw.google_data_point_id, limit=limit
    )

    def group(at: datetime, tied: TiedReadings) -> tuple[datetime, float | None]:
        counted = tied.counted("weight", policy)
        return at, None if counted.conflicting else counted.value

    instant, tied = None, TiedReadings()
    async with aclosing(rows):
        async for _, name, record in rows:
            measurement = read_current_weight(record)
            if measurement is None or measurement[0] >= stop:
                continue
            if start is not None and measurement[0] < start:
                continue
            if measurement[0] != instant:
                if instant is not None:
                    yield group(instant, tied)
                instant, tied = measurement[0], TiedReadings()
            tied.add(record, name, measurement[1])
        if instant is not None:
            yield group(instant, tied)
