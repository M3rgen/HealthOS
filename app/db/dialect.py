"""Database operations. Production rejects sqlite; tests register their own adapter.

Keep backend selection here, rather than teaching archive and application services about
test-only SQL, parameter limits, pool or transaction restrictions.
"""

import asyncio
import re
import sys
from collections.abc import Callable, Coroutine, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
from inspect import signature
from typing import Any

from asyncpg import InterfaceError, PostgresError
from sqlalchemy import any_, bindparam, event, func, text
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.dialects.postgresql.asyncpg import (
    AsyncAdapt_asyncpg_ss_cursor,
    PGDialect_asyncpg,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.orm import Session, SessionTransaction
from sqlalchemy.util.concurrency import await_only

from app.core.plugin_sdk_protocol import CheckoutUnavailable
from app.core.plugin_sql_result import SQL_ROWS, SqlError
from app.db.postgres import CREDENTIAL_LOCK_KEY

_PLUGIN_LIMITS = (("statement_timeout", 30_000), ("lock_timeout", 2_000))


class PostgreSQL:
    """The supported runtime database and its transaction-local controls."""

    def implementation(self, operation: Callable) -> Callable:
        """PostgreSQL operations run unchanged; test adapters supply explicit alternatives."""
        return operation

    def setup_scope(self, slots):
        return None

    insert = staticmethod(insert)
    least = func.least
    greatest = func.greatest

    def among(self, column, values: Sequence):
        return column == any_(bindparam(None, list(values), type_=ARRAY(column.type)))

    def value_blocks(self, values: Sequence):
        if values:
            yield values

    def attempt_scope(self, session: AsyncSession, attempts: int):
        return attempts, session.begin_nested

    async def control(
        self, session: AsyncSession | AsyncConnection, statement, parameters=None
    ) -> None:
        """Apply PostgreSQL transaction settings or refresh planner statistics."""
        await session.execute(statement, parameters)

    @asynccontextmanager
    async def readonly(self, session: AsyncSession, *, repeatable: bool = False):
        isolation = " ISOLATION LEVEL REPEATABLE READ," if repeatable else ""
        await session.execute(text(f"SET TRANSACTION{isolation} READ ONLY"))
        yield

    async def plugin_transaction_limits(
        self, session: AsyncSession | AsyncConnection, deadline: float, *, initial: bool = False
    ) -> None:
        # An independent port can still choose transaction isolation after after_begin.
        current = {} if initial else await self.plugin_timeout_settings(session)
        await self._apply_plugin_limits(session, deadline, current)

    async def _apply_plugin_limits(
        self, session: AsyncSession | AsyncConnection, deadline: float, current: dict[str, int]
    ) -> None:
        remaining = max(1, int((deadline - asyncio.get_running_loop().time()) * 1000))
        for name, limit in _PLUGIN_LIMITS:
            value = min(current.get(name) or limit, limit, remaining)
            if current.get(name) != value:
                await self._set_plugin_timeout(session, name, value)

    async def plugin_timeout_settings(
        self, session: AsyncSession | AsyncConnection
    ) -> dict[str, int]:
        settings = await session.execute(
            text(
                "SELECT name, setting::integer FROM pg_settings "
                "WHERE name IN ('statement_timeout', 'lock_timeout')"
            )
        )
        return dict(settings.all())

    async def _set_plugin_timeout(
        self, session: AsyncSession | AsyncConnection, name: str, value: int
    ) -> None:
        await self.control(session, text(f"SET LOCAL {name} = {value}"))

    @asynccontextmanager
    async def plugin_borrowed_limits(self, session: AsyncSession, deadline: float):
        original = await self.plugin_timeout_settings(session)
        await self._apply_plugin_limits(session, deadline, original)
        yield
        for name, value in original.items():
            await self._set_plugin_timeout(session, name, value)

    @contextmanager
    def plugin_port_limits(self, engine: AsyncEngine, deadline: float):
        """Apply a CALL's bound to existing ports that own their own sessions."""
        token = _port_deadline.set((self, engine, deadline, asyncio.current_task()))
        try:
            yield
        finally:
            _port_deadline.reset(token)

    @asynccontextmanager
    async def plugin_connection_scope(self, session: AsyncSession):
        yield

    def plugin_sql_options(self) -> dict[str, Any]:
        return {"stream_results": True, "max_row_buffer": 16, "plugin_pg_stream": True}

    async def plugin_write_marker(self, session: AsyncSession) -> int:
        connection = await session.connection()
        return await connection.run_sync(self.plugin_connection_write_marker)

    def plugin_connection_write_marker(self, connection: Connection) -> int:
        # The backend can retain counters from an earlier commit until stats flush.
        # Compare two samples from the same checkout instead of testing the XID.
        # Without statistics the counters stay at zero, so an assigned XID counts
        # as a possible write rather than reporting that nothing was written.
        return int(
            connection.scalar(
                text(
                    "SELECT CASE WHEN current_setting('track_counts') = 'on' THEN "
                    "COALESCE((SELECT sum(n_tup_ins + n_tup_upd + n_tup_del) "
                    "FROM pg_stat_xact_all_tables), 0) "
                    "WHEN pg_current_xact_id_if_assigned() IS NULL THEN 0 ELSE 1 END"
                )
            )
        )

    async def plugin_borrowed_transaction(self, session: AsyncSession) -> None:
        pass

    @asynccontextmanager
    async def plugin_sql_scope(self, session: AsyncSession, deadline: float | None):
        if deadline is not None:
            await self.plugin_transaction_limits(session, deadline)
        yield

    def plugin_sql_error(self, error: BaseException) -> str:
        return {
            "25006": "transaction_readonly",
            "57014": "transaction_timeout",
            "55P03": "transaction_busy",
        }.get(getattr(getattr(error, "orig", error), "sqlstate", ""), "sql_execution_failed")

    async def clock(self, session: AsyncSession) -> datetime:
        return await session.scalar(text("SELECT clock_timestamp()"))

    async def read_revision(self, session: AsyncSession) -> tuple[object, ...] | None:
        """The MVCC visibility of *all* committed writers, including other processes.

        A snapshot includes in-flight XIDs: their later commit must invalidate a hit
        even when no new XID was allocated. Own writes are invisible to that marker,
        so a transaction with an assigned XID must bypass the cache. Keep unusually
        large active-transaction lists out of the bounded process cache as well.
        XIDs are cluster-wide: unrelated databases can cause conservative misses too.
        """
        snapshot, writing = (
            await session.execute(
                text("SELECT pg_current_snapshot()::text, pg_current_xact_id_if_assigned()::text")
            )
        ).one()
        if writing is not None or len(snapshot) > 4096:
            return None
        return (session.get_bind(), snapshot)

    async def credential_lock(self, session: AsyncSession, namespace: int) -> None:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:namespace, :key)"),
            {"namespace": namespace, "key": CREDENTIAL_LOCK_KEY},
        )

    def concurrency(self, requested: int) -> int:
        return requested

    def pool_options(self, concurrency: int, garmin: bool, *, url) -> dict[str, Any]:
        # Notification/type owners and waiters, watchdog, OAuth, archive and API reads.
        return {"pool_size": 3 * concurrency + 3 + (2 if garmin else 0), "max_overflow": 0}


