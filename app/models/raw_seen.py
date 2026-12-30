"""When a raw record was last returned by its source, kept apart from the record (0051).

``raw_health_data.last_seen_at`` is written together with the row: on insert, with a changed
payload or source times, when a deletion mark is cleared. A fetch that returns a record
unchanged writes its sighting here instead (app/services/archive/storage.py), so the raw row
is not rewritten: it keeps its place in the heap and its index entries. Before, every sync
rewrote every returned row; with ``updated_at`` indexed no rewrite stayed on its page, so the
rows a reader needs were scattered over the whole table.

A record's last sighting is the later of the two values (``last_seen``). No row here means
the raw row's own value; rows are created on the first unchanged sighting, never backfilled.
The table holds no record content and nothing Google sent; its downgrade folds it back onto
the raw rows.

Every reader of a raw record's last sighting goes through this module: ``seen_since`` and
``unseen_since`` for deletion marking (a reader of the raw column alone would mark a record
returned unchanged as deleted), ``last_seen`` for the "returned last" order. Only this module,
the archive writer, the archive import and the migrations name the raw column
(tests/test_raw_seen_readers.py).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    ColumnElement,
    DateTime,
    ForeignKey,
    SQLColumnExpression,
    Uuid,
    and_,
    case,
    exists,
    func,
    literal_column,
    or_,
    select,
    update,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm.util import AliasedClass

from app.db.base import Base
from app.models.state import RawHealthData

TABLE = "raw_health_data_seen"
# RawHealthData itself or an alias of it (``aliased(RawHealthData)``).
Raw = type[RawHealthData] | AliasedClass[RawHealthData]
# A time, or a column holding one (a note's start: app/services/archive/pending_misses.py).
Moment = datetime | SQLColumnExpression[datetime]


class RawHealthDataSeen(Base):
    __tablename__ = TABLE
    # Only last_seen_at changes and it is in no index: an update can stay on its page (HOT)
    # while the page has room, which the fill factor keeps.
    __table_args__ = {"postgresql_with": {"fillfactor": 70}}

    raw_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("raw_health_data.id"), primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def _sighting(raw: Raw, moment: Moment):
    seen = RawHealthDataSeen
    return exists().where(seen.raw_id == raw.id, seen.last_seen_at >= moment)


def seen_since(raw: Raw, moment: Moment):
    """The record (``raw``: RawHealthData or an alias) was returned at or after ``moment``."""
    return or_(raw.last_seen_at >= moment, _sighting(raw, moment))


def unseen_since(raw: Raw, moment: Moment):
    """The record was not returned at or after ``moment`` (the negation of ``seen_since``).

    Usable in ``UPDATE ... WHERE``: a statement started after a writer committed sees its
    sighting even when the writer left the raw row as it was."""
    return and_(raw.last_seen_at < moment, ~_sighting(raw, moment))


def last_seen(raw: Raw, *, joined: SQLColumnExpression[datetime] | None = None):
    """The record's last sighting: the later of the row's own value and its sighting row.

    One lookup of the sighting row (its primary key) per row the expression is evaluated for;
    a reader of many rows left-joins the sightings instead and passes the time as ``joined``."""
    if joined is not None:
        return case((joined > raw.last_seen_at, joined), else_=raw.last_seen_at)
    later = (
        select(RawHealthDataSeen.last_seen_at)
        .where(
            RawHealthDataSeen.raw_id == raw.id, RawHealthDataSeen.last_seen_at > raw.last_seen_at
        )
        .scalar_subquery()
    )
    return func.coalesce(later, raw.last_seen_at)


def fold_sightings(rows: ColumnElement[bool]):
    """Copy a later sighting onto the raw rows ``rows`` (a condition on RawHealthData).

    For a row about to get a new payload: the version trigger (app/models/raw_versions.py)
    copies the row's own ``last_seen_at`` into the version it keeps, which must be the
    replaced payload's last sighting. Changes ``last_seen_at`` alone, which no invalidation
    trigger reads."""
    later = (
        select(RawHealthDataSeen.last_seen_at)
        .where(RawHealthDataSeen.raw_id == RawHealthData.id)
        .scalar_subquery()
    )
    return (
        update(RawHealthData)
        .where(rows, later > RawHealthData.last_seen_at)
        .values(last_seen_at=later)
        .execution_options(synchronize_session=False)
    )


def folded_last_seen():
    """The target row's later sighting, or its own value, in an ``INSERT INTO raw_health_data
    ... ON CONFLICT DO UPDATE SET`` clause (app/services/archive/storage.py).

    A subquery there is not correlated to the target table by SQLAlchemy (it would add
    raw_health_data to its FROM list), so the target's columns are named literally."""
    own = literal_column("raw_health_data.last_seen_at", DateTime(timezone=True))
    later = (
        select(RawHealthDataSeen.last_seen_at)
        .where(
            RawHealthDataSeen.raw_id == literal_column("raw_health_data.id", Uuid()),
            RawHealthDataSeen.last_seen_at > own,
        )
        .scalar_subquery()
    )
    return func.coalesce(later, own)
