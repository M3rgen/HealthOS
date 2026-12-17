"""Store operator approval for one installed plugin read source."""

import sqlalchemy as sa
from alembic import op

revision = "20261203_0057_plugin_read_src"
down_revision = "20261203_0056_context_journal"
branch_labels = None
depends_on = None

GRANTS = "plugin_read_source_grants"
AUDIT = "plugin_audit"


def upgrade() -> None:
    postgres = op.get_context().dialect.name == "postgresql"
    if postgres:
        op.execute("SET LOCAL lock_timeout = '5s'")
    else:
        op.execute("UPDATE plugin_audit SET id = id WHERE 0")
    op.create_table(
        GRANTS,
        sa.Column("plugin_id", sa.String(33), primary_key=True),
        sa.Column("endpoint", sa.String(2048), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("approved_release_sha256", sa.CHAR(64)),
        sa.Column("approved_descriptor_sha256", sa.CHAR(64)),
        sa.Column("approved_addresses", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["plugin_id"], [("public." if postgres else "") + "installed_plugins.id"]
        ),
        sa.CheckConstraint("generation >= 0", name=op.f(f"ck_{GRANTS}_generation")),
        sa.CheckConstraint(
            "(approved_release_sha256 IS NULL) = (approved_descriptor_sha256 IS NULL)",
            name=op.f(f"ck_{GRANTS}_approval_pair"),
        ),
        schema="public" if postgres else None,
    )
    op.add_column(
        AUDIT, sa.Column("read_source_host", sa.String(253)), schema="public" if postgres else None
    )


def downgrade() -> None:
    context = op.get_context()
    if context.as_sql:
        raise RuntimeError("Read source evidence requires an online downgrade check")
    bind = op.get_bind()
    postgres = context.dialect.name == "postgresql"
    prefix = "public." if postgres else ""
    if postgres:
        if bind.get_isolation_level() != "READ COMMITTED":
            raise RuntimeError("Read source downgrade requires READ COMMITTED")
        op.execute("SET LOCAL lock_timeout = '5s'")
        op.execute("SET LOCAL row_security = off")
        op.execute(f"LOCK TABLE public.{GRANTS}, public.{AUDIT} IN ACCESS EXCLUSIVE MODE")
    else:
        op.execute("UPDATE plugin_audit SET id = id WHERE 0")
    grants = bind.scalar(sa.text(f"SELECT count(*) FROM {prefix}{GRANTS}"))
    events = bind.scalar(
        sa.text(f"SELECT count(*) FROM {prefix}{AUDIT} WHERE read_source_host IS NOT NULL")
    )
    if grants or events:
        raise RuntimeError("Read source configuration or evidence exists; downgrade refused")
    op.drop_column(AUDIT, "read_source_host", schema="public" if postgres else None)
    op.drop_table(GRANTS, schema="public" if postgres else None)
