"""The additive step packet migration freezes the runtime invalidation contract; the reader
and builder keep their packets on PostgreSQL and every SQLite read on the raw reader."""

import hashlib
from datetime import UTC, datetime, timedelta
from importlib import import_module

import pytest
from sqlalchemy import literal_column
from sqlalchemy.dialects import postgresql
from support.pg_backend import BACKEND

from app.db.downgrade_guard import DISPOSABLE_TABLES
from app.models import step_invalidation, step_projection
from app.services.readers import step_maintenance, step_packets

T0 = datetime(2026, 3, 29, tzinfo=UTC)


def test_frozen_migration_matches_runtime_and_preserves_archive_protection():
    migration = import_module("migrations.versions.20261128_0050_step_projection")
    assert migration.TRIGGERS == step_invalidation.GUARDS.pg
    assert migration.FUNCTIONS == step_invalidation.GUARDS.functions
    assert migration.down_revision == "20261126_0049_metric_history"
    # The runtime SQL helpers and the frozen copies are the same text.
    assert migration.hours_sql("a.s", "a.e") == step_projection.hours_sql("a.s", "a.e")
    assert {"google_step_hours", "google_step_projection_state"} <= DISPOSABLE_TABLES
    assert not {"raw_health_data", "steps", "raw_health_data_supersessions"} & DISPOSABLE_TABLES


def test_unchanged_refetch_columns_never_reach_the_hour_bump():
    # last_seen_at and updated_at change on every refetch; only read columns may bump.
    update = step_invalidation.GUARDS.functions["healthos_step_raw_health_data_update"]
    guard = update.split("THEN RETURN NULL")[0]
    assert "last_seen_at" not in update and "updated_at" not in update
    for column in step_invalidation.TABLES["raw_health_data"]:
        assert f"OLD.{column} IS DISTINCT FROM NEW.{column}" in guard
    assert "source_end_time" in guard  # steps reach every hour up to their end
    # Short WHEN clauses: other data types call no function.
    for name, (table, sql) in step_invalidation.GUARDS.pg.items():
        if table == "raw_health_data":
            assert "WHEN (NEW.data_type = 'steps'" in sql or "WHEN (OLD.data_type" in sql, name


def test_every_hour_bump_is_fenced_before_the_row_changes():
    # Builds read a REPEATABLE READ snapshot without any lock; only the builder's short write
    # holds this fence, exclusive (tried, never queued for). A writer takes it shared before
    # its first bump, so writer and builder never hold hour rows the other waits for (the
    # deadlock of a writer bumping in row order against a builder writing in its own order),
    # while writers still never wait for each other on it.
    guards = step_invalidation.GUARDS
    lock = f"PERFORM pg_advisory_xact_lock_shared({step_invalidation.STEP_LOCK})"
    bumps = {
        name: definition
        for name, definition in guards.pg.items()
        if name.startswith("step_") and not name.endswith("_fence")
    }
    assert len(bumps) == 4 * 3
    for name, (table, sql) in bumps.items():
        fence_table, fence_sql = guards.pg[f"{name}_fence"]
        when = sql.split(" WHEN ", 1)[1].split(" EXECUTE FUNCTION ", 1)[0]
        assert fence_table == table and " BEFORE " in fence_sql and f" WHEN {when} " in fence_sql
        fence = guards.functions[fence_sql.rsplit("EXECUTE FUNCTION ", 1)[1].removesuffix("()")]
        bump = guards.functions[f"healthos_{name}"]
        if "IF NOT (" in bump:  # an UPDATE of unread columns neither bumps nor waits
            changed = bump.split("IF NOT (", 1)[1].split(") THEN RETURN NULL", 1)[0]
            assert f"IF {changed} THEN {lock};" in fence
        else:
            assert f"\n    {lock};" in fence
    assert (
        guards.functions["healthos_step_truncate"]
        .split("UPDATE", 1)[0]
        .strip()
        .endswith(f"{lock};")
    )
    assert step_maintenance.STEP_LOCK == step_invalidation.STEP_LOCK


