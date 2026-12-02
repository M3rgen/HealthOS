"""The coverage hour cells: frozen invalidation DDL, the projected types, and the report read
from cells (pure: synthetic cells, no database). PostgreSQL behaviour against the raw reader is
in tests/integration/test_pg_coverage_projection.py."""

from datetime import UTC, date, datetime, timedelta
from importlib import import_module
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.dialects import postgresql

from app.db.downgrade_guard import DISPOSABLE_TABLES
from app.google_health.data_types import WAKE_DATED_TYPES, supported_data_types
from app.models import coverage_invalidation, coverage_projection
from app.services.readers import coverage_cells, coverage_maintenance
from app.services.readers.coverage_cells import Cell
from app.services.synchronization.coverage_projected import (
    one_local_day,
    presence_from_cells,
    whole_hour,
)
from app.services.synchronization.coverage_reading import METRICS, stream_of
from app.services.synchronization.coverage_types import Window

MIGRATION = "migrations.versions.20261128_0052_coverage_cells"
BRUSSELS = ZoneInfo("Europe/Brussels")
HOUR = timedelta(hours=1)
BAND = {"platform": "FITBIT", "device": {"displayName": "Synthetic band"}}
PHONE = {"platform": "ANDROID", "device": {"displayName": "Synthetic phone"}}
SPECS = supported_data_types()


def test_frozen_migration_matches_runtime_and_keeps_the_archive_protected():
    migration = import_module(MIGRATION)
    assert migration.TRIGGERS == coverage_invalidation.GUARDS.pg
    assert migration.FUNCTIONS == coverage_invalidation.GUARDS.functions
    assert migration.NORMALIZED == coverage_invalidation.NORMALIZED
    assert migration.UNPROJECTED_SQL == coverage_projection.UNPROJECTED_SQL
    assert migration.down_revision == "20261128_0051_raw_seen"
    tables = {"coverage_hours", "coverage_sources", "coverage_dirty", "coverage_projection_state"}
    assert tables <= DISPOSABLE_TABLES
    assert not {"raw_health_data", "raw_health_data_supersessions"} & DISPOSABLE_TABLES


def test_unprojected_types_are_the_metric_and_wake_dated_types():
    # Their presence comes from metric values or from the end's day: never from these cells.
    metric_types = {metric.data_type for metric in METRICS if metric.data_type}
    expected = metric_types | WAKE_DATED_TYPES | {"heart-rate"}
    assert set(coverage_projection.UNPROJECTED_TYPES) == expected
    assert coverage_projection.projected("activity-level")
    assert not coverage_projection.projected("steps")


def test_an_unchanged_refetch_never_reaches_a_trigger():
    # last_seen_at and updated_at change on every refetch; only read columns may queue an event.
    _, sql = coverage_invalidation.GUARDS.pg["coverage_raw_health_data_update"]
    when = sql.split(" WHEN ", 1)[1]
    assert "last_seen_at" not in when and "updated_at" not in when
    for column in coverage_invalidation.RAW_COLUMNS:
        assert f"OLD.{column} IS DISTINCT FROM NEW.{column}" in when
    assert "(OLD.raw_json -> 'dataSource')::text IS DISTINCT FROM" in when
    # A normalized row's write matters only when it is or was quarantined.
    _, sql = coverage_invalidation.GUARDS.pg["coverage_energy_expenditure_insert"]
    assert "WHEN (NEW.is_quarantined)" in sql


def test_writers_lock_nothing_and_append_only_their_own_rows():
    for name, body in coverage_invalidation.GUARDS.functions.items():
        assert "pg_advisory" not in body and "UPDATE " not in body, name
        if name != coverage_invalidation.RESET_FUNCTION:
            assert "pg_current_xact_id()" in body and "ON CONFLICT DO NOTHING" in body, name
            # Years 1-9999 only, as the builder and every window.
            assert "a.s >= '0001-01-01 00:00:00+00'::timestamptz" in body, name
    # Every projected normalized table, every operation, each with its truncation reset.
    for table in ("raw_health_data", "scalar_metrics", "energy_expenditure", "distance"):
        for operation in ("insert", "update", "delete", "truncate"):
            assert f"coverage_{table}_{operation}" in coverage_invalidation.GUARDS.pg
    for table in ("steps", "heart_rate", "sleep_sessions", "weight"):  # unprojected types only
        assert f"coverage_{table}_insert" not in coverage_invalidation.GUARDS.pg


