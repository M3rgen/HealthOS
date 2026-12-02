"""Transactional invalidation of the coverage cells, for every SQL writer of their inputs.

A cell (app/models/coverage_projection.py) depends on its rows' type, start, ``dataSource``,
source-deleted mark and quarantine, on their supersession links (and those links' holders and
source devices) and on the quarantine of their normalized rows. An after-row trigger on each of
those tables appends the (type, UTC hour) of every projected raw row the change can affect to
``coverage_dirty``, once per transaction and hour, before and after the change. The rows roll
back with the change (also per savepoint) and stay after its commit until the builder rebuilt
their hours from a snapshot that sees the change.

No trigger here locks or updates a shared row: every key starts with the writing transaction's
id, so writers never wait for each other or for the builder, and the builder deletes only rows
its own snapshot saw. ``WHEN`` filters what can matter before an event is queued: a refetch
that changes none of the read columns (``last_seen_at`` and ``updated_at``), an unprojected
type, a normalized row that is not and was not quarantined. Unlike the heart and step triggers,
whose type test alone is selective, nearly every type is projected here, so the value test is
part of ``WHEN``. A manual DELETE or TRUNCATE of the cells or sources forgets the fill. No
archive value is changed. The same DDL is frozen in migration 20261128_0052.
"""

from app.db.guards import GuardSet
from app.models.coverage_projection import FIRST_SQL, PAST_LAST_SQL, UNPROJECTED_SQL, projected
from app.models.eligibility import NORMALIZED_TABLES
from app.models.identity_constants import DEVICE_TABLE, SUPERSESSION_TABLE

DIRTY_TABLE = "coverage_dirty"
STATE_TABLE = "coverage_projection_state"
RESET_FUNCTION = "healthos_coverage_reset"
RAW_COLUMNS = (
    "data_type",
    "google_data_point_id",
    "source_start_time",
    "source_deleted_at",
    "is_quarantined",
)
# The normalized tables whose quarantine can hide a projected raw row, with the raw types each
# is normalized from (empty: scalar_metrics, whose rows carry their raw type).
NORMALIZED = {
    table: tuple(name for name in types if projected(name))
    for table, types in NORMALIZED_TABLES.items()
    if not types or any(projected(name) for name in types)
}
OPERATIONS = ("INSERT", "UPDATE", "DELETE")


def _refs(operation: str) -> tuple[str, ...]:
    return {"INSERT": ("NEW",), "UPDATE": ("OLD", "NEW"), "DELETE": ("OLD",)}[operation]


def _projected(ref: str) -> str:
    return f"{ref}.data_type NOT IN ({UNPROJECTED_SQL})"


def _rows(table: str, ref: str, operation: str) -> str:
    """The (type, start) of every raw row whose cell a change of ``ref`` in ``table`` affects."""
    raw = "SELECT r.data_type AS t, r.source_start_time AS s FROM raw_health_data r"
    if table == "raw_health_data" and operation == "INSERT":
        # A new row holds no other row yet: links to it come later, with their own trigger.
        return f"SELECT {ref}.data_type AS t, {ref}.source_start_time AS s"
    if table == "raw_health_data":
        # The row itself, and the rows it holds: their links count it as a live holder.
        return (
            f"SELECT {ref}.data_type AS t, {ref}.source_start_time AS s"
            f" UNION ALL {raw} JOIN {SUPERSESSION_TABLE} l ON r.id = l.old_raw_id"
            f" WHERE l.new_raw_id = {ref}.id"
        )
    if table == SUPERSESSION_TABLE:
        return f"{raw} WHERE r.id = {ref}.old_raw_id"
    if table == DEVICE_TABLE:
        # A device row decides whether the links between its fingerprints are in force.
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
        # A truncated input can no longer be traced to hours: forget the fill.
        triggers[f"coverage_{table}_truncate"] = (
            table,
            f"CREATE TRIGGER coverage_{table}_truncate AFTER TRUNCATE ON {table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION {RESET_FUNCTION}()",
        )
    # A known hour without cells holds no row: removing cells or sources by hand must not
    # turn into empty hours (the builder never deletes either).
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


GUARDS = GuardSet(function_separator=" ")
GUARDS.pg, GUARDS.functions = statements()
GUARDS.triggers = tuple(
    (table, name, sql.rsplit("EXECUTE FUNCTION ", 1)[1].removesuffix("()"))
    for name, (table, sql) in GUARDS.pg.items()
)

POSTGRESQL_DDL = GUARDS.postgresql_ddl
