"""Expire selected days when any of their traced inputs changes.

The DDL below is frozen independently of the models. The runtime declarations
mirror the dependency SQL in app/models/derived_apple_inputs.py and
app/models/derived_direct_inputs.py. Keep legacy predicates and the deferred
queue from 0058.
"""

import re
import time
from importlib import import_module

import sqlalchemy as sa
from alembic import context, op

revision = "20261204_0059_selected_inputs"
down_revision = "20261204_0058_selected_dirty"
branch_labels = None
depends_on = None

_BASE = import_module("migrations.versions.20261204_0058_selected_dirty")
PENDING_TABLE = _BASE.PENDING_TABLE
BUILD_LOCK = _BASE.BUILD_LOCK
EXTRA_OPERATIONS = {
    **_BASE.EXTRA_OPERATIONS,
    "raw_health_data_seen": ("INSERT", "UPDATE", "DELETE"),
}
SIGHTING_DELETE = "derived_raw_health_data_seen_delete"
SIGHTING_TABLE = "raw_health_data_seen"
configure_sqlite = _BASE.configure_sqlite

SELECTED_KEY = "substr(d.method, 1, 16) = 'source-daily/13:'"
_MIN_STAMP = "0001-01-01 00:00:00.000000"
_MAX_STAMP = "9999-12-31 23:59:59.999999"


def wake_scope(moment: str) -> str:
    return f"{moment} >= d.window_start AND {moment} < d.window_stop"


def _shift_hours(moment: str, hours: str, pg: bool, *, earlier: bool = False) -> str:
    limit = _MIN_STAMP if earlier else _MAX_STAMP
    if pg:
        bound = "GREATEST" if earlier else "LEAST"
        return f"({bound}('{limit}+00'::timestamptz, {moment} + ({hours}) * INTERVAL '1 hour'))"
    whole = f"datetime(substr({moment}, 1, 19), ({hours}) || ' hours')"
    fraction = f"substr(substr({moment}, 21, 6) || '000000', 1, 6)"
    return f"(COALESCE({whole} || '.' || {fraction}, '{limit}'))"


def _sleep_channel(ref: str, pg: bool) -> str:
    key = f"{ref}.source_record_id"
    if pg:
        return f"CASE WHEN {key} <> '' THEN split_part({key}, ':', 1) END"
    return f"CASE WHEN {key} <> '' THEN substr({key}, 1, instr({key} || ':', ':') - 1) END"


def _stage_labels(ref: str, labels: tuple[str, ...]) -> str:
    key = f"{ref}.source_record_id"
    return (
        "("
        + " OR ".join(
            f"({key} = '{label}' OR substr({key}, length({key}) - {len(label)}) = ':{label}')"
            for label in labels
        )
        + ")"
    )


def _sleep_widens(lookahead: str, pg: bool) -> str:
    # Within this attempt, the reader only widens for a measured stage group
    # ending on the requested day whose first stage is close to the lower edge.
    asleep = _stage_labels("piece", ("core", "deep", "rem", "asleep"))
    channel = _sleep_channel("piece", pg)
    close = _shift_hours("reach.since", "1", pg)
    gap = _shift_hours("prior_end", "1", pg)
    return f"""EXISTS (
      SELECT 1 FROM (
        SELECT start_time, end_time, asleep, device, channel,
          sum(CASE WHEN prior_end IS NULL OR start_time >= {gap} THEN 1 ELSE 0 END)
            OVER (PARTITION BY channel, device ORDER BY start_time, id) AS group_id
        FROM (
          SELECT piece.start_time, piece.end_time, piece.id, piece.device,
            {channel} AS channel, CASE WHEN {asleep} THEN 1 ELSE 0 END AS asleep,
            max(piece.end_time) OVER (
              PARTITION BY {channel}, piece.device ORDER BY piece.start_time, piece.id
              ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prior_end
          FROM sleep_sessions piece
          WHERE piece.provider = 'APPLE' AND NOT piece.is_quarantined
            AND piece.end_time > piece.start_time
            AND ({asleep} OR {_stage_labels("piece", ("awake",))})
            AND piece.start_time < {lookahead} AND piece.end_time >= reach.since
        ) ordered_pieces
      ) grouped_pieces
      GROUP BY channel, device, group_id
      HAVING max(asleep) = 1 AND min(start_time) < {close}
        AND {wake_scope("max(end_time)")})"""


def _night(ref: str, pg: bool) -> str:
    key = f"{ref}.source_record_id"
    suffix = f"substr({key}, length({key}) - 5)"
    # The test engine's LIKE comparison folds ASCII case.
    return f"{suffix if pg else f'lower({suffix})'} = ':night'"


def _apple_sleep_scope(ref: str, pg: bool) -> str:
    lookahead = _shift_hours("d.window_stop", "1", pg)
    since = _shift_hours("d.window_start", "-24", pg, earlier=True)
    wider = _shift_hours("d.window_start", "-2 * reach.hours", pg, earlier=True)
    minimum = f"'{_MIN_STAMP}+00'::timestamptz" if pg else f"'{_MIN_STAMP}'"
    return f"""(CASE
      WHEN NOT (CASE WHEN {_night(ref, pg)} THEN {ref}.end_time < d.window_stop
        WHEN {ref}.source_record_id IS NOT NULL THEN {ref}.start_time < {lookahead}
        ELSE FALSE END) THEN FALSE
      WHEN {ref}.end_time >= {since} THEN TRUE
      ELSE EXISTS (
        WITH RECURSIVE reach(hours, since) AS (
          SELECT 24, {since}
          UNION ALL
          SELECT reach.hours * 2, {wider} FROM reach
          WHERE reach.since > {minimum} AND {_sleep_widens(lookahead, pg)}
        )
        SELECT 1 FROM reach WHERE {ref}.end_time >= reach.since)
      END)"""


