"""Create the Apple archive or adopt an intact historical archive in place."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.schema import CreateIndex, CreateTable

from migrations.apple_core_catalog import lock_tables, validate_existing_archive
from migrations.apple_core_postgresql import validate_guard_function
from migrations.apple_core_schema import NAMES, POSTGRESQL_DDL, SQLITE_TRIGGERS, TABLES

revision = "20261125_0048_apple_core"
down_revision = "20261122_0047"
branch_labels = None
depends_on = None


def upgrade() -> None:
    context = op.get_context()
    pg = context.dialect.name == "postgresql"
    if not context.as_sql:
        bind = op.get_bind()
        if validate_existing_archive(bind):
            return
        if pg:
            validate_guard_function(bind)
    for table in TABLES:
        op.execute(CreateTable(table))
        for index in sorted(table.indexes, key=lambda index: index.name):
            op.execute(CreateIndex(index))
    for statement in POSTGRESQL_DDL if pg else SQLITE_TRIGGERS.values():
        op.execute(statement)


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("Apple archive tables must be checked before an online downgrade")
    bind = op.get_bind()
    lock_tables(bind, dropping=True)
    for name in NAMES:
        if bind.scalar(sa.text(f"SELECT 1 FROM {name} LIMIT 1")) is not None:
            raise RuntimeError(f"{name} holds rows; downgrade refused")
    for name in reversed(NAMES):
        op.drop_table(name)
