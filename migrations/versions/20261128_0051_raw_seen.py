"""Keep sightings of unchanged raw records apart from the records (raw_health_data_seen).

A sync rewrote every returned raw row to move its last_seen_at, changed or not; each rewrite
moved the row to another page (updated_at is indexed, so no update stayed on its page) and
scattered the rows a reader needs over the whole heap. The writer now rewrites a row only when
it changes and notes a sighting here otherwise (app/models/raw_seen.py). Empty at first, no
backfill: no row means the raw row's own last_seen_at.

The history view (raw_health_data_history, migration 20261020_0011) shows a current row's last
sighting as the later of the two values; its columns stay the same.

Downgrade restores the previous view, copies every later sighting back onto its raw row and
drops the table, so the previous revision's readers see the same last sightings. That copy
rewrites every sighted raw row once; a restore from the backup is the cheaper way back.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261128_0051_raw_seen"
down_revision = "20261128_0050_step_projection"
branch_labels = None
depends_on = None

TABLE = "raw_health_data_seen"
HISTORY_VIEW = "raw_health_data_history"

# The view body of 20261020_0011 with one change: the current row's last_seen_at. Frozen
# copies; app/models/raw_versions.py VIEW_SQL is the live one.
_VERSIONS = """\
SELECT v.data_type, v.google_data_point_id, v.raw_id, v.version, (1 = 0) AS is_current,
       v.raw_json, v.payload_hash, v.source,
       coalesce(v.received_at, CASE WHEN v.version = 1 THEN r.first_seen_at END) AS valid_from,
       v.superseded_at AS valid_to, v.last_seen_at, v.source_start_time, v.source_end_time,
       NULL AS source_deleted_at, v.id AS history_id, v.response_id
FROM raw_health_data_versions v
JOIN raw_health_data r ON r.id = v.raw_id
UNION ALL
SELECT r.data_type, r.google_data_point_id, r.id,
       coalesce((SELECT max(h.version) FROM raw_health_data_versions h WHERE h.raw_id = r.id), 0)
       + 1,
       (1 = 1), r.raw_json, r.payload_hash, coalesce(r.payload_source, 'legacy'),
       coalesce(
           r.payload_received_at,
           (SELECT max(h.superseded_at) FROM raw_health_data_versions h WHERE h.raw_id = r.id),
           CASE WHEN NOT EXISTS (SELECT 1 FROM raw_health_data_versions h WHERE h.raw_id = r.id)
                THEN r.first_seen_at END),
       NULL, {last_seen}, r.source_start_time, r.source_end_time, r.source_deleted_at, NULL,
       r.response_id
FROM raw_health_data r"""
LAST_SEEN_SQL = (
    "coalesce((SELECT s.last_seen_at FROM raw_health_data_seen s "
    "WHERE s.raw_id = r.id AND s.last_seen_at > r.last_seen_at), r.last_seen_at)"
)
VIEW_BODY = _VERSIONS.format(last_seen=LAST_SEEN_SQL)
PREVIOUS_VIEW_BODY = _VERSIONS.format(last_seen="r.last_seen_at")


def _replace_view(body: str) -> None:
    if op.get_context().dialect.name == "postgresql":
        # Same columns, same types: replaced in place, never dropped.
        op.execute(f"CREATE OR REPLACE VIEW {HISTORY_VIEW} AS\n{body}")
        return
    # SQLite has no CREATE OR REPLACE VIEW; a view holds no rows.
    op.execute(f"DROP VIEW IF EXISTS {HISTORY_VIEW}")
    op.execute(f"CREATE VIEW {HISTORY_VIEW} AS\n{body}")


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        # The foreign key takes SHARE ROW EXCLUSIVE on raw_health_data and the view an
        # exclusive lock on itself: never queue behind an open sync page (or queue every
        # writer behind this), fail with nothing changed (as 0050).
        op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        TABLE,
        sa.Column("raw_id", sa.Uuid(), sa.ForeignKey("raw_health_data.id"), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("raw_id"),
        # Only last_seen_at changes and it is in no index: updates stay on their page (HOT).
        postgresql_with={"fillfactor": 70},
    )
    _replace_view(VIEW_BODY)


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    _replace_view(PREVIOUS_VIEW_BODY)
    op.execute(
        f"UPDATE raw_health_data SET last_seen_at = s.last_seen_at FROM {TABLE} s "
        "WHERE s.raw_id = raw_health_data.id AND s.last_seen_at > raw_health_data.last_seen_at"
    )
    op.drop_table(TABLE)
