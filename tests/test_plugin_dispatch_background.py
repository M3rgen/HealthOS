"""Test the background owners with their published local and real worker registrations."""

import ast
import asyncio
import json
import os
import signal
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.loop_clock import advance_loop_clock
from support.plugin_dispatch_background import (
    CIVIL_WINDOW,
    JOB,
    METRIC,
    OWNER,
    PEER,
    SINCE,
    TOOL,
    WINDOW,
    background,
    delivery,
    digest,
    entered_at,
    job_row,
    marker_keys,
    peer_job,
    recorded,
    seed_event,
    seed_replay,
)
from test_plugin_cli import invoke
from test_plugin_worker_registration import deadline

from app.cli.plugin_development import PluginCommandError
from app.core.plugin_dispatch_port import dispatch_for
from app.core.plugin_paths import tool_name
from app.core.plugin_wire import ROOT_CALL_LIMIT, WorkerCode
from app.db.base import Base
from app.models.plugin_metric_history import PluginMetricResult
from app.models.plugins import PluginEventDelivery
from app.services.operations.plugin_process_watch import WorkerCapacity, WorkerUnavailable
from app.services.operations.plugin_transaction_handles import IDLE_SECONDS
from app.services.synchronization.plugin_events import SUBSCRIBER
from app.services.synchronization.plugin_runtime import PluginRuntimeError, current_admission
from app.services.umay.plugin_tools import ToolInvocation
from app.services.umay.plugin_transfer import ToolGrants

SURFACES = ("job", "event", "metric", "tool", "replay")
# The budget runs from admission, so it also covers the host's steps and the CALL up to the
# callback's phase pipe. Outlast the 8 s pipe wait so it cannot run out there on a loaded
# runner; the loop clock jumps to its end once the callback is held.
TIMEOUT_BUDGET = 9
# A held replay keeps a borrowed transaction open, which idles out after IDLE_SECONDS. Its
# deadline has to come first, as it does in production with a budget that short.
REPLAY_BUDGET = IDLE_SECONDS - 1


def expire_budget(started, seconds):
    """Jump to the end of a budget admitted after `started`; its own timer then fires."""
    advance_loop_clock(max(0.0, started + seconds - asyncio.get_running_loop().time()))


async def tool(host):
    service = host.tools
    return await service.dispatch(
        service.snapshot(),
        tool_name(OWNER, TOOL),
        {"position": 179},
        ToolInvocation("thread", "session", lambda: True, ToolGrants(), None),
    )


async def histories(host):
    async with host.sessions() as session:
        return (
            await session.execute(
                select(PluginMetricResult.local_id, PluginMetricResult.provenance).order_by(
                    PluginMetricResult.local_id
                )
            )
        ).all()


async def prepare(surface, host, monkeypatch):
    if surface == "job":
        lease = await host.contexts.jobs.enqueue(OWNER, JOB, dedupe_key="queued")
        return lambda: host.contexts.jobs.dispatch_one(OWNER, JOB), lease
    if surface == "event":
        event = await seed_event(host)
        return lambda: host.contexts.events.dispatch_one(OWNER), event
    if surface == "metric":
        return lambda: host.contexts.metrics.refresh(OWNER, METRIC, WINDOW), None
    if surface == "tool":
        return lambda: tool(host), None
    await seed_replay(host, monkeypatch)
    return lambda: host.operator.replay(OWNER, SINCE), None


