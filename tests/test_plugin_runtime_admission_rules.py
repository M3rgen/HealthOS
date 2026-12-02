"""Callback admission, capacity, publication and drain rules of the plugin runtime.

The runtime only reads a snapshot of published registrations, so plain stand-ins are
enough to check every admission decision without a registry or a worker.
"""

import asyncio
from dataclasses import dataclass
from unittest.mock import patch

import pytest

from app.core.plugin_types import Budgets
from app.services.synchronization import plugin_runtime
from app.services.synchronization.plugin_runtime import (
    PluginRuntime,
    PluginRuntimeError,
    WorkerAdmissionError,
)

OWNER = "synthetic.plugin"
OTHER = "synthetic.other"


@dataclass(frozen=True)
class Registration:
    local_id: str


@dataclass(frozen=True)
class Entry:
    interface: str
    registration: Registration


@dataclass(eq=False)
class Published:
    descriptors: tuple = ()
    dispatch: object = None
    version: str = "1.0.0"


class RemoteDispatch:
    """Any dispatcher other than the in-process one counts as a worker."""


class Snapshots:
    def __init__(self, **published):
        self.published = dict(published)

    def __call__(self):
        return self.published


def _runtime(*, capacity=4, budgets=None, **published):
    snapshots = Snapshots(**({OWNER: Published()} | published))
    runtime = PluginRuntime(snapshots, capacity=capacity, budgets=budgets or Budgets())
    return runtime, snapshots


def test_runtime_needs_a_positive_capacity():
    with pytest.raises(ValueError, match="invalid_capacity"):
        PluginRuntime(dict, capacity=0)


def test_descriptor_lookup_matches_interface_and_local_id():
    entry = Entry("events", Registration("sync-completed"))
    runtime, _ = _runtime(**{OWNER: Published((Entry("routes", Registration("x")), entry))})
    published, found = runtime.descriptor(OWNER, "events", "sync-completed")
    assert found is entry
    assert published is runtime.snapshot()[OWNER]
    for owner, interface, local_id in (
        (OWNER, "events", "other"),
        (OWNER, "jobs", "sync-completed"),
        (OTHER, "events", "sync-completed"),
    ):
        with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
            runtime.descriptor(owner, interface, local_id)


async def test_admission_refuses_unknown_replaced_and_draining_plugins():
    runtime, snapshots = _runtime()
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        async with runtime.admit(OTHER):
            pass
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        async with runtime.admit(OWNER, expected=Published()):
            pass
    current = snapshots.published[OWNER]
    async with runtime.admit(OWNER, expected=current) as admission:
        assert admission.published is current
        assert runtime.in_use == 1
    assert runtime.in_use == 0


async def test_admission_fails_when_the_plugin_is_replaced_during_the_call():
    runtime, snapshots = _runtime()
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        async with runtime.admit(OWNER):
            snapshots.published[OWNER] = Published()
    assert runtime.in_use == 0


async def test_readiness_check_refuses_a_plugin_that_is_not_ready():
    runtime, _ = _runtime()
    checked = []

    async def ready(owner):
        checked.append(owner)
        return None

    runtime.ready = ready
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        async with runtime.admit(OWNER):
            pass
    assert checked == [OWNER]


async def test_readiness_check_that_replaces_the_plugin_refuses_admission():
    runtime, snapshots = _runtime()

    async def ready(owner):
        snapshots.published[owner] = Published()
        return object()

    runtime.ready = ready
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        async with runtime.admit(OWNER):
            pass


async def test_slow_readiness_of_a_worker_plugin_is_a_worker_timeout():
    runtime, _ = _runtime(**{OWNER: Published(dispatch=RemoteDispatch())})

    async def ready(owner):
        await asyncio.sleep(1)
        return object()

    runtime.ready = ready
    with pytest.raises(WorkerAdmissionError, match="callback_timeout"):
        async with runtime.admit(OWNER, timeout_seconds=0.01):
            pass


async def test_readiness_timeout_from_its_own_scope_is_not_a_callback_timeout():
    runtime, _ = _runtime()

    async def ready(owner):
        async with asyncio.timeout(0):
            await asyncio.sleep(1)

    runtime.ready = ready
    with pytest.raises(TimeoutError):
        async with runtime.admit(OWNER):
            pass


