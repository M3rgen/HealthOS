"""Transactional dirty revisions, including SQL bulk writers and identity undo.

The trigger DDL is frozen in migrations 0018/0020/0028/0058/0059/0063. Only disposable
derived rows are updated. A shared PostgreSQL advisory transaction lock fences mutations
against a builder's exclusive lock: even a previously unseen day cannot miss a concurrently
committed change.
Unrelated raw and identity data types bypass that fence before entering the function.

On PostgreSQL a row trigger only records which days it dirties (``derived_day_pending``, keyed
by the writing transaction, no row lock on ``derived_days``); a deferred constraint trigger
bumps them all at commit, locking in primary-key order. Every writer takes its day locks once,
last, in the same order, so two writers cannot deadlock on ``derived_days``, and a page bumps
each day once instead of once per row.
"""

import re
from collections.abc import Iterable

from app.db.guards import GuardSet
from app.db.postgres import BUILD_LOCK

from .derived_apple_inputs import SELECTED_KEY, apple_raw_statement, wake_scope
from .derived_direct_inputs import (
    GARMIN_KINDS,
    MANUAL_TABLES,
    SIGHTING_CHANGED,
    SUMMARY_TYPES,
    garmin_raw_scope,
    manual_predicate,
    normalized_scope,
    projection_statement,
    raw_evidence_changed,
    raw_evidence_scope,
    raw_evidence_update,
)
from .google_civil_days import (
    SYNC_BODY,
    append_statement,
    civil_key,
    days_in,
    pending_insert,
    qualify,
    row_days,
    sync_triggers,
)

DAILY = "'daily-resting-heart-rate','daily-heart-rate-variability','daily-oxygen-saturation'"
DERIVED_TYPES = f"'steps','sleep',{DAILY}"
TYPE_FILTERED_TABLES = {"raw_health_data", "raw_health_data_supersessions", "raw_source_devices"}


def _scope(ref: str):
    return f"""(
      ({ref}.data_type = 'steps' AND {ref}.source_start_time < window_stop
        AND {ref}.source_end_time > window_start)
      OR ({ref}.data_type = 'sleep' AND {ref}.source_end_time >= window_start
        AND {ref}.source_end_time < window_stop)
      OR ({ref}.data_type IN ({DAILY}) AND {ref}.source_start_time >= civil_start
        AND {ref}.source_start_time < civil_stop)
      OR ({ref}.data_type = 'steps' AND EXISTS (SELECT 1 FROM steps n
        WHERE n.google_data_point_id = {ref}.google_data_point_id
          AND n.start_time < window_stop AND n.end_time > window_start))
      OR ({ref}.data_type = 'sleep' AND EXISTS (SELECT 1 FROM sleep_sessions n
        WHERE n.google_data_point_id = {ref}.google_data_point_id
          AND n.end_time >= window_start AND n.end_time < window_stop)))"""


def _held(ref: str):
    return f"""EXISTS (SELECT 1 FROM raw_health_data r
      JOIN raw_health_data_supersessions s ON s.old_raw_id = r.id
      WHERE s.new_raw_id = {ref}.id AND {_scope("r")})"""


# Which days a set of source rows dirties. ``_scope`` above is the same test per row;
# here each row becomes one or more spans first, so the per-day comparison is a
# handful of constants instead of a correlated lookup per derived day.
_SPAN_MATCH = f"""(
      (kind = 'steps' AND s < window_stop AND e > window_start)
      OR (kind = 'sleep' AND e >= window_start AND e < window_stop)
      OR (kind IN ({DAILY}) AND s >= civil_start AND s < civil_stop))"""


def _pg_spans(sources: Iterable[str]):
    """``WITH``: the rows of ``sources`` (data_type, s, e, gid) and their normalized rows."""
    union = "\n        UNION ALL ".join(sources)
    return f"""WITH source (data_type, s, e, gid) AS MATERIALIZED (
        {union}),
      spans AS MATERIALIZED (
        SELECT data_type AS kind, s, e FROM source
        UNION ALL SELECT 'steps', n.start_time, n.end_time FROM source r
          JOIN steps n ON n.google_data_point_id = r.gid WHERE r.data_type = 'steps'
        UNION ALL SELECT 'sleep', n.start_time, n.end_time FROM source r
          JOIN sleep_sessions n ON n.google_data_point_id = r.gid WHERE r.data_type = 'sleep')
      """


