"""Shared checkout credits for plugin-owned and borrowed database units."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.core.plugin_sdk_protocol import CheckoutUnavailable

CHECKOUT_SECONDS = 0.25


def checkout_deadline(deadline: float) -> float:
    return min(deadline, asyncio.get_running_loop().time() + CHECKOUT_SECONDS)


@asynccontextmanager
async def checkout_wait(deadline: float) -> AsyncIterator[None]:
    if asyncio.get_running_loop().time() >= deadline:
        raise CheckoutUnavailable()
    timer = asyncio.timeout_at(deadline)
    try:
        async with timer:
            yield
    except PoolTimeout:
        raise CheckoutUnavailable() from None
    except TimeoutError:
        if timer.expired():
            raise CheckoutUnavailable() from None
        raise


_shared_credit: ContextVar[tuple[ConnectionCredits, asyncio.Task | None] | None] = ContextVar(
    "plugin_shared_checkout", default=None
)


class ConnectionCredits:
    def __init__(self, pool_size: int) -> None:
        self.limit = min(4, max(1, pool_size // 3))
        self._slots = asyncio.BoundedSemaphore(self.limit)

    @asynccontextmanager
    async def take(
        self, deadline: float, *, passing: bool = False, independent: bool = False
    ) -> AsyncIterator[float]:
        owner = (self, asyncio.current_task())
        ends = checkout_deadline(deadline)
        if not independent and _shared_credit.get() == owner:
            yield ends
            return
        async with checkout_wait(ends):
            await self._slots.acquire()
        token = _shared_credit.set(owner if passing else None) if passing or independent else None
        try:
            yield ends
        finally:
            if token is not None:
                _shared_credit.reset(token)
            self._slots.release()


_pool_credits: WeakKeyDictionary[Any, ConnectionCredits] = WeakKeyDictionary()


def connection_credits(sessions: Any) -> ConnectionCredits:
    pool = sessions.kw["bind"].pool
    existing = _pool_credits.get(pool)
    if existing is None:
        size = getattr(pool, "size", None)
        pool_size = size() if callable(size) else 1
        existing = ConnectionCredits(pool_size if isinstance(pool_size, int) else 1)
        _pool_credits[pool] = existing
    return existing
