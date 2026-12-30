from __future__ import annotations

import asyncio
import time
from collections.abc import Collection
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import overload

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.timeutil import as_utc
from app.core.webhook_types import NotificationStatus
from app.models.identity_tables import IdentityReconcileState
from app.models.retrieval import RetrievalEvent
from app.models.state import (
    RawHealthData,
    ReliabilityState,
    SyncState,
    WebhookEvent,
    WebhookNotification,
)
from app.schemas.status import PipelineHealth
from app.services.archive import summary as rejection_summary
from app.services.identities import lock_contention
from app.services.providers import GarminHealthSnapshot
from app.services.providers import read_health as read_garmin_health
from app.services.synchronization.webhook_status import webhook_silent

_NOTIFICATION_ACTIVE = (NotificationStatus.pending, NotificationStatus.running)
_NOTIFICATION_FAILURES = (NotificationStatus.failed, NotificationStatus.interrupted)


class PipelineStatus(StrEnum):
    healthy = "healthy"
    degraded = "degraded"
    stale = "stale"
    failed = "failed"


@dataclass(frozen=True)
class PipelineSnapshot:
    status: PipelineStatus
    checked_at: datetime
    last_webhook_received: datetime | None
    last_webhook_processed: datetime | None
    last_sync_success: datetime | None
    latest_frequent_sync: datetime | None
    latest_health_write: datetime | None
    last_reconciliation: datetime | None
    pending_notifications: int
    failed_notifications: int
    failed_syncs: int
    data_freshness: dict[str, datetime | None] = field(default_factory=dict)
    stale_streams: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    oldest_frequent_sync: datetime | None = None
    data_freshness_checked_at: datetime | None = None
    # Distinct rejected Google records not yet acknowledged (healthos rejections).
    rejected_records: int = 0
    # Data types whose last identity reconciliation gave up on a busy lock, with the nights
    # since they were last settled: a warning, never a change of status.
    identity_lock_contention: tuple[dict, ...] = ()
    garmin: GarminHealthSnapshot | None = None

    def as_dict(
        self,
        *,
        database: str = "healthy",
        scheduler: str = "running",
        configuration: str = "healthy",
    ) -> PipelineHealth:
        payload: PipelineHealth = {
            "status": self.status.value,
            "database": database,
            "scheduler": scheduler,
            "configuration": configuration,
            "checked_at": _iso(self.checked_at),
            "last_webhook_received": _iso(self.last_webhook_received),
            "last_webhook_processed": _iso(self.last_webhook_processed),
            "last_sync_success": _iso(self.last_sync_success),
            "oldest_frequent_sync": _iso(self.oldest_frequent_sync),
            "last_reconciliation": _iso(self.last_reconciliation),
            "latest_health_write": _iso(self.latest_health_write),
            "data_freshness_checked_at": _iso(self.data_freshness_checked_at),
            "pending_notifications": self.pending_notifications,
            "failed_notifications": self.failed_notifications,
            "failed_syncs": self.failed_syncs,
            "rejected_records": self.rejected_records,
            "identity_lock_contention": [dict(item) for item in self.identity_lock_contention],
            "stale_streams": list(self.stale_streams),
            "reasons": list(self.reasons),
            "data_freshness": {
                _public_name(name): _iso(value) for name, value in self.data_freshness.items()
            },
        }
        if self.garmin is not None:
            payload["garmin"] = {
                "last_success_at": _iso(self.garmin.last_success_at),
                "last_error_at": _iso(self.garmin.last_error_at),
                "last_error_code": "garmin_pull_failed" if self.garmin.last_error_at else None,
                "lag_seconds": self.garmin.lag_seconds,
                "stale_after_seconds": self.garmin.stale_after_seconds,
                "normalization": self.garmin.normalization,
                "activity_files": self.garmin.activity_files,
            }
        return payload


@dataclass(frozen=True)
class FreshnessSummary:
    """Latest per-stream data time and last raw write, computed from raw_health_data."""

    data_freshness: dict[str, datetime | None]
    latest_health_write: datetime | None
    checked_at: datetime
    computed_monotonic: float


