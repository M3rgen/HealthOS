"""Append-only main sleep choices (migration 20261203_0054_sleep_main_choices).

A choice identifies a session by its provider, source, method and UTC bounds. Sessions are
re-read from the archive, so this table has no foreign key. Writers serialize on one
transaction lock. The latest event for a wake date and selected source decides. If a
``main`` event's session is no longer listed, the written rule applies.

The table refuses ``UPDATE`` and ``DELETE``, as well as ``TRUNCATE`` on PostgreSQL.
The migration carries the frozen trigger SQL and ``healthos verify`` checks the guards.
"""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, PrimaryKeyConstraint, String
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.db.base import Base
from app.db.guards import GuardSet

CHOICE_TABLE = "sleep_main_choice_events"
CHOICE_TABLES = (CHOICE_TABLE,)
MAIN = "main"
AUTO = "auto"
ACTIONS = (MAIN, AUTO)
PROVIDER_LENGTH = 40
SOURCE_LENGTH = 128
METHOD_LENGTH = 64


class SleepMainChoiceEvent(Base):
    __tablename__ = CHOICE_TABLE
    __table_args__ = (
        PrimaryKeyConstraint("id"),
        CheckConstraint("action IN ('main', 'auto')", name="action"),
        Index("ix_sleep_main_choice_events_end", "end_time", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger(), primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(PROVIDER_LENGTH), nullable=False)
    source: Mapped[str] = mapped_column(String(SOURCE_LENGTH), nullable=False)
    method: Mapped[str] = mapped_column(String(METHOD_LENGTH), nullable=False)
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


GUARDS = GuardSet()
for _table in CHOICE_TABLES:
    GUARDS.append_only(_table)

FUNCTION_BODIES = GUARDS.functions
POSTGRESQL_DDL = GUARDS.postgresql_ddl
