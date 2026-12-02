"""Connection-local consent for one exact, effectful plugin tool dispatch."""

import asyncio
import hashlib
import json
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from app.core.plugin_types import DEFAULT_BUDGETS


class ToolRefused(ValueError):
    """A fixed, public refusal code."""


def wire(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


@dataclass(frozen=True)
class Binding:
    session: str
    thread: str
    catalog: str
    tool: str
    arguments_sha256: str
    destination: str

    @staticmethod
    def for_call(
        session: str, thread: str, catalog: str, tool: str, arguments: object, destination: str
    ) -> "Binding":
        return Binding(
            session, thread, catalog, tool, hashlib.sha256(wire(arguments)).hexdigest(), destination
        )


@dataclass
class Pending:
    binding: Binding
    deadline: float
    event: asyncio.Event
    loop: asyncio.AbstractEventLoop
    current: Callable[[], bool]
    confirmed: bool = False


class ToolGrants:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock, self._lock = clock, threading.Lock()
        self._pending: dict[str, Pending] = {}

    def propose(
        self, binding: Binding, *, current: Callable[[], bool] = lambda: True
    ) -> tuple[str, asyncio.Event]:
        if not binding.session or not binding.destination:
            raise ToolRefused("confirmation_unavailable")
        with self._lock:
            now = self._clock()
            self._pending = {k: v for k, v in self._pending.items() if v.deadline > now}
            if len(self._pending) >= 128:
                raise ToolRefused("confirmation_capacity")
            operation = secrets.token_urlsafe(32)
            item = Pending(
                binding,
                now + DEFAULT_BUDGETS.grant_seconds,
                asyncio.Event(),
                asyncio.get_running_loop(),
                current,
            )
            self._pending[operation] = item
            return operation, item.event

    def confirm(self, operation_id: str, session: str) -> bool:
        with self._lock:
            item = self._pending.get(operation_id)
            if (
                item is None
                or not session
                or item.binding.session != session
                or item.confirmed
                or not item.current()
                or self._clock() >= item.deadline
            ):
                return False
            item.confirmed = True
            try:
                item.loop.call_soon_threadsafe(item.event.set)
            except RuntimeError:
                self._pending.pop(operation_id, None)
                return False
            return True

    def consume(self, operation: str, binding: Binding, authorized: Callable[[], bool]) -> None:
        with self._lock:
            item = self._pending.pop(operation, None)
            if (
                item is None
                or self._clock() >= item.deadline
                or not item.confirmed
                or item.binding != binding
                or not authorized()
            ):
                raise ToolRefused("confirmation_invalid")

    def discard(self, operation: str) -> None:
        with self._lock:
            self._pending.pop(operation, None)
