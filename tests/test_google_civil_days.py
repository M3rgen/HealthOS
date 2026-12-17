"""The sparse civil-day index of Google daily summaries (migration 0063)."""

from importlib import import_module

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.daily_validity_google import DATE_PARTS
from support.google_civil_days import (
    check_corrections,
    check_discordant_rows,
    check_retained_date_parts,
    check_sparse_arm_matches_scan_arm,
    relation_plan,
    scan,
    seed_vectors,
)
from support.migration_chain import HEAD, PLUGIN_NO_REPLACE

from app.core.config import get_settings
from app.core.records import RecordType
from app.models import google_civil_days
from migrations import google_civil_day_sql

MIGRATION = import_module("migrations.versions.20261213_0063_daily_validity")


def test_frozen_civil_extractor_matches_relation():
    """A change to the relation's date expression needs a new migration, never a silent drift."""
    frozen = google_civil_day_sql.PG_CIVIL_SELECT
    assert google_civil_days.pg_civil_select() == frozen
    assert google_civil_days.civil_function_ddl(frozen) == MIGRATION.CIVIL_FUNCTION_DDL


def test_civil_payload_keys_match_record_types():
    live = google_civil_days.summary_payload("r")
    assert live == MIGRATION._civil_payload("r")
    position = 0
    for kind in (
        "daily-resting-heart-rate",
        "daily-heart-rate-variability",
        "daily-oxygen-saturation",
    ):
        spec = RecordType(kind)
        for key in (spec.json_key, spec.payload_key, kind):
            found = live.index(f"r.raw_json -> '{key}'", position)
            position = found + 1


async def test_discordant_rows_match_literals_and_scan(sessions):
    await check_discordant_rows(sessions)


async def test_discordant_row_follows_corrections(sessions):
    await check_corrections(sessions)


@pytest.mark.parametrize("date_spelling,expected", DATE_PARTS)
async def test_discordant_row_follows_retained_date_parts(sessions, date_spelling, expected):
    await check_retained_date_parts(sessions, date_spelling, expected)


async def test_sqlite_civil_index_upgrade_downgrade_reupgrade(tmp_path, monkeypatch):
    path = tmp_path / "civil-index.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    get_settings.cache_clear()
    config = Config("alembic.ini")
    engine = create_engine(f"sqlite:///{path}")
    writer = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(writer, expire_on_commit=False)

    def objects():
        with engine.connect() as connection:
            return connection.exec_driver_sql(
                "SELECT type, name FROM sqlite_master WHERE name LIKE 'google_summary_discordant%' "
                "OR name = 'ix_google_summary_discordant_type_day' ORDER BY name"
            ).all()

    async def index():
        side = google_civil_days.GoogleSummaryDiscordantDay
        async with sessions() as session:
            rows = await session.execute(
                select(side.raw_id, side.data_type, side.civil_day).where(
                    side.civil_day.is_not(None)
                )
            )
            return {(str(raw_id), kind, day) for raw_id, kind, day in rows}

    installed = [
        ("index", "ix_google_summary_discordant_type_day"),
        ("trigger", "google_summary_discordant_insert"),
        ("trigger", "google_summary_discordant_update"),
        ("table", "google_summary_discordant_days"),
    ]
    try:
        command.upgrade(config, PLUGIN_NO_REPLACE)
        expected = await seed_vectors(sessions)
        assert objects() == []
        command.upgrade(config, HEAD)
        assert sorted(objects(), key=lambda row: row[1]) == sorted(installed, key=lambda r: r[1])
        assert await index() == expected == await scan(sessions)
        command.downgrade(config, PLUGIN_NO_REPLACE)
        assert objects() == []
        command.upgrade(config, HEAD)
        assert await index() == expected == await scan(sessions)
    finally:
        await writer.dispose()
        engine.dispose()
        get_settings.cache_clear()


async def test_sparse_arm_matches_scan_arm(sessions):
    await check_sparse_arm_matches_scan_arm(sessions)


async def test_remote_arm_plan_uses_sparse_index(sessions):
    from support.google_civil_days import SPARSE_INDEX

    await seed_vectors(sessions)
    async with sessions() as session:
        assert SPARSE_INDEX in await relation_plan(session)


async def _archive(tmp_path, days):
    """A file-backed archive (as E2's civil_sessions builds it): one aligned resting summary
    per day back from DAY, and a +24 h discordant one on every tenth day."""
    from datetime import timedelta

    from derived_records import DAY, store, summary
    from support.daily_validity_google import REST, discordant_rest

    from app.db.base import Base

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / f'archive-{days}.db'}")
    async with engine.begin() as writer:
        await writer.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    records = [
        summary(REST, str(i), DAY - timedelta(days=i), beatsPerMinute=60) for i in range(days)
    ]
    records += [
        discordant_rest(f"remote-{i}", day=DAY - timedelta(days=i), hours=24 - 24 * i, value=62)
        for i in range(0, days, 10)
    ]
    for offset in range(0, len(records), 500):
        await store(sessions, REST, *records[offset : offset + 500])
    return engine, sessions