def _apple_link(raw: str, norm: str) -> str:
    key = f"'apple:' || {raw}.channel || ':' || {raw}.kind || ':' || {raw}.key"
    return f"{norm}.google_data_point_id = ({key})"


def _apple_kind(raw: str, export_kind: str) -> str:
    return f"""(({raw}.channel = 'hae' AND {raw}.kind = 'hae-metric')
      OR ({raw}.channel = 'export' AND {raw}.kind = '{export_kind}'))"""


def _apple_versions(raw: str, *, incoming: bool = False) -> str:
    exclude = " AND NOT EXISTS (SELECT 1 FROM incoming i WHERE i.id = v.id)" if incoming else ""
    return f"""SELECT v.id FROM apple_raw_records v
      WHERE v.channel = {raw}.channel AND v.kind = {raw}.kind AND v.key = {raw}.key{exclude}
      ORDER BY v.id"""


def _single_origin_changes(raw: str, *, incoming: bool = False) -> str:
    # single_raw_version supplies a witness only until a key has two versions.
    versions = _apple_versions(raw, incoming=incoming)
    second = "LIMIT 1 OFFSET 1" if incoming else "LIMIT 1 OFFSET 2"
    return f"NOT EXISTS ({versions} {second})"


def _latest_hae(ref: str, *, incoming: bool = False, prior: bool = False) -> str:
    prefix = "apple:hae:hae-metric:"
    exclude = ""
    if prior:
        exclude = (
            " AND NOT EXISTS (SELECT 1 FROM incoming i WHERE i.id = m.id)"
            if incoming
            else (" AND m.id <> NEW.id")
        )
    return f"""SELECT m.id FROM apple_raw_records m
      WHERE m.channel = 'hae' AND m.kind = 'hae-metric'
        AND substr({ref}.google_data_point_id, 1, {len(prefix)}) = '{prefix}'
        AND m.key = substr({ref}.google_data_point_id, {len(prefix) + 1}){exclude}
      ORDER BY m.id DESC LIMIT 1"""


def _step_scope(ref: str, meta: str, pg: bool) -> str:
    aggregation = f"COALESCE(lower(trim({meta}.body ->> 'aggregation')), '')"
    left = _shift_hours("d.window_start", "-48", pg, earlier=True)
    right = _shift_hours("d.window_stop", "48", pg)
    return f"""CASE WHEN replace({aggregation}, 'day', '') <> {aggregation}
      OR {aggregation} = 'daily'
      THEN {ref}.start_time >= {left} AND {ref}.start_time < {right}
      ELSE {ref}.start_time < d.window_stop AND {ref}.end_time >= d.window_start END"""


def apple_normalized_scope(table: str, ref: str, pg: bool) -> str:
    if table == "sleep_sessions":
        return _apple_sleep_scope(ref, pg)
    if table == "steps":
        latest = _latest_hae(ref)
        return f"""EXISTS (
          SELECT 1 FROM (SELECT ({latest}) AS id) origin
          LEFT JOIN apple_raw_records m ON m.id = origin.id WHERE {_step_scope(ref, "m", pg)})"""
    return wake_scope(f"{ref}.timestamp")


_QUANTITIES = ("steps", "resting_heart_rate", "heart_rate_variability", "oxygen_saturation")


def _raw_effect(table: str, raw: str, *, pg: bool) -> str:
    witness = _single_origin_changes(raw, incoming=pg)
    if table == "sleep_sessions":
        latest = _latest_hae("n")
        return f"""(CASE WHEN {_night("n", pg)} THEN {raw}.channel = 'hae'
          AND ({raw}.id = ({latest}) OR {witness}) ELSE {witness} END)"""
    if table == "steps":
        latest = _latest_hae("n")
        return f"({witness} OR {raw}.id = ({latest}))"
    return witness


def apple_raw_match(table: str, raw: str) -> str:
    export_kind = "category" if table == "sleep_sessions" else "quantity"
    return f"{_apple_kind(raw, export_kind)} AND n.provider = 'APPLE' AND {_apple_link(raw, 'n')}"


def _raw_step_scope(pg: bool) -> str:
    latest = _latest_hae("n")
    prior = _latest_hae("n", incoming=pg, prior=True)
    return f"""EXISTS (
      SELECT 1 FROM (SELECT ({latest}) AS id UNION SELECT ({prior})) versions
      LEFT JOIN apple_raw_records m ON m.id = versions.id WHERE {_step_scope("n", "m", pg)})"""


def apple_raw_condition() -> str:
    # Compute the namespaced key once before probing the normalized indexes.
    quantity = " OR ".join(
        f"EXISTS (SELECT 1 FROM {table} n WHERE n.google_data_point_id = raw.key "
        "AND n.provider = 'APPLE')"
        for table in _QUANTITIES
    )
    return f"""EXISTS (
      SELECT 1 FROM (SELECT 'apple:' || NEW.channel || ':' || NEW.kind || ':' || NEW.key AS key) raw
      WHERE ({_apple_kind("NEW", "quantity")} AND ({quantity}))
        OR ({_apple_kind("NEW", "category")} AND EXISTS (
          SELECT 1 FROM sleep_sessions n WHERE n.google_data_point_id = raw.key
            AND n.provider = 'APPLE')))"""


