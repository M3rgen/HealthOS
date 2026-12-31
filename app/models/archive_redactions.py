"""Append-only ledger of the archive rows whose stored bytes were replaced (migration 0064).

One row per ``garmin_api_responses`` token row of before 8 November 2026 whose body, the bearer
token, became the placeholder every later token row carries. Nothing in the application writes
here. The digest and size are those of the bytes received, as the changed row still states them.
"""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.guards import GuardSet


class ArchiveRedaction(Base):
    __tablename__ = "archive_redactions"
    __table_args__ = (UniqueConstraint("table_name", "row_id", name="uq_archive_redactions_row"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    redacted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    table_name: Mapped[str] = mapped_column(String(63), nullable=False)
    # The changed row's id. No foreign key: a package import leaves token exchanges out.
    row_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # The Alembic revision that made the change.
    revision: Mapped[str] = mapped_column(String(32), nullable=False)
    body_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    body_size: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False)


GUARDS = GuardSet()
GUARDS.append_only(ArchiveRedaction.__tablename__)