async def test_worker_admission_beyond_capacity_is_a_worker_error():
    runtime, _ = _runtime(capacity=1, **{OWNER: Published(dispatch=RemoteDispatch())})
    async with runtime.admit(OWNER):
        blocked = asyncio.create_task(_admit_once(runtime, OWNER))
        with pytest.raises(WorkerAdmissionError, match="runtime_capacity"):
            await blocked
    assert runtime.in_use == 0


async def _admit_once(runtime, owner, **options):
    async with runtime.admit(owner, **options) as admission:
        return admission


async def test_callback_overrunning_its_budget_times_out():
    runtime, _ = _runtime()
    with pytest.raises(PluginRuntimeError, match="callback_timeout"):
        await runtime.call(OWNER, asyncio.sleep, 1, timeout_seconds=0.01)
    assert runtime.in_use == 0


async def test_call_returns_the_callback_result_inside_one_credit():
    runtime, _ = _runtime()

    async def callback(value):
        return value, runtime.in_use

    assert await runtime.call(OWNER, callback, "value") == ("value", 1)


async def test_nested_admission_in_the_same_task_shares_one_credit_and_deadline():
    runtime, _ = _runtime(capacity=1)
    async with runtime.admit(OWNER, timeout_seconds=5) as outer:
        async with runtime.admit(OWNER, timeout_seconds=60) as inner:
            assert runtime.in_use == 1
            # The nested scope cannot outlive its parent.
            assert inner.deadline == outer.deadline
            assert plugin_runtime.current_admission(OWNER) is inner
        assert plugin_runtime.current_admission(OWNER) is outer
    assert plugin_runtime.current_admission(OWNER) is None


def test_negative_deadlines_are_invalid():
    with pytest.raises(ValueError, match="invalid_deadline"):
        PluginRuntime._deadline(-1)


async def test_zero_seconds_means_no_deadline():
    runtime, _ = _runtime(budgets=Budgets(callback_seconds=0, job_seconds=0))
    assert PluginRuntime._deadline(0) is None
    with pytest.raises(ValueError, match="invalid_deadline"):
        runtime._wire_deadline(None)


async def test_sending_origin_requires_the_delivering_owner_and_its_work():
    runtime, _ = _runtime()
    assert runtime.sending_origin(OWNER) is None
    with runtime.delivery(OWNER, "event:sync.completed", "key-1"):
        with pytest.raises(PluginRuntimeError, match="sender_origin_unavailable"):
            runtime.sending_origin(OWNER)
        async with runtime.admit(OWNER):
            origin = runtime.sending_origin(OWNER)
            assert (origin.owner, origin.trigger, origin.key) == (
                OWNER,
                "event:sync.completed",
                "key-1",
            )
            with pytest.raises(PluginRuntimeError, match="sender_origin_unavailable"):
                runtime.sending_origin(OTHER)
    assert not origin.open
    async with runtime.admit(OWNER):
        with pytest.raises(PluginRuntimeError, match="sender_origin_unavailable"):
            runtime.sending_origin(OWNER)


async def test_remote_work_reservation_needs_an_active_scope_and_capacity():
    runtime, _ = _runtime(capacity=2)
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        async with runtime.reserve_remote_work(OWNER):
            pass
    async with runtime.admit(OWNER):
        async with runtime.reserve_remote_work(OWNER):
            assert runtime.in_use == 2
            with pytest.raises(PluginRuntimeError, match="runtime_capacity"):
                async with runtime.reserve_remote_work(OWNER):
                    pass
        assert runtime.in_use == 1


async def test_publication_counts_against_the_plugin_write_budget():
    runtime, snapshots = _runtime(budgets=Budgets(writes_per_minute=1))
    current = snapshots.published[OWNER]

    async def append():
        return "stored"

    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        await runtime.publish(OWNER, current, append)
    async with runtime.admit(OWNER):
        with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
            await runtime.publish(OWNER, Published(), append)
        assert await runtime.publish(OWNER, current, append) == "stored"
        with pytest.raises(PluginRuntimeError, match="plugin_write_budget"):
            await runtime.publish(OWNER, current, append)