def apple_raw_row_scope() -> str:
    arms = []
    for table in (*_QUANTITIES, "sleep_sessions"):
        scope = (
            _raw_step_scope(False)
            if table == "steps"
            else (apple_normalized_scope(table, "n", False))
        )
        arms.append(f"""EXISTS (SELECT 1 FROM {table} n WHERE {apple_raw_match(table, "NEW")}
          AND {_raw_effect(table, "NEW", pg=False)} AND {scope})""")
    return " OR ".join(arms)


def _raw_statement_arm(table: str) -> str:
    fields = {
        "steps": "n.start_time, n.end_time, n.google_data_point_id",
        "sleep_sessions": "n.start_time, n.end_time, n.source_record_id",
    }.get(table, "n.timestamp")
    return f"""SELECT DISTINCT {fields} FROM incoming r
      JOIN {table} n ON {apple_raw_match(table, "r")} WHERE {_raw_effect(table, "r", pg=True)}"""


def apple_raw_statement(pending: str, lock: int) -> str:
    scalar = " UNION ".join(_raw_statement_arm(table) for table in _QUANTITIES[1:])
    return f"""
BEGIN
    IF NOT EXISTS (SELECT 1 FROM incoming r
        WHERE {_apple_kind("r", "quantity")} OR {_apple_kind("r", "category")}) THEN
        RETURN NULL;
    END IF;
    PERFORM pg_advisory_xact_lock_shared({lock});
    WITH steps_input AS MATERIALIZED ({_raw_statement_arm("steps")}),
      sleep_input AS MATERIALIZED ({_raw_statement_arm("sleep_sessions")}),
      scalar_input(timestamp) AS MATERIALIZED ({scalar})
    INSERT INTO {pending} (xact, day, timezone, method)
      SELECT pg_current_xact_id()::text::bigint, d.day, d.timezone, d.method
      FROM derived_days d
      WHERE {SELECTED_KEY} AND (
        EXISTS (SELECT 1 FROM scalar_input n WHERE {wake_scope("n.timestamp")})
        OR EXISTS (SELECT 1 FROM sleep_input n WHERE {_apple_sleep_scope("n", True)})
        OR EXISTS (SELECT 1 FROM steps_input n WHERE {_raw_step_scope(True)}))
      ON CONFLICT DO NOTHING;
    RETURN NULL;
END
"""


GARMIN_KINDS = {
    "steps": ("steps", ("steps",)),
    "sleep_sessions": ("sleep", ("sleep", "sleep-summaries")),
    "resting_heart_rate": ("resting-heart-rate", ("daily-summaries", "heart-rate")),
    "heart_rate_variability": ("hrv", ("hrv-summaries", "hrv")),
    "oxygen_saturation": ("spo2", ("spo2",)),
}
GOOGLE_KINDS = {
    "steps": "steps",
    "sleep_sessions": "sleep",
    "resting_heart_rate": "daily-resting-heart-rate",
    "heart_rate_variability": "daily-heart-rate-variability",
    "oxygen_saturation": "daily-oxygen-saturation",
}
SUMMARY_TYPES = ",".join(repr(kind) for kind in tuple(GOOGLE_KINDS.values())[2:])


def _civil_scope(moment: str) -> str:
    return f"{moment} >= d.civil_start AND {moment} < d.civil_stop"


def _garmin_scope(table: str, ref: str) -> str:
    if table == "sleep_sessions":
        return wake_scope(f"{ref}.end_time")
    kind, _ = GARMIN_KINDS[table]
    return f"{ref}.source_record_id = '{kind}:' || CAST(d.day AS TEXT)"


def _garmin_version_scope(table: str, ref: str) -> str:
    key = f"{ref}.google_data_point_id"
    return f"""({_garmin_scope(table, ref)} OR (
      substr({key}, length({key}) - 2) = ':v2' AND EXISTS (
        SELECT 1 FROM {table} n WHERE n.provider = {ref}.provider
          AND n.google_data_point_id = substr({key}, 1, length({key}) - 3)
          AND NOT n.is_quarantined AND {_garmin_scope(table, "n")})))"""


def _step_overlap(left: str, right: str) -> str:
    return f"{left} < d.window_stop AND {right} > d.window_start"


def _google_normalized_scope(table: str, ref: str) -> str:
    if table == "steps":
        source = _step_overlap("r.source_start_time", "r.source_end_time")
        normalized = _step_overlap(f"{ref}.start_time", f"{ref}.end_time")
        scope = f"(({source}) OR ({normalized}))"
    elif table == "sleep_sessions":
        scope = wake_scope("r.source_end_time")
    else:
        scope = _civil_scope("r.source_start_time")
    return f"""EXISTS (SELECT 1 FROM raw_health_data r
      WHERE r.google_data_point_id = {ref}.google_data_point_id
        AND r.data_type = '{GOOGLE_KINDS[table]}' AND {scope})"""


def normalized_scope(table: str, ref: str, pg: bool) -> str:
    return f"""(
      CASE WHEN {ref}.provider = 'APPLE' THEN ({apple_normalized_scope(table, ref, pg)})
        WHEN {ref}.provider IN ('GARMIN', 'DEMO') THEN ({_garmin_version_scope(table, ref)})
        ELSE FALSE END
      OR {_google_normalized_scope(table, ref)})"""


