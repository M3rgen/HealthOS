"""Every table the archive declares append-only really refuses change, on PostgreSQL.

The other guard tests compare trigger text with the models. This one asks the migrated database:
a row goes in, then UPDATE, DELETE and TRUNCATE must be refused, even in a replica session (the
setting that silences every trigger not marked ENABLE ALWAYS).
"""

from __future__ import annotations

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from support.migration_chain import NO_REPLACE, PACKAGE_IMPORTS, PLUGIN_NO_REPLACE, SELECTED_INPUTS

from app.db.guards import definitions

_, _, PROTECTIVE_TRIGGERS = definitions()

pytestmark = pytest.mark.integration

# What each guard's name promises; other guards allow narrow updates and have their own tests.
_REFUSALS = {
    "append_only": {"UPDATE", "DELETE"},
    "no_delete": {"DELETE"},
    "no_truncate": {"TRUNCATE"},
}
REFUSING: dict[str, set[str]] = {}
for _table, _trigger, _function in PROTECTIVE_TRIGGERS:
    _suffix = _trigger.removeprefix(f"{_table}_")
    if _function == "healthos_refuse_change" and _suffix in _REFUSALS:
        REFUSING.setdefault(_table, set()).update(_REFUSALS[_suffix])

# Values the generic filler cannot guess (each comes from a CHECK constraint).
VALUES = {
    "manual_measurement_flag_events": {"action": "'mark'"},
    "retrieval_events": {"kind": "'page'"},
    "raw_source_chains": {"from_fingerprint": "'a'", "to_fingerprint": "'b'"},
    "raw_source_pairs": {"first_fingerprint": "'a'", "second_fingerprint": "'b'"},
    "raw_source_agreements": {"first_fingerprint": "'a'", "second_fingerprint": "'b'"},
    "raw_source_decisions": {
        "first_fingerprint": "'a'",
        "second_fingerprint": "'b'",
        "decision": "'link'",
    },
    "webhook_events": {"raw_json": "'{}'"},
    "plugin_legacy_archives": {"evidence_type": "'record'"},
    "plugin_observations": {"event": "'delivery'"},
    "garmin_activity_files": {"size": "14"},
    "garmin_activity_file_results": {"status": "'not_found'"},
    "plugin_metric_results": {
        "owner_key": "repeat('a', 64)",
        "window_key": "repeat('b', 64)",
        "release_digest": "repeat('c', 64)",
        "input_digest": "repeat('d', 64)",
        "result_digest": "repeat('e', 64)",
        "window_start_us": "1",
        "window_stop_us": "2",
        "provenance": "'declared'",
        "cutoff_basis": "'invocation_start'",
        "value": "1",
    },
    "sleep_main_choice_events": {"action": "'main'"},
    "apple_import_packages": {"format": "'zip'", "member_list": "'complete'"},
    "apple_import_package_members": {"kind": "'main'"},
    "package_imports": {
        "manifest_sha256": "repeat('a', 64)",
        "format_version": "1",
        "source_app_version": "'0+unknown'",
        "source_alembic_heads": """'["20261208_0060_no_replace"]'""",
        # The space keeps text() from reading ":0" as a bind parameter.
        "table_counts": """'{"raw_api_responses": 0}'""",
        "result": "'passed'",
    },
    "context_journal_entries": {
        "kind": "'caffeine'",
        "answer": "'value'",
        "event_at": "'2026-01-01T00:00:00Z'",
        "event_precision": "'exact'",
        "timezone": "'UTC'",
        "utc_offset_minutes": "0",
    },
    "context_journal_labels": {
        "kind": "'medication'",
        "name_key": "convert_to('synthetic', 'UTF8')",
    },
}


def _literal(data_type: str, enum_label: str | None, max_length: int | None) -> str:
    if enum_label is not None:
        return f"'{enum_label}'"
    if data_type == "uuid":
        return "gen_random_uuid()"
    if "timestamp" in data_type:
        return "'2026-01-01T00:00:00Z'"
    if data_type == "date":
        return "'2026-01-01'"
    if data_type == "boolean":
        return "false"
    if data_type in {"integer", "bigint", "smallint", "numeric", "double precision", "real"}:
        return "1"
    if data_type == "jsonb" or data_type == "json":
        return "'{}'"
    if data_type == "bytea":
        return "'\\x00'"
    return "'" + "synthetic"[: max_length or 9] + "'"


async def _insert_row(connection, table: str) -> str:
    columns = (
        await connection.execute(
            text(
                """
                SELECT c.column_name, c.data_type, c.is_nullable, c.column_default,
                       c.character_maximum_length,
                       (SELECT e.enumlabel FROM pg_enum e
                         JOIN pg_type t ON t.oid = e.enumtypid
                        WHERE t.typname = c.udt_name
                        ORDER BY e.enumsortorder LIMIT 1) AS enum_label
                FROM information_schema.columns c
                WHERE c.table_name = :table AND c.table_schema = 'public'
                ORDER BY c.ordinal_position
                """
            ),
            {"table": table},
        )
    ).all()
    assert columns, f"{table} is not in the migrated schema"
    fixed = VALUES.get(table, {})
    required = [
        c
        for c in columns
        if c.column_name in fixed or (c.is_nullable == "NO" and c.column_default is None)
    ]
    names = ", ".join(c.column_name for c in required)
    values = ", ".join(
        fixed.get(c.column_name) or _literal(c.data_type, c.enum_label, c.character_maximum_length)
        for c in required
    )
    insert = (
        f"INSERT INTO {table} ({names}) VALUES ({values})"
        if required
        else f"INSERT INTO {table} DEFAULT VALUES"
    )
    await connection.execute(text(insert))
    return columns[0].column_name


