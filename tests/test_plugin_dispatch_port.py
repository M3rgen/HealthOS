"""Exercise one consumer call path with either kind of published registration."""

from dataclasses import dataclass, field
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from support.plugin_dispatch_project import project
from test_plugin_dispatch_process import SOURCE, WINDOW, callback, context, in_process, read_chunks
from test_plugin_worker_readers import OWNER, PROVIDER, READERS
from test_plugin_worker_registration import ALL_EXTENSIONS, builder, deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core import plugin_sdk as sdk
from app.plugin_dispatch_adapters import WorkerDispatcher
from app.plugin_dispatch_port import Dispatch, InProcessDispatch, ReplayUnit, dispatch_for
from app.plugin_dispatch_streams import collect_download
from app.services.operations.plugin_loader import PluginLoadError
from app.services.operations.plugin_registry import route_id
from app.services.operations.plugin_worker_loader import ApprovedRelease

PORT_SOURCE = (
    SOURCE.replace(
        "daily=general, heart_rate=general, workouts=general, archive_bounds=bounds,",
        "daily=daily, heart_rate=heart_rate, workouts=workouts, archive_bounds=bounds,",
    )
    .replace(
        "devices=general, availability=general, duplicate_policy=policy,",
        "devices=devices, availability=availability, duplicate_policy=select,",
    )
    .replace(
        "source_match=policy, merge_devices=merge)", "source_match=select, merge_devices=merge)"
    )
    .replace('ctx.jobs.add("fixture-job", general', 'ctx.jobs.add("fixture-job", run_job')
    .replace(
        'ctx.events.subscribe("sync.completed", general)',
        'ctx.events.subscribe("sync.completed", receive_event)',
    )
    .replace('ctx.senders.add("fixture-send", general', 'ctx.senders.add("fixture-send", send')
    + READERS.partition("\ndef setup(ctx):")[0]
    + """

async def imported(call, chunks, operation):
    assert operation is call.operation
    assert operation.id == "invented-operation"
    data = b"".join([chunk async for chunk in chunks])
    return dict(status="complete", records=len(data), new=0, rows=0, skipped=0, invalid=0)

async def run_job(call):
    assert call.plugin_id == "fixture.worker"

async def receive_event(call, event):
    assert call.plugin_id == event.source
    assert event.counts == {"records": 2}

async def send(call, selection):
    assert call.plugin_id == "fixture.worker"
    assert selection == {"display": "fixture"}
"""
)

READER_SLOTS = ("daily", "heart_rate", "workouts", "archive_bounds", "devices", "availability")
WORKOUT_SLOTS = ("duplicate_policy", "source_match")


@dataclass(frozen=True)
class Invocation:
    method: str
    interface: str
    args: tuple
    callback_args: tuple
    options: dict = field(default_factory=dict)
    slot: str | None = None

    async def invoke(self, dispatch: Dispatch, proxy: object, end: float):
        call = getattr(dispatch, self.method)(proxy, *self.args, deadline=end, **self.options)
        if self.method in ("route", "export"):
            async with call as value:
                return await collect_download(value) if isinstance(value, sdk.Download) else value
        return await call

    async def consume(self, published):
        local_id = route_id("GET", "/status") if self.method == "route" else None
        proxy = callback(published, self.interface, local_id, slot=self.slot)
        return await self.invoke(dispatch_for(published), proxy, deadline())


