"""A download owner lends root admission and producer credits to its nested metric."""

from types import SimpleNamespace

from support.plugin_dispatch_project import lookup, project
from test_plugin_dispatch_process import WINDOW, context, dispatcher
from test_plugin_worker_registration import deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core import plugin_sdk as sdk
from app.core.plugin_byte_stream import OPEN_STREAM_LIMIT, RootTransfers
from app.core.plugin_wire import MAX_FRAME
from app.plugin_dispatch_streams import collect_download
from app.plugin_sdk_broker import SdkBroker
from app.services.synchronization.plugin_runtime import PluginRuntime

SOURCE = """
from os import getpid

from app.core.plugin_sdk import Download, MetricResult

async def route(call):
    await call.metrics.refresh("sample")

    async def body():
        yield f"sample:{getpid()}".encode()

    return Download(body(), "text/plain", "sample.txt")

async def metric(call, window):
    await call.jobs.enqueue("fixture-job", dedupe_key="fixture")
    return MetricResult(len(call.settings["marker"]), "units", "fixture-v1", ("fixture",))

async def job(call):
    return None

def setup(ctx):
    ctx.routes.add("GET", "/sample", route)
    ctx.metrics.add("sample", metric, unit="units", method_version="fixture-v1")
    ctx.jobs.add("fixture-job", job, interval_seconds=120)
"""


async def test_route_download_and_nested_refresh_share_one_root(tmp_path, worker, monkeypatch):
    await worker.load(
        project(tmp_path, SOURCE, extensions=("frontend", "routes", "metrics", "jobs"))
    )
    registrations = worker.loaded.registrations
    owner = registrations.plugin_id
    runtime = PluginRuntime(lambda: {owner: registrations}, capacity=1)
    dispatch = dispatcher(worker)
    root_brokers = {}
    opened = []
    enqueued = []
    invoke = SdkBroker.invoke
    open_transfer = RootTransfers.open

    async def track_broker(self, request, payload, **options):
        root_brokers[payload["interface"]] = self
        return await invoke(self, request, payload, **options)

    def track_transfer(self, data, **options):
        result = open_transfer(self, data, **options)
        opened.append(self.budget.open_count)
        return result

    monkeypatch.setattr(SdkBroker, "invoke", track_broker)
    monkeypatch.setattr(RootTransfers, "open", track_transfer)

    async def enqueue(local_id, *, dedupe_key):
        enqueued.append((local_id, dedupe_key))
        return sdk.OperationId("fixture-operation")

    async def refresh(local_id):
        assert local_id == "sample"
        async with runtime.admit(owner):
            assert runtime.in_use == 1
            root = root_brokers["routes"]
            # Leave only the two credits the child needs for its arguments and context.
            for _ in range(OPEN_STREAM_LIMIT - 2):
                root.outgoing.open(b"fixture")
            call = context(
                settings={"marker": "x" * MAX_FRAME}, jobs=SimpleNamespace(enqueue=enqueue)
            )
            result = await dispatch.metric(
                lookup(registrations, "metrics"), call, WINDOW, deadline=deadline()
            )
            assert result.value == MAX_FRAME
            assert root.outgoing.budget.open_count == OPEN_STREAM_LIMIT - 2
            assert root.commits.possible

    call = context(metrics=SimpleNamespace(refresh=refresh))
    async with (
        runtime.admit(owner),
        dispatch.route(lookup(registrations, "routes"), call, deadline=deadline()) as download,
    ):
        body = f"sample:{worker.loaded.process.pid}".encode()
        assert await collect_download(download) == sdk.Download(body, "text/plain", "sample.txt")
        assert runtime.in_use == 1

    root, child = (root_brokers[interface] for interface in ("routes", "metrics"))
    assert opened == list(range(1, OPEN_STREAM_LIMIT + 1))
    assert child.outgoing.budget is root.outgoing.budget
    assert child.commits.possible
    assert enqueued == [("fixture-job", "fixture")]
    assert root.outgoing.budget.open_count == runtime.in_use == 0
    assert not root.outgoing.pending and not child.outgoing.pending