def _latest_projection(source: str, field: str, *, before: str = "") -> str:
    return f"""SELECT {field} FROM garmin_daily_projections p
      WHERE p.source_record_id = {source}{before} ORDER BY p.id DESC LIMIT 1"""


def _projected_inputs(kinds: tuple[str, ...], source: str, integer: str) -> str:
    versions = (_latest_projection(source, f"p.raw_record_ids ->> {kind!r}") for kind in kinds)
    return " UNION ALL ".join(f"SELECT CAST(({version}) AS {integer})" for version in versions)


def projection_scope(*, batch: bool = False) -> str:
    ref = "outcome" if batch else "NEW"
    source = f"{ref}.source_record_id"
    before = f" AND p.id < {ref}.id"
    if batch:
        before += " AND NOT EXISTS (SELECT 1 FROM incoming i WHERE i.id = p.id)"
    prior = _latest_projection(source, "p.id", before=before)
    old_key = _latest_projection(source, "p.normalized_key", before=before)
    newest = _latest_projection(source, "p.id")
    arms = []
    for table, (_, kinds) in GARMIN_KINDS.items():
        changes = " OR ".join(
            f"""({ref}.raw_record_ids ->> '{kind}') IS DISTINCT FROM
              ({_latest_projection(source, f"p.raw_record_ids ->> '{kind}'", before=before)})"""
            for kind in kinds
        )
        arms.append(
            f"""EXISTS (SELECT 1 FROM {table} n
              WHERE n.provider = 'GARMIN' AND n.source_record_id = {source}
                AND {_garmin_scope(table, "n")} AND (
                  ({prior}) IS NULL OR {changes} OR (
                    {ref}.normalized_key IS DISTINCT FROM ({old_key})
                    AND NOT n.is_quarantined
                    AND n.google_data_point_id IN ({ref}.normalized_key, ({old_key})))))"""
        )
    return f"{ref}.id = ({newest}) AND (" + " OR ".join(arms) + ")"


def projection_statement(pending: str, lock: int) -> str:
    return f"""
BEGIN
    IF NOT EXISTS (SELECT 1 FROM incoming) THEN
        RETURN NULL;
    END IF;
    PERFORM pg_advisory_xact_lock_shared({lock});
    INSERT INTO {pending} (xact, day, timezone, method)
      SELECT pg_current_xact_id()::text::bigint, d.day, d.timezone, d.method
      FROM derived_days d
      WHERE {SELECTED_KEY} AND EXISTS (
        SELECT 1 FROM incoming outcome WHERE {projection_scope(batch=True)})
      ON CONFLICT DO NOTHING;
    RETURN NULL;
END
"""


def _garmin_fallback(table: str, raw: str) -> str:
    kind, inputs = GARMIN_KINDS[table]
    key = f"('{kind}:' || {raw}.key)"
    kinds = ", ".join(repr(value) for value in inputs)
    return f"""({raw}.kind IN ({kinds})
      AND NOT EXISTS (SELECT 1 FROM garmin_daily_projections p WHERE p.source_record_id = {key})
      AND EXISTS (SELECT 1 FROM {table} n
        WHERE n.provider = 'GARMIN' AND n.source_record_id = {key}
          AND {_garmin_scope(table, "n")}))"""


def _garmin_observed(raw: str, *, prior: bool = False) -> str:
    exclude = " AND o.id <> NEW.id" if prior else ""
    return f"""SELECT o.raw_record_id FROM garmin_record_observations o
      JOIN garmin_raw_records v ON v.id = o.raw_record_id
      WHERE v.kind = {raw}.kind AND v.key = {raw}.key{exclude}
      ORDER BY o.observed_at DESC, o.id DESC LIMIT 1"""


def _garmin_legacy(raw: str) -> str:
    return f"""SELECT max(v.id) FROM garmin_raw_records v
      WHERE v.kind = {raw}.kind AND v.key = {raw}.key"""


def _late_published_input(pg: bool) -> str:
    # Old projections may already name an immutable input ID. Its arrival changes
    # every in-window candidate using the outcome, even a quarantined candidate.
    integer = "bigint" if pg else "integer"
    return " OR ".join(
        f"""EXISTS (SELECT 1 FROM {table} n
          WHERE n.provider = 'GARMIN' AND {_garmin_scope(table, "n")}
            AND NEW.id IN ({_projected_inputs(kinds, "n.source_record_id", integer)}))"""
        for table, (_, kinds) in GARMIN_KINDS.items()
    )


def garmin_raw_scope(table: str, pg: bool) -> str:
    raw = "NEW" if table == "garmin_raw_records" else "r"
    matches = " OR ".join(_garmin_fallback(name, raw) for name in GARMIN_KINDS)
    if table == "garmin_raw_records":
        return f"""((({matches})
          AND ({_garmin_observed("NEW")}) IS NULL AND NEW.id = ({_garmin_legacy("NEW")}))
          OR {_late_published_input(pg)})"""
    return f"""EXISTS (SELECT 1 FROM garmin_raw_records r
      WHERE r.id = NEW.raw_record_id AND ({matches})
        AND ({_garmin_observed("r")}) = NEW.raw_record_id
        AND COALESCE(({_garmin_observed("r", prior=True)}), ({_garmin_legacy("r")}))
          IS DISTINCT FROM NEW.raw_record_id)"""


