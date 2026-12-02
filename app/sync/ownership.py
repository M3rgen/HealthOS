"""Synchronization bindings for the shared run ownership coordinator."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.contracts import OwnershipLost, RunOwnership, TransactionSessions
from app.db.ownership import (
    CheckedSessions,
    OwnedSessions,
    discard_connection,
    ownership_connection,
    run_ownership,
)
from app.db.postgres import (
    GARMIN_NAMESPACE,
    NOTIFICATION_NAMESPACE,
    RUN_NAMESPACE,
    WATCHDOG_NAMESPACE,
)

__all__ = [
    "GARMIN_NAMESPACE",
    "NOTIFICATION_NAMESPACE",
    "RUN_NAMESPACE",
    "WATCHDOG_NAMESPACE",
    "CheckedSessions",
    "OwnedSessions",
    "OwnershipLost",
    "discard_connection",
    "garmin_ownership",
    "ownership_connection",
    "run_ownership",
]


def garmin_ownership(sessions: async_sessionmaker) -> RunOwnership:
    """Ownership of one Garmin kind (or ``normalize``); waits like a Google data-type run."""

    @asynccontextmanager
    async def owned(key: str) -> AsyncIterator[TransactionSessions]:
        async with run_ownership(sessions, key, namespace=GARMIN_NAMESPACE) as held:
            if held is None:
                raise OwnershipLost("Garmin run ownership was not acquired")
            yield held

    return owned
