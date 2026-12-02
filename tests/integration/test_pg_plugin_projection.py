import pytest
from test_plugin_archive import capacity as capacity
from test_plugin_sources import exercise_occupied_key, exercise_revision, exercise_targets

pytestmark = pytest.mark.integration


async def test_all_targets_and_longest_provider(pg_sessions, capacity):
    await exercise_targets(pg_sessions, capacity)


async def test_changed_raw_versions_preserve_scoped_alternatives(pg_sessions, capacity):
    await exercise_revision(pg_sessions, capacity)


async def test_scalar_reclassification(pg_sessions, capacity):
    from test_plugin_sources import exercise_scalar_reclassification

    await exercise_scalar_reclassification(pg_sessions, capacity)


async def test_independent_connections_keep_latest_raw_evidence(pg_sessions, capacity):
    from asyncio import Event, gather

    from sqlalchemy import func, select
    from test_plugin_archive import raw_record, seed_plugins
    from test_plugin_sources import HEART, PLUGIN, make_archive

    from app.models import health
    from app.models.plugin_archive import PluginRecord
    from app.models.plugin_projection import PluginProjectionOutput
    from app.services.providers.plugin_sources import PluginProjectionWriter

    await seed_plugins(pg_sessions, PLUGIN)
    writer = PluginProjectionWriter(PLUGIN)
    archive = make_archive(pg_sessions, capacity, writer)
    first_inserted, second_inserted = Event(), Event()

    async def ingest(first):
        async with archive.batch() as batch:
            if not first:
                await first_inserted.wait()
            [version] = await batch.append_records([raw_record(body={"v": 1 if first else 2})])
            if first:
                first_inserted.set()
                await second_inserted.wait()
            else:
                second_inserted.set()
            await batch.project(
                "heart_rate",
                {**HEART, "value": 71 if first else 82},
                key="same",
                record_id=version.id,
            )
        return version.id

    _, latest = await gather(ingest(True), ingest(False))
    async with pg_sessions() as session:
        row = (await session.scalars(select(health.HeartRate))).one()
        receipt = (await session.scalars(select(PluginProjectionOutput))).one()
        assert (row.bpm, row.source_record_id, receipt.record_id) == (82, latest, latest)
        assert await session.scalar(select(func.count()).select_from(PluginRecord)) == 2


async def test_frozen_snapshot_refuses_to_write(pg_sessions, capacity):
    from sqlalchemy import func, select, text
    from test_plugin_archive import raw_record, seed_plugins
    from test_plugin_sources import HEART, PLUGIN, make_archive

    from app.core.plugin_types import ProjectionOutput
    from app.models import health
    from app.services.archive import PluginArchiveError
    from app.services.providers.plugin_sources import PluginProjectionWriter

    await seed_plugins(pg_sessions, PLUGIN)
    writer = PluginProjectionWriter(PLUGIN)
    archive = make_archive(pg_sessions, capacity, writer)
    [receipt] = await archive.append_records([raw_record()])
    async with pg_sessions.begin() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        with pytest.raises(PluginArchiveError, match="projection_requires_read_committed"):
            await writer(
                session, writer.binding, ProjectionOutput("heart_rate", "one", receipt.id, HEART)
            )
        assert await session.scalar(select(func.count()).select_from(health.HeartRate)) == 0


async def test_occupied_key_preserves_google_and_checks_existing_provenance(pg_sessions, capacity):
    await exercise_occupied_key(pg_sessions, capacity)


async def test_normalized_query_and_daily_hide_superseded_outputs(pg_sessions, capacity):
    from test_plugin_sources import exercise_current_reads

    await exercise_current_reads(pg_sessions, capacity)


async def test_preexisting_retained_normalized_rows_and_native_successor(pg_sessions, capacity):
    from support.plugin_adoption import BINDING, seed_retained_archive
    from test_plugin_archive import seed_plugins
    from test_plugin_sources import exercise_retained_reads

    await seed_plugins(pg_sessions, BINDING.plugin_id)
    async with pg_sessions.begin() as session:
        connection = await session.connection()
        await connection.run_sync(seed_retained_archive)
    await exercise_retained_reads(pg_sessions, capacity)
