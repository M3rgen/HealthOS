"""CALL-owned transaction, batch, replay and work leases."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
)
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import count
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugin_sdk_protocol import SdkError
from app.core.plugin_wire import MAX_ID
from app.db import plugin_connection_credits
from app.db.dialect import database
from app.db.plugin_sql import plugin_unit

IDLE_SECONDS = 5

# Keep the existing imports for callers while checkout policy lives with the database.
ConnectionCredits = plugin_connection_credits.ConnectionCredits
checkout_deadline = plugin_connection_credits.checkout_deadline
checkout_wait = plugin_connection_credits.checkout_wait
connection_credits = plugin_connection_credits.connection_credits


class HandleKind(StrEnum):
    TRANSACTION = "transaction"
    BATCH = "batch"
    REPLAY = "replay"
    WORK = "work"


class HandleSequence:
    """Every broker draws from the same process-wide sequence."""

    _counter = count(1)

    def issue(self) -> int:
        ident = next(HandleSequence._counter)
        if ident > MAX_ID:
            raise SdkError("runtime_capacity")
        return ident


@dataclass(slots=True)
class Handle:
    kind: HandleKind
    origin: tuple[str, int] | None
    value: Any = field(repr=False)
    resource: AbstractAsyncContextManager | None = field(repr=False)
    parent: int | None = None
    busy: bool = False
    external: bool = False
    touched: float = 0.0


@dataclass(frozen=True, slots=True)
class HandleRegistration:
    kind: HandleKind
    value: Any = field(repr=False)
    resource: AbstractAsyncContextManager | None = field(default=None, repr=False)
    parent: int | None = None
    external: bool = False


class TransactionHandles:
    """Every resource is opened, used and unwound in the CALL's owning task."""

    def __init__(
        self, sequence: HandleSequence, expires: Callable[[], None], *, borrowed: bool = False
    ) -> None:
        self._sequence = sequence
        self._expires = expires
        self._handles: dict[int, Handle] = {}
        self._origin: tuple[str, int] | None = None
        self._owner = asyncio.current_task()
        self._timer: asyncio.TimerHandle | None = None
        self._watching = False
        self._borrowed = borrowed
        self._borrowed_touched = 0.0
        self._borrowed_busy = 0

    def bind(self, epoch: str, call: int) -> None:
        origin = epoch, call
        if self._origin is None:
            self._origin = origin
            for handle in self._handles.values():
                handle.origin = origin
        elif self._origin != origin:
            raise SdkError("sdk_unavailable")

    @property
    def has_database(self) -> bool:
        return any(handle.kind is not HandleKind.WORK for handle in self._handles.values())

    def _owner_check(self) -> None:
        if self._owner is not asyncio.current_task():
            raise SdkError("transaction_busy")

    def _root(self, ident: int) -> int | None:
        if self._borrowed:
            return None
        while (parent := self._handles[ident].parent) is not None:
            ident = parent
        return ident

    def watch(self) -> None:
        self._watching = True
        now = asyncio.get_running_loop().time()
        self._borrowed_touched = now
        for handle in self._handles.values():
            handle.touched = now
        self._refresh()

    def _refresh(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        busy = {
            self._root(ident)
            for ident, handle in self._handles.items()
            if handle.busy and handle.kind is not HandleKind.WORK
        }
        deadlines = [
            handle.touched + IDLE_SECONDS
            for ident, handle in self._handles.items()
            if handle.kind is not HandleKind.WORK and self._root(ident) not in busy
        ]
        if self._borrowed:
            deadlines = (
                []
                if self._borrowed_busy or None in busy
                else [self._borrowed_touched + IDLE_SECONDS]
            )
        self._timer = (
            asyncio.get_running_loop().call_at(min(deadlines), self._expires)
            if deadlines and self._watching
            else None
        )

    @contextmanager
    def borrowed_activity(self) -> Iterator[None]:
        if not self._borrowed:
            yield
            return
        self._borrowed_busy += 1
        self._refresh()
        try:
            yield
        finally:
            self._borrowed_busy -= 1
            self._borrowed_touched = asyncio.get_running_loop().time()
            self._refresh()

    def _add(self, registration: HandleRegistration, *, ident: int | None = None) -> int:
        self._owner_check()
        if ident is None:
            ident = self._sequence.issue()
        self._handles[ident] = Handle(
            registration.kind,
            self._origin,
            registration.value,
            registration.resource,
            registration.parent,
            external=registration.external,
            touched=asyncio.get_running_loop().time(),
        )
        self._refresh()
        return ident

    def get(self, ident: int, kind: HandleKind) -> Handle:
        handle = self._handles.get(ident)
        if handle is None or handle.kind is not kind or handle.origin != self._origin:
            raise SdkError("invalid_plugin_transaction")
        if handle.busy:
            raise SdkError("transaction_busy")
        self._owner_check()
        return handle

    def adopt(self, kind: HandleKind, value: Any, *, parent: int | None = None) -> int:
        return self._add(HandleRegistration(kind, value, parent=parent, external=True))

    async def open(
        self, kind: HandleKind, resource: AbstractAsyncContextManager, *, parent: int | None = None
    ) -> int:
        self._owner_check()
        ident = self._sequence.issue()
        value = await resource.__aenter__()
        return self._add(HandleRegistration(kind, value, resource, parent), ident=ident)

    @asynccontextmanager
    async def command(self, ident: int, kind: HandleKind) -> AsyncIterator[Any]:
        handle = self.get(ident, kind)
        root = self._root(ident)
        related = (
            [handle]
            if kind is HandleKind.WORK
            else [
                entry
                for key, entry in self._handles.items()
                if entry.kind is not HandleKind.WORK and self._root(key) == root
            ]
        )
        if any(entry.busy for entry in related):
            raise SdkError("transaction_busy")
        handle.busy = True
        self._refresh()
        try:
            yield handle.value
        finally:
            handle.busy = False
            now = asyncio.get_running_loop().time()
            for entry in related:
                entry.touched = now
            self._refresh()

    async def end(self, ident: int, kind: HandleKind, *, ok: bool) -> None:
        if self.get(ident, kind).external:
            raise SdkError("invalid_plugin_transaction")
        if any(item.parent == ident for item in self._handles.values()):
            raise SdkError("transaction_busy")
        async with self.command(ident, kind):
            await self._close(ident, None if ok else SdkError("transaction_closed"))

    async def _close(self, ident: int, error: BaseException | None) -> None:
        handle = self._handles[ident]
        try:
            if handle.resource is not None:
                await handle.resource.__aexit__(type(error) if error else None, error, None)
        finally:
            del self._handles[ident]
            self._refresh()

    async def finish(self) -> bool:
        """Unwind every entry even if closing an inner cursor raises."""
        self._owner_check()
        self._watching = False
        self._refresh()
        dirty = any(
            handle.kind is not HandleKind.WORK and not handle.external
            for handle in self._handles.values()
        )
        error = SdkError("transaction_closed")
        async with AsyncExitStack() as stack:
            for ident in reversed(self.unwind_order()):
                stack.push_async_callback(self._close, ident, error)
        return dirty

    def unwind_order(self) -> list[int]:
        return [
            ident
            for kind in (
                HandleKind.REPLAY,
                HandleKind.BATCH,
                HandleKind.TRANSACTION,
                HandleKind.WORK,
            )
            for ident, handle in reversed(self._handles.items())
            if handle.kind is kind
        ]


@asynccontextmanager
async def borrowed_savepoint(
    session: AsyncSession, *, deadline: float | None = None
) -> AsyncIterator[None]:
    """The delivery owner retains its transaction and physical checkout."""
    limits = database(session).plugin_borrowed_limits(session, deadline) if deadline else None
    async with plugin_unit(session, nested=True, limits=limits):
        yield
