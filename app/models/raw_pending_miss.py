"""Raw records one complete fetch missed, not marked deleted yet (migration 0053).

A row here names a raw record a complete fetch of its window did not return, and when that
fetch began. The record is marked deleted at the source only when a second complete fetch, begun
at least a day later, misses it too (app/services/archive/pending_misses.py). Only the deletion
marker writes this table; the archive writer never does, so storing a page costs what it cost
before. The table holds no record content and nothing Google sent; its downgrade drops it.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TABLE = "raw_health_data_pending_misses"


class RawHealthDataPendingMiss(Base):
    __tablename__ = TABLE
    # Expired notes are removed per data type by the start of the fetch that noted them.
    __table_args__ = (
        Index("ix_raw_health_data_pending_misses_noted", "data_type", "first_missed_at"),
    )

    raw_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("raw_health_data.id"), primary_key=True)
    data_type: Mapped[str] = mapped_column(String(128), nullable=False)
    # The start of the complete fetch that missed the record first.
    first_missed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
