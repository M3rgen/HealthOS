"""Invalidate keyed selected days from direct archives, choices and sightings.

Keep the previous method predicates and the transaction-keyed ordered drain.
This frozen DDL is mirrored by app/models/derived_invalidation.py.
"""

import re
import time
from collections.abc import Iterable
from contextlib import suppress
from datetime import UTC, date, datetime
from datetime import time as wall_time
from importlib import import_module
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import sqlalchemy as sa
from alembic import context, op

revision = "20261204_0058_selected_dirty"
down_revision = "20261203_0057_plugin_read_src"
branch_labels = None
depends_on = None

_IMMEDIATE = import_module("migrations.versions.20261025_0018_derived_days")
_DEFERRED = import_module("migrations.versions.20261108_0028_deferred_derived_invalidation")
_COUNTED = import_module("migrations.versions.20261024_0013_counted_views")
SPECS = _DEFERRED.SPECS
DAILY = _DEFERRED.DAILY
DAILY_TABLE_TYPES = _DEFERRED.DAILY_TABLE_TYPES
GARMIN = _DEFERRED.GARMIN
PENDING_TABLE = _DEFERRED.PENDING_TABLE
DRAIN_FUNCTION = _DEFERRED.DRAIN_FUNCTION
DRAIN_BODY = _DEFERRED.DRAIN_BODY
BUILD_LOCK = _DEFERRED.BUILD_LOCK


# The selected cache uses the archive's reader date, not just the normalized timestamp.
# Keep the old tests for every other method (including each engine's existing predicate).
SELECTED_KEY = "substr(d.method, 1, 16) = 'source-daily/13:'"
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
GARMIN_KINDS = {
    "steps": ("steps", ("steps",)),
    "sleep_sessions": ("sleep", ("sleep", "sleep-summaries")),
    "resting_heart_rate": ("resting-heart-rate", ("daily-summaries", "heart-rate")),
    "heart_rate_variability": ("hrv", ("hrv-summaries", "hrv")),
    "oxygen_saturation": ("spo2", ("spo2",)),
}
APPLE_TYPES = {
    "steps": ("HKQuantityTypeIdentifierStepCount", "StepCount", "step_count"),
    "sleep_sessions": ("HKCategoryTypeIdentifierSleepAnalysis", "SleepAnalysis", "sleep_analysis"),
    "resting_heart_rate": (
        "HKQuantityTypeIdentifierRestingHeartRate",
        "RestingHeartRate",
        "resting_heart_rate",
    ),
    "heart_rate_variability": (
        "HKQuantityTypeIdentifierHeartRateVariabilitySDNN",
        "HeartRateVariabilitySDNN",
        "heart_rate_variability",
    ),
    "oxygen_saturation": (
        "HKQuantityTypeIdentifierOxygenSaturation",
        "OxygenSaturation",
        "blood_oxygen_saturation",
    ),
}
EXTRA_OPERATIONS = {
    "apple_raw_records": ("INSERT",),
    "garmin_daily_projections": ("INSERT",),
    "garmin_raw_records": ("INSERT",),
    "garmin_record_observations": ("INSERT",),
    "raw_health_data_seen": ("INSERT", "UPDATE"),
    "sleep_main_choice_events": ("INSERT",),
}


