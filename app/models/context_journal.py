"""Append-only owner statements and medication labels (migration 20261203_0056_context_journal).

Typed columns and checks encode values, windowed absence or uncertainty, and withdrawals.
No row means nothing was entered. A medication value may reference a label by UUID.
Insert guards check both references. A client UUID makes retries idempotent.
A unique predecessor allows one successor, so concurrent corrections need no advisory lock.

The tables refuse UPDATE and DELETE, as well as TRUNCATE on PostgreSQL. The migration
carries the frozen trigger SQL and healthos verify checks the guards.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Index,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.guards import GuardSet

ENTRIES = "context_journal_entries"
LABELS = "context_journal_labels"
TABLES = (LABELS, ENTRIES)
MOMENT_KINDS = ("caffeine", "meal", "alcohol", "medication")
SCORE_KINDS = ("restedness",)
SPAN_KINDS = ("feeling_ill",)
KINDS = MOMENT_KINDS + SCORE_KINDS + SPAN_KINDS
LABEL_KINDS = ("medication",)
VALUE, ABSENT, UNKNOWN, WITHDRAWN = "value", "absent", "unknown", "withdrawn"
ANSWERS = (VALUE, ABSENT, UNKNOWN, WITHDRAWN)
PRECISIONS = ("exact", "approximate")
SCORE_MIN, SCORE_MAX = 1, 5
LABEL_LENGTH = 40
TIMEZONE_LENGTH = 64
ENTRY_CHECKS: dict[str, str] = {
    "kind": "kind IN ('caffeine','meal','alcohol','medication','restedness','feeling_ill')",
    "answer": "answer IN ('value','absent','unknown','withdrawn')",
    "score_range": "score IS NULL OR score IN (1, 2, 3, 4, 5)",
    "precision": "event_precision IS NULL OR event_precision IN ('exact','approximate')",
    "offset_range": (
        "utc_offset_minutes BETWEEN -1439 AND 1439 "
        "AND utc_offset_minutes = CAST(utc_offset_minutes AS SMALLINT)"
    ),
    "window_order": (
        "window_end IS NULL OR (window_start IS NOT NULL AND window_end > window_start)"
    ),
    "not_self": "supersedes_id IS NULL OR supersedes_id <> id",
    "value_shape": (
        "answer <> 'value' OR (event_precision IS NOT NULL AND ("
        "(kind IN ('caffeine','meal','alcohol','medication') AND event_at IS NOT NULL "
        "AND score IS NULL AND window_start IS NULL) OR "
        "(kind = 'restedness' AND event_at IS NOT NULL AND score IS NOT NULL "
        "AND window_start IS NULL) OR "
        "(kind = 'feeling_ill' AND event_at IS NULL AND score IS NULL "
        "AND window_start IS NOT NULL)))"
    ),
    "statement_shape": (
        "answer NOT IN ('absent','unknown') OR (kind <> 'restedness' AND event_at IS NULL "
        "AND score IS NULL AND label_id IS NULL AND event_precision IS NULL "
        "AND window_start IS NOT NULL AND window_end IS NOT NULL)"
    ),
    "withdrawn_shape": (
        "answer <> 'withdrawn' OR (supersedes_id IS NOT NULL AND event_at IS NULL "
        "AND score IS NULL AND label_id IS NULL AND event_precision IS NULL "
        "AND window_start IS NULL AND window_end IS NULL)"
    ),
    "label_kind": "label_id IS NULL OR (kind = 'medication' AND answer = 'value')",
}
LABEL_CHECKS = {
    "kind": "kind IN ('medication')",
    "name_length": "length(name) BETWEEN 1 AND 40",
}


class ContextJournalLabel(Base):
    __tablename__ = LABELS
    __table_args__ = (
        *(CheckConstraint(sql, name=name) for name, sql in LABEL_CHECKS.items()),
        Index(f"uq_{LABELS}_name_key", "name_key", unique=True),
    )

    id: Mapped[UUID] = mapped_column(Uuid(), primary_key=True, default=uuid4)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(LABEL_LENGTH), nullable=False)
    name_key: Mapped[bytes] = mapped_column(LargeBinary(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContextJournalEntry(Base):
    __tablename__ = ENTRIES
    __table_args__ = (
        *(CheckConstraint(sql, name=name) for name, sql in ENTRY_CHECKS.items()),
        UniqueConstraint("supersedes_id"),
        Index("ix_context_journal_entries_event_at", "event_at"),
        Index("ix_context_journal_entries_window", "window_start", "window_end"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    answer: Mapped[str] = mapped_column(String(16), nullable=False)
    event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    window_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    window_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Keep fractions visible to the CHECK instead of rounding them during assignment.
    score: Mapped[float | None] = mapped_column(Numeric(asdecimal=False))
    label_id: Mapped[UUID | None] = mapped_column(Uuid())
    event_precision: Mapped[str | None] = mapped_column(String(16))
    timezone: Mapped[str] = mapped_column(String(TIMEZONE_LENGTH), nullable=False)
    utc_offset_minutes: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    supersedes_id: Mapped[UUID | None] = mapped_column(Uuid())
    entered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


GUARDS = GuardSet()
GUARDS.function_separator = "\nSET search_path TO pg_catalog, pg_temp\n"
REFERENCE_CHECKS = (
    (
        "NEW.supersedes_id <> NEW.id AND NOT EXISTS "
        f"(SELECT 1 FROM public.{ENTRIES} WHERE id = NEW.supersedes_id AND kind = NEW.kind)",
        "context journal predecessor must already exist and have the same kind",
    ),
    (
        "NEW.label_id IS NOT NULL AND NEW.kind = 'medication' AND NEW.answer = 'value' "
        f"AND NOT EXISTS (SELECT 1 FROM public.{LABELS} WHERE id = NEW.label_id)",
        "context journal label must already exist",
    ),
)
_REFERENCE_FUNCTION = "healthos_check_context_journal_references"
GUARDS.functions[_REFERENCE_FUNCTION] = (
    "\nBEGIN\n"
    + "".join(
        f"    IF {condition} THEN RAISE EXCEPTION '{message}' USING ERRCODE = '23514'; END IF;\n"
        for condition, message in REFERENCE_CHECKS
    )
    + "    RETURN NEW;\nEND;\n"
)
for _table in TABLES:
    GUARDS.append_only(_table)
GUARDS.postgresql(
    f"{ENTRIES}_check_references",
    ENTRIES,
    f"BEFORE INSERT ON {ENTRIES} FOR EACH ROW",
    _REFERENCE_FUNCTION,
)

FUNCTION_BODIES = GUARDS.functions
POSTGRESQL_DDL = GUARDS.postgresql_ddl
