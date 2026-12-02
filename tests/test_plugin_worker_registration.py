"""Verified setup and callback dispatch through real worker interpreters."""

import asyncio
import os
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock

import pytest

from app.cli.plugin_authoring import new_project
from app.core.plugin_wire import Kind, WorkerCode
from app.core.plugin_wire_values import WireError, encode_bytes
from app.services.operations import plugin_process
from app.services.operations.plugin_loader import PluginLoadError
from app.services.operations.plugin_process_watch import Channel, Response, WorkerUnavailable
from app.services.operations.plugin_registry import RegistrationBuilder, restore_descriptors
from app.services.operations.plugin_worker_loader import (
    ApprovedRelease,
    callback_proxy,
    metadata_bytes,
    read_metadata,
)
from plugin_testkit.healthos_plugin_testkit.pytest_plugin import worker_stub_sdk  # noqa: F401
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker

MODULE = "plugin_fixture__worker"
ROUTE = """
async def status(call):
    return {"state": "fixture"}
def setup(ctx):
    ctx.routes.add("GET", "/status", status)
"""
ALL_EXTENSIONS = (
    "routes",
    "frontend",
    "sources",
    "jobs",
    "imports",
    "webhooks",
    "exporters",
    "senders",
    "metrics",
    "umay_tools",
)
ALL_CALLBACKS = """
from app.core.plugin_sdk import ArchiveBounds, CandidateKey, SourceSelection

async def general(call, *args):
    return {"ok": True}
async def bounds(call, window):
    return ArchiveBounds(window.start.date(), window.stop.date())
async def normalizer(call, batch, page):
    return len(page)
async def webhook(call, body):
    return dict(status="complete", records=len(body), new=0, rows=0, skipped=0, invalid=0)
def policy(candidates):
    selected = tuple(CandidateKey(c.source, c.provider, c.identity) for c in candidates)
    return SourceSelection(selected)
def merge(candidates):
    return []
def setup(ctx):
    label = {"tr": "Deneme", "en": "Fixture"}
    ctx.routes.add("GET", "/status", general)
    ctx.sources.add("fixture-source", pull=general, label=label)
    ctx.normalizers.add("fixture-record", normalizer)
    ctx.readers.add("fixture-reader", source_code="fixture.worker", label=label,
                    daily=general, heart_rate=general, workouts=general, archive_bounds=bounds,
                    devices=general, availability=general, duplicate_policy=policy,
                    source_match=policy, merge_devices=merge)
    ctx.jobs.add("fixture-job", general, cron={"minute": "0"})
    ctx.events.subscribe("sync.completed", general)
    ctx.imports.add("fixture-import", general, media_types=["application/json"],
                    max_upload_bytes=256, max_uncompressed_bytes=512)
    ctx.webhooks.add("fixture_hook", webhook, secret="sample_token", max_body_bytes=256)
    ctx.exporters.add("fixture-export", general)
    ctx.senders.add("fixture-send", general, hosts=["fixture.invalid"])
    ctx.metrics.add("fixture-metric", general, unit="sample", method_version="fixture-v1")
    ctx.umay.add("fixture-tool", general, description=label, effect="write",
                 input_schema={"type": "object", "properties": {}, "additionalProperties": False})
"""
PUBLIC_RECEIVER = """
[[secrets]]
name = "sample_token"
title = {tr = "Test", en = "Test"}
min_length = 32
required_for_activation = false

[[public_receivers]]
handler = "fixture_hook"
path = "/webhooks/synthetic-worker"
method = "POST"
secret = "sample_token"
max_body_bytes = 256
requests_per_minute = 30
"""


def project(tmp_path, source=ROUTE, *, extensions=None, receiver=False):
    path = new_project("fixture.worker", tmp_path / "source")
    (path / MODULE / "__init__.py").write_text(source)
    manifest = path / "healthos-plugin.toml"
    text = manifest.read_text()
    if extensions:
        text = text.replace('["routes", "frontend"]', repr(list(extensions)).replace("'", '"'))
    if receiver:
        text = (
            text.replace("secrets = false", "secrets = true").replace(
                "outbound_hosts = []", 'outbound_hosts = ["fixture.invalid"]'
            )
            + PUBLIC_RECEIVER
        )
    manifest.write_text(
        text.replace('slots = ["overview.card"]', 'slots = ["overview.card", "plugin.page"]')
    )
    return path