async def test_publication_waits_for_readiness():
    runtime, snapshots = _runtime()

    async def unready(owner):
        return None

    runtime.ready = unready

    async def append():
        raise AssertionError("an unready plugin must not publish")

    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        await runtime.publish(OWNER, snapshots.published[OWNER], append)


async def test_committed_publication_survives_a_later_replacement():
    runtime, snapshots = _runtime()
    current = snapshots.published[OWNER]

    async def append():
        return 1

    async with runtime.admit(OWNER):
        assert await runtime.publish(OWNER, current, append) == 1
        snapshots.published[OWNER] = Published()
    assert runtime.in_use == 0


async def test_worker_functions_run_in_a_thread_only_inside_the_owners_scope():
    runtime, _ = _runtime(capacity=2)
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        await runtime.work(OWNER).run(sum, [1, 2])
    async with runtime.admit(OWNER):
        assert await runtime.work(OWNER).run(sum, [1, 2, 3]) == 6
        with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
            await runtime.run_worker(OTHER, sum, [1])
    assert runtime.in_use == 0


async def test_worker_function_beyond_capacity_is_refused():
    runtime, _ = _runtime(capacity=1)
    async with runtime.admit(OWNER):
        with pytest.raises(PluginRuntimeError, match="runtime_capacity"):
            await runtime.run_worker(OWNER, sum, [1])


async def test_worker_function_errors_reach_the_caller():
    runtime, _ = _runtime()

    def fail():
        raise LookupError("synthetic worker failure")

    async with runtime.admit(OWNER):
        with pytest.raises(LookupError):
            await runtime.run_worker(OWNER, fail)
    assert runtime.in_use == 0


async def test_drain_cancels_running_calls_and_refuses_new_ones():
    runtime, _ = _runtime()
    entered = asyncio.Event()

    async def callback():
        entered.set()
        await asyncio.Event().wait()

    running = asyncio.create_task(runtime.call(OWNER, callback))
    await entered.wait()
    drain = asyncio.create_task(runtime.drain(OWNER))
    await asyncio.sleep(0)
    with pytest.raises(PluginRuntimeError, match="drain_failed"):
        await runtime.drain(OWNER)
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        async with runtime.admit(OWNER):
            pass
    await asyncio.wait_for(drain, 2)
    with pytest.raises(asyncio.CancelledError):
        await running
    assert runtime.in_use == 0


async def test_drain_from_inside_a_call_is_refused():
    runtime, _ = _runtime()

    async def callback():
        await runtime.drain(OWNER)

    with pytest.raises(PluginRuntimeError, match="drain_failed"):
        await runtime.call(OWNER, callback)


async def test_drain_without_cancelling_times_out_on_a_stuck_call():
    runtime, _ = _runtime(budgets=Budgets(shutdown_seconds=0))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def callback():
        entered.set()
        await release.wait()

    running = asyncio.create_task(runtime.call(OWNER, callback))
    await entered.wait()
    with pytest.raises(PluginRuntimeError, match="drain_failed"):
        await runtime.drain(OWNER, cancel=False)
    release.set()
    await running


async def test_drain_waits_for_a_worker_thread_to_finish():
    runtime, _ = _runtime()
    started = asyncio.Event()
    loop = asyncio.get_running_loop()
    gate = asyncio.Event()

    def blocking():
        loop.call_soon_threadsafe(started.set)
        asyncio.run_coroutine_threadsafe(gate.wait(), loop).result(5)
        return "finished"

    async def callback():
        return await runtime.run_worker(OWNER, blocking)

    running = asyncio.create_task(runtime.call(OWNER, callback))
    await started.wait()
    drain = asyncio.create_task(runtime.drain(OWNER))
    await asyncio.sleep(0.01)
    assert not drain.done()
    gate.set()
    await asyncio.wait_for(drain, 2)
    with pytest.raises(asyncio.CancelledError):
        await running
    assert runtime.in_use == 0


