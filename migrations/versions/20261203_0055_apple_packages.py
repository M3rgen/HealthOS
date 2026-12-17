"""Append-only Apple export file packages after 20261203_0054_sleep_main_choices.

Create two empty tables, one for package summaries and one for ZIP members.
The foreign key takes SHARE ROW EXCLUSIVE on apple_imports. PostgreSQL uses a
five-second local lock timeout for the upgrade and downgrade.

PostgreSQL installs ENABLE ALWAYS triggers that call 0011's healthos_refuse_change
function for UPDATE, DELETE and TRUNCATE. SQLite uses RAISE(ABORT) triggers for
UPDATE and DELETE. The frozen DDL matches the models' guards.

An online downgrade checks both tables before dropping either. It drops members
first, then packages, only when both are empty.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261203_0055_apple_packages"
down_revision = "20261203_0054_sleep_main_choices"
branch_labels = None
depends_on = None

PACKAGES = "apple_import_packages"
MEMBERS = "apple_import_package_members"
TABLES = (PACKAGES, MEMBERS)
BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")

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

POSTGRESQL_DDL = (
    *(sql for _, sql in PG_TRIGGER_SQL.values()),
    *(
        f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER {trigger}"
        for table, trigger, _ in PROTECTIVE_TRIGGERS
    ),
)
SQLITE_DDL = tuple(sql for _, sql in _SQLITE_TRIGGERS.values())


def upgrade() -> None:
    dialect = op.get_context().dialect.name
    if dialect == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        PACKAGES,
        sa.Column("id", BIGINT, autoincrement=True, nullable=False),
        sa.Column("import_id", BIGINT, nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("byte_size", sa.BigInteger(), nullable=False),
        sa.Column("format", sa.String(8), nullable=False),
        sa.Column("member_list", sa.String(16), nullable=False),
        sa.Column("member_count", sa.BigInteger(), nullable=True),
        sa.Column("members_listed", sa.Integer(), nullable=False),
        sa.Column("skipped_members", sa.JSON(), nullable=False),
        sa.Column("skipped_elements", sa.JSON(), nullable=False),
        sa.Column(
            "recorded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("format IN ('zip','xml')", name=op.f("ck_apple_import_packages_format")),
        sa.CheckConstraint(
            "member_list IN ('complete','capped','too_large','unreadable','none')",
            name=op.f("ck_apple_import_packages_member_list"),
        ),
        sa.ForeignKeyConstraint(
            ["import_id"],
            ["apple_imports.id"],
            name="fk_apple_import_packages_import_id_apple_imports",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_apple_import_packages"),
        sa.UniqueConstraint("import_id", name="uq_apple_import_packages_import_id"),
    )
    op.create_index("ix_apple_import_packages_sha256", PACKAGES, ["sha256", "import_id"])
    op.create_table(
        MEMBERS,
        sa.Column("id", BIGINT, autoincrement=True, nullable=False),
        sa.Column("package_id", BIGINT, nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(1024), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("compressed_size", sa.BigInteger(), nullable=False),
        sa.Column("uncompressed_size", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('main','route','ecg','other')",
            name=op.f("ck_apple_import_package_members_kind"),
        ),
        sa.ForeignKeyConstraint(
            ["package_id"],
            ["apple_import_packages.id"],
            name=op.f("fk_apple_import_package_members_package_id_apple_import_packages"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_apple_import_package_members"),
        sa.UniqueConstraint(
            "package_id", "position", name="uq_apple_import_package_members_package_id"
        ),
    )
    for statement in POSTGRESQL_DDL if dialect == "postgresql" else SQLITE_DDL:
        op.execute(statement)


def downgrade() -> None:
    context = op.get_context()
    if context.as_sql:
        raise RuntimeError("Apple package tables must be checked before an online downgrade")
    bind = op.get_bind()
    if context.dialect.name == "postgresql":
        if bind.get_isolation_level() != "READ COMMITTED":
            raise RuntimeError("Apple package downgrade requires READ COMMITTED")
        op.execute("SET LOCAL lock_timeout = '5s'")
        op.execute(f"LOCK TABLE {PACKAGES}, {MEMBERS} IN ACCESS EXCLUSIVE MODE")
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
        op.drop_table(MEMBERS)
        op.drop_table(PACKAGES)
