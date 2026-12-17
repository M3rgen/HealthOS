"""Switch the frozen daily invalidation DDL to the new method generation.

Also install the sparse civil-day index of Google daily summaries
(``google_summary_discordant_days``), its frozen extractor and the raw-row triggers that keep
it, and backfill it from the archive.

Locks, both directions, taken NOWAIT before any change, so an attempt either holds all of them
or changes nothing: first the Alembic stamp table EXCLUSIVE (the final revision bump updates
its row), then in name order ``derived_days`` and ``raw_health_data`` EXCLUSIVE (a
locking read of a returning day or of a raw parent refuses the attempt instead of making it
wait later on that row), every other table whose trigger changes (sightings, supersessions,
device decisions, normalized, Apple, Garmin, manual, choices, the pending queue) SHARE ROW
EXCLUSIVE. Readers continue. Writers to those
tables are not refused once the locks are held: they WAIT until the migration commits, which
includes the backfill. That wait is the downtime; measure it on an archive of the real size
and tell the owner before deploying. A downgrade also
takes ACCESS EXCLUSIVE on ``raw_health_data`` and on the index table (DROP TRIGGER and DROP
TABLE need it), so readers of the archive wait for its short duration too.
"""

import re
import time
from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "20261213_0063_daily_validity"
down_revision = "20261211_0062_plugin_no_replace"
branch_labels = None
depends_on = None

_PREVIOUS = import_module("migrations.versions.20261204_0059_selected_inputs")
_CIVIL = import_module("migrations.google_civil_day_sql")
_PENDING = "derived_day_pending"
_OLD_PREFIX = "source-daily/13:"
_NEW_PREFIX = "source-daily/15:"
_PENDING_GUIDANCE = (
    "stop writers, investigate the drain, and reconcile pending keys under maintenance "
    "before retrying."
)


def _replace_apple_effect(sql: str, *, pg: bool) -> str:
    raw = "r" if pg else "NEW"
    latest = f"""NOT EXISTS (SELECT 1 FROM apple_raw_records v
      WHERE v.channel = {raw}.channel AND v.kind = {raw}.kind AND v.key = {raw}.key
        AND v.id > {raw}.id)"""
    witness = _PREVIOUS._single_origin_changes(raw, incoming=pg)
    latest_sleep = f"({raw}.channel = 'hae' AND {latest})"
    night = _PREVIOUS._night("n", pg)
    effects = {
        "sleep_sessions": f"""({latest_sleep} OR ({witness} AND CASE WHEN {night}
          THEN {raw}.channel = 'hae' ELSE TRUE END))""",
        "steps": f"({witness} OR (({raw}.channel = 'hae' OR n.count = 0) AND {latest}))",
    }
    qualify = _PREVIOUS._BASE._public_sql if pg else str
    for table, effect in effects.items():
        old = qualify(_PREVIOUS._raw_effect(table, raw, pg=pg))
        sql = sql.replace(old, qualify(effect), 1)
    return _widen_stage_scope(sql, pg=pg)


def _widen_stage_scope(sql: str, *, pg: bool) -> str:
    if pg:
        sql = sql.replace(
            "n.start_time, n.end_time, n.source_record_id FROM incoming",
            "n.start_time, n.end_time, n.source_record_id, r.channel = 'hae' AS hae FROM incoming",
            1,
        )
    return _widen_any_stage(sql, pg=pg)


def _widen_any_stage(sql: str, *, pg: bool) -> str:
    wake = _PREVIOUS.wake_scope("max(end_time)")
    possible = f"max(CASE WHEN {_PREVIOUS.wake_scope('end_time')} THEN 1 ELSE 0 END) = 1"
    old = wake if pg else wake.replace("d.", "derived_days.")
    new = f"(({wake}) OR ({possible}))"
    measured = "HAVING max(asleep) = 1 AND min(start_time)"
    if old not in sql or measured not in sql:
        raise RuntimeError("0063: the frozen sleep wake scope is missing")
    # The reader widens for any stage group at the edge, Awake-only included.
    sql = sql.replace(measured, "HAVING min(start_time)")
    return sql.replace(old, new if pg else new.replace("d.", "derived_days."))