def _counted(monkeypatch):
    from support import sqlite_database

    calls = []
    extract = sqlite_database._google_summary_day

    def counted(value):
        calls.append(value)
        return extract(value)

    monkeypatch.setattr(sqlite_database, "_google_summary_day", counted)
    return calls


async def test_one_day_civil_read_work_is_archive_size_independent(tmp_path, monkeypatch):
    from support.daily_validity_google import WINDOW

    from app.services.interpretation import google_daily_readers
    from app.services.readers import ArchiveTrace, DailyInputBudget, DashboardSources

    sources = DashboardSources(metrics=("resting_bpm",))
    work = {}
    for days in (400, 1600):
        engine, sessions = await _archive(tmp_path, days)
        try:
            budget = DailyInputBudget(50, 50_000)
            calls = _counted(monkeypatch)
            for _ in range(2):  # an empty ledger, then the same, populated one
                before = len(calls)
                async with sessions() as session:
                    await google_daily_readers.read_summaries(
                        session, WINDOW, sources, {}, ArchiveTrace(budget=budget)
                    )
                work.setdefault(days, []).append(len(calls) - before)
            assert budget.inputs
        finally:
            monkeypatch.undo()
            await engine.dispose()
    # One aligned summary starts in DAY's UTC day; the remote one comes from the index, and
    # its key is checked against its own record: one evaluation each, whatever the size.
    assert work[400] == work[1600] == [2, 2], work


async def test_cold_selected_range_work_is_archive_size_independent(tmp_path, monkeypatch):
    """A cold build evaluates the extractor once per summary starting in its days and once
    per index row of its days (its key checked against its record): equal for both archive
    sizes, and an 8-day window costs at most twice a 4-day one of the same density (both
    windows hold one +24 h summary from a tenth day)."""
    from datetime import timedelta

    from derived_records import DAY

    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import derived

    # Rows starting in [DAY-11, DAY-8]: 4 aligned and the +24 h one of DAY-10 (starts DAY-9);
    # in [DAY-26, DAY-19]: 8 aligned and the one of DAY-20 (starts DAY-19). Each window's
    # index returns that one +24 h row too, checked against its record: one more each.
    windows = {
        (DAY - timedelta(days=11), DAY - timedelta(days=8)): 5 + 1,
        (DAY - timedelta(days=26), DAY - timedelta(days=19)): 9 + 1,
    }
    work = {}
    for days in (400, 1600):
        engine, sessions = await _archive(tmp_path, days)
        try:
            calls = _counted(monkeypatch)
            for first, last in windows:
                before = len(calls)
                context = selected_build_context()
                await derived.build_range(sessions, first, last, "UTC", context=context)
                work.setdefault(days, []).append(len(calls) - before)
        finally:
            monkeypatch.undo()
            await engine.dispose()
    assert work[400] == work[1600] == list(windows.values()), work
    four, eight = work[400]
    assert eight <= 2 * four, work


@pytest.mark.parametrize("case", ["remote-alone", "aligned-and-remote"])
async def test_keys_a_damaged_extractor_missed_are_reported(sessions, monkeypatch, case):
    """The test engine's extractor returns NULL while the summaries are written, then is
    restored: the index misses their keys, and the integrity verification must say so.

    SQLite only (tests/support/pg_backend.py SQLITE_SHAPED): it damages the SQLite engine's
    extractor. Its PostgreSQL twin damages the real public.healthos_google_summary_day(jsonb):
    tests/integration/test_pg_google_civil_days.py::
    test_pg_a_damaged_extractor_and_the_keys_it_missed_are_reported."""
    from support import sqlite_database
    from support.google_civil_days import archive_errors, membership_error, store_reviewer_case

    with monkeypatch.context() as damaged:
        damaged.setattr(sqlite_database, "_google_summary_day", lambda value: None)
        await store_reviewer_case(sessions, case)
    assert membership_error(1, 0) in await archive_errors(sessions)


async def test_obsolete_and_extra_keys_are_reported(sessions):
    from support.google_civil_days import check_obsolete_and_extra_keys

    await check_obsolete_and_extra_keys(sessions)


async def test_an_edited_index_key_is_checked_against_the_record(sessions):
    from support.google_civil_days import check_stored_key_is_checked_against_the_record

    await check_stored_key_is_checked_against_the_record(sessions)


async def test_a_dormant_index_type_is_set_again(sessions):
    from support.google_civil_days import check_dormant_type_is_set_again

    await check_dormant_type_is_set_again(sessions)
