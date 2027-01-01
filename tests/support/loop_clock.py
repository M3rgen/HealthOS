"""Expire asyncio deadlines by jumping the loop's own clock, with no real waiting.

A test that shortens a production budget to milliseconds is at the mercy of the machine: on a
loaded host a healthy read overruns the 20 ms too, and the test reports a timeout that never
happened. Here the budget keeps its real length and the fake stream decides when time has run
out: at its stall point it jumps the running loop's clock past every budget, so ``asyncio.timeout``
and ``loop.time()`` deadlines fire exactly there and nowhere else.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from weakref import WeakKeyDictionary

# Longer than every response or request budget in the application (RESPONSE_BODY_MAX_SECONDS).
PAST_ALL_BUDGETS = 3600.0

_offsets: WeakKeyDictionary[asyncio.AbstractEventLoop, list[float]] = WeakKeyDictionary()


def advance_loop_clock(seconds: float = PAST_ALL_BUDGETS) -> None:
    """Move the running loop's clock forward; due timers fire on its next iteration."""
    loop = asyncio.get_running_loop()
    offset = _offsets.get(loop)
    if offset is None:
        real, offset = loop.time, [0.0]
        _offsets[loop] = offset
        loop.time = lambda: real() + offset[0]  # type: ignore[method-assign]
    offset[0] += seconds


# Real seconds a stopped clock stands still. A wait that nothing ends then meets its deadline and
# fails its test; pytest's own timeout (60 s) would leave the fixtures on a stopped clock.
STOPPED_AT_MOST = 30.0


@contextmanager
def stopped_loop_clock() -> Iterator[None]:
    """Stop the running loop's clock: inside, only ``advance_loop_clock`` spends a budget.

    For a test whose reads must fit a production budget, or overrun it at one chosen step,
    however long the machine pauses.
    """
    advance_loop_clock(0.0)  # Installs the offset; jumps made while stopped stay in force after.
    loop = asyncio.get_running_loop()
    running, offset = loop.time, _offsets[loop]
    start = running() - offset[0]

    def stopped() -> float:
        overdue = running() - offset[0] - start - STOPPED_AT_MOST
        return start + offset[0] + max(0.0, overdue)

    loop.time = stopped  # type: ignore[method-assign]
    try:
        yield
    finally:
        loop.time = running  # type: ignore[method-assign]