def _replace_garmin_publication(sql: str, *, pg: bool) -> str:
    ref = "outcome" if pg else "NEW"
    source = f"{ref}.source_record_id"
    before = f" AND p.id < {ref}.id"
    if pg:
        before += " AND NOT EXISTS (SELECT 1 FROM incoming i WHERE i.id = p.id)"
    qualify = _PREVIOUS._BASE._public_sql if pg else str
    old_publication = _PREVIOUS._latest_projection(
        source, "CAST(p.raw_record_ids AS TEXT)", before=before
    )
    changes = f"CAST({ref}.raw_record_ids AS TEXT) IS DISTINCT FROM ({old_publication})"
    for _, kinds in _PREVIOUS.GARMIN_KINDS.values():
        prior = (
            _PREVIOUS._latest_projection(source, f"p.raw_record_ids ->> {kind!r}", before=before)
            for kind in kinds
        )
        old = " OR ".join(
            f"({ref}.raw_record_ids ->> {kind!r}) IS DISTINCT FROM\n              ({version})"
            for kind, version in zip(kinds, prior, strict=True)
        )
        sql = sql.replace(qualify(old), qualify(changes), 1)
    return sql


def _replace_late_garmin_input(sql: str, *, pg: bool) -> str:
    source = "n.source_record_id"
    integer = "bigint" if pg else "integer"
    qualify = _PREVIOUS._BASE._public_sql if pg else str
    for _, kinds in _PREVIOUS.GARMIN_KINDS.values():
        old = f"NEW.id IN ({_PREVIOUS._projected_inputs(kinds, source, integer)})"
        versions = []
        for kind in kinds:
            token = f"CAST(p.raw_record_ids -> {kind!r} AS TEXT)"
            spelling = f"CASE {token} WHEN '-0' THEN '0' ELSE {token} END"
            versions.append(f"SELECT ({_PREVIOUS._latest_projection(source, spelling)})")
        new = f"CAST(NEW.id AS TEXT) IN ({' UNION ALL '.join(versions)})"
        sql = sql.replace(qualify(old), qualify(new), 1)
    return sql


_SIDE = "google_summary_discordant_days"
_SIDE_INDEX = "ix_google_summary_discordant_type_day"
_CIVIL_FUNCTION = "healthos_google_summary_day"
_KINDS = "'daily-resting-heart-rate','daily-heart-rate-variability','daily-oxygen-saturation'"
_PAYLOAD_KEYS = (
    ("daily-resting-heart-rate", "dailyRestingHeartRate", "daily_resting_heart_rate"),
    (
        "daily-heart-rate-variability",
        "dailyHeartRateVariability",
        "daily_heart_rate_variability",
    ),
    ("daily-oxygen-saturation", "dailyOxygenSaturation", "daily_oxygen_saturation"),
)
_BATCH = 10_000
CIVIL_FUNCTION_DDL = (
    f"CREATE OR REPLACE FUNCTION public.{_CIVIL_FUNCTION}(payload jsonb) RETURNS text "
    f"LANGUAGE sql STABLE PARALLEL SAFE AS $civil$SELECT {_CIVIL.PG_CIVIL_SELECT}$civil$"
)


def _civil_payload(ref: str) -> str:
    arms = " ".join(
        f"WHEN '{kind}' THEN COALESCE({ref}.raw_json -> '{json_key}', "
        f"{ref}.raw_json -> '{payload_key}', {ref}.raw_json -> '{kind}')"
        for kind, json_key, payload_key in _PAYLOAD_KEYS
    )
    return f"CASE {ref}.data_type {arms} END"


def _civil_key(ref: str, *, pg: bool) -> str:
    if pg:
        return f"public.{_CIVIL_FUNCTION}({_civil_payload(ref)})"
    return f"google_summary_day(({_civil_payload(ref)}) -> 'date')"


def _utc_day(moment: str, *, pg: bool) -> str:
    if pg:
        return f"to_char(({moment}) AT TIME ZONE 'UTC', 'YYYY-MM-DD')"
    return f"substr({moment}, 1, 10)"


