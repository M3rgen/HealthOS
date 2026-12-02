"""Failed workers and failed starts settle durably, retrying only lost database writes."""

import asyncio
import logging
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from app.core.plugin_types import ActivationLease, PluginStateError
from app.core.plugin_wire import WorkerCode
from app.services.operations import plugin_worker_failures
from app.services.operations.plugin_loader import RecordedPlugin
from app.services.operations.plugin_worker_failures import (
    FailedStart,
    FailedWorker,
    RunningWorker,
    WorkerFailures,
)

PLUGIN = "example.daily"
OPERATION = "3f0c2a52-6f1e-4c1b-9a43-2d4f0b7e5a10"
SECOND = "9b1d7c33-0a2e-4e8f-8c5b-61f2a9d3e7b4"
LEASE = ActivationLease(OPERATION, PLUGIN, 3, 7, 1)
RECORD = RecordedPlugin(PLUGIN, "0.1.0", "a" * 64, "b" * 64, {}, 3)


def lost():
    return OperationalError("SELECT 1", {}, ConnectionResetError("synthetic"))


class Markers:
    def __init__(self, stored=()):
        self.stored = list(stored)
        self.written, self.removed = [], []
        self.fail_write = self.fail_remove = False

    def write(self, marker):
        if self.fail_write:
            raise OSError("synthetic")
        self.written.append(marker.code)

    def remove(self, marker):
        if self.fail_remove:
            raise PluginStateError("synthetic")
        self.removed.append(marker.filename)

    def read_all(self):
        return iter(self.stored)


class State:
    def __init__(self):
        self.worker_failure_markers = Markers()
        self.outcomes = []
        self.calls = []
        self.status_value = {"status": "failed"}
        self.plugin = SimpleNamespace(operation_id=LEASE.operation_id, state="pending_restart")

    def next_outcome(self, name, result=None):
        self.calls.append(name)
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return result

    async def apply_worker_failure(self, marker):
        return self.next_outcome("apply")

    async def fail_worker(self, lease, record, code):
        return self.next_outcome(("fail_worker", code))

    async def restore_previous(self, lease, code):
        return self.next_outcome("restore", True)

    async def finish_failure(self, lease, code):
        return self.next_outcome("finish")

    async def status(self, operation_id):
        return self.status_value

    @asynccontextmanager
    async def _session(self):
        async def get(model, key):
            return self.plugin

        yield SimpleNamespace(get=get)

    def sessions(self):
        return self._session()


@pytest.fixture(autouse=True)
def immediate_retries(monkeypatch):
    monkeypatch.setattr(plugin_worker_failures, "_RETRY_SECONDS", (0, 0, 0))


def failures(state=None):
    resumed = []

    async def resume():
        resumed.append(True)

    service = WorkerFailures(state or State(), resume)
    return service, resumed


async def test_start_failure_with_lost_writes_waits_for_reconciliation():
    state = State()
    state.outcomes = [lost(), lost(), lost(), lost()]
    service, resumed = failures(state)
    start = FailedStart(LEASE, "worker_start_failed", False)
    assert await service.finish_start(start) is None
    assert service.starting == {LEASE.operation_id: start}
    await service.reconcile()
    assert service.starting == {} and resumed == [True]
    assert state.calls.count("finish") == 5


async def test_start_failure_with_permanent_database_error_is_raised():
    state = State()
    state.outcomes = [SQLAlchemyError("synthetic")]
    service, _ = failures(state)
    with pytest.raises(SQLAlchemyError):
        await service.finish_start(FailedStart(LEASE, "worker_start_failed", False))


async def test_previous_release_restoration_reports_its_result():
    state = State()
    state.outcomes = [False]
    service, _ = failures(state)
    assert await service.finish_start(FailedStart(LEASE, "migration_failed", True)) is False
    assert state.calls == ["restore"]