def _raw_row(ref: str):
    return (
        f"SELECT {ref}.data_type, {ref}.source_start_time, "
        f"{ref}.source_end_time, {ref}.google_data_point_id"
    )


def _raw_select(where: str):
    return (
        "SELECT r.data_type, r.source_start_time, r.source_end_time, r.google_data_point_id "
        f"FROM raw_health_data r {where}"
    )


def _held_source(ref: str):
    return _raw_select(
        f"JOIN raw_health_data_supersessions s ON s.old_raw_id = r.id WHERE s.new_raw_id = {ref}.id"
    )


def device_links(ref: str) -> str:
    """Links a device decision for ``ref`` can change: a link whose ends carry one fingerprint
    is in force whatever the decision says (identity_queries), so it is left out."""
    return (
        f"(s.old_fingerprint = {ref}.fingerprint OR s.new_fingerprint = {ref}.fingerprint) "
        "AND s.old_fingerprint IS DISTINCT FROM s.new_fingerprint"
    )


def _source_rows(table: str, ref: str):
    if table == "raw_health_data":
        return [_raw_row(ref), _held_source(ref)]
    if table == "raw_health_data_supersessions":
        return [_raw_select(f"WHERE r.id IN ({ref}.old_raw_id, {ref}.new_raw_id)")]
    if table == "raw_source_devices":
        return [
            _raw_select(
                "JOIN raw_health_data_supersessions s ON s.old_raw_id = r.id "
                f"WHERE s.data_type = {ref}.data_type AND "
                f"{device_links(ref)}"
            )
        ]
    kinds = DAILY_TABLE_TYPES.get(table)
    if kinds is not None:
        return [
            _raw_select(
                f"WHERE r.data_type IN ({kinds}) "
                f"AND r.google_data_point_id = {ref}.google_data_point_id"
            )
        ]
    return None


# table -> (operations, value-bearing columns, affected day predicate per OLD/NEW)
SPECS = {
    "raw_health_data": (
        ("INSERT", "UPDATE"),
        (
            "raw_json",
            "source_start_time",
            "source_end_time",
            "source_timezone",
            "source_deleted_at",
            "is_quarantined",
        ),
        lambda ref: f"({_scope(ref)} OR {_held(ref)})",
    ),
    "steps": (
        ("INSERT", "UPDATE", "DELETE"),
        ("start_time", "end_time", "count", "is_quarantined", "google_data_point_id"),
        lambda ref: f"{ref}.start_time < window_stop AND {ref}.end_time > window_start",
    ),
    "sleep_sessions": (
        ("INSERT", "UPDATE", "DELETE"),
        (
            "start_time",
            "end_time",
            "duration_seconds",
            "awake_seconds",
            "is_quarantined",
            "google_data_point_id",
        ),
        lambda ref: f"{ref}.end_time >= window_start AND {ref}.end_time < window_stop",
    ),
    "raw_health_data_supersessions": (
        ("INSERT",),
        (),
        lambda ref: (
            f"EXISTS (SELECT 1 FROM raw_health_data r WHERE "
            f"r.id IN ({ref}.old_raw_id, {ref}.new_raw_id) AND {_scope('r')})"
        ),
    ),
    "raw_source_devices": (
        ("INSERT",),
        (),
        lambda ref: (
            f"""EXISTS (SELECT 1 FROM raw_health_data r
          JOIN raw_health_data_supersessions s ON s.old_raw_id = r.id
          WHERE s.data_type = {ref}.data_type AND
            {device_links(ref)}
            AND {_scope("r")})"""
        ),
    ),
    "manual_measurements": (
        ("INSERT",),
        (),
        lambda ref: f"{ref}.measured_at < window_stop",
    ),
    "manual_measurement_flag_events": (
        ("INSERT",),
        (),
        lambda ref: (
            f"EXISTS (SELECT 1 FROM manual_measurements m "
            f"WHERE m.id = {ref}.measurement_id AND m.measured_at < window_stop)"
        ),
    ),
}
DAILY_TABLE_TYPES = {
    "heart_rate_variability": "'daily-heart-rate-variability'",
    "oxygen_saturation": "'daily-oxygen-saturation'",
    "resting_heart_rate": "'daily-resting-heart-rate'",
}
for _table, _types in DAILY_TABLE_TYPES.items():
    SPECS[_table] = (
        ("INSERT", "UPDATE", "DELETE"),
        ("is_quarantined", "google_data_point_id"),
        lambda ref, kinds=_types: (
            f"EXISTS (SELECT 1 FROM raw_health_data r WHERE "
            f"r.data_type IN ({kinds}) AND r.google_data_point_id = {ref}.google_data_point_id "
            f"AND {_scope('r')})"
        ),
    )


