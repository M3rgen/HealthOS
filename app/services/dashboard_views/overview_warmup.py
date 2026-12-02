"""Reads the Overview's first requests ahead of the reader, so a cold page cache is paid here.

After a restart, and every night after the backup's full read has pushed the archive out of
the page cache, the first Overview reads the recent step records' raw payloads one random page
at a time (on a rotating disk tens of seconds). This job reads what the page asks for first,
in the saved display time zone, through the API's own read functions: no copy of their SQL
that could drift, nothing written (every read in its own transaction, rolled back). A warm run
is cheap, so the scheduler simply repeats it (``OVERVIEW_WARM_INTERVAL_MINUTES``).

The reads are the 7-day dashboard (cards, charts and weekly table; the only read the first
paint waits for), the current month of the history panel and page 1 of the three metric
histories (frontend/src/main.js, history-panel.js, metric-history-content.js). The small
settings, profile and ``/health`` reads are not repeated here: cold, they take about a second.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import error_diagnostics, event
from app.db.contracts import SessionFactory
from app.db.request_sessions import limited_session
from app.schemas.settings import Display
from app.services import operations
from app.services.readers import DashboardQuery, HistoryMetric

from .dashboard import dashboard_data
from .dashboard_history import HistoryReading, history_data

logger = logging.getLogger(__name__)

# Not API_READ_STATEMENT_TIMEOUT_SECONDS: the statements worth warming are exactly those a cold
# cache makes slower than the API allows (the month table's step read measured 68 s against a
# 60 s limit); cut there, the warm-up would leave them cold. Still a ceiling, so a statement
# stuck on a lock or a bad plan cannot hold a connection for hours and block every later run.
STATEMENT_SECONDS = 300
HISTORY_METRICS: tuple[HistoryMetric, ...] = ("steps", "sleep", "heart")

Read = Callable[[AsyncSession], Awaitable[object]]


def display_zone(display: Display) -> str:
    """The saved time zone the Overview reads with; UTC when none is saved or it is unknown.

    ``auto`` (each browser's own zone) is unknown to the server, and so is a name this
    server's zone database lacks: both warm in UTC, a window at most a day off the reader's."""
    name = display["preferences"].get("timezone")
    if isinstance(name, str) and name != "auto":
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            return "UTC"
        return name
    return "UTC"


def overview_reads(zone: str, today: date, settings: Settings | None) -> list[tuple[str, Read]]:
    """The Overview's reads, each named, with the parameters the browser sends for them."""
    reads: list[tuple[str, Read]] = [
        (
            "dashboard-7",
            lambda session: dashboard_data(
                session, query=DashboardQuery(today, 7, zone), settings=settings
            ),
        ),
        # The history panel's current month: up to today, as many days as have passed.
        (
            "dashboard-month",
            lambda session: dashboard_data(
                session, query=DashboardQuery(today, today.day, zone), settings=settings
            ),
        ),
    ]
    for metric in HISTORY_METRICS:
        reads.append(
            (
                f"history-{metric}",
                lambda session, metric=metric: history_data(
                    session, metric, 1, zone, today, reading=HistoryReading(settings=settings)
                ),
            )
        )
    return reads


@dataclass
class OverviewWarmup:
    """One warm-up at a time: the start-up run and the scheduled one never overlap."""

    sessions: SessionFactory
    settings: Settings | None
    running: bool = False

    async def run(self) -> float | None:
        """The seconds the reads took; ``None`` when skipped or the zone could not be read."""
        if self.running:
            # The running one already warms the same pages; a second would only compete.
            event(logger, "OVERVIEW_WARM_SKIPPED", reason="running")
            return None
        self.running = True
        try:
            return await self._warm()
        finally:
            self.running = False

    async def _warm(self) -> float | None:
        started = time.monotonic()
        zone: list[str] = []

        async def saved_zone(session: AsyncSession) -> None:
            zone.append(display_zone(await operations.settings.get_display(session)))

        if not await self._read("display", saved_zone):
            return None  # The database is not answering; the next run tries again.
        today = datetime.now(ZoneInfo(zone[0])).date()
        failed = 0
        for name, read in overview_reads(zone[0], today, self.settings):
            if not await self._read(name, read):
                failed += 1
        seconds = round(time.monotonic() - started, 1)
        event(logger, "OVERVIEW_WARMED", seconds=seconds, failed=failed)
        return seconds

    async def _read(self, name: str, read: Read) -> bool:
        try:
            async with limited_session(
                self.sessions, STATEMENT_SECONDS, timeout_event=None
            ) as session:
                await read(session)
                await session.rollback()
        except Exception as error:
            # Value-free, like every background failure: exception text can carry records.
            # Not raised: one failed read must not leave the others cold or stop the job.
            logger.warning(
                "Overview warm-up read failed",
                extra={
                    "event": "OVERVIEW_WARM_FAILED",
                    "read": name,
                    **error_diagnostics(error, frames=True),
                },
            )
            return False
        return True


def overview_warmup(sessions: SessionFactory, settings: Settings) -> OverviewWarmup | None:
    """The application's warm-up, or ``None`` when it is switched off or the app is a test."""
    if settings.app_env == "test" or not settings.overview_warm_interval_minutes:
        return None
    return OverviewWarmup(sessions, settings)
