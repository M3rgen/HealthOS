"""Qualified scheduler jobs and a bounded, durable SDK enqueue queue."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from apscheduler.schedulers.base import BaseScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.plugin_dispatch_errors import CancelledAfterCommit
from app.core.plugin_dispatch_port import dispatch_for, is_worker_dispatch
from app.core.plugin_sdk import CallContext
from app.core.plugin_types import OperationId
from app.db.connections import finish_database_work
from app.db.dialect import database
from app.models.plugins import PluginJobRun
from app.services import operations

from .plugin_capacity import DEFAULT_INTAKE, IntakeLimits, locked_capacity, reserve
from .plugin_runtime import PluginRuntime, PluginRuntimeError, WorkerAdmissionError


@dataclass(frozen=True)
class JobLease:
    key: str
    token: str


@dataclass(frozen=True)
class Enqueue:
    jobs: PluginJobs
    plugin_id: str

    async def enqueue(self, local_id: str, *, dedupe_key: str) -> OperationId:
        return await self.jobs.enqueue(self.plugin_id, local_id, dedupe_key=dedupe_key)


class PluginJobs:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        runtime: PluginRuntime,
        context: Callable[[str], CallContext],
        *,
        limits: IntakeLimits = DEFAULT_INTAKE,
    ):
        self.sessions, self.runtime, self.context, self.limits = sessions, runtime, context, limits
        self._running: Counter[tuple[str, str]] = Counter()
        self._scheduled: dict[str, object] = {}
        self._last_key: tuple[str, str] | None = None

    def bind(self, plugin_id: str) -> Enqueue:
        return Enqueue(self, plugin_id)

    def schedule(self, scheduler: BaseScheduler) -> None:
        """Reconcile only plugin-owned schedules after registry publication/withdrawal."""
        desired = set()
        for plugin_id, snapshot in self.runtime.snapshot().items():
            for entry in snapshot.descriptors:
                if entry.interface != "jobs":
                    continue
                local = entry.registration.local_id
                key = f"plugin:{plugin_id}:{local}"
                desired.add(key)
                if self._scheduled.get(key) is snapshot:
                    continue
                opt = entry.options
                trigger = (
                    IntervalTrigger(seconds=opt["interval_seconds"], timezone="UTC")
                    if opt["interval_seconds"] is not None
                    else CronTrigger(**opt["cron"], timezone="UTC")
                )
                scheduler.add_job(
                    self.run_scheduled,
                    trigger,
                    args=(plugin_id, local, snapshot),
                    id=key,
                    replace_existing=True,
                    max_instances=opt["max_instances"],
                    coalesce=opt["coalesce"],
                    misfire_grace_time=opt["misfire_grace_seconds"],
                )
                self._scheduled[key] = snapshot
        for key in self._scheduled.keys() - desired:
            scheduler.remove_job(key)
            del self._scheduled[key]

        pump = "plugin-core:job-queue"
        if desired and scheduler.get_job(pump) is None:
            scheduler.add_job(
                self.dispatch,
                "interval",
                seconds=2,
                id=pump,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
            )
        elif not desired and scheduler.get_job(pump) is not None:
            scheduler.remove_job(pump)

    async def run_scheduled(self, plugin_id: str, local_id: str, expected: object) -> str:
        try:
            if is_worker_dispatch(getattr(expected, "dispatch", None)):
                return await self._run_scheduled_worker(plugin_id, local_id, expected)
            await self.run(plugin_id, local_id, expected)
        except operations.plugin_process_watch.OutcomeUnknown:
            return "outcome_unknown"
        except (
            operations.plugin_process_watch.WorkerCapacity,
            operations.plugin_process_watch.WorkerUnavailable,
        ):
            return "job_unavailable"
        except Exception:
            # APScheduler otherwise logs the callback's unfiltered exception text.
            return "callback_failed"
        return "complete"

    async def _run_scheduled_worker(self, plugin_id: str, local_id: str, expected: object) -> str:
        snapshot, entry = self.runtime.descriptor(plugin_id, "jobs", local_id)
        if expected is not snapshot:
            raise PluginRuntimeError("plugin_unavailable")
        lease = await self._claim(snapshot, entry, scheduled=True)
        if lease == "busy":
            return "callback_failed"
        if isinstance(lease, str):
            return "job_unavailable"
        status = await self._run_claim(snapshot, local_id, lease)
        return {
            "pending": "job_unavailable",
            "failed": "callback_failed",
            "stale": "job_unavailable",
        }.get(status, status)

    async def dispatch(self, limit: int = 8) -> tuple[str, ...]:
        if not 1 <= limit <= 32:
            raise ValueError("invalid_dispatch_limit")
        candidates = sorted(
            (owner, entry.registration.local_id)
            for owner, snapshot in self.runtime.snapshot().items()
            for entry in snapshot.descriptors
            if entry.interface == "jobs"
        )
        previous = self._last_key
        if previous is not None:
            candidates = [k for k in candidates if k > previous] + [
                k for k in candidates if k <= previous
            ]
        batch = candidates[:limit]
        if batch:
            self._last_key = batch[-1]
        statuses = []
        for key in batch:
            try:
                statuses.append(await self.dispatch_one(*key))
            except Exception:
                statuses.append("job_unavailable")
        return tuple(statuses)

    async def run(
        self,
        plugin_id: str,
        local_id: str,
        expected: object | None = None,
        *,
        operation_id: str | None = None,
    ) -> None:
        snapshot, entry = self.runtime.descriptor(plugin_id, "jobs", local_id)
        if expected is not None and snapshot is not expected:
            raise PluginRuntimeError("plugin_unavailable")
        key = (plugin_id, local_id)
        if self._running[key] >= entry.options["max_instances"]:
            raise PluginRuntimeError("job_busy")
        self._running[key] += 1
        try:
            with self.runtime.delivery(plugin_id, "job:" + local_id, operation_id or str(uuid4())):
                async with self.runtime.admit(
                    plugin_id,
                    expected=snapshot,
                    timeout_seconds=self._timeout(entry),
                ) as admission:
                    await dispatch_for(admission.published).job(
                        entry.registration.callback,
                        self.context(plugin_id),
                        deadline=admission.deadline,
                    )
        finally:
            self._running[key] -= 1
            if not self._running[key]:
                del self._running[key]

    async def enqueue(self, plugin_id: str, local_id: str, *, dedupe_key: str) -> OperationId:
        if not isinstance(dedupe_key, str) or not 1 <= len(dedupe_key) <= 256:
            raise PluginRuntimeError("invalid_dedupe_key")
        digest = hashlib.sha256(dedupe_key.encode()).hexdigest()
        snapshot, _ = self.runtime.descriptor(plugin_id, "jobs", local_id)
        async with self.sessions.begin() as session:
            capacity = await locked_capacity(session)
            existing = await session.scalar(
                select(PluginJobRun.id).filter_by(
                    plugin_id=plugin_id, local_id=local_id, dedupe_sha256=digest
                )
            )
            if existing is not None:
                return OperationId(existing)
            if self.runtime.snapshot().get(plugin_id) is not snapshot:
                raise PluginRuntimeError("plugin_unavailable")
            if reserve(capacity, self.limits, 1):
                operation_id = str(uuid4())
                session.add(
                    PluginJobRun(
                        id=operation_id,
                        plugin_id=plugin_id,
                        local_id=local_id,
                        dedupe_sha256=digest,
                        version=snapshot.version,
                        status="pending",
                    )
                )
                return OperationId(operation_id)
        raise PluginRuntimeError("intake_capacity")

    async def dispatch_one(self, plugin_id: str, local_id: str) -> str:
        snapshot, entry = self.runtime.descriptor(plugin_id, "jobs", local_id)
        lease = await self._claim(snapshot, entry)
        if isinstance(lease, str):
            return lease
        return await self._run_claim(snapshot, local_id, lease)

    def _timeout(self, entry: operations.plugin_registry.RegisteredDescriptor) -> float:
        return min(entry.options["timeout_seconds"], self.runtime.budgets.job_seconds)

    async def _claim(
        self,
        snapshot: operations.plugin_registry.PluginRegistrations,
        entry: operations.plugin_registry.RegisteredDescriptor,
        *,
        scheduled: bool = False,
    ) -> JobLease | str:
        plugin_id, local_id = snapshot.plugin_id, entry.registration.local_id
        token = str(uuid4())
        async with self.sessions.begin() as session:
            now = await database(session).clock(session)
            active = PluginJobRun.lease_expires_at > now
            # Serialize admission to a job's max_instances across concurrent queue consumers.
            capacity = await locked_capacity(session)
            running = await session.scalars(
                select(PluginJobRun.id)
                .filter_by(plugin_id=plugin_id, local_id=local_id, status="running")
                .where(active)
                .limit(entry.options["max_instances"])
            )
            if len(running.all()) >= entry.options["max_instances"]:
                return "busy"
            expires_at = now + timedelta(seconds=self._timeout(entry) + 5)
            if scheduled:
                if self.runtime.snapshot().get(plugin_id) is not snapshot:
                    raise PluginRuntimeError("plugin_unavailable")
                if not reserve(capacity, self.limits, 1):
                    return "intake_capacity"
                key = str(uuid4())
                session.add(
                    PluginJobRun(
                        id=key,
                        plugin_id=plugin_id,
                        local_id=local_id,
                        version=snapshot.version,
                        dedupe_sha256=hashlib.sha256(("scheduled:" + key).encode()).hexdigest(),
                        status="running",
                        lease_owner=token,
                        lease_expires_at=expires_at,
                    )
                )
                return JobLease(key, token)
            row = await self._lock_due_job(session, plugin_id, local_id, now)
            if row is None:
                return "idle"
            if row.version != snapshot.version:
                row.status = "superseded"
                return "superseded"
            row.status, row.lease_owner = "running", token
            row.lease_expires_at = expires_at
            return JobLease(row.id, token)

    @staticmethod
    async def _lock_due_job(
        session: AsyncSession, plugin_id: str, local_id: str, now: datetime
    ) -> PluginJobRun | None:
        return await session.scalar(
            select(PluginJobRun)
            .filter_by(plugin_id=plugin_id, local_id=local_id)
            .where(
                PluginJobRun.status.in_(("pending", "running")),
                or_(PluginJobRun.lease_expires_at.is_(None), PluginJobRun.lease_expires_at <= now),
            )
            .order_by(PluginJobRun.created_at, PluginJobRun.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )

    async def _run_claim(
        self,
        snapshot: operations.plugin_registry.PluginRegistrations,
        local_id: str,
        lease: JobLease,
    ) -> str:
        status = "complete"
        try:
            await self.run(snapshot.plugin_id, local_id, expected=snapshot, operation_id=lease.key)
        except CancelledAfterCommit as error:
            return await finish_database_work(
                self._settle(lease, "outcome_unknown"), cancellation=error.cancellation
            )
        except operations.plugin_process_watch.OutcomeUnknown:
            # The operation ID is also the delivery origin. Quarantine this lease
            # instead of claiming it again after an unacknowledged durable effect.
            status = "outcome_unknown"
        except (
            operations.plugin_process_watch.WorkerCapacity,
            operations.plugin_process_watch.WorkerUnavailable,
            WorkerAdmissionError,
        ):
            status = "pending"
        except PluginRuntimeError as exc:
            status = (
                "pending"
                if str(exc) in {"job_busy", "runtime_capacity", "plugin_unavailable"}
                else "failed"
            )
        except Exception:
            status = "failed"
        if is_worker_dispatch(snapshot.dispatch):
            return await finish_database_work(self._settle(lease, status))
        return await self._settle(lease, status)

    async def _settle(self, lease: JobLease, status: str) -> str:
        async with self.sessions.begin() as session:
            row = await session.get(PluginJobRun, lease.key, with_for_update=True)
            if row is None or row.lease_owner != lease.token:
                return "stale"
            row.status, row.lease_owner, row.lease_expires_at = status, None, None
        return status
