"""Pinned migration checkpoints and the tables added since the historical core."""

import re
from importlib import import_module

from alembic import command
from sqlalchemy import inspect, text

CORE_0042 = "20261120_0042"
PLUGIN_BASE = "20261121_0043"
RECEIVER_GRANTS = "20261121_0044"
PROJECTION_WIDTH = "20261121_0045"
MANAGED_WORK = "20261122_0046"
PLUGIN_SENDING = "20261122_0047"
APPLE_CORE = "20261125_0048_apple_core"
METRIC_HISTORY = "20261126_0049_metric_history"
STEP_PROJECTION = "20261128_0050_step_projection"
RAW_SEEN = "20261128_0051_raw_seen"
COVERAGE_CELLS = "20261128_0052_coverage_cells"
PENDING_MISSES = "20261128_0053_pending_misses"
SLEEP_CHOICES = "20261203_0054_sleep_main_choices"
APPLE_PACKAGES = "20261203_0055_apple_packages"
CONTEXT_JOURNAL = "20261203_0056_context_journal"
READ_SOURCE = "20261203_0057_plugin_read_src"
SELECTED_DIRTY = "20261204_0058_selected_dirty"
SELECTED_INPUTS = "20261204_0059_selected_inputs"
NO_REPLACE = "20261208_0060_no_replace"
PACKAGE_IMPORTS = "20261208_0061_package_imports"
PLUGIN_NO_REPLACE = "20261211_0062_plugin_no_replace"
DAILY_VALIDITY = "20261213_0063_daily_validity"
TOKEN_PLACEHOLDER = "20261227_0064_token_placeholder"
TOKEN_REWRITE = "20261227_0065_token_rewrite"
HEAD = "20261227_0066_weight_provider"
TOKEN_REWRITE_MIGRATION = import_module(f"migrations.versions.{TOKEN_REWRITE}")
TOKEN_PLACEHOLDER_MIGRATION = import_module(f"migrations.versions.{TOKEN_PLACEHOLDER}")
DAILY_VALIDITY_MIGRATION = import_module(f"migrations.versions.{DAILY_VALIDITY}")
NO_REPLACE_MIGRATION = import_module(f"migrations.versions.{NO_REPLACE}")
PACKAGE_IMPORT_MIGRATION = import_module(f"migrations.versions.{PACKAGE_IMPORTS}")
PLUGIN_NO_REPLACE_MIGRATION = import_module(f"migrations.versions.{PLUGIN_NO_REPLACE}")
PREVIOUS_SELECTED_MIGRATION = import_module(f"migrations.versions.{SELECTED_DIRTY}")
SELECTED_MIGRATION = import_module(f"migrations.versions.{SELECTED_INPUTS}")
METRIC_HISTORY_TABLES = frozenset({"plugin_metric_results"})
RAW_SEEN_TABLES = frozenset({"raw_health_data_seen"})
PENDING_MISS_TABLES = frozenset({"raw_health_data_pending_misses"})
SLEEP_CHOICE_TABLES = frozenset({"sleep_main_choice_events"})
APPLE_PACKAGE_TABLES = frozenset({"apple_import_packages", "apple_import_package_members"})
CONTEXT_JOURNAL_TABLES = frozenset({"context_journal_entries", "context_journal_labels"})
READ_SOURCE_TABLES = frozenset({"plugin_read_source_grants"})
PACKAGE_IMPORT_TABLES = frozenset({"package_imports"})
# 0063: the sparse civil-day index of Google summaries.
DAILY_VALIDITY_TABLES = frozenset({"google_summary_discordant_days"})
REDACTION_TABLES = frozenset({"archive_redactions"})
# 0051 also replaces the history view (a current row's last_seen_at reads the sightings):
# schema snapshots from before it differ in that view.
RAW_SEEN_VIEWS = frozenset({"raw_health_data_history"})


RAW_SEEN_FOREIGN_KEY = "fk_raw_health_data_seen_raw_id_raw_health_data"
PENDING_MISS_FOREIGN_KEY = "fk_raw_health_data_pending_misses_raw_id_raw_health_data"
RAW_SEEN_FK_TRIGGERS = text(
    "SELECT t.tgname FROM pg_trigger t JOIN pg_constraint c ON c.oid = t.tgconstraint "
    "WHERE c.conname = :name AND t.tgrelid = 'raw_health_data'::regclass"
)


