"""Add the durable plugin metric history."""

from alembic import op
from sqlalchemy.schema import CreateIndex, CreateTable

from migrations.metric_history_schema import (
    POSTGRESQL_DDL,
    SQLITE_TRIGGERS,
    TABLE,
    metric_history_table,
)

revision = "20261126_0049_metric_history"
down_revision = "20261125_0048_apple_core"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pg = op.get_context().dialect.name == "postgresql"
    table = metric_history_table(pg)
    op.execute(CreateTable(table))
    for index in table.indexes:
        op.execute(CreateIndex(index))
    for statement in POSTGRESQL_DDL if pg else (sql for _, sql in SQLITE_TRIGGERS.values()):
        op.execute(statement)


def downgrade() -> None:
    context = op.get_context()
    if context.as_sql:
        raise RuntimeError("Metric history requires an online downgrade")
    pg = context.dialect.name == "postgresql"
    bind = op.get_bind()
    if pg:
        if bind.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
            raise RuntimeError("Metric history downgrade requires READ COMMITTED")
        bind.exec_driver_sql("SET LOCAL row_security = off")
    elif not bind.connection.driver_connection.in_transaction:
        bind.exec_driver_sql("BEGIN IMMEDIATE")
    # The core drop guard checks for rows under PostgreSQL ACCESS EXCLUSIVE, or
    # inside the SQLite writer transaction started above, before issuing any DDL.
    op.drop_table(TABLE, schema="public" if pg else None)
