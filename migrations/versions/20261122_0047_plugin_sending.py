"""Persist explicitly enabled send destinations and receipt-bound external effects."""

import sqlalchemy as sa
from alembic import op

revision = "20261122_0047"
down_revision = "20261122_0046"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pg = op.get_context().dialect.name == "postgresql"
    schema = "public" if pg else None
    owner = "public.installed_plugins.id" if pg else "installed_plugins.id"
    if not pg:
        op.execute("UPDATE alembic_version SET version_num = version_num WHERE 0")
    op.create_table(
        "plugin_send_grants",
        sa.Column("plugin_id", sa.String(33), sa.ForeignKey(owner), primary_key=True),
        sa.Column("sender", sa.String(64), primary_key=True),
        sa.Column("epoch", sa.String(36), nullable=False),
        sa.Column("authority_sha256", sa.String(64), nullable=False),
        sa.Column("triggers", sa.JSON(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        schema=schema,
    )
    op.create_table(
        "plugin_send_deliveries",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("plugin_id", sa.String(33), sa.ForeignKey(owner), nullable=False),
        sa.Column("sender", sa.String(64), nullable=False),
        sa.Column("dedupe_sha256", sa.String(64), nullable=False),
        sa.Column("selection_sha256", sa.String(64), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("grant_epoch", sa.String(36), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error_code", sa.String(64)),
        sa.Column("destination", sa.String(253), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("request_bytes", sa.BigInteger(), nullable=False),
        sa.Column("lease_owner", sa.String(36), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("plugin_id", "sender", "dedupe_sha256"),
        sa.CheckConstraint("attempts > 0 AND request_bytes >= 0", name="counts"),
        sa.CheckConstraint(
            "status IN ('issuing','delivered','ambiguous','refused')", name="status"
        ),
        schema=schema,
    )


def downgrade() -> None:
    pg = op.get_context().dialect.name == "postgresql"
    schema = "public" if pg else None
    if pg:
        op.execute(
            "LOCK TABLE public.plugin_send_deliveries, public.plugin_send_grants "
            "IN ACCESS EXCLUSIVE MODE"
        )
    else:
        op.execute("UPDATE alembic_version SET version_num = version_num WHERE 0")
    # The shared migration guard refuses to drop either table with retained evidence.
    op.drop_table("plugin_send_deliveries", schema=schema)
    op.drop_table("plugin_send_grants", schema=schema)