def test_reader_statement_gates_and_reads_in_one_statement():
    lo = datetime(2026, 3, 16, tzinfo=UTC)
    sql = str(
        coverage_cells.statement("activity-level", lo, lo + timedelta(days=7)).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert sql.startswith("SELECT gate.ok")
    for part in (
        "coverage_projection_state.ready IS true OR coverage_projection_state.filled_from <=",
        "NOT (EXISTS (SELECT * \nFROM coverage_dirty",
        "LEFT OUTER JOIN coverage_sources",
    ):
        assert part in sql, part


def test_builder_groups_by_the_source_text_with_the_report_classes():
    sql = str(
        coverage_maintenance.cells("activity-level", [(None, None)]).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "GROUP BY date_trunc('hour', raw_health_data.source_start_time, 'UTC')" in sql
    assert "CAST(raw_health_data.raw_json -> 'dataSource' AS TEXT)" in sql
    assert sql.count("FILTER (WHERE") == 5
    # scalar_metrics' quarantine and the key's supersession probe: the shared eligibility.
    assert "scalar_metrics.is_quarantined IS true" in sql
    assert "old_google_data_point_id = raw_health_data.google_data_point_id" in sql


def test_fill_chunks_adapt_to_their_cost():
    span = coverage_maintenance.CHUNK
    assert coverage_maintenance._next_span(span, 15.0) == span / 2
    assert coverage_maintenance._next_span(span, 1.0) == span * 2
    assert coverage_maintenance._next_span(span, 5.0) == span
    low, high = coverage_maintenance.CHUNKS
    assert coverage_maintenance._next_span(low, 60.0) == low
    assert coverage_maintenance._next_span(high, 0.0) == high


def test_consecutive_hours_are_read_as_ranges():
    t0 = datetime(2026, 3, 29, tzinfo=UTC)
    hours = [t0 + 5 * HOUR, t0, t0 + HOUR, t0 + 2 * HOUR]
    assert coverage_maintenance.runs(hours) == [(t0, t0 + 3 * HOUR), (t0 + 5 * HOUR, t0 + 6 * HOUR)]


def cell(bucket, source, counted=1, first=None, **excluded):
    return Cell(
        bucket=bucket,
        source_digest=f"d-{id(source)}" if source is not None else "none",
        source=source,
        first_counted=(first or bucket) if counted else None,
        counted=counted,
        quarantined=excluded.get("quarantined", 0),
        source_deleted=excluded.get("source_deleted", 0),
        superseded=excluded.get("superseded", 0),
    )


def test_hours_map_to_local_days_across_a_daylight_saving_change():
    window = Window(date(2026, 3, 28), date(2026, 3, 30), date(2026, 4, 2), BRUSSELS)
    assert whole_hour(window.start) and whole_hour(window.stop)
    # 29 March: 23 local hours; the hour after 01:00 UTC is 03:00 local, the same date.
    late = datetime(2026, 3, 28, 22, tzinfo=UTC)  # 23:00 local, still the 28th
    midnight = datetime(2026, 3, 28, 23, tzinfo=UTC)  # 00:00 local on the 29th
    after = datetime(2026, 3, 29, 22, tzinfo=UTC)  # 00:00 local on the 30th (summer time)
    assert all(one_local_day(bucket, BRUSSELS) for bucket in (late, midnight, after))
    cells = [
        cell(midnight, BAND, counted=2, first=midnight + timedelta(minutes=5)),
        cell(late, PHONE, counted=1, first=late + timedelta(minutes=30), quarantined=2),
        cell(after, BAND, counted=0, superseded=1, source_deleted=4),
    ]
    found = presence_from_cells(cells, SPECS["activity-level"], window)
    assert found is not None
    assert found.records == 2 + 1 + 2 + 1 + 4
    assert found.exclusions == {
        "quarantined": 2,
        "without_raw_record": 0,
        "source_deleted": 4,
        "superseded": 1,
    }
    streams = list(found.streams.values())
    # The phone's earliest counted row (the 28th, 22:30 UTC) precedes the band's.
    assert [stream.device for stream in streams] == ["Synthetic phone", "Synthetic band"]
    assert streams[0].days == {date(2026, 3, 28)} and streams[1].days == {date(2026, 3, 29)}
    assert [stream.records for stream in streams] == [1, 2]
    values, regimes, exclusions = found.presence(window)
    assert values == {date(2026, 3, 28), date(2026, 3, 29)}
    assert [regime["record_count"] for regime in regimes] == [1, 2]
    assert exclusions is found.exclusions


def test_sources_starting_together_follow_their_fingerprint():
    window = Window(date(2026, 3, 16), date(2026, 3, 16), date(2026, 3, 20), ZoneInfo("UTC"))
    at = datetime(2026, 3, 16, 8, tzinfo=UTC)
    found = presence_from_cells([cell(at, BAND), cell(at, PHONE)], SPECS["distance"], window)
    assert found is not None
    keys = list(found.streams)
    assert keys == sorted(keys)
    assert {stream.records for stream in found.streams.values()} == {1}
    # Equal JSON from two digests ({"platform": 1} and 1.0 decode apart; these are equal): one.
    same = presence_from_cells([cell(at, dict(BAND)), cell(at, BAND)], SPECS["distance"], window)
    assert same is not None and len(same.streams) == 1
    assert next(iter(same.streams.values())).records == 2
    assert stream_of(BAND, {}).source == next(iter(same.streams.values())).source


def test_a_zone_whose_hours_cross_a_local_date_is_left_to_the_raw_reader():
    kolkata = ZoneInfo("Asia/Kolkata")  # UTC+05:30: local midnight halves a UTC hour
    window = Window(date(2026, 3, 16), date(2026, 3, 17), date(2026, 3, 20), kolkata)
    assert not whole_hour(window.start)
    bucket = datetime(2026, 3, 16, 18, tzinfo=UTC)  # 23:30-00:30 local
    assert not one_local_day(bucket, kolkata)
    assert presence_from_cells([cell(bucket, BAND)], SPECS["distance"], window) is None


def test_daily_types_count_on_utc_dates_in_any_zone():
    kolkata = ZoneInfo("Asia/Kolkata")
    window = Window(date(2026, 3, 16), date(2026, 3, 17), date(2026, 3, 20), kolkata)
    bucket = datetime(2026, 3, 16, 23, tzinfo=UTC)  # the 17th in Kolkata, the 16th in UTC
    found = presence_from_cells([cell(bucket, BAND)], SPECS["daily-vo2-max"], window)
    assert found is not None
    assert next(iter(found.streams.values())).days == {date(2026, 3, 16)}


def test_a_type_without_a_time_filter_has_counts_but_no_streams():
    spec = next(spec for spec in SPECS.values() if not spec.time_filtered)
    window = Window(date(2026, 3, 16), date(2026, 3, 16), date(2026, 3, 20), ZoneInfo("UTC"))
    found = presence_from_cells(
        [cell(datetime(2026, 3, 16, 3, tzinfo=UTC), BAND, counted=3)], spec, window
    )
    assert found is not None and found.records == 3 and not found.streams


@pytest.mark.parametrize("limit", [0, 10_001])
async def test_refresh_limit_is_bounded(limit):
    with pytest.raises(ValueError):
        await coverage_maintenance.refresh_coverage_hours(None, limit=limit)  # type: ignore[arg-type]


async def test_cells_exist_on_postgresql_only(sessions):
    """SQLite has the tables but no triggers: it never builds and every read stays raw."""
    from support.pg_backend import BACKEND

    assert await coverage_maintenance.refresh_coverage_hours(sessions) == 0
    async with sessions() as session:
        try:
            found = await coverage_cells.projected_cells(
                session,
                "activity-level",
                datetime(2026, 3, 16, tzinfo=UTC),
                datetime(2026, 3, 17, tzinfo=UTC),
            )
        except coverage_cells.CellsUnusable:
            found = None
    # A migrated PostgreSQL without any archive row: the type was never filled, so no read.
    assert found is None
    assert BACKEND in {"sqlite", "postgres"}
