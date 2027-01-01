"""Exercise actual ingress owners with the next package's callback seam."""

import asyncio
import os
import signal
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text
from test_plugin_archive import seed_plugins

from app.models.plugin_archive import PluginPayload, PluginRecord, PluginWebhookDelivery
from app.plugin_dispatch_adapters import WorkerDispatcher
from app.services.providers.plugin_ingress import IngressError, IngressHost
from app.services.providers.plugin_webhooks import PluginWebhooks, ReceiverPolicy
from app.services.synchronization.plugin_runtime import PluginRuntime
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker
from support.plugin_dispatch_project import lookup, project

OWNER = "fixture.worker"
OTHER = "fixture.unrelated"
MEDIA = b"application/octet-stream"
FIXTURE_TOKEN = "synthetic-webhook-key-only-for-test"
BODY = b"fictional-data" * 16_001
ENVELOPE = [(b"content-type", MEDIA), (b"x-healthos-webhook-token", FIXTURE_TOKEN.encode())]
CALLBACK = """
import asyncio
from pathlib import Path

async def receive(call, body):
    assert call.body is body
    receipt = await call.archive.append_payload(body, media_type="application/octet-stream")
    async with call.archive.batch() as batch:
        await batch.append_records([{"kind": "sample", "key": "invented",
                                     "payload_id": receipt.id, "body": {"test": 29}}])
    if call.settings["pause"]:
        Path(PHASE).write_bytes(b"x")
        await asyncio.Event().wait()
    return dict(status="complete", records=1, new=1, rows=0, skipped=0, invalid=0)

def setup(ctx):
    ctx.webhooks.add("fixture-hook", receive, secret="sample_token", max_body_bytes=393216)
"""
PEER = """
async def status(call):
    return {"status": "alive"}
def setup(ctx):
    ctx.routes.add("GET", "/status", status)
"""


def deadline():
    return asyncio.get_running_loop().time() + 20


@contextmanager
def ready_pipe(path):
    os.mkfifo(path)
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()

    def readable():
        if os.read(fd, 1):
            ready.set()
            loop.remove_reader(fd)

    loop.add_reader(fd, readable)
    try:
        yield ready
    finally:
        loop.remove_reader(fd)
        os.close(fd)


def dispatcher(worker):
    return WorkerDispatcher(worker.loaded, worker.loaded.record.generation)


def ingress_host(worker, sessions, admission, *, settings):
    runtime = PluginRuntime(worker.registry.snapshot)

    def make_call(entry):
        return SimpleNamespace(
            **vars(entry),
            settings=settings,
            work=runtime.work(entry.plugin_id),
        )

    return IngressHost(sessions, admission, worker.registry, runtime, make_call)


async def _body():
    yield BODY


def _receiver(ingress):
    async def secret(*args):
        return FIXTURE_TOKEN

    async def policy(*args):
        return ReceiverPolicy()

    service = PluginWebhooks(ingress, secret=secret, policy=policy)

    async def receive():
        return await service.receive(OWNER, "fixture-hook", ENVELOPE, _body())

    return service, receive


async def _stored(sessions):
    async with sessions() as session:
        rows = (
            await session.execute(
                select(PluginWebhookDelivery.status, PluginWebhookDelivery.payload_id)
            )
        ).all()
        payloads = await session.scalar(select(func.count()).select_from(PluginPayload))
        records = await session.scalar(select(func.count()).select_from(PluginRecord))
        return rows, payloads, records


async def _assert_delivered(sessions, payload_id):
    [after], payloads, records = await _stored(sessions)
    assert (after.status, after.payload_id, payloads, records) == (
        "succeeded",
        payload_id,
        1,
        1,
    )


async def exercise_delivery(sessions, capacity, tmp_path, worker):
    await seed_plugins(sessions, OWNER, OTHER)
    phase = tmp_path / "webhook-writing"
    peer_path = tmp_path / "peer-project"
    peer_path.mkdir()
    peer = PluginWorker(tmp_path / "peer-runtime")
    try:
        await peer.load(project(peer_path, PEER, plugin_id=OTHER))
        await _deliver(sessions, capacity, tmp_path, worker, peer, phase)
    finally:
        await peer.close()


async def _deliver(sessions, capacity, tmp_path, worker, peer, phase):
    source = "PHASE = " + repr(str(phase)) + "\n" + CALLBACK
    path = project(tmp_path, source, extensions=("frontend", "webhooks"), receiver=True)
    await worker.load(path)
    worker.registry.publish(worker.loaded.registrations)
    settings = {"pause": True}
    ingress = ingress_host(worker, sessions, capacity(), settings=settings)

    service, receive = _receiver(ingress)

    async def unexpected_body():
        pytest.fail("unauthenticated request pulled input")
        yield b""

    with pytest.raises(IngressError, match="^invalid_credentials$"):
        await service.receive(OWNER, "fixture-hook", [], unexpected_body())

    with ready_pipe(phase) as entered:
        task = asyncio.create_task(receive())
        try:
            await asyncio.wait_for(entered.wait(), 10)
            _, count, records = await _stored(sessions)
            assert (count, records) == (1, 0)
            peer_route = lookup(peer.loaded.registrations, "routes")
            async with dispatcher(peer).route(
                peer_route, SimpleNamespace(plugin_id=OTHER), deadline=deadline()
            ) as status:
                assert status == {"status": "alive"}
            async with sessions() as reader:
                assert await reader.scalar(text("SELECT 11")) == 11
            os.kill(worker.loaded.process.pid, signal.SIGKILL)
            with pytest.raises(IngressError, match="^delivery_incomplete$") as failure:
                await asyncio.wait_for(task, 10)
            assert failure.value.status_code == 503
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    [row], payloads, records = await _stored(sessions)
    assert (row.status, payloads, records) == ("pending", 1, 0)
    async with dispatcher(peer).route(
        lookup(peer.loaded.registrations, "routes"),
        SimpleNamespace(plugin_id=OTHER),
        deadline=deadline(),
    ) as status:
        assert status == {"status": "alive"}
    settings["pause"] = False
    await worker.load(path)
    worker.registry.publish(worker.loaded.registrations)
    received = await receive()
    assert received["records"] == 1
    await _assert_delivered(sessions, row.payload_id)
