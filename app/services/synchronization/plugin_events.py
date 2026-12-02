"""Commit sync summaries with their producer and dispatch durable subscriber receipts."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import cast
from uuid import UUID, uuid4

from apscheduler.schedulers.base import BaseScheduler
from sqlalchemy import or_, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.ingestion_stats import StoreStats
from app.core.plugin_dispatch_errors import CancelledAfterCommit
from app.core.plugin_dispatch_port import dispatch_for, is_worker_dispatch
from app.core.plugin_sdk import CallContext
from app.core.plugin_types import ReadWindow, SyncEvent
from app.db.connections import finish_database_work
from app.db.dialect import database
from app.db.postgres import LOCK_NOT_AVAILABLE, sqlstate
from app.models.plugins import (
    InstalledPlugin,
    PluginEventCursor,
    PluginEventDelivery,
    PluginEventOutbox,
)
from app.services import operations

from .plugin_capacity import (
    DEFAULT_INTAKE,
    IntakeLimits,
    admitted_capacity,
    locked_capacity,
    reserve,
)
from .plugin_runtime import PluginRuntime, PluginRuntimeError

COUNT_FIELDS = frozenset(StoreStats.__dataclass_fields__) | {
    "records",
    "rows",
    "files",
    "new",
    "skipped",
    "invalid",
}
SUBSCRIBER = "sync-completed"
logger = logging.getLogger(__name__)


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def validate(event: SyncEvent) -> None:
    if (
        str(UUID(event.id)) != event.id
        or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,127}", event.source)
        or event.window.start.utcoffset() is None
        or event.window.stop.utcoffset() is None
        or event.window.start >= event.window.stop
        or event.counts.keys() - COUNT_FIELDS
        or any(type(v) is not int or not 0 <= v < 2**63 for v in event.counts.values())
    ):
        raise ValueError("invalid_sync_summary")


class PluginEvents:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        runtime: PluginRuntime,
        context: Callable[[str], CallContext],
        *,
        limits: IntakeLimits = DEFAULT_INTAKE,
    ):
        self.sessions, self.runtime, self.context, self.limits = sessions, runtime, context, limits

        self._last_owner: str | None = None

    async def schedule(self, scheduler: BaseScheduler) -> dict[str, str]:
        """Reconcile published subscriptions and keep one bounded delivery pump."""
        owners = self.active_subscribers()
        job = "plugin-core:event-deliveries"
        if owners and scheduler.get_job(job) is None:
            scheduler.add_job(
                self.dispatch,
                "interval",
                seconds=2,
                id=job,
                coalesce=True,
                max_instances=1,
                misfire_grace_time=60,
            )
        elif not owners and scheduler.get_job(job) is not None:
            scheduler.remove_job(job)

        outcomes = {}
        for owner in owners:
            try:
                await self.subscribe(owner)
            except PluginRuntimeError as error:
                outcomes[owner] = str(error)
            except Exception:
                outcomes[owner] = "event_unavailable"
            else:
                outcomes[owner] = "subscribed"
        return outcomes

    async def has_retained_subscribers(self) -> bool:
        async with self.sessions() as session:
            return await session.scalar(select(PluginEventCursor.plugin_id).limit(1)) is not None

    def active_subscribers(self) -> list[str]:
        return sorted(
            owner
            for owner, snapshot in self.runtime.snapshot().items()
            if any(entry.interface == "events" for entry in snapshot.descriptors)
        )

    async def dispatch(self, limit: int = 8) -> tuple[str, ...]:
        if not 1 <= limit <= 32:
            raise ValueError("invalid_dispatch_limit")
        owners = self.active_subscribers()
        previous = self._last_owner
        if previous is not None:
            owners = [key for key in owners if key > previous] + [
                key for key in owners if key <= previous
            ]
        batch = owners[:limit]
        if batch:
            self._last_owner = batch[-1]
        statuses = []
        for owner in batch:
            try:
                statuses.append(await self.dispatch_one(owner))
            except Exception:
                statuses.append("event_unavailable")
        return tuple(statuses)

    async def subscribe(self, plugin_id: str) -> None:
        """Remember a published subscription across disabled periods and process restarts."""
        snapshot, _ = self.runtime.descriptor(plugin_id, "events", SUBSCRIBER)
        async with self.sessions.begin() as session:
            capacity = await locked_capacity(session)
            cursor = await session.get(PluginEventCursor, (plugin_id, SUBSCRIBER))
            if cursor is not None:
                cursor.version = snapshot.version
                return
            owners = await session.scalars(
                select(PluginEventCursor.plugin_id).limit(self.limits.subscribers)
            )
            if len(owners.all()) >= self.limits.subscribers or not reserve(
                capacity, self.limits, 1
            ):
                capacity.status = "capacity"
            else:
                session.add(
                    PluginEventCursor(
                        plugin_id=plugin_id, subscriber=SUBSCRIBER, version=snapshot.version
                    )
                )
                return
        raise PluginRuntimeError("intake_capacity")

    async def record(self, session: AsyncSession, event: SyncEvent) -> str:
        """Called inside the successful sync outcome transaction, before its commit."""
        try:
            validate(event)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 0.5
            while True:
                try:
                    status = await self._record(session, event)
                    break
                except DBAPIError as exc:
                    if sqlstate(exc) != LOCK_NOT_AVAILABLE or loop.time() >= deadline:
                        raise
                    # A concurrent short core transaction may confirm the same stable ID.
                    await asyncio.sleep(0.02)
        except Exception:
            # Optional intake failures roll back only the savepoint.
            status = "event_unavailable"
        if status in {"capacity", "identity_conflict", "event_unavailable"}:
            logger.warning(
                "Plugin sync event intake declined",
                extra={"event": "PLUGIN_SYNC_EVENT_DECLINED", "error_code": status},
            )
        return status

    async def _record(self, session: AsyncSession, event: SyncEvent) -> str:
        async with session.begin_nested():
            capacity = await admitted_capacity(session)
            if capacity is None:
                # A first subscription may still be committing. Its cursor becomes
                # eligible for later outcomes only after its reservation is visible.
                return "no_subscribers"
            old = await session.get(PluginEventOutbox, event.id)
            if old is not None:
                same = (
                    old.source,
                    utc(old.window_start),
                    utc(old.window_stop),
                    old.counts,
                ) == (event.source, event.window.start, event.window.stop, dict(event.counts))
                return "duplicate" if same else "identity_conflict"
            subscribers = (
                await session.execute(
                    select(PluginEventCursor, InstalledPlugin.enabled)
                    .join(InstalledPlugin, InstalledPlugin.id == PluginEventCursor.plugin_id)
                    .where(
                        InstalledPlugin.state != "removed",
                        InstalledPlugin.current_version == PluginEventCursor.version,
                    )
                    .order_by(PluginEventCursor.plugin_id)
                    .limit(self.limits.subscribers + 1)
                )
            ).all()
            if not subscribers:
                return "no_subscribers"
            if len(subscribers) > self.limits.subscribers:
                capacity.status = "capacity"
                return "capacity"
            if not reserve(
                capacity, self.limits, 1 + sum(bool(enabled) for _, enabled in subscribers)
            ):
                return "capacity"
            session.add(
                PluginEventOutbox(
                    id=event.id,
                    source=event.source,
                    window_start=event.window.start,
                    window_stop=event.window.stop,
                    counts=dict(event.counts),
                )
            )
            await session.flush()
            for cursor, enabled in subscribers:
                if enabled:
                    session.add(
                        PluginEventDelivery(
                            event_id=event.id,
                            plugin_id=cursor.plugin_id,
                            subscriber=cursor.subscriber,
                            status="pending",
                        )
                    )
                else:
                    # Concurrent dispatch may also skip an older accepted receipt.
                    await session.execute(
                        update(PluginEventCursor)
                        .filter_by(plugin_id=cursor.plugin_id, subscriber=cursor.subscriber)
                        .values(skipped=PluginEventCursor.skipped + 1, last_skipped_id=event.id)
                    )
        return "accepted"

    async def reconcile_disabled(self) -> None:
        """Settle expired or pending receipts with the existing disabled-cursor rule."""
        async with self.sessions() as session:
            now = await database(session).clock(session)
            owners = list(
                await session.scalars(
                    select(PluginEventDelivery.plugin_id)
                    .join(InstalledPlugin, InstalledPlugin.id == PluginEventDelivery.plugin_id)
                    .where(
                        InstalledPlugin.state.in_(("disabled", "failed")),
                        PluginEventDelivery.subscriber == SUBSCRIBER,
                        PluginEventDelivery.status.in_(("pending", "running")),
                        or_(
                            PluginEventDelivery.lease_expires_at.is_(None),
                            PluginEventDelivery.lease_expires_at <= now,
                        ),
                    )
                    .distinct()
                    .order_by(PluginEventDelivery.plugin_id)
                    .limit(8)
                )
            )
        for owner in owners:
            await self._claim(owner, disabled_only=True)

    async def _claim(self, plugin_id: str, *, disabled_only: bool = False):
        async with self.sessions.begin() as session:
            now = utc(await database(session).clock(session))
            row = await session.scalar(
                select(PluginEventDelivery)
                .join(PluginEventOutbox)
                .where(
                    PluginEventDelivery.plugin_id == plugin_id,
                    PluginEventDelivery.subscriber == SUBSCRIBER,
                    PluginEventDelivery.status.in_(("pending", "running")),
                    or_(
                        PluginEventDelivery.lease_expires_at.is_(None),
                        PluginEventDelivery.lease_expires_at <= now,
                    ),
                )
                .order_by(PluginEventOutbox.created_at, PluginEventDelivery.event_id)
                .limit(1)
                .with_for_update(skip_locked=True, of=PluginEventDelivery)
            )
            if row is None:
                return None
            plugin = await session.get(InstalledPlugin, plugin_id)
            event = await session.get(PluginEventOutbox, row.event_id)
            if plugin is None or event is None:
                raise PluginRuntimeError("event_unavailable")
            if disabled_only and (plugin.enabled or plugin.state not in {"disabled", "failed"}):
                return None
            if not plugin.enabled:
                cursor = await session.get(
                    PluginEventCursor, (plugin_id, SUBSCRIBER), with_for_update=True
                )
                if cursor is not None:
                    cursor.skipped += 1
                    previous = (
                        await session.get(PluginEventOutbox, cursor.last_skipped_id)
                        if cursor.last_skipped_id
                        else None
                    )
                    if previous is None or (event.created_at, event.id) > (
                        previous.created_at,
                        previous.id,
                    ):
                        cursor.last_skipped_id = row.event_id
                row.status, row.lease_owner, row.lease_expires_at = "skipped", None, None
                return None
            token = str(uuid4())
            row.status, row.lease_owner, row.attempts = "running", token, row.attempts + 1
            row.lease_expires_at = now + timedelta(
                seconds=self.runtime.budgets.callback_seconds + 5
            )
            return token, SyncEvent(
                event.id,
                event.source,
                ReadWindow(utc(event.window_start), utc(event.window_stop)),
                MappingProxyType(dict(event.counts)),
            )

    async def dispatch_one(self, plugin_id: str) -> str:
        claim = await self._claim(plugin_id)
        if claim is None:
            return "idle"
        token, event = claim
        error_code = None
        remote = False
        try:
            snapshot, entry = self.runtime.descriptor(plugin_id, "events", SUBSCRIBER)
            remote = is_worker_dispatch(snapshot.dispatch)
            with self.runtime.delivery(plugin_id, "event:sync.completed", event.id):
                local_context = None if remote else self.context(plugin_id)
                async with self.runtime.admit(plugin_id, expected=snapshot) as admission:
                    await dispatch_for(admission.published).event(
                        entry.registration.callback,
                        self.context(plugin_id) if remote else cast(CallContext, local_context),
                        event,
                        deadline=admission.deadline,
                    )
        except CancelledAfterCommit as error:
            return await finish_database_work(
                self._settle(plugin_id, event.id, token, "outcome_unknown"),
                cancellation=error.cancellation,
            )
        except operations.plugin_process_watch.OutcomeUnknown:
            error_code = "outcome_unknown"
        except operations.plugin_process_watch.WorkerCapacity as exc:
            error_code = exc.code.value
        except operations.plugin_process_watch.WorkerUnavailable as exc:
            error_code = exc.code.value
        except Exception:
            error_code = "callback_failed"
        if remote:
            return await finish_database_work(self._settle(plugin_id, event.id, token, error_code))
        return await self._settle(plugin_id, event.id, token, error_code)

    async def _settle(
        self, plugin_id: str, event_id: str, token: str, error_code: str | None
    ) -> str:
        async with self.sessions.begin() as session:
            row = await session.get(
                PluginEventDelivery, (event_id, plugin_id, SUBSCRIBER), with_for_update=True
            )
            if row is None or row.lease_owner != token:
                return "stale"
            now = utc(await database(session).clock(session))
            row.lease_owner, row.lease_expires_at = None, None
            row.error_code = error_code
            if error_code is None:
                row.status, row.delivered_at = "delivered", now
            elif error_code == "outcome_unknown":
                # Keep the receipt under the same event identity without redelivery.
                row.status, row.delivered_at = "outcome_unknown", None
            else:
                row.status, row.delivered_at = "pending", None
                row.lease_expires_at = now + timedelta(seconds=min(300, 2 ** min(row.attempts, 8)))
        return error_code or "delivered"
