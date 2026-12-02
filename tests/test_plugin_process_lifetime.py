"""Worker failures, deadlines, shutdown and OS ownership with real children."""

import asyncio
import errno
import os
import select
import signal
import socket
import sys
import threading
from contextlib import closing

import pytest
from support.plugin_process_peer import (
    BOOTSTRAP,
    IDENTITY,
    call_payload,
    identity_for,
    ok,
    oom_score,
    probe_parent_death,
)

from app.core.plugin_wire import Kind, WorkerCode
from app.services.operations import plugin_process
from app.services.operations.plugin_process_limits import LIMIT_EXIT
from app.services.operations.plugin_process_watch import WorkerUnavailable

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="requires Linux worker limits")


def deadline(seconds=8):
    return asyncio.get_running_loop().time() + seconds


@pytest.fixture
async def synthetic(monkeypatch):
    monkeypatch.setattr(plugin_process, "_BOOTSTRAP", BOOTSTRAP)
    workers = []

    async def start(mode="worker"):
        worker = await plugin_process.PluginProcess.start(identity_for(mode))
        workers.append(worker)
        return worker

    yield start
    await plugin_process.close_workers(workers, deadline=deadline(2))


async def _entered(worker, action, *, seconds=8):
    entered = asyncio.Event()

    async def ready(scope):
        assert scope.frame.payload["op"] == "probe.ready"
        entered.set()
        return ok()

    task = asyncio.create_task(
        worker.request(Kind.CALL, call_payload(action), deadline=deadline(seconds), handler=ready)
    )
    try:
        async with asyncio.timeout(5):
            await entered.wait()
    except (TimeoutError, asyncio.CancelledError):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
    return task


async def test_fixed_bootstrap_normal_shutdown():
    worker = await plugin_process.PluginProcess.start(IDENTITY)
    try:
        assert worker.pid != os.getpid()
        for _ in range(2):
            reply = await worker.request(Kind.START, {}, deadline=deadline())
            assert reply.kind == Kind.ERR
            assert reply.payload == {"code": "invalid_worker_state"}
        empty = await worker.request(Kind.CALL, call_payload("echo"), deadline=deadline())
        assert empty.kind == Kind.ERR
        assert empty.payload == {"code": "callback_failed"}
        await worker.close()
        assert await worker.wait_closed() is None
        assert worker.returncode == 0
    finally:
        await worker.close()


async def test_spawn_failure_is_fixed_code(monkeypatch, tmp_path):
    monkeypatch.setattr(plugin_process, "_EXECUTABLE", str(tmp_path / "missing-interpreter"))
    with pytest.raises(WorkerUnavailable, match="^worker_start_failed$"):
        await plugin_process.PluginProcess.start(IDENTITY)


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("bad-handshake", WorkerCode.PROTOCOL),
        ("startup-stuck", WorkerCode.TIMEOUT),
    ],
)
async def test_startup_reaps_bad_or_silent_peer(monkeypatch, mode, code):
    monkeypatch.setattr(plugin_process, "_BOOTSTRAP", BOOTSTRAP)
    launch = plugin_process._launch
    children = []

    async def record_child(*args):
        child = await launch(*args)
        children.append(child)
        return child

    monkeypatch.setattr(plugin_process, "_launch", record_child)
    with pytest.raises(WorkerUnavailable) as error:
        await plugin_process.PluginProcess.start(identity_for(mode), startup_seconds=1)
    assert error.value.code == code
    (child,) = children
    assert child.returncode is not None


async def test_cancel_startup_joins_child(monkeypatch):
    monkeypatch.setattr(plugin_process, "_BOOTSTRAP", BOOTSTRAP)
    launch = plugin_process._launch
    started = asyncio.Event()
    children = []

    async def record_child(*args):
        child = await launch(*args)
        children.append(child)
        started.set()
        return child

    monkeypatch.setattr(plugin_process, "_launch", record_child)
    starting = asyncio.create_task(
        plugin_process.PluginProcess.start(identity_for("startup-stuck"))
    )
    try:
        async with asyncio.timeout(5):
            await started.wait()
    finally:
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting
    (child,) = children
    assert child.returncode == -signal.SIGKILL


