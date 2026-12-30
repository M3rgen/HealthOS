"""Index provider-specific weight ranges for the dashboard body series.

Building the index makes the writers of ``weight`` wait, dropping it the readers too. Behind a
transaction that stays open the migration itself would wait, with every later writer queued
behind it, so on PostgreSQL it waits at most two seconds for the lock, as 0064 and 0065 do. It
then fails with nothing changed, and the next ``alembic upgrade head`` runs it again.
"""

from alembic import op

revision = "20261227_0066_weight_provider"
down_revision = "20261227_0065_token_rewrite"
branch_labels = None
depends_on = None


def _limit_lock_wait() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '2s'")


def upgrade() -> None:
    _limit_lock_wait()
    op.create_index("ix_weight_provider_timestamp", "weight", ["provider", "timestamp"])


def downgrade() -> None:
    _limit_lock_wait()
    op.drop_index("ix_weight_provider_timestamp", table_name="weight")