_SYNC_BODY = f"""
DECLARE
    civil text := {_civil_key("NEW", pg=True)};
BEGIN
    IF civil IS NOT NULL AND (NEW.source_start_time IS NULL
        OR {_utc_day("NEW.source_start_time", pg=True)} <> civil) THEN
        INSERT INTO public.{_SIDE} (raw_id, data_type, civil_day)
          VALUES (NEW.id, NEW.data_type, civil)
          ON CONFLICT (raw_id) DO UPDATE
            SET civil_day = EXCLUDED.civil_day, data_type = EXCLUDED.data_type;
    ELSE
        UPDATE public.{_SIDE} SET civil_day = NULL
          WHERE raw_id = NEW.id AND civil_day IS NOT NULL;
    END IF;
    RETURN NULL;
END
"""
_SYNC_CONDITIONS = {
    "google_summary_discordant_insert": ("INSERT", f"NEW.data_type IN ({_KINDS})"),
    "google_summary_discordant_update": (
        "UPDATE",
        f"NEW.data_type IN ({_KINDS}) AND (CAST(NEW.raw_json AS text) IS DISTINCT FROM "
        "CAST(OLD.raw_json AS text) OR NEW.source_start_time IS DISTINCT FROM "
        "OLD.source_start_time)",
    ),
}
_SYNC_PG_TRIGGERS = {
    name: (
        "raw_health_data",
        f"CREATE TRIGGER {name} AFTER {operation} ON raw_health_data FOR EACH ROW "
        f"WHEN ({condition}) EXECUTE FUNCTION healthos_{name}()",
    )
    for name, (operation, condition) in _SYNC_CONDITIONS.items()
}
_SYNC_PG_FUNCTIONS = {f"healthos_{name}": _SYNC_BODY for name in _SYNC_CONDITIONS}
_DISCORDANT = (
    "k.civil IS NOT NULL AND (NEW.source_start_time IS NULL "
    "OR substr(NEW.source_start_time, 1, 10) <> k.civil)"
)
_SYNC_KEY = f"(SELECT {_civil_key('NEW', pg=False)} AS civil) k"
_SYNC_TEST = {
    name: (
        "raw_health_data",
        f"CREATE TRIGGER {name} AFTER {operation} ON raw_health_data WHEN {condition} BEGIN "
        f"INSERT INTO {_SIDE} (raw_id, data_type, civil_day) "
        f"SELECT NEW.id, NEW.data_type, k.civil FROM {_SYNC_KEY} WHERE {_DISCORDANT} "
        "ON CONFLICT (raw_id) DO UPDATE SET civil_day = excluded.civil_day, "
        "data_type = excluded.data_type; "
        f"UPDATE {_SIDE} SET civil_day = NULL WHERE raw_id = NEW.id AND civil_day IS NOT NULL "
        f"AND NOT EXISTS (SELECT 1 FROM {_SYNC_KEY} WHERE {_DISCORDANT}); END",
    )
    for name, (operation, condition) in _SYNC_CONDITIONS.items()
}


# Civil arms: a Google daily summary's cached days are its payload's civil day and the UTC
# day of its start (mirrored by app/models/derived_invalidation.py, civil_statements).
_PLAIN_TRIGGERS = (
    "derived_raw_health_data_insert",
    "derived_raw_health_data_supersessions_insert",
    "derived_raw_source_devices_insert",
)
_SIGHTING_TRIGGERS = tuple(
    f"derived_raw_health_data_seen_{operation}" for operation in ("insert", "update", "delete")
)
_CIVIL_TRIGGERS = (
    *_PLAIN_TRIGGERS,
    "derived_raw_health_data_update",
    *(
        f"derived_{table}_{operation}"
        for table in ("heart_rate_variability", "oxygen_saturation", "resting_heart_rate")
        for operation in ("insert", "update", "delete")
    ),
)
_CIVIL_RELATIONS = (
    "derived_day_pending",
    "derived_days",
    _SIDE,
    "heart_rate_variability",
    "oxygen_saturation",
    "raw_health_data",
    "raw_health_data_seen",
    "raw_health_data_supersessions",
    "raw_source_devices",
    "resting_heart_rate",
)
_CIVIL_CHANGED = f"""NEW.data_type IN ({_KINDS}) AND (
      CAST(NEW.raw_json AS text) IS DISTINCT FROM CAST(OLD.raw_json AS text)
      OR NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
      OR NEW.source_start_time IS DISTINCT FROM OLD.source_start_time
      OR NEW.is_quarantined IS DISTINCT FROM OLD.is_quarantined
      OR NEW.source_deleted_at IS DISTINCT FROM OLD.source_deleted_at)"""
_CIVIL_HOLDER = f"""NEW.data_type IN ({_KINDS}) AND (
      NEW.is_quarantined IS DISTINCT FROM OLD.is_quarantined
      OR NEW.source_deleted_at IS DISTINCT FROM OLD.source_deleted_at)"""
_DAILY_TABLES = {
    "heart_rate_variability": "'daily-heart-rate-variability'",
    "oxygen_saturation": "'daily-oxygen-saturation'",
    "resting_heart_rate": "'daily-resting-heart-rate'",
}


