"""Synthetic releases and API setup for real HTTP dispatch consumer tests."""

import asyncio
import socket
from ipaddress import IPv4Address
from types import SimpleNamespace

from sqlalchemy import select
from test_plugin_dispatch import application, context
from test_plugin_http import Transport

from app.api.health import router as health
from app.api.plugin_dispatch import PluginExtensions
from app.core.plugin_http import Address
from app.models.plugins import (
    InstalledPlugin,
    PluginSettings,
    PluginVersion,
)
from app.services.operations.plugin_export import PluginExport
from app.services.operations.plugin_sending import ApprovedService, PluginSending, SenderNetwork
from app.services.providers.plugin_imports import PluginImports
from app.services.providers.plugin_ingress import IngressHost
from app.services.providers.plugin_webhooks import PluginWebhooks, ReceiverPolicy, SourceReplay
from app.services.synchronization.plugin_runtime import PluginRuntime
from support.plugin_dispatch_ingress import MEDIA, OWNER
from support.plugin_dispatch_project import project

ROOT = "/api/plugins/" + OWNER
DESTINATION = "https://fixture.invalid/test-send"
OTHER = "fixture.neighbor"
TOKEN = "invented-proof-only-for-local-delivery"
BODY = b"paper triangles"
SELECTION = {
    "start_date": "2093-07-13",
    "end_date": "2093-07-14",
    "timezone": "UTC",
    "metrics": ["triangles"],
    "sources": ["paper"],
}
ALL = ("routes", "frontend", "webhooks", "imports", "exporters", "senders", "jobs")
SOURCE = """
import asyncio
from pathlib import Path

from app.core.plugin_sdk import Download

ENDPOINT = "https://fixture.invalid/test-send"
attachment_closes = 0

async def closed(call):
    return {"closed": attachment_closes}

async def blocked(call):
    await call.secrets.read("sample_token")
    return {"state": "released"}

async def gate(call):
    if call.settings["mode"] == "hold":
        await blocked(call)
    if call.settings["mode"] == "timeout":
        await call.secrets.read("begin_timeout")
        # Do not acknowledge cancellation. The host must enforce its absolute deadline.
        while True:
            pass

async def route(call):
    await gate(call)
    if call.settings["mode"] == "invalid":
        return object()
    if call.settings["mode"] == "raise":
        raise ValueError("fictional error text")
    return {"route": call.path["item"], "query": call.query["key"], "data": call.json}

class Attachment:
    def __init__(self, call):
        self.call = call
        self.sent = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.call.settings["mode"] == "stream-hold":
            await self.call.secrets.read("read")
        if self.sent:
            raise StopAsyncIteration
        self.sent = True
        return b"folded paper"

    async def aclose(self):
        global attachment_closes
        attachment_closes += 1
        await self.call.secrets.read("closed")

async def download(call):
    return Download(Attachment(call), "text/plain", "folds.txt")

def selected(value):
    assert value["sources"] == ("paper",)
    assert value["metrics"] == ("triangles",)
    return value["sources"][0] + " " + value["metrics"][0]

async def export(call, value):
    await gate(call)
    return Download(selected(value).encode(), "text/plain", "selection.txt")

async def send(call, value):
    await gate(call)
    await call.http.post(ENDPOINT, json={"demo": selected(value)})
    if call.settings["mode"] == "after-send":
        await blocked(call)

def result(count):
    return dict(status="complete", records=count, new=0, rows=0, skipped=0, invalid=0)

async def webhook(call, body):
    assert call.body is body
    receipt = await call.archive.append_payload(body, media_type="application/octet-stream")
    await call.archive.append_records(
        [{"kind": "paper", "key": "triangle", "payload_id": receipt.id, "body": {"fold": 3}}]
    )
    if phase := call.settings.get("webhook_phase"):
        Path(phase).write_bytes(b"x")
        if call.settings["mode"] == "timeout":
            while True:
                pass
        await asyncio.Event().wait()
    await gate(call)
    if call.settings["mode"] == "invalid":
        return {}
    return result(len(body))

async def imported(call, chunks, operation):
    assert call.operation is operation
    await gate(call)
    data = b"".join([chunk async for chunk in chunks])
    if call.settings["mode"] == "after-import":
        await call.archive.append_records([{"kind": "paper", "key": "strip", "body": {"fold": 6}}])
        await blocked(call)
    return result(len(data))

async def job(call):
    return None

def setup(ctx):
    labels = {"tr": "Anahtar", "en": "Key"}
    schema = {"key": {"type": "string", "x-labels": labels}}
    ctx.routes.add("POST", "/inspect/{item}", route, query_fields=schema)
    ctx.routes.add("GET", "/hold", blocked)
    ctx.routes.add("GET", "/closed", closed)
    ctx.routes.add("GET", "/attachment", download)
    ctx.routes.add("HEAD", "/attachment", download)
    ctx.webhooks.add("receive", webhook, secret="sample_token", max_body_bytes=512)
    ctx.imports.add("upload", imported, media_types=["application/octet-stream"],
                    max_upload_bytes=48, max_uncompressed_bytes=96)
    ctx.exporters.add("data-file", export)
    ctx.senders.add("ship", send, hosts=["fixture.invalid"])
    ctx.jobs.add("weekly", job, interval_seconds=60)
"""
PEER = """
async def live(call):
    return {"neighbor": True}

def setup(ctx):
    ctx.routes.add("GET", "/live", live)
"""


