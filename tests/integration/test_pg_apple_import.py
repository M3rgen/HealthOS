"""Real advisory ownership and transaction rollback on a disposable PostgreSQL database."""

import asyncio

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.apple_import import HEAD, TAIL, chunks, count, record, run, xml

from app.apple.records import EXPORT
from app.db.postgres import APPLE_NAMESPACE, advisory_key
from app.models.apple import AppleImport, AppleRawRecord, AppleSource
from app.models.health import Steps
from app.services.providers import apple_import, apple_normalize

pytestmark = pytest.mark.integration


async def test_another_engine_cannot_import_replay_or_close_an_active_owner(
    pg_sessions, database_url, monkeypatch
):
    monkeypatch.setattr(apple_import, "BATCH_RECORDS", 1)
    another_engine = create_async_engine(database_url)
    another = async_sessionmaker(another_engine, expire_on_commit=False)
    started, release = asyncio.Event(), asyncio.Event()

    async def upload():
        yield HEAD + record()
        started.set()
        await release.wait()
        yield TAIL

    try:
        async with asyncio.TaskGroup() as workers:
            first = workers.create_task(run(pg_sessions, upload()))
            try:
                await asyncio.wait_for(started.wait(), 10)
                async with another() as session:
                    owners = await session.scalar(
                        text(
                            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                            "AND classid = :namespace AND objid = :key AND objsubid = 2 "
                            "AND database = (SELECT oid FROM pg_database "
                            "WHERE datname = current_database()) AND granted"
                        ),
                        {"namespace": APPLE_NAMESPACE, "key": advisory_key(EXPORT) % 2**32},
                    )
                    assert owners == 1
                with pytest.raises(apple_import.ImportBusy):
                    await run(another, chunks(xml()))
                with pytest.raises(apple_import.ImportBusy):
                    await apple_import.normalize_existing(another, None)
                await apple_import.recover_interrupted(another)
                async with another() as session:
                    item = await session.scalar(select(AppleImport))
                    assert item.status == "running" and item.records_new == 1
            finally:
                release.set()
        assert first.result()["status"] == "done"
        again = await run(another, chunks(xml()))
        assert again["records_new"] == again["rows_written"] == 0
        assert await count(another, AppleImport) == 2
    finally:
        await another_engine.dispose()


@pytest.mark.parametrize(
    "statement",
    [
        "DO $$ BEGIN RAISE EXCEPTION 'synthetic' USING ERRCODE = '40P01'; END $$",
        "DO $$ BEGIN RAISE EXCEPTION 'synthetic' USING ERRCODE = '40001'; END $$",
        "INSERT INTO apple_imports (id, channel, origin, status, started_at, updated_at, "
        "bytes_read, records_read, records_new, rows_written, summary) "
        "SELECT id, channel, origin, status, started_at, updated_at, "
        "bytes_read, records_read, records_new, rows_written, summary FROM apple_imports",
    ],
    ids=["deadlock", "serialization", "primary-key"],
)
async def test_native_errors_retry_the_entire_batch(pg_sessions, monkeypatch, statement):
    normalize = apple_normalize.normalize_records
    tries = 0

    async def fail_once(session, records):
        nonlocal tries
        tries += 1
        stats = await normalize(session, records)
        if tries == 1:
            await session.execute(text(statement))
        return stats

    monkeypatch.setattr(apple_normalize, "normalize_records", fail_once)
    row = await run(pg_sessions, chunks(xml(2)))
    assert tries == 2
    assert row["records_read"] == row["records_new"] == row["rows_written"] == 2
    assert await count(pg_sessions, AppleRawRecord) == await count(pg_sessions, Steps) == 2
    async with pg_sessions() as session:
        assert await session.scalar(select(AppleSource.records)) == 2
