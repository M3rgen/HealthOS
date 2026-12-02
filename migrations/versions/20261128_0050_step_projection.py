"""Add disposable Google step hour packets; the raw archive is unchanged.

Row triggers with short WHEN clauses fire only for step rows; each transaction bumps every
UTC hour the affected rows touch once (its first touch, deduplicated in google_step_pending,
emptied by a deferred trigger at commit). An UPDATE that changes none of the read columns
(last_seen_at, updated_at) bumps nothing. A before-row advisory fence, shared among writers,
keeps them apart from the builders' short, exclusive packet writes. The packets are filled by
the derived-refresh job.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261128_0050_step_projection"
down_revision = "20261126_0049_metric_history"
branch_labels = None
depends_on = None


PENDING_TABLE = "google_step_pending"
DRAIN_TRIGGER = f"{PENDING_TABLE}_drain"
DRAIN_FUNCTION = f"healthos_{DRAIN_TRIGGER}"
# The writer/builder fence, app.db.postgres.BIGINT_LOCKS["step_projection"], frozen.
STEP_LOCK = 72184537
FIRST_SQL = "'0001-01-01 00:00:00+00'::timestamptz"
PAST_LAST_SQL = "'10000-01-01 00:00:00+00'::timestamptz"
PACKED_SPAN_SQL = "interval '31 days'"
TABLES = {
    "raw_health_data": (
        "data_type",
        "raw_json",
        "source_start_time",
        "source_end_time",
        "source_deleted_at",
        "is_quarantined",
    ),
    "steps": ("google_data_point_id", "is_quarantined", "provider"),
    "raw_health_data_supersessions": (),
    "raw_source_devices": (),
}


def packable_sql(start: str, end: str) -> str:
    measurable = (
        f"{start} >= {FIRST_SQL} AND {start} < {PAST_LAST_SQL} "
        f"AND {end} >= {FIRST_SQL} AND {end} < {PAST_LAST_SQL}"
    )
    return f"CASE WHEN {measurable} THEN {end} - {start} <= {PACKED_SPAN_SQL} ELSE false END"


def hours_sql(start: str, end: str) -> str:
    packable = packable_sql(start, end)
    last = f"CASE WHEN {end} > {start} THEN {end} - interval '1 microsecond' ELSE {start} END"
    return (
        f"generate_series(CASE WHEN {packable} THEN date_trunc('hour', {start}, 'UTC') END, "
        f"CASE WHEN {packable} THEN date_trunc('hour', {last}, 'UTC') END, interval '1 hour')"
    )


def statements() -> tuple[dict, dict]:
    triggers, functions = {}, {}
    for table, columns in TABLES.items():
        for operation in ("INSERT", "UPDATE", "DELETE"):
            refs = (
                ("OLD", "NEW")
                if operation == "UPDATE"
                else (("OLD",) if operation == "DELETE" else ("NEW",))
            )
            name = f"step_{table}_{operation.lower()}"
            condition = (
                " OR ".join(f"{ref}.data_type = 'steps'" for ref in refs)
                if table != "steps"
                else " OR ".join(f"{ref}.provider <> 'GARMIN'" for ref in refs)
            )
            changed = ""
            fence = "healthos_step_fence"
            if operation == "UPDATE" and columns:
                changed = " OR ".join(f"OLD.{c} IS DISTINCT FROM NEW.{c}" for c in columns)
                fence = f"healthos_{name}_fence"
                functions[fence] = f"""
BEGIN
    IF {changed} THEN PERFORM pg_advisory_xact_lock_shared({STEP_LOCK}); END IF;
    RETURN NEW;
END
"""
            triggers[name + "_fence"] = (
                table,
                f"CREATE TRIGGER {name}_fence BEFORE {operation} ON {table} "
                f"FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION {fence}()",
            )
            union = " UNION ".join(_sources(table, ref) for ref in refs)
            functions["healthos_" + name] = _body(union, changed)
            triggers[name] = (
                table,
                f"CREATE TRIGGER {name} AFTER {operation} ON {table} "
                f"FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION healthos_{name}()",
            )
    functions["healthos_step_fence"] = f"""
BEGIN
    PERFORM pg_advisory_xact_lock_shared({STEP_LOCK});
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END
"""
    _truncate(triggers, functions)
    _reset(triggers, functions)
    _drain(triggers, functions)
    return triggers, functions


def _body(union: str, changed: str = "") -> str:
    unchanged = f"\n    IF NOT ({changed}) THEN RETURN NULL; END IF;" if changed else ""
    return f"""
