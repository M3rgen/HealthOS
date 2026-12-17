"""SQL scopes used by the selected-day Apple readers and their input ledger."""

SELECTED_KEY = "substr(d.method, 1, 16) = 'source-daily/15:'"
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
    # Within this attempt, the reader widens for a stage group (asleep or awake: it widens
    # before asking whether the group measured sleep) ending on the requested day whose
    # first stage is close to the lower edge.
    asleep = _stage_labels("piece", ("core", "deep", "rem", "asleep"))
    channel = _sleep_channel("piece", pg)
    close = _shift_hours("reach.since", "1", pg)
    gap = _shift_hours("prior_end", "1", pg)
    wake = wake_scope("max(end_time)")
    # Latest HAE evidence can remove a stage from the normalized group.
    possible = f"max(CASE WHEN {wake_scope('end_time')} THEN 1 ELSE 0 END) = 1"
    wake = f"(({wake}) OR ({possible}))"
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
      HAVING min(start_time) < {close}
        AND {wake})"""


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
    widens = _sleep_widens(lookahead, pg)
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
          WHERE reach.since > {minimum} AND {widens}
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


def _latest_input(raw: str) -> str:
    return f"""NOT EXISTS (SELECT 1 FROM apple_raw_records v
      WHERE v.channel = {raw}.channel AND v.kind = {raw}.kind AND v.key = {raw}.key
        AND v.id > {raw}.id)"""


def _raw_effect(table: str, raw: str, *, pg: bool) -> str:
    witness = _single_origin_changes(raw, incoming=pg)
    if table == "sleep_sessions":
        latest = f"({raw}.channel = 'hae' AND {_latest_input(raw)})"
        return f"""({latest} OR ({witness} AND CASE WHEN {_night("n", pg)}
          THEN {raw}.channel = 'hae' ELSE TRUE END))"""
    if table == "steps":
        latest = _latest_input(raw)
        return f"({witness} OR (({raw}.channel = 'hae' OR n.count = 0) AND {latest}))"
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


def _raw_sleep_scope(pg: bool) -> str:
    return _apple_sleep_scope("n", pg)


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
            else _raw_sleep_scope(False)
            if table == "sleep_sessions"
            else apple_normalized_scope(table, "n", False)
        )
        arms.append(f"""EXISTS (SELECT 1 FROM {table} n WHERE {apple_raw_match(table, "NEW")}
          AND {_raw_effect(table, "NEW", pg=False)} AND {scope})""")
    return " OR ".join(arms)


def _raw_statement_arm(table: str) -> str:
    fields = {
        "steps": "n.start_time, n.end_time, n.google_data_point_id",
        "sleep_sessions": "n.start_time, n.end_time, n.source_record_id, r.channel = 'hae' AS hae",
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
        OR EXISTS (SELECT 1 FROM sleep_input n WHERE {_raw_sleep_scope(True)})
        OR EXISTS (SELECT 1 FROM steps_input n WHERE {_raw_step_scope(True)}))
      ON CONFLICT DO NOTHING;
    RETURN NULL;
END
"""