def _civil_qualify(sql: str) -> str:
    relations = "|".join(sorted(_CIVIL_RELATIONS))
    return re.sub(rf"\b(FROM|JOIN|INTO|UPDATE) ({relations})\b", r"\1 public.\2", sql)


def _days_in(keys: str, *, pg: bool) -> str:
    civil = "CAST(k.civil AS date)" if pg else "k.civil"
    return f"d.day IN (SELECT {civil} FROM ({keys}) k WHERE k.civil IS NOT NULL)"


def _row_days(alias: str, source: str, *, pg: bool) -> str:
    return (
        f"SELECT {_civil_key(alias, pg=pg)} AS civil {source} UNION ALL "
        f"SELECT {_utc_day(alias + '.source_start_time', pg=pg)} {source}"
    )


# Every change of a daily summary's sighting input (raw time; side row created, changed,
# moved or removed) expires the summary's days for the selected reader, which ranks rivals by
# the later of the two times. No arm compares ranks with other rows: another open
# transaction's change to them is invisible here.
_SIGHTING_CHANGED = "NEW.last_seen_at IS DISTINCT FROM OLD.last_seen_at"


def _held(condition: str) -> str:
    return (
        "FROM raw_health_data h JOIN raw_health_data_supersessions s ON s.old_raw_id = h.id "
        f"WHERE s.new_raw_id = NEW.id AND h.data_type IN ({_KINDS}) AND ({condition})"
    )


def _raw_update_arm(*, pg: bool) -> str:
    keys = " UNION ALL ".join(
        (
            _row_days("OLD", f"WHERE {_CIVIL_CHANGED}", pg=pg),
            _row_days("NEW", f"WHERE {_CIVIL_CHANGED}", pg=pg),
            _row_days("h", _held(_CIVIL_HOLDER), pg=pg),
        )
    )
    sighting = (
        f"SELECT {_civil_key('NEW', pg=pg)} AS civil "
        f"WHERE NEW.data_type IN ({_KINDS}) AND {_SIGHTING_CHANGED}"
    )
    selected = _PREVIOUS.SELECTED_KEY
    return f"({_days_in(keys, pg=pg)} OR ({selected} AND {_days_in(sighting, pg=pg)}))"


def _raw_sighting_sql(sql: str, *, pg: bool) -> str:
    """The physical arm of the raw update: any sighting change, no rival comparison."""
    qualify = _PREVIOUS._BASE._public_sql if pg else str
    reorders = qualify(_PREVIOUS.raw_sighting_reorders(*_PREVIOUS._raw_update_arguments(pg)))
    # PostgreSQL: the physical scope and the inner fence condition; test engine: the scope.
    if sql.count(reorders) != (2 if pg else 1):
        raise RuntimeError("0063: unexpected raw sighting arm")
    sql = sql.replace(reorders, _SIGHTING_CHANGED)
    if not pg:
        return sql
    lock = f"    PERFORM pg_advisory_xact_lock_shared({_PREVIOUS.BUILD_LOCK});\n"
    nested = (
        f"{lock}    IF {_PREVIOUS.raw_evidence_changed()}\n"
        f"      OR (NEW.data_type IN ({_PREVIOUS.SUMMARY_TYPES}) AND {_SIGHTING_CHANGED}) THEN\n"
    )
    moved = qualify(_PREVIOUS.raw_rank_moved())
    if sql.count(moved) != 1 or sql.count(nested) != 1:
        raise RuntimeError("0063: unexpected raw sighting fence")
    sql = sql.replace(moved, _SIGHTING_CHANGED).replace(nested, lock)
    close = "ON CONFLICT DO NOTHING;\n    END IF;\n    END IF;"
    if sql.count(close) != 1:
        raise RuntimeError("0063: unexpected raw sighting block")
    return sql.replace(close, "ON CONFLICT DO NOTHING;\n    END IF;")