async def test_clean_exec_does_not_inherit_parent_environment_or_descriptor(
    synthetic, monkeypatch, tmp_path
):
    monkeypatch.setenv("PLUGIN_TEST_MARKER", "synthetic-marker")
    target = tmp_path / "synthetic-descriptor"
    with target.open("xb") as source:
        fd = source.fileno()
        os.set_inheritable(fd, True)
        worker = await synthetic()
        reply = await worker.request(
            Kind.CALL, call_payload("identity", args=[fd]), deadline=deadline()
        )
        stat = os.fstat(fd)
    details = reply.payload["value"]
    assert details["inherited"] != [stat.st_dev, stat.st_ino]
    assert details["pid"] == worker.pid != os.getpid()
    assert details["uid"] == os.geteuid()
    assert details["isolated"] and details["bytecode"]
    assert details["env"] == ["LC_ALL", "TZ"]
    assert details["mode"] == 0o700


@pytest.mark.parametrize(
    ("mode", "action", "status"),
    [
        ("worker", "exit", 42),
        ("disconnect", "echo", 0),
    ],
)
async def test_exit_and_disconnect_fail_pending_request(synthetic, mode, action, status):
    worker = await synthetic(mode)
    with pytest.raises(WorkerUnavailable, match="^worker_crashed$"):
        if action == "exit":
            await (await _entered(worker, action))
        else:
            await worker.request(Kind.CALL, call_payload(action), deadline=deadline())
    assert worker.returncode == status
    assert await worker.wait_closed() == WorkerCode.CRASHED


async def test_idle_exit_is_detected_and_reaped_without_a_request(synthetic):
    worker = await synthetic()
    os.kill(worker.pid, signal.SIGKILL)
    async with asyncio.timeout(8):
        assert await worker.wait_closed() == WorkerCode.CRASHED
    assert worker.returncode == -signal.SIGKILL


def _kill_and_observe_exit(child):
    # Observe kernel exit without consuming its status.
    if sys.platform == "darwin":
        with closing(select.kqueue()) as queue:
            watch = select.kevent(
                child.pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD,
                fflags=select.KQ_NOTE_EXIT,
            )
            queue.control([watch], 0, 0)
            plugin_process._kill(child)
            (notice,) = queue.control(None, 1, 5)
            assert notice.fflags & select.KQ_NOTE_EXIT
    else:
        plugin_process._kill(child)
        status = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        assert status.si_status == signal.SIGKILL


async def test_repeated_kill_preserves_the_workers_kernel_exit_status(monkeypatch, tmp_path):
    release = threading.Event()
    watcher = asyncio.ThreadedChildWatcher()
    waitpid = watcher._do_waitpid

    def delayed_waitpid(*args):
        assert release.wait(10)
        waitpid(*args)

    monkeypatch.setattr(watcher, "_do_waitpid", delayed_waitpid)
    monkeypatch.setattr(asyncio.get_event_loop_policy(), "_watcher", watcher)
    host, peer = socket.socketpair()
    with host, peer:
        child = await plugin_process._launch(peer, IDENTITY, str(tmp_path))
        try:
            _kill_and_observe_exit(child)
            plugin_process._kill(child)
        finally:
            release.set()
            status = await asyncio.wait_for(child.wait(), 5)
    assert status == -signal.SIGKILL


@pytest.mark.parametrize("action", ["cpu", "stop-self"])
async def test_hard_deadline_reaps_cpu_bound_or_stopped_worker_and_leaves_core_loop_live(
    synthetic, action
):
    worker = await synthetic()
    independent = await synthetic()
    task = await _entered(worker, action, seconds=2)
    timer = asyncio.Event()
    asyncio.get_running_loop().call_later(0.05, timer.set)
    async with asyncio.timeout(1.5):
        await timer.wait()
        result = await independent.request(Kind.CALL, call_payload("echo"), deadline=deadline())
    assert result.payload == {"value": []}
    with pytest.raises(WorkerUnavailable, match="^worker_timeout$"):
        await task
    assert worker.returncode == -signal.SIGKILL


async def test_cooperative_cancel_cleans_scope_and_preserves_worker(synthetic):
    worker = await synthetic()
    task = await _entered(worker, "hold")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    reply = await worker.request(Kind.CALL, call_payload("cleaned"), deadline=deadline())
    assert reply.payload == {"value": 1}
    assert worker.returncode is None


