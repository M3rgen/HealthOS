"""Exercise a process loss while a host refresh owns an inner callback."""

import asyncio
import os
import signal
from types import SimpleNamespace

import pytest
from support.plugin_dispatch_ingress import ready_pipe
from support.plugin_dispatch_project import lookup, project
from test_plugin_dispatch_process import WINDOW, context, dispatcher
from test_plugin_worker_registration import deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core import plugin_sdk as sdk
from app.core.plugin_wire import WorkerCode
from app.plugin_sdk_broker import OutcomeUnknown
from app.services.operations.plugin_process_watch import WorkerUnavailable

CODE = """
import asyncio
from pathlib import Path

async def job(call):
    await call.metrics.refresh("sample")

async def metric(call, window):
    if hasattr(call, "jobs"):
        await call.jobs.enqueue("synthetic-job", dedupe_key="synth")
    Path(PHASE).write_bytes(b"x")
    await asyncio.Event().wait()

def setup(ctx):
    ctx.metrics.add("sample", metric, unit="units", method_version="fixture-v1")
    ctx.jobs.add("synthetic-job", job, interval_seconds=120)
"""


@pytest.mark.parametrize("durable", [False, True])
async def test_nested_death_preserves_commit_uncertainty(tmp_path, worker, durable):
    phase = tmp_path / "nested-entry"
    code = f"PHASE = {str(phase)!r}\n" + CODE
    await worker.load(project(tmp_path, code, extensions=("frontend", "jobs", "metrics")))
    dispatch = dispatcher(worker)
    registrations = worker.loaded.registrations
    effects = []

    async def enqueue(local_id, *, dedupe_key):
        effects.append((local_id, dedupe_key))
        return sdk.OperationId("synthetic-operation")

    fields = {"jobs": SimpleNamespace(enqueue=enqueue)} if durable else {}

    async def refresh(local_id):
        assert local_id == "sample"
        await dispatch.metric(
            lookup(registrations, "metrics"), context(**fields), WINDOW, deadline=deadline()
        )

    with ready_pipe(phase) as entered:
        outer = asyncio.create_task(
            dispatch.job(
                lookup(registrations, "jobs"),
                context(metrics=SimpleNamespace(refresh=refresh)),
                deadline=deadline(),
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            os.kill(worker.loaded.process.pid, signal.SIGKILL)
            error_type = OutcomeUnknown if durable else WorkerUnavailable
            with pytest.raises(error_type) as raised:
                await asyncio.wait_for(outer, 5)
        finally:
            if not outer.done():
                outer.cancel()
                await asyncio.gather(outer, return_exceptions=True)

    assert type(raised.value) is error_type
    assert raised.value.code is WorkerCode.CRASHED
    assert effects == ([("synthetic-job", "synth")] if durable else [])


NESTED = """
import asyncio
from app.core.plugin_sdk import MetricHistoryError, MetricResult
from app.core.plugin_sdk_protocol import SdkError

async def job(call):
    await call.metrics.refresh("first")

async def compute(call, window):
    if call.settings["next"] == "delay":
        await asyncio.sleep(60)
    try:
        await call.metrics.refresh(call.settings["next"])
    except (SdkError, MetricHistoryError) as error:
        result = {"recursive_call": 17, "runtime_capacity": 19}[str(error)]
    else:
        result = 0
    return MetricResult(result, "units", "fixture-v1", ("invented",))

def setup(ctx):
    for name in ("first", "second", "third"):
        ctx.metrics.add(name, compute, unit="units", method_version="fixture-v1")
    ctx.jobs.add("synthetic-job", job, interval_seconds=120)
"""


@pytest.mark.parametrize(
    ("mode", "branches", "observed"),
    [
        ("recursive", {"first": "first"}, [17]),
        ("depth", {"first": "second", "second": "third"}, [19, 0]),
        ("deadline", {"first": "delay"}, []),
    ],
)
async def test_nested_callback_bounds(tmp_path, worker, mode, branches, observed, sessions):
    from test_plugin_dispatch_process import callback

    await worker.load(project(tmp_path, NESTED, extensions=("frontend", "jobs", "metrics")))
    dispatch = dispatcher(worker)
    registrations = worker.loaded.registrations
    attempts, results = [], []

    async def refresh(local_id):
        attempts.append(local_id)
        async with sessions() as session:
            await session.connection()
        call = context(
            settings={"next": branches.get(local_id, "unexpected")},
            metrics=SimpleNamespace(refresh=refresh),
        )
        value = await dispatch.metric(
            callback(registrations, "metrics", local_id), call, WINDOW, deadline=deadline()
        )
        results.append(value.value)

    proxy = lookup(registrations, "jobs")
    call = context(metrics=SimpleNamespace(refresh=refresh))
    if mode == "deadline":
        loop = asyncio.get_running_loop()
        end = loop.time() + 0.5
        with pytest.raises(WorkerUnavailable) as error:
            await asyncio.wait_for(dispatch.job(proxy, call, deadline=end), 4)
        assert error.value.code is WorkerCode.TIMEOUT
        assert end - 0.02 <= loop.time() < end + 3.5
        assert type(error.value) is WorkerUnavailable
        assert attempts == ["first"]
    else:
        await dispatch.job(proxy, call, deadline=deadline())
        assert attempts == ["first", *branches.values()]
    assert results == observed