async def _guarded(sessions, statement: str, table: str) -> None:
    async with sessions() as session:
        await session.execute(text("SET session_replication_role = replica"))
        with pytest.raises(DBAPIError) as refused:
            await session.execute(text(statement))
            pytest.fail(f"{table} accepted {statement}")
        # The guard's own message names the table: no other trigger or constraint answered.
        assert f"{table} keeps every record" in str(refused.value.orig)
        await session.rollback()


@pytest.mark.parametrize("table", sorted(REFUSING))
async def test_declared_guards_refuse_on_a_real_row(pg_sessions, table):
    async with pg_sessions() as session:
        await session.execute(text("SET session_replication_role = replica"))
        column = await _insert_row(session, table)
        await session.commit()
    if "UPDATE" in REFUSING[table]:
        await _guarded(pg_sessions, f"UPDATE {table} SET {column} = {column}", table)
    if "DELETE" in REFUSING[table]:
        await _guarded(pg_sessions, f"DELETE FROM {table}", table)
    if "TRUNCATE" in REFUSING[table]:
        await _guarded(pg_sessions, f"TRUNCATE {table} CASCADE", table)
    async with pg_sessions() as session:
        assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 1


async def test_every_guard_is_enable_always_in_the_migrated_catalog(pg_sessions):
    async with pg_sessions() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT t.tgname, t.tgenabled::text FROM pg_trigger t "
                    "WHERE NOT t.tgisinternal AND t.tgname = ANY(:names)"
                ),
                {"names": [trigger for _, trigger, _ in PROTECTIVE_TRIGGERS]},
            )
        ).all()
    state = {name: enabled for name, enabled in rows}
    missing = [trigger for _, trigger, _ in PROTECTIVE_TRIGGERS if trigger not in state]
    assert not missing, f"declared but absent after migration: {missing}"
    weak = sorted(name for name, enabled in state.items() if enabled != "A")
    assert not weak, f"guards a replica session could bypass: {weak}"


async def _snapshot(pg_sessions, tables):
    async with pg_sessions() as session:
        stamp = await session.scalar(text("SELECT version_num FROM alembic_version"))
        catalog = (
            await session.execute(
                text("""
                    SELECT t.oid, t.tgrelid, t.tgenabled::text, pg_get_triggerdef(t.oid)
                    FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' ORDER BY t.oid
                """)
            )
        ).all()
        rows = {
            table: (await session.execute(text(f"SELECT * FROM {table}"))).all() for table in tables
        }
        return stamp, catalog, rows


async def test_replacement_migration_preserves_postgresql_guards_and_rows(pg_sessions, migrated):
    tables = ("manual_measurement_flag_events", "sleep_main_choice_events")
    command.downgrade(migrated, SELECTED_INPUTS)
    async with pg_sessions.begin() as session:
        for table in tables:
            await _insert_row(session, table)

    def snapshot():
        return _snapshot(pg_sessions, tables)

    before = await snapshot()
    assert before[0] == SELECTED_INPUTS
    assert all(len(rows) == 1 for rows in before[2].values())
    command.upgrade(migrated, NO_REPLACE)
    assert await snapshot() == (NO_REPLACE, *before[1:])
    for table in tables:
        await _guarded(
            pg_sessions,
            f"INSERT INTO {table} SELECT * FROM {table} "
            "ON CONFLICT (id) DO UPDATE SET action = excluded.action",
            table,
        )
    command.downgrade(migrated, SELECTED_INPUTS)
    assert await snapshot() == before
    command.upgrade(migrated, "head")


# Migration 0062's tables and their declared keys, written out here rather than read from it.
PLUGIN_KEYS = {
    "plugin_applied_revisions": "plugin_id, revision",
    "plugin_audit": "id",
    "plugin_event_outbox": "id",
    "plugin_payload_chunks": "stream_id, ordinal",
    "plugin_versions": "plugin_id, version",
}


async def test_plugin_replacement_migration_preserves_postgresql_guards_and_rows(
    pg_sessions, migrated
):
    command.downgrade(migrated, PACKAGE_IMPORTS)
    async with pg_sessions.begin() as session:
        # Invented rows without their owners: a replica session skips foreign keys only.
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        for table in PLUGIN_KEYS:
            await _insert_row(session, table)
    before = await _snapshot(pg_sessions, PLUGIN_KEYS)
    assert before[0] == PACKAGE_IMPORTS
    assert all(len(rows) == 1 for rows in before[2].values())
    command.upgrade(migrated, PLUGIN_NO_REPLACE)
    assert await _snapshot(pg_sessions, PLUGIN_KEYS) == (PLUGIN_NO_REPLACE, *before[1:])
    for table, key in PLUGIN_KEYS.items():
        first = key.split(",")[0]
        await _guarded(
            pg_sessions,
            f"INSERT INTO {table} SELECT * FROM {table} "
            f"ON CONFLICT ({key}) DO UPDATE SET {first} = excluded.{first}",
            table,
        )
    command.downgrade(migrated, PACKAGE_IMPORTS)
    assert await _snapshot(pg_sessions, PLUGIN_KEYS) == before
    command.upgrade(migrated, "head")
