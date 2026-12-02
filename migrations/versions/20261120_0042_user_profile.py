"""Add the single-row `user_profile` table: the person's own profile answers (sex for now).

`sex` is `male`, `female` or NULL; a check keeps any other value out. No row means nothing was
ever answered, a row with NULL means the answer was cleared on purpose, which is why the
deployment seed (HEALTHOS_PROFILE_SEX) writes only while there is no row. Plain types and
checks, so the same statements run on PostgreSQL and SQLite. Creating a table is
non-destructive; no existing row is read or changed.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261120_0042"
down_revision = "20261116_0041"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_profile",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("sex", sa.String(length=6), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("id = 1", name=op.f("ck_user_profile_singleton")),
        sa.CheckConstraint("sex IN ('male', 'female')", name=op.f("ck_user_profile_sex")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_user_profile")),
    )


def downgrade() -> None:
    op.drop_table("user_profile")
