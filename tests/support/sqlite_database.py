"""SQLite's test-only SQL and transaction/pool restrictions.

Nothing in the application installs this adapter. Tests opt in from conftest; PostgreSQL
integration tests continue to use the production implementation.
"""

import asyncio
import sqlite3
from collections.abc import Sequence
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from time import monotonic
from typing import Any

from sqlalchemy import event, func, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.util.concurrency import await_only

from app.core.plugin_sql_result import SQL_BYTES
from app.db.dialect import DATABASES, PostgreSQL, finish_plugin_cleanup


class SQLite(PostgreSQL):
    value_block_size = 900

    def implementation(self, operation):
        from support.sqlite_operations import OPERATIONS, open_history_write

        implementation = OPERATIONS[f"{operation.__module__}.{operation.__name__}"]
        return _open_history_write if implementation is open_history_write else implementation

    def setup_scope(self, slots):
        return slots

    insert = staticmethod(insert)
    least = func.min
    greatest = func.max

    def among(self, column, values: Sequence):
        return column.in_(list(values))

    def value_blocks(self, values: Sequence):
        # Old SQLite builds allow 999 parameters; reserve room for the data type.
        for offset in range(0, len(values), self.value_block_size):
            yield values[offset : offset + self.value_block_size]

    def attempt_scope(self, session: AsyncSession, attempts: int):
        # A savepoint's read snapshot cannot upgrade beside another SQLite writer.
        return 1, nullcontext

    async def control(
        self, session: AsyncSession | AsyncConnection, statement, parameters=None
    ) -> None:
        pass

    @asynccontextmanager
    async def readonly(self, session: AsyncSession, *, repeatable: bool = False):
        # A standalone repeatable read has no broker connection scope around its SQL.
        async with self.plugin_connection_scope(session) if repeatable else nullcontext():
            connection = await session.connection()
            previous = (await connection.exec_driver_sql("PRAGMA query_only")).scalar_one()
            try:
                await connection.exec_driver_sql("PRAGMA query_only=ON")
                if repeatable:
                    await connection.exec_driver_sql("BEGIN")
                yield
            finally:
                await finish_plugin_cleanup(
                    _restore_readonly(connection, repeatable=repeatable, previous=previous)
                )

    @asynccontextmanager
    async def plugin_connection_scope(self, session: AsyncSession):
        connection = await session.connection()
        driver = (await connection.get_raw_connection()).driver_connection
        engine = connection.sync_connection.engine

        def preserve_memory_database(context):
            if context.connection is connection.sync_connection and isinstance(
                context.original_exception, asyncio.CancelledError
            ):
                # The driver queues rollback after the cancelled call on its own thread.
                # Invalidating the sole in-memory connection would erase the whole fixture.
                await_only(driver.interrupt())
                context.is_disconnect = False

        event.listen(engine, "handle_error", preserve_memory_database)
        try:
            yield
        finally:
            event.remove(engine, "handle_error", preserve_memory_database)

    def plugin_port_limits(self, engine, deadline: float):
        return nullcontext()

    def plugin_sql_options(self) -> dict[str, Any]:
        return {"stream_results": True, "max_row_buffer": 16}

    def plugin_connection_write_marker(self, connection) -> int:
        return connection.scalar(text("SELECT total_changes()"))

    async def plugin_borrowed_transaction(self, session: AsyncSession) -> None:
        connection = await session.connection()
        driver = (await connection.get_raw_connection()).driver_connection
        if not driver.in_transaction:
            await connection.exec_driver_sql("BEGIN")

    async def plugin_transaction_limits(
        self, session: AsyncSession, deadline: float, *, initial: bool = False
    ) -> None:
        await self.plugin_borrowed_transaction(session)

    @asynccontextmanager
    async def plugin_borrowed_limits(self, session: AsyncSession, deadline: float):
        yield

    @asynccontextmanager
    async def plugin_sql_scope(self, session: AsyncSession, deadline: float | None):
        connection = await session.connection()
        driver = (await connection.get_raw_connection()).driver_connection
        # aiosqlite has no public setlimit method. Change the native connection on its own thread.
        native = driver._conn
        category = sqlite3.SQLITE_LIMIT_LENGTH
        previous = await driver._execute(native.setlimit, category, SQL_BYTES + 4096)
        stop = (
            None if deadline is None else monotonic() + deadline - asyncio.get_running_loop().time()
        )
        try:
            if stop is not None:
                await driver.set_progress_handler(lambda: int(monotonic() >= stop), 1000)
            try:
                yield
            except asyncio.CancelledError:
                await driver.interrupt()
                raise
        finally:
            if stop is not None:
                await driver.set_progress_handler(None, 0)
            await driver._execute(native.setlimit, category, previous)

    def plugin_sql_error(self, error: BaseException) -> str:
        return {
            sqlite3.SQLITE_TOOBIG: "sql_result_budget",
            sqlite3.SQLITE_READONLY: "transaction_readonly",
            sqlite3.SQLITE_INTERRUPT: "transaction_timeout",
            sqlite3.SQLITE_BUSY: "transaction_busy",
        }.get(
            getattr(getattr(error, "orig", error), "sqlite_errorcode", None), "sql_execution_failed"
        )

    async def clock(self, session: AsyncSession) -> datetime:
        return datetime.now(UTC)

    async def read_revision(self, session: AsyncSession) -> tuple[object, ...] | None:
        connection = await session.connection()
        raw = (await connection.get_raw_connection()).driver_connection
        # total_changes does not rewind on rollback. Never publish uncommitted data.
        if raw.in_transaction:
            return None
        identity = connection.info.setdefault("history_cache_identity", object())
        version, changes = (
            await session.execute(
                text("SELECT data_version, total_changes() FROM pragma_data_version")
            )
        ).one()
        # data_version detects other connections; total_changes detects this one.
        return (identity, version, changes)

    async def credential_lock(self, session: AsyncSession, namespace: int) -> None:
        await session.execute(text("BEGIN IMMEDIATE"))

    def concurrency(self, requested: int) -> int:
        # In-memory tests share a connection; transactions must not interleave on it.
        return 1

    def pool_options(self, concurrency: int, garmin: bool, *, url) -> dict[str, Any]:
        if url.database in (None, "", ":memory:"):
            return {}
        return super().pool_options(concurrency, garmin, url=url)


async def _restore_readonly(connection: AsyncConnection, *, repeatable: bool, previous: int):
    try:
        if repeatable:
            driver = (await connection.get_raw_connection()).driver_connection
            # The queued BEGIN may have run even when its await was cancelled.
            await driver.rollback()
    finally:
        if not previous:
            await connection.exec_driver_sql("PRAGMA query_only=OFF")


async def _open_history_write(session, plugin_id, owner_key):
    from support.sqlite_operations import _restore_history_timeout, open_history_write

    connection = await session.connection()
    pool = connection.engine.pool
    # A recreated pool retains event registry entries keyed by the old pool's
    # id. Check the actual dispatch before the operation changes busy_timeout.
    if _restore_history_timeout not in pool.dispatch.reset:
        event.listen(pool, "reset", _restore_history_timeout)
    await open_history_write(session, plugin_id, owner_key)


def install() -> None:
    from support.sqlite_guards import install as install_schema

    install_schema()
    DATABASES["sqlite"] = SQLite()
