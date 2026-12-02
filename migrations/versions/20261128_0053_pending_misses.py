"""Note a record's first complete miss before marking it deleted (raw_health_data_pending_misses).

Google's list answers leave out records it still holds, also in complete fetches: a window of
minute records can come back without some of them, and every such complete fetch marked them
deleted until a later one returned them. A record is now marked only when two
complete fetches begun at least a day apart both missed it, with nothing returning it between
(app/services/archive/pending_misses.py). The first miss is noted here: the raw row, its data
type and the start of the fetch. Only the deletion marker writes the table; no raw row changes.

Empty at first, no backfill: the first complete miss after the upgrade notes a record, the
second one a day later marks it. Downgrade drops the table (disposable: the previous revision
marks on the first miss and reads nothing here).
"""

import sqlalchemy as sa
from alembic import op

revision = "20261128_0053_pending_misses"
down_revision = "20261128_0052_coverage_cells"
branch_labels = None
depends_on = None

TABLE = "raw_health_data_pending_misses"
INDEX = "ix_raw_health_data_pending_misses_noted"


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        # The foreign key takes SHARE ROW EXCLUSIVE on raw_health_data: never queue behind an
        # open sync page (or queue every writer behind this), fail with nothing changed (0051).
        op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        TABLE,
        sa.Column("raw_id", sa.Uuid(), sa.ForeignKey("raw_health_data.id"), nullable=False),
        sa.Column("data_type", sa.String(length=128), nullable=False),
        sa.Column("first_missed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("raw_id"),
    )
    op.create_index(INDEX, TABLE, ["data_type", "first_missed_at"])


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index(INDEX, table_name=TABLE)
    op.drop_table(TABLE)