def _in(column: str, values: Iterable[str]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def _wake(moment: str) -> str:
    return f"{moment} >= d.window_start AND {moment} < d.window_stop"


def _civil(moment: str) -> str:
    return f"{moment} >= d.civil_start AND {moment} < d.civil_stop"


def _garmin_day(table: str, ref: str) -> str:
    if table == "sleep_sessions":
        return _wake(f"{ref}.end_time")
    length = len(GARMIN_KINDS[table][0]) + 1
    return f"substr({ref}.source_record_id, {length + 1}, 10) = CAST(d.day AS TEXT)"


def _suffix(column: str, suffix: str) -> str:
    return f"substr({column}, length({column}) - {len(suffix) - 1}) = '{suffix}'"


def _shift(moment: str, amount: str, pg: bool) -> str:
    if pg:
        return f"({moment} + INTERVAL '{amount}')"
    return f"julianday({moment}, '{amount}')"


def _stamp(moment: str, pg: bool) -> str:
    return moment if pg else f"julianday({moment})"


def _step_margin(ref: str, pg: bool) -> str:
    start = _stamp(f"{ref}.start_time", pg)
    return (
        f"{start} >= {_shift('d.window_start', '-48 hours', pg)}"
        f" AND {start} < {_shift('d.window_stop', '+48 hours', pg)}"
    )


def _timed_overlap(start: str, end: str) -> str:
    return f"""({start} < d.window_stop AND (
      {end} > d.window_start OR ({start} = {end} AND {end} >= d.window_start)))"""


def _hae_metadata(ref: str, extra: str = "") -> str:
    prefix = "apple:hae:hae-metric:"
    return f"""SELECT m.id FROM apple_raw_records m
      WHERE m.channel = 'hae' AND m.kind = 'hae-metric'
        AND substr({ref}.google_data_point_id, 1, {len(prefix)}) = '{prefix}'
        AND m.key = substr({ref}.google_data_point_id, {len(prefix) + 1}){extra}
      ORDER BY m.id DESC LIMIT 1"""


def _step_daily(metadata: str) -> str:
    label = f"COALESCE(lower(trim({metadata}.body ->> 'aggregation')), '')"
    return f"({label} = 'daily' OR replace({label}, 'day', '') <> {label})"


def _step_zone(pg: bool) -> str:
    primary = "(body -> 'point') ->> 'timeZone'"
    alternate = "(body -> 'point') ->> 'timezone'"
    if not pg:
        return f"healthos_apple_step_zone({primary}, {alternate})"
    return f"""(SELECT name FROM pg_catalog.pg_timezone_names
      WHERE name IN ({primary}, {alternate}) AND name NOT IN ('localtime', 'posixrules')
      ORDER BY CASE WHEN name = {primary} THEN 0 ELSE 1 END LIMIT 1)"""


def _step_offset(ref: str) -> str:
    return f"COALESCE({ref}.source_timezone, '+00:00')"


def _local_day(moment: str, zone: str, offset: str, pg: bool) -> str:
    if pg:
        return f"""CAST(CASE WHEN {zone} IS NOT NULL THEN {moment} AT TIME ZONE {zone}
          ELSE ({moment} AT TIME ZONE 'UTC') + CAST({offset} AS interval) END AS date)"""
    return f"healthos_apple_step_day({moment}, COALESCE({zone}, {offset}))"


def _step_midnight(day: str, clock: str, pg: bool, *, fixed_zone: bool = False) -> str:
    if not pg:
        return f"healthos_apple_step_midnight({day}, {clock})"
    midnight = f"CAST({day} AS timestamp)"
    if not fixed_zone:
        return f"(({midnight} - CAST({clock} AS interval)) AT TIME ZONE 'UTC')"
    instant = f"({midnight} AT TIME ZONE {clock})"
    previous = f"({midnight} - INTERVAL '1 day')"
    offset = f"(({previous} AT TIME ZONE 'UTC') AT TIME ZONE {clock}) - {previous}"
    earlier = f"(({midnight} - ({offset})) AT TIME ZONE 'UTC')"
    # At a repeated midnight the reader uses fold=0, the earlier instant.
    return f"""CASE WHEN ({earlier} AT TIME ZONE {clock}) = {midnight}
      THEN LEAST({instant}, {earlier}) ELSE {instant} END"""


def _step_inputs(ref: str) -> str:
    return f"""{ref}.start_time, {ref}.end_time, {ref}.device, {ref}.source_timezone,
      {ref}.source_record_id, m.body, m.start_time AS raw_start, {_step_daily("m")} AS daily"""


def _step_dates(pg: bool) -> str:
    offset = _step_offset("b")
    day = _local_day("COALESCE(b.raw_start, b.start_time)", "b.zone", offset, pg)
    return f"""step_zones AS (
      SELECT *, CASE WHEN daily THEN {_step_zone(pg)} END AS zone FROM step_inputs),
    step_dates AS {"MATERIALIZED " if pg else ""}(
      SELECT b.*, CASE WHEN daily THEN {day} END AS source_day FROM step_zones b
      WHERE b.end_time >= b.start_time)"""


def _step_offset_mask(pg: bool) -> str:
    day = "b.source_day"
    following = f"({day} + 1)" if pg else f"date({day}, '+1 day')"
    offset = _step_offset("t")
    left = _step_midnight(day, offset, pg)
    right = _step_midnight(following, offset, pg)
    # Both the projection and sender devices must agree, just as in step_days.
    return f"""EXISTS (SELECT 1 FROM steps t
      LEFT JOIN apple_raw_records m ON m.id = ({_hae_metadata("t")})
      WHERE t.provider = 'APPLE' AND NOT t.is_quarantined
        AND substr(t.source_record_id, 1, 4) = 'hae:'
        AND t.device IS NOT DISTINCT FROM b.device
        AND ((m.body -> 'point') ->> 'device') IS NOT DISTINCT FROM
            ((b.body -> 'point') ->> 'device')
        AND NOT {_step_daily("m")} AND t.end_time >= t.start_time
        AND {_timed_overlap("t.start_time", "t.end_time")}
        AND {left} < d.window_stop AND {right} > d.window_start
        AND t.start_time < {right} AND (
          t.end_time > {left} OR (t.end_time = t.start_time AND t.end_time >= {left})))"""


def _step_affects(pg: bool) -> str:
    day = "b.source_day"
    following = f"({day} + 1)" if pg else f"date({day}, '+1 day')"
    left = _step_midnight(day, "b.zone", pg, fixed_zone=True)
    right = _step_midnight(following, "b.zone", pg, fixed_zone=True)
    return f"""(CASE WHEN NOT b.daily THEN {_timed_overlap("b.start_time", "b.end_time")}
      WHEN NOT ({_step_margin("b", pg)}) THEN FALSE
      WHEN b.zone IS NOT NULL THEN ({left}) < d.window_stop AND ({right}) > d.window_start
      ELSE {day} = d.day OR (
        substr(b.source_record_id, 1, 4) = 'hae:' AND {_step_offset_mask(pg)})
      END)"""


def _apple_steps(ref: str, pg: bool, *, raw_insert: bool = False) -> str:
    latest = _hae_metadata(ref)
    prior = _hae_metadata(ref, " AND m.id <> NEW.id")
    versions = f"SELECT ({latest}) AS id"
    if raw_insert:
        versions += f" UNION SELECT ({prior})"
    return f"""EXISTS (WITH step_inputs AS (
      SELECT {_step_inputs(ref)}
      FROM ({versions}) v LEFT JOIN apple_raw_records m ON m.id = v.id),
      {_step_dates(pg)}
      SELECT 1 FROM step_dates b WHERE {_step_affects(pg)})"""


def _staged(ref: str) -> str:
    return (
        "("
        + " OR ".join(
            _suffix(f"{ref}.source_record_id", f":{stage}")
            for stage in ("core", "deep", "rem", "asleep", "awake")
        )
        + ")"
    )


def _stage_gap(moment: str, edge: str, pg: bool, *, after: bool = False) -> str:
    amount, compare = ("-1 hour", ">") if after else ("+1 hour", "<")
    if pg:
        return f"{moment} {compare} {_shift(edge, amount, pg)}"
    # Shift whole seconds, then reattach the stored fraction without rounding.
    wall = f"datetime(substr({edge}, 1, 19), '{amount}')"
    return f"""{_test_stamp(moment)} {compare}
      {wall} || '.' || substr(substr({edge}, 21, 6) || '000000', 1, 6)"""


def _test_stamp(moment: str) -> str:
    return f"substr({moment}, 1, 19) || '.' || substr(substr({moment}, 21, 6) || '000000', 1, 6)"


def _stage_join(pg: bool) -> str:
    return f"""{_stage_gap("piece.start_time", "c.e", pg)}
      AND {_stage_gap("piece.end_time", "c.s", pg, after=True)}
      AND piece.provider = 'APPLE' AND NOT piece.is_quarantined
      AND piece.end_time > piece.start_time AND {_staged("piece")}"""


def _apple_sleep(ref: str, pg: bool) -> str:
    # A stage can join or split a session across midnight. Follow stages in the
    # same channel/device and include their potential wake days in either state.
    return f"""({_wake(f"{ref}.end_time")} OR (
        {_staged(ref)} AND EXISTS (
          WITH RECURSIVE connected(s, e) AS (
            VALUES ({ref}.start_time, {ref}.end_time)
            UNION
            SELECT piece.start_time, piece.end_time FROM connected c JOIN sleep_sessions piece
              ON {_stage_join(pg)} AND piece.device IS NOT DISTINCT FROM {ref}.device
              AND substr(piece.source_record_id, 1, 3) = substr({ref}.source_record_id, 1, 3))
          SELECT 1 FROM connected WHERE {_wake("e")})))"""


def _apple_day(table: str, ref: str, pg: bool) -> str:
    if table == "steps":
        return _apple_steps(ref, pg)
    if table == "sleep_sessions":
        return _apple_sleep(ref, pg)
    return _wake(f"{ref}.timestamp")


def _version_wake(ref: str) -> str:
    # Without a published outcome, INSERT/DELETE of v2 hides/restores v1.
    key = f"{ref}.google_data_point_id"
    return f"""({_garmin_day("sleep_sessions", ref)} OR (
        {_suffix(key, ":v2")} AND EXISTS (
          SELECT 1 FROM sleep_sessions n
          WHERE n.google_data_point_id = substr({key}, 1, length({key}) - 3)
            AND n.provider = {ref}.provider AND NOT n.is_quarantined
            AND {_wake("n.end_time")})))"""


def _normalized_selected(table: str, ref: str, pg: bool) -> str:
    old = SPECS[table][2](ref)
    kind = GARMIN_KINDS[table][0]
    direct = (
        _version_wake(ref)
        if table == "sleep_sessions"
        else f"substr({ref}.source_record_id, 1, {len(kind) + 1}) = '{kind}:'"
        f" AND {_garmin_day(table, ref)}"
    )
    return f"""(CASE
        WHEN {ref}.provider = 'APPLE' THEN ({_apple_day(table, ref, pg)})
        WHEN {ref}.provider IN ('GARMIN', 'DEMO') THEN ({direct})
        ELSE ({old})
      END)"""


def _apple_projection(raw: str) -> str:
    key = f"('apple:' || {raw}.channel || ':' || {raw}.kind || ':' || {raw}.key)"
    return f"""{key} = n.google_data_point_id
      AND n.provider = 'APPLE' AND NOT n.is_quarantined"""


def _apple_raw_selected(*, matching_projection_only: bool = False) -> str:
    arms = []
    for table, types in APPLE_TYPES.items():
        kind = " OR ".join(f"NEW.type = {value!r}" for value in types)
        predicate = _apple_projection("NEW")
        if not matching_projection_only:
            affected = (
                _apple_steps("n", pg=False, raw_insert=True)
                if table == "steps"
                else _apple_day(table, "n", pg=False)
            )
            predicate += f" AND {affected}"
        arms.append(f"WHEN {kind} THEN EXISTS (SELECT 1 FROM {table} n WHERE {predicate})")
    return "CASE " + " ".join(arms) + " ELSE FALSE END"


def _apple_statement_sources() -> str:
    sources = {}
    for table, types in APPLE_TYPES.items():
        columns = {
            "steps": "n.start_time, n.end_time, n.device, n.source_timezone, "
            "n.source_record_id, n.google_data_point_id",
            "sleep_sessions": "n.start_time, n.end_time, n.device, n.source_record_id",
        }.get(table, "n.timestamp")
        sources[table] = f"""SELECT DISTINCT {columns} FROM incoming r
          JOIN {table} n ON {_apple_projection("r")} WHERE {_in("r.type", types)}"""
    latest = _hae_metadata("n")
    prior = _hae_metadata("n", " AND m.id NOT IN (SELECT id FROM incoming)")
    scalars = " UNION ".join(
        source for table, source in sources.items() if table not in ("steps", "sleep_sessions")
    )
    return f"""WITH RECURSIVE matched_sleep AS MATERIALIZED ({sources["sleep_sessions"]}),
      connected(s, e, device, channel) AS (
        SELECT n.start_time, n.end_time, n.device, substr(n.source_record_id, 1, 3)
        FROM matched_sleep n WHERE {_staged("n")}
        UNION
        SELECT piece.start_time, piece.end_time, c.device, c.channel
        FROM connected c JOIN sleep_sessions piece ON {_stage_join(pg=True)}
          AND piece.device IS NOT DISTINCT FROM c.device
          AND substr(piece.source_record_id, 1, 3) = c.channel),
      wake_days(e) AS MATERIALIZED (
        {scalars} UNION SELECT end_time FROM matched_sleep UNION SELECT e FROM connected),
      step_inputs AS (
        SELECT {_step_inputs("n")}
        FROM ({sources["steps"]}) n
        CROSS JOIN LATERAL (SELECT ({latest}) AS id UNION SELECT ({prior})) v
        LEFT JOIN apple_raw_records m ON m.id = v.id),
      {_step_dates(pg=True)}"""


def _apple_type(raw: str) -> str:
    return _in(f"{raw}.type", (kind for types in APPLE_TYPES.values() for kind in types))


def _apple_statement_body() -> str:
    return _public_sql(f"""
BEGIN
    IF NOT EXISTS (SELECT 1 FROM incoming r WHERE {_apple_type("r")}) THEN
        RETURN NULL;
    END IF;
    PERFORM pg_advisory_xact_lock_shared({BUILD_LOCK});
    {_apple_statement_sources()}
    INSERT INTO {PENDING_TABLE} (xact, day, timezone, method)
      SELECT pg_current_xact_id()::text::bigint, d.day, d.timezone, d.method
      FROM derived_days d
      WHERE (EXISTS (SELECT 1 FROM wake_days) OR EXISTS (SELECT 1 FROM step_dates))
        AND {SELECTED_KEY} AND (
        EXISTS (SELECT 1 FROM wake_days WHERE {_wake("e")})
        OR EXISTS (SELECT 1 FROM step_dates b WHERE {_step_affects(pg=True)}))
      ON CONFLICT DO NOTHING;
    RETURN NULL;
END
""")


def _projection_selected() -> str:
    key = "NEW.source_record_id"
    prior = f"""SELECT p.normalized_key FROM garmin_daily_projections p
          WHERE p.source_record_id = {key} AND p.id < NEW.id ORDER BY p.id DESC LIMIT 1"""
    first = f"""NOT EXISTS (SELECT 1 FROM garmin_daily_projections p
          WHERE p.source_record_id = {key} AND p.id < NEW.id)"""
    return " OR ".join(
        f"""(substr({key}, 1, {len(kind) + 1}) = '{kind}:' AND EXISTS (
          SELECT 1 FROM {table} n WHERE n.provider = 'GARMIN' AND NOT n.is_quarantined
            AND n.google_data_point_id IN (NEW.normalized_key, ({prior}))
            AND {_garmin_day(table, "n")}
          UNION ALL
          SELECT 1 FROM {table} n WHERE {first}
            AND n.provider = 'GARMIN' AND NOT n.is_quarantined
            AND n.source_record_id = {key} AND {_garmin_day(table, "n")}))"""
        for table, (kind, _) in GARMIN_KINDS.items()
    )


def _fallback_selected(table: str, raw: str) -> str:
    kind, inputs = GARMIN_KINDS[table]
    key = f"('{kind}:' || {raw}.key)"
    return f"""({_in(f"{raw}.kind", inputs)}
        AND NOT EXISTS (SELECT 1 FROM garmin_daily_projections p WHERE p.source_record_id = {key})
        AND EXISTS (SELECT 1 FROM {table} n
          WHERE n.provider = 'GARMIN' AND NOT n.is_quarantined
            AND n.source_record_id = {key} AND {_garmin_day(table, "n")}))"""


def _garmin_observed(raw: str, *, prior: bool = False) -> str:
    exclude = " AND o.id <> NEW.id" if prior else ""
    return f"""SELECT o.raw_record_id FROM garmin_record_observations o
      JOIN garmin_raw_records v ON v.id = o.raw_record_id
      WHERE v.kind = {raw}.kind AND v.key = {raw}.key{exclude}
      ORDER BY o.observed_at DESC, o.id DESC LIMIT 1"""


def _garmin_legacy(raw: str) -> str:
    return f"""SELECT max(v.id) FROM garmin_raw_records v
      WHERE v.kind = {raw}.kind AND v.key = {raw}.key"""


def _garmin_raw_selected(table: str) -> str:
    raw = "NEW" if table == "garmin_raw_records" else "r"
    matches = " OR ".join(_fallback_selected(name, raw) for name in GARMIN_KINDS)
    if table == "garmin_raw_records":
        return f"""({matches})
          AND ({_garmin_observed("NEW")}) IS NULL
          AND NEW.id = ({_garmin_legacy("NEW")})"""
    # Observations are append-only. Rank the key with and without this observation,
    # including the max-raw-id fallback before the first observation.
    return f"""EXISTS (SELECT 1 FROM garmin_raw_records r
      WHERE r.id = NEW.raw_record_id AND ({matches})
        AND ({_garmin_observed("r")}) = NEW.raw_record_id
        AND COALESCE(({_garmin_observed("r", prior=True)}), ({_garmin_legacy("r")}))
          IS DISTINCT FROM NEW.raw_record_id)"""


def _eligible_summary(row: str) -> str:
    normalized_holds = " OR ".join(
        f"""({row}.data_type IN ({types}) AND EXISTS (SELECT 1 FROM {table} n
          WHERE n.google_data_point_id = {row}.google_data_point_id AND n.is_quarantined))"""
        for table, types in DAILY_TABLE_TYPES.items()
    )
    # Same link-in-force test as identity_queries, but probe current memberships
    # by the two fingerprints on this link rather than materializing all pairs.
    return f"""{row}.source_deleted_at IS NULL AND NOT {row}.is_quarantined
      AND NOT ({normalized_holds})
      AND NOT EXISTS (
        SELECT 1 FROM raw_health_data_supersessions s
          JOIN raw_health_data h ON h.id = s.new_raw_id
        WHERE s.old_raw_id = {row}.id AND h.source_deleted_at IS NULL AND NOT h.is_quarantined
          AND (s.old_fingerprint = s.new_fingerprint OR (
            (SELECT u.device FROM raw_source_devices u
             WHERE u.data_type = s.data_type AND u.fingerprint = s.old_fingerprint
             ORDER BY u.id DESC LIMIT 1) =
            (SELECT u.device FROM raw_source_devices u
             WHERE u.data_type = s.data_type AND u.fingerprint = s.new_fingerprint
             ORDER BY u.id DESC LIMIT 1))))"""


def last_seen_sql(raw: str, sighting: str) -> str:
    # Frozen equivalent of app.models.raw_seen.last_seen_sql.
    own = f"{raw}.last_seen_at"
    return f"CASE WHEN {sighting} > {own} THEN {sighting} ELSE {own} END"


def _summary_platform(row: str, pg: bool) -> str:
    platform = f"(({row}.raw_json -> 'dataSource') ->> 'platform')"
    if pg:
        plain = f"""{platform} COLLATE "C" ~ '^[A-Za-z0-9_ -]*$'"""
    else:
        plain = f"{platform} NOT GLOB '*[^A-Za-z0-9_ -]*'"
    # For unusual payloads leave the comparison inconclusive. The reader decodes
    # the JSON value and applies Python's Unicode whitespace and case rules.
    kind = (
        f"jsonb_typeof(({row}.raw_json -> 'dataSource') -> 'platform')"
        if pg
        else f"json_type({row}.raw_json, '$.dataSource.platform')"
    )
    string_type = "string" if pg else "text"
    collation = ' COLLATE "C"' if pg else ""
    return f"""CASE WHEN {kind} IS DISTINCT FROM '{string_type}' THEN 'GOOGLE'
      WHEN {plain} THEN COALESCE(NULLIF(upper(trim({platform}){collation}), ''), 'GOOGLE') END"""


def _sighting_selected(operation: str, pg: bool) -> str:
    previous = last_seen_sql("r", "OLD.last_seen_at" if operation == "UPDATE" else "NULL")
    current = last_seen_sql("r", "NEW.last_seen_at")
    rival = last_seen_sql("rival", "s.last_seen_at")
    platform = _summary_platform("r", pg)
    other_platform = _summary_platform("rival", pg)
    return f"""EXISTS (SELECT 1 FROM raw_health_data r
      WHERE r.id = NEW.raw_id AND r.data_type IN ({DAILY})
        AND {current} > {previous}
        AND {_civil("r.source_start_time")} AND {_eligible_summary("r")}
        AND EXISTS (SELECT 1 FROM raw_health_data rival
          LEFT JOIN raw_health_data_seen s ON s.raw_id = rival.id
          WHERE rival.data_type = r.data_type AND rival.source_start_time = r.source_start_time
            AND rival.id <> r.id AND {_eligible_summary("rival")}
            AND ({platform} = {other_platform}
              OR {platform} IS NULL OR {other_platform} IS NULL)
            AND ({previous}, r.google_data_point_id) < ({rival}, rival.google_data_point_id)
            AND ({rival}, rival.google_data_point_id) < ({current}, r.google_data_point_id)))"""


def _extra_selected(table: str, operation: str, pg: bool) -> str:
    if table == "apple_raw_records":
        return _apple_raw_selected()
    if table == "garmin_daily_projections":
        return _projection_selected()
    if table in ("garmin_raw_records", "garmin_record_observations"):
        return _garmin_raw_selected(table)
    if table == "raw_health_data_seen":
        return _sighting_selected(operation, pg)
    return _wake("NEW.end_time")


def _extra_when(table: str, operation: str) -> str:
    if table == "apple_raw_records":
        return _apple_type("NEW")
    if table == "garmin_raw_records":
        return _in(
            "NEW.kind", dict.fromkeys(raw for _, kinds in GARMIN_KINDS.values() for raw in kinds)
        )
    if table == "garmin_daily_projections":
        return " OR ".join(
            f"substr(NEW.source_record_id, 1, {len(kind) + 1}) = '{kind}:'"
            for kind, _ in GARMIN_KINDS.values()
        )
    if operation == "UPDATE":
        return "NEW.last_seen_at > OLD.last_seen_at"
    return ""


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
        return f"{SELECTED_KEY} AND ({_extra_selected(table, operation, pg)})"
    refs = (
        ("OLD", "NEW") if operation == "UPDATE" else ("OLD",) if operation == "DELETE" else ("NEW",)
    )
    selected = " OR ".join(_normalized_selected(table, ref, pg) for ref in refs)
    legacy = _legacy_selected_table(table, operation, refs, pg)
    return f"CASE WHEN {SELECTED_KEY} THEN ({selected}) ELSE ({legacy}) END"


def _selected_operations():
    for table in DIRECT_COLUMNS:
        for operation in SPECS[table][0]:
            yield table, operation, _normalized_when(table, operation)
    for table, operations in EXTRA_OPERATIONS.items():
        for operation in operations:
            yield table, operation, _extra_when(table, operation)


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
        # A concurrent rival can commit after the sighting's lookup. Hold the
        # shared build fence even when a daily summary has no visible rival.
        guard = f"""IF NOT EXISTS (SELECT 1 FROM public.raw_health_data r
          WHERE r.id = NEW.raw_id AND r.data_type IN ({DAILY})) THEN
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
        if table == "apple_raw_records":
            triggers[name] = (
                table,
                f"CREATE TRIGGER {name} AFTER INSERT ON {table} "
                "REFERENCING NEW TABLE AS incoming FOR EACH STATEMENT "
                f"EXECUTE FUNCTION {function}()",
            )
            functions[function] = _apple_statement_body()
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


PG_TRIGGERS, PG_FUNCTIONS = selected_pg_statements()


def _immediate_triggers():
    triggers = {}
    for table, operation, changed in _selected_operations():
        name = f"derived_{table}_{operation.lower()}"
        if table == "apple_raw_records":
            changed = _apple_raw_selected(matching_projection_only=True)
        condition = f" WHEN ({changed})" if changed else ""
        where = re.sub(r"\bd\.", "derived_days.", _selected_predicate(table, operation, pg=False))
        triggers[name] = (
            table,
            f"CREATE TRIGGER {name} AFTER {operation} ON {table}{condition}"
            f" BEGIN UPDATE derived_days SET revision = revision + 1 WHERE {where}; END",
        )
    return triggers


IMMEDIATE_TRIGGERS = _immediate_triggers()
SQLITE_TRIGGER_SQL = {**_IMMEDIATE.SQLITE_TRIGGER_SQL, **IMMEDIATE_TRIGGERS}
LOCKED_TABLES = tuple(sorted({PENDING_TABLE, *(table for table, _ in PG_TRIGGERS.values())}))


def _lock_tables(*, downgrade: bool = False):
    mode = "ACCESS EXCLUSIVE" if downgrade else "SHARE ROW EXCLUSIVE"
    locks = [f"LOCK TABLE public.{table} IN {mode} MODE NOWAIT" for table in LOCKED_TABLES]
    if context.is_offline_mode():
        for lock in locks:
            op.execute(lock)
        return
    bind = op.get_bind()
    timeout = min(_COUNTED._seconds(_COUNTED._lock_timeout()), 30)
    deadline = time.monotonic() + timeout
    pause = 0.05
    while True:
        try:
            with bind.begin_nested():
                for lock in locks:
                    bind.exec_driver_sql(lock)
            return
        except sa.exc.DBAPIError as exc:
            code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
            if code != "55P03":
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"{revision} could not lock the invalidation tables within {timeout}s"
                ) from exc
            time.sleep(min(pause, remaining))
            pause = min(pause * 2, 0.5)


def _replace_pg(functions, triggers):
    for name, body in functions.items():
        op.execute(
            sa.DDL(
                f"CREATE OR REPLACE FUNCTION public.{name}() RETURNS trigger "
                f"LANGUAGE plpgsql AS $${body}$$"
            )
        )
    for name, (table, sql) in triggers.items():
        sql = sql.replace("CREATE TRIGGER ", "CREATE OR REPLACE TRIGGER ", 1)
        op.execute(sa.DDL(sql.replace(f" ON {table} ", f" ON public.{table} ", 1)))
        op.execute(f"ALTER TABLE public.{table} ENABLE ALWAYS TRIGGER {name}")


def _sqlite_step_zone(*names: object) -> str | None:
    for name in names:
        if (
            isinstance(name, str)
            and 0 < len(name) <= 128
            and name not in ("localtime", "posixrules")
        ):
            with suppress(ValueError, ZoneInfoNotFoundError):
                return ZoneInfo(name).key
    return None


def _sqlite_step_clock(name: str):
    if name.startswith(("+", "-")):
        return datetime.fromisoformat(f"2000-01-01T00:00:00{name}").tzinfo
    return ZoneInfo(name)


def _sqlite_step_day(stamp: str, clock: str) -> str:
    return str(
        datetime.fromisoformat(stamp)
        .replace(tzinfo=UTC)
        .astimezone(_sqlite_step_clock(clock))
        .date()
    )


def _sqlite_step_midnight(day: str | None, clock: str) -> str:
    if day is None:
        return datetime.max.isoformat(" ", timespec="microseconds")
    stamp = datetime.combine(date.fromisoformat(day), wall_time.min, _sqlite_step_clock(clock))
    return stamp.astimezone(UTC).replace(tzinfo=None).isoformat(" ", timespec="microseconds")


def configure_sqlite(connection) -> None:
    # engine_connect fires for every Connection, also when several share one driver
    # connection; redefining a function while another statement runs on it fails.
    # Register once per driver connection, kept in the pool record's info.
    if connection.dialect.name == "sqlite":
        record = connection.connection.info
        if record.get("healthos_apple_step_functions"):
            return
        record["healthos_apple_step_functions"] = True
        driver = connection.connection.dbapi_connection
        driver.create_function("healthos_apple_step_zone", 2, _sqlite_step_zone, deterministic=True)
        driver.create_function("healthos_apple_step_day", 2, _sqlite_step_day, deterministic=True)
        driver.create_function(
            "healthos_apple_step_midnight", 2, _sqlite_step_midnight, deterministic=True
        )


def _replace_immediate(triggers):
    for name in IMMEDIATE_TRIGGERS:
        if name in _IMMEDIATE.SQLITE_TRIGGER_SQL or name not in triggers:
            op.execute(f"DROP TRIGGER {name}")
    for _, sql in triggers.values():
        op.execute(sa.DDL(sql))


def upgrade() -> None:
    pg = op.get_context().dialect.name == "postgresql"
    if pg:
        _lock_tables()
        _replace_pg(PG_FUNCTIONS, PG_TRIGGERS)
    else:
        _replace_immediate(IMMEDIATE_TRIGGERS)
    # A previous stay on 0057 may have left these results built against older inputs.
    table = "public.derived_days" if pg else "derived_days"
    op.execute(f"UPDATE {table} AS d SET revision = revision + 1 WHERE {SELECTED_KEY}")


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError(f"{PENDING_TABLE} must be checked before an online downgrade")
    pg = op.get_context().dialect.name == "postgresql"
    if pg:
        _lock_tables(downgrade=True)
    pending = op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {PENDING_TABLE}"))
    if pending:
        raise RuntimeError(f"{PENDING_TABLE} holds {pending} row(s); rebuild derived days first.")
    if pg:
        _replace_pg(
            {
                name: _DEFERRED.FUNCTION_BODIES[name]
                for name in PG_FUNCTIONS
                if name in _DEFERRED.FUNCTION_BODIES
            },
            {
                name: _DEFERRED.TRIGGER_SQL[name]
                for name in PG_TRIGGERS
                if name in _DEFERRED.TRIGGER_SQL
            },
        )
        for name, (table, _) in PG_TRIGGERS.items():
            if name not in _DEFERRED.TRIGGER_SQL:
                op.execute(f"DROP TRIGGER {name} ON public.{table}")
                op.execute(f"DROP FUNCTION public.healthos_{name}()")
    else:
        _replace_immediate(
            {
                name: _IMMEDIATE.SQLITE_TRIGGER_SQL[name]
                for name in IMMEDIATE_TRIGGERS
                if name in _IMMEDIATE.SQLITE_TRIGGER_SQL
            }
        )
