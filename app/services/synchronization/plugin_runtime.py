"""Bound plugin callbacks and keep live work owned through withdrawal and drain."""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.core.plugin_dispatch_port import is_worker_dispatch
from app.core.plugin_types import DEFAULT_BUDGETS, Budgets
from app.core.request_limits import PluginWriteBudget

if TYPE_CHECKING:
    from app.services.operations import plugin_registry


class PluginRuntimeError(ValueError):
    """A value-free admission, capacity or deadline diagnostic."""


class WorkerAdmissionError(PluginRuntimeError):
    """A worker admission exhausted its host capacity or time budget."""


@dataclass(frozen=True)
class CallbackAdmission:
    published: plugin_registry.PluginRegistrations
    deadline: float


@dataclass
class WorkScope:
    runtime: PluginRuntime
    plugin_id: str
    task: asyncio.Task
    parent: WorkScope | None
    open: bool = True
    committed: bool = False
    deadline: float | None = None
    cancel_count: int = 0
    admission: CallbackAdmission | None = None
    timer: asyncio.Timeout | None = None

    def check_liveness(self) -> None:
        now = asyncio.get_running_loop().time()
        scope: WorkScope | None = self
        while scope is not None:
            if not scope.open:
                raise PluginRuntimeError("plugin_unavailable")
            if scope.task.cancelling() > scope.cancel_count:
                raise asyncio.CancelledError
            if scope.deadline is not None and now >= scope.deadline:
                raise PluginRuntimeError("callback_timeout")
            scope = scope.parent


_current_work: ContextVar[WorkScope | None] = ContextVar("plugin_work", default=None)
_callback_owner: ContextVar[tuple[WorkScope, asyncio.Task] | None] = ContextVar(
    "plugin_callback_owner", default=None
)


def current_admission(plugin_id: str) -> CallbackAdmission | None:
    scope = _current_work.get()
    if scope is None or scope.plugin_id != plugin_id or scope.task is not asyncio.current_task():
        return None
    scope.check_liveness()
    if scope.admission is not None and not scope.runtime.work_guard(plugin_id)():
        raise PluginRuntimeError("plugin_unavailable")
    return scope.admission


def admission_timer_expired() -> bool:
    scope = _current_work.get()
    if scope is None or scope.task is not asyncio.current_task():
        return False
    cancellations = scope.task.cancelling() - scope.cancel_count
    expired = 0
    while scope is not None and scope.task is asyncio.current_task():
        if scope.open and scope.timer is not None and scope.timer.expired():
            expired += 1
        scope = scope.parent
    return 0 < cancellations <= expired


def start_callback_owner[T](
    plugin_id: str, callback: Callable[[], Awaitable[T]]
) -> asyncio.Task[T]:
    """Give the stream owner a same-plugin credit for the life of its parent scope."""
    parent = _current_work.get()
    if parent is not None and parent.task is not asyncio.current_task():
        parent = None

    async def run() -> T:
        task = asyncio.current_task()
        if parent is None or parent.plugin_id != plugin_id or task is None:
            return await callback()
        parent.check_liveness()
        token = _callback_owner.set((parent, task))
        try:
            return await callback()
        finally:
            _callback_owner.reset(token)

    return asyncio.create_task(run())


@dataclass
class DeliveryOrigin:
    runtime: PluginRuntime
    owner: str
    trigger: str
    key: str
    open: bool = True


_delivery_origin: ContextVar[DeliveryOrigin | None] = ContextVar("delivery_origin", default=None)


@dataclass(frozen=True)
class ManagedWork:
    runtime: PluginRuntime
    plugin_id: str

    async def run[T](self, function: Callable[..., T], *args: Any) -> T:
        return await self.runtime.run_worker(self.plugin_id, function, *args)