@pytest.fixture(name="worker")
async def worker_fixture(tmp_path):
    fixture = PluginWorker(tmp_path / "worker")
    try:
        yield fixture
    finally:
        await fixture.close()


def builder(record, **policy):
    return RegistrationBuilder(
        record.manifest, settings={}, resources=Mock(), work=Mock(), **policy
    )


def deadline(seconds=20):
    return asyncio.get_running_loop().time() + seconds


@pytest.mark.usefixtures("worker_stub_sdk")
async def test_every_extension_round_trips_through_a_real_worker(tmp_path, worker):
    path = project(tmp_path, ALL_CALLBACKS, extensions=ALL_EXTENSIONS, receiver=True)
    await worker.load(path)
    registrations = worker.loaded.registrations
    assert registrations.frontend["slots"] == ("overview.card", "plugin.page")
    assert registrations.receivers[0]["path"] == "/webhooks/synthetic-worker"
    items = {item.interface: item for item in registrations.descriptors}
    assert items.keys() == {
        "routes",
        "sources",
        "normalizers",
        "readers",
        "jobs",
        "events",
        "imports",
        "webhooks",
        "exporters",
        "senders",
        "metrics",
        "umay",
    }
    assert items["readers"].binding.source_code == "fixture.worker"
    assert items["umay"].registration.effect == "write"
    assert items["routes"].registration.effect == "read"
    assert items["senders"].registration.hosts == ("fixture.invalid",)
    assert items["webhooks"].registration.webhook.secret == "sample_token"
    assert items["jobs"].options["cron"] == {"minute": "0"}
    assert items["imports"].options["media_types"] == ("application/json",)
    reader = items["readers"]
    slots = (
        "daily",
        "heart_rate",
        "workouts",
        "archive_bounds",
        "devices",
        "availability",
        "duplicate_policy",
        "source_match",
        "merge_devices",
    )
    assert {reader.options[slot].address.slot for slot in slots} == set(slots)
    with pytest.raises(RuntimeError, match="^worker policy requires an async dispatcher$"):
        reader.options["source_match"]([])
    window = dict(
        start="2099-01-01T00:00:00.000000Z",
        stop="2099-01-02T00:00:00.000000Z",
        timezone="UTC",
        metrics=[],
        sources=[],
    )
    bounds = await worker.call("readers", "fixture-reader", slot="archive_bounds", args=[window])
    assert bounds.payload == {"value": {"earliest": "2099-01-01", "latest": "2099-01-02"}}
    policy = await worker.call(
        "readers",
        "fixture-reader",
        slot="source_match",
        args=[
            [
                dict(
                    identity="synthetic-id",
                    source="sample",
                    provider="fixture",
                    values={},
                    start_time=None,
                    end_time=None,
                )
            ]
        ],
    )
    assert policy.payload == {
        "value": dict(
            selected=[dict(source="sample", provider="fixture", record_id="synthetic-id")],
            secondary=[],
            holders=[],
        )
    }
    webhook = await worker.call("webhooks", "fixture_hook", args=[encode_bytes(b"fixture")])
    assert webhook.payload["value"]["records"] == 7
    for name in ("exports", "imports"):
        if name == "exports":
            frame = await worker.call("exporters", "fixture-export")
        else:
            frame = await worker.call("imports", "fixture-import")
        assert frame.payload == {"code": "stream_unsupported"}


