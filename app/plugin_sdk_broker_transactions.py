"""Database ownership and commit acknowledgement for broker commands."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.plugin_sdk_protocol import SdkError
from app.db.dialect import PluginPortCommits, database, first_plugin_checkout
from app.db.plugin_commit import COMMIT_ERRORS, commit_ack_lost
from app.db.plugin_connection_credits import checkout_wait
from app.db.plugin_sql import close_plugin_session, plugin_unit
from app.services.operations.plugin_sending import SendError


@dataclass(slots=True)
class CommitState:
    confirmed: bool = False
    unknown: bool = False
    possible: bool = False

    @property
    def may_have_committed(self) -> bool:
        return self.confirmed or self.unknown or self.possible

    def interrupted(self, error: BaseException, *, writing: bool) -> None:
        if writing and commit_ack_lost(error):
            self.unknown = True
            raise SdkError("outcome_unknown") from None

    @asynccontextmanager
    async def unit(
        self, session: AsyncSession, checkout: float, *, writable: bool = True
    ) -> AsyncIterator[None]:
        """Record entry to COMMIT separately from its driver acknowledgement."""
        adapter = database(session)
        entering_commit = False
        try:
            async with plugin_unit(session):
                async with checkout_wait(checkout):
                    await session.connection()
                before = await adapter.plugin_write_marker(session) if writable else 0
                yield
                if writable:
                    await session.flush()
                    entering_commit = await adapter.plugin_write_marker(session) > before
        except asyncio.CancelledError:
            self.unknown |= entering_commit
            raise
        except COMMIT_ERRORS as error:
            self.interrupted(error, writing=entering_commit)
            raise
        else:
            self.confirmed |= entering_commit


@asynccontextmanager
async def checked_out_unit(
    session: AsyncSession, checkout: float, commits: CommitState, *, readonly: bool = False
) -> AsyncIterator[AsyncSession]:
    async with (
        close_plugin_session(session),
        commits.unit(session, checkout, writable=not readonly),
    ):
        yield session


@asynccontextmanager
async def opaque_unit[T](
    resource: AbstractAsyncContextManager[T],
    checkout: float,
    deadline: float,
    commits: CommitState,
    *,
    engine: AsyncEngine | None,
    writable: bool = True,
) -> AsyncIterator[T]:
    """Track independent SDK owners that delegate to a different transaction factory."""
    writing = possible = False
    try:
        async with AsyncExitStack() as stack:
            async with first_plugin_checkout(engine, checkout):
                value = await stack.enter_async_context(resource)
                session = getattr(value, "session", None)
                if isinstance(session, AsyncSession):
                    await session.connection()
            if not isinstance(session, AsyncSession):
                yield value
                possible = writable
            else:
                adapter = database(session)
                await stack.enter_async_context(adapter.plugin_connection_scope(session))
                await adapter.plugin_transaction_limits(session, deadline)
                before = await adapter.plugin_write_marker(session) if writable else 0
                yield value
                if writable:
                    await session.flush()
                    writing = await adapter.plugin_write_marker(session) > before
    except asyncio.CancelledError:
        commits.unknown |= writing or possible
        raise
    except COMMIT_ERRORS as error:
        commits.interrupted(error, writing=writing or possible)
        raise
    else:
        commits.confirmed |= writing
        commits.possible |= possible


@dataclass(frozen=True, slots=True)
class PortDeadlines:
    checkout: float
    operation: float


async def independent_port[T](
    operation: Callable[[], Awaitable[T]],
    deadlines: PortDeadlines,
    commits: CommitState,
    *,
    engine: AsyncEngine | None,
    durable: bool,
    delivery: bool,
) -> T:
    limits = (
        database(engine).plugin_port_limits(engine, deadlines.operation)
        if engine
        else nullcontext()
    )
    observed = PluginPortCommits(engine)
    try:
        with limits, observed.observe() if durable else nullcontext():
            async with first_plugin_checkout(engine, deadlines.checkout):
                result = await operation()
    except COMMIT_ERRORS as error:
        commits.interrupted(error, writing=bool(observed.pending))
        raise
    except asyncio.CancelledError:
        commits.unknown |= bool(observed.pending)
        raise
    except SendError:
        commits.possible |= delivery and not observed.observed
        raise
    else:
        commits.possible |= durable and not observed.observed
    finally:
        commits.confirmed |= observed.confirmed
    return result
