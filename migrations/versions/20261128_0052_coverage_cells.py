"""Add disposable coverage hour cells; the raw archive is unchanged.

The coverage report's per-type counts (eligibility classes and counted sources) by UTC hour of
the raw start. Row triggers append the (type, hour) a change can affect to coverage_dirty, once
per transaction and hour, keyed by the writing transaction: no shared row is locked or updated,
so writers never wait on each other or on the builder. An UPDATE that changes none of the read
columns (last_seen_at, updated_at of an unchanged refetch) appends nothing. The cells are
filled by the derived-refresh job.

It follows the raw sightings (0051): an unchanged re-fetched record is no longer rewritten,
its sighting goes to raw_health_data_seen, which no cell reads.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261128_0052_coverage_cells"
down_revision = "20261128_0051_raw_seen"
branch_labels = None
depends_on = None


DIRTY_TABLE = "coverage_dirty"
STATE_TABLE = "coverage_projection_state"
RESET_FUNCTION = "healthos_coverage_reset"
SUPERSESSION_TABLE = "raw_health_data_supersessions"
DEVICE_TABLE = "raw_source_devices"
UNPROJECTED_SQL = (
    "'body-fat', 'daily-heart-rate-variability', 'daily-oxygen-saturation', "
    "'daily-resting-heart-rate', 'heart-rate', 'height', 'respiratory-rate-sleep-summary', "
    "'sleep', 'steps', 'weight'"
)
FIRST_SQL = "'0001-01-01 00:00:00+00'::timestamptz"
PAST_LAST_SQL = "'10000-01-01 00:00:00+00'::timestamptz"
RAW_COLUMNS = (
    "data_type",
    "google_data_point_id",
    "source_start_time",
    "source_deleted_at",
    "is_quarantined",
)
NORMALIZED = {
    "active_zone_minutes": ("active-zone-minutes",),
    "distance": ("distance",),
    "energy_expenditure": ("active-energy-burned", "total-calories"),
    "exercise_sessions": ("exercise",),
    "heart_rate_variability": ("heart-rate-variability",),
    "oxygen_saturation": ("oxygen-saturation",),
    "respiratory_rate": ("daily-respiratory-rate",),
    "scalar_metrics": (),
    "temperature": ("core-body-temperature", "daily-sleep-temperature-derivations"),
    "vo2_max": ("vo2-max", "daily-vo2-max", "run-vo2-max"),
}
OPERATIONS = ("INSERT", "UPDATE", "DELETE")


def _refs(operation: str) -> tuple[str, ...]:
    return {"INSERT": ("NEW",), "UPDATE": ("OLD", "NEW"), "DELETE": ("OLD",)}[operation]


def _projected(ref: str) -> str:
    return f"{ref}.data_type NOT IN ({UNPROJECTED_SQL})"


def _rows(table: str, ref: str, operation: str) -> str:
    raw = "SELECT r.data_type AS t, r.source_start_time AS s FROM raw_health_data r"
    if table == "raw_health_data" and operation == "INSERT":
        # A new row holds no other row yet: links to it come later, with their own trigger.
        return f"SELECT {ref}.data_type AS t, {ref}.source_start_time AS s"
    if table == "raw_health_data":
        return (
            f"SELECT {ref}.data_type AS t, {ref}.source_start_time AS s"
            f" UNION ALL {raw} JOIN {SUPERSESSION_TABLE} l ON r.id = l.old_raw_id"
            f" WHERE l.new_raw_id = {ref}.id"
        )
    if table == SUPERSESSION_TABLE:
        return f"{raw} WHERE r.id = {ref}.old_raw_id"
    if table == DEVICE_TABLE:
        return (
            f"{raw} JOIN {SUPERSESSION_TABLE} l ON r.id = l.old_raw_id"
            f" WHERE l.data_type = {ref}.data_type"
            f" AND (l.old_fingerprint = {ref}.fingerprint OR l.new_fingerprint = {ref}.fingerprint)"
        )
    names = ", ".join(f"'{name}'" for name in NORMALIZED[table])
    kind = f"r.data_type IN ({names})" if names else f"r.data_type = {ref}.data_type"
    return f"{raw} WHERE {kind} AND r.google_data_point_id = {ref}.google_data_point_id"


def _condition(table: str, operation: str) -> str:
    refs = _refs(operation)
    if table in NORMALIZED:
        if operation != "UPDATE":
            return f"{refs[0]}.is_quarantined"
        columns = ("is_quarantined", "google_data_point_id")
        if not NORMALIZED[table]:
            columns += ("data_type",)
        changed = " OR ".join(f"OLD.{c} IS DISTINCT FROM NEW.{c}" for c in columns)
        return f"(OLD.is_quarantined OR NEW.is_quarantined) AND ({changed})"
    projected = " OR ".join(_projected(ref) for ref in refs)
    if table != "raw_health_data" or operation != "UPDATE":
        return projected
    changed = " OR ".join(f"OLD.{c} IS DISTINCT FROM NEW.{c}" for c in RAW_COLUMNS)
    source = (
        "(OLD.raw_json -> 'dataSource')::text IS DISTINCT FROM (NEW.raw_json -> 'dataSource')::text"
    )
    return f"({projected}) AND ({changed} OR {source})"


def _body(union: str) -> str:
    return f"""
