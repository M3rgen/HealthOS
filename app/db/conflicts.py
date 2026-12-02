"""Retry a whole database transaction on a known PostgreSQL conflict."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core import sqlstate as driver_errors
from app.core.logging import event

logger = logging.getLogger(__name__)

# PostgreSQL's "try the transaction again" failures: never a problem with the data.
DATABASE_CONFLICTS = {
    driver_errors.DEADLOCK_DETECTED: "database_deadlock",
    driver_errors.SERIALIZATION_FAILURE: "database_serialization",
}
CONFLICT_ATTEMPTS = 4
CONFLICT_BACKOFF = 0.05


def database_conflict(exc: BaseException) -> str | None:
    """The error code of a deadlock or serialization failure, else None."""
    if isinstance(exc, DBAPIError):
        return DATABASE_CONFLICTS.get(driver_errors.extract(exc) or "")
    return None


def primary_key_collision(exc: DBAPIError) -> bool:
    """Recognize the repository's primary key naming from driver diagnostics."""
    if (
        not isinstance(exc, IntegrityError)
        or driver_errors.extract(exc) != driver_errors.UNIQUE_VIOLATION
    ):
        return False
    original = exc.orig
    # SQLAlchemy's asyncpg adapter wraps the native exception. Psycopg exposes diag.
    native = getattr(original, "__cause__", None) or original
    name = getattr(native, "constraint_name", None) or getattr(
        getattr(native, "diag", None), "constraint_name", None
    )
    return isinstance(name, str) and (name.startswith("pk_") or name.endswith("_pkey"))


async def retry_database_conflicts[T](
    attempt: Callable[[], Awaitable[T]], *, retry_primary_key: bool = False
) -> T:
    """Retry a whole transaction after a PostgreSQL transaction conflict.

    ``attempt`` owns its transaction and commit, so every retry starts clean.
    Callers can opt in to retrying primary key collisions. The last failure propagates.
    """
    for number in range(1, CONFLICT_ATTEMPTS):
        try:
            return await attempt()
        except DBAPIError as exc:
            code = database_conflict(exc)
            if code is None and retry_primary_key and primary_key_collision(exc):
                code = "database_primary_key"
            if code is None:
                raise
            event(logger, "DATABASE_CONFLICT_RETRY", error_code=code, attempt=number)
            await asyncio.sleep(CONFLICT_BACKOFF * 2 ** (number - 1))
    return await attempt()