@pytest.mark.parametrize("remote", [False, True])
async def test_background_success_both_paths(sessions, tmp_path, monkeypatch, remote):
    async with background(sessions, tmp_path, remote=remote) as (host, _, _):
        jobs, events, metrics = host.contexts.jobs, host.contexts.events, host.contexts.metrics
        origins = []

        def capture_origin(owner):
            origin = host.runtime.sending_origin(owner)
            origins.append((origin.owner, origin.trigger, origin.key))

        for service in (jobs, events) if remote else (jobs,):
            original = service.context

            def context(owner, original=original):
                capture_origin(owner)
                return original(owner)

            service.context = context
        if not remote:
            gate = type(dispatch_for(host.runtime.snapshot()[OWNER]))
            event_callback = gate.event

            async def local_event(dispatch, proxy, call, event, *, deadline):
                capture_origin(call.plugin_id)
                return await event_callback(dispatch, proxy, call, event, deadline=deadline)

            monkeypatch.setattr(gate, "event", local_event)
        event = await seed_event(host)
        lease = await jobs.enqueue(OWNER, JOB, dedupe_key="queued")
        assert await jobs.dispatch_one(OWNER, JOB) == "complete"
        assert (await job_row(host, lease)).status == "complete"
        assert await events.dispatch_one(OWNER) == "delivered"
        assert (await delivery(host, event)).status == "delivered"
        assert origins == [(OWNER, "job:" + JOB, lease), (OWNER, "event:sync.completed", event.id)]
        assert await marker_keys(host) == {
            digest("job-effect"),
            digest(f"{event.id}:synthetic:413"),
        }
        item = await metrics.refresh(OWNER, METRIC, WINDOW)
        assert (item.plugin_id, item.window, item.result.value) == (OWNER, WINDOW, 71)
        assert await histories(host) == [(METRIC, "declared")]
        assert await tool(host) == ({"answer": 358}, True)
        await seed_replay(host, monkeypatch)
        assert await host.operator.replay(OWNER, SINCE) == {"records": 2, "rows": 2}
        assert await recorded(sessions) == [
            ("first", {"derived": 701}),
            ("second", {"derived": 907}),
        ]


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("mode", ["dict", "prepared", "nested", "refresh"])
async def test_metric_result_and_nested_root(sessions, tmp_path, remote, mode):
    async with background(sessions, tmp_path, remote=remote, mode=mode, capacity=1) as (host, _, _):
        service = host.contexts.metrics
        if mode == "nested":
            async with host.runtime.admit(OWNER, timeout_seconds=13) as root:
                await host.contexts.call(OWNER).metrics.refresh(METRIC)
                assert current_admission(OWNER) is root
                assert host.runtime.in_use == 1
            assert await histories(host) == [("inner", "declared"), (METRIC, "declared")]
        elif mode == "refresh":
            await host.contexts.jobs.run(OWNER, JOB)
            assert await histories(host) == [(METRIC, "declared")]
        else:
            item = await service.refresh(OWNER, METRIC, CIVIL_WINDOW)
            assert item.result.value == (None if mode == "prepared" else 71)
            assert await histories(host) == [
                (METRIC, "host_read" if mode == "prepared" else "declared")
            ]
        assert host.runtime.in_use == 0


@asynccontextmanager
async def saturated(worker):
    published = worker.loaded.registrations
    proxy = next(
        entry.registration.callback
        for entry in published.descriptors
        if entry.registration.local_id == "block"
    )
    queue = asyncio.Queue()

    async def enqueue(*args, **options):
        queue.put_nowait(None)
        return "invented-operation"

    call = SimpleNamespace(plugin_id=OWNER, jobs=SimpleNamespace(enqueue=enqueue))
    calls = [
        asyncio.create_task(dispatch_for(published).job(proxy, call, deadline=deadline()))
        for _ in range(ROOT_CALL_LIMIT)
    ]
    try:
        for _ in calls:
            await asyncio.wait_for(queue.get(), 5)
        yield
    finally:
        for task in calls:
            task.cancel()
        await asyncio.gather(*calls, return_exceptions=True)


async def verify_pending(surface, action, identity, host, error):
    if surface == "job":
        assert await action == "pending"
        row = await job_row(host, identity)
        assert (row.status, row.lease_owner, row.lease_expires_at) == ("pending", None, None)
    elif surface == "event":
        assert await action == error
        row = await delivery(host, identity)
        assert (row.status, row.error_code, row.attempts) == ("pending", error, 1)
        assert row.delivered_at is None and row.lease_expires_at is not None
        assert await host.contexts.events.dispatch_one(OWNER) == "idle"
    elif surface == "tool":
        assert await action == ({"error": "plugin_tool_unavailable"}, False)
    else:
        exception = WorkerCapacity if error == "runtime_capacity" else WorkerUnavailable
        with pytest.raises(exception, match=f"^{error}$"):
            await action
        if surface == "metric":
            assert await histories(host) == []
        else:
            assert await recorded(host.sessions) == []