def raw_evidence_changed() -> str:
    return """NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
      OR CAST(NEW.raw_json AS text) IS DISTINCT FROM CAST(OLD.raw_json AS text)"""


def raw_evidence_update() -> str:
    # Only a daily summary's builder reads the last sighting (rival order). A steps or
    # sleep record sighted again with unchanged content does not fire.
    return f"""{raw_evidence_changed()}
      OR (NEW.data_type IN ({SUMMARY_TYPES})
        AND NEW.last_seen_at IS DISTINCT FROM OLD.last_seen_at)"""


def _raw_evidence_scope() -> str:
    steps = _step_overlap("NEW.source_start_time", "NEW.source_end_time")
    sleep = wake_scope("NEW.source_end_time")
    daily = _civil_scope("NEW.source_start_time")
    return f"""(NEW.data_type = 'steps' AND (({steps}) OR EXISTS (
        SELECT 1 FROM steps n WHERE n.google_data_point_id = NEW.google_data_point_id
          AND {_step_overlap("n.start_time", "n.end_time")})))
      OR (NEW.data_type = 'sleep' AND {sleep})
      OR (NEW.data_type IN ({SUMMARY_TYPES}) AND {daily})"""


def raw_rank_moved() -> str:
    """The raw row's effective sighting (raw time or a later side-table time) changed."""
    return f"""NEW.last_seen_at IS DISTINCT FROM OLD.last_seen_at
        AND {effective_seen("OLD")} IS DISTINCT FROM {effective_seen("NEW")}"""


def raw_sighting_reorders(eligible: str, rival_eligible: str, same_platform: str) -> str:
    """The sighting moved past an eligible rival of the same summary (any day)."""
    old, new, rival = effective_seen("OLD"), effective_seen("NEW"), effective_seen("rival")
    return f"""NEW.last_seen_at IS DISTINCT FROM OLD.last_seen_at AND {eligible}
        AND EXISTS (SELECT 1 FROM raw_health_data rival
          WHERE rival.id <> NEW.id AND rival.data_type = NEW.data_type
            AND rival.source_start_time = NEW.source_start_time AND {rival_eligible}
            AND ({same_platform})
            AND ((({old}, NEW.google_data_point_id) < ({rival}, rival.google_data_point_id)
                  AND ({rival}, rival.google_data_point_id) < ({new}, NEW.google_data_point_id))
                 OR (({new}, NEW.google_data_point_id) < ({rival}, rival.google_data_point_id)
                  AND ({rival}, rival.google_data_point_id) < ({old}, NEW.google_data_point_id)
                 )))"""


def raw_evidence_scope(eligible: str, rival_eligible: str, same_platform: str) -> str:
    return f"""({SELECTED_KEY} AND (
      ((NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
          OR CAST(NEW.raw_json AS text) IS DISTINCT FROM CAST(OLD.raw_json AS text))
        AND ({_raw_evidence_scope()}))
      OR (NEW.data_type IN ({SUMMARY_TYPES}) AND {_civil_scope("NEW.source_start_time")}
        AND {raw_sighting_reorders(eligible, rival_eligible, same_platform)})))"""


def effective_seen(ref: str) -> str:
    seen = f"(SELECT s.last_seen_at FROM raw_health_data_seen s WHERE s.raw_id = {ref}.id)"
    return f"(CASE WHEN {seen} > {ref}.last_seen_at THEN {seen} ELSE {ref}.last_seen_at END)"


def _manual_flag(action: str, measurement: str, *, prior: bool = False) -> str:
    exclude = " AND f.id <> NEW.id" if prior else ""
    return f"""SELECT f.{action} FROM manual_measurement_flag_events f
      WHERE f.measurement_id = {measurement} AND f.flag = 'test'{exclude}
      ORDER BY f.created_at DESC, f.id DESC LIMIT 1"""


def _manual_candidate(ref: str) -> str:
    latest = _manual_flag("action", "n.id")
    return f"""({ref}.metric IN ('weight', 'height', 'body_fat', 'muscle')
      AND {ref}.measured_at < d.window_stop
      AND NOT EXISTS (SELECT 1 FROM manual_measurements n
        WHERE n.metric = {ref}.metric AND n.measured_at < d.window_stop
          AND n.measured_at > {ref}.measured_at
          AND ({latest}) IS DISTINCT FROM 'mark'))"""


MANUAL_TABLES = ("manual_measurements", "manual_measurement_flag_events")


def manual_scope(table: str) -> str:
    if table == "manual_measurements":
        return _manual_candidate("NEW")
    latest = _manual_flag("id", "NEW.measurement_id")
    prior = _manual_flag("action", "NEW.measurement_id", prior=True)
    return f"""(NEW.flag = 'test' AND NEW.id = ({latest})
      AND NEW.action IS DISTINCT FROM COALESCE(({prior}), 'unmark')
      AND EXISTS (SELECT 1 FROM manual_measurements m
        WHERE m.id = NEW.measurement_id AND {_manual_candidate("m")}))"""


def manual_predicate(table: str, legacy: str) -> str:
    return f"CASE WHEN {SELECTED_KEY} THEN {manual_scope(table)} ELSE ({legacy}) END"


def _raw_update_arguments(pg: bool) -> tuple[str, str, str]:
    platform, rival = _BASE._summary_platform("NEW", pg), _BASE._summary_platform("rival", pg)
    same_platform = f"{platform} = {rival} OR {platform} IS NULL OR {rival} IS NULL"
    return _BASE._eligible_summary("NEW"), _BASE._eligible_summary("rival"), same_platform


