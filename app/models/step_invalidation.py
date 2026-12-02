"""Transactional invalidation for every SQL writer of step eligibility.

The heart packets' pattern (app/models/heart_invalidation.py) for Google steps. Row triggers
fire only for step rows (Google step raw rows, non-Garmin normalized step rows, step
supersessions and source devices); every other write evaluates a short ``WHEN`` clause and
calls nothing. The after-row trigger records each UTC hour the affected rows touch
(``hours_sql``, before and after the change) once per transaction in
``google_step_pending`` and bumps that hour's revision only on this first touch, so a page
bumps each hour once, the dirty hour is visible inside the writing transaction and rolls back
with it (also per savepoint). A deferred constraint trigger empties the transaction's pending
rows at commit. An UPDATE that changes none of the listed columns (``last_seen_at`` and
``updated_at`` of an unchanged refetch) bumps nothing. No archive value is changed here.

A before-row fence, after heart's, keeps step mutations apart from the builders' writes: a
writer's hour bumps and a builder's packet writes would otherwise lock the same hour rows in
different orders (a page bumps hours in its rows' order) and deadlock, aborting the writer.
Writers take the fence shared, so they never wait for each other on it (unlike heart's
exclusive fence); a builder takes it exclusive for its short write transaction only, tried
and never queued for (app/services/readers/step_maintenance.py). The builder reads without
it, from a REPEATABLE READ snapshot, and stores each packet with the hour revision of that
snapshot: a change committed afterwards leaves its hours dirty. The TRUNCATE trigger takes
the fence too. The same DDL is frozen in migration 20261128_0050.
"""

from app.db.guards import GuardSet
from app.db.postgres import BIGINT_LOCKS
from app.models.step_projection import hours_sql

STEP_LOCK = BIGINT_LOCKS["step_projection"]
PENDING_TABLE = "google_step_pending"
DRAIN_TRIGGER = f"{PENDING_TABLE}_drain"
DRAIN_FUNCTION = f"healthos_{DRAIN_TRIGGER}"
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
            # Keep WHEN short (see heart_invalidation): the value-change test of an UPDATE
            # runs inside the (step-only) function instead.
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
    # The pending row dedupes the hour per transaction: only its first touch bumps.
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
    # Pending rows only dedupe one transaction's bumps; none may outlive its commit.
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
    """The (start, end) raw bounds of every step row whose eligibility the change affects."""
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


GUARDS = GuardSet(function_separator=" ")
GUARDS.pg, GUARDS.functions = statements()
GUARDS.triggers = tuple(
    (table, name, sql.rsplit("EXECUTE FUNCTION ", 1)[1].removesuffix("()"))
    for name, (table, sql) in GUARDS.pg.items()
)

POSTGRESQL_DDL = GUARDS.postgresql_ddl
