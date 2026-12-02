"""Engine operations for the metric history's short, owner-serialized writes."""

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.core.sqlstate import (
    DEADLOCK_DETECTED,
    LOCK_NOT_AVAILABLE,
    SERIALIZATION_FAILURE,
    UNIQUE_VIOLATION,
    extract,
)
from app.db.dialect import database_operation
from app.db.postgres import LOCK_NAMESPACES, advisory_key

HISTORY_LOCK_NAMESPACE = LOCK_NAMESPACES["metric_history"]
LOCK_TIMEOUT_MS = 500


def history_lock_key(plugin_id: str, owner_key: str) -> int:
    # Plugin lifecycle's older hashed namespaces always use key zero.
    return advisory_key(f"{plugin_id}:{owner_key}") or 1


async def _public_connection(session: AsyncSession) -> AsyncConnection:
    return await session.connection(execution_options={"schema_translate_map": {None: "public"}})


@database_operation
async def open_history_write(session: AsyncSession, plugin_id: str, owner_key: str) -> None:
    connection = await _public_connection(session)
    await connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
    await connection.exec_driver_sql(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT_MS}ms'")
    # Keep this separate from the subsequent SELECT: the lock can block behind a commit.
    await connection.execute(
        text("SELECT pg_catalog.pg_advisory_xact_lock(:namespace, :key)"),
        {"namespace": HISTORY_LOCK_NAMESPACE, "key": history_lock_key(plugin_id, owner_key)},
    )


@database_operation
async def open_history_read(session: AsyncSession) -> None:
    connection = await _public_connection(session)
    await connection.exec_driver_sql("SET TRANSACTION READ ONLY")


@database_operation
def retry_history_write(session: AsyncSession, exc: DBAPIError) -> bool:
    return not exc.connection_invalidated and extract(exc) in {
        UNIQUE_VIOLATION,
        SERIALIZATION_FAILURE,
        DEADLOCK_DETECTED,
        LOCK_NOT_AVAILABLE,
    }