def _sighting_sql(name: str, sql: str, *, pg: bool) -> str:
    """A side sighting expires its summaries' civil and UTC days for the selected reader."""
    operation = name.rsplit("_", 1)[1].upper()
    ids = {"INSERT": "NEW.raw_id", "UPDATE": "OLD.raw_id, NEW.raw_id", "DELETE": "OLD.raw_id"}
    raw_id = "r.id = NEW.raw_id" if operation == "INSERT" else f"r.id IN ({ids[operation]})"
    rows = _row_days(
        "r", f"FROM raw_health_data r WHERE {raw_id} AND r.data_type IN ({_KINDS})", pg=pg
    )
    where = f"{_PREVIOUS.SELECTED_KEY} AND ({_days_in(rows, pg=pg)})"
    if pg:
        head, rest = sql.split("FROM public.derived_days d WHERE ", 1)
        _, tail = rest.split("\n      ON CONFLICT DO NOTHING;", 1)
        where = _civil_qualify(where)
        return (
            f"{head}FROM public.derived_days d WHERE {where}\n      ON CONFLICT DO NOTHING;{tail}"
        )
    head, rest = sql.split(" SET revision = revision + 1 WHERE ", 1)
    if not rest.endswith("; END"):
        raise RuntimeError(f"0063: unexpected sighting trigger {name}")
    where = re.sub(r"\bd\.", "derived_days.", where)
    return f"{head} SET revision = revision + 1 WHERE {where}; END"


def _civil_arm(name: str, *, pg: bool) -> str:
    if name == "derived_raw_health_data_insert":
        keys = (
            f"{_row_days('NEW', f'WHERE NEW.data_type IN ({_KINDS})', pg=pg)} "
            f"UNION ALL {_row_days('h', _held('TRUE'), pg=pg)}"
        )
    elif name == "derived_raw_health_data_supersessions_insert":
        keys = _row_days(
            "r",
            "FROM raw_health_data r WHERE r.id IN (NEW.old_raw_id, NEW.new_raw_id) "
            f"AND r.data_type IN ({_KINDS})",
            pg=pg,
        )
    elif name == "derived_raw_source_devices_insert":
        # Both ends' civil days; the held row's UTC day is the existing physical arm's.
        keys = (
            f"SELECT {_civil_key('r', pg=pg)} AS civil FROM raw_health_data r "
            "JOIN raw_health_data_supersessions s ON r.id IN (s.old_raw_id, s.new_raw_id) "
            "WHERE s.data_type = NEW.data_type "
            "AND (s.old_fingerprint = NEW.fingerprint OR s.new_fingerprint = NEW.fingerprint) "
            f"AND r.data_type IN ({_KINDS})"
        )
    elif name == "derived_raw_health_data_update":
        return _raw_update_arm(pg=pg)
    else:
        table, operation = name.removeprefix("derived_").rsplit("_", 1)
        refs = {"insert": ("NEW",), "update": ("OLD", "NEW"), "delete": ("OLD",)}[operation]
        keys = " UNION ALL ".join(
            _row_days(
                "r",
                f"FROM raw_health_data r WHERE r.google_data_point_id = "
                f"{ref}.google_data_point_id AND r.data_type = {_DAILY_TABLES[table]}",
                pg=pg,
            )
            for ref in refs
        )
    return _days_in(keys, pg=pg)


def _pending_insert(arm: str) -> str:
    return (
        "    INSERT INTO public.derived_day_pending (xact, day, timezone, method)\n"
        "      SELECT pg_current_xact_id()::text::bigint, d.day, d.timezone, d.method\n"
        f"      FROM public.derived_days d WHERE {arm}\n"
        "      ON CONFLICT DO NOTHING;"
    )


def _civil_sql(name: str, sql: str, *, pg: bool) -> str:
    arm = _civil_arm(name, pg=pg)
    if not pg:
        if sql.count("; END") != 1 or not sql.endswith("; END"):
            raise RuntimeError(f"0063: unexpected trigger body for {name}")
        arm = re.sub(r"\bd\.", "derived_days.", arm)
        return f"{sql.removesuffix('; END')} OR ({arm}); END"
    block = _pending_insert(arm)
    if name == "derived_raw_health_data_update":
        block = (
            f"    IF ({_CIVIL_CHANGED}) OR (NEW.data_type IN ({_KINDS}) "
            f"AND {_SIGHTING_CHANGED}) THEN\n"
            f"    PERFORM pg_advisory_xact_lock_shared({_PREVIOUS.BUILD_LOCK});\n"
            f"{block}\n    END IF;"
        )
    anchor = "\n    RETURN NULL;\nEND"
    if sql.count(anchor) != 1:
        raise RuntimeError(f"0063: expected one final RETURN in {name}")
    head, _, tail = sql.rpartition(anchor)
    return f"{head}\n{_civil_qualify(block)}{anchor}{tail}"


_DEVICE_LINK = "(s.old_fingerprint = NEW.fingerprint OR s.new_fingerprint = NEW.fingerprint)"