@pytest.mark.parametrize(
    ("previous_allowed", "plugin_state", "expected"),
    [(True, "pending_restart", True), (True, "failed", False), (False, "pending_restart", False)],
)
async def test_already_finalized_start_is_read_back_after_lost_acknowledgement(
    previous_allowed, plugin_state, expected
):
    state = State()
    state.outcomes = [PluginStateError("stale_activation_owner")]
    state.plugin.state = plugin_state
    service, _ = failures(state)
    result = await service.finish_start(FailedStart(LEASE, "migration_failed", previous_allowed))
    assert result is expected


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ("stale_activation_owner", {"status": "running"}),
        ("stale_activation_owner", None),
        ("pointer_conflict", {"status": "failed"}),
    ],
)
async def test_unfinished_or_other_state_errors_are_raised(error, status):
    state = State()
    state.outcomes = [PluginStateError(error)]
    state.status_value = status
    service, _ = failures(state)
    with pytest.raises(PluginStateError, match=f"^{error}$"):
        await service.finish_start(FailedStart(LEASE, "worker_start_failed", False))


async def test_reconcile_drops_start_owned_by_another_host_and_keeps_lost_writes():
    state = State()
    service, _ = failures(state)
    first = FailedStart(LEASE, "worker_start_failed", False)
    second = FailedStart(ActivationLease(SECOND, PLUGIN, 3, 7, 1), "cancelled", False)
    service.starting = {OPERATION: first, SECOND: second}
    state.outcomes = [PluginStateError("stale_activation_owner"), lost()]
    state.status_value = {"status": "running"}
    await service._reconcile()
    assert service.starting == {SECOND: second}
    state.outcomes = [PluginStateError("pointer_conflict")]
    with pytest.raises(PluginStateError, match="pointer_conflict"):
        await service._reconcile()
    state.outcomes = [SQLAlchemyError("synthetic")]
    with pytest.raises(SQLAlchemyError):
        await service._reconcile()


def marker(name):
    return SimpleNamespace(filename=name)


async def test_recovered_markers_are_applied_once_and_lost_writes_kept(caplog):
    state = State()
    state.worker_failure_markers = Markers([marker("first"), marker("second")])
    state.outcomes = [None, lost()]
    service, _ = failures(state)
    await service.recover_markers()
    assert set(service.recovered) == {"second"}
    assert state.worker_failure_markers.removed == ["first"]
    state.worker_failure_markers.fail_remove = True
    with caplog.at_level(logging.ERROR, plugin_worker_failures.logger.name):
        await service._reconcile_markers()
    assert service.recovered == {}
    assert "worker_failure_marker_remove_failed" in caplog.text
    state.outcomes = [SQLAlchemyError("synthetic")]
    service.recovered = {"third": marker("third")}
    with pytest.raises(SQLAlchemyError):
        await service._reconcile_markers()


async def test_worker_failure_persistence_retries_lost_write_then_removes_marker():
    state = State()
    service, _ = failures(state)
    failure = FailedWorker(LEASE, SimpleNamespace(record=RECORD), "worker_timeout")
    service.pending[LEASE.operation_id] = failure
    state.outcomes = [lost(), lost()]
    await service._retry(failure)
    assert service.pending == {}
    assert state.calls == [("fail_worker", "worker_timeout")] * 3
    assert len(state.worker_failure_markers.removed) == 1
    await service.persist(failure)
    assert len(state.calls) == 3


async def test_worker_failure_persistence_raises_permanent_errors():
    state = State()
    service, _ = failures(state)
    failure = FailedWorker(LEASE, SimpleNamespace(record=RECORD), "worker_crashed")
    service.pending[LEASE.operation_id] = failure
    state.outcomes = [SQLAlchemyError("synthetic")]
    with pytest.raises(SQLAlchemyError):
        await service.persist(failure)
    assert LEASE.operation_id in service.pending


class Worker:
    def __init__(self, outcome):
        self.record = RECORD
        self.outcome = outcome
        self.unavailable = asyncio.Event()

    async def wait_unavailable(self):
        await self.unavailable.wait()

    async def wait_closed(self):
        return self.outcome


@pytest.mark.parametrize(
    ("outcome", "codes"),
    [
        (WorkerCode.TIMEOUT, ["worker_crashed", "worker_timeout"]),
        (WorkerCode.OUTCOME_UNKNOWN, ["worker_crashed"]),
        ("not-a-code", ["worker_crashed"]),
    ],
)
async def test_watched_worker_failure_records_specific_code(outcome, codes):
    state = State()
    service, _ = failures(state)
    worker = Worker(outcome)
    cleaned = []

    async def cleanup():
        cleaned.append(True)

    task = service.watch(LEASE, worker, lambda: True, cleanup)
    worker.unavailable.set()
    await asyncio.wait_for(task, 5)
    assert state.worker_failure_markers.written == codes
    assert cleaned == [True] and service.pending == {} and service.retrying == set()
    assert state.calls == [("fail_worker", codes[-1])]
    assert service.tasks == set()


