"""Frozen provenance schema for revision 0045."""

import sqlalchemy as sa
from alembic import op

TABLE = "plugin_projection_outputs"


def create_table() -> None:
    schema = "public" if op.get_context().dialect.name == "postgresql" else None
    owner = "public.installed_plugins.id" if schema else "installed_plugins.id"
    op.create_table(
        TABLE,
        sa.Column("kind", sa.String(32), primary_key=True),
        sa.Column("normalized_key", sa.String(512), primary_key=True),
        sa.Column("row_id", sa.Uuid(), nullable=False),
        sa.Column("plugin_id", sa.String(33), sa.ForeignKey(owner), nullable=False),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("source_code", sa.String(128), nullable=False),
        sa.Column("output_key", sa.String(512), nullable=False),
        sa.Column("channel", sa.String(64), nullable=False),
        sa.Column("raw_kind", sa.String(64), nullable=False),
        sa.Column("source_key", sa.String(512), nullable=False),
        sa.Column("record_id", sa.String(512), nullable=False),
        sa.Column("source_record_id", sa.String(512), nullable=False),
        sa.Column("extra_fields", sa.JSON(), nullable=False),
        schema=schema,
    )


def drop_empty_table() -> None:
    postgres = op.get_context().dialect.name == "postgresql"
    name = f"public.{TABLE}" if postgres else TABLE
    if postgres:
        op.execute(f"LOCK TABLE {name} IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().exec_driver_sql(f"SELECT 1 FROM {name} LIMIT 1").first():
        raise RuntimeError(f"{TABLE} holds projection provenance; downgrade refused")
    op.drop_table(TABLE, schema="public" if postgres else None)
