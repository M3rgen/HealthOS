"""Append-only context journal after 20261203_0055_apple_packages.

Create two empty tables without foreign keys. No existing table is locked during
upgrade, so no lock timeout is needed. PostgreSQL installs ENABLE ALWAYS guards
for UPDATE, DELETE and TRUNCATE. SQLite also refuses conflicting inserts.

An online downgrade checks both tables before dropping either. It drops entries
first, then labels, only when both are empty.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261203_0056_context_journal"
down_revision = "20261203_0055_apple_packages"
branch_labels = None
depends_on = None

ENTRIES = "context_journal_entries"
LABELS = "context_journal_labels"
TABLES = (LABELS, ENTRIES)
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
_REFERENCE_BODY = (
    "\nBEGIN\n"
    + "".join(
        f"    IF {condition} THEN RAISE EXCEPTION '{message}' USING ERRCODE = '23514'; END IF;\n"
        for condition, message in REFERENCE_CHECKS
    )
    + "    RETURN NEW;\nEND;\n"
)

_PG_TRIGGERS = {}
for _table in TABLES:
    _PG_TRIGGERS[f"{_table}_append_only"] = (
        _table,
        f"BEFORE UPDATE OR DELETE ON {_table} FOR EACH ROW",
        "healthos_refuse_change",
    )
    _PG_TRIGGERS[f"{_table}_no_truncate"] = (
        _table,
        f"BEFORE TRUNCATE ON {_table} FOR EACH STATEMENT",
        "healthos_refuse_change",
    )
_PG_TRIGGERS[f"{ENTRIES}_check_references"] = (
    ENTRIES,
    f"BEFORE INSERT ON {ENTRIES} FOR EACH ROW",
    _REFERENCE_FUNCTION,
)

PROTECTIVE_TRIGGERS = tuple(
    (table, trigger, function) for trigger, (table, _, function) in _PG_TRIGGERS.items()
)
PG_TRIGGER_SQL = {
    trigger: (table, f"CREATE TRIGGER {trigger}\n{definition}\nEXECUTE FUNCTION {function}()")
    for trigger, (table, definition, function) in _PG_TRIGGERS.items()
}

_SQLITE_TRIGGERS = {}
for _table in TABLES:
    for _operation in ("UPDATE", "DELETE"):
        _name = f"{_table}_no_{_operation.lower()}"
        _SQLITE_TRIGGERS[_name] = (
            _table,
            f"""CREATE TRIGGER {_name}
BEFORE {_operation} ON {_table}
BEGIN
    SELECT RAISE(ABORT, '{_table} keeps every record: {_operation} refused');
END""",
        )
    _unique_key = "name_key" if _table == LABELS else "supersedes_id"
    _name = f"{_table}_no_replace"
    _SQLITE_TRIGGERS[_name] = (
        _table,
        f"""CREATE TRIGGER {_name} BEFORE INSERT ON {_table}
WHEN EXISTS (SELECT 1 FROM {_table} WHERE id = NEW.id)
  OR EXISTS (SELECT 1 FROM {_table} WHERE {_unique_key} = NEW.{_unique_key})
BEGIN SELECT RAISE(ABORT, '{_table} keeps every record: conflicting insert refused'); END""",
    )

_name = f"{ENTRIES}_check_references"
_SQLITE_TRIGGERS[_name] = (
    ENTRIES,
    f"CREATE TRIGGER {_name} BEFORE INSERT ON {ENTRIES}\nBEGIN\n"
    + "".join(
        f"    SELECT RAISE(ABORT, '{message}') WHERE "
        f"{condition.replace('FROM public.', 'FROM ')};\n"
        for condition, message in REFERENCE_CHECKS
    )
    + "END",
)

POSTGRESQL_DDL = (
    f"CREATE FUNCTION {_REFERENCE_FUNCTION}() RETURNS trigger\n"
    "SET search_path TO pg_catalog, pg_temp\n"
    f"LANGUAGE plpgsql AS $${_REFERENCE_BODY}$$",
    *(sql for _, sql in PG_TRIGGER_SQL.values()),
    *(
        f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER {trigger}"
        for table, trigger, _ in PROTECTIVE_TRIGGERS
    ),
)
SQLITE_DDL = tuple(sql for _, sql in _SQLITE_TRIGGERS.values())


def upgrade() -> None:
    dialect = op.get_context().dialect.name
    op.create_table(
        LABELS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("name", sa.String(40), nullable=False),
        sa.Column("name_key", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        *(
            sa.CheckConstraint(sql, name=op.f(f"ck_{LABELS}_{name}"))
            for name, sql in LABEL_CHECKS.items()
        ),
        sa.PrimaryKeyConstraint("id", name=f"pk_{LABELS}"),
    )
    op.create_table(
        ENTRIES,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("answer", sa.String(16), nullable=False),
        sa.Column("event_at", sa.DateTime(timezone=True)),
        sa.Column("window_start", sa.DateTime(timezone=True)),
        sa.Column("window_end", sa.DateTime(timezone=True)),
        sa.Column("score", sa.Numeric()),
        sa.Column("label_id", sa.Uuid()),
        sa.Column("event_precision", sa.String(16)),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("utc_offset_minutes", sa.SmallInteger(), nullable=False),
        sa.Column("supersedes_id", sa.Uuid()),
        sa.Column(
            "entered_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        *(
            sa.CheckConstraint(sql, name=op.f(f"ck_{ENTRIES}_{name}"))
            for name, sql in ENTRY_CHECKS.items()
        ),
        sa.PrimaryKeyConstraint("id", name=f"pk_{ENTRIES}"),
        sa.UniqueConstraint("supersedes_id", name=f"uq_{ENTRIES}_supersedes_id"),
    )
    op.create_index(f"ix_{ENTRIES}_event_at", ENTRIES, ["event_at"])
    op.create_index(f"ix_{ENTRIES}_window", ENTRIES, ["window_start", "window_end"])
    op.create_index(f"uq_{LABELS}_name_key", LABELS, ["name_key"], unique=True)
    for statement in POSTGRESQL_DDL if dialect == "postgresql" else SQLITE_DDL:
        op.execute(statement)


def downgrade() -> None:
    context = op.get_context()
    if context.as_sql:
        raise RuntimeError("Context journal tables must be checked before an online downgrade")
    bind = op.get_bind()
    if context.dialect.name == "postgresql":
        if bind.get_isolation_level() != "READ COMMITTED":
            raise RuntimeError("Context journal downgrade requires READ COMMITTED")
        op.execute(f"LOCK TABLE {LABELS}, {ENTRIES} IN ACCESS EXCLUSIVE MODE")
        op.execute("SET LOCAL row_security = off")
    # Keep SQLite's checks and both drops in the same transaction.
    with bind.begin_nested():
        occupied = [
            name
            for name in TABLES
            if bind.scalar(sa.text(f"SELECT 1 FROM {name} LIMIT 1")) is not None
        ]
        if occupied:
            raise RuntimeError(f"{occupied[0]} holds rows; downgrade refused")
        op.drop_table(ENTRIES)
        op.drop_table(LABELS)
        if context.dialect.name == "postgresql":
            op.execute(f"DROP FUNCTION {_REFERENCE_FUNCTION}()")