@pytest.mark.parametrize("surface", SURFACES)
async def test_capacity_defers_only_the_saturated_worker(sessions, tmp_path, monkeypatch, surface):
    async with background(sessions, tmp_path) as (host, worker, _):
        action, identity = await prepare(surface, host, monkeypatch)
        async with peer_job(host, tmp_path / "peer") as published, saturated(worker):
            assert await host.contexts.jobs.run_scheduled(PEER, "ping", published) == "complete"
            await verify_pending(surface, action(), identity, host, "runtime_capacity")
        assert worker.loaded.process.returncode is None
        assert host.runtime.in_use == 0
        if surface == "job":
            assert await action() == "complete"
            assert (await job_row(host, identity)).status == "complete"
        if surface == "event":
            async with sessions.begin() as session:
                key = (identity.id, OWNER, SUBSCRIBER)
                row = await session.get(PluginEventDelivery, key)
                row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            assert await action() == "delivered"
            assert (await delivery(host, identity)).attempts == 2


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("failure", ["death", "timeout"])
async def test_loss_and_timeout_release_only_their_worker(
    sessions, tmp_path, monkeypatch, surface, failure
):
    timeout = 20
    if failure == "timeout":
        timeout = REPLAY_BUDGET if surface == "replay" else TIMEOUT_BUDGET
    async with background(sessions, tmp_path, mode="hold", seconds=timeout) as (
        host,
        worker,
        phase,
    ):
        action, identity = await prepare(surface, host, monkeypatch)
        async with peer_job(host, tmp_path / "peer") as published:
            with entered_at(phase) as wait:
                started = asyncio.get_running_loop().time()
                task = asyncio.create_task(action())
                try:
                    await wait()
                    if failure == "death":
                        os.kill(worker.loaded.process.pid, signal.SIGKILL)
                    else:
                        expire_budget(started, timeout)
                    code = WorkerCode.CRASHED if failure == "death" else WorkerCode.TIMEOUT
                    await verify_pending(surface, task, identity, host, code.value)
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            assert await worker.loaded.process.wait_closed() is code
            assert await host.contexts.jobs.run_scheduled(PEER, "ping", published) == "complete"
        assert host.runtime.in_use == 0


@pytest.mark.parametrize("surface", ["job", "event"])
@pytest.mark.parametrize("failure", ["death", "timeout"])
async def test_uncertain_durable_delivery_is_never_reclaimed(
    sessions, tmp_path, monkeypatch, surface, failure
):
    async with background(
        sessions, tmp_path, mode="durable", seconds=TIMEOUT_BUDGET if failure == "timeout" else 20
    ) as (host, worker, phase):
        action, identity = await prepare(surface, host, monkeypatch)
        with entered_at(phase) as wait:
            started = asyncio.get_running_loop().time()
            task = asyncio.create_task(action())
            try:
                await wait()
                if failure == "death":
                    os.kill(worker.loaded.process.pid, signal.SIGKILL)
                else:
                    expire_budget(started, TIMEOUT_BUDGET)
                assert await asyncio.wait_for(task, 8) == "outcome_unknown"
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        if surface == "job":
            row = await job_row(host, identity)
        else:
            row = await delivery(host, identity)
            assert row.error_code == "outcome_unknown" and row.attempts == 1
        assert (row.status, row.lease_owner, row.lease_expires_at) == (
            "outcome_unknown",
            None,
            None,
        )
        assert await action() == "idle"
        assert len(await marker_keys(host)) == 1


async def test_metric_client_cancellation_cannot_publish(sessions, tmp_path):
    async with background(sessions, tmp_path, mode="hold") as (host, worker, phase):
        with entered_at(phase) as wait:
            task = asyncio.create_task(host.contexts.metrics.refresh(OWNER, METRIC, WINDOW))
            try:
                await wait()
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert worker.loaded.process.returncode is None
        assert await histories(host) == []


@pytest.mark.parametrize("case", ["local", "worker", "worker-unknown"])
async def test_umay_write_preserves_exact_confirmation_and_uncertainty(sessions, tmp_path, case):
    unknown = case == "worker-unknown"
    async with background(
        sessions, tmp_path, remote=case != "local", mode="durable" if unknown else "ok"
    ) as (host, worker, phase):
        service = host.tools
        grants = ToolGrants()
        name = tool_name(OWNER, "authorize")
        args = {"position": 179}
        approvals = []

        async def notify(message):
            key = message["operation_id"]
            assert (message["tool"], message["destination"], message["arguments"]) == (
                name,
                "local",
                args,
            )
            assert not grants.confirm(key, "other-session")
            assert grants.confirm(key, "session")
            approvals.append(key)

        invocation = ToolInvocation("thread", "session", lambda: True, grants, notify)
        assert await marker_keys(host) == set()
        if unknown:
            with entered_at(phase) as wait:
                task = asyncio.create_task(
                    service.dispatch(service.snapshot(), name, args, invocation)
                )
                try:
                    await wait()
                    os.kill(worker.loaded.process.pid, signal.SIGKILL)
                    assert await asyncio.wait_for(task, 8) == ({"error": "outcome_unknown"}, False)
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
        else:
            result = await service.dispatch(service.snapshot(), name, args, invocation)
            assert result == ({"answer": 358}, True)
        [approval] = approvals
        assert not grants.confirm(approval, "session")
        assert await marker_keys(host) == {digest("tool-179")}