def test_sql_and_expression_hours_rules_compile_alike():
    def squeeze(sql: str) -> str:
        return "".join(sql.split()).replace("(", "").replace(")", "")

    left, right = literal_column("r.s"), literal_column("r.e")
    expression = str(
        step_projection.touched_hours(left, right).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    # The builder's packets and the triggers' dirty hours follow one rule.
    assert squeeze(expression) == squeeze(step_projection.hours_sql("r.s", "r.e"))


def test_reader_statement_gates_every_condition_in_one_statement():
    lo = T0
    sql = str(
        step_packets.statement(lo, lo + timedelta(days=1), lo, lo + timedelta(days=1)).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert sql.count("SELECT") >= 5 and sql.startswith("SELECT gate.ok")
    for part in (
        "ix_raw_health_data_long_steps' AND i.indisvalid",  # unpacked probe uses its index
        "google_step_projection_state.filled_from <=",
        "built_revision != google_step_hours_2.revision",
        "interval '31 days'",
        "sha256(convert_to(CAST(google_step_hours_1.samples AS TEXT), 'UTF8'))",
    ):
        assert part in sql, part
    # CASE fixes the order: the archive probe is last.
    assert sql.index("filled_from") < sql.index("raw_health_data_1.data_type = 'steps'")


def test_packet_evidence_uses_start_ranges_after_the_first_hour():
    stop = T0 + timedelta(days=7)
    sql = str(
        step_packets.statement(T0, stop, T0, stop, with_evidence=True).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    hourly, by_id = sql.split(" END, (SELECT jsonb_object_agg", 1)
    assert "coalesce(CASE WHEN (google_step_hours_1.bucket !=" in hourly
    assert "raw_health_data.id = CAST(" in by_id
    assert "CAST(raw_health_data.id AS TEXT) = (" in hourly
    assert "raw_health_data.data_type = 'steps'" in hourly
    assert "raw_health_data.source_start_time >= google_step_hours_1.bucket" in hourly
    assert "raw_health_data.source_start_time < google_step_hours_1.bucket +" in hourly
    assert "HAVING count(*) = jsonb_array_length(google_step_hours_1.samples)" in hourly


def test_builder_reads_the_dashboard_eligibility_and_every_window_part():
    sql = str(
        step_maintenance.contents(T0, T0 + timedelta(days=1)).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert sql.count("UNION ALL") == 3
    assert "JOIN LATERAL generate_series(" in sql and "AS h_1(bucket)" in sql
    assert "ORDER BY step_rows.s, step_rows.key, step_rows.id" in sql
    assert "raw_health_data_1.source_end_time <= '2026-03-29 00:00:00+00:00'" in sql
    assert "old_google_data_point_id = steps.google_data_point_id" in sql  # key_held_elsewhere


def test_empty_packet_digest_is_the_database_one():
    assert step_maintenance.EMPTY == ("[]", hashlib.sha256(b"[]").hexdigest())


def test_consecutive_hours_are_read_as_ranges():
    hour = timedelta(hours=1)
    hours = [T0 + 5 * hour, T0, T0 + hour, T0 + 2 * hour, T0 + 7 * hour, T0 + 6 * hour]
    assert step_maintenance.runs(hours) == [(T0, T0 + 3 * hour), (T0 + 5 * hour, T0 + 8 * hour)]
    assert step_maintenance.runs([]) == []


@pytest.mark.parametrize("limit", [0, 169])
async def test_refresh_limit_is_bounded(limit):
    with pytest.raises(ValueError):
        await step_maintenance.refresh_step_hours(None, limit=limit)  # type: ignore[arg-type]


async def test_packets_exist_on_postgresql_only(sessions):
    """SQLite has the tables but no triggers: it never builds and every read stays raw. On a
    migrated PostgreSQL an empty archive is filled at once and reads an empty window."""
    postgres = BACKEND == "postgres"
    assert await step_maintenance.refresh_step_hours(sessions) == 0
    assert await step_maintenance.fill_is_ready(sessions) is postgres
    found: list | None = []
    async with sessions() as session:
        try:
            async for record in step_packets.packed_documents(
                session, T0, T0, T0, lambda a, b: True
            ):
                found.append(record)  # type: ignore[union-attr]
        except step_packets.PacketsUnusable:
            found = None
    assert found == ([] if postgres else None)