async def test_watch_ignores_worker_already_withdrawn():
    state = State()
    service, _ = failures(state)
    worker = Worker(WorkerCode.CRASHED)
    task = service.watch(LEASE, worker, lambda: False, None)
    worker.unavailable.set()
    await asyncio.wait_for(task, 5)
    assert state.worker_failure_markers.written == [] and state.calls == []


async def test_marker_write_failure_is_logged_and_settlement_continues(caplog):
    state = State()
    state.worker_failure_markers.fail_write = True
    service, _ = failures(state)
    worker = Worker(WorkerCode.CRASHED)

    async def cleanup():
        return None

    with caplog.at_level(logging.ERROR, plugin_worker_failures.logger.name):
        task = service.watch(LEASE, worker, lambda: True, cleanup)
        worker.unavailable.set()
        await asyncio.wait_for(task, 5)
    assert "worker_failure_marker_write_failed" in caplog.text
    assert state.calls == [("fail_worker", "worker_crashed")]


async def test_failed_monitor_is_logged_without_details(caplog):
    state = State()
    service, _ = failures(state)
    worker = Worker(WorkerCode.CRASHED)

    async def cleanup():
        raise RuntimeError("synthetic private detail")

    with caplog.at_level(logging.ERROR, plugin_worker_failures.logger.name):
        task = service.watch(LEASE, worker, lambda: True, cleanup)
        worker.unavailable.set()
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(task, 5)
        await asyncio.sleep(0)
    assert "worker_failure_reconciliation_failed" in caplog.text
    assert "synthetic private detail" not in caplog.text


async def test_close_cancels_monitors_past_deadline_and_skips_late_writes():
    state = State()
    service, _ = failures(state)
    worker = Worker(WorkerCode.CRASHED)
    task = service.watch(LEASE, worker, lambda: True, None)
    loop = asyncio.get_running_loop()
    await service.close(loop.time() + 0.05)
    assert task.cancelled()
    service.pending[LEASE.operation_id] = FailedWorker(LEASE, worker, "worker_crashed")
    await service.close(loop.time() - 1)
    assert state.calls == []


async def test_close_writes_pending_failures_before_deadline():
    state = State()
    service, _ = failures(state)
    service.pending[LEASE.operation_id] = FailedWorker(
        LEASE, SimpleNamespace(record=RECORD), "worker_limit"
    )
    service.retrying.add(LEASE.operation_id)
    await service.close(asyncio.get_running_loop().time() + 5)
    assert state.calls == [("fail_worker", "worker_limit")] and service.pending == {}


class Process:
    def __init__(self, outcome=None):
        self.outcome = outcome
        self.events = []

    async def close(self, *, deadline):
        self.events.append("close")
        return self.outcome

    async def abort(self):
        self.events.append("abort")


@pytest.mark.parametrize(
    ("drain_error", "run_hook", "outcome", "expected", "events"),
    [
        (None, True, None, (True, True), ["close"]),
        (None, True, "stop_failed", (True, False), ["close"]),
        (None, False, None, (True, True), ["abort"]),
        (ValueError("synthetic"), True, None, (False, True), ["abort"]),
    ],
    ids=["hook", "hook-failed", "no-hook", "drain-failed"],
)
async def test_running_worker_stop_reports_drain_and_stop(
    drain_error, run_hook, outcome, expected, events
):
    process = Process(outcome)
    claim = ExitStack()
    released = []
    claim.callback(released.append, True)
    watch = asyncio.create_task(asyncio.Event().wait())
    run = RunningWorker(LEASE, process, claim, watch)

    async def drain(plugin_id):
        assert plugin_id == PLUGIN
        if drain_error is not None:
            raise drain_error

    assert await run.stop(drain, run_hook=run_hook) == expected
    assert process.events == events and released == [True]
    await asyncio.sleep(0)
    assert watch.cancelled()
