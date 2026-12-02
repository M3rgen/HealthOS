"""Reserve durable event/job intake and aggregate disabled subscribers."""

import sqlalchemy as sa
from alembic import op

revision = "20261122_0046"
down_revision = "20261121_0045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pg = op.get_context().dialect.name == "postgresql"
    schema = "public" if pg else None
    owner = "public.installed_plugins.id" if pg else "installed_plugins.id"
    if not pg:
        # Start the writer transaction before DDL for SQLite's legacy transaction driver.
        op.execute("UPDATE alembic_version SET version_num = version_num WHERE 0")
    op.create_table(
        "plugin_event_cursors",
        sa.Column("plugin_id", sa.String(33), sa.ForeignKey(owner), primary_key=True),
        sa.Column("subscriber", sa.String(64), primary_key=True),
        sa.Column("version", sa.String(127), nullable=False),
        sa.Column("skipped", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("last_skipped_id", sa.String(36)),
        sa.CheckConstraint("skipped >= 0", name="skipped"),
        schema=schema,
    )
    op.create_table(
        "plugin_job_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("plugin_id", sa.String(33), sa.ForeignKey(owner), nullable=False),
        sa.Column("local_id", sa.String(64), nullable=False),
        sa.Column("version", sa.String(127), nullable=False),
        sa.Column("dedupe_sha256", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("lease_owner", sa.String(36)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("plugin_id", "local_id", "dedupe_sha256"),
        schema=schema,
    )
    op.create_table(
        "plugin_runtime_capacity",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("used_rows", sa.BigInteger, nullable=False),
        sa.Column("used_bytes", sa.BigInteger, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.CheckConstraint("id = 1", name="singleton"),
        sa.CheckConstraint("used_rows >= 0 AND used_bytes >= 0", name="reservation"),
        schema=schema,
    )
    op.create_index(
        "ix_plugin_event_delivery_queue",
        "plugin_event_deliveries",
        ["plugin_id", "subscriber", "status", "lease_expires_at"],
        schema=schema,
    )
    op.create_index(
        "ix_plugin_job_run_queue",
        "plugin_job_runs",
        ["plugin_id", "local_id", "status", "lease_expires_at"],
        schema=schema,
    )
    prefix = "public." if pg else ""
    op.execute(
        f"INSERT INTO {prefix}plugin_runtime_capacity(id, used_rows, used_bytes, status) "
        "SELECT 1, n, n * 4096, 'ready' FROM (SELECT "
        f"(SELECT COUNT(*) FROM {prefix}plugin_event_outbox) + "
        f"(SELECT COUNT(*) FROM {prefix}plugin_event_deliveries) AS n) AS existing WHERE n > 0"
    )


def downgrade() -> None:
    pg = op.get_context().dialect.name == "postgresql"
    prefix = "public." if pg else ""
    tables = ("plugin_job_runs", "plugin_event_cursors", "plugin_runtime_capacity")
    if pg:
        op.execute(
            "LOCK TABLE " + ", ".join(prefix + t for t in tables) + " IN ACCESS EXCLUSIVE MODE"
        )
    else:
        op.execute("UPDATE alembic_version SET version_num = version_num WHERE 0")
    # The old outbox and delivery evidence survives downgrade and rebuilds its own
    # exact reservation on upgrade. Preserve any independent capacity diagnostic.
    op.execute(
        f"DELETE FROM {prefix}plugin_runtime_capacity WHERE id = 1 AND status = 'ready' "
        "AND used_bytes = 4096 * used_rows AND used_rows = "
        f"((SELECT COUNT(*) FROM {prefix}plugin_event_outbox) + "
        f"(SELECT COUNT(*) FROM {prefix}plugin_event_deliveries))"
    )
    # The common downgrade guard refuses every populated work table, online and offline.
    op.drop_index(
        "ix_plugin_event_delivery_queue",
        table_name="plugin_event_deliveries",
        schema="public" if pg else None,
    )
    for table in tables:
        op.drop_table(table, schema="public" if pg else None)