def _raw_update_scope(pg: bool) -> str:
    return raw_evidence_scope(*_raw_update_arguments(pg))


def _raw_sighting_statement(sql: str, body: str) -> tuple[str, str]:
    changed = sql.split(" FOR EACH ROW WHEN (", 1)[1].split(") EXECUTE FUNCTION", 1)[0]
    sql = sql.replace(
        " FOR EACH ROW WHEN (",
        f" FOR EACH ROW WHEN ((NEW.data_type IN ({_BASE._DEFERRED.DERIVED_TYPES}) "
        f"AND ({raw_evidence_update()})) OR ",
        1,
    )
    # Fence a content change as in 0058, a payload correction, and every move of a daily
    # summary's effective rank: a rival made eligible by an uncommitted write is invisible
    # here, so the rival check runs under the fence and a builder cannot publish between the
    # two commits. Only a rank move that passes a visible rival expires a day. An unchanged
    # step or sleep sighting, or one that leaves the effective rank as it was, neither waits
    # nor expires.
    reorders = raw_sighting_reorders(*_raw_update_arguments(True))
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
      OR (NEW.data_type IN ({SUMMARY_TYPES}) AND {raw_rank_moved()}) THEN
    PERFORM pg_advisory_xact_lock_shared({BUILD_LOCK});
    IF {raw_evidence_changed()}
      OR (NEW.data_type IN ({SUMMARY_TYPES}) AND {reorders}) THEN
    INSERT INTO {PENDING_TABLE} (xact, day, timezone, method)
      SELECT pg_current_xact_id()::text::bigint, d.day, d.timezone, d.method
      FROM derived_days d WHERE {_raw_update_scope(True)}
      ON CONFLICT DO NOTHING;
    END IF;
    END IF;""",
        1,
    )
    return sql, _BASE._public_sql(body)


def _manual_body(table: str, body: str) -> str:
    where = "FROM derived_days d WHERE "
    start, body = body.split(where, 1)
    legacy, end = body.split("\n      ON CONFLICT", 1)
    return _BASE._public_sql(
        f"{start}{where}{manual_predicate(table, legacy)}\n      ON CONFLICT{end}"
    )


def _lock_tables(*, downgrade: bool = False):
    # Every trigger and function change after this runs under a lock taken here, so the
    # migration either holds every table lock it needs or gives up having changed nothing;
    # NOWAIT never queues, so no reader or writer waits behind an attempt. CREATE OR REPLACE
    # TRIGGER and ENABLE ALWAYS need SHARE ROW EXCLUSIVE: open writers make an attempt fail,
    # readers (the dashboard) carry on.
    # The downgrade's DROP TRIGGER on the sightings table needs ACCESS EXCLUSIVE there, so an
    # open reader of that table also makes an attempt fail; once taken, that one table's
    # readers wait only for the rest of the downgrade, not for the migration's retries.
    def mode(table):
        if downgrade and table == SIGHTING_TABLE:
            return "ACCESS EXCLUSIVE"
        return "SHARE ROW EXCLUSIVE"

    locks = [f"LOCK TABLE public.{table} IN {mode(table)} MODE NOWAIT" for table in LOCKED_TABLES]
    if context.is_offline_mode():
        for lock in locks:
            op.execute(lock)
        return
    bind = op.get_bind()
    timeout = min(_BASE._COUNTED._seconds(_BASE._COUNTED._lock_timeout()), 30)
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


def _predicate(table: str, operation: str, pg: bool) -> str:
    if table in _BASE.DIRECT_COLUMNS:
        refs = (
            ("OLD", "NEW")
            if operation == "UPDATE"
            else ("OLD",)
            if operation == "DELETE"
            else ("NEW",)
        )
        selected = " OR ".join(normalized_scope(table, ref, pg) for ref in refs)
        legacy = _BASE._legacy_selected_table(table, operation, refs, pg)
        return f"CASE WHEN {SELECTED_KEY} THEN ({selected}) ELSE ({legacy}) END"
    if table == "apple_raw_records":
        return f"{SELECTED_KEY} AND ({apple_raw_row_scope()})"
    if table == "garmin_daily_projections":
        return f"{SELECTED_KEY} AND ({projection_scope()})"
    return f"{SELECTED_KEY} AND ({garmin_raw_scope(table, pg)})"


def _changes(table: str) -> bool:
    return table in _BASE.DIRECT_COLUMNS or table in (
        "apple_raw_records",
        "garmin_daily_projections",
        "garmin_raw_records",
        "garmin_record_observations",
    )


def _sighting_selected(operation: str, pg: bool) -> str:
    previous = _BASE.last_seen_sql(
        "r",
        "CASE WHEN NEW.raw_id = OLD.raw_id THEN OLD.last_seen_at END"
        if operation == "UPDATE"
        else "NULL",
    )
    current = _BASE.last_seen_sql("r", "NEW.last_seen_at")
    rival = _BASE.last_seen_sql("rival", "s.last_seen_at")
    platform = _BASE._summary_platform("r", pg)
    other_platform = _BASE._summary_platform("rival", pg)
    return f"""EXISTS (SELECT 1 FROM raw_health_data r
      WHERE r.id = NEW.raw_id AND r.data_type IN ({_BASE.DAILY})
        AND {current} > {previous}
        AND {_BASE._civil("r.source_start_time")} AND {_BASE._eligible_summary("r")}
        AND EXISTS (SELECT 1 FROM raw_health_data rival
          LEFT JOIN raw_health_data_seen s ON s.raw_id = rival.id
          WHERE rival.data_type = r.data_type AND rival.source_start_time = r.source_start_time
            AND rival.id <> r.id AND {_BASE._eligible_summary("rival")}
            AND ({platform} = {other_platform}
              OR {platform} IS NULL OR {other_platform} IS NULL)
            AND ({previous}, r.google_data_point_id) < ({rival}, rival.google_data_point_id)
            AND ({rival}, rival.google_data_point_id) < ({current}, r.google_data_point_id)))"""


def _withdrawn_sighting(operation: str) -> str:
    remaining = (
        "CASE WHEN NEW.raw_id = OLD.raw_id THEN NEW.last_seen_at END"
        if operation == "UPDATE"
        else "NULL"
    )
    previous = _BASE.last_seen_sql("r", "OLD.last_seen_at")
    current = _BASE.last_seen_sql("r", remaining)
    return f"""EXISTS (SELECT 1 FROM raw_health_data r
      WHERE r.id = OLD.raw_id AND r.data_type IN ({_BASE.DAILY})
        AND ({current}) < ({previous})
        AND {_BASE._civil("r.source_start_time")} AND {_BASE._eligible_summary("r")})"""


def _sighting_change() -> str:
    return "NEW.last_seen_at IS DISTINCT FROM OLD.last_seen_at OR NEW.raw_id <> OLD.raw_id"


def _sighting_predicate(operation: str, pg: bool) -> str:
    withdrawn = _withdrawn_sighting(operation)
    scope = (
        f"({withdrawn}) OR ({_sighting_selected(operation, pg)})"
        if operation == "UPDATE"
        else withdrawn
    )
    return f"{SELECTED_KEY} AND ({scope})"


def _sighting_pg_body(operation: str) -> str:
    ids = "OLD.raw_id, NEW.raw_id" if operation == "UPDATE" else "OLD.raw_id"
    return _BASE._public_sql(f"""
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.raw_health_data r
          WHERE r.id IN ({ids}) AND r.data_type IN ({_BASE.DAILY})) THEN
        RETURN NULL;
    END IF;
    PERFORM pg_advisory_xact_lock_shared({BUILD_LOCK});
    INSERT INTO public.{PENDING_TABLE} (xact, day, timezone, method)
      SELECT pg_current_xact_id()::text::bigint, d.day, d.timezone, d.method
      FROM derived_days d WHERE {_sighting_predicate(operation, True)}
      ON CONFLICT DO NOTHING;
    RETURN NULL;