@event.listens_for(PGDialect_asyncpg, "do_execute")
def _plugin_pg_execute(
    cursor: Any, statement: str, parameters: tuple[Any, ...], context: Any
) -> bool:
    if not context.execution_options.get("plugin_pg_stream"):
        return False
    # SQLAlchemy's pinned asyncpg adapter only binds a portal here. A statement with
    # no columns must be explicitly executed before SQLAlchemy closes its cursor.
    adapted = cursor._adapt_connection
    try:
        prepared, columns = await_only(
            adapted._prepare(statement, cursor._invalidate_schema_cache_asof)
        )
        if columns:
            return False
        cursor._rowcount = await_only(_execute_columnless(adapted, prepared, parameters))
    except (PostgresError, InterfaceError, OSError, TimeoutError) as error:
        cursor._handle_exception(error)
        raise
    context._is_server_side = False
    return True


async def _execute_columnless(adapted: Any, prepared: Any, parameters: tuple[Any, ...]) -> int:
    # asyncpg describes both DML without RETURNING and SELECT with zero columns as
    # empty metadata. Bounded portal execution handles both using the command tag.
    if adapted._transaction is None:
        await adapted._start_transaction()
    portal = await prepared.cursor(*parameters)
    total = 0
    try:
        protocol = portal._connection._protocol
        while True:
            rows, status, done = await protocol.execute(
                portal._state, portal._portal_name, 50, True, None
            )
            total += len(rows)
            if total > SQL_ROWS or done:
                break
    finally:
        original = sys.exception()
        try:
            await finish_plugin_cleanup(portal._close_portal(None))
        except (PostgresError, InterfaceError, OSError, TimeoutError) as cleanup_error:
            if original is None:
                raise
            raise original from cleanup_error
    if total > SQL_ROWS:
        raise SqlError("sql_result_budget")
    if total:
        return total
    count = re.fullmatch(rb"(?:SELECT|UPDATE|DELETE|MERGE|INSERT \d+) (\d+)", status or b"")
    return int(count[1]) if count else -1


