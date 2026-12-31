"""Real PostgreSQL migration, transaction and first-build invalidation fence checks."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from alembic import command
from derived_records import (
    ADAPTER_KINDS,
    DAY,
    RAW_MUTATIONS,
    T0,
    cache,
    fail_derived_range,
    manual,
    raw_mutation,
    read,
    sleep,
    snapshot,
    steps,
    store,
    streams,
    summary,
)
from garmin_records import daily_steps, store_page
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from support.migration_chain import (
    APPLE_PACKAGE_TABLES,
    APPLE_TABLES,
    CONTEXT_JOURNAL_TABLES,
    COVERAGE_TABLES,
    DAILY_VALIDITY_TABLES,
    METRIC_HISTORY_TABLES,
    PACKAGE_IMPORT_TABLES,
    PENDING_MISS_TABLES,
    PLUGIN_TABLES,
    RAW_SEEN_TABLES,
    READ_SOURCE_TABLES,
    REDACTION_TABLES,
    SELECTED_MIGRATION,
    SLEEP_CHOICE_TABLES,
    STEP_PACKET_TABLES,
)
from support.selection_oracle import KeyedOracle
from support.waits import blocked_on_a_lock

from app.core.config import Settings, get_settings
from app.core.providers import DEMO
from app.db.dialect import _StreamingCursor
from app.db.guards import definitions
from app.google_health.data_types import REGISTRY
from app.models import (
    apple,
    apple_packages,
    archive_redactions,
    context_journal,
    coverage_invalidation,
    derived_invalidation,
    garmin,
    garmin_files,
    garmin_tracks,
    google_civil_days,
    heart_invalidation,
    oauth_credentials,
    package_imports,
    plan,
    plugin_archive,
    plugin_metric_history,
    plugins,
    raw_rejections,
    sleep_choices,
    step_invalidation,
)
from app.models.derived import DerivedDay
from app.models.derived_invalidation import BUILD_LOCK
from app.models.health import Steps
from app.models.state import WebhookEvent
from app.models.webhook_status import WebhookStatusEvent
from app.services.archive.manual_flags import record_flag
from app.services.archive.raw_history_verification import verify_guards
from app.services.archive.storage import store_records
from app.services.dashboard_views import dashboard_data, selected_build_context
from app.services.interpretation import derived
from app.services.interpretation.canonical_types import prepared_day_inputs
from app.services.interpretation.dashboard_baseline import (
    DisplayedSelection,
    DisplayedSources,
    dashboard_baseline,
    prepare_baseline,
)
from app.services.providers.garmin_normalize import normalize_window
from app.services.readers import DashboardQuery
from app.services.umay.codex_health import read_health

pytestmark = pytest.mark.integration


def later_schema_contract():
    newer = {
        "derived_day_pending",
        "display_preferences",
        "user_profile",
        garmin.STATE,
        garmin.NORMALIZATION_STATE,
        *oauth_credentials.TABLES,
        *raw_rejections.TABLES,
        *garmin.TABLES,
        *plan.TABLES,
        *garmin_files.TABLES,
        *garmin_tracks.TABLES,
        *PLUGIN_TABLES,
        *APPLE_TABLES,
        *METRIC_HISTORY_TABLES,
        *STEP_PACKET_TABLES,
        *COVERAGE_TABLES,
        *RAW_SEEN_TABLES,
        *PENDING_MISS_TABLES,
        *SLEEP_CHOICE_TABLES,
        *APPLE_PACKAGE_TABLES,
        *CONTEXT_JOURNAL_TABLES,
        *READ_SOURCE_TABLES,
        *PACKAGE_IMPORT_TABLES,
        *DAILY_VALIDITY_TABLES,
        *REDACTION_TABLES,
    }
    # Later tables' guards on their own new tables exist at head only.
    later = (
        set(definitions(raw_rejections.GUARDS)[0])
        | set(definitions(garmin.GUARDS)[0])
        | set(definitions(oauth_credentials.GUARDS)[0])
        | {derived_invalidation.DRAIN_TRIGGER}
        | {
            name
            for name, (table, _) in SELECTED_MIGRATION.PG_TRIGGERS.items()
            if table in SELECTED_MIGRATION.EXTRA_OPERATIONS
        }
        | set(definitions(heart_invalidation.GUARDS)[0])
        | set(definitions(step_invalidation.GUARDS)[0])
        | set(definitions(coverage_invalidation.GUARDS)[0])
        | set(definitions(plan.GUARDS)[0])
        | set(definitions(garmin_files.GUARDS)[0])
        | set(definitions(plugins.GUARDS)[0])
        | set(definitions(plugin_archive.GUARDS)[0])
        | set(definitions(apple.GUARDS)[0])
        | set(definitions(plugin_metric_history.GUARDS)[0])
        | set(definitions(sleep_choices.GUARDS)[0])
        | set(definitions(apple_packages.GUARDS)[0])
        | set(definitions(context_journal.GUARDS)[0])
        | set(definitions(package_imports.GUARDS)[0])
        | set(definitions(archive_redactions.GUARDS)[0])
        | set(google_civil_days.SYNC_TRIGGERS)
    )
    return newer, later


async def test_0018_preserves_archive_history_manual_rows_and_guard_definitions(
    database_url, alembic_config
):
    command.upgrade(alembic_config, "20261025_0017")
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    guards = text(
        "SELECT t.tgname, pg_get_triggerdef(t.oid), p.prosrc, t.tgenabled FROM pg_trigger t "
        "JOIN pg_proc p ON p.oid=t.tgfoid WHERE NOT t.tgisinternal ORDER BY t.tgname"
    )
    try:
        async with sessions() as session:
            pristine_guards = (await session.execute(guards)).all()
        # The models carry the columns of head (0025: provider), which 0017 does not have, so
        # the rows are stored at head and the schema is then brought back to 0017, where the
        # comparison starts (as in tests/test_derived_migration.py).
        command.upgrade(alembic_config, "head")
        await store(sessions, "steps", steps(count=100))
        await store(sessions, "steps", steps(count=120))
        mutation = await raw_mutation(sessions, "heart-rate", "device")
        identifier = await manual(sessions, 80)
        async with sessions() as session, session.begin():
            await session.execute(mutation)
            await record_flag(session, identifier, "test", True)
            session.add(
                WebhookEvent(
                    payload_hash="c" * 64,
                    raw_json={"synthetic": True},
                    raw_body=b' {"synthetic": true}\n',
                    signature_verified_at=T0,
                )
            )
            session.add(WebhookStatusEvent(reason="signature_valid", occurred_at=T0))
        command.downgrade(alembic_config, "20261025_0017")
        # Tables of later migrations (0022, 0023, 0024, 0026, 0027, 0037) do not exist at 0017;
        # 0025 adds only columns (provider, source_record_id) to the normalized tables.
        newer, later = later_schema_contract()
        # 0020 narrowed four of them and 0028 replaced every body (verify_guards pins both).
        invalidating = set(definitions(derived_invalidation.GUARDS)[0]) - later
        async with sessions() as session:
            before = await snapshot(session, newer)
            before_guards = (await session.execute(guards)).all()
        assert before_guards == pristine_guards
        command.upgrade(alembic_config, "20261025_0019")
        async with sessions() as session:
            legacy_guards = (await session.execute(guards)).all()
        command.upgrade(alembic_config, "head")
        command.check(alembic_config)
        assert streams(await read(sessions))[0]["value"] == 120
        async with sessions() as session:
            assert await snapshot(session, newer) == before
            assert set(before_guards) <= set((await session.execute(guards)).all())
            assert await verify_guards(session) == []
            current_guards = (await session.execute(guards)).all()
            assert {row[0] for row in current_guards} >= later
            existing_guards = [row for row in current_guards if row[0] not in later]
            changed = [row[0] for row in existing_guards if row not in legacy_guards]
            assert set(changed) == invalidating
            assert [row for row in existing_guards if row[0] not in invalidating] == [
                row for row in legacy_guards if row[0] not in invalidating
            ]  # every other guard is unchanged, byte for byte
            assert [row[0] for row in existing_guards] == [row[0] for row in legacy_guards]
            assert {row[3] for row in existing_guards} == {b"A"}  # still ALWAYS
            assert {row[3] for row in current_guards if row[0] in later} == {b"A"}  # ALWAYS
        command.downgrade(alembic_config, "20261025_0019")
        async with sessions() as session:
            assert await snapshot(session, newer) == before
            assert (await session.execute(guards)).all() == legacy_guards
        command.upgrade(alembic_config, "head")
        async with sessions() as session:
            assert await snapshot(session, newer) == before
            assert (await session.execute(guards)).all() == current_guards
            assert await verify_guards(session) == []
        command.downgrade(alembic_config, "20261025_0017")
        async with sessions() as session:
            assert await snapshot(session, newer) == before
            assert (await session.execute(guards)).all() == before_guards
    finally:
        await engine.dispose()


@pytest.mark.parametrize("existing_cache", [False, True])
async def test_concurrent_source_write_cannot_be_lost_during_first_or_later_build(
    pg_sessions, monkeypatch, existing_cache
):
    await store(pg_sessions, "steps", steps(count=120))
    if existing_cache:
        await read(pg_sessions)
        await store(pg_sessions, "steps", steps(count=121))
    calculated, release = asyncio.Event(), asyncio.Event()
    original = derived.canonical_day

    async def pause_after_inputs(session, day, timezone):
        result = await original(session, day, timezone)
        calculated.set()
        await asyncio.wait_for(release.wait(), 30)
        return result

    monkeypatch.setattr(derived, "canonical_day", pause_after_inputs)
    builder = asyncio.create_task(read(pg_sessions))
    await asyncio.wait_for(calculated.wait(), 30)
    writer = asyncio.create_task(store(pg_sessions, "steps", steps(count=999)))
    try:
        async with pg_sessions() as session:
            async with asyncio.timeout(10):
                while not await session.scalar(  # noqa: ASYNC110 - PostgreSQL lock observation
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks "
                        "WHERE locktype='advisory' AND NOT granted AND objid=:key "
                        "AND database = (SELECT oid FROM pg_database "
                        "WHERE datname = current_database()))"
                    ),
                    {"key": BUILD_LOCK},
                ):  # noqa: ASYNC110 - observing a PostgreSQL lock, not a local event
                    await asyncio.sleep(0.01)  # poll interval of the bounded pg_locks wait
        assert not writer.done()
        release.set()
        built = await asyncio.wait_for(builder, 30)
        await asyncio.wait_for(writer, 30)
        assert streams(built)[0]["value"] == (121 if existing_cache else 120)
        row = await cache(pg_sessions)
        assert row.revision > row.built_revision
        monkeypatch.setattr(derived, "canonical_day", original)
        assert streams(await read(pg_sessions))[0]["value"] == 999
    finally:
        release.set()
        for task in (builder, writer):
            if not task.done():
                task.cancel()
        await asyncio.gather(builder, writer, return_exceptions=True)


async def test_source_and_flag_rollback_reverts_dirty_revisions_atomically(pg_sessions):
    await store(pg_sessions, "steps", steps())
    identifier = await manual(pg_sessions, 80)
    before = await read(pg_sessions)
    with pytest.raises(RuntimeError, match="rollback"):
        async with pg_sessions() as session, session.begin():
            await store_records(session, REGISTRY["steps"], [steps(count=999)])
            await record_flag(session, identifier, "test", True)
            # Days are bumped at commit (0028); run that step here to observe it before rollback.
            await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
            assert (
                await session.scalar(text("SELECT revision > built_revision FROM derived_days"))
            ) is True
            raise RuntimeError("synthetic rollback")
    assert await read(pg_sessions) == before


async def _until_writer_waits(sessions):
    async with sessions() as session:
        async with asyncio.timeout(10):
            while not await session.scalar(  # noqa: ASYNC110 - PostgreSQL lock observation
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks "
                    "WHERE locktype='advisory' AND NOT granted AND objid=:key "
                    "AND database = (SELECT oid FROM pg_database "
                    "WHERE datname = current_database()))"
                ),
                {"key": BUILD_LOCK},
            ):  # noqa: ASYNC110 - observing a PostgreSQL lock, not a local event
                await asyncio.sleep(0.01)  # poll interval of the bounded pg_locks wait


async def test_range_build_releases_the_lock_between_days(pg_sessions, monkeypatch):
    first = DAY - timedelta(days=1)
    await store(
        pg_sessions, "steps", steps(count=120), steps("before", start=T0 - timedelta(days=1))
    )
    original = derived.canonical_day
    entered = {first: asyncio.Event(), DAY: asyncio.Event()}
    release = {first: asyncio.Event(), DAY: asyncio.Event()}

    async def pause(session, day, timezone):
        result = await original(session, day, timezone)
        entered[day].set()
        await asyncio.wait_for(release[day].wait(), 30)
        return result

    monkeypatch.setattr(derived, "canonical_day", pause)
    builder = asyncio.create_task(derived.build_range(pg_sessions, first, DAY, "UTC"))
    await asyncio.wait_for(entered[first].wait(), 30)
    writer = asyncio.create_task(
        store(pg_sessions, "steps", steps("late", 5, T0 + timedelta(hours=2)))
    )
    try:
        await _until_writer_waits(pg_sessions)
        assert not writer.done()
        release[first].set()
        # Ingestion waits for one day's build only, not for the rest of the range (#39).
        await asyncio.wait_for(writer, 30)
        assert not builder.done()
        release[DAY].set()
        assert await asyncio.wait_for(builder, 30) == 2
        monkeypatch.setattr(derived, "canonical_day", original)
        row = await cache(pg_sessions)
        assert row.revision == row.built_revision
        assert sorted(item["value"] for item in streams(await read(pg_sessions))) == [125]
    finally:
        for event in (*entered.values(), *release.values()):
            event.set()
        for task in (builder, writer):
            if not task.done():
                task.cancel()
        await asyncio.gather(builder, writer, return_exceptions=True)


async def test_repeatable_read_snapshot_never_builds_a_cold_day(pg_sessions):
    await store(pg_sessions, "steps", steps(count=120))
    async with pg_sessions() as reader:
        await reader.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        await reader.execute(text("SELECT count(*) FROM raw_health_data"))  # snapshot taken
        # Committed after the snapshot, before the day exists: no revision is bumped.
        await store(pg_sessions, "steps", steps(count=999))
        card = await derived.derived_range(reader, DAY, DAY, "UTC")
        assert card["days"][0]["state"] == "stale" and card["days"][0]["result"] is None
        await reader.commit()
    assert await cache(pg_sessions) is None  # nothing registered or built from the snapshot
    assert streams(await read(pg_sessions))[0]["value"] == 999


async def test_interpretation_builds_before_its_snapshot(pg_sessions, monkeypatch):
    from app.services.dashboard_views import selected_build_context
    from app.services.umay import codex_health

    await store(pg_sessions, "sleep", sleep())
    args = {"action": "sleep", "start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    result = await codex_health.read_health(pg_sessions, args)
    assert "code" not in result and result["summaries"]
    method = f"source-daily/15:{selected_build_context().selection_key}"
    async with pg_sessions() as session:
        row = await session.get(DerivedDay, (DAY, "UTC", method))
        assert row.revision == row.built_revision and row.result is not None


async def test_retry_rechecks_candidate_after_waiting_for_successful_builder(
    pg_sessions, monkeypatch
):
    await fail_derived_range(pg_sessions, monkeypatch)
    original = derived.canonical_day
    calls = 0

    async def count(session, day, timezone):
        nonlocal calls
        calls += 1
        return await original(session, day, timezone)

    monkeypatch.setattr(derived, "canonical_day", count)
    async with pg_sessions() as winner, winner.begin():
        await winner.execute(text(f"SELECT pg_advisory_xact_lock({BUILD_LOCK})"))
        retry = asyncio.create_task(derived.retry_failed_range(pg_sessions, DAY, DAY, "UTC"))
        try:
            await _until_writer_waits(pg_sessions)
            await derived.rebuild_day(winner, DAY, "UTC")
            await winner.commit()
            report = await asyncio.wait_for(retry, 30)
            assert report == dict(
                candidates=1, processed=0, succeeded=0, failed=0, stale=0, skipped=1
            )
            assert calls == 1 and (await cache(pg_sessions)).build_count == 2
        finally:
            retry.cancel()
            await asyncio.gather(retry, return_exceptions=True)


async def test_retry_reads_source_committed_while_waiting_for_build_lock(pg_sessions, monkeypatch):
    await store(pg_sessions, "steps", steps())
    await fail_derived_range(pg_sessions, monkeypatch)
    async with pg_sessions() as writer, writer.begin():
        await store_records(writer, REGISTRY["steps"], [steps(count=999)])
        retry = asyncio.create_task(derived.retry_failed_range(pg_sessions, DAY, DAY, "UTC"))
        try:
            await _until_writer_waits(pg_sessions)
            await writer.commit()
            assert (await asyncio.wait_for(retry, 30))["succeeded"] == 1
            row = await cache(pg_sessions)
            assert row.revision == row.built_revision
            assert streams(await read(pg_sessions))[0]["value"] == 999
        finally:
            retry.cancel()
            await asyncio.gather(retry, return_exceptions=True)


async def test_retry_releases_lock_between_days_and_preserves_later_invalidation(
    pg_sessions, monkeypatch
):
    first = DAY - timedelta(days=1)
    await store(pg_sessions, "steps", steps())
    await fail_derived_range(pg_sessions, monkeypatch, first, DAY)
    original = derived.canonical_day
    entered = {day: asyncio.Event() for day in (first, DAY)}
    release = {day: asyncio.Event() for day in (first, DAY)}

    async def pause(session, day, timezone):
        result = await original(session, day, timezone)
        entered[day].set()
        await asyncio.wait_for(release[day].wait(), 30)
        return result

    monkeypatch.setattr(derived, "canonical_day", pause)
    retry = asyncio.create_task(derived.retry_failed_range(pg_sessions, first, DAY, "UTC"))
    await asyncio.wait_for(entered[first].wait(), 30)
    writer = asyncio.create_task(store(pg_sessions, "steps", steps(count=999)))
    late = None
    try:
        await _until_writer_waits(pg_sessions)
        release[first].set()
        await asyncio.wait_for(writer, 30)  # cannot wait for the entire range
        await asyncio.wait_for(entered[DAY].wait(), 30)
        late = asyncio.create_task(store(pg_sessions, "steps", steps(count=1000)))
        await _until_writer_waits(pg_sessions)
        release[DAY].set()
        assert (await asyncio.wait_for(retry, 30))["succeeded"] == 2
        await asyncio.wait_for(late, 30)
        row = await cache(pg_sessions)
        assert row.revision > row.built_revision
        monkeypatch.setattr(derived, "canonical_day", original)
        assert streams(await read(pg_sessions))[0]["value"] == 1000
    finally:
        for event in release.values():
            event.set()
        tasks = [retry, writer] + ([late] if late is not None else [])
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_retry_refuses_repeatable_read_without_writing(pg_sessions, monkeypatch):
    await fail_derived_range(pg_sessions, monkeypatch)
    before = await cache(pg_sessions)
    engine = pg_sessions.kw["bind"].execution_options(isolation_level="REPEATABLE READ")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    report = await derived.retry_failed_range(sessions, DAY, DAY, "UTC")
    assert report["failed"] == 1 and report["succeeded"] == 0
    after = await cache(pg_sessions)
    assert (after.result, after.build_count, after.computed_at) == (
        before.result,
        before.build_count,
        before.computed_at,
    )


async def test_retry_database_abort_rolls_back_one_day_and_continues(pg_sessions, monkeypatch):
    first = DAY - timedelta(days=1)
    await fail_derived_range(pg_sessions, monkeypatch, first, DAY)
    before = await cache(pg_sessions, first)
    original = derived.canonical_day

    async def abort_first(session, day, timezone):
        if day == first:
            await session.execute(text("SELECT 1 / 0"))
        return await original(session, day, timezone)

    monkeypatch.setattr(derived, "canonical_day", abort_first)
    report = await derived.retry_failed_range(pg_sessions, first, DAY, "UTC")
    assert report == dict(candidates=2, processed=2, succeeded=1, failed=1, stale=0, skipped=0)
    after = await cache(pg_sessions, first)
    assert (after.result, after.build_count, after.computed_at) == (
        before.result,
        before.build_count,
        before.computed_at,
    )
    assert not derived.build_failed((await cache(pg_sessions)).result)


@pytest.fixture(params=["migration", "metadata"])
def fence_setup(request, database_url, alembic_config):
    """The same lock regressions run on upgrades and fresh metadata installations."""
    if request.param == "migration":
        command.upgrade(alembic_config, "head")
    else:
        from sqlalchemy import create_engine

        from app.db.base import Base

        engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
        try:
            Base.metadata.create_all(engine)
        finally:
            engine.dispose()
    return database_url


@pytest.mark.parametrize("kind", ["heart-rate", *ADAPTER_KINDS])
@pytest.mark.parametrize("operation", (*RAW_MUTATIONS, "rank-kept"))
async def test_build_lock_only_fences_changed_adapter_inputs(fence_setup, kind, operation):
    """Only a changed input waits for a builder. The selected cache ranks a Google daily
    summary by its latest sighting, so for those three types any change of the raw sighting
    (``unchanged``: no sightings-table row; ``rank-kept``: a later one is already there) is an
    input change: it waits and expires the selected days whatever the visible ranks (unit F,
    closing fix: another open transaction's change to them is invisible). The canonical days
    registered here never read sightings, so nothing of theirs expires."""
    engine = create_async_engine(fence_setup)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    writer = None
    try:
        mutation = await raw_mutation(sessions, kind, operation)
        last = DAY + timedelta(days=1)
        async with sessions.begin() as session:
            await derived.register_range(session, DAY, last, "UTC")
            assert await verify_guards(session) == []
        before = [(await cache(sessions, day)).revision for day in (DAY, last)]

        async def write():
            async with sessions.begin() as session:
                # A stalled unrelated write fails rather than hanging the suite.
                await session.execute(text("SET LOCAL statement_timeout = '8s'"))
                await session.execute(mutation)

        supported = kind != "heart-rate" and operation not in ("unchanged", "rank-kept")
        rank_move = kind.startswith("daily-") and operation in ("unchanged", "rank-kept")
        async with sessions.begin() as builder:
            await builder.execute(text(f"SELECT pg_advisory_xact_lock({BUILD_LOCK})"))
            writer = asyncio.create_task(write())
            if supported or rank_move:
                await _until_writer_waits(sessions)
                assert not writer.done()
                assert [(await cache(sessions, day)).revision for day in (DAY, last)] == before
            else:
                await asyncio.wait_for(writer, 30)  # finishes while BUILD_LOCK is still held
        await asyncio.wait_for(writer, 30)
        after = [(await cache(sessions, day)).revision for day in (DAY, last)]
        affected = [0] if supported else []
        if supported and operation in ("move", "supersession"):
            affected.append(1)
        assert [right - left for left, right in zip(before, after, strict=True)] == [
            int(index in affected) for index in range(2)
        ]
    finally:
        if writer is not None:
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
        await engine.dispose()


@pytest.mark.parametrize(
    "trigger",
    [
        "derived_raw_health_data_insert",
        "derived_raw_health_data_update",
        "derived_raw_health_data_supersessions_insert",
        "derived_raw_source_devices_insert",
    ],
)
async def test_verify_detects_changed_daily_type_conditions(pg_sessions, trigger):
    pg, _, _ = definitions()

    table, sql = pg[trigger]
    async with pg_sessions.begin() as session:
        assert await verify_guards(session) == []
        # Keep timing, function and ALWAYS intact; only remove one supported type.
        await session.execute(
            text(sql.replace("CREATE TRIGGER", "CREATE OR REPLACE TRIGGER").replace("'steps',", ""))
        )
        await session.execute(text(f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER {trigger}"))
        errors = await verify_guards(session)
        assert len(errors) == 1 and trigger in errors[0] and "was redefined" in errors[0]


@pytest.mark.parametrize("operation", ["manual", "flag"])
async def test_manual_writes_still_wait_for_daily_build(pg_sessions, operation):
    identifier = await manual(pg_sessions, 80)
    await read(pg_sessions)
    before = await cache(pg_sessions)

    async def write():
        if operation == "manual":
            await manual(pg_sessions, 81)
        else:
            async with pg_sessions.begin() as session:
                await record_flag(session, identifier, "test", True)

    async with pg_sessions.begin() as builder:
        await builder.execute(text(f"SELECT pg_advisory_xact_lock({BUILD_LOCK})"))
        writer = asyncio.create_task(write())
        try:
            await _until_writer_waits(pg_sessions)
            assert not writer.done()
        finally:
            await builder.rollback()
            await asyncio.wait_for(writer, 30)
    assert (await cache(pg_sessions)).revision > before.revision


async def test_selected_writer_invalidates_only_after_fenced_build_and_snapshot_refuses(
    pg_sessions,
):
    from dataclasses import replace

    from app.services.dashboard_views import selected_build_context
    from app.services.umay.codex_health import read_health

    context = selected_build_context()
    await store(pg_sessions, "steps", steps(count=120))
    calculated, release = asyncio.Event(), asyncio.Event()

    async def pause(session, day, timezone):
        result = await context.build(session, day, timezone)
        calculated.set()
        await asyncio.wait_for(release.wait(), 30)
        return result

    builder = asyncio.create_task(
        derived.build_range(pg_sessions, DAY, DAY, "UTC", context=replace(context, build=pause))
    )
    writer = None
    try:
        await asyncio.wait_for(calculated.wait(), 30)
        writer = asyncio.create_task(store(pg_sessions, "steps", steps(count=999)))
        async with pg_sessions() as session, asyncio.timeout(10):
            while not await session.scalar(  # noqa: ASYNC110 - PostgreSQL lock observation
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' "
                    "AND NOT granted AND objid=:key AND database = (SELECT oid FROM pg_database "
                    "WHERE datname = current_database()))"
                ),
                {"key": BUILD_LOCK},
            ):
                await asyncio.sleep(0.01)
        assert not writer.done()
        release.set()
        assert await asyncio.wait_for(builder, 30) == 1
        await asyncio.wait_for(writer, 30)
        async with pg_sessions() as snapshot_session:
            await snapshot_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            card = await derived.derived_range(snapshot_session, DAY, DAY, "UTC", context=context)
            assert card["days"][0]["state"] == "stale" and card["days"][0]["result"] is None
            key = (DAY, "UTC", f"source-daily/15:{context.selection_key}")
            row = await snapshot_session.get(DerivedDay, key)
            assert row.build_count == 1 and row.result["selected"]["steps"]["value"] == 120
            assert row.revision > row.built_revision
        reply = await read_health(
            pg_sessions, {"action": "daily", "start_date": str(DAY), "end_date": str(DAY)}
        )
        chosen = reply["days"][0]["selection"]["steps"]
        assert chosen["value"] == reply["days"][0]["steps"] == 999
        assert chosen["selection_key"] == context.selection_key
        async with pg_sessions() as session:
            row = await session.get(DerivedDay, key)
            assert row.build_count == 2 and row.built_revision == row.revision
            assert 0 < row.result["input_bytes"] < 65536
            keyed = KeyedOracle(get_settings())
            assert (
                reply["derived"]["days"][0]["result"]
                == keyed.derived_day(derived._current(DAY, row.revision, row.result))["result"]
            )
    finally:
        release.set()
        tasks = [task for task in (builder, writer) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _late_demo_step(day=DAY, count=35):
    start = T0 + (day - DAY)
    return Steps(
        provider=DEMO,
        google_data_point_id=f"synthetic-late-step-{day}",
        source_record_id=f"steps:{day}",
        start_time=start,
        end_time=start + timedelta(hours=1),
        count=count,
    )


async def test_prepared_registration_barrier_waits_for_a_writer_whose_trigger_already_ran(
    pg_sessions, monkeypatch
):
    first = DAY - timedelta(days=1)
    context = selected_build_context(Settings(_env_file=None, healthos_sources="google"))
    changed, release, preparing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    prepare = derived._prepare_chunk

    async def writer():
        async with pg_sessions.begin() as session:
            session.add(_late_demo_step())
            await session.flush()  # Trigger already found no cache keys and holds the shared fence.
            changed.set()
            await release.wait()

    async def observe(*args, **kwargs):
        preparing.set()
        return await prepare(*args, **kwargs)

    monkeypatch.setattr(derived, "_prepare_chunk", observe)
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        importer = tasks.create_task(writer())
        await changed.wait()
        builder = tasks.create_task(
            derived.build_range(pg_sessions, first, DAY, "UTC", context=context)
        )
        await blocked_on_a_lock(pg_sessions, builder)
        assert not preparing.is_set()
        async with pg_sessions() as session:
            assert (
                await session.scalars(select(DerivedDay.day).order_by(DerivedDay.day))
            ).all() == [
                first,
                DAY,
            ]
        release.set()
        await importer
        assert await builder == 2 and preparing.is_set()
    async with pg_sessions() as session:
        result = await derived.derived_range(session, first, DAY, "UTC", context=context)
        fresh = await context.build(session, DAY, "UTC")
    assert result["days"][1]["result"] == fresh.model_dump(mode="json", exclude_unset=True)
    assert fresh.input_rows == 1 and fresh.selected["steps"].value == 35


async def test_prepared_pg_writer_can_commit_between_days_and_a_rival_can_win(
    pg_sessions, monkeypatch
):
    first, last = DAY - timedelta(days=1), DAY + timedelta(days=1)
    identifier = await manual(pg_sessions, 80)
    context = selected_build_context(Settings(_env_file=None, healthos_sources="google"))
    build_day = derived.build_day
    committed, release = asyncio.Event(), asyncio.Event()
    observed = {}

    async def pause_before_next_day(factory, day, timezone, *args, **kwargs):
        result = await build_day(factory, day, timezone, *args, **kwargs)
        if day == first:
            committed.set()
            await release.wait()
        return result

    async def observe(session, day, timezone, **kwargs):
        observed[day] = (
            prepared_day_inputs(session, day, timezone, context.selection_key) is not None
        )
        return await context.build(session, day, timezone, **kwargs)

    monkeypatch.setattr(derived, "build_day", pause_before_next_day)
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        builder = tasks.create_task(
            derived.build_range(
                pg_sessions, first, last, "UTC", context=replace(context, build=observe)
            )
        )
        await committed.wait()
        async with pg_sessions.begin() as session:
            session.add(_late_demo_step())
            await record_flag(session, identifier, "test", True)
        assert not builder.done()
        assert (await build_day(pg_sessions, last, "UTC", context=context))["state"] == "current"
        release.set()
        assert await builder == 3
    assert observed == {first: True, DAY: False}
    async with pg_sessions() as session:
        rows = (await session.scalars(select(DerivedDay).order_by(DerivedDay.day))).all()
        for row in rows:
            expected = await context.build(session, row.day, "UTC")
            stored = dict(row.result)
            assert sorted(
                (
                    (table, key, size, tuple(scopes))
                    for table, key, size, scopes in stored.pop("_scoped_input_members")
                )
            ) == sorted(expected.input_members)
            assert stored == expected.model_dump(mode="json", exclude_unset=True)
            assert row.revision == row.built_revision and row.build_count == 1
    assert rows[1].result["selected"]["steps"]["value"] == 35
    assert rows[1].result["manual_profile"] == [] and rows[1].result["input_rows"] == 2


@pytest.mark.parametrize("phase", ["preparation", "second_write"])
async def test_prepared_pg_cancellation_closes_cursor_and_can_retry(
    pg_sessions, monkeypatch, phase
):
    first = DAY - timedelta(days=1)
    await manual(pg_sessions, 60, T0 - timedelta(days=2))
    context = selected_build_context(Settings(_env_file=None, healthos_sources="google"))
    entered, closed = asyncio.Event(), asyncio.Event()
    stream = AsyncSession.stream

    async def interrupted_stream(session, statement, **kwargs):
        rows = await stream(session, statement, **kwargs)
        if phase != "preparation" or "WITH prepared_days" not in str(statement):
            return rows

        class Cursor:
            async def __aiter__(self):
                async for row in rows:
                    entered.set()
                    await asyncio.Future()
                    yield row

            async def close(self):
                await rows.close()
                assert rows.closed
                closed.set()

        return Cursor()

    async def interrupted_build(session, day, timezone, **kwargs):
        result = await context.build(session, day, timezone, **kwargs)
        if phase == "second_write" and day == DAY:
            entered.set()
            await asyncio.Future()
        return result

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            patch.setattr(AsyncSession, "stream", interrupted_stream)
            builder = tasks.create_task(
                derived.build_range(
                    pg_sessions,
                    first,
                    DAY,
                    "UTC",
                    context=replace(context, build=interrupted_build),
                )
            )
            await entered.wait()
            builder.cancel()
            with pytest.raises(asyncio.CancelledError):
                await builder
        if phase == "preparation":
            assert closed.is_set()
        expected_count = 2 if phase == "preparation" else 1
        assert (
            await derived.build_range(pg_sessions, first, DAY, "UTC", context=context)
            == expected_count
        )
    async with pg_sessions() as session:
        rows = (await session.scalars(select(DerivedDay).order_by(DerivedDay.day))).all()
        assert [row.build_count for row in rows] == [1, 1]
        assert all(row.revision == row.built_revision for row in rows)


async def test_pg_prepared_metadata_plans_and_cache_fetch_single_row(
    pg_sessions, monkeypatch, record_property
):
    first = DAY - timedelta(days=3)
    settings = Settings(_env_file=None, healthos_sources="google")
    await manual(pg_sessions, 60, T0 - timedelta(days=5))
    async with pg_sessions.begin() as session:
        session.add(_late_demo_step())
    engine = pg_sessions.kw["bind"].sync_engine
    queries, portal_batches = [], []
    refill = _StreamingCursor._buffer_rows

    def trace(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.startswith("WITH prepared_days"):
            queries.append((statement, parameters))

    def measure(cursor):
        refill(cursor)
        if cursor.single_row:
            portal_batches.append(len(cursor._rowbuffer))

    monkeypatch.setattr(_StreamingCursor, "_buffer_rows", measure)
    event.listen(engine, "before_cursor_execute", trace)
    try:
        actual = await read_health(
            pg_sessions,
            {"action": "daily", "start_date": str(first), "end_date": str(DAY), "timezone": "UTC"},
            settings=settings,
        )
    finally:
        event.remove(engine, "before_cursor_execute", trace)
    # The daily transfer's one item statement streams, one row per portal fetch: the
    # manual arm's four rows (each window date's latest weight group, here the same
    # 60 measured five days before: one row per date, as each day's manual profile is
    # composed from its own date's rows), then the four day rows, then the empty fetch
    # that ends the stream. No Google input is paid (the step is a demo direct row read
    # by the live collection), so no descriptor, input or other read row arrives. An
    # unexpected row adds an entry; a batched refill makes one larger than one.
    assert len(queries) == 9 and portal_batches == [1] * 4 + [1] * 4 + [0]
    assert actual["days"][0]["selection"]["steps"]["value"] == 35

    async with pg_sessions() as session:
        connection = await session.connection()
        for name, match, index in (
            ("direct_steps", "JOIN prepared_days ON steps.", "ix_steps_provider_record"),
            ("manual", "manual_measurements", "ix_manual_measurements_metric_time"),
        ):
            statement, parameters = next(
                (sql, args) for sql, args in queries if match in sql.replace("\n", " ")
            )
            plan = await connection.exec_driver_sql(
                "EXPLAIN (FORMAT JSON) " + statement, parameters
            )
            record_property(f"{name}_plan", repr(plan.scalar_one()))
            # Tiny test tables may choose sequential scans. Prove the index path exists.
            await connection.exec_driver_sql("SET LOCAL enable_seqscan = off")
            indexed = await connection.exec_driver_sql(
                "EXPLAIN (FORMAT JSON) " + statement, parameters
            )
            assert index in repr(indexed.scalar_one())
            await connection.exec_driver_sql("SET LOCAL enable_seqscan = on")


async def test_selected_interpretation_matches_postgresql_cache_in_repeatable_read(pg_sessions):
    await store(pg_sessions, "steps", steps(count=91))
    arguments = {
        "action": "baseline",
        "start_date": str(DAY),
        "end_date": str(DAY),
        "metric": "steps",
        "timezone": "UTC",
        "lookback_days": 14,
    }
    default = await read_health(pg_sessions, arguments)
    selected = await read_health(pg_sessions, arguments | {"basis": "selected"})
    selection = default["selected_interpretation"]
    (cell,) = selection["cells"]
    (summary,) = selected["summaries"]
    assert cell["value"] == summary["value"] == 91
    assert cell["evidence_digest"] == summary["evidence_digest"]
    async with pg_sessions() as session:
        key = selection["selection_key"]
        board = await dashboard_data(
            session, query=DashboardQuery(DAY, 1, "UTC"), include_selected_sources=True
        )
        result = await session.scalar(
            select(DerivedDay.result).where(
                DerivedDay.day == DAY,
                DerivedDay.method == f"source-daily/15:{key}",
                DerivedDay.timezone == "UTC",
            )
        )
    assert board["selection_key"] == key
    shown = board["days"][0]["sources"]["steps"]["selected"]
    assert len(shown["observation_id"]) == 64
    assert {
        key: value
        for key, value in shown.items()
        if key not in {"observation_id", "evidence_digest"}
    } == cell["selected"]
    evidence = result["selected"]["steps"]["evidence"]
    # P07/P08: the dashboard and the PostgreSQL cache keep one plain digest; Umay receives the
    # keyed tag of exactly that digest (independent oracle over the cache's own value).
    keyed = KeyedOracle(get_settings())
    assert shown["evidence_digest"] == evidence["digest"]
    assert cell["evidence_digest"] == keyed.digest(evidence["digest"])
    assert summary["evidence_digest"] == keyed.digest(evidence["digest"])
    assert keyed.members(evidence["ids"]) == [item["record"] for item in summary["evidence"]]


async def test_checked_baseline_rejects_corrected_steps_in_postgresql(pg_sessions):
    await store(pg_sessions, "steps", steps("first", 100))
    context = selected_build_context()
    async with pg_sessions() as session:
        board = await dashboard_data(
            session, query=DashboardQuery(DAY, 1, "UTC"), include_selected_sources=True
        )
    displayed = DisplayedSelection(
        board["selection_key"],
        DisplayedSources.model_validate(
            {"steps": board["days"][0]["sources"]["steps"]["selected"]}
        ).root,
    )
    await prepare_baseline(pg_sessions, DAY, "UTC", context=context, account_inputs=True)
    async with pg_sessions() as session:
        assert (
            await dashboard_baseline(session, DAY, "UTC", context=context, displayed=displayed)
        )["rows"][0]["value"] == 100
    await store(pg_sessions, "steps", steps("later", 420, T0 + timedelta(hours=1)))
    await prepare_baseline(pg_sessions, DAY, "UTC", context=context, account_inputs=True)
    async with pg_sessions() as session:
        stale = await dashboard_baseline(session, DAY, "UTC", context=context, displayed=displayed)
    assert stale["rows"] == []
    assert stale["not_comparable"] == {"steps": "displayed_selection_changed"}


async def test_checked_pg_baseline_identifies_the_exact_hrv_field(pg_sessions):
    kind = "daily-heart-rate-variability"
    await store(
        pg_sessions,
        kind,
        *(
            summary(
                kind,
                str(i),
                DAY - timedelta(days=i),
                rmssd=50 if i == 0 else 76 + i % 7,
                deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds=(
                    50 if i == 0 else 32 + i % 7
                ),
            )
            for i in range(32)
        ),
    )
    context = selected_build_context()
    async with pg_sessions() as session:
        board = await dashboard_data(
            session, query=DashboardQuery(DAY, 1, "UTC"), include_selected_sources=True
        )
    displayed = DisplayedSelection(
        board["selection_key"],
        DisplayedSources.model_validate(
            {"hrv_ms": board["days"][0]["sources"]["hrv_ms"]["selected"]}
        ).root,
    )
    await prepare_baseline(pg_sessions, DAY, "UTC", context=context, account_inputs=True)
    row_indices = {}
    async with pg_sessions() as session:
        plain = await dashboard_baseline(session, DAY, "UTC", context=context)
        checked = await dashboard_baseline(
            session, DAY, "UTC", context=context, displayed=displayed, row_indices=row_indices
        )
    assert checked == plain
    assert {row["percentile"] for row in checked["rows"]} == {0, 100}
    winner = checked["rows"][row_indices["hrv_ms"]]
    assert (winner["value"], winner["statistics"]["median"], winner["percentile"]) == (50, 35, 100)


async def test_selected_pg_scopes_a_window_refusal_and_never_promotes_a_runner_up(pg_sessions):
    prior = DAY - timedelta(days=31)
    kind = "daily-resting-heart-rate"
    await store(
        pg_sessions,
        kind,
        *(
            summary(kind, str(i), DAY - timedelta(days=i), beatsPerMinute=52 + i % 6)
            for i in range(32)
        ),
    )
    await store_page(
        pg_sessions,
        "steps",
        [
            daily_steps(day, steps=913) | {"fixture_padding": "x" * (size * 1024 * 1024)}
            for day, size in ((DAY - timedelta(days=5), 9), (DAY, 17))
        ],
        T0,
    )
    await store(pg_sessions, "steps", steps("runner-up", 73))
    async with pg_sessions.begin() as session:
        await normalize_window(session, prior, DAY)
    settings = Settings(_env_file=None, app_env="test", source_precedence_health="GARMIN,FITBIT")
    async with pg_sessions() as session:
        board = await dashboard_data(
            session, settings=settings, query=DashboardQuery(DAY, 1, "UTC")
        )
    assert board["days"][0]["steps"] == 913
    result = await read_health(
        pg_sessions,
        {
            "action": "baseline",
            "start_date": str(DAY),
            "end_date": str(DAY),
            "timezone": "UTC",
            "basis": "selected",
        },
        settings=settings,
    )
    assert [(row["metric"], row["support_days"]) for row in result["summaries"]] == [
        ("resting_bpm", 31),
    ]
    assert result["selected_interpretation"]["cells"] == [
        {"date": str(DAY), "metric": "steps", "missing_reason": "input_budget_exceeded"},
    ]


async def test_checked_pg_baseline_keeps_mixed_legacy_rows(pg_sessions):
    kind = "daily-oxygen-saturation"
    await store(
        pg_sessions,
        kind,
        summary(kind, "a", DAY, averagePercentage=94, measurementMethod="A"),
        summary(kind, "b", DAY, averagePercentage=96, measurementMethod="B"),
    )
    await store_page(pg_sessions, "steps", [daily_steps(DAY, steps=731)], T0)
    async with pg_sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
        board = await dashboard_data(
            session, query=DashboardQuery(DAY, 1, "UTC"), include_selected_sources=True
        )
    sources = board["days"][0]["sources"]
    displayed = DisplayedSelection(
        board["selection_key"],
        DisplayedSources.model_validate(
            {metric: sources[metric]["selected"] for metric in ("steps", "spo2")}
        ).root,
    )
    context = selected_build_context()
    await prepare_baseline(pg_sessions, DAY, "UTC", context=context, account_inputs=True)
    indices = {}
    async with pg_sessions() as session:
        plain = await dashboard_baseline(session, DAY, "UTC", context=context)
        checked = await dashboard_baseline(
            session, DAY, "UTC", context=context, displayed=displayed, row_indices=indices
        )
    rows = checked["rows"]
    assert checked["basis"] == "streams" and checked["not_comparable"] == {}
    assert rows[:-1] == plain["rows"]
    assert {row["value"] for row in rows[:-1]} == {94, 96}
    assert rows[indices["spo2"]]["value"] == 96
    assert indices["steps"] == len(rows) - 1
    assert rows[-1]["provider"] == "GARMIN"
    assert rows[-1]["evidence_digest"] == sources["steps"]["selected"]["evidence_digest"]
