"""Disposable UTC-hour packets of the eligible Google step rows (current raw documents).

A step row is packed into every UTC hour its raw interval touches: the hours that
``[source_start_time, source_end_time)`` overlaps, or the start's hour when the end is not
after the start. Only "packable" rows are packed: finite bounds within the years 1-9999 and
at most ``PACKED_SPAN`` apart. Other rows (unmeasurable or longer) are never packed; a
packet read that one of them could reach uses the raw reader instead. The same rules exist
as SQL text for the invalidation triggers (app/models/step_invalidation.py, frozen in
migration 20261128_0050) and as SQLAlchemy expressions for the builder.
"""

from datetime import datetime, timedelta

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    ColumnElement,
    DateTime,
    Integer,
    String,
    and_,
    case,
    false,
    func,
    literal_column,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, QueryableAttribute, mapped_column

from app.db.base import Base

PACKED_SPAN = timedelta(days=31)
PACKED_SPAN_SQL = "interval '31 days'"
FIRST_SQL = "'0001-01-01 00:00:00+00'::timestamptz"
PAST_LAST_SQL = "'10000-01-01 00:00:00+00'::timestamptz"


class StepHour(Base):
    __tablename__ = "google_step_hours"

    bucket: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))
    built_revision: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    method: Mapped[str | None] = mapped_column(String(64))
    samples: Mapped[list | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    digest: Mapped[str | None] = mapped_column(String(64))


class StepProjectionState(Base):
    """The fill cursor: every hour at or after ``filled_from`` is known (``ready``: all).

    A known hour without a ``google_step_hours`` row holds no packable eligible step row:
    any later write touching it creates its row through the triggers (as a dirty hour).
    """

    __tablename__ = "google_step_projection_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filled_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ready: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))


class StepPending(Base):
    """Hours a transaction already bumped, written by the step row triggers.

    PostgreSQL only (app/models/step_invalidation.py): it dedupes one transaction's bumps,
    and a deferred trigger deletes its rows at commit, so no other transaction sees one.
    """

    __tablename__ = "google_step_pending"

    xact: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    bucket: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)


# A mapped or selected timestamp column (the raw bounds, a subquery's columns).
Moment = ColumnElement[datetime | None] | QueryableAttribute[datetime | None]


def packable_sql(start: str, end: str) -> str:
    """``packable`` as SQL text; CASE keeps the subtraction away from unmeasurable bounds."""
    measurable = (
        f"{start} >= {FIRST_SQL} AND {start} < {PAST_LAST_SQL} "
        f"AND {end} >= {FIRST_SQL} AND {end} < {PAST_LAST_SQL}"
    )
    return f"CASE WHEN {measurable} THEN {end} - {start} <= {PACKED_SPAN_SQL} ELSE false END"


def hours_sql(start: str, end: str) -> str:
    """The set-returning call that lists the UTC hours a packable row touches (none else)."""
    packable = packable_sql(start, end)
    last = f"CASE WHEN {end} > {start} THEN {end} - interval '1 microsecond' ELSE {start} END"
    return (
        f"generate_series(CASE WHEN {packable} THEN date_trunc('hour', {start}, 'UTC') END, "
        f"CASE WHEN {packable} THEN date_trunc('hour', {last}, 'UTC') END, interval '1 hour')"
    )


def packable(start: Moment, end: Moment):
    """``packable_sql`` on column expressions (the builder's and the reader's filter)."""
    first, past_last = literal_column(FIRST_SQL), literal_column(PAST_LAST_SQL)
    measurable = and_(start >= first, start < past_last, end >= first, end < past_last)
    return case((measurable, (end - start) <= literal_column(PACKED_SPAN_SQL)), else_=false())


def touched_hours(start: Moment, end: Moment):
    """``hours_sql`` on column expressions."""
    rule = packable(start, end)
    utc = literal_column("'UTC'")
    last = case((end > start, end - literal_column("interval '1 microsecond'")), else_=start)
    return func.generate_series(
        case((rule, func.date_trunc("hour", start, utc))),
        case((rule, func.date_trunc("hour", last, utc))),
        literal_column("interval '1 hour'"),
    )