def without_weight_provider_index(rows):
    """Check the one added index before comparing every older SQLite schema object."""
    name = "ix_weight_provider_timestamp"
    (index,) = [row for row in rows if row.name == name]
    assert index.tbl_name == "weight"
    assert index.sql == f"CREATE INDEX {name} ON weight (provider, timestamp)"
    return [row for row in rows if row.name != name]


def raw_seen_foreign_key_triggers(connection) -> frozenset[str]:
    """The two internal triggers PostgreSQL adds to ``raw_health_data`` for each of 0051's and
    0053's foreign keys (``ON DELETE``/``ON UPDATE NO ACTION``, named after their oid)."""
    found = frozenset()
    for name in (RAW_SEEN_FOREIGN_KEY, PENDING_MISS_FOREIGN_KEY):
        own = frozenset(connection.execute(RAW_SEEN_FK_TRIGGERS, {"name": name}).scalars())
        assert len(own) == 2, (name, own)
        found |= own
    return found


def daily_validity_core_triggers(connection) -> frozenset[str]:
    """What 0063 adds to ``raw_health_data``: the two sync triggers of the civil-day index
    (the product's own declaration) and the two internal triggers of the index table's
    foreign key to it."""
    from app.models.google_civil_days import SYNC_TRIGGERS, GoogleSummaryDiscordantDay

    (key,) = (
        constraint.name
        for constraint in GoogleSummaryDiscordantDay.__table__.foreign_key_constraints
    )
    own = frozenset(connection.execute(RAW_SEEN_FK_TRIGGERS, {"name": key}).scalars())
    assert len(own) == 2, (key, own)
    return frozenset(SYNC_TRIGGERS) | own


def _without_relation(definition: str) -> str:
    # pg_get_triggerdef names the (schema-qualified) table right after the events.
    return " ".join(re.sub(r" ON \S+ ", " ON <table> ", definition, count=1).split())


def selected_replaced_core_triggers(connection, rows):
    """``rows`` (``oid, tgname, tgenabled, tgfoid, pg_get_triggerdef``) of core tables at
    head, with each trigger 0059 replaces in place checked and set apart.

    0059 redefines ``derived_raw_health_data_update`` with CREATE OR REPLACE: the trigger
    keeps its object and its function, and its definition and function body must be
    the head definitions (as this server deparses them, on an empty copy of the table). Returns
    the remaining rows, which later migrations must leave as they were, and the replaced
    rows' (oid, name, enabled, function oid), which must equal the earlier ones.
    """
    replaced = {
        name: sql
        for name, (table, sql) in SELECTED_MIGRATION.PG_TRIGGERS.items()
        if name in PREVIOUS_SELECTED_MIGRATION._DEFERRED.TRIGGER_SQL
        and table in ("raw_health_data", "raw_health_data_versions")
        and sql != PREVIOUS_SELECTED_MIGRATION._DEFERRED.TRIGGER_SQL[name][1]
    }
    assert replaced, "0059 no longer replaces a core trigger: drop this helper"
    kept, objects = [], []
    with connection.begin_nested() as savepoint:
        for name, sql in replaced.items():
            table = SELECTED_MIGRATION.PG_TRIGGERS[name][0]
            copy = f"healthos_expected_{table}"
            connection.exec_driver_sql(f"CREATE TEMP TABLE {copy} (LIKE {table})")
            connection.exec_driver_sql(sql.replace(f" ON {table} ", f" ON pg_temp.{copy} ", 1))
        expected = {
            name: _without_relation(definition)
            for name, definition in connection.exec_driver_sql(
                "SELECT t.tgname, pg_get_triggerdef(t.oid) FROM pg_trigger t JOIN pg_class c "
                "ON c.oid = t.tgrelid WHERE starts_with(c.relname, 'healthos_expected_')"
            )
        }
        savepoint.rollback()
    for row in rows:
        if row.tgname not in replaced:
            kept.append(row)
            continue
        assert _without_relation(row.pg_get_triggerdef) == expected[row.tgname], row.tgname
        body = connection.scalar(
            text("SELECT prosrc FROM pg_proc WHERE oid = :oid"), {"oid": row.tgfoid}
        )
        assert body == DAILY_VALIDITY_MIGRATION.PG_FUNCTIONS[f"healthos_{row.tgname}"], row.tgname
        objects.append((row.oid, row.tgname, row.tgenabled, row.tgfoid))
    assert {name for _, name, _, _ in objects} == set(replaced)
    return kept, objects