BEGIN
    INSERT INTO {DIRTY_TABLE} (xact, data_type, bucket)
      SELECT DISTINCT pg_current_xact_id()::text::bigint, a.t, date_trunc('hour', a.s, 'UTC')
      FROM ({union}) a
      WHERE a.t NOT IN ({UNPROJECTED_SQL}) AND a.s >= {FIRST_SQL} AND a.s < {PAST_LAST_SQL}
      ON CONFLICT DO NOTHING;
    RETURN NULL;
END
"""


def statements() -> tuple[dict, dict]:
    triggers, functions = {}, {}
    watched = ("raw_health_data", SUPERSESSION_TABLE, DEVICE_TABLE, *NORMALIZED)
    for table in watched:
        for operation in OPERATIONS:
            name = f"coverage_{table}_{operation.lower()}"
            union = " UNION ALL ".join(_rows(table, ref, operation) for ref in _refs(operation))
            functions[f"healthos_{name}"] = _body(union)
            triggers[name] = (
                table,
                f"CREATE TRIGGER {name} AFTER {operation} ON {table} FOR EACH ROW "
                f"WHEN ({_condition(table, operation)}) EXECUTE FUNCTION healthos_{name}()",
            )
        triggers[f"coverage_{table}_truncate"] = (
            table,
            f"CREATE TRIGGER coverage_{table}_truncate AFTER TRUNCATE ON {table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION {RESET_FUNCTION}()",
        )
    for table in ("coverage_hours", "coverage_sources"):
        triggers[f"{table}_reset"] = (
            table,
            f"CREATE TRIGGER {table}_reset AFTER DELETE OR TRUNCATE ON {table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION {RESET_FUNCTION}()",
        )
    functions[RESET_FUNCTION] = f"""
BEGIN
    DELETE FROM {STATE_TABLE};
    RETURN NULL;
END
"""
    return triggers, functions


TRIGGERS, FUNCTIONS = statements()


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        # Trigger DDL on the archive tables queues every writer behind it: never wait on an
        # open sync transaction indefinitely (as 0036 and 0050), fail with nothing changed.
        op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "coverage_hours",
        sa.Column("data_type", sa.String(128), primary_key=True),
        sa.Column("bucket", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("source_digest", sa.String(64), primary_key=True),
        sa.Column("first_counted", sa.DateTime(timezone=True)),
        sa.Column("counted", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("quarantined", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_deleted", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("superseded", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.create_table(
        "coverage_sources",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("source", sa.JSON().with_variant(JSONB(), "postgresql")),
    )
    op.create_table(
        DIRTY_TABLE,
        sa.Column("xact", sa.BigInteger(), primary_key=True),
        sa.Column("data_type", sa.String(128), primary_key=True),
        sa.Column("bucket", sa.DateTime(timezone=True), primary_key=True),
    )
    op.create_index("ix_coverage_dirty_type_bucket", DIRTY_TABLE, ["data_type", "bucket"])
    op.create_table(
        STATE_TABLE,
        sa.Column("data_type", sa.String(128), primary_key=True),
        sa.Column("filled_from", sa.DateTime(timezone=True)),
        sa.Column("ready", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )

    if op.get_context().dialect.name == "postgresql":
        for name, body in FUNCTIONS.items():
            op.execute(f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $${body}$$")
        for _table, sql in TRIGGERS.values():
            op.execute(sql)
        for name, (table, _) in TRIGGERS.items():
            op.execute(f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER {name}")


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
        for name, (table, _) in TRIGGERS.items():
            op.execute(f"DROP TRIGGER {name} ON {table}")
        for name in FUNCTIONS:
            op.execute(f"DROP FUNCTION {name}()")
    # These tables contain only reproducible read models, never source/history rows.
    op.drop_table(STATE_TABLE)
    op.drop_index("ix_coverage_dirty_type_bucket", table_name=DIRTY_TABLE)
    op.drop_table(DIRTY_TABLE)
    op.drop_table("coverage_sources")
    op.drop_table("coverage_hours")