async def finish_plugin_cleanup[T](cleanup: Coroutine[Any, Any, T]) -> T:
    """Wait for database cleanup despite repeated cancellation of its owner."""
    pending = asyncio.create_task(cleanup)
    cancelled: asyncio.CancelledError | None = None
    while not pending.done():
        try:
            await asyncio.wait((pending,))
        except asyncio.CancelledError as error:
            if cancelled is None:
                cancelled = error
    if cancelled is not None:
        raise cancelled from (None if pending.cancelled() else pending.exception())
    return pending.result()


def plugin_portal_cleanup(cursor: object) -> Callable[[], None] | None:
    if not isinstance(cursor, AsyncAdapt_asyncpg_ss_cursor):
        return None
    portal: Any = cursor._cursor
    if portal is None:
        return None

    def close() -> None:
        await_only(portal._close_portal(None))

    return close


_port_deadline: ContextVar[tuple[PostgreSQL, AsyncEngine, float, asyncio.Task | None] | None] = (
    ContextVar("plugin_port_deadline", default=None)
)

type CheckoutTimer = tuple[AsyncEngine | None, asyncio.Task | None, asyncio.Timeout]
_checkout_timers: ContextVar[tuple[CheckoutTimer, ...]] = ContextVar(
    "plugin_checkout_timers", default=()
)


@asynccontextmanager
async def first_plugin_checkout(engine: AsyncEngine | None, deadline: float):
    """Stop the acquisition timer on the first connection in the owning task."""
    if asyncio.get_running_loop().time() >= deadline:
        raise CheckoutUnavailable()
    timer = asyncio.timeout_at(deadline)
    scope = (engine, asyncio.current_task(), timer)
    token = _checkout_timers.set((*_checkout_timers.get(), scope))
    try:
        async with timer:
            yield
    except PoolTimeout:
        if timer.when() is not None:
            raise CheckoutUnavailable() from None
        raise
    except TimeoutError:
        if timer.expired():
            raise CheckoutUnavailable() from None
        raise
    finally:
        _checkout_timers.reset(token)


@event.listens_for(Engine, "engine_connect")
def _plugin_checkout_complete(connection: Connection) -> None:
    for engine, owner, timer in _checkout_timers.get():
        if (engine is None or connection.engine is engine.sync_engine) and (
            asyncio.current_task() is owner and timer.when() is not None and not timer.expired()
        ):
            timer.reschedule(None)


@dataclass
class PluginPortCommits:
    engine: AsyncEngine | None
    owner: asyncio.Task | None = field(default_factory=asyncio.current_task)
    sessions: set[Session] = field(default_factory=set)
    connections: dict[Connection, tuple[Session, int | None]] = field(default_factory=dict)
    pending: set[Session] = field(default_factory=set)
    observed: bool = False
    confirmed: bool = False

    @contextmanager
    def observe(self):
        token = _port_commits.set(self)
        try:
            yield
        finally:
            _port_commits.reset(token)


_port_commits: ContextVar[PluginPortCommits | None] = ContextVar(
    "plugin_port_commits", default=None
)


def _active_port_commits() -> PluginPortCommits | None:
    scope = _port_commits.get()
    return scope if scope is not None and asyncio.current_task() is scope.owner else None


