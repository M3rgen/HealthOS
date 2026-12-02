"""Run ownership acquisition: refusals without a slot, and backoff while waiters are parked.

The PostgreSQL session lock itself is in tests/integration; a scripted lock answers the
try-lock here, so the slot and backoff decisions of ``_acquire`` are observable.
"""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db import ownership


class Lock:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def attempt(self):
        self.calls.append("attempt")
        return self.answers.pop(0)

    async def release(self):
        self.calls.append("release")

    async def wait(self):
        self.calls.append("wait")


async def test_a_nonblocking_attempt_never_queues_behind_a_full_limit():
    quota = ownership._Quota(1)
    await quota.owners.acquire()
    lock = Lock(True)
    assert not await ownership._acquire(quota, lock, wait=False, announced=False)
    assert lock.calls == []


async def test_a_busy_key_waits_with_backoff_while_another_waiter_is_parked(monkeypatch):
    monkeypatch.setattr(ownership, "FIRST_BACKOFF", 0.001)
    sleeps = []
    original = asyncio.sleep

    async def sleep(delay):
        sleeps.append(delay)
        await original(0)

    monkeypatch.setattr(ownership.asyncio, "sleep", sleep)
    quota = ownership._Quota(1)
    await quota.parked.acquire()  # another key's waiter holds the only parking place
    lock = Lock(False, False, True)
    assert await ownership._acquire(quota, lock, wait=True, announced=True)
    # Each refusal released its connection and backed off for a growing, jittered delay.
    assert lock.calls == ["attempt", "release", "attempt", "release", "attempt"]
    assert len(sleeps) == 2 and sleeps[1] <= 0.002 and sleeps[0] <= 0.001
    assert quota.owners.locked()  # the granted run holds its slot


async def test_a_failed_attempt_keeps_no_slot():
    class Failing(Lock):
        async def attempt(self):
            raise OSError("synthetic")

    quota = ownership._Quota(1)
    with pytest.raises(OSError):
        await ownership._acquire(quota, Failing(), wait=True, announced=False)
    assert not quota.owners.locked()


async def test_ownership_needs_an_engine_and_a_lock_needs_a_connection():
    with pytest.raises(TypeError, match="engine-bound session factory"):
        async with ownership.run_ownership(async_sessionmaker(), "steps"):
            pass
    lock = ownership._PostgresLock(None, 1, "steps")
    with pytest.raises(RuntimeError, match="no connection before its first attempt"):
        await lock.wait()
    await lock.release()  # nothing to release: no error