def effective_time_expression():
    """Data time of a raw record; matches ix_raw_health_data_type_freshness."""
    return func.coalesce(RawHealthData.source_end_time, RawHealthData.source_start_time)


class PipelineHealthService:
    """Derive pipeline health exclusively from persisted local state.

    Small state tables (sync_state, webhook tables, reliability_state, rejected Google
    records and their acknowledgement) are read on every call. The raw_health_data
    freshness summary is the only part that touches the large table; it is cached and
    recomputed at most once per refresh interval (hourly by default, plus an hourly
    scheduler job), so frequent /health polling never scans it.
    """

    def __init__(
        self,
        settings: Settings,
        sessions: async_sessionmaker,
        frequent_data_types: set[str],
    ) -> None:
        self.settings = settings
        self.sessions = sessions
        self.frequent_data_types = frequent_data_types
        self._freshness: FreshnessSummary | None = None
        self._freshness_lock = asyncio.Lock()

    @property
    def cached_freshness(self) -> FreshnessSummary | None:
        return self._freshness

    async def refresh_freshness(self, *, now: datetime | None = None) -> FreshnessSummary:
        """Recompute the raw_health_data freshness summary (hourly job / cache miss)."""
        async with self._freshness_lock:
            async with self.sessions() as session:
                return await self._compute_freshness(session, as_utc(now or datetime.now(UTC)))

    async def _freshness_summary(self, session: AsyncSession, now: datetime) -> FreshnessSummary:
        max_age = self.settings.pipeline_freshness_refresh_seconds
        cached = self._freshness
        if cached is not None and time.monotonic() - cached.computed_monotonic < max_age:
            return cached
        async with self._freshness_lock:
            cached = self._freshness
            if cached is not None and time.monotonic() - cached.computed_monotonic < max_age:
                return cached
            return await self._compute_freshness(session, now)

    async def _compute_freshness(self, session: AsyncSession, now: datetime) -> FreshnessSummary:
        # One index-backed "ORDER BY ... DESC LIMIT 1" probe per frequent stream
        # (ix_raw_health_data_type_freshness) instead of GROUP BY over the whole table.
        effective = effective_time_expression()
        names = sorted(self.frequent_data_types)
        data_freshness: dict[str, datetime | None] = {}
        if names:
            probes = [
                select(effective)
                .where(RawHealthData.data_type == name, effective.is_not(None))
                .order_by(effective.desc())
                .limit(1)
                .scalar_subquery()
                .label(f"t{index}")
                for index, name in enumerate(names)
            ]
            row = (await session.execute(select(*probes))).one()
            data_freshness = {
                name: as_utc(value)
                for name, value in zip(names, row, strict=True)
                if value is not None
            }
        # When Google records were last written or returned. A record returned unchanged no
        # longer rewrites its raw row (app/models/raw_seen.py); every Google page is stored in
        # one transaction with its retrieval event (app/sync/page_cycle.py), so the newest
        # page event that returned records stands for it (backwards along its primary key).
        returned_page = (
            select(RetrievalEvent.occurred_at)
            .where(RetrievalEvent.kind == "page", RetrievalEvent.returned_count > 0)
            .order_by(RetrievalEvent.id.desc())
            .limit(1)
        )
        written, returned = (
            await session.execute(
                select(
                    select(func.max(RawHealthData.updated_at)).scalar_subquery(),
                    returned_page.scalar_subquery(),
                )
            )
        ).one()
        latest_health_write = max(
            (as_utc(value) for value in (written, returned) if value is not None), default=None
        )
        summary = FreshnessSummary(
            data_freshness=data_freshness,
            latest_health_write=as_utc(latest_health_write),
            checked_at=now,
            computed_monotonic=time.monotonic(),
        )
        self._freshness = summary
        return summary

    async def inspect(
        self,
        *,
        now: datetime | None = None,
        scheduler_running: bool = True,
        session: AsyncSession | None = None,
    ) -> PipelineSnapshot:
        now = as_utc(now or datetime.now(UTC))
        if session is None:
            async with self.sessions() as owned_session:
                return await self.inspect(
                    now=now, scheduler_running=scheduler_running, session=owned_session
                )
        snapshot = await self._inspect(session, now, scheduler_running)
        if self.settings.google_enabled and await webhook_silent(
            session, self.settings, snapshot.last_webhook_received, now
        ):
            # Notifications stopped while the scheduled catch-up still finds new records.
            snapshot = replace(
                snapshot,
                reasons=(*snapshot.reasons, "webhook_silent"),
                status=PipelineStatus.degraded
                if snapshot.status == PipelineStatus.healthy
                else snapshot.status,
            )
        if not self.settings.garmin_enabled:
            return snapshot
        garmin = await read_garmin_health(session, self.settings, now)
        return replace(
            snapshot,
            garmin=garmin,
            reasons=snapshot.reasons + garmin.reasons,
            status=PipelineStatus.degraded
            if garmin.reasons and snapshot.status == PipelineStatus.healthy
            else snapshot.status,
        )

    async def _inspect(
        self, session: AsyncSession, now: datetime, scheduler_running: bool
    ) -> PipelineSnapshot:
        if not self.settings.google_enabled:
            return await _source_free_snapshot(session, now, scheduler_running)
        webhook = (
            await session.execute(
                select(
                    func.max(WebhookEvent.created_at),
                    func.max(WebhookEvent.processed_at),
                )
            )
        ).one()
        notification_counts = await _notification_counts(session)
        sync_summary = (
            await session.execute(
                select(
                    func.max(SyncState.last_successful_sync),
                    func.count().filter(
                        (SyncState.status == "failed") | SyncState.last_error.is_not(None)
                    ),
                )
            )
        ).one()
        sync_rows = (
            await session.execute(
                select(SyncState.data_type, SyncState.last_successful_sync).where(
                    SyncState.data_type.in_(self.frequent_data_types)
                )
            )
        ).all()
        freshness = await self._freshness_summary(session, now)
        reliability = await session.get(ReliabilityState, 1)
        rejected_records = (await rejection_summary(session))["unacknowledged"]
        failed_identity = (
            await session.scalars(
                select(IdentityReconcileState).where(IdentityReconcileState.last_error.is_not(None))
            )
        ).all()

        status, reasons, stale_streams, latest_frequent_sync, oldest_frequent_sync = (
            _pipeline_status(
                sync_rows,
                notification_counts,
                sync_summary,
                scheduler_running,
                rejected_records,
                freshness=PipelineFreshness(
                    self.frequent_data_types, self.settings.pipeline_stale_threshold_minutes, now
                ),
            )
        )
        pending = int(notification_counts[0] or 0)
        failed_notifications = int(notification_counts[1] or 0)
        failed_syncs = int(sync_summary[1] or 0)
        return PipelineSnapshot(
            status=status,
            checked_at=now,
            last_webhook_received=as_utc(webhook[0]),
            last_webhook_processed=as_utc(webhook[1]),
            last_sync_success=as_utc(sync_summary[0]),
            latest_frequent_sync=latest_frequent_sync,
            latest_health_write=freshness.latest_health_write,
            last_reconciliation=(
                as_utc(reliability.last_reconciliation_success_at) if reliability else None
            ),
            pending_notifications=pending,
            failed_notifications=failed_notifications,
            failed_syncs=failed_syncs,
            data_freshness=dict(freshness.data_freshness),
            stale_streams=stale_streams,
            reasons=tuple(reasons),
            oldest_frequent_sync=oldest_frequent_sync,
            data_freshness_checked_at=freshness.checked_at,
            rejected_records=rejected_records,
            identity_lock_contention=tuple(lock_contention(failed_identity)),
        )


