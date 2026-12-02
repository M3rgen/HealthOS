"""Bind a receiver grant to the exact operator-approved request and activation epoch."""

import sqlalchemy as sa
from alembic import op

revision = "20261121_0044"
down_revision = "20261121_0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    dialect = op.get_context().dialect.name
    if dialect == "sqlite":
        # sqlite3 does not start a transaction for DDL. Bind the ADD and stamp write together.
        op.execute("UPDATE plugin_audit SET id = id WHERE 0")
    op.add_column(
        "plugin_audit",
        sa.Column("grant_sha256", sa.String(64), nullable=True),
        schema="public" if dialect == "postgresql" else None,
    )


def downgrade() -> None:
    context = op.get_context()
    if context.as_sql:
        raise RuntimeError("Plugin evidence requires an online downgrade check")
    bind = op.get_bind()
    postgresql = context.dialect.name == "postgresql"
    table = "public.plugin_audit" if postgresql else "plugin_audit"
    if postgresql:
        if bind.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
            raise RuntimeError("Plugin downgrade requires READ COMMITTED transactions")
        op.execute("LOCK TABLE public.plugin_audit IN ACCESS EXCLUSIVE MODE")
    else:
        # Start a write transaction before reading the evidence and changing the schema.
        op.execute("UPDATE plugin_audit SET id = id WHERE 0")
    if bind.exec_driver_sql(
        f"SELECT 1 FROM {table} WHERE grant_sha256 IS NOT NULL LIMIT 1"
    ).first():
        raise RuntimeError("plugin_audit.grant_sha256 holds evidence; downgrade refused")
    op.drop_column("plugin_audit", "grant_sha256", schema="public" if postgresql else None)