def _device_links(sql: str) -> str:
    # An equal-fingerprint link is in force whatever a device decision says.
    if sql.count(_DEVICE_LINK) != 2:
        raise RuntimeError("0063: unexpected device decision trigger")
    return sql.replace(
        _DEVICE_LINK, f"{_DEVICE_LINK} AND s.old_fingerprint IS DISTINCT FROM s.new_fingerprint"
    )


# The fence argument holds only for fresh statement snapshots: every writer that takes the
# shared fence first refuses a fixed transaction snapshot (PostgreSQL only).
_SHARED_FENCE = f"PERFORM pg_advisory_xact_lock_shared({_PREVIOUS.BUILD_LOCK});"
_FRESH_SNAPSHOT_FENCE = f"""IF pg_catalog.current_setting('transaction_isolation')
       NOT IN ('read committed', 'read uncommitted') THEN
        RAISE EXCEPTION USING ERRCODE = '25000', MESSAGE =
            'derived day inputs are written under read committed only (this transaction: '
            || pg_catalog.current_setting('transaction_isolation') || ')';
    END IF;
    {_SHARED_FENCE}"""


def _new_sql(name: str, sql: str, *, pg: bool = False) -> str:
    if name.endswith("derived_apple_raw_records_insert"):
        sql = _replace_apple_effect(sql, pg=pg)
    if name.endswith(
        (
            "derived_sleep_sessions_insert",
            "derived_sleep_sessions_update",
            "derived_sleep_sessions_delete",
        )
    ):
        sql = _widen_any_stage(sql, pg=pg)
    if name.endswith("derived_garmin_daily_projections_insert"):
        sql = _replace_garmin_publication(sql, pg=pg)
    if name.endswith("derived_garmin_raw_records_insert"):
        sql = _replace_late_garmin_input(sql, pg=pg)
    if name.endswith("derived_raw_health_data_update"):
        sql = _raw_sighting_sql(sql, pg=pg)
    if name.removeprefix("healthos_") in _SIGHTING_TRIGGERS:
        sql = _sighting_sql(name.removeprefix("healthos_"), sql, pg=pg)
    if name.removeprefix("healthos_") in _CIVIL_TRIGGERS:
        sql = _civil_sql(name.removeprefix("healthos_"), sql, pg=pg)
    if pg:
        if _SHARED_FENCE not in sql:
            raise RuntimeError(f"0063: {name} takes no shared fence")
        sql = sql.replace(_SHARED_FENCE, _FRESH_SNAPSHOT_FENCE)
    if name.endswith("derived_raw_source_devices_insert"):
        sql = _device_links(sql)
    if pg:
        # Garmin day keys in explicit ISO: the cast follows the writer's DateStyle.
        sql = sql.replace("CAST(d.day AS TEXT)", "to_char(d.day, 'YYYY-MM-DD')")
    return sql.replace(_OLD_PREFIX, _NEW_PREFIX)


# The merged 0059 inventories include definitions first installed by 0058.
# Only change objects whose SQL depends on the selected method.
_TEST_BEFORE = {
    **{
        name: (table, sql)
        for name, (table, sql) in _PREVIOUS.IMMEDIATE_TRIGGERS.items()
        if _OLD_PREFIX in sql
    },
    **{name: _PREVIOUS.SQLITE_TRIGGER_SQL[name] for name in _PLAIN_TRIGGERS},
}
_TEST_AFTER = {name: (table, _new_sql(name, sql)) for name, (table, sql) in _TEST_BEFORE.items()}
IMMEDIATE_TRIGGERS = {**_PREVIOUS.IMMEDIATE_TRIGGERS, **_TEST_AFTER, **_SYNC_TEST}
SQLITE_TRIGGER_SQL = {**_PREVIOUS.SQLITE_TRIGGER_SQL, **_TEST_AFTER, **_SYNC_TEST}
configure_sqlite = _PREVIOUS.configure_sqlite