def invocations():
    operation = SimpleNamespace(id="invented-operation", cancelled=False)
    call = context(body=b"fixture-payload", query={"marker": "fixture"}, operation=operation)
    selection = MappingProxyType({"display": "fixture"})
    arguments = {"fixture": "argument"}
    archived = [
        {
            "key": "invented-key",
            "kind": "fixture-record",
            "body": "invented",
            "record_id": "invented-id",
            "provider": "invented-provider",
            "source": OWNER,
            "content_hash": "f" * 64,
        }
    ]
    batch = Mock(spec=sdk.ArchiveBatch)
    batch.session = None
    batch.append_records.return_value = [sdk.RecordReceipt("invented", "f" * 64)]
    unit = ReplayUnit(batch, Mock(spec=sdk.Transaction))
    event = sdk.SyncEvent("invented-event", OWNER, WINDOW, {"records": 2})
    chunks = read_chunks(b"fixture-file")
    workouts = [sdk.SourceCandidate("invented-workout", PROVIDER, OWNER, {})]
    devices = [sdk.DeviceCandidate(sdk.CandidateKey(OWNER, PROVIDER, "invented-device"), "Fixture")]
    yield Invocation("route", "routes", (call,), (call,))
    yield Invocation("export", "exporters", (call, selection), (call, selection))
    yield Invocation("source", "sources", (call,), (call,))
    yield Invocation(
        "normalize", "normalizers", (call, archived), (call, batch, archived), {"unit": unit}
    )
    for slot in READER_SLOTS:
        yield Invocation("read", "readers", (slot, call, WINDOW), (call, WINDOW), slot=slot)
    for slot in WORKOUT_SLOTS:
        yield Invocation("workout_policy", "readers", (slot, workouts), (workouts,), slot=slot)
    yield Invocation("device_policy", "readers", (devices,), (devices,), slot="merge_devices")
    yield Invocation("job", "jobs", (call,), (call,))
    yield Invocation("event", "events", (call, event), (call, event))
    yield Invocation(
        "import_file", "imports", (call, chunks), (call, chunks, operation), {"input_limit": 64}
    )
    yield Invocation("webhook", "webhooks", (call, call.body), (call, call.body))
    yield Invocation("sender", "senders", (call, selection), (call, selection))
    yield Invocation("metric", "metrics", (call, WINDOW), (call, WINDOW))
    yield Invocation("umay", "umay", (call, arguments), (call, arguments))


def assert_once(proxy, expected):
    proxy.assert_called_once_with(*expected)
    assert all(
        actual is value for actual, value in zip(proxy.call_args.args, expected, strict=True)
    )
    if isinstance(proxy, AsyncMock):
        proxy.assert_awaited_once()


@pytest.mark.parametrize("case", list(invocations()), ids=lambda case: case.slot or case.method)
async def test_in_process_preserves_callback_arguments_result_and_exception(case):
    dispatch: Dispatch = InProcessDispatch()
    mock = Mock if case.method in ("workout_policy", "device_policy") else AsyncMock
    result = object()
    success = mock(return_value=result)
    assert await case.invoke(dispatch, success, -1.0) is result
    assert_once(success, case.callback_args)

    for failure in (ValueError("invented failure"), StopAsyncIteration("invented end of stream")):
        rejected = mock(side_effect=failure)
        with pytest.raises(type(failure)) as raised:
            await case.invoke(dispatch, rejected, -1.0)
        assert raised.value is failure
        assert_once(rejected, case.callback_args)


async def test_published_dispatches_run_the_same_consumer_calls(tmp_path, worker):
    path = project(tmp_path, PORT_SOURCE, extensions=ALL_EXTENSIONS, receiver=True)
    await worker.load(path)
    published = worker.loaded.registrations
    local = in_process(worker, PORT_SOURCE)
    worker.registry.publish(local)
    captured_local = worker.registry.snapshot()[OWNER]
    selected_local = dispatch_for(captured_local)
    assert captured_local.dispatch is None
    assert isinstance(selected_local, InProcessDispatch)
    assert dispatch_for(in_process(worker, PORT_SOURCE)) is selected_local

    worker.registry.publish(published)
    captured_worker = worker.registry.snapshot()[OWNER]
    selected_worker = dispatch_for(captured_worker)
    assert selected_worker is captured_worker.dispatch
    assert isinstance(selected_worker, WorkerDispatcher)
    assert selected_worker.worker is worker.loaded
    assert selected_worker.generation == worker.loaded.record.generation
    assert dispatch_for(captured_local) is selected_local

    for local_case, worker_case in zip(invocations(), invocations(), strict=True):
        assert await worker_case.consume(captured_worker) == await local_case.consume(
            captured_local
        ), worker_case.slot or worker_case.method


async def test_published_dispatch_rejects_a_proxy_from_another_worker(tmp_path, worker):
    path = project(tmp_path, PORT_SOURCE, extensions=ALL_EXTENSIONS, receiver=True)
    await worker.load(path)
    first = worker.loaded.registrations
    record = worker.loaded.record
    loader = worker.loader()
    other = await loader.start(
        record, builder(record), worker.registry, approved=ApprovedRelease.from_record(record)
    )
    try:
        worker.registry.publish(other.registrations)
        second = worker.registry.snapshot()[OWNER]
        dispatch = dispatch_for(second)
        with pytest.raises(PluginLoadError, match="^invalid_callback_owner$"):
            await dispatch.job(callback(first, "jobs"), context(), deadline=deadline())
        await dispatch.job(callback(second, "jobs"), context(), deadline=deadline())
    finally:
        await other.close()