# The normalized tables a Garmin row can reach: its key never joins a raw row, so a Garmin
# row cannot change a derived day (app/core/providers.py) and takes neither fence nor bump.
PROVIDER_TABLES = {"steps", "sleep_sessions", *DAILY_TABLE_TYPES}
GARMIN = "'GARMIN'"
PENDING_TABLE = "derived_day_pending"
DRAIN_TRIGGER = f"{PENDING_TABLE}_drain"
DRAIN_FUNCTION = f"healthos_{DRAIN_TRIGGER}"
DRAIN_BODY = f"""
BEGIN
    PERFORM 1 FROM derived_days d
      JOIN {PENDING_TABLE} p ON p.xact = pg_current_xact_id()::text::bigint
        AND p.day = d.day AND p.timezone = d.timezone AND p.method = d.method
      ORDER BY d.day, d.timezone, d.method FOR UPDATE OF d;
    UPDATE derived_days d SET revision = d.revision + 1 FROM {PENDING_TABLE} p
      WHERE p.xact = pg_current_xact_id()::text::bigint
        AND p.day = d.day AND p.timezone = d.timezone AND p.method = d.method;
    DELETE FROM {PENDING_TABLE} WHERE xact = pg_current_xact_id()::text::bigint;
    RETURN NULL;
END
"""


def _pending_body(table: str, refs: Iterable[str], affected: str):
    arms = [arm for ref in refs for arm in _source_rows(table, ref) or ()]
    if arms:
        cte, where = _pg_spans(arms), f"EXISTS (SELECT 1 FROM spans WHERE {_SPAN_MATCH})"
    else:
        cte, where = "", f"({affected})"
    return (
        f"INSERT INTO {PENDING_TABLE} (xact, day, timezone, method)\n"
        f"      {cte}SELECT pg_current_xact_id()::text::bigint, d.day, d.timezone, d.method\n"
        f"      FROM derived_days d WHERE {where}\n      ON CONFLICT DO NOTHING;"
    )


def statements():
    pg_triggers, functions = {}, {}
    for table, (operations, columns, affected) in SPECS.items():
        for operation in operations:
            name = f"derived_{table}_{operation.lower()}"
            refs = (
                ("OLD", "NEW")
                if operation == "UPDATE"
                else (("OLD",) if operation == "DELETE" else ("NEW",))
            )
            predicate = " OR ".join(f"({affected(ref)})" for ref in refs)
            changed = " OR ".join(
                f"NEW.{column} IS DISTINCT FROM OLD.{column}" for column in columns
            )
            condition = f" WHEN ({changed})" if operation == "UPDATE" else ""
            pg_condition = condition
            if table in TYPE_FILTERED_TABLES:
                # Only UPDATE has both rows. Check either side without narrowing the
                # existing value-change test; INSERT must never reference OLD.
                kinds = " OR ".join(f"{ref}.data_type IN ({DERIVED_TYPES})" for ref in refs)
                pg_condition = f" WHEN (({kinds})" + (
                    f" AND ({changed}))" if operation == "UPDATE" else ")"
                )
            if table in PROVIDER_TABLES:
                provider = " OR ".join(f"{ref}.provider <> {GARMIN}" for ref in refs)
                pg_condition = f" WHEN (({provider})" + (
                    f" AND ({changed}))" if operation == "UPDATE" else ")"
                )
            function = f"healthos_{name}"
            functions[function] = (
                f"\nBEGIN\n    PERFORM pg_advisory_xact_lock_shared({BUILD_LOCK});\n    "
                f"{_pending_body(table, refs, predicate)}\n    RETURN NULL;\nEND\n"
            )
            pg_triggers[name] = (
                table,
                f"CREATE TRIGGER {name} AFTER {operation} ON {table} FOR EACH ROW{pg_condition} "
                f"EXECUTE FUNCTION {function}()",
            )
    return pg_triggers, functions


