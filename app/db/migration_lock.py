"""PostgreSQL session lock shared by online Alembic writers."""

from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic, sleep

from sqlalchemy import Connection, text

from app.db.connections import discard_sync_connection as discard_connection

# The bigint key spells HEALTHOS in ASCII. Keep it stable across releases.
MIGRATION_LOCK_KEY = 0x4845414C54484F53
# Allow a short overlapping invocation to finish without waiting indefinitely for a backfill.
MIGRATION_LOCK_WAIT = 30.0
MIGRATION_LOCK_POLL = 0.1


@contextmanager
def migration_session_lock(connection: Connection) -> Iterator[None]:
    """Hold the lock during migration, then discard the physical connection."""
    deadline = monotonic() + MIGRATION_LOCK_WAIT
    try:
        while True:
            locked = connection.scalar(
                text("SELECT pg_catalog.pg_try_advisory_lock(:key)"), {"key": MIGRATION_LOCK_KEY}
            )
            # Leave transaction ownership to Alembic and release snapshots that
            # could otherwise block concurrent index builds.
            connection.rollback()
            if locked:
                break
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"Another migration is running on this database "
                    f"(waited {MIGRATION_LOCK_WAIT:g} seconds). Retry after it finishes."
                )
            sleep(min(remaining, MIGRATION_LOCK_POLL))
        yield
    finally:
        discard_connection(connection)
