"""Fixed-size, process-local write budgets; restarting the app resets all of them."""

import math
import time
from collections.abc import Callable
from threading import Lock
from typing import Literal

from app.core.config import Settings
from app.core.plugin_types import DEFAULT_BUDGETS


class RequestBudget:
    """A fixed 60-second window, shared by all callers (no untrusted client keys).

    The first request after an expired window starts a new one. Rejections neither
    consume additional capacity nor extend the window. A fixed window permits a
    burst on either side of its boundary; it is not a rolling per-minute quota.
    Only three scalars change with traffic, regardless of addresses, UUIDs or headers;
    ``rejected`` counts refusals since startup, for status displays only.
    """

    def __init__(self, capacity: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.capacity = capacity
        self.clock = clock
        self._started = clock()
        self._used = 0
        self.rejected = 0
        self._lock = Lock()

    def retry_after(self, *, consume: bool = True) -> int | None:
        """Return the refusal delay. A check with consume=False leaves the window intact."""
        # Also atomic when an application is called from multiple threads/event loops.
        with self._lock:
            now = self.clock()
            if now - self._started >= 60:
                if not consume:
                    return None if self.capacity > 0 else 60
                self._started = now
                self._used = 0
            if self._used >= self.capacity:
                if consume:
                    self.rejected += 1
                return max(1, math.ceil(60 - (now - self._started)))
            if consume:
                self._used += 1
            return None


class PluginWriteBudget:
    """One fixed minute for authenticated plugin writes, including metric publications."""

    def __init__(self) -> None:
        self._count: dict[str, int] = {}
        self._reset_at = time.monotonic() + 60
        self._lock = Lock()

    def reserve(
        self, owner: str, limit: int, shared: RequestBudget | None = None
    ) -> tuple[Literal["plugin_write_budget", "write_budget"] | None, int | None]:
        with self._lock:
            now = time.monotonic()
            if now >= self._reset_at:
                self._count.clear()
                self._reset_at = now + 60
            count = self._count.get(owner, 0)
            if count >= min(limit, DEFAULT_BUDGETS.writes_per_minute):
                return "plugin_write_budget", None
            if shared is not None and (retry := shared.retry_after()) is not None:
                return "write_budget", retry
            self._count[owner] = count + 1
            return None, None


class WriteLimits:
    """Owned by one FastAPI application, independent of login sessions and runtimes.

    Global budgets keep memory constant and avoid trusting proxy headers. Webhook
    requests without the configured Authorization value spend their own budget, so an
    unauthenticated flood cannot starve Google's deliveries; ``webhook`` is spent only
    after the constant-time comparison passed. Multiple workers have independent
    budgets; no state is persisted or shared. Apple also separates authorized and
    unauthorized budgets and admits one authenticated delivery at a time.
    """

    def __init__(self, settings: Settings, clock: Callable[[], float] = time.monotonic) -> None:
        self.webhook = RequestBudget(settings.webhook_requests_per_minute, clock)
        self.webhook_unauthorized = RequestBudget(settings.webhook_requests_per_minute, clock)
        self.manual = RequestBudget(settings.manual_write_requests_per_minute, clock)
        self.apple_receiver = RequestBudget(settings.apple_receiver_requests_per_minute, clock)
        self.apple_unauthorized = RequestBudget(settings.apple_receiver_requests_per_minute, clock)
        self.apple_delivery = Lock()