@pytest.mark.usefixtures("worker_stub_sdk")
async def test_worker_pid_imports_private_late_imports_and_sealed_setup(tmp_path, worker):
    source = f"""
import os
import sys

async def status(call):
    import {MODULE}.late as late
    forbidden = ("app.db", "app.models", "app.main", "app.plugin_context", "app.plugin_runtime",
                 "fastapi", "sqlalchemy", "apscheduler.schedulers", "app.services.synchronization",
                 "app.services.operations.plugin_catalog", "app.core.plugin_http")
    try:
        ctx.routes.add("GET", "/late", status)
    except ValueError as exc:
        closed = str(exc)
    return dict(pid=os.getpid(), uid=os.geteuid(), scope=__name__, value=late.VALUE, late=closed,
                imports=sorted(n for n in sys.modules
                               if any(n == p or n.startswith(p + ".") for p in forbidden)),
                top={MODULE!r} in sys.modules)

def setup(context):
    global ctx
    ctx = context
    ctx.routes.add("GET", "/status", status)
"""
    path = project(tmp_path, source)
    late = path / MODULE / "late.py"
    values = []
    for generation in range(2):
        late.write_text(f"VALUE = {generation}")
        await worker.load(path)
        loaded = worker.loaded
        [item] = loaded.registrations.descriptors
        reply = await worker.call("routes", item.registration.local_id)
        value = reply.payload["value"]
        assert value["pid"] == loaded.process.pid != os.getpid()
        assert value["uid"] == os.geteuid()
        assert value["value"] == generation
        assert value["late"] == "registration_closed"
        assert value["imports"] == []
        assert value["top"] is False
        values.append(value)
        await worker.stop()
        assert loaded.process.returncode == 0
        manifest = path / "healthos-plugin.toml"
        manifest.write_text(manifest.read_text().replace('version = "0.1.0"', 'version = "0.1.1"'))
    assert values[0]["scope"] != values[1]["scope"]


@pytest.mark.parametrize("phase", ["import", "setup", "start"])
@pytest.mark.parametrize("failure", ["exit", "hang"])
async def test_start_phases_contain_process_death_and_deadline(
    tmp_path, worker, monkeypatch, phase, failure
):
    entered = tmp_path / "phase-entered"
    os.mkfifo(entered)
    calls = {"import": "", "setup": "", "start": ""}
    calls[phase] = "fail()"
    action = "os._exit(19)" if failure == "exit" else "while True: pass"
    source = f"""
import os
from pathlib import Path
def fail():
    Path({str(entered)!r}).write_bytes(b"x")
    {action}
{calls["import"]}
async def status(call):
    return {{}}
class Hooks:
    async def start(self):
        {calls["start"] or "pass"}
    async def stop(self):
        pass
def setup(ctx):
    {calls["setup"] or "pass"}
    ctx.routes.add("GET", "/status", status)
    return Hooks()
"""
    record = worker.stage(project(tmp_path, source))
    launch = plugin_process._launch
    children = []

    async def observe(*args):
        child = await launch(*args)
        children.append(child)
        return child

    monkeypatch.setattr(plugin_process, "_launch", observe)
    loop = asyncio.get_running_loop()
    call_at = loop.call_at
    timeout_callback = None

    def schedule(when, callback, *args, context=None):
        nonlocal timeout_callback
        if args == (WorkerCode.TIMEOUT,) and isinstance(
            getattr(callback, "__self__", None), Channel
        ):
            timeout_callback = callback
        return call_at(when, callback, *args, context=context)

    if failure == "hang":
        monkeypatch.setattr(loop, "call_at", schedule)
    phase_entered = asyncio.Event()
    fd = os.open(entered, os.O_RDONLY | os.O_NONBLOCK)
    keeper = os.open(entered, os.O_WRONLY | os.O_NONBLOCK)

    def notify():
        assert os.read(fd, 1) == b"x"
        loop.remove_reader(fd)
        phase_entered.set()

    loop.add_reader(fd, notify)
    loader = worker.loader()
    boot = asyncio.create_task(
        loader.start(
            record,
            builder(record),
            worker.registry,
            approved=ApprovedRelease.from_record(record),
            deadline=deadline(20),
        )
    )
    try:
        await asyncio.wait_for(phase_entered.wait(), 15)
        core = asyncio.Event()
        loop.call_soon(core.set)
        await asyncio.wait_for(core.wait(), 2)
        if failure == "hang":
            assert timeout_callback is not None
            # Run the host channel's actual deadline callback once the child enters the phase.
            # test_plugin_process_lifetime.py separately exercises the hard deadline on the clock.
            call_at(loop.time(), timeout_callback, WorkerCode.TIMEOUT)
        with pytest.raises(WorkerUnavailable) as caught:
            await boot
    finally:
        loop.remove_reader(fd)
        os.close(keeper)
        os.close(fd)
        if not boot.done():
            boot.cancel()
            await asyncio.gather(boot, return_exceptions=True)
    assert caught.value.code == (WorkerCode.CRASHED if failure == "exit" else WorkerCode.TIMEOUT)
    assert phase_entered.is_set()
    assert children[0].returncode is not None
    assert not worker.registry.snapshot()