async def _notification_counts(session: AsyncSession):
    return (
        await session.execute(
            select(
                func.count().filter(WebhookNotification.status.in_(_NOTIFICATION_ACTIVE)),
                func.count().filter(WebhookNotification.status.in_(_NOTIFICATION_FAILURES)),
            ).where(WebhookNotification.status.in_(_NOTIFICATION_ACTIVE + _NOTIFICATION_FAILURES))
        )
    ).one()


async def _source_free_snapshot(
    session: AsyncSession, now: datetime, scheduler_running: bool
) -> PipelineSnapshot:
    # Source-free /health still verifies the database, without interpreting old
    # Google jobs as current failures or requiring Google sync initialization.
    await session.execute(text("SELECT 1"))
    return PipelineSnapshot(
        status=PipelineStatus.healthy if scheduler_running else PipelineStatus.degraded,
        checked_at=now,
        last_webhook_received=None,
        last_webhook_processed=None,
        last_sync_success=None,
        latest_frequent_sync=None,
        latest_health_write=None,
        last_reconciliation=None,
        pending_notifications=0,
        failed_notifications=0,
        failed_syncs=0,
        reasons=() if scheduler_running else ("scheduler_not_running",),
    )


async def update_reliability_state(
    sessions: async_sessionmaker, **values: datetime | str | None
) -> ReliabilityState:
    async with sessions.begin() as session:
        state = await session.get(ReliabilityState, 1)
        if state is None:
            state = ReliabilityState(id=1)
            session.add(state)
        for name, value in values.items():
            setattr(state, name, value)
        return state


