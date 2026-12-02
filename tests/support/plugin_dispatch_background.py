"""Synthetic plugin and host bindings shared by background dispatch tests."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select

from app.core.plugin_types import ReadWindow, SyncEvent
from app.models.plugin_archive import PluginRecord
from app.models.plugins import InstalledPlugin, PluginEventDelivery, PluginJobRun
from app.services.synchronization.plugin_events import SUBSCRIBER
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker
from support.metric_runtime import make_host
from support.plugin_dispatch_ingress import ready_pipe
from support.plugin_dispatch_project import project
from support.plugin_lifecycle_worker import with_test_dispatch

OWNER = "fixture.background"
PEER = "fixture.peer-job"
JOB = "calculate"
METRIC = "summary"
TOOL = "examine"
SINCE = date(2084, 7, 6)
START = datetime.combine(SINCE, datetime.min.time(), UTC)
WINDOW = ReadWindow(START, START + timedelta(days=1))
EXTENSIONS = ("frontend", "sources", "jobs", "metrics", "umay_tools")
SOURCE = """
import asyncio
from pathlib import Path

from app.core.plugin_sdk import CivilWindow, HealthReadError, MetricResult

async def pause(call):
    mode = call.settings["mode"]
    if mode == "bad":
        raise ValueError("invented private diagnostics")
    if mode in {"hold", "durable"}:
        Path(PHASE).write_bytes(b"x")
        await asyncio.Event().wait()

async def noop(call):
    return None

async def block(call):
    await call.jobs.enqueue("marker", dedupe_key="capacity-fixture")
    await asyncio.Event().wait()

async def job(call):
    if call.settings["mode"] == "two-writes":
        await call.jobs.enqueue("marker", dedupe_key="first-commit-fixture")
        await call.jobs.enqueue("marker", dedupe_key="second-commit-fixture")
        return
    if call.settings["mode"] == "wrong-transaction":
        async with call.db.transaction():
            await call.jobs.enqueue("marker", dedupe_key="must-not-write")
        return
    if call.settings["mode"] == "refresh":
        await call.metrics.refresh("summary")
        return
    if call.settings["mode"] in {"ok", "durable"}:
        await call.jobs.enqueue("marker", dedupe_key="job-effect")
    await pause(call)

async def event(call, notice):
    if call.settings["mode"] in {"ok", "durable"}:
        await call.jobs.enqueue(
            "marker", dedupe_key=f"{notice.id}:{notice.source}:{notice.counts['records']}"
        )
    await pause(call)

async def metric(call, window):
    await pause(call)
    mode = call.settings["mode"]
    if mode == "nested":
        await call.metrics.refresh("inner")
    if mode == "restricted":
        try:
            await call.health.daily("resting_bpm", window=CIVIL)
        except HealthReadError as exc:
            assert exc.code == "read_context_unavailable"
        else:
            raise ValueError("unexpected health access")
    if mode == "prepared":
        page = await call.health.daily("resting_bpm", window=CIVIL)
        return call.metrics.result(
            value=None, inputs=(page.ref,), parameters={}, missing_reason="unavailable"
        )
    if mode == "dict":
        return dict(value=71, unit="tokens", method_version="test-a", evidence=("invented",))
    return MetricResult(71, "tokens", "test-a", ("invented",))

CIVIL = CivilWindow("2002-08-04", "2002-08-05", "UTC")

async def inner(call, window):
    try:
        await call.health.daily("resting_bpm", window=CIVIL)
    except HealthReadError as exc:
        assert exc.code == "read_context_unavailable"
    else:
        raise ValueError("unexpected health access")
    return MetricResult(59, "tokens", "test-a", ("fixture",))

async def tool(call, args):
    await pause(call)
    return {"answer": args["position"] * 2}

async def write_tool(call, args):
    await call.jobs.enqueue("marker", dedupe_key=f"tool-{args['position']}")
    return await tool(call, args)

async def normalize(call, batch, records):
    await batch.append_records([
        {"kind": "projection", "key": row["key"], "body": {"derived": row["body"]["n"]}}
        for row in records
    ])
    if records[-1]["key"] == "second":
        if call.settings["mode"] == "bad-count":
            return False
        await pause(call)
    return len(records)

