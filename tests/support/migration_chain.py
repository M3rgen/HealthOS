"""Pinned migration checkpoints and the tables added since the historical core."""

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
HEAD = PENDING_MISSES
METRIC_HISTORY_TABLES = frozenset({"plugin_metric_results"})
RAW_SEEN_TABLES = frozenset({"raw_health_data_seen"})
PENDING_MISS_TABLES = frozenset({"raw_health_data_pending_misses"})
# 0051 also replaces the history view (a current row's last_seen_at reads the sightings):
# schema snapshots from before it differ in that view.
RAW_SEEN_VIEWS = frozenset({"raw_health_data_history"})


RAW_SEEN_FOREIGN_KEY = "fk_raw_health_data_seen_raw_id_raw_health_data"
PENDING_MISS_FOREIGN_KEY = "fk_raw_health_data_pending_misses_raw_id_raw_health_data"
RAW_SEEN_FK_TRIGGERS = text(
    "SELECT t.tgname FROM pg_trigger t JOIN pg_constraint c ON c.oid = t.tgconstraint "
    "WHERE c.conname = :name AND t.tgrelid = 'raw_health_data'::regclass"
)


def raw_seen_foreign_key_triggers(connection) -> frozenset[str]:
    """The two internal triggers PostgreSQL adds to ``raw_health_data`` for each of 0051's and
    0053's foreign keys (``ON DELETE``/``ON UPDATE NO ACTION``, named after their oid)."""
    found = frozenset()
    for name in (RAW_SEEN_FOREIGN_KEY, PENDING_MISS_FOREIGN_KEY):
        own = frozenset(connection.execute(RAW_SEEN_FK_TRIGGERS, {"name": name}).scalars())
        assert len(own) == 2, (name, own)
        found |= own
    return found


def without_raw_seen_views(rows) -> set:
    """Schema rows (sqlite_master tuples naming the object) other than the views 0051 replaced:
    an older revision's schema is a subset of head's apart from them."""
    return {row for row in rows if not RAW_SEEN_VIEWS & set(row)}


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
