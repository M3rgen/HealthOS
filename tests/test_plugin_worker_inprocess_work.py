"""Request-fenced setup resources and managed work inside one plugin interpreter."""

import asyncio
import contextlib
import contextvars
import gc
import threading

import pytest

from app.plugin_worker_context import WorkerResources, WorkerWork

MARKER = contextvars.ContextVar("fixture_marker", default="unset")


@pytest.fixture(name="work")
def work_fixture():
    work = WorkerWork()
    try:
        yield work
    finally:
        work.close()


@contextlib.contextmanager
def tracking(work, previous=None):
    """Install request task tracking, and restore the loop before the test's loop is reused."""
    loop = asyncio.get_running_loop()
    factory = loop.get_task_factory()
    if previous is not None:
        loop.set_task_factory(previous)
    work.track_tasks()
    try:
        yield
    finally:
        loop.set_task_factory(factory)


async def test_resources_close_in_reverse_order_and_refuse_late_additions():
    closed = []
    resources = WorkerResources()

    def closer(name):
        async def close():
            closed.append(name)

        return close

    marker = object()
    assert resources.add(marker, close=closer("first")) is marker
    resources.add(None, close=closer("second"))
    await resources.close()
    assert closed == ["second", "first"]
    with pytest.raises(ValueError, match="resources_closed"):
        resources.add(object(), close=closer("late"))


async def test_work_outside_a_request_is_unavailable(work):
    with pytest.raises(ValueError, match="plugin_unavailable"):
        await work.run(lambda: None)


async def test_admitted_work_runs_in_a_thread_with_the_request_context(work):
    main = threading.get_ident()
    MARKER.set("request")
    async with work.admit():
        result = await work.run(lambda a: (a, MARKER.get(), threading.get_ident() != main), 7)
    assert result == (7, "request", True)
    with pytest.raises(ValueError, match="plugin_unavailable"):
        await work.run(lambda: None)


async def test_admitted_work_with_a_port_runs_through_the_port(work):
    calls = []

    class Port:
        async def run(self, function, *args):
            calls.append(args)
            return function(*args)

    async with work.admit(Port()):
        assert await work.run(lambda a, b: a * b, 6, 7) == 42
    assert calls == [(6, 7)]


async def test_work_after_executor_shutdown_raises_and_frees_its_slot(work):
    work.close()
    async with work.admit():
        for _ in range(5):
            with pytest.raises(RuntimeError):
                await work.run(lambda: None)


async def test_nested_admission_restores_the_outer_request(work):
    async with work.admit():
        async with work.admit():
            assert await work.run(lambda: "inner") == "inner"
        assert await work.run(lambda: "outer") == "outer"


async def test_tracked_child_tasks_are_cancelled_when_the_request_ends(work):
    with tracking(work):
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def child():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async with work.admit():
            task = asyncio.create_task(child())
            await started.wait()
        assert task.cancelled()
        assert cancelled.is_set()


async def test_tasks_created_by_a_child_belong_to_the_same_request(work):
    with tracking(work):
        grandchildren = []
        spawned = asyncio.Event()

        async def grandchild():
            await asyncio.Event().wait()

        async def child():
            grandchildren.append(asyncio.create_task(grandchild()))
            spawned.set()
            await asyncio.Event().wait()

        async with work.admit():
            task = asyncio.create_task(child())
            await spawned.wait()
        assert task.cancelled()
        assert grandchildren[0].cancelled()


async def test_task_started_after_the_request_closed_is_cancelled_at_once(work):
    with tracking(work):
        late = []

        async def child():
            try:
                await asyncio.Event().wait()
            finally:
                late.append(asyncio.create_task(asyncio.sleep(10)))

        async with work.admit():
            task = asyncio.create_task(child())
            await asyncio.sleep(0)
        assert task.cancelled()
        await asyncio.sleep(0)
        assert late[0].cancelled()


async def test_failed_child_exception_is_observed_and_does_not_escape(work):
    with tracking(work):
        loop = asyncio.get_running_loop()
        reported = []
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda loop, context: reported.append(context))
        try:

            async def child():
                raise RuntimeError("synthetic child failure")

            async with work.admit():
                task = asyncio.create_task(child())
                await asyncio.sleep(0)
            assert isinstance(task.exception(), RuntimeError)
            del task
            gc.collect()
            assert reported == []
        finally:
            loop.set_exception_handler(previous)


async def test_untracked_tasks_outside_a_request_are_left_alone(work):
    with tracking(work):
        task = asyncio.create_task(asyncio.sleep(0, result="free"))
        assert await task == "free"


async def test_task_factory_chains_to_the_previous_factory(work):
    created = []

    def previous(loop, coroutine, **kwargs):
        created.append(coroutine)
        return asyncio.Task(coroutine, loop=loop, **kwargs)

    with tracking(work, previous):
        async with work.admit():
            task = asyncio.create_task(asyncio.sleep(0, result="chained"))
            assert await task == "chained"
        assert len(created) == 1


async def test_request_cancellation_message_reaches_its_children(work):
    with tracking(work):
        messages = []

        async def child():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as exc:
                messages.append(exc.args)
                raise

        async def owner():
            async with work.admit():
                asyncio.create_task(child())
                await asyncio.Event().wait()

        task = asyncio.create_task(owner())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        task.cancel("fixture-shutdown")
        with pytest.raises(asyncio.CancelledError):
            await task
        assert messages == [("fixture-shutdown",)]


async def test_cancelled_child_work_keeps_its_slot_until_the_thread_returns(work):
    with tracking(work):
        started, release, done = threading.Event(), threading.Event(), threading.Event()

        def blocking():
            started.set()
            release.wait(5)
            done.set()

        async def child():
            await work.run(blocking)

        async with work.admit():
            task = asyncio.create_task(child())
            assert await asyncio.to_thread(started.wait, 5)
            asyncio.get_running_loop().call_later(0.01, release.set)
        # Ending the request cancelled the waiting child; the thread itself runs to completion.
        assert task.cancelled()
        assert not done.is_set()
        assert await asyncio.to_thread(done.wait, 5)
        # All four slots come back once the thread returned.
        async with work.admit():
            runs = asyncio.gather(*(work.run(lambda: 1) for _ in range(4)))
            assert await asyncio.wait_for(runs, 5) == [1, 1, 1, 1]