@event.listens_for(Session, "after_transaction_create")
def _observe_port_session(session: Session, transaction: SessionTransaction) -> None:
    scope = _active_port_commits()
    if scope is not None and transaction.parent is None:
        scope.sessions.add(session)


@event.listens_for(Session, "after_begin")
def _observe_port_connection(
    session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    scope = _port_commits.get()
    if scope is None or session not in scope.sessions or transaction.parent is not None:
        return
    if scope.engine is None or connection.engine is scope.engine.sync_engine:
        scope.connections[connection] = (session, None)
        scope.observed = True


@event.listens_for(Engine, "before_cursor_execute")
def _observe_port_statement(
    connection: Connection,
    cursor: Any,
    statement: str,
    parameters: Any,
    context: Any,
    executemany: bool,
) -> None:
    scope = _port_commits.get()
    if scope is None or connection not in scope.connections:
        return
    session, before = scope.connections[connection]
    if before is not None:
        return
    if not re.match(r"\s*(SELECT|WITH|INSERT|UPDATE|DELETE|MERGE)\b", statement, re.IGNORECASE):
        return
    # Leave SET TRANSACTION first. Do not observe the probe itself.
    del scope.connections[connection]
    marker = database(connection).plugin_connection_write_marker(connection)
    scope.connections[connection] = (session, marker)


@event.listens_for(Engine, "commit")
def _observe_port_commit(connection: Connection) -> None:
    # async_sessionmaker.begin() can finish in a shielded child task. The exact
    # connection was registered by the port owner when its session began.
    scope = _port_commits.get()
    if scope is None or connection not in scope.connections:
        return
    session, before = scope.connections[connection]
    if (
        before is not None
        and database(connection).plugin_connection_write_marker(connection) > before
    ):
        scope.pending.add(session)


@event.listens_for(Session, "after_commit")
def _confirm_port_commit(session: Session) -> None:
    scope = _port_commits.get()
    if scope is not None and session in scope.pending and not session.in_nested_transaction():
        scope.confirmed = True
        scope.pending.remove(session)


@event.listens_for(Session, "after_begin")
def _limit_plugin_port(
    _session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    scope = _port_deadline.get()
    if scope is None or transaction.parent is not None:
        return
    dialect, engine, deadline, owner = scope
    if connection.engine is engine.sync_engine and asyncio.current_task() is owner:
        target = AsyncConnection(engine, connection)
        await_only(dialect.plugin_transaction_limits(target, deadline, initial=True))


# Only PostgreSQL is installed by the application. Test adapters live under tests/support.
DATABASES: dict[str, PostgreSQL] = {"postgresql": PostgreSQL()}


def for_dialect(name: str) -> PostgreSQL:
    try:
        return DATABASES[name]
    except KeyError:
        raise RuntimeError(f"Unsupported database dialect: {name}") from None


def for_bind(bind) -> PostgreSQL:
    return for_dialect(bind.dialect.name)


def database(target: Any) -> PostgreSQL:
    """Resolve SQL primitives and decorated operations through the same binding rules.

    Sessions and Alembic operations expose get_bind(); session factories keep their
    engine in kw. Engines and connections already carry their dialect. An unbound
    factory uses the production implementation, which can handle a dry run without
    opening a connection. A bound target always goes through the dialect registry.
    """
    if hasattr(target, "get_bind"):
        bind = target.get_bind()
    elif hasattr(target, "kw"):
        bind = target.kw.get("bind")
    else:
        bind = target
    if bind is None:
        return DATABASES["postgresql"]
    return for_bind(bind)


def dialect_insert(session: AsyncSession, table):
    return database(session).insert(table)


def database_operation[**P, R](operation: Callable[P, R]) -> Callable[P, R]:
    """Dispatch a database-specific operation through the same adapter as SQL primitives.

    The first argument is a session, a session factory, an engine or migration operations.
    The default adapter always executes the PostgreSQL implementation. Tests install
    alternate implementations; these do not enter the production import graph.
    """

    first_parameter = next(iter(signature(operation).parameters))

    @wraps(operation)
    def dispatch(*args: P.args, **kwargs: P.kwargs) -> R:
        target: Any = args[0] if args else kwargs[first_parameter]
        return database(target).implementation(operation)(*args, **kwargs)

    return dispatch
