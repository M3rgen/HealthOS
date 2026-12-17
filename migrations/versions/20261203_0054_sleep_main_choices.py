"""Main sleep choices as append-only events after 20261128_0053_pending_misses.

Create an empty table with an index on ending time and id. Session identity is
provider, source, method and UTC bounds, with no foreign key. The upgrade locks no
existing table and needs no lock timeout.

PostgreSQL installs ENABLE ALWAYS triggers that call 0011's healthos_refuse_change
function for UPDATE, DELETE and TRUNCATE. SQLite uses RAISE(ABORT) triggers for
UPDATE and DELETE. The frozen DDL matches the model's guards.

Downgrade drops the table. The global downgrade guard refuses while it holds
rows. Restore a backup to return to a revision before choices were stored.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261203_0054_sleep_main_choices"
down_revision = "20261128_0053_pending_misses"
branch_labels = None
depends_on = None

CHOICE_TABLE = "sleep_main_choice_events"
CHOICE_TABLES = (CHOICE_TABLE,)
BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")

_PG_TRIGGERS = {}
for _table in CHOICE_TABLES:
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

PROTECTIVE_TRIGGERS = tuple(
    (table, trigger, function) for trigger, (table, _, function) in _PG_TRIGGERS.items()
)
PG_TRIGGER_SQL = {
    trigger: (table, f"CREATE TRIGGER {trigger}\n{definition}\nEXECUTE FUNCTION {function}()")
    for trigger, (table, definition, function) in _PG_TRIGGERS.items()
}

_SQLITE_TRIGGERS = {}
for _table in CHOICE_TABLES:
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

POSTGRESQL_DDL = (
    *(sql for _, sql in PG_TRIGGER_SQL.values()),
    *(
        f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER {trigger}"
        for table, trigger, _ in PROTECTIVE_TRIGGERS
    ),
)
SQLITE_DDL = tuple(sql for _, sql in _SQLITE_TRIGGERS.values())


def upgrade() -> None:
    op.create_table(
        CHOICE_TABLE,
        sa.Column("id", BIGINT, autoincrement=True, nullable=False),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("source", sa.String(128), nullable=False),
        sa.Column("method", sa.String(64), nullable=False),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "action IN ('main', 'auto')", name=op.f("ck_sleep_main_choice_events_action")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_sleep_main_choice_events"),
    )
    op.create_index("ix_sleep_main_choice_events_end", CHOICE_TABLE, ["end_time", "id"])
    dialect = op.get_context().dialect.name
    for statement in POSTGRESQL_DDL if dialect == "postgresql" else SQLITE_DDL:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table(CHOICE_TABLE)
