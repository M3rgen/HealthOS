"""Disposable UTC-hour counts of the Google raw records the coverage report reads.

The coverage report (app/services/synchronization/retrieval_coverage.py) reads, for every data
type without a metric adapter, each raw row of the window: its eligibility class (counted,
quarantined, marked deleted at the source, superseded) and the ``dataSource`` of the counted
ones. On a cold cache that is one random heap page per row. These cells hold the same facts
grouped by type, UTC hour of ``source_start_time`` and source: per cell the rows of each class
and the earliest counted start. A window whose bounds are whole UTC hours, in a zone whose
local date does not change inside any of its hours, is answered from them exactly.

The cells are a read model: rebuilt from the archive by the derived-refresh job
(app/services/readers/coverage_maintenance.py), invalidated in the writing transaction by
row triggers (app/models/coverage_invalidation.py, frozen in migration 20261128_0052), read
only when no hour of the window is dirty (app/services/readers/coverage_cells.py). Nothing
here changes the archive; dropping the tables loses nothing.

Types with a metric adapter (their presence comes from values, not rows) and the wake-dated
types (their presence day is the end's) are not projected: ``UNPROJECTED_TYPES``.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    and_,
    func,
    literal_column,
    or_,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.eligibility import normalized_quarantined, raw_counted_of_type

# The coverage metrics' data types (app/services/synchronization/coverage_reading.METRICS),
# the wake-dated types (app/google_health/data_types.WAKE_DATED_TYPES) and heart rate: about
# twenty thousand rows a day, so a window of a few days already exceeds the report's record
# limit (answered from an index count), while its cells would cost most of the fill and a
# trigger call on the archive's most written rows. Frozen in migration 20261128_0052's trigger
# conditions; tests/test_coverage_projection.py keeps the lists equal.
UNPROJECTED_TYPES = (
    "body-fat",
    "daily-heart-rate-variability",
    "daily-oxygen-saturation",
    "daily-resting-heart-rate",
    "heart-rate",
    "height",
    "respiratory-rate-sleep-summary",
    "sleep",
    "steps",
    "weight",
)
UNPROJECTED_SQL = ", ".join(f"'{name}'" for name in UNPROJECTED_TYPES)
# Hours are kept for starts in the years 1-9999 only (a window never reaches others).
FIRST_SQL = "'0001-01-01 00:00:00+00'::timestamptz"
PAST_LAST_SQL = "'10000-01-01 00:00:00+00'::timestamptz"


class CoverageHour(Base):
    """One (type, UTC hour, source) cell: the hour's raw rows of that type and source.

    ``source_digest`` is the SHA-256 of the source's jsonb text ('' when the record has no
    ``dataSource``); ``first_counted`` is the earliest start of the counted rows, the order in
    which the raw reader meets the sources. A cell whose rows all moved away keeps zeros.
    """

    __tablename__ = "coverage_hours"

    data_type: Mapped[str] = mapped_column(String(128), primary_key=True)
    bucket: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    source_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    first_counted: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    counted: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    quarantined: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    source_deleted: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    superseded: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))


class CoverageSource(Base):
    """A source by its digest: the jsonb ``dataSource`` exactly as stored (NULL: none)."""

    __tablename__ = "coverage_sources"

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[object | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))


class CoverageDirty(Base):
    """The (type, hour)s a committed write changed since their cells were built.

    Written by the row triggers, one row per transaction and hour (the transaction id keeps
    concurrent writers from ever meeting on a key), deleted by the builder for exactly the rows
    its snapshot saw. A row here makes its hour unusable for readers.
    """

    __tablename__ = "coverage_dirty"
    __table_args__ = (Index("ix_coverage_dirty_type_bucket", "data_type", "bucket"),)

    xact: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    data_type: Mapped[str] = mapped_column(String(128), primary_key=True)
    bucket: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)


class CoverageProjectionState(Base):
    """A type's fill cursor: every hour at or after ``filled_from`` is known (``ready``: all).

    A known hour without cells holds no row of the type; any later write to it leaves a dirty
    row through the triggers. A type without a row here is not known at all.
    """

    __tablename__ = "coverage_projection_state"

    data_type: Mapped[str] = mapped_column(String(128), primary_key=True)
    filled_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ready: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))


def projected(data_type: str) -> bool:
    return data_type not in UNPROJECTED_TYPES


def hour_of(moment: Any):
    """The UTC hour of a timestamp expression (``date_trunc``, as the triggers compute it)."""
    return func.date_trunc("hour", moment, literal_column("'UTC'"))


def record_classes(raw: Any, data_type: str):
    """(counted, quarantined, source_deleted, superseded) of the raw row ``raw`` of ``data_type``.

    The coverage exclusion classes (``EXCLUSION_POLICY``: first match, never overlapping) of a
    query that keeps ``raw.data_type == data_type``; ``counted`` is the shared eligibility
    (app/models/eligibility.py). Every row is in exactly one of the four.
    """
    counted = raw_counted_of_type(raw, data_type)
    left_out = ~counted
    quarantined = and_(
        left_out,
        or_(raw.is_quarantined.is_(True), *normalized_quarantined(raw, (data_type,))),
    )
    deleted = and_(left_out, ~quarantined, raw.source_deleted_at.is_not(None))
    # What is left: a live, unquarantined raw row whose record another row holds.
    held = and_(left_out, ~quarantined, raw.source_deleted_at.is_(None))
    return counted, quarantined, deleted, held