END
""")


def _sighting_operations():
    yield "UPDATE", _sighting_change()
    yield "DELETE", ""


def _immediate_triggers():
    triggers = {}
    for table, operation, changed in _BASE._selected_operations():
        if not _changes(table):
            continue
        name = f"derived_{table}_{operation.lower()}"
        if table == "apple_raw_records":
            changed = apple_raw_condition()
        elif table not in _BASE.DIRECT_COLUMNS:
            changed = ""
        condition = f" WHEN ({changed})" if changed else ""
        where = re.sub(r"\bd\.", "derived_days.", _predicate(table, operation, pg=False))
        triggers[name] = (
            table,
            f"CREATE TRIGGER {name} AFTER {operation} ON {table}{condition}"
            f" BEGIN UPDATE derived_days SET revision = revision + 1 WHERE {where}; END",
        )
    name = "derived_raw_health_data_update"
    table, old = _BASE.SQLITE_TRIGGER_SQL[name]
    begin = " BEGIN UPDATE derived_days SET revision = revision + 1 WHERE "
    header, where = old.split(begin, 1)
    changed = header.split(" WHEN (", 1)[1].removesuffix(")")
    sighting = re.sub(r"\bd\.", "derived_days.", _raw_update_scope(False))
    when = header.replace(
        " WHEN (",
        f" WHEN ((NEW.data_type IN ({_BASE._DEFERRED.DERIVED_TYPES}) "
        f"AND ({raw_evidence_update()})) OR ",
        1,
    )
    where = where.removesuffix("; END")
    triggers[name] = (table, f"{when}{begin}(({where}) AND ({changed})) OR {sighting}; END")
    for table in MANUAL_TABLES:
        name = f"derived_{table}_insert"
        begin = " BEGIN UPDATE derived_days SET revision = revision + 1 WHERE "
        header, legacy = _BASE.SQLITE_TRIGGER_SQL[name][1].split(begin, 1)
        where = manual_predicate(table, legacy.removesuffix("; END"))
        where = re.sub(r"\bd\.", "derived_days.", where)
        triggers[name] = (table, f"{header}{begin}{where}; END")
    for operation, changed in _sighting_operations():
        name = f"derived_raw_health_data_seen_{operation.lower()}"
        condition = f" WHEN ({changed})" if changed else ""
        where = re.sub(r"\bd\.", "derived_days.", _sighting_predicate(operation, False))
        triggers[name] = (
            "raw_health_data_seen",
            f"CREATE TRIGGER {name} AFTER {operation} ON raw_health_data_seen{condition}"
            f" BEGIN UPDATE derived_days SET revision = revision + 1 WHERE {where}; END",
        )
    return triggers


def _postgres_triggers():
    triggers, functions = {}, {}
    qualify = _BASE._public_sql
    for table, operation, _ in _BASE._selected_operations():
        if not _changes(table):
            continue
        name = f"derived_{table}_{operation.lower()}"
        function = f"healthos_{name}"
        previous = _BASE.PG_TRIGGERS[name][1]
        if table == "garmin_daily_projections":
            triggers[name] = (
                table,
                f"CREATE TRIGGER {name} AFTER INSERT ON {table} "
                "REFERENCING NEW TABLE AS incoming FOR EACH STATEMENT "
                f"EXECUTE FUNCTION {function}()",
            )
            functions[function] = qualify(projection_statement(PENDING_TABLE, BUILD_LOCK))
            continue
        if table == "garmin_raw_records":
            previous = previous.split(" WHEN (", 1)[0] + f" EXECUTE FUNCTION {function}()"
        triggers[name] = (table, previous)
        if table == "apple_raw_records":
            functions[function] = qualify(apple_raw_statement(PENDING_TABLE, _BASE.BUILD_LOCK))
            continue
        old_where = qualify(_BASE._selected_predicate(table, operation, pg=True))
        functions[function] = _BASE.PG_FUNCTIONS[function].replace(
            old_where, qualify(_predicate(table, operation, pg=True)), 1
        )
    name = "derived_raw_health_data_update"
    function = f"healthos_{name}"
    table, sql = _BASE._DEFERRED.TRIGGER_SQL[name]
    sql, functions[function] = _raw_sighting_statement(
        sql, _BASE._DEFERRED.FUNCTION_BODIES[function]
    )
    triggers[name] = (table, sql)
    for table in MANUAL_TABLES:
        name = f"derived_{table}_insert"
        function = f"healthos_{name}"
        functions[function] = _manual_body(table, _BASE._DEFERRED.FUNCTION_BODIES[function])
        triggers[name] = _BASE._DEFERRED.TRIGGER_SQL[name]
    for operation, changed in _sighting_operations():
        name = f"derived_raw_health_data_seen_{operation.lower()}"
        function = f"healthos_{name}"
        condition = f" WHEN ({changed})" if changed else ""
        triggers[name] = (
            "raw_health_data_seen",
            f"CREATE TRIGGER {name} AFTER {operation} ON raw_health_data_seen FOR EACH ROW"
            f"{condition} EXECUTE FUNCTION {function}()",
        )
        functions[function] = _sighting_pg_body(operation)
    return triggers, functions


_NEW_IMMEDIATE = _immediate_triggers()
_NEW_PG, _NEW_FUNCTIONS = _postgres_triggers()
IMMEDIATE_TRIGGERS = {**_BASE.IMMEDIATE_TRIGGERS, **_NEW_IMMEDIATE}
SQLITE_TRIGGER_SQL = {**_BASE.SQLITE_TRIGGER_SQL, **_NEW_IMMEDIATE}
PG_TRIGGERS = {**_BASE.PG_TRIGGERS, **_NEW_PG}
PG_FUNCTIONS = {**_BASE.PG_FUNCTIONS, **_NEW_FUNCTIONS}
LOCKED_TABLES = tuple(sorted({PENDING_TABLE, *(table for table, _ in _NEW_PG.values())}))


def _replace_test_engine(triggers):
    for name in triggers:
        if name != SIGHTING_DELETE:
            op.execute(f"DROP TRIGGER {name}")
    for _, sql in triggers.values():
        op.execute(sa.DDL(sql))


def upgrade() -> None:
    pg = op.get_context().dialect.name == "postgresql"
    if pg:
        _lock_tables()
        _BASE._replace_pg(_NEW_FUNCTIONS, _NEW_PG)
    else:
        _replace_test_engine(_NEW_IMMEDIATE)
    table = "public.derived_days" if pg else "derived_days"
    op.execute(f"UPDATE {table} AS d SET revision = revision + 1 WHERE {SELECTED_KEY}")


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError(f"{PENDING_TABLE} must be checked before an online downgrade")
    pg = op.get_context().dialect.name == "postgresql"
    if pg:
        _lock_tables(downgrade=True)
    table = f"public.{PENDING_TABLE}" if pg else PENDING_TABLE
    pending = op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {table}"))
    if pending:
        raise RuntimeError(f"{PENDING_TABLE} holds {pending} row(s); rebuild derived days first.")
    if pg:
        op.execute(f"DROP TRIGGER {SIGHTING_DELETE} ON public.{SIGHTING_TABLE}")
        op.execute(f"DROP FUNCTION public.healthos_{SIGHTING_DELETE}()")
        _BASE._replace_pg(
            {
                name: _BASE.PG_FUNCTIONS.get(name) or _BASE._DEFERRED.FUNCTION_BODIES[name]
                for name in _NEW_FUNCTIONS
                if name != f"healthos_{SIGHTING_DELETE}"
            },
            {
                name: _BASE.PG_TRIGGERS.get(name) or _BASE._DEFERRED.TRIGGER_SQL[name]
                for name in _NEW_PG
                if name != SIGHTING_DELETE
            },
        )
    else:
        op.execute(f"DROP TRIGGER {SIGHTING_DELETE}")
        _replace_test_engine(
            {
                name: _BASE.SQLITE_TRIGGER_SQL[name]
                for name in _NEW_IMMEDIATE
                if name != SIGHTING_DELETE
            }
        )