async def test_cancel_root_unwinds_nested_callback_and_reverse_request(synthetic):
    worker = await synthetic()
    entered = asyncio.Event()

    async def ready(_scope):
        entered.set()
        return ok()

    async def reverse(scope):
        inner = await scope.request(
            Kind.CALL, call_payload("hold", callback=2), deadline=deadline(), handler=ready
        )
        return ok(inner.payload["value"])

    call = asyncio.create_task(
        worker.request(Kind.CALL, call_payload("reverse"), deadline=deadline(), handler=reverse)
    )
    try:
        async with asyncio.timeout(5):
            await entered.wait()
    finally:
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    result = await worker.request(Kind.CALL, call_payload("cleaned"), deadline=deadline())
    assert result.payload == {"value": 1}


async def test_cancel_tolerates_one_late_terminal(synthetic):
    worker = await synthetic("late-cancelled")
    task = asyncio.create_task(worker.request(Kind.CALL, call_payload("echo"), deadline=deadline()))
    await asyncio.sleep(0)  # Let request() enqueue CALL before cancelling its owner.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    reply = await worker.request(Kind.CALL, call_payload("echo"), deadline=deadline())
    assert reply.payload == {"value": True}


async def test_uncooperative_cancel_reaps_before_returning(synthetic):
    worker = await synthetic()
    task = await _entered(worker, "uncooperative")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert worker.returncode == -signal.SIGKILL
    assert await worker.wait_closed() == WorkerCode.TIMEOUT


async def test_parallel_shutdown_cancels_calls_and_forces_stuck_worker(synthetic):
    stuck = await synthetic("stuck-stop")
    graceful = await synthetic()
    task = await _entered(graceful, "hold")
    shared_end = deadline(2)
    shutting_down = asyncio.create_task(
        plugin_process.close_workers([stuck, graceful], deadline=shared_end)
    )
    async with asyncio.timeout_at(shared_end + 1):
        assert await graceful.wait_closed() is None
        assert graceful.returncode == 0
        assert not shutting_down.done()
        await shutting_down
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stuck.returncode == -signal.SIGKILL


async def test_descriptor_limit_and_core_policy(synthetic):
    worker = await synthetic()
    reply = await worker.request(Kind.CALL, call_payload("limits"), deadline=deadline())
    limits = reply.payload["value"]
    assert limits["files"] == [worker.limits["files"]] * 2
    assert worker.limits["files"] <= 64
    assert limits["core"] == [0, 0]
    assert limits["nice"] == min(os.nice(0) + 10, 19 if sys.platform == "linux" else 20)
    assert limits["full"] == errno.EMFILE


async def test_reported_memory_error_uses_limit_code(synthetic):
    worker = await synthetic()
    with pytest.raises(WorkerUnavailable, match="^worker_limit$"):
        await worker.request(Kind.CALL, call_payload("memory-error"), deadline=deadline())
    assert worker.returncode == LIMIT_EXIT


@linux_only
async def test_linux_address_space_is_inherited_and_memory_error_is_classified(synthetic):
    worker = await synthetic("low-memory")
    limit = 160 * 1024**2
    assert worker.limits["address_space"] == limit
    reply = await worker.request(Kind.CALL, call_payload("limits"), deadline=deadline())
    assert reply.payload["value"]["address_space"] == [limit, limit]
    with pytest.raises(WorkerUnavailable, match="^worker_limit$"):
        await worker.request(Kind.CALL, call_payload("memory"), deadline=deadline())
    assert worker.returncode == LIMIT_EXIT


@linux_only
async def test_linux_oom_adjustment_is_read_back(synthetic):
    parent_score = await asyncio.to_thread(oom_score)
    worker = await synthetic()
    reply = await worker.request(Kind.CALL, call_payload("limits"), deadline=deadline())
    assert worker.limits["diagnostic"] is None
    assert reply.payload["value"]["oom"] == max(800, parent_score)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux prctl and child subreaper")
async def test_linux_stopped_worker_dies_with_parent_and_is_reaped():
    code, output = await probe_parent_death()
    assert code == 0
    assert output.splitlines() == [str(-signal.SIGKILL).encode(), b"reaped"]


@linux_only
async def test_linux_owned_worker_has_no_zombie_after_shutdown(synthetic):
    worker = await synthetic()
    await worker.close()
    with pytest.raises(ChildProcessError):
        await asyncio.to_thread(os.waitpid, worker.pid, os.WNOHANG)
    assert worker.returncode == 0