@pytest.mark.parametrize("remote", [False, True])
async def test_wrong_replay_count_keeps_cli_error_and_rolls_back(
    sessions, tmp_path, monkeypatch, remote
):
    async with background(sessions, tmp_path, mode="bad-count", remote=remote) as (host, _, _):
        action, _ = await prepare("replay", host, monkeypatch)
        with pytest.raises(PluginCommandError, match="^invalid_replay_result$") as error:
            await action()
        assert error.value.exit_code == 1
        assert await recorded(sessions) == []


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("mode", ["ok", "bad-count"])
def test_replay_command_uses_published_dispatch(tmp_path, monkeypatch, remote, mode):
    @asynccontextmanager
    async def operator():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with background(factory, tmp_path, remote=remote, mode=mode) as (host, _, _):
                await seed_replay(host, monkeypatch)
                yield host.operator
                assert len(await recorded(factory)) == (2 if mode == "ok" else 0)
        finally:
            await engine.dispose()

    result = invoke("replay", OWNER, "--since", SINCE, operator=operator)
    if mode == "ok":
        assert result.exit_code == 0 and json.loads(result.stdout) == {"records": 2, "rows": 2}
    else:
        assert result.exit_code == 1 and result.stderr == "invalid_replay_result\n"


async def test_admission_uses_the_original_deadline_and_snapshot(sessions, tmp_path):
    async with background(sessions, tmp_path, capacity=1) as (host, _, _):
        runtime = host.runtime
        published = runtime.snapshot()[OWNER]
        ready = asyncio.Event()
        release = asyncio.Event()

        async def check(owner):
            ready.set()
            await release.wait()
            return published

        async def operate():
            async with runtime.admit(OWNER, expected=published, timeout_seconds=2) as root:
                async with runtime.admit(OWNER, expected=published, timeout_seconds=20) as nested:
                    assert nested.published is root.published is published
                    assert nested.deadline == root.deadline
                    assert runtime.in_use == 1
                    assert await asyncio.create_task(child()) is None
                return root.deadline

        async def child():
            return current_admission(OWNER)

        runtime.ready = check
        loop = asyncio.get_running_loop()
        began = loop.time()
        task = asyncio.create_task(operate())
        await ready.wait()
        admitted_by = loop.time() + 2
        release.set()
        assert began + 2 <= await task <= admitted_by
        release.clear()
        with pytest.raises(PluginRuntimeError, match="^callback_timeout$"):
            async with runtime.admit(OWNER, expected=published, timeout_seconds=0.01):
                pytest.fail("readiness did not finish")
        assert runtime.in_use == 0


@pytest.mark.parametrize(
    ("path", "gate"),
    [
        ("services/synchronization/plugin_jobs.py", "job"),
        ("services/synchronization/plugin_events.py", "event"),
        ("services/interpretation/plugin_metrics.py", "metric"),
        ("services/umay/plugin_tools.py", "umay"),
        ("cli/plugin_operator.py", "normalize"),
    ],
)
def test_consumer_passes_registration_to_gate_without_calling_it(path, gate):
    source = Path(__file__).resolve().parents[1] / "app" / path
    calls = [node for node in ast.walk(ast.parse(source.read_text())) if isinstance(node, ast.Call)]
    assert not any(
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "callback"
        or isinstance(node.func, ast.Name)
        and node.func.id in {"callback", "proxy", "normalize"}
        for node in calls
    )
    [node] = [
        node for node in calls if isinstance(node.func, ast.Attribute) and node.func.attr == gate
    ]
    assert ast.unparse(node.args[0]).endswith(".registration.callback") or (
        gate == "normalize" and ast.unparse(node.args[0]) == "proxy"
    )
    assert any(isinstance(node.func, ast.Name) and node.func.id == "dispatch_for" for node in calls)