@overload
def _iso(value: datetime) -> str: ...


@overload
def _iso(value: None) -> None: ...


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value else None


def _public_name(data_type: str) -> str:
    return {
        "heart-rate": "heart_rate",
        "activity-level": "activity",
        "active-energy-burned": "active_energy",
        "total-calories": "calories",
    }.get(data_type, data_type.replace("-", "_"))


@dataclass(frozen=True, slots=True)
class PipelineFreshness:
    frequent_data_types: Collection[str]
    stale_threshold_minutes: int
    now: datetime


def _pipeline_status(
    sync_rows,
    notification_counts,
    sync_summary,
    scheduler_running,
    rejected_records,
    *,
    freshness: PipelineFreshness,
):
    sync_by_type = {name: as_utc(value) for name, value in sync_rows}
    stale_after = timedelta(minutes=freshness.stale_threshold_minutes)
    stale_streams = tuple(
        sorted(
            name
            for name in freshness.frequent_data_types
            if sync_by_type.get(name) is None or freshness.now - sync_by_type[name] >= stale_after
        )
    )
    latest_frequent_sync = max(
        (value for value in sync_by_type.values() if value is not None), default=None
    )
    oldest_frequent_sync = min(
        (value for value in sync_by_type.values() if value is not None), default=None
    )

    pending = int(notification_counts[0] or 0)
    failed_notifications = int(notification_counts[1] or 0)
    failed_syncs = int(sync_summary[1] or 0)
    reasons: list[str] = []
    status = PipelineStatus.healthy
    if failed_notifications or failed_syncs:
        status = PipelineStatus.failed
        if failed_notifications:
            reasons.append("failed_webhook_notifications")
        if failed_syncs:
            reasons.append("failed_sync_states")
    elif sync_by_type and len(stale_streams) == len(freshness.frequent_data_types):
        status = PipelineStatus.stale
        reasons.append("all_frequent_streams_stale")
    elif stale_streams:
        status = PipelineStatus.degraded
        reasons.append("some_frequent_streams_stale")
    elif not sync_by_type:
        status = PipelineStatus.degraded
        reasons.append("sync_state_uninitialized")

    if pending and status == PipelineStatus.healthy:
        status = PipelineStatus.degraded
        reasons.append("webhook_backlog")
    elif pending:
        reasons.append("webhook_backlog")
    if not scheduler_running:
        if status == PipelineStatus.healthy:
            status = PipelineStatus.degraded
        reasons.append("scheduler_not_running")
    if rejected_records:
        # Sync goes on; a maintainer acknowledges what was set apart.
        if status == PipelineStatus.healthy:
            status = PipelineStatus.degraded
        reasons.append("rejected_google_records")

    return status, reasons, stale_streams, latest_frequent_sync, oldest_frequent_sync
