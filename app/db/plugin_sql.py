"""Collect bounded SQL results while the host still owns the cursor and transaction."""

import asyncio
import json
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from typing import Any

from asyncpg import InterfaceError as AsyncpgInterfaceError
from asyncpg import PostgresError
from sqlalchemy import text
from sqlalchemy.engine import CursorResult, Result
from sqlalchemy.exc import DBAPIError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql import TextClause

from app.core.plugin_dispatch_errors import OutcomeUnknown
from app.core.plugin_sql_result import (
    SQL_BYTES,
    SQL_COLUMNS,
    SQL_ROWS,
    SqlCell,
    SqlError,
    SqlResult,
    cell_from_wire,
    cell_to_wire,
)
from app.core.plugin_types import JsonValue
from app.core.plugin_wire_values import MAX_CHUNK, WireError
from app.db.dialect import database, finish_plugin_cleanup, plugin_portal_cleanup
from app.db.plugin_commit import COMMIT_ERRORS, commit_ack_lost

_FETCH_ROWS = 16


async def commit_plugin_result(session: AsyncSession) -> None:
    """Distinguish loss of the commit acknowledgement from a failed statement."""
    await session.flush()
    try:
        await session.commit()
    except COMMIT_ERRORS as error:
        if commit_ack_lost(error):
            raise OutcomeUnknown() from None
        raise


@asynccontextmanager
async def close_plugin_session(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Return the checkout only after close, or discard it if cleanup fails."""
    try:
        yield session
    finally:
        await finish_plugin_cleanup(_close_or_invalidate(session))


async def _close_or_invalidate(session: AsyncSession) -> None:
    try:
        await session.close()
    except DBAPIError:
        await session.invalidate()
        raise


@asynccontextmanager
async def plugin_unit(
    session: AsyncSession,
    *,
    nested: bool = False,
    limits: AbstractAsyncContextManager[None] | None = None,
) -> AsyncIterator[None]:
    """Finish rollback or a borrowed release before returning to the session owner."""
    transaction = session.begin_nested() if nested else session.begin()
    stack = AsyncExitStack()
    successful = False
    try:
        await stack.enter_async_context(transaction)
        if limits is not None:
            await stack.enter_async_context(limits)
        yield
        successful = True
    finally:
        if successful:
            closing = stack.__aexit__(None, None, None)
            if nested:
                await finish_plugin_cleanup(closing)
            else:
                await closing
        else:
            error = sys.exception()
            if error is None:
                raise AssertionError("Unsuccessful plugin transaction exit has no active exception")
            await finish_plugin_cleanup(stack.__aexit__(type(error), error, error.__traceback__))


def _size(value: object) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    )


def _collect(result: Result, *, streamed: bool = False) -> SqlResult:
    count = result.rowcount if isinstance(result, CursorResult) and result.rowcount >= 0 else None
    if isinstance(result, CursorResult) and not result.returns_rows:
        return SqlResult((), (), count)
    columns = tuple(result.keys())
    if len(columns) > SQL_COLUMNS:
        raise SqlError("sql_result_budget")
    if len(set(columns)) != len(columns):
        raise SqlError("sql_result_columns")
    size = _size({"columns": columns, "rows": [], "rowcount": 0 if streamed else count})
    if size > SQL_BYTES:
        raise SqlError("sql_result_budget")
    rows: list[tuple[SqlCell, ...]] = []
    while block := result.fetchmany(_FETCH_ROWS):
        if len(rows) + len(block) > SQL_ROWS:
            raise SqlError("sql_result_budget")
        for row in block:
            try:
                encoded = [cell_to_wire(cell) for cell in row]
                size += _size(encoded) + bool(rows)
                if size > SQL_BYTES:
                    raise SqlError("sql_result_budget")
                rows.append(tuple(cell_from_wire(cell) for cell in encoded))
            except (WireError, UnicodeError):
                raise SqlError("sql_result_type") from None
    if streamed:
        count = len(rows)
        if size + len(str(count)) - 1 > SQL_BYTES:
            raise SqlError("sql_result_budget")
    return SqlResult(columns, tuple(rows), count)


def _execute(
    session: Session,
    statement: TextClause,
    parameters: Mapping[str, JsonValue],
    options: Mapping[str, Any],
) -> SqlResult:
    result = session.execute(statement, parameters, execution_options=options)
    streamed = bool(options.get("plugin_pg_stream"))
    close_portal = (
        plugin_portal_cleanup(result.cursor) if isinstance(result, CursorResult) else None
    )
    driver_ok = True
    try:
        return _collect(result, streamed=streamed)
    except (DBAPIError, PostgresError, AsyncpgInterfaceError, asyncio.CancelledError):
        driver_ok = False
        raise
    finally:
        try:
            if close_portal is not None and driver_ok:
                close_portal()
        finally:
            result.close()


async def execute_sql(
    session: AsyncSession,
    statement: str,
    parameters: Mapping[str, JsonValue],
    *,
    deadline: float | None,
) -> SqlResult:
    first = statement.split(maxsplit=1)
    if not first or first[0].upper() not in {"SELECT", "INSERT", "UPDATE", "DELETE", "WITH"}:
        raise SqlError("invalid_plugin_statement")
    if ";" in statement:
        raise SqlError("invalid_plugin_statement")
    try:
        if (
            len(statement) > MAX_CHUNK
            or _size(statement) > MAX_CHUNK
            or _size(dict(parameters)) > MAX_CHUNK
        ):
            raise SqlError("sql_statement_budget")
    except (TypeError, ValueError, UnicodeError) as exc:
        if isinstance(exc, SqlError):
            raise
        raise SqlError("invalid_plugin_statement") from None
    adapter = database(session)
    try:
        async with adapter.plugin_sql_scope(session, deadline):
            return await session.run_sync(
                _execute, text(statement), dict(parameters), adapter.plugin_sql_options()
            )
    except (DBAPIError, PostgresError, AsyncpgInterfaceError) as exc:
        raise SqlError(adapter.plugin_sql_error(exc)) from None
    except TimeoutError:
        raise SqlError("transaction_timeout") from None
    except StatementError:
        raise SqlError("sql_parameters_invalid") from None