class Signals:
    def __init__(self):
        self.calls = asyncio.Queue()
        self.release = asyncio.Event()

    async def read(self, name):
        self.calls.put_nowait(name)
        if name in {"sample_token", "read"}:
            await self.release.wait()
        return "invented-signal"

    async def wait(self, expected):
        assert await asyncio.wait_for(self.calls.get(), 8) == expected


async def seed_consumer(sessions):
    async with sessions.begin() as session:
        session.add(
            InstalledPlugin(
                id=OWNER,
                registry_identity="synthetic",
                current_version="0.1.0",
                enabled=True,
                state="active",
            )
        )
        await session.flush()
        session.add_all(
            [
                PluginVersion(
                    plugin_id=OWNER,
                    version="0.1.0",
                    repository="fixture/release",
                    tag="v0.1.0",
                    commit="2" * 40,
                    archive_sha256="c" * 64,
                    manifest_sha256="d" * 64,
                    manifest={"id": OWNER, "version": "0.1.0"},
                    migrations=[],
                    publisher={},
                    directory_generation=1,
                    checker_version="1.0",
                ),
                PluginSettings(
                    plugin_id=OWNER,
                    schema_version=1,
                    generation=1,
                    values={"send_destination": DESTINATION},
                ),
            ]
        )


async def setup_consumers(sessions, admission, worker, tmp_path):
    await seed_consumer(sessions)
    source = project(tmp_path, SOURCE, extensions=ALL, receiver=True)
    await worker.load(source)
    worker.registry.publish(worker.loaded.registrations)
    settings, signals = {"mode": "normal"}, Signals()
    runtime = PluginRuntime(worker.registry.snapshot)
    transport = Transport()

    def call(plugin_id):
        base = context(plugin_id)
        base.settings, base.secrets = settings, signals
        base.work = runtime.work(plugin_id)
        return base

    def ingress(entry):
        return SimpleNamespace(
            **vars(entry), settings=settings, secrets=signals, work=runtime.work(OWNER)
        )

    def transfer(plugin_id, http):
        base = call(plugin_id)
        base.http = http
        return base

    async def secret(*args):
        return TOKEN

    async def policy(*args):
        return ReceiverPolicy(replay=SourceReplay(delivery_header=b"x-test-delivery"))

    def resolve(_host):
        return (Address(socket.AF_INET, str(IPv4Address(0x7F000001))),)

    host = IngressHost(sessions, admission(), worker.registry, runtime, ingress)
    sending = PluginSending(
        sessions,
        runtime,
        transfer,
        {(OWNER, "ship"): ApprovedService(DESTINATION, "fixture approval", local=True)},
        network=SenderNetwork(transport, resolve),
    )
    await sending.enable(
        OWNER, "ship", endpoint=DESTINATION, local=True, triggers=("manual", "job:weekly")
    )
    app = application(
        PluginExtensions(
            runtime=runtime,
            context=call,
            webhooks=PluginWebhooks(host, secret=secret, policy=policy),
            imports=PluginImports(host),
            exports=PluginExport(runtime, transfer),
            sending=sending,
        )
    )
    app.include_router(health)
    return SimpleNamespace(
        app=app,
        runtime=runtime,
        settings=settings,
        signals=signals,
        transport=transport,
        source=source,
        sessions=sessions,
    )


async def request(api, surface, *, key="test-delivery", body=BODY):
    if surface == "route":
        return await api.post(ROOT + "/inspect/paper?key=fold", json={"demo": 7})
    if surface == "import":
        return await api.post(
            ROOT + "/imports/upload", content=body, headers={"content-type": MEDIA.decode()}
        )
    if surface == "webhook":
        return await api.post(
            ROOT + "/webhooks/receive",
            content=body,
            headers={
                "x-healthos-webhook-token": TOKEN,
                "content-type": MEDIA.decode(),
                "x-test-delivery": key,
            },
        )
    if surface == "export":
        return await api.post(ROOT + "/exports/data-file", json=SELECTION)
    return await api.post(ROOT + "/send/ship", json=SELECTION, headers={"idempotency-key": key})


async def rows(sessions, model):
    async with sessions() as session:
        return (await session.scalars(select(model))).all()


def verify_success(result, surface, *, body=BODY):
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    if surface == "route":
        assert result.json() == {"route": "paper", "query": "fold", "data": {"demo": 7}}
    elif surface in {"import", "webhook"}:
        assert result.json() == dict(
            status="complete", records=len(body), new=0, rows=0, skipped=0, invalid=0
        )
    elif surface == "export":
        assert result.content == b"paper triangles"
        assert result.headers["content-disposition"] == 'attachment; filename="selection.txt"'
    else:
        assert result.json()["status"] == "delivered" and result.json()["attempts"] == 1