_PG_BEFORE = {
    **{name: body for name, body in _PREVIOUS.PG_FUNCTIONS.items() if _OLD_PREFIX in body},
    # Their trigger definitions stay; only the function bodies gain the civil arm.
    **{
        f"healthos_{name}": _PREVIOUS._BASE._DEFERRED.FUNCTION_BODIES[f"healthos_{name}"]
        for name in _PLAIN_TRIGGERS
    },
}
_PG_AFTER = {name: _new_sql(name, body, pg=True) for name, body in _PG_BEFORE.items()}
PG_FUNCTIONS = {**_PREVIOUS.PG_FUNCTIONS, **_PG_AFTER, **_SYNC_PG_FUNCTIONS}
PG_TRIGGERS = {**_PREVIOUS.PG_TRIGGERS, **_SYNC_PG_TRIGGERS}
_PG_REPLACED = {
    name: definition
    for name, definition in _PREVIOUS.PG_TRIGGERS.items()
    if f"healthos_{name}" in _PG_BEFORE
}
_LOCKED_TABLES = tuple(
    sorted(
        {
            _PENDING,
            "derived_days",
            "raw_health_data_supersessions",
            "raw_source_devices",
            *(t for t, _ in _PG_REPLACED.values()),
        }
    )
)


_ISOLATION = "pg_catalog.current_setting('transaction_isolation')"
_ISOLATION_REFUSAL = (
    f"{revision} runs under read committed only (this transaction: ",
    "): set default_transaction_isolation to read committed for the migrating login "
    "(server, database or role) and run it again",
)


def _refuse_fixed_snapshot() -> None:
    """Before any change: a transaction snapshot fixed when the stamp was read, before the
    locks below, would hide a summary committed in between from the backfill (PostgreSQL)."""
    accepted = "('read committed', 'read uncommitted')"
    if op.get_context().as_sql:
        op.execute(
            f"DO $$ BEGIN IF {_ISOLATION} NOT IN {accepted} THEN "
            f"RAISE EXCEPTION USING ERRCODE = '25000', MESSAGE = '{_ISOLATION_REFUSAL[0]}' "
            f"|| {_ISOLATION} || '{_ISOLATION_REFUSAL[1]}'; END IF; END; $$"
        )
        return
    level = op.get_bind().scalar(sa.text(f"SELECT {_ISOLATION}"))
    if level not in ("read committed", "read uncommitted"):
        raise RuntimeError(f"{_ISOLATION_REFUSAL[0]}{level}{_ISOLATION_REFUSAL[1]}")


def _check_pending(pg: bool) -> None:
    table = f"public.{_PENDING}" if pg else _PENDING
    count = f"SELECT count(*) FROM {table}"
    if op.get_context().as_sql:
        if not pg:
            raise RuntimeError(f"{_PENDING} must be checked before an online migration")
        op.execute(
            f"DO $$ BEGIN IF ({count}) <> 0 THEN "
            f"RAISE EXCEPTION '{_PENDING} is not empty; {_PENDING_GUIDANCE}'; END IF; END; $$"
        )
        return
    pending = op.get_bind().scalar(sa.text(count))
    if pending:
        raise RuntimeError(f"{_PENDING} holds {pending} row(s); {_PENDING_GUIDANCE}")


def _discordant_insert(where: str, *, pg: bool) -> str:
    qualify = "public." if pg else ""
    return (
        f"INSERT INTO {qualify}{_SIDE} (raw_id, data_type, civil_day) "
        "SELECT b.id, b.data_type, b.civil FROM (SELECT r.id, r.data_type, r.source_start_time, "
        f"{_civil_key('r', pg=pg)} AS civil FROM {qualify}raw_health_data r WHERE {where}) b "
        "WHERE b.civil IS NOT NULL AND (b.source_start_time IS NULL "
        f"OR {_utc_day('b.source_start_time', pg=pg)} <> b.civil)"
    )


def _backfill(pg: bool) -> None:
    """Index every discordant summary, per type in raw-ID order, under the held locks."""
    if op.get_context().as_sql:
        op.execute(_discordant_insert(f"r.data_type IN ({_KINDS})", pg=pg))
        return
    bind = op.get_bind()
    raw = "public.raw_health_data" if pg else "raw_health_data"
    for kind, _, _ in _PAYLOAD_KEYS:
        last = None
        while True:
            lower = "" if last is None else " AND id > :last"
            parameters = {"kind": kind, "last": last}
            upto = bind.scalar(
                sa.text(
                    # The batch's last id (PostgreSQL has no max() over uuid).
                    f"SELECT id FROM (SELECT id FROM {raw} WHERE data_type = :kind{lower} "
                    f"ORDER BY id LIMIT {_BATCH}) batch ORDER BY id DESC LIMIT 1"
                ),
                parameters,
            )
            if upto is None:
                break
            started = time.monotonic()
            where = f"r.data_type = :kind{lower.replace(' id ', ' r.id ')} AND r.id <= :upto"
            written = bind.execute(
                sa.text(_discordant_insert(where, pg=pg)), {**parameters, "upto": upto}
            ).rowcount
            scanned = bind.scalar(
                sa.text(f"SELECT count(*) FROM {raw} r WHERE {where}"),
                {**parameters, "upto": upto},
            )
            print(
                f"{revision}: {kind}: {scanned} rows read, {written} discordant, "
                f"{time.monotonic() - started:.1f}s"
            )
            last = upto


