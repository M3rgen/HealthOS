from asyncio import gather
from dataclasses import replace
from hashlib import sha256

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Text, cast, create_engine, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.plugin_adoption import ADAPTER, PAYLOAD, RECORD, legacy_rows
from support.plugin_adoption import BINDING as RETAINED
from support.plugin_adoption import receipt as legacy_id
from test_plugin_adoption import (
    LEGACY_BODY,
    LEGACY_RECORD,
    LEGACY_VERSION,
    assert_linked_writes,
    insert_old_record,
    read_replay,
    seed_retained_archive,
    transaction_session,
)
from test_plugin_archive import BINDING, StreamOperation, raw_record, seed_plugins
from test_plugin_archive import capacity as capacity

from app.core.plugin_types import RawRecord
from app.models.plugin_archive import (
    PluginLegacyArchive,
    PluginObservation,
    PluginPayload,
    PluginRecord,
)
from app.models.plugins import InstalledPlugin
from app.services.archive.plugin_adoption import adopt_legacy_archive
from app.services.archive.plugin_payloads import Observation, PluginArchiveError, append_observation
from app.services.archive.plugin_records import ArchiveContext, PluginArchive
from app.services.archive.plugin_streams import StreamIdentity, StreamWriter, recover_stream

pytestmark = pytest.mark.integration


async def test_concurrent_record_payload_and_stream_receipts(pg_sessions, capacity):
    await seed_plugins(pg_sessions, BINDING.plugin_id)
    admission = capacity(slots=8)
    archive = PluginArchive(pg_sessions, BINDING, admission)

    async def ingest():
        payload = await archive.append_payload(b"malformed{", media_type="application/json")
        record = raw_record(body={"value": 7})
        record["payload_id"] = payload.id
        [version] = await archive.append_records([record])
        async with pg_sessions.begin() as session:
            delivery = await append_observation(
                session,
                BINDING.plugin_id,
                "delivery",
                Observation(record_id=version.id, payload_id=payload.id, key="source-version"),
            )
        return payload, version, delivery

    writes = await gather(*(ingest() for _ in range(8)))
    assert len({payload.id for payload, _, _ in writes}) == 1
    assert len({record.id for _, record, _ in writes}) == 1
    assert len({delivery for _, _, delivery in writes}) == 1
    assert sum(not record.duplicate for _, record, _ in writes) == 1
    operation = StreamOperation()
    identity = StreamIdentity(
        operation.id, BINDING.plugin_id, "default", BINDING.source_code, "application/octet-stream"
    )
    writer = StreamWriter(pg_sessions, identity)
    with admission.claim(identity) as claim:
        await writer.start()
        claim.begin()
        await writer.append(b"first")
        await writer.append(b"second")
    with pytest.raises(PluginArchiveError, match="archive_stream_owner"):
        await recover_stream(pg_sessions, replace(identity, media_type="text/plain"), capacity())
    first = await recover_stream(pg_sessions, identity, admission)
    second = await recover_stream(pg_sessions, identity, capacity())
    assert first == second and not first.complete
    assert first.sha256 == sha256(b"firstsecond").hexdigest()
    assert first.size_bytes == len(b"firstsecond")
    async with pg_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PluginRecord)) == 1
        assert await session.scalar(select(func.count()).select_from(PluginPayload)) == 2
        assert await session.scalar(select(func.count()).select_from(PluginObservation)) == 1


