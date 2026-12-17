"""SQL scopes for Garmin inputs and Google rows joined by the selected-day build."""

from .derived_apple_inputs import SELECTED_KEY, apple_normalized_scope, wake_scope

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
    # Explicit ISO: CAST(date AS TEXT) follows the writing session's DateStyle.
    return f"{ref}.source_record_id = '{kind}:' || to_char(d.day, 'YYYY-MM-DD')"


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


def _projected_inputs(kinds: tuple[str, ...], source: str) -> str:
    versions = []
    for kind in kinds:
        token = f"CAST(p.raw_record_ids -> {kind!r} AS TEXT)"
        spelling = f"CASE {token} WHEN '-0' THEN '0' ELSE {token} END"
        versions.append(f"SELECT ({_latest_projection(source, spelling)})")
    return " UNION ALL ".join(versions)


def projection_scope(*, batch: bool = False) -> str:
    ref = "outcome" if batch else "NEW"
    source = f"{ref}.source_record_id"
    before = f" AND p.id < {ref}.id"
    if batch:
        before += " AND NOT EXISTS (SELECT 1 FROM incoming i WHERE i.id = p.id)"
    prior = _latest_projection(source, "p.id", before=before)
    old_key = _latest_projection(source, "p.normalized_key", before=before)
    newest = _latest_projection(source, "p.id")
    # Compare the complete JSON text supplied to the reader's publication decoder.
    # Text extraction of individual members loses their JSON types and any extra members.
    old_publication = _latest_projection(source, "CAST(p.raw_record_ids AS TEXT)", before=before)
    changes = f"CAST({ref}.raw_record_ids AS TEXT) IS DISTINCT FROM ({old_publication})"
    arms = []
    for table in GARMIN_KINDS:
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


def _late_published_input() -> str:
    # Old projections may already name an immutable input ID. Its arrival changes
    # every in-window candidate using the outcome, even a quarantined candidate.
    # Matching the JSON spelling against a stored integer checks the type and range
    # without casting an untrusted publication token. The reader also accepts -0.
    return " OR ".join(
        f"""EXISTS (SELECT 1 FROM {table} n
          WHERE n.provider = 'GARMIN' AND {_garmin_scope(table, "n")}
            AND CAST(NEW.id AS TEXT) IN ({_projected_inputs(kinds, "n.source_record_id")}))"""
        for table, (_, kinds) in GARMIN_KINDS.items()
    )


def garmin_raw_scope(table: str) -> str:
    raw = "NEW" if table == "garmin_raw_records" else "r"
    matches = " OR ".join(_garmin_fallback(name, raw) for name in GARMIN_KINDS)
    if table == "garmin_raw_records":
        return f"""((({matches})
          AND ({_garmin_observed("NEW")}) IS NULL AND NEW.id = ({_garmin_legacy("NEW")}))
          OR {_late_published_input()})"""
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


# Any change of a daily summary's raw sighting: the reader ranks rivals by the later of the
# raw and the side time, and no condition on other rows can see a concurrent writer's change.
SIGHTING_CHANGED = "NEW.last_seen_at IS DISTINCT FROM OLD.last_seen_at"


def raw_evidence_scope() -> str:
    return f"""({SELECTED_KEY} AND (
      ((NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
          OR CAST(NEW.raw_json AS text) IS DISTINCT FROM CAST(OLD.raw_json AS text))
        AND ({_raw_evidence_scope()}))
      OR (NEW.data_type IN ({SUMMARY_TYPES}) AND {_civil_scope("NEW.source_start_time")}
        AND {SIGHTING_CHANGED})))"""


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