def _install_index(pg: bool) -> None:
    if pg:
        op.execute(sa.DDL(CIVIL_FUNCTION_DDL))
    op.create_table(
        _SIDE,
        sa.Column("raw_id", sa.Uuid(), sa.ForeignKey("raw_health_data.id"), nullable=False),
        sa.Column("data_type", sa.String(128), nullable=False),
        sa.Column("civil_day", sa.String(10), nullable=True),
        sa.PrimaryKeyConstraint("raw_id"),
    )
    if pg:
        _PREVIOUS._BASE._replace_pg(_SYNC_PG_FUNCTIONS, _SYNC_PG_TRIGGERS)
    else:
        for _, sql in _SYNC_TEST.values():
            op.execute(sa.DDL(sql))
    _backfill(pg)
    op.create_index(_SIDE_INDEX, _SIDE, ["data_type", "civil_day", "raw_id"])


def _remove_index(pg: bool) -> None:
    for name in _SYNC_CONDITIONS:
        op.execute(
            f"DROP TRIGGER {name} ON public.raw_health_data" if pg else f"DROP TRIGGER {name}"
        )
        if pg:
            op.execute(f"DROP FUNCTION public.healthos_{name}()")
    op.drop_index(_SIDE_INDEX, table_name=_SIDE)
    op.drop_table(_SIDE)
    if pg:
        op.execute(f"DROP FUNCTION public.{_CIVIL_FUNCTION}(jsonb)")


def _transition(*, forward: bool) -> None:
    pg = op.get_context().dialect.name == "postgresql"
    if pg:
        _refuse_fixed_snapshot()
        # The stamp first: Alembic's final revision bump updates its row, so a locking read
        # of it must refuse the attempt here rather than make that last statement wait while
        # every writer below is excluded.
        context = op.get_context()
        stamp = f"{context.version_table_schema or 'public'}.{context.version_table}"
        op.execute(f"LOCK TABLE {stamp} IN EXCLUSIVE MODE NOWAIT")
        tables = _LOCKED_TABLES if forward else tuple(sorted({*_LOCKED_TABLES, _SIDE}))
        for table in tables:
            # A locking read on a returning day must conflict before any row update, and one
            # on a raw parent before the backfill's foreign-key check could wait on that row:
            # EXCLUSIVE refuses ROW SHARE holders at once and still admits plain reads.
            mode = (
                "EXCLUSIVE"
                if table in ("derived_days", "raw_health_data")
                else "SHARE ROW EXCLUSIVE"
            )
            if not forward and table in (_SIDE, "raw_health_data"):
                mode = "ACCESS EXCLUSIVE"
            op.execute(f"LOCK TABLE public.{table} IN {mode} MODE NOWAIT")
    elif not op.get_context().as_sql:
        bind = op.get_bind()
        if not bind.connection.driver_connection.in_transaction:
            bind.exec_driver_sql("BEGIN IMMEDIATE")
    _check_pending(pg)
    if forward:
        _install_index(pg)
    if pg:
        _PREVIOUS._BASE._replace_pg(_PG_AFTER if forward else _PG_BEFORE, _PG_REPLACED)
    else:
        definitions = _TEST_AFTER if forward else _TEST_BEFORE
        for name, (_, sql) in definitions.items():
            op.execute(f"DROP TRIGGER {name}")
            op.execute(sa.DDL(sql))
    if not forward:
        _remove_index(pg)
    table = "public.derived_days" if pg else "derived_days"
    canonical, prefix = (
        ("source-daily/14", _NEW_PREFIX) if forward else ("source-daily/12", _OLD_PREFIX)
    )
    # Past both counters: a stored built_revision ahead of revision cannot make the
    # returning day current, after this run or a later one.
    highest = "greatest" if pg else "max"
    op.execute(
        f"UPDATE {table} AS d SET revision = {highest}(revision, built_revision) + 1 "
        f"WHERE d.method = '{canonical}' OR substr(d.method, 1, 16) = '{prefix}'"
    )


def upgrade() -> None:
    _transition(forward=True)


def downgrade() -> None:
    _transition(forward=False)
