"""Resources and managed threads owned by a single plugin interpreter."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from typing import Any

from app.core.plugin_sdk import ManagedWork


class WorkerResources:
    def __init__(self) -> None:
        self._stack = AsyncExitStack()
        self._closed = False

    def add[T](self, resource: T, *, close: Callable[[], Awaitable[None]]) -> T:
        if self._closed:
            raise ValueError("resources_closed")
        self._stack.push_async_callback(close)
        return resource

    async def close(self) -> None:
        self._closed = True
        await self._stack.aclose()


@dataclass
class _WorkScope:
    port: ManagedWork | None
    open: bool = True
    jobs: set[asyncio.Task] = field(default_factory=set)
    children: set[asyncio.Future] = field(default_factory=set)


class WorkerWork:
    """Fence every use of the setup work object to the current request."""

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="plugin-work")
        self._active = ContextVar[_WorkScope | None]("plugin_worker_work", default=None)
        self._owners: dict[asyncio.Future, _WorkScope] = {}
        self._slots = asyncio.Semaphore(4)

    def _scope(self) -> _WorkScope | None:
        task = asyncio.current_task()
        if task is not None and task in self._owners:
            return self._owners[task]
        return self._active.get()

    def track_tasks(self) -> None:
        loop = asyncio.get_running_loop()
        previous = loop.get_task_factory()

        def create(
            loop: asyncio.AbstractEventLoop, coroutine: Coroutine, **kwargs: Any
        ) -> asyncio.Future:
            scope = self._scope()
            task = (
                asyncio.Task(coroutine, loop=loop, **kwargs)
                if previous is None
                else previous(loop, coroutine, **kwargs)
            )
            if scope is not None:
                self._owners[task] = scope
                scope.children.add(task)
                task.add_done_callback(scope.children.discard)
                task.add_done_callback(self._owners.pop)
                task.add_done_callback(self._observe)
                if not scope.open:
                    task.cancel()
            return task

        loop.set_task_factory(create)

    @staticmethod
    def _observe(task: asyncio.Future) -> None:
        if not task.cancelled():
            task.exception()

    @asynccontextmanager
    async def admit(self, port: ManagedWork | None = None) -> AsyncIterator[None]:
        scope = _WorkScope(port)
        token = self._active.set(scope)
        task = asyncio.current_task()
        previous = self._owners.get(task) if task is not None else None
        if task is not None:
            self._owners[task] = scope
        cancel_message = None
        try:
            yield
        except asyncio.CancelledError as exc:
            cancel_message = exc.args[0] if exc.args else None
            raise
        finally:
            scope.open = False
            self._active.reset(token)
            if task is not None:
                if previous is None:
                    del self._owners[task]
                else:
                    self._owners[task] = previous
            await self._join(scope, cancel_message)

    @staticmethod
    async def _join(scope: _WorkScope, cancel_message: object) -> None:
        cancellation: asyncio.CancelledError | None = None
        while jobs := scope.jobs | scope.children:
            for job in jobs:
                if not job.done() and (not isinstance(job, asyncio.Task) or not job.cancelling()):
                    job.cancel(cancel_message)
            settled = asyncio.gather(*jobs, return_exceptions=True)
            while not settled.done():
                try:
                    await asyncio.shield(settled)
                except asyncio.CancelledError as exc:
                    cancellation = exc
            scope.children.difference_update(jobs)
        if cancellation is not None:
            raise cancellation

    async def run[T](self, function: Callable[..., T], *args: object) -> T:
        scope = self._scope()
        owner = asyncio.current_task()
        if scope is None or not scope.open or owner is None:
            raise ValueError("plugin_unavailable")
        scope.jobs.add(owner)
        try:
            if scope.port is not None:
                return await scope.port.run(function, *args)
            return await self._local(scope, function, *args)
        finally:
            scope.jobs.remove(owner)

    async def _local[T](self, scope: _WorkScope, function: Callable[..., T], *args: object) -> T:
        await self._slots.acquire()
        if not scope.open:
            self._slots.release()
            raise ValueError("plugin_unavailable")
        context = copy_context()

        def in_context() -> T:
            return context.run(function, *args)

        try:
            job = asyncio.get_running_loop().run_in_executor(self._executor, in_context)
        except (RuntimeError, TypeError):
            self._slots.release()
            raise
        job.add_done_callback(self._finished)
        return await asyncio.shield(job)

    def _finished(self, job: asyncio.Future) -> None:
        self._slots.release()
        if not job.cancelled():
            job.exception()

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