def setup(ctx):
    title = {"tr": "Deneme", "en": "Fixture"}
    ctx.sources.add("input", pull=noop, label=title)
    ctx.normalizers.add("quantity", normalize)
    ctx.jobs.add("calculate", job, interval_seconds=120, timeout_seconds=30)
    ctx.jobs.add("marker", noop, interval_seconds=120)
    ctx.jobs.add("block", block, interval_seconds=120)
    ctx.events.subscribe("sync.completed", event)
    ctx.metrics.add("summary", metric, unit="tokens", method_version="test-a")
    ctx.metrics.add("inner", inner, unit="tokens", method_version="test-a")
    schema = {
        "type": "object",
        "properties": {"position": {"type": "integer", "x-labels": title}},
        "required": ["position"],
        "additionalProperties": False,
    }
    ctx.umay.add("examine", tool, description=title, effect="read", input_schema=schema)
    ctx.umay.add("authorize", write_tool, description=title, effect="write", input_schema=schema)
"""
PEER_SOURCE = """
async def run(call):
    return None
def setup(ctx):
    ctx.jobs.add("ping", run, interval_seconds=120)
"""
CIVIL_WINDOW = ReadWindow(datetime(2002, 8, 4, tzinfo=UTC), datetime(2002, 8, 5, tzinfo=UTC))


@asynccontextmanager
async def background(sessions, path, *, remote=True, mode="ok", seconds=20, capacity=64):
    host = make_host(sessions, path)
    host.runtime.ready = None
    host.runtime.budgets = replace(
        host.runtime.budgets, callback_seconds=seconds, job_seconds=seconds
    )
    host.runtime.capacity = capacity
    phase = path / "entry-pipe"
    worker = PluginWorker(path / "worker-runtime")
    code = f"PHASE = {str(phase)!r}\n" + SOURCE
    try:
        source = project(path, code, extensions=EXTENSIONS, plugin_id=OWNER)
        if remote:
            await worker.load(source)
            record = worker.loaded.record
        else:
            record = worker.stage(source)
        record = replace(record, receiver_owner="b" * 64)
        pending = host.contexts.builder(record, {"mode": mode})
        if remote:
            published = worker.loaded.registrations
        else:
            namespace = {}
            exec(code, namespace)
            namespace["setup"](pending.context)
            published = with_test_dispatch(pending.seal())
        host.registry.publish(published)
        async with sessions.begin() as session:
            session.add(
                InstalledPlugin(
                    id=OWNER,
                    registry_identity="fixture",
                    state="active",
                    enabled=True,
                    current_version=published.version,
                )
            )
        yield host, worker, phase
    finally:
        await worker.close()


@asynccontextmanager
async def peer_job(host, path):
    path.mkdir()
    peer = PluginWorker(path / "runtime")
    try:
        await peer.load(project(path, PEER_SOURCE, extensions=("frontend", "jobs"), plugin_id=PEER))
        host.contexts.builder(peer.loaded.record, {})
        published = peer.loaded.registrations
        host.registry.publish(published)
        async with host.sessions.begin() as session:
            session.add(
                InstalledPlugin(
                    id=PEER,
                    registry_identity="fixture",
                    state="active",
                    enabled=True,
                    current_version=published.version,
                )
            )
        yield published
    finally:
        await peer.close()


@contextmanager
def entered_at(phase):
    with ready_pipe(phase) as ready:
        yield lambda: asyncio.wait_for(ready.wait(), 8)


def record(key, value):
    return {"key": key, "kind": "quantity", "start_time": START.isoformat(), "body": {"n": value}}


async def seed_replay(host, monkeypatch):
    archive = host.contexts.archive(OWNER)
    await archive.append_records([record("first", 701), record("second", 907)])
    cls = type(archive)
    replay = cls.replay

    def one_at_a_time(self, *args, page_size, **options):
        assert page_size == 5000
        return replay(self, *args, page_size=1, **options)

    monkeypatch.setattr(cls, "replay", one_at_a_time)


async def recorded(sessions):
    async with sessions() as session:
        return (
            await session.execute(
                select(PluginRecord.source_key, PluginRecord.body)
                .where(PluginRecord.kind == "projection")
                .order_by(PluginRecord.source_key)
            )
        ).all()


async def seed_event(host):
    await host.contexts.events.subscribe(OWNER)
    event = SyncEvent(str(uuid4()), "synthetic", WINDOW, {"records": 413})
    async with host.sessions.begin() as session:
        assert await host.contexts.events.record(session, event) == "accepted"
    return event


async def delivery(host, event):
    async with host.sessions() as session:
        return await session.get(PluginEventDelivery, (event.id, OWNER, SUBSCRIBER))


async def job_row(host, operation):
    async with host.sessions() as session:
        return await session.get(PluginJobRun, str(operation))


async def marker_keys(host):
    async with host.sessions() as session:
        return set(
            await session.scalars(select(PluginJobRun.dedupe_sha256).filter_by(local_id="marker"))
        )


def digest(value):
    return sha256(value.encode()).hexdigest()