def route_description(**extra):
    from app.services.operations.plugin_registry import route_id

    return [
        {
            "interface": "routes",
            "local_id": route_id("GET", "/status"),
            "opts": dict(
                method="GET",
                path="/status",
                query_fields=None,
                input_schema=None,
                max_body_bytes=1024,
                **extra,
            ),
            "callbacks": {"callback": 1},
        }
    ]


@pytest.mark.parametrize(
    "extra", [{"effect": "write"}, {"authorized": True}, {"source_code": "FORGED"}]
)
async def test_host_rejects_forged_descriptor_options(tmp_path, worker, extra):
    record = worker.stage(project(tmp_path))
    with pytest.raises(ValueError, match="^invalid_registration_descriptor$"):
        restore_descriptors(builder(record), route_description(**extra), callback_proxy)


async def test_host_rejects_changed_public_secret_tuple(tmp_path, worker):
    record = worker.stage(
        project(tmp_path, ALL_CALLBACKS, extensions=ALL_EXTENSIONS, receiver=True)
    )
    receiver = record.manifest["public_receivers"][0]
    wrong = deepcopy(dict(receiver))
    wrong["secret"] = "other_token"
    with pytest.raises(ValueError, match="^invalid_registration_descriptor$"):
        restore_descriptors(
            builder(record), route_description(public_receiver=wrong), callback_proxy
        )
    loader = worker.loader()
    with pytest.raises(PluginLoadError, match="^setup_failed$"):
        await loader.start(
            record,
            builder(record, receiver_owners={receiver["path"]: "other.fixture"}),
            worker.registry,
            approved=ApprovedRelease.from_record(record),
        )
    assert not worker.registry.snapshot()


async def test_worker_rejects_webhook_options_that_change_public_deliveries(tmp_path, worker):
    source = ALL_CALLBACKS.replace(
        'secret="sample_token", max_body_bytes=256', 'secret="sample_token", max_body_bytes=255'
    )
    with pytest.raises(PluginLoadError, match="^setup_failed$"):
        await worker.load(project(tmp_path, source, extensions=ALL_EXTENSIONS, receiver=True))
    assert not worker.registry.snapshot()


async def test_worker_requires_sync_reader_policies(tmp_path, worker):
    source = ALL_CALLBACKS.replace("source_match=policy", "source_match=general")
    with pytest.raises(PluginLoadError, match="^setup_failed$"):
        await worker.load(project(tmp_path, source, extensions=ALL_EXTENSIONS, receiver=True))
    assert not worker.registry.snapshot()


def test_metadata_preserves_number_types_and_rejects_duplicate_keys():
    metadata = read_metadata(metadata_bytes({"integer": 7, "decimal": 7.0}))
    assert type(metadata["integer"]) is int
    assert type(metadata["decimal"]) is float
    with pytest.raises(WireError, match="^worker_protocol$"):
        read_metadata(b'{"fixture":1,"fixture":2}')


async def test_registration_crosses_frame_limit_as_one_candidate(tmp_path, worker):
    source = """
async def status(call):
    pass
def setup(ctx):
    schema = {"type": "object", "properties": {
        "choice": {"type": "string", "description": "s" * 4096,
                   "x-labels": {"tr": "Deneme", "en": "Fixture"}},
    }, "additionalProperties": False, "required": []}
    for index in range(50):
        ctx.routes.add("GET", f"/r{index}", status, input_schema=schema)
"""
    await worker.load(project(tmp_path, source))
    descriptors = worker.loaded.registrations.descriptors
    assert len(descriptors) == 50
    assert (
        len(descriptors[-1].options["input_schema"]["properties"]["choice"]["description"]) == 4096
    )


async def test_registration_byte_ceiling_rejects_entire_candidate(tmp_path, worker):
    source = """
async def status(call):
    pass
def setup(ctx):
    field = {"type": "string", "description": "s" * 4500,
             "x-labels": {"tr": "Deneme", "en": "Fixture"}}
    schema = {"type": "object", "properties": {"a": field, "b": field},
              "additionalProperties": False, "required": []}
    for index in range(512):
        ctx.routes.add("GET", f"/r{index}", status, input_schema=schema)
"""
    with pytest.raises(PluginLoadError, match="^registration_limit$"):
        await worker.load(project(tmp_path, source))
    assert not worker.registry.snapshot()