# The selected cache uses the archive's reader date, not just the normalized timestamp.
# Keep the old tests for every other method (including each engine's existing predicate).
DIRECT_COLUMNS = {
    "steps": ("device", "source_timezone"),
    "sleep_sessions": (
        "device",
        "source_timezone",
        "deep_sleep_seconds",
        "light_sleep_seconds",
        "rem_sleep_seconds",
    ),
    "resting_heart_rate": ("timestamp", "bpm"),
    "heart_rate_variability": ("timestamp", "rmssd", "CAST({ref}.metrics AS TEXT)"),
    "oxygen_saturation": ("timestamp", "spo2"),
}
EXTRA_OPERATIONS = {
    "apple_raw_records": ("INSERT",),
    "garmin_daily_projections": ("INSERT",),
    "garmin_raw_records": ("INSERT",),
    "garmin_record_observations": ("INSERT",),
    "raw_health_data_seen": ("INSERT", "UPDATE", "DELETE"),
    "sleep_main_choice_events": ("INSERT",),
}


def _in(column: str, values: Iterable[str]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def _sighted(operation: str) -> str:
    """The daily summaries whose side sighting this write creates, changes or removes."""
    ids = {"INSERT": "NEW.raw_id", "UPDATE": "OLD.raw_id, NEW.raw_id", "DELETE": "OLD.raw_id"}
    raw_id = "r.id = NEW.raw_id" if operation == "INSERT" else f"r.id IN ({ids[operation]})"
    return f"{raw_id} AND r.data_type IN ({DAILY})"


def _sighting_change() -> str:
    return "NEW.last_seen_at IS DISTINCT FROM OLD.last_seen_at OR NEW.raw_id <> OLD.raw_id"


def _extra_selected(table: str, operation: str) -> str:
    if table in ("garmin_raw_records", "garmin_record_observations"):
        return garmin_raw_scope(table)
    if table == "raw_health_data_seen":
        return days_in(row_days("r", f"FROM raw_health_data r WHERE {_sighted(operation)}"))
    return wake_scope("NEW.end_time")


def _extra_when(operation: str) -> str:
    return _sighting_change() if operation == "UPDATE" else ""


def _normalized_when(table: str, operation: str) -> str:
    if operation != "UPDATE":
        return ""
    columns = (*SPECS[table][1], "id", "provider", "source_record_id", *DIRECT_COLUMNS[table])
    expressions = (column if "{ref}" in column else f"{{ref}}.{column}" for column in columns)
    return " OR ".join(
        f"{expr.format(ref='NEW')} IS DISTINCT FROM {expr.format(ref='OLD')}"
        for expr in expressions
    )


def _legacy_selected_table(table: str, operation: str, refs: tuple[str, ...], pg: bool) -> str:
    _, columns, affected = SPECS[table]
    where = " OR ".join(f"({affected(ref)})" for ref in refs)
    conditions = [f"({where})"]
    if pg:
        conditions.append("(" + " OR ".join(f"{ref}.provider <> {GARMIN}" for ref in refs) + ")")
    if operation == "UPDATE":
        conditions.append(
            "("
            + " OR ".join(f"NEW.{column} IS DISTINCT FROM OLD.{column}" for column in columns)
            + ")"
        )
    return " AND ".join(conditions)


def _selected_predicate(table: str, operation: str, pg: bool) -> str:
    if table not in DIRECT_COLUMNS:
        return f"{SELECTED_KEY} AND ({_extra_selected(table, operation)})"
    refs = (
        ("OLD", "NEW") if operation == "UPDATE" else ("OLD",) if operation == "DELETE" else ("NEW",)
    )
    selected = " OR ".join(normalized_scope(table, ref, pg) for ref in refs)
    legacy = _legacy_selected_table(table, operation, refs, pg)
    return f"CASE WHEN {SELECTED_KEY} THEN ({selected}) ELSE ({legacy}) END"


def _selected_operations():
    for table in DIRECT_COLUMNS:
        for operation in SPECS[table][0]:
            yield table, operation, _normalized_when(table, operation)
    for table, operations in EXTRA_OPERATIONS.items():
        for operation in operations:
            yield table, operation, _extra_when(operation)


def _public_sql(body: str) -> str:
    # Qualify persisted relations while leaving the recursive CTE and aliases local.
    relations = "|".join(sorted({*SPECS, *EXTRA_OPERATIONS, PENDING_TABLE, "derived_days"}))
    return re.sub(
        rf"\b(FROM|JOIN|INTO|UPDATE) ({relations})\b",
        r"\1 public.\2",
        body,
    )


def _selected_pg_body(table: str, operation: str) -> str:
    where = _selected_predicate(table, operation, pg=True)
    guard = ""
    if table == "raw_health_data_seen":
        # Every side sighting of a daily summary expires its days under the build fence.
        guard = f"""IF NOT EXISTS (SELECT 1 FROM public.raw_health_data r
          WHERE {_sighted(operation)}) THEN
        RETURN NULL;
    END IF;
    """
    elif table == "garmin_record_observations":
        kinds = dict.fromkeys(kind for _, inputs in GARMIN_KINDS.values() for kind in inputs)
        guard = f"""IF NOT EXISTS (SELECT 1 FROM public.garmin_raw_records r
          WHERE r.id = NEW.raw_record_id AND {_in("r.kind", kinds)}) THEN
        RETURN NULL;
    END IF;
    """
    return f"""
BEGIN
    {guard}PERFORM pg_advisory_xact_lock_shared({BUILD_LOCK});
    INSERT INTO public.{PENDING_TABLE} (xact, day, timezone, method)
      SELECT pg_current_xact_id()::text::bigint, d.day, d.timezone, d.method
      FROM public.derived_days d WHERE {_public_sql(where)}
      ON CONFLICT DO NOTHING;
    RETURN NULL;
END
"""


def selected_pg_statements():
    triggers, functions = {}, {}
    for table, operation, changed in _selected_operations():
        name = f"derived_{table}_{operation.lower()}"
        function = f"healthos_{name}"
        if table in ("apple_raw_records", "garmin_daily_projections"):
            triggers[name] = (
                table,
                f"CREATE TRIGGER {name} AFTER INSERT ON {table} "
                "REFERENCING NEW TABLE AS incoming FOR EACH STATEMENT "
                f"EXECUTE FUNCTION {function}()",
            )
            statement = (
                apple_raw_statement if table == "apple_raw_records" else projection_statement
            )
            functions[function] = _public_sql(statement(PENDING_TABLE, BUILD_LOCK))
            continue
        condition = f" WHEN ({changed})" if changed else ""
        triggers[name] = (
            table,
            f"CREATE TRIGGER {name} AFTER {operation} ON {table} FOR EACH ROW{condition} "
            f"EXECUTE FUNCTION {function}()",
        )
        functions[function] = _selected_pg_body(table, operation)
    functions[DRAIN_FUNCTION] = _public_sql(DRAIN_BODY)
    return triggers, functions


def _raw_update_scope() -> str:
    return raw_evidence_scope()


def _raw_sighting_statement(sql: str, body: str) -> tuple[str, str]:
    changed = sql.split(" FOR EACH ROW WHEN (", 1)[1].split(") EXECUTE FUNCTION", 1)[0]
    sql = sql.replace(
        " FOR EACH ROW WHEN (",
        f" FOR EACH ROW WHEN ((NEW.data_type IN ({DERIVED_TYPES}) "
        f"AND ({raw_evidence_update()})) OR ",
        1,
    )
    # Fence and expire a content change, a payload correction, and every change of a daily
    # summary's raw sighting, without looking at rivals: what another open transaction does
    # to a rival's sightings is invisible here. An unchanged sighting neither waits nor
    # expires; a steps or sleep sighting never fires.
    body = body.replace(
        f"PERFORM pg_advisory_xact_lock_shared({BUILD_LOCK});",
        f"""IF {changed} THEN
    PERFORM pg_advisory_xact_lock_shared({BUILD_LOCK});""",
        1,
    ).replace(
        "ON CONFLICT DO NOTHING;",
        f"""ON CONFLICT DO NOTHING;
    END IF;
    IF {raw_evidence_changed()}
      OR (NEW.data_type IN ({SUMMARY_TYPES}) AND {SIGHTING_CHANGED}) THEN
    PERFORM pg_advisory_xact_lock_shared({BUILD_LOCK});
    INSERT INTO {PENDING_TABLE} (xact, day, timezone, method)
      SELECT pg_current_xact_id()::text::bigint, d.day, d.timezone, d.method
      FROM derived_days d WHERE {_raw_update_scope()}
      ON CONFLICT DO NOTHING;
    END IF;""",
        1,
    )
    return sql, _public_sql(body)


def _manual_body(table: str, body: str) -> str:
    where = "FROM derived_days d WHERE "
    start, body = body.split(where, 1)
    legacy, end = body.split("\n      ON CONFLICT", 1)
    return _public_sql(f"{start}{where}{manual_predicate(table, legacy)}\n      ON CONFLICT{end}")


# Google daily summaries belong to their payload's civil day as well as to the UTC day of
# their start (app/models/google_civil_days.py). Every write that can change a summary's
# membership or eligibility on either day expires both, for every cached method. Any change of
# a summary's sighting (raw or side time) expires both for the selected reader, which ranks
# rivals by sighting; no arm looks at another row's rank.
_CHANGED = f"""NEW.data_type IN ({DAILY}) AND (
      CAST(NEW.raw_json AS text) IS DISTINCT FROM CAST(OLD.raw_json AS text)
      OR NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
      OR NEW.source_start_time IS DISTINCT FROM OLD.source_start_time
      OR NEW.is_quarantined IS DISTINCT FROM OLD.is_quarantined
      OR NEW.source_deleted_at IS DISTINCT FROM OLD.source_deleted_at)"""
_HOLDER = f"""NEW.data_type IN ({DAILY}) AND (
      NEW.is_quarantined IS DISTINCT FROM OLD.is_quarantined
      OR NEW.source_deleted_at IS DISTINCT FROM OLD.source_deleted_at)"""


def _held_rows(condition: str) -> str:
    return (
        "FROM raw_health_data h JOIN raw_health_data_supersessions s ON s.old_raw_id = h.id "
        f"WHERE s.new_raw_id = NEW.id AND h.data_type IN ({DAILY}) AND ({condition})"
    )


def _raw_update_arm() -> str:
    """Structural changes expire both images' days for every method; a sighting change
    expires the summary's civil day for the selected reader that ranks by sightings (its UTC
    day is the physical arm's)."""
    keys = " UNION ALL ".join(
        (
            row_days("OLD", f"WHERE {_CHANGED}"),
            row_days("NEW", f"WHERE {_CHANGED}"),
            row_days("h", _held_rows(_HOLDER)),
        )
    )
    sighting = (
        f"SELECT {civil_key('NEW')} AS civil "
        f"WHERE NEW.data_type IN ({DAILY}) AND {SIGHTING_CHANGED}"
    )
    return f"({days_in(keys)} OR ({SELECTED_KEY} AND {days_in(sighting)}))"


def civil_statements() -> dict[str, str]:
    """Per trigger, the statement appended to its function (before the final RETURN)."""
    statements = {
        "derived_raw_health_data_insert": days_in(
            f"{row_days('NEW', f'WHERE NEW.data_type IN ({DAILY})')} "
            f"UNION ALL {row_days('h', _held_rows('TRUE'))}"
        ),
        "derived_raw_health_data_supersessions_insert": days_in(
            row_days(
                "r",
                "FROM raw_health_data r WHERE r.id IN (NEW.old_raw_id, NEW.new_raw_id) "
                f"AND r.data_type IN ({DAILY})",
            )
        ),
        # Both ends' civil days; the held row's UTC day is the existing physical arm's.
        "derived_raw_source_devices_insert": days_in(
            f"SELECT {civil_key('r')} AS civil FROM raw_health_data r "
            "JOIN raw_health_data_supersessions s ON r.id IN (s.old_raw_id, s.new_raw_id) "
            "WHERE s.data_type = NEW.data_type "
            f"AND {device_links('NEW')} "
            f"AND r.data_type IN ({DAILY})"
        ),
    }
    for table, kind in DAILY_TABLE_TYPES.items():
        for operation in SPECS[table][0]:
            refs = {"INSERT": ("NEW",), "UPDATE": ("OLD", "NEW"), "DELETE": ("OLD",)}[operation]
            statements[f"derived_{table}_{operation.lower()}"] = days_in(
                " UNION ALL ".join(
                    row_days(
                        "r",
                        f"FROM raw_health_data r WHERE r.google_data_point_id = "
                        f"{ref}.google_data_point_id AND r.data_type = {kind}",
                    )
                    for ref in refs
                )
            )
    blocks = {name: pending_insert(arm) for name, arm in statements.items()}
    blocks["derived_raw_health_data_update"] = (
        f"    IF ({_CHANGED}) OR (NEW.data_type IN ({DAILY}) AND {SIGHTING_CHANGED}) THEN\n"
        f"    PERFORM pg_advisory_xact_lock_shared({BUILD_LOCK});\n"
        f"{pending_insert(_raw_update_arm())}\n    END IF;"
    )
    return {name: qualify(block) for name, block in blocks.items()}


# The fence argument holds only for fresh statement snapshots: a writer whose snapshot
# predates a cold key's registration cannot see that key, so its pending insert would queue
# nothing. Builders refuse a fixed snapshot (derived.build_fence); every writer that takes
# the shared fence is refused here, in the one statement all of them share.
SHARED_FENCE = f"PERFORM pg_advisory_xact_lock_shared({BUILD_LOCK});"
FRESH_SNAPSHOT_FENCE = f"""IF pg_catalog.current_setting('transaction_isolation')
       NOT IN ('read committed', 'read uncommitted') THEN
        RAISE EXCEPTION USING ERRCODE = '25000', MESSAGE =
            'derived day inputs are written under read committed only (this transaction: '
            || pg_catalog.current_setting('transaction_isolation') || ')';
    END IF;
    {SHARED_FENCE}"""


def fenced(body: str) -> str:
    """Every shared-fence acquisition first refuses a fixed transaction snapshot."""
    return body.replace(SHARED_FENCE, FRESH_SNAPSHOT_FENCE)


GUARDS = GuardSet(function_separator=" ")
GUARDS.pg, GUARDS.functions = statements()
GUARDS.pg[DRAIN_TRIGGER] = (
    PENDING_TABLE,
    f"CREATE CONSTRAINT TRIGGER {DRAIN_TRIGGER} AFTER INSERT ON {PENDING_TABLE} "
    f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {DRAIN_FUNCTION}()",
)
_selected_triggers, _selected_functions = selected_pg_statements()
GUARDS.pg.update(_selected_triggers)
GUARDS.functions.update(_selected_functions)
_raw_update = "derived_raw_health_data_update"
_raw_function = f"healthos_{_raw_update}"
_raw_table, _raw_sql = GUARDS.pg[_raw_update]
_raw_sql, GUARDS.functions[_raw_function] = _raw_sighting_statement(
    _raw_sql, GUARDS.functions[_raw_function]
)
GUARDS.pg[_raw_update] = (_raw_table, _raw_sql)
for _manual_table in MANUAL_TABLES:
    _name = f"healthos_derived_{_manual_table}_insert"
    GUARDS.functions[_name] = _manual_body(_manual_table, GUARDS.functions[_name])
for _name, _statement in civil_statements().items():
    GUARDS.functions[f"healthos_{_name}"] = append_statement(
        GUARDS.functions[f"healthos_{_name}"], _statement
    )
GUARDS.functions = {name: fenced(body) for name, body in GUARDS.functions.items()}
# The raw rows' own triggers keep the sparse civil-day index (app/models/google_civil_days.py).
GUARDS.pg.update(sync_triggers())
GUARDS.functions.update({f"healthos_{name}": SYNC_BODY for name in sync_triggers()})
GUARDS.triggers = tuple((table, name, f"healthos_{name}") for name, (table, _) in GUARDS.pg.items())
POSTGRESQL_DDL = GUARDS.postgresql_ddl
