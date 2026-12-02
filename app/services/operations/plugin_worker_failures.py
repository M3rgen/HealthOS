"""Persist a failed worker's fenced state without retrying its work."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from dataclasses import dataclass
from typing import cast

from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.core.plugin_types import ActivationLease, PluginStateError
from app.core.plugin_wire import WorkerCode
from app.db.plugin_commit import COMMIT_ERRORS, commit_ack_lost
from app.models.plugins import InstalledPlugin
from app.services.operations.plugin_activation_records import (
    WORKER_FAILURE_CODES,
    FailureCode,
    WorkerFailureCode,
    WorkerPublication,
)
from app.services.operations.plugin_process import SHUTDOWN_SECONDS
from app.services.operations.plugin_state import PluginStateStore
from app.services.operations.plugin_worker_loader import WorkerPlugin
from app.services.operations.plugin_worker_ownership import FailureMarker, WorkerFailureMarker

logger = logging.getLogger(__name__)
_RETRY_SECONDS = (0.1, 0.5, 2.0)
_WRITE_ERRORS = (SQLAlchemyError, *COMMIT_ERRORS)


def retryable(error: BaseException) -> bool:
    return isinstance(error, (OperationalError, InterfaceError, PoolTimeout)) or commit_ack_lost(
        error
    )


@dataclass(frozen=True)
class FailedStart:
    lease: ActivationLease
    code: FailureCode
    previous_allowed: bool


@dataclass
class RunningWorker:
    lease: ActivationLease
    worker: WorkerPlugin
    claim: ExitStack
    watch: asyncio.Task[None] | None = None

    async def stop(
        self,
        drain: Callable[[str], Awaitable[None]],
        *,
        run_hook: bool = True,
        deadline: float | None = None,
    ) -> tuple[bool, bool]:
        if self.watch is not None:
            self.watch.cancel()
        end = (
            deadline
            if deadline is not None
            else (asyncio.get_running_loop().time() + SHUTDOWN_SECONDS)
        )
        drained = True
        try:
            async with asyncio.timeout_at(end - 1):
                await drain(self.lease.plugin_id)
        except (ValueError, TimeoutError):
            drained = False
        finally:
            try:
                if run_hook and drained:
                    outcome = await self.worker.close(deadline=end)
                else:
                    await self.worker.abort()
                    outcome = None
            finally:
                self.claim.close()
        return drained, outcome is None


@dataclass(frozen=True)
class FailedWorker:
    lease: ActivationLease
    worker: WorkerPlugin
    code: WorkerFailureCode


class WorkerFailures:
    def __init__(self, state: PluginStateStore, resume_boot: Callable[[], Awaitable[None]]) -> None:
        self.state, self.resume_boot = state, resume_boot
        self.recovered: dict[str, FailureMarker] = {}
        self.pending: dict[str, FailedWorker] = {}
        self.starting: dict[str, FailedStart] = {}
        self.retrying: set[str] = set()
        self.tasks: set[asyncio.Task[None]] = set()
        self.lock = asyncio.Lock()

    def watch(
        self,
        lease: ActivationLease,
        worker: WorkerPlugin,
        withdraw: Callable[[], bool],
        cleanup: Callable[[], Awaitable[None]],
    ) -> asyncio.Task[None]:
        async def monitor() -> None:
            await worker.wait_unavailable()
            if not withdraw():
                return
            publication = WorkerPublication.from_record(lease, worker.record)
            marker = WorkerFailureMarker(publication, "worker_crashed")
            self._write_marker(marker)
            outcome = await worker.wait_closed()
            code = cast(
                WorkerFailureCode,
                outcome
                if isinstance(outcome, WorkerCode) and outcome in WORKER_FAILURE_CODES
                else WorkerCode.CRASHED,
            )
            if code != marker.code:
                self._write_marker(WorkerFailureMarker(publication, code))
            failure = FailedWorker(lease, worker, code)
            key = lease.operation_id
            self.pending[key] = failure
            self.retrying.add(key)
            try:
                await cleanup()
                await self._retry(failure)
            finally:
                self.retrying.discard(key)

        task = asyncio.create_task(monitor())
        self.tasks.add(task)
        task.add_done_callback(self.finished)
        return task

    def _write_marker(self, marker: WorkerFailureMarker) -> None:
        try:
            self.state.worker_failure_markers.write(marker)
        except (OSError, PluginStateError):
            logger.error("worker_failure_marker_write_failed")

    def _remove_marker(self, marker: FailureMarker) -> None:
        try:
            self.state.worker_failure_markers.remove(marker)
        except (OSError, PluginStateError):
            logger.error("worker_failure_marker_remove_failed")

    async def recover_markers(self) -> None:
        for marker in self.state.worker_failure_markers.read_all():
            self.recovered[marker.filename] = marker
        await self._reconcile_markers()

    async def _reconcile_markers(self) -> None:
        for key, marker in tuple(self.recovered.items()):
            try:
                await self.state.apply_worker_failure(marker)
            except _WRITE_ERRORS as error:
                if retryable(error):
                    continue
                raise
            self._remove_marker(marker)
            del self.recovered[key]

    def finished(self, task: asyncio.Task[None]) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("worker_failure_reconciliation_failed")

    async def _retry(self, failure: FailedWorker) -> None:
        key = failure.lease.operation_id
        await self.persist(failure)
        for delay in _RETRY_SECONDS:
            if key not in self.pending:
                return
            await asyncio.sleep(delay)
            await self.persist(failure)

    async def persist(self, failure: FailedWorker) -> None:
        key = failure.lease.operation_id
        async with self.lock:
            if key not in self.pending:
                return
            try:
                await self.state.fail_worker(failure.lease, failure.worker.record, failure.code)
            except _WRITE_ERRORS as error:
                if retryable(error):
                    return
                raise
            del self.pending[key]
            self._remove_marker(
                WorkerFailureMarker(
                    WorkerPublication.from_record(failure.lease, failure.worker.record),
                    failure.code,
                )
            )

    async def finish_start(self, failure: FailedStart) -> bool | None:
        """Retry only the terminal write. A missing result leaves it for maintenance."""
        for delay in (0, *_RETRY_SECONDS):
            if delay:
                await asyncio.sleep(delay)
            try:
                return await self._settle_start(failure)
            except _WRITE_ERRORS as error:
                if not retryable(error):
                    raise
        self.starting[failure.lease.operation_id] = failure
        return None

    async def _settle_start(self, failure: FailedStart) -> bool:
        lease = failure.lease
        try:
            if failure.previous_allowed:
                return await self.state.restore_previous(lease, failure.code)
            await self.state.finish_failure(lease, failure.code)
        except PluginStateError as error:
            if str(error) != "stale_activation_owner":
                raise
            # A lost COMMIT acknowledgement may leave an already-finalized operation.
            status = await self.state.status(lease.operation_id)
            if status is None or status["status"] not in {"failed", "cancelled"}:
                raise
            async with self.state.sessions() as session:
                plugin = await session.get(InstalledPlugin, lease.plugin_id)
                return bool(
                    failure.previous_allowed
                    and plugin is not None
                    and plugin.operation_id == lease.operation_id
                    and plugin.state == "pending_restart"
                )
        return False

    async def reconcile(self) -> None:
        await self._reconcile()
        await self.resume_boot()

    async def _reconcile(self, *, retry_active: bool = False) -> None:
        await self._reconcile_markers()
        for key, failure in tuple(self.pending.items()):
            if retry_active or key not in self.retrying:
                await self.persist(failure)
        for key, failure in tuple(self.starting.items()):
            try:
                await self._settle_start(failure)
            except _WRITE_ERRORS as error:
                if retryable(error):
                    continue
                raise
            except PluginStateError as error:
                if str(error) != "stale_activation_owner":
                    raise
            del self.starting[key]

    async def close(self, deadline: float) -> None:
        tasks = tuple(self.tasks)
        try:
            await self._last_write(deadline)
        finally:
            if tasks:
                _, pending = await asyncio.wait(
                    tasks, timeout=max(0, deadline - asyncio.get_running_loop().time())
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        if tasks:
            await self._last_write(deadline)

    async def _last_write(self, deadline: float) -> None:
        if asyncio.get_running_loop().time() >= deadline:
            return
        try:
            async with asyncio.timeout_at(deadline):
                await self._reconcile(retry_active=True)
        except TimeoutError:
            logger.warning("worker_failure_reconciliation_deadline")