@pytest.mark.parametrize("count", [512, 513])
async def test_worker_registration_count_ceiling(tmp_path, worker, count):
    source = f"""
async def status(call):
    return None
def setup(ctx):
    for index in range({count}):
        ctx.routes.add("GET", f"/r{{index}}", status)
"""
    path = project(tmp_path, source)
    if count == 512:
        await worker.load(path)
        assert len(worker.loaded.registrations.descriptors) == 512
    else:
        with pytest.raises(PluginLoadError, match="^setup_failed$"):
            await worker.load(path)


async def test_approval_must_match_recorded_generation(tmp_path, worker):
    record = worker.stage(project(tmp_path))
    approved = replace(ApprovedRelease.from_record(record), generation=record.generation + 1)
    loader = worker.loader()
    with pytest.raises(PluginLoadError, match="^candidate_invalidated$"):
        await loader.start(record, builder(record), worker.registry, approved=approved)


async def test_dispatch_uses_injected_factory_and_sealed_addresses(tmp_path, worker, monkeypatch):
    bootstrap = """
import sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from app.plugin_worker import WorkerRuntime
from app.services.operations.plugin_process import WorkerIdentity, worker_main
from app.services.operations.plugin_process_limits import bind_worker_parent
bind_worker_parent(int(sys.argv[3]))
identity = WorkerIdentity.from_arguments(sys.argv[4:])
def factory(scope, context):
    return SimpleNamespace(gift=context["opaque"]["gift"], scope=scope.frame.kind.value,
                           deadline=scope.deadline, request_scope=scope, handler=runtime)
runtime = WorkerRuntime(identity, factory)
worker_main(int(sys.argv[2]), identity, runtime)
"""
    monkeypatch.setattr(plugin_process, "_BOOTSTRAP", bootstrap)
    source = """
from contextvars import ContextVar
from app.core.plugin_wire import Kind

gift = ContextVar("fixture_gift")

async def show(call):
    return {"gift": call.gift, "scope": call.scope, "has_deadline": call.deadline > 0}
async def fail(call):
    raise RuntimeError("SYNTHETIC_EXCEPTION_TEXT")
async def outer(call):
    response = await call.request_scope.request(
        Kind.SDK, {"op": "metrics.refresh", "args": {}},
        deadline=call.deadline, handler=call.handler,
    )
    return response.payload["value"]
async def nested(call):
    gift.set(call.gift)
    return await work.run(lambda: {"nested": gift.get()})
def setup(ctx):
    global work
    work = ctx.work
    ctx.routes.add("GET", "/show", show)
    ctx.routes.add("GET", "/fail", fail)
    ctx.routes.add("GET", "/outer", outer)
    ctx.routes.add("GET", "/nested", nested)
"""
    await worker.load(project(tmp_path, source))
    loaded = worker.loaded
    good, bad, parent, nested = loaded.registrations.descriptors
    context = {"opaque": {"gift": "fixture"}}
    reply = await worker.call("routes", good.registration.local_id, context=context)
    assert reply.payload == {"value": {"gift": "fixture", "scope": "CALL", "has_deadline": True}}
    reply = await worker.call("routes", bad.registration.local_id, context=context)
    assert reply.kind == Kind.ERR
    assert reply.payload == {"code": "route_failed"}
    address = good.registration.callback.address
    for spoofed in (
        replace(address, slot="__call__"),
        replace(address, interface="umay"),
        replace(address, id=100),
    ):
        reply = await loaded.call(spoofed, [], context, deadline=deadline())
        assert reply.payload == {"code": "callback_failed"}

    async def respond(scope):
        assert scope.frame.payload["op"] == "metrics.refresh"
        address = nested.registration.callback.address
        frame = await scope.request(
            Kind.CALL,
            dict(
                interface=address.interface,
                callback=address.id,
                slot=address.slot,
                args=[],
                context=context,
                remaining_ms=1,
            ),
            deadline=scope.deadline,
        )
        return Response(frame.kind, frame.payload)

    reply = await loaded.call(
        parent.registration.callback.address, [], context, deadline=deadline(), handler=respond
    )
    assert reply.payload == {"value": {"nested": "fixture"}}