BEGIN{unchanged}
    WITH fresh AS (
      INSERT INTO {PENDING_TABLE} (xact, bucket)
        SELECT DISTINCT pg_current_xact_id()::text::bigint, h.bucket
        FROM ({union}) affected
        CROSS JOIN LATERAL {hours_sql("affected.s", "affected.e")} AS h(bucket)
        ON CONFLICT DO NOTHING RETURNING bucket)
    INSERT INTO google_step_hours (bucket, revision, built_revision)
      SELECT bucket, 1, 0 FROM fresh ORDER BY 1
      ON CONFLICT (bucket) DO UPDATE SET revision = google_step_hours.revision + 1;
    RETURN NULL;
END
"""


def _truncate(triggers: dict, functions: dict) -> None:
    functions["healthos_step_truncate"] = f"""
BEGIN
    PERFORM pg_advisory_xact_lock_shared({STEP_LOCK});
    UPDATE google_step_hours SET revision = revision + 1;
    RETURN NULL;
END
"""
    triggers["steps_projection_truncate"] = (
        "steps",
        "CREATE TRIGGER steps_projection_truncate AFTER TRUNCATE ON steps "
        "FOR EACH STATEMENT EXECUTE FUNCTION healthos_step_truncate()",
    )


def _reset(triggers: dict, functions: dict) -> None:
    # A known hour without a packet holds no row: removing packets by hand must not turn
    # into empty hours. Any DELETE or TRUNCATE of the packets forgets the fill instead.
    functions["healthos_step_reset"] = """
BEGIN
    DELETE FROM google_step_projection_state;
    RETURN NULL;
END
"""
    triggers["google_step_hours_reset"] = (
        "google_step_hours",
        "CREATE TRIGGER google_step_hours_reset AFTER DELETE OR TRUNCATE ON google_step_hours "
        "FOR EACH STATEMENT EXECUTE FUNCTION healthos_step_reset()",
    )


def _drain(triggers: dict, functions: dict) -> None:
    functions[DRAIN_FUNCTION] = f"""
BEGIN
    DELETE FROM {PENDING_TABLE} WHERE xact = NEW.xact;
    RETURN NULL;
END
"""
    triggers[DRAIN_TRIGGER] = (
        PENDING_TABLE,
        f"CREATE CONSTRAINT TRIGGER {DRAIN_TRIGGER} AFTER INSERT ON {PENDING_TABLE} "
        f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {DRAIN_FUNCTION}()",
    )


def _sources(table: str, ref: str) -> str:
    bounds = "r.source_start_time AS s, r.source_end_time AS e"
    if table == "raw_health_data":
        return (
            f"SELECT {ref}.source_start_time AS s, {ref}.source_end_time AS e"
            f" WHERE {ref}.data_type = 'steps'"
            f" UNION SELECT {bounds} FROM raw_health_data_supersessions l"
            " JOIN raw_health_data r ON r.id = l.old_raw_id"
            f" WHERE l.new_raw_id = {ref}.id AND r.data_type = 'steps'"
        )
    if table == "steps":
        return (
            f"SELECT {bounds} FROM raw_health_data r WHERE r.data_type = 'steps'"
            f" AND r.google_data_point_id = {ref}.google_data_point_id"
        )
    if table == "raw_health_data_supersessions":
        return (
            f"SELECT {bounds} FROM raw_health_data r"
            f" WHERE r.id IN ({ref}.old_raw_id, {ref}.new_raw_id)"
            f" AND {ref}.data_type = 'steps'"
        )
    return (
        f"SELECT {bounds} FROM raw_health_data_supersessions l"
        " JOIN raw_health_data r ON r.id IN (l.old_raw_id, l.new_raw_id)"
        f" WHERE l.data_type = {ref}.data_type AND {ref}.data_type = 'steps'"
        f" AND (l.old_fingerprint = {ref}.fingerprint OR l.new_fingerprint = {ref}.fingerprint)"
    )


TRIGGERS, FUNCTIONS = statements()


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        # Trigger DDL on the archive tables queues every writer behind it: never wait on an
        # open sync transaction indefinitely (as 0036), fail with nothing changed.
        op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "google_step_hours",
        sa.Column("bucket", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
        sa.Column("built_revision", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("method", sa.String(64)),
        sa.Column("samples", sa.JSON().with_variant(JSONB(), "postgresql")),
        sa.Column("digest", sa.String(64)),
    )
    op.create_table(
        "google_step_projection_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("filled_from", sa.DateTime(timezone=True)),
        sa.Column("ready", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_table(
        "google_step_pending",
        sa.Column("xact", sa.BigInteger(), primary_key=True),
        sa.Column("bucket", sa.DateTime(timezone=True), primary_key=True),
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
    op.drop_table("google_step_pending")
    op.drop_table("google_step_projection_state")
    op.drop_table("google_step_hours")