async def test_current_admission_ignores_other_plugins_and_tasks():
    runtime, _ = _runtime(**{OTHER: Published()})
    async with runtime.admit(OWNER) as admission:
        assert plugin_runtime.current_admission(OTHER) is None
        assert plugin_runtime.current_admission(OWNER) is admission

        async def elsewhere():
            return plugin_runtime.current_admission(OWNER)

        # The scope belongs to its task: a child task does not inherit the admission.
        assert await asyncio.create_task(elsewhere()) is None


async def test_current_admission_refuses_a_withdrawn_plugin():
    runtime, snapshots = _runtime()
    original = snapshots.published[OWNER]
    async with runtime.admit(OWNER):
        snapshots.published[OWNER] = Published()
        with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
            plugin_runtime.current_admission(OWNER)
        snapshots.published[OWNER] = original


async def test_expired_admission_timer_is_reported_to_the_cancelled_task():
    runtime, _ = _runtime()
    assert not plugin_runtime.admission_timer_expired()
    seen = []

    async def callback():
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            seen.append(plugin_runtime.admission_timer_expired())
            raise

    with pytest.raises(PluginRuntimeError, match="callback_timeout"):
        await runtime.call(OWNER, callback, timeout_seconds=0.01)
    assert seen == [True]


async def test_callback_owner_borrows_the_parent_credit():
    runtime, _ = _runtime(capacity=1)

    async def stream_owner():
        async with runtime.admit(OWNER):
            return runtime.in_use

    async def other_owner():
        async with runtime.admit(OTHER):
            return runtime.in_use

    async with runtime.admit(OWNER):
        borrowed = plugin_runtime.start_callback_owner(OWNER, stream_owner)
        assert await borrowed == 1
        # Another plugin cannot borrow this credit.
        unrelated = plugin_runtime.start_callback_owner(OTHER, other_owner)
        with pytest.raises(PluginRuntimeError, match="plugin_unavailable|runtime_capacity"):
            await unrelated
    assert runtime.in_use == 0


async def test_callback_owner_without_a_parent_runs_plainly():
    async def value():
        return 5

    assert await plugin_runtime.start_callback_owner(OWNER, value) == 5


async def test_closed_parent_scope_refuses_new_work():
    runtime, _ = _runtime()
    async with runtime.admit(OWNER):
        scope = plugin_runtime._current_work.get()
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        scope.check_liveness()


async def test_liveness_check_notices_an_expired_deadline_before_the_timer():
    runtime, _ = _runtime()
    loop = asyncio.get_running_loop()
    now = loop.time
    async with runtime.admit(OWNER, timeout_seconds=5):
        # Seen a second past the deadline, before the timer had a chance to fire.
        with patch.object(loop, "time", lambda: now() + 6):
            with pytest.raises(PluginRuntimeError, match="callback_timeout"):
                plugin_runtime.current_admission(OWNER)
        assert plugin_runtime.current_admission(OWNER) is not None


async def test_callback_owner_started_from_another_task_does_not_borrow():
    runtime, _ = _runtime(capacity=1)

    async def stream_owner():
        async with runtime.admit(OWNER):
            return "admitted"

    async with runtime.admit(OWNER):

        async def elsewhere():
            # The admission scope is visible here, but belongs to another task.
            return await plugin_runtime.start_callback_owner(OWNER, stream_owner)

        with pytest.raises(PluginRuntimeError, match="runtime_capacity"):
            await asyncio.create_task(elsewhere())


async def test_startup_scope_is_refused_while_draining():
    runtime, _ = _runtime()
    entered = asyncio.Event()

    async def callback():
        entered.set()
        await asyncio.Event().wait()

    running = asyncio.create_task(runtime.call(OWNER, callback))
    await entered.wait()
    drain = asyncio.create_task(runtime.drain(OWNER))
    await asyncio.sleep(0)
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        async with runtime.startup(OWNER):
            pass
    await asyncio.wait_for(drain, 2)
    await asyncio.gather(running, return_exceptions=True)


async def test_capacity_held_by_another_plugin_refuses_a_local_call():
    runtime, _ = _runtime(capacity=1, **{OTHER: Published()})
    async with runtime.admit(OTHER):
        with pytest.raises(PluginRuntimeError, match="runtime_capacity"):
            async with runtime.admit(OWNER):
                pass
        assert runtime.in_use == 1
    async with runtime.admit(OWNER):
        assert runtime.in_use == 1
