"""Attach one published generation of source readers to each HTTP request or Umay read."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING, Literal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core import plugin_sdk as sdk
from app.core.config import Settings
from app.core.plugin_dispatch_errors import RequiredReaderFailed
from app.core.plugin_dispatch_port import Dispatch, ReaderSlot, dispatch_for, is_worker_dispatch
from app.core.plugin_sdk_protocol import CheckoutUnavailable
from app.core.plugin_wire import ReplyCode, WorkerCode
from app.db.dialect import first_plugin_checkout
from app.db.plugin_connection_credits import connection_credits
from app.schemas.reader_coverage import ReaderFailure
from app.services import operations, readers
from app.services.identities import Policy
from app.services.readers import Archives, BoundReader, PluginReaders

if TYPE_CHECKING:
    from app.services.operations.plugin_registry import PluginRegistrations, RegisteredDescriptor
    from app.services.synchronization.plugin_runtime import PluginRuntime


@dataclass(frozen=True)
class ReadSnapshot:
    plugins: PluginReaders
    aliases: frozenset[str]
    generation: object

    async def source_status(
        self, owner: str, window: sdk.ReadWindow
    ) -> Literal["off", "ok"] | None:
        owned = PluginReaders([r for r in self.plugins.readers if r.binding.plugin_id == owner])
        statuses = await owned.status(window)
        return ("ok" if any(item.available for item in statuses) else "off") if statuses else None


CORE = ReadSnapshot(PluginReaders(()), frozenset(), None)
_current: ContextVar[Callable[[], ReadSnapshot]] = ContextVar("read_snapshot", default=lambda: CORE)


def archive_window(now: datetime | None = None) -> sdk.ReadWindow:
    """Source inventory describes every archived device, including inactive devices."""
    return sdk.ReadWindow(datetime.min.replace(tzinfo=UTC), now or datetime.now(UTC))


def current_readers() -> ReadSnapshot:
    return _current.get()()


def read_policy(settings: Settings | None) -> Policy:
    return Policy.from_settings(settings)


@dataclass(frozen=True)
class ArchiveSelection:
    archives: Archives
    snapshot: ReadSnapshot

    @classmethod
    def capture(cls, requested: Archives | None, defaults: Archives) -> ArchiveSelection:
        if requested is None:
            return cls(defaults, current_readers())
        return cls(requested, CORE)

    async def required_daily(
        self, window: sdk.ReadWindow, *, caller: str | None, deadline: float | None = None
    ) -> list[readers.plugin_reading.BoundDailyRead]:
        if deadline is not None:
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            # Leave the caller time to receive the error and finish if a reader must be reaped.
            deadline -= min(operations.plugin_process_watch.CANCEL_GRACE, remaining / 2)
        token = _health_scope.set(_HealthReaderScope(deadline))
        try:
            return await self.snapshot.plugins.daily_observations(
                window, require_all=True, caller=caller
            )
        finally:
            _health_scope.reset(token)

    async def prefetch(
        self, *queries: tuple[ReaderSlot, sdk.ReadWindow], capture_daily_completion: bool = False
    ) -> ArchiveSelection:
        plugins = await self.snapshot.plugins.prefetch(
            *queries, capture_daily_completion=capture_daily_completion
        )
        return replace(self, snapshot=replace(self.snapshot, plugins=plugins))


@contextmanager
def read_scope() -> Iterator[ReadSnapshot]:
    """Keep one generation for a health tool call in a long-lived WebSocket."""
    snapshot = current_readers()
    token = _current.set(lambda: snapshot)
    try:
        yield snapshot
    finally:
        _current.reset(token)


type ReaderReadiness = Callable[[str], Awaitable[object | None]]


class ActiveReaderHost:
    def __init__(
        self,
        runtime: PluginRuntime,
        context: Callable[[str], sdk.CallContext],
        *,
        verify_release: ReaderReadiness | None = None,
        sessions: async_sessionmaker[AsyncSession] | None = None,
    ):
        self.runtime, self.context, self.verify_release = runtime, context, verify_release
        self.sessions = sessions
        self._published: Mapping[str, PluginRegistrations] | None = None
        self._generation = object()
        self._lock = Lock()

    def snapshot(self) -> ReadSnapshot:
        published = self.runtime.snapshot()
        if not published:
            return CORE
        with self._lock:
            if published is not self._published:
                self._published, self._generation = published, object()
            generation = self._generation
        aliases: set[str] = set()
        bound_readers = []
        request_budget = _request_budget.get()
        budget = (
            request_budget[1]
            if request_budget is not None and request_budget[0] is self
            else _ReadBudget(self.runtime.budgets.callback_seconds)
        )
        for owner, plugin in sorted(published.items()):
            admission = _ReaderAdmission(
                self.runtime, plugin, budget, self.verify_release, self.sessions
            )
            for entry in plugin.descriptors:
                if entry.binding is not None and entry.registration.legacy_alias:
                    aliases.add(entry.registration.legacy_alias)
                if entry.interface == "readers":
                    bound_readers.append(self._bind(owner, entry, admission))
        return ReadSnapshot(PluginReaders(bound_readers), frozenset(aliases), generation)

    def _bind(
        self, owner: str, entry: RegisteredDescriptor, admission: _ReaderAdmission
    ) -> BoundReader:
        if entry.binding is None:
            raise ValueError("reader_binding_missing")
        options = entry.options
        digest = admission.published.archive_sha256
        verified = (
            readers.health_evidence.VerifiedDailyReader(
                entry.binding, entry.registration.local_id, digest
            )
            if digest is not None and options.get("daily") is not None
            else None
        )
        return BoundReader(
            entry.binding,
            self.context(owner),
            sdk.ArchiveReaders(
                entry.registration.local_id,
                options.get("heart_rate"),
                options.get("workouts"),
                options.get("daily"),
                options.get("archive_bounds"),
            ),
            options.get("devices"),
            options.get("availability"),
            options.get("duplicate_policy"),
            options.get("source_match"),
            options.get("merge_devices"),
            admission=admission,
            daily_metrics=options.get("daily_metrics"),
            verified_daily=verified,
        )


@dataclass
class _ReadBudget:
    callback_seconds: float
    end: float | None = None
    unavailable: dict[str, ReaderFailure] = field(default_factory=dict)

    def deadline(self) -> float:
        if self.end is None:
            seconds = min(1.0, self.callback_seconds or 1.0)
            self.end = asyncio.get_running_loop().time() + seconds
        health = _health_scope.get()
        return (
            min(self.end, health.deadline) if health and health.deadline is not None else self.end
        )


@dataclass
class _HealthReaderScope:
    deadline: float | None
    unavailable: dict[str, ReaderFailure] = field(default_factory=dict)


_health_scope: ContextVar[_HealthReaderScope | None] = ContextVar(
    "health_reader_scope", default=None
)
_request_budget: ContextVar[tuple[ActiveReaderHost, _ReadBudget] | None] = ContextVar(
    "reader_request_budget", default=None
)


def requires_daily_observation() -> bool:
    return _health_scope.get() is not None


class _ReleaseCheckError(ValueError):
    """The installed release could not be confirmed before the next reader call."""


@dataclass(frozen=True)
class _ReaderAdmission:
    runtime: PluginRuntime
    published: PluginRegistrations
    budget: _ReadBudget
    verify_release: ReaderReadiness | None
    sessions: async_sessionmaker[AsyncSession] | None

    @property
    def dispatch(self) -> Dispatch:
        return dispatch_for(self.published)

    @property
    def remote(self) -> bool:
        return is_worker_dispatch(self.published.dispatch)

    @property
    def available(self) -> bool:
        if self.failure is not None:
            return False
        owner = self.published.plugin_id
        if self.remote and self.runtime.snapshot().get(owner) is not self.published:
            self._failures.setdefault(owner, "unavailable")
            return False
        return True

    @property
    def failure(self) -> ReaderFailure | None:
        return self._failures.get(self.published.plugin_id) if self.remote else None

    @property
    def _failures(self) -> dict[str, ReaderFailure]:
        # Each health read observes its own response; successive reads share only the deadline.
        health = _health_scope.get()
        return health.unavailable if health else self.budget.unavailable

    async def invoke[T](
        self, operation: readers.plugin_reading.ReaderOperation[T], *, policy: bool
    ) -> T | readers.plugin_reading.ReadSkipped:
        owner = self.published.plugin_id
        end = self.budget.deadline()
        if requires_daily_observation():
            try:
                if self.remote:
                    return await self._bounded_call(operation, end)
                return await self._local_health_call(operation, end)
            except (RequiredReaderFailed, sdk.HealthReadError):
                self._failures.setdefault(owner, "unavailable")
                return readers.plugin_reading.ReadSkipped.CALL
        if self.remote:
            return await self._bounded_call(operation, end)
        if policy:
            if self.runtime.snapshot().get(owner) is not self.published:
                raise ValueError("plugin_unavailable")
            return await operation(deadline=end)
        async with self.runtime.admit(owner, expected=self.published):
            return await operation(deadline=end)

    async def _local_health_call[T](
        self, operation: readers.plugin_reading.ReaderOperation[T], end: float
    ) -> T | readers.plugin_reading.ReadSkipped:
        timer = asyncio.timeout_at(end)
        try:
            async with timer:
                result = await self._bounded_call(operation, end)
                if asyncio.get_running_loop().time() < end:
                    return result
        except TimeoutError:
            if not timer.expired():
                raise
        return readers.plugin_reading.ReadSkipped.CALL

    @asynccontextmanager
    async def _readiness_checkout(self, deadline: float) -> AsyncIterator[None]:
        if not requires_daily_observation() or self.sessions is None:
            yield
            return
        credits = connection_credits(self.sessions)
        try:
            async with (
                credits.take(deadline, independent=True) as checkout,
                first_plugin_checkout(self.sessions.kw.get("bind"), checkout),
            ):
                yield
        except CheckoutUnavailable:
            raise _ReleaseCheckError("callback_timeout") from None

    async def recheck(self, deadline: float) -> None:
        # Each additional CALL needs a fresh release check under the same reader deadline.
        if self.verify_release is None:
            return
        timer = asyncio.timeout_at(deadline)
        try:
            async with timer, self._readiness_checkout(deadline):
                if (
                    await self.verify_release(self.published.plugin_id) is None
                    or not self.available
                ):
                    raise _ReleaseCheckError("plugin_unavailable")
        except TimeoutError:
            if timer.expired():
                raise _ReleaseCheckError("callback_timeout") from None
            raise
        if asyncio.get_running_loop().time() >= deadline:
            raise _ReleaseCheckError("callback_timeout")

    async def _bounded_call[T](
        self, operation: readers.plugin_reading.ReaderOperation[T], end: float
    ) -> T | readers.plugin_reading.ReadSkipped:
        owner = self.published.plugin_id
        loop = asyncio.get_running_loop()
        if not self.available:
            return readers.plugin_reading.ReadSkipped.CALL
        if loop.time() >= end:
            self._failures[owner] = "timeout"
            return readers.plugin_reading.ReadSkipped.CALL
        reason: ReaderFailure = "unavailable"
        admitted = finished = False
        admission_timeout = asyncio.timeout_at(end)
        try:
            async with AsyncExitStack() as stack:
                async with admission_timeout:
                    admission = await stack.enter_async_context(
                        self.runtime.admit(
                            owner,
                            expected=self.published,
                            readiness_scope=self._readiness_checkout(end),
                        )
                    )
                end = min(end, admission.deadline)
                if loop.time() < end and self.available:
                    admitted = True
                    result = await operation(deadline=end)
                    finished = True
                    if self.available:
                        return result
                if loop.time() >= end:
                    reason = "timeout"
        except operations.plugin_worker_outcome.OutcomeUnknown:
            raise
        except operations.plugin_process_watch.WorkerCapacity as error:
            if error.code is not ReplyCode.RUNTIME_CAPACITY and not (
                _health_scope.get() is not None
                and error.code in (ReplyCode.TRANSACTION_BUSY, ReplyCode.RECURSIVE_CALL)
            ):
                raise
            reason = "capacity"
        except operations.plugin_process_watch.WorkerUnavailable as error:
            reason = "timeout" if error.code is WorkerCode.TIMEOUT else "unavailable"
        except TimeoutError:
            if not admission_timeout.expired():
                raise
            reason = "timeout"
        except ValueError as error:
            # A shorter runtime timer can expire while the dispatcher waits for reap.
            reaping = error.args == ("callback_timeout",) and loop.time() >= end
            admission_rejected = (not admitted or finished) and error.args in (
                ("plugin_unavailable",),
                ("runtime_capacity",),
                ("callback_timeout",),
            )
            if not (reaping or admission_rejected or isinstance(error, _ReleaseCheckError)):
                raise
            if error.args == ("runtime_capacity",):
                reason = "capacity"
            elif error.args == ("callback_timeout",):
                reason = "timeout"
        self._failures.setdefault(owner, reason)
        return readers.plugin_reading.ReadSkipped.CALL


class ReadSnapshotMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        host = getattr(scope.get("app"), "state", None)
        active: ActiveReaderHost | None = getattr(host, "plugin_readers", None)
        if active is None or scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        cached: ReadSnapshot | None = None

        def snapshot() -> ReadSnapshot:
            nonlocal cached
            if cached is None:
                cached = active.snapshot()
            return cached

        # A WebSocket carries many tool calls. Each tool's dashboard or devices read takes
        # its own snapshot; an HTTP request shares a single generation across service calls.
        token = _current.set(active.snapshot if scope["type"] == "websocket" else snapshot)
        budget = (
            (active, _ReadBudget(active.runtime.budgets.callback_seconds))
            if scope["type"] == "http"
            else None
        )
        budget_token = _request_budget.set(budget)
        try:
            await self.app(scope, receive, send)
        finally:
            _request_budget.reset(budget_token)
            _current.reset(token)