def assert_schema_preserved(before, after, *, at_head: bool = False) -> None:
    """Compare earlier schema rows exactly, checking each replaced definition at head."""
    if not at_head:
        assert set(before) <= set(after)
        return
    newer = DAILY_VALIDITY_MIGRATION.IMMEDIATE_TRIGGERS
    replaced = RAW_SEEN_VIEWS | newer.keys()
    current = {row.name: row.sql for row in after if row.name in replaced}
    for name, (_, sql) in newer.items():
        assert current.get(name) == sql, name
    for name in RAW_SEEN_VIEWS:
        assert "raw_health_data_seen" in current[name], name
    assert {row for row in before if row.name not in replaced} <= set(after)


STEP_PACKET_TABLES = frozenset(
    {"google_step_hours", "google_step_pending", "google_step_projection_state"}
)
COVERAGE_TABLES = frozenset(
    {"coverage_dirty", "coverage_hours", "coverage_projection_state", "coverage_sources"}
)


def step_packet_triggers(tables) -> frozenset[str]:
    """0050's step packet and 0052's coverage cell triggers on ``tables`` (their frozen
    definitions, PostgreSQL only).

    They are the only triggers a core archive or normalized table gained after the plugin chain:
    checks that every earlier trigger survives later migrations unchanged set them apart.
    """
    return frozenset(
        name
        for revision in (STEP_PROJECTION, COVERAGE_CELLS)
        for name, (table, _) in import_module(f"migrations.versions.{revision}").TRIGGERS.items()
        if table in tables
    )


APPLE_TABLES = frozenset({"apple_payloads", "apple_imports", "apple_raw_records", "apple_sources"})
PLUGIN_TABLES = frozenset(
    {
        "plugin_send_grants",
        "plugin_send_deliveries",
        "plugin_job_runs",
        "plugin_event_cursors",
        "plugin_runtime_capacity",
        "installed_plugins",
        "plugin_projection_outputs",
        "plugin_versions",
        "plugin_operations",
        "plugin_audit",
        "plugin_settings",
        "plugin_activation_slot",
        "plugin_catalog_snapshots",
        "plugin_applied_revisions",
        "plugin_event_outbox",
        "plugin_event_deliveries",
        "plugin_restart_sessions",
        "plugin_payloads",
        "plugin_payload_chunks",
        "plugin_import_operations",
        "plugin_records",
        "plugin_observations",
        "plugin_legacy_archives",
        "plugin_webhook_deliveries",
    }
)


def upgrade_through_plugin_tables(config, engine, before, historical_additions):
    command.upgrade(config, CORE_0042)
    historical = set(inspect(engine).get_table_names())
    assert historical == before | historical_additions
    command.upgrade(config, "head")
    assert (
        set(inspect(engine).get_table_names())
        == historical
        | PLUGIN_TABLES
        | APPLE_TABLES
        | METRIC_HISTORY_TABLES
        | STEP_PACKET_TABLES
        | RAW_SEEN_TABLES
        | COVERAGE_TABLES
        | PENDING_MISS_TABLES
        | SLEEP_CHOICE_TABLES
        | APPLE_PACKAGE_TABLES
        | CONTEXT_JOURNAL_TABLES
        | READ_SOURCE_TABLES
        | PACKAGE_IMPORT_TABLES
        | DAILY_VALIDITY_TABLES
        | REDACTION_TABLES
    )
    command.check(config)


def assert_known_heads_merge(config, engine):
    branch_heads = ["20261108_0028", "20261109_p001"]
    for revision in branch_heads:
        command.upgrade(config, revision)
    query = "SELECT version_num FROM alembic_version ORDER BY version_num"
    with engine.connect() as connection:
        assert connection.exec_driver_sql(query).scalars().all() == branch_heads
    command.upgrade(config, "head")
    with engine.connect() as connection:
        assert connection.exec_driver_sql(query).scalars().all() == [HEAD]


def assert_weight_index_cycle(config, engine):
    """The provider index comes and goes without replacing the existing weight indexes."""

    def indexes():
        return {
            row["name"]: tuple(row["column_names"]) for row in inspect(engine).get_indexes("weight")
        }

    command.upgrade(config, TOKEN_REWRITE)
    before = indexes()
    name = "ix_weight_provider_timestamp"
    assert name not in before
    command.upgrade(config, "20261227_0066_weight_provider")
    assert indexes() == {**before, name: ("provider", "timestamp")}
    command.downgrade(config, TOKEN_REWRITE)
    assert indexes() == before
