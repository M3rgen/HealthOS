"""Read a type's coverage cells only when every hour of the window is current; else raw data.

One statement decides and reads, so the decision and the cells share a snapshot. Its first
column (``ok``) is the gate: the type's fill has reached the window's first hour and no hour of
the window is dirty (app/models/coverage_invalidation.py). A failed gate, or a counted cell
whose source is missing, raises ``CellsUnusable`` and the caller reads raw data instead.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.dialect import database_operation
from app.models.coverage_projection import (
    CoverageDirty,
    CoverageHour,
    CoverageProjectionState,
    CoverageSource,
)


class CellsUnusable(Exception):
    """The cells cannot serve this read; the raw reader can."""


@dataclass(frozen=True, slots=True)
class Cell:
    bucket: datetime
    source_digest: str
    source: object
    first_counted: datetime | None
    counted: int
    quarantined: int
    source_deleted: int
    superseded: int


def statement(data_type: str, lo: datetime, hi: datetime):
    state, dirty = CoverageProjectionState, CoverageDirty
    known = exists().where(
        state.data_type == data_type, or_(state.ready.is_(True), state.filled_from <= lo)
    )
    clean = ~exists().where(dirty.data_type == data_type, dirty.bucket >= lo, dirty.bucket < hi)
    gate = select(and_(known, clean).label("ok")).subquery("gate")
    cell = CoverageHour
    return (
        select(
            gate.c.ok,
            cell.bucket,
            cell.source_digest,
            CoverageSource.digest.is_not(None).label("has_source"),
            CoverageSource.source,
            cell.first_counted,
            cell.counted,
            cell.quarantined,
            cell.source_deleted,
            cell.superseded,
        )
        .select_from(gate)
        .outerjoin(
            cell,
            and_(gate.c.ok, cell.data_type == data_type, cell.bucket >= lo, cell.bucket < hi),
        )
        .outerjoin(CoverageSource, CoverageSource.digest == cell.source_digest)
    )


@database_operation
async def projected_cells(
    session: AsyncSession, data_type: str, lo: datetime, hi: datetime
) -> list[Cell]:
    """The cells of ``data_type`` whose hour lies in ``[lo, hi)`` (bounds on whole UTC hours)."""
    rows = (await session.execute(statement(data_type, lo, hi))).all()
    if not rows or not rows[0].ok:
        raise CellsUnusable
    found = []
    for row in rows:
        if row.bucket is None:
            continue
        if not row.has_source and row.counted:
            raise CellsUnusable
        found.append(
            Cell(
                row.bucket,
                row.source_digest,
                row.source,
                row.first_counted,
                row.counted,
                row.quarantined,
                row.source_deleted,
                row.superseded,
            )
        )
    return found
