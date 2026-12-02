"""Cancellation-safe disposal of connections carrying session-scoped state."""

import asyncio
from collections.abc import Coroutine
from typing import Any

from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import AsyncConnection


def discard_sync_connection(connection: Connection) -> None:
    """Dispose of a synchronous physical connection carrying session state."""
    try:
        connection.invalidate()
    finally:
        connection.close()


async def discard_connection(connection: AsyncConnection) -> None:
    """Close the physical connection even when shutdown cancels repeatedly.

    Closing the connection releases its session locks, including when acquisition or a
    commit was cancelled after PostgreSQL granted one. A locked physical connection
    must never return to the shared pool; the engine itself remains available.
    """
    await finish_database_work(_close_connection(connection))


async def finish_database_work[T](
    work: Coroutine[Any, Any, T], *, cancellation: asyncio.CancelledError | None = None
) -> T:
    """Complete independent database work before propagating caller cancellation."""
    cleanup = asyncio.create_task(work)
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError as error:
            if cancellation is None:
                cancellation = error
    result = cleanup.result()
    if cancellation is not None:
        raise cancellation
    return result


async def _close_connection(connection: AsyncConnection) -> None:
    try:
        await connection.invalidate()
    finally:
        await connection.close()