async def test_overlap_adoption_retry_and_disable_preserve_postgresql_evidence(
    database_url, capacity
):
    sync = create_engine(make_url(database_url).set(drivername="postgresql+psycopg"))
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        with sync.begin() as connection:
            seed_retained_archive(connection)
            before_cutover = legacy_rows(connection)
        command.upgrade(Config("alembic.ini"), "head")
        with sync.connect() as connection:
            assert legacy_rows(connection) == before_cutover

        await seed_plugins(sessions, RETAINED.plugin_id)
        staged = PluginArchive(sessions, RETAINED, capacity())
        original = await staged.append_payload(
            LEGACY_BODY, media_type="application/json", channel="delivery"
        )
        (known,) = await staged.append_records([{**LEGACY_RECORD, "channel": "delivery"}])
        assert not known.duplicate

        async def old_writer():
            async with engine.begin() as connection:
                await connection.run_sync(insert_old_record, key="overlap", row_id=3)

        concurrent: RawRecord = {**LEGACY_RECORD, "key": "overlap", "channel": "delivery"}
        _, new = await gather(old_writer(), staged.append_records([concurrent]))
        assert not new[0].duplicate
        with sync.connect() as connection:
            after_overlap = legacy_rows(connection)

        async with sessions.begin() as session:
            legacy = await adopt_legacy_archive(session, RETAINED, ADAPTER)
            assert legacy is not None
        adopted = PluginArchive(
            sessions,
            RETAINED,
            capacity(),
            legacy=legacy,
            context=ArchiveContext(transaction_session=transaction_session),
        )
        (duplicate,) = await adopted.append_records([concurrent])
        assert duplicate.duplicate and duplicate.id == legacy_id(RECORD, 3)
        payload = await adopted.append_payload(
            LEGACY_BODY, media_type="application/json", channel="delivery"
        )
        assert payload.id == legacy_id(PAYLOAD, 1)
        assert payload.sha256 == original.sha256
        async with sessions.begin() as session:
            await adopt_legacy_archive(session, RETAINED, ADAPTER)
            plugin = await session.get(InstalledPlugin, RETAINED.plugin_id)
            assert plugin is not None
            plugin.enabled = False
            plugin.state = "disabled"

        rows = await read_replay(adopted, sessions)
        assert len(rows) == 3
        retained = {row["key"]: row for row in rows}
        assert retained["same"]["record_id"] == legacy_id(RECORD, 1)
        assert retained["overlap"]["record_id"] == duplicate.id
        assert retained["overlap"]["content_hash"] == LEGACY_VERSION
        async with sessions() as session:
            counts = select(func.count())
            assert await session.scalar(counts.select_from(PluginLegacyArchive)) == 6
            assert await session.scalar(counts.select_from(PluginRecord)) == 2
            assert await session.scalar(counts.select_from(PluginPayload)) == 1
            assert (await session.get(PluginRecord, known.id)) is not None
            assert (await session.get(PluginPayload, original.id)) is not None
        with sync.connect() as connection:
            assert legacy_rows(connection) == after_overlap
    finally:
        await engine.dispose()
        sync.dispose()


@pytest.mark.parametrize("text_key", [False, True], ids=["numeric-key", "text-key"])
async def test_postgresql_links_adopted_records_and_observations(database_url, capacity, text_key):
    sync = create_engine(make_url(database_url).set(drivername="postgresql+psycopg"))
    engine = create_async_engine(database_url)
    try:
        with sync.begin() as connection:
            seed_retained_archive(connection)
            before = legacy_rows(connection)
        command.upgrade(Config("alembic.ini"), "head")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        await seed_plugins(sessions, RETAINED.plugin_id)
        adapter = ADAPTER
        if text_key:
            # One adapter exposes a normalized text key; core must not assume numeric SQL types.
            rows = select(*RECORD.c, cast(RECORD.c.id, Text).label("source_pk")).subquery()
            relation = replace(ADAPTER.relations["record"], rows=rows, key="source_pk")
            adapter = replace(ADAPTER, relations=ADAPTER.relations | {"record": relation})
        async with sessions.begin() as session:
            legacy = await adopt_legacy_archive(session, RETAINED, adapter)
        assert legacy is not None
        await assert_linked_writes(sessions, capacity(), legacy)
        with sync.connect() as connection:
            assert legacy_rows(connection) == before
    finally:
        await engine.dispose()
        sync.dispose()