class PluginRuntime:
    def __init__(
        self,
        snapshot: Callable[[], Mapping[str, plugin_registry.PluginRegistrations]],
        *,
        budgets: Budgets = DEFAULT_BUDGETS,
        capacity: int = 64,
    ):
        if capacity < 1:
            raise ValueError("invalid_capacity")
        self.snapshot, self.budgets, self.capacity = snapshot, budgets, capacity
        self.ready: Callable[[str], Awaitable[object | None]] | None = None
        self._calls: dict[str, Counter[asyncio.Task]] = defaultdict(Counter)
        self._remote_workers = 0
        self._borrowed_calls: dict[tuple[str, asyncio.Task], asyncio.Task] = {}
        self._workers: dict[str, set[asyncio.Task]] = defaultdict(set)
        self._draining: dict[str, asyncio.Event] = {}
        self._publishing: set[tuple[str, asyncio.Task]] = set()
        self.write_budget = PluginWriteBudget()

    @contextmanager
    def delivery(self, owner: str, trigger: str, key: str) -> Iterator[None]:
        origin = DeliveryOrigin(self, owner, trigger, key)
        token = _delivery_origin.set(origin)
        try:
            yield
        finally:
            origin.open = False
            _delivery_origin.reset(token)

    def sending_origin(self, owner: str) -> DeliveryOrigin | None:
        origin = _delivery_origin.get()
        work = _current_work.get()
        if work is None and origin is None:
            return None
        if (
            origin is None
            or not origin.open
            or origin.runtime is not self
            or origin.owner != owner
            or work is None
            or not work.open
            or work.runtime is not self
            or work.plugin_id != owner
        ):
            raise PluginRuntimeError("sender_origin_unavailable")
        return origin

    def descriptor(
        self, plugin_id: str, interface: str, local_id: str
    ) -> tuple[plugin_registry.PluginRegistrations, plugin_registry.RegisteredDescriptor]:
        snapshot = self.snapshot().get(plugin_id)
        if snapshot is not None:
            for entry in snapshot.descriptors:
                if entry.interface == interface and entry.registration.local_id == local_id:
                    return snapshot, entry
        raise PluginRuntimeError("plugin_unavailable")

    def work(self, plugin_id: str) -> ManagedWork:
        return ManagedWork(self, plugin_id)

    @property
    def in_use(self) -> int:
        return (
            sum(map(len, self._calls.values()))
            - len(self._borrowed_calls)
            + sum(map(len, self._workers.values()))
            + self._remote_workers
        )

    @asynccontextmanager
    async def reserve_remote_work(self, plugin_id: str) -> AsyncIterator[None]:
        if not self.work_guard(plugin_id)():
            raise PluginRuntimeError("plugin_unavailable")
        if self.in_use >= self.capacity:
            raise PluginRuntimeError("runtime_capacity")
        self._remote_workers += 1
        try:
            yield
        finally:
            self._remote_workers -= 1

    @asynccontextmanager
    async def admit(
        self,
        plugin_id: str,
        *,
        expected: object | None = None,
        timeout_seconds: float | None = None,
        readiness_scope: AbstractAsyncContextManager[None] | None = None,
    ) -> AsyncIterator[CallbackAdmission]:
        current = self.snapshot().get(plugin_id)
        if (
            current is None
            or plugin_id in self._draining
            or (expected is not None and current is not expected)
        ):
            raise PluginRuntimeError("plugin_unavailable")
        remote = is_worker_dispatch(getattr(current, "dispatch", None))
        end = self._callback_deadline(timeout_seconds) if remote else None
        wire_end = self._wire_deadline(end) if remote else None
        try:
            await self._check_ready(plugin_id, wire_end, readiness_scope)
            if self.snapshot().get(plugin_id) is not current:
                raise PluginRuntimeError("plugin_unavailable")
            if wire_end is not None and asyncio.get_running_loop().time() >= wire_end:
                raise PluginRuntimeError("callback_timeout")
            if wire_end is None:
                end = self._callback_deadline(timeout_seconds)
                wire_end = self._wire_deadline(end)
            admission = CallbackAdmission(current, wire_end)
            async with self._track(plugin_id, end, admission=admission) as scope:
                yield admission
                if not scope.committed and self.snapshot().get(plugin_id) is not current:
                    raise PluginRuntimeError("plugin_unavailable")
        except PluginRuntimeError as error:
            if remote and error.args in (("callback_timeout",), ("runtime_capacity",)):
                raise WorkerAdmissionError(*error.args) from None
            raise

    def _callback_deadline(self, seconds: float | None) -> float | None:
        return self._deadline(self.budgets.callback_seconds if seconds is None else seconds)

    def _wire_deadline(self, end: float | None) -> float:
        wire_end = end if end is not None else self._deadline(self.budgets.job_seconds)
        if wire_end is None:
            raise ValueError("invalid_deadline")
        return wire_end

    async def _check_ready(
        self,
        plugin_id: str,
        end: float | None,
        scope: AbstractAsyncContextManager[None] | None,
    ) -> None:
        if self.ready is None:
            return
        timer = asyncio.timeout_at(end)
        try:
            async with timer, scope or nullcontext():
                if await self.ready(plugin_id) is None:
                    raise PluginRuntimeError("plugin_unavailable")
        except TimeoutError:
            if timer.expired():
                raise PluginRuntimeError("callback_timeout") from None
            raise

    def startup(self, plugin_id: str):
        """Host-only private startup scope. Pass it around loader.start before publication."""
        return self._track(plugin_id, self._deadline(self.budgets.startup_seconds))

    @staticmethod
    def _deadline(seconds: float) -> float | None:
        if seconds < 0:
            raise ValueError("invalid_deadline")
        end = asyncio.get_running_loop().time() + seconds if seconds else None
        parent = _current_work.get()
        if parent is not None and parent.deadline is not None:
            return parent.deadline if end is None else min(end, parent.deadline)
        return end

    @asynccontextmanager
    async def _track(
        self, plugin_id: str, end: float | None, *, admission: CallbackAdmission | None = None
    ) -> AsyncIterator[WorkScope]:
        if plugin_id in self._draining:
            raise PluginRuntimeError("plugin_unavailable")
        task = asyncio.current_task()
        if task is None:
            raise PluginRuntimeError("plugin_unavailable")
        parent = _current_work.get()
        if parent is not None:
            parent.check_liveness()
        self._claim_callback(plugin_id, task)
        before_cancel = task.cancelling()
        # A timer in the parent task already covers an identical nested deadline.
        inherited = parent is not None and parent.task is task and parent.deadline == end
        deadline = asyncio.timeout_at(None if inherited else end)
        scope = WorkScope(
            self,
            plugin_id,
            task,
            parent,
            deadline=end,
            cancel_count=before_cancel,
            admission=admission,
            timer=deadline,
        )
        token = _current_work.set(scope)
        try:
            async with deadline:
                yield scope
            if deadline.expired():
                raise PluginRuntimeError("callback_timeout")
            if task.cancelling() > before_cancel:
                raise asyncio.CancelledError
        except TimeoutError:
            if deadline.expired():
                raise PluginRuntimeError("callback_timeout") from None
            raise
        finally:
            scope.open = False
            _current_work.reset(token)
            calls = self._calls[plugin_id]
            calls[task] -= 1
            if not calls[task]:
                del calls[task]
                self._borrowed_calls.pop((plugin_id, task), None)
            if not calls:
                del self._calls[plugin_id]
                self._scope_released(plugin_id)

    def _claim_callback(self, plugin_id: str, task: asyncio.Task) -> None:
        calls = self._calls[plugin_id]
        if not calls[task]:
            delegated = self._borrow_from(plugin_id, task)
            if delegated is not None:
                self._borrowed_calls[plugin_id, task] = delegated
            elif self.in_use >= self.capacity:
                if not calls:
                    del self._calls[plugin_id]
                raise PluginRuntimeError("runtime_capacity")
        calls[task] += 1

    def _borrow_from(self, plugin_id: str, task: asyncio.Task) -> asyncio.Task | None:
        delegate = _callback_owner.get()
        if delegate is None or delegate[1] is not task:
            return None
        source = delegate[0]
        if source.runtime is not self or source.plugin_id != plugin_id:
            return None
        source.check_liveness()
        return source.task if self._calls[plugin_id][source.task] else None

    async def call[T](
        self,
        plugin_id: str,
        callback: Callable[..., Awaitable[T]],
        *args: Any,
        expected: object | None = None,
        timeout_seconds: float | None = None,
    ) -> T:
        """Admit a host operation while retaining the caller's task and root credit."""
        async with self.admit(plugin_id, expected=expected, timeout_seconds=timeout_seconds):
            return await callback(*args)

    def work_guard(self, owner: str) -> Callable[[], bool]:
        scope = _current_work.get()
        published = (
            scope.admission.published
            if scope is not None and scope.admission is not None
            else self.snapshot().get(owner)
        )

        def active() -> bool:
            return (
                scope is not None
                and scope.open
                and scope.runtime is self
                and scope.plugin_id == owner
                and _current_work.get() is scope
                and owner not in self._draining
                and self.snapshot().get(owner) is published
            )

        return active

    async def publish[T](
        self, owner: str, expected: object, append: Callable[[], Awaitable[T]]
    ) -> T:
        scope, task = _current_work.get(), asyncio.current_task()
        active = self.work_guard(owner)
        if self.ready is not None and await self.ready(owner) is None:
            raise PluginRuntimeError("plugin_unavailable")
        if (
            scope is None
            or task is None
            or not active()
            or self.snapshot().get(owner) is not expected
        ):
            raise PluginRuntimeError("plugin_unavailable")
        scope.check_liveness()
        error, _ = self.write_budget.reserve(owner, self.budgets.writes_per_minute)
        if error is not None:
            raise PluginRuntimeError(error)
        key = (owner, task)
        self._publishing.add(key)
        try:
            result = await append()
            scope.committed = True
            return result
        finally:
            self._publishing.remove(key)
            # A nested job or route must stop after its accepted database write finishes.
            if owner in self._draining and self._calls[owner][task] > 1:
                task.cancel()

    async def run_worker[T](self, plugin_id: str, function: Callable[..., T], *args: Any) -> T:
        scope = _current_work.get()
        if (
            scope is None
            or not scope.open
            or scope.runtime is not self
            or scope.plugin_id != plugin_id
            or plugin_id in self._draining
        ):
            raise PluginRuntimeError("plugin_unavailable")
        if self.in_use >= self.capacity:
            raise PluginRuntimeError("runtime_capacity")
        worker = asyncio.create_task(asyncio.to_thread(function, *args))
        self._workers[plugin_id].add(worker)

        def finished(task: asyncio.Task) -> None:
            workers = self._workers[plugin_id]
            workers.discard(task)
            if not workers:
                del self._workers[plugin_id]
                self._scope_released(plugin_id)
            if not task.cancelled():
                task.exception()

        worker.add_done_callback(finished)
        return await asyncio.shield(worker)

    def _scope_released(self, plugin_id: str) -> None:
        if (progress := self._draining.get(plugin_id)) is not None:
            progress.set()

    async def drain(self, plugin_id: str, *, cancel: bool = True) -> None:
        calls = set(self._calls.get(plugin_id, ()))
        if asyncio.current_task() in calls or plugin_id in self._draining:
            raise PluginRuntimeError("drain_failed")
        progress = self._draining[plugin_id] = asyncio.Event()
        try:
            publishing = {task for owner, task in self._publishing if owner == plugin_id}
            publishing.update(
                parent
                for (owner, task), parent in self._borrowed_calls.items()
                if owner == plugin_id and task in publishing
            )
            if cancel:
                for task in calls - publishing:
                    task.cancel()
            async with asyncio.timeout(self.budgets.shutdown_seconds):
                while self._calls.get(plugin_id) or self._workers.get(plugin_id):
                    await progress.wait()
                    progress.clear()
        except TimeoutError:
            raise PluginRuntimeError("drain_failed") from None
        finally:
            del self._draining[plugin_id]
