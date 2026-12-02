"""P11 production-dialect lease fencing and independent, converging receiver transactions."""

import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import func, select, update
from test_plugin_archive import PLUGIN, seed_plugins
from test_plugin_archive import capacity as capacity
from test_plugin_imports import HEADERS, MEDIA, ZERO, chunks, host
from test_plugin_webhooks import AUTH, Controls

from app.models.plugin_archive import (
    PluginImportOperation,
    PluginPayload,
    PluginRecord,
    PluginWebhookDelivery,
)
from app.services.providers.plugin_imports import PluginImports
from app.services.providers.plugin_ingress import IngressError
from app.services.providers.plugin_webhooks import PluginWebhooks

pytestmark = pytest.mark.integration


async def test_http_cli_lease_contention_and_independent_concurrent_hae_sources(
    pg_sessions, capacity, tmp_path
):
    await seed_plugins(pg_sessions, PLUGIN)
    begun, release = asyncio.Event(), asyncio.Event()
    runs = []

    async def file(call, incoming, op):
        await call.archive.append_stream(incoming, operation=op)
        begun.set()
        await release.wait()
        return ZERO

    async def ingest(call, body):
        receipt = await call.archive.append_payload(body, media_type="application/json")
        result = await call.archive.append_records(
            [
                {
                    "key": "source:phone",
                    "kind": "source",
                    "body": {"source": "phone"},
                    "payload_id": receipt.id,
                }
            ]
        )
        runs.append((body, result[0].id))
        return ZERO | {"records": 1, "new": int(not result[0].duplicate)}

    h = host(pg_sessions, capacity(slots=8), importer=file, receiver=ingest)
    web = PluginImports(h)
    cli = PluginImports(replace(h, admission=capacity(slots=8)))
    ctrl = Controls()
    phone = PluginWebhooks(h, secret=ctrl.secret, policy=ctrl.policy)
    work = asyncio.create_task(web.upload(PLUGIN, "file", HEADERS, chunks(b"export")))
    try:
        await asyncio.wait_for(begun.wait(), 10)
        local = tmp_path / "local.xml"
        local.write_bytes(b"selected export")
        with pytest.raises(IngressError, match="import_busy"):
            await cli.file(PLUGIN, "file", local, media_type=MEDIA)
        first, duplicate = await asyncio.gather(
            *(phone.receive(PLUGIN, "inbox", AUTH, chunks(b'{"day":1}')) for _ in range(2))
        )
        assert first == duplicate == ZERO | {"records": 1, "new": 1}
        assert len(runs) == 1
        second, third = await asyncio.gather(
            *(phone.receive(PLUGIN, "inbox", AUTH, chunks(b)) for b in (b'{"day":2}', b'{"day":3}'))
        )
        assert second == third == ZERO | {"records": 1}
        assert len({r[1] for r in runs}) == 1
    finally:
        release.set()
        assert await asyncio.wait_for(work, 10) == ZERO
    async with pg_sessions() as session:
        for model, count in (
            (PluginPayload, 4),
            (PluginImportOperation, 4),
            (PluginRecord, 1),
            (PluginWebhookDelivery, 3),
        ):
            assert await session.scalar(select(func.count()).select_from(model)) == count


async def test_expired_owner_cannot_commit_into_new_operation(pg_sessions, capacity):
    await seed_plugins(pg_sessions, PLUGIN)

    async def callback(*args):
        return ZERO

    service = PluginImports(host(pg_sessions, capacity(), importer=callback))
    first = await service.acquire(PLUGIN, "file", 1024, 4096)
    async with pg_sessions.begin() as session:
        await session.execute(
            update(PluginImportOperation)
            .where(PluginImportOperation.id == first.id)
            .values(lease_expires_at=func.now())
        )
    second = await service.acquire(PLUGIN, "file", 1024, 4096)
    async with pg_sessions.begin() as session:
        with pytest.raises(IngressError, match="import_lease_lost"):
            await first.fence(session)
    await second.finish(result=ZERO)
    async with pg_sessions() as session:
        prior = await session.get(PluginImportOperation, first.id)
        assert (prior.status, prior.error_code) == ("incomplete", "import_lease_expired")
        assert (await session.get(PluginImportOperation, second.id)).status == "succeeded"


async def test_expired_stream_with_committed_fragment_becomes_incomplete_receipt(
    pg_sessions, capacity
):
    from app.services.archive.plugin_streams import StreamIdentity, StreamWriter

    await seed_plugins(pg_sessions, PLUGIN)

    async def cb(*args):
        return ZERO

    h = host(pg_sessions, capacity(slots=1), importer=cb)
    service = PluginImports(h)
    first = await service.acquire(PLUGIN, "file", 1024, 4096)
    identity = StreamIdentity(first.id, PLUGIN, "file", PLUGIN, MEDIA)
    await first.start_stream(identity)
    with h.admission.claim(identity) as held:
        held.begin()
        writer = StreamWriter(pg_sessions, identity)
        await writer.start()
        await writer.append(b"accepted prefix")
    async with pg_sessions.begin() as session:
        await session.execute(
            update(PluginImportOperation)
            .where(PluginImportOperation.id == first.id)
            .values(lease_expires_at=func.now())
        )
    with h.admission.reserve(1024):
        second = await service.acquire(PLUGIN, "file", 1024, 4096)
    await second.finish(result=ZERO)
    async with pg_sessions() as session:
        proof = await session.get(PluginPayload, first.id)
        assert (proof.complete, proof.body_size, proof.error_code) == (
            False,
            15,
            "archive_stream_incomplete",
        )
