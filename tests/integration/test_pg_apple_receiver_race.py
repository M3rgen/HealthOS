"""Phone receipts and ownership across independent PostgreSQL connections."""

import asyncio

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.apple_import import HEAD, TAIL, count, record, run
from support.apple_receiver import AUTH, PHONE, build, client, payload

from app.core.receiver_endpoints import APPLE_RECEIVER_PATH as PATH
from app.models.apple import AppleImport, ApplePayload, AppleRawRecord
from app.models.health import Steps
from app.services.providers import apple_archive, apple_normalize

pytestmark = pytest.mark.integration


async def wait_for_blocker(sessions, first, second):
    async with sessions() as observer:
        while True:
            if await observer.scalar(
                text("SELECT :first = ANY(pg_blocking_pids(:second)) FROM pg_sleep(0.02)"),
                {"first": first, "second": second},
            ):
                return


async def test_concurrent_phone_deliveries_race_at_unique_receipt(
    pg_sessions, database_url, monkeypatch, tmp_path
):
    engine = create_async_engine(database_url, hide_parameters=True)
    other = async_sessionmaker(engine, expire_on_commit=False)
    first, _ = build(monkeypatch, pg_sessions, tmp_path)
    second, _ = build(monkeypatch, other, tmp_path)
    body = payload()
    inserting, waiter, commit, allow_normalize = (asyncio.Event() for _ in range(4))
    normalize_started = asyncio.Event()
    pids = []
    original_store = apple_archive.store_payload
    original_normalize = apple_normalize.normalize_records

    async def hold_transaction(session, *args, **kwargs):
        pids.append(await session.scalar(text("SELECT pg_backend_pid()")))
        if len(pids) == 1:
            result = await original_store(session, *args, **kwargs)
            inserting.set()
            await commit.wait()
            return result
        waiter.set()
        return await original_store(session, *args, **kwargs)

    async def hold_normalization(session, records):
        normalize_started.set()
        await allow_normalize.wait()
        return await original_normalize(session, records)

    monkeypatch.setattr(apple_archive, "store_payload", hold_transaction)
    monkeypatch.setattr(apple_normalize, "normalize_records", hold_normalization)
    try:
        async with client(first, PHONE) as phone, client(second, PHONE) as twin:
            async with asyncio.timeout(15), asyncio.TaskGroup() as group:
                one = group.create_task(phone.post(PATH, content=body, headers=AUTH))
                await inserting.wait()
                two = group.create_task(twin.post(PATH, content=body, headers=AUTH))
                await waiter.wait()
                await wait_for_blocker(pg_sessions, *pids)
                commit.set()
                await normalize_started.wait()
                # One owner may be normalizing and the other sends a bounded retry response.
                done, _ = await asyncio.wait([one, two], return_when=asyncio.FIRST_COMPLETED)
                (busy,) = done
                assert busy.result().status_code == 503
                assert busy.result().headers["retry-after"] == "30"
                allow_normalize.set()
            answers = [one.result(), two.result()]
            assert sorted(x.status_code for x in answers) == [200, 503]
            assert (await twin.post(PATH, content=body, headers=AUTH)).json() == {
                "status": "duplicate"
            }
        async with pg_sessions() as session:
            (received,) = await session.scalars(select(ApplePayload.body))
            assert received == body
        assert await count(pg_sessions, AppleImport) == 1
        assert await count(pg_sessions, AppleRawRecord) == await count(pg_sessions, Steps) == 1
    finally:
        await engine.dispose()


async def test_external_process_import_lock_preserves_phone_body_and_retry(
    pg_sessions, database_url, monkeypatch, tmp_path
):
    engine = create_async_engine(database_url, hide_parameters=True)
    other = async_sessionmaker(engine, expire_on_commit=False)
    app, _ = build(monkeypatch, other, tmp_path)
    body = payload()
    started, release = asyncio.Event(), asyncio.Event()

    async def export():
        yield HEAD + record()
        started.set()
        await release.wait()
        yield TAIL

    try:
        async with client(app) as phone:
            async with asyncio.timeout(15), asyncio.TaskGroup() as group:
                imported = group.create_task(run(pg_sessions, export()))
                await started.wait()
                busy = await phone.post(PATH, content=body, headers=AUTH)
                assert busy.status_code == 503
                async with other() as session:
                    (received,) = await session.scalars(select(ApplePayload.body))
                    assert received == body
                release.set()
            assert imported.result()["status"] == "done"
            assert (await phone.post(PATH, content=body, headers=AUTH)).json() == {"status": "ok"}
        assert await count(other, AppleImport) == await count(other, Steps) == 2
    finally:
        await engine.dispose()


async def test_postgres_keeps_decoded_nul_in_wire_bytes_only(pg_sessions, monkeypatch, tmp_path):
    app, _ = build(monkeypatch, pg_sessions, tmp_path)
    body = payload("Synthetic-NUL-Canary\x00")
    async with client(app) as phone:
        invalid = await phone.post(PATH, content=body, headers=AUTH)
        assert invalid.status_code == 400 and "Synthetic-NUL-Canary" not in invalid.text
    async with pg_sessions() as session:
        (received,) = await session.scalars(select(ApplePayload.body))
        assert received == body
    assert await count(pg_sessions, AppleImport) == 1
    assert await count(pg_sessions, AppleRawRecord) == await count(pg_sessions, Steps) == 0
