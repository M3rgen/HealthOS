"""The migration session lock: try, release the snapshot, poll until a deadline, always discard.

The advisory lock itself is PostgreSQL's; a scripted connection answers the try-lock so the
retry, deadline and discard decisions are observable.
"""

import pytest

from app.db import migration_lock


class Connection:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def scalar(self, statement, parameters):
        self.calls.append(("try", str(statement), parameters))
        return self.answers.pop(0)

    def rollback(self):
        self.calls.append(("rollback",))

    def invalidate(self):
        self.calls.append(("invalidate",))

    def close(self):
        self.calls.append(("close",))


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(migration_lock, "MIGRATION_LOCK_POLL", 0.001)


def test_the_lock_is_retried_until_granted_and_the_connection_discarded(fast):
    connection = Connection(False, False, True)
    with migration_lock.migration_session_lock(connection):
        held = list(connection.calls)
    tries = [call for call in held if call[0] == "try"]
    assert len(tries) == 3
    assert "pg_try_advisory_lock" in tries[0][1]
    assert tries[0][2] == {"key": migration_lock.MIGRATION_LOCK_KEY}
    # Every try releases its snapshot; the physical connection never returns to the pool.
    assert held.count(("rollback",)) == 3
    assert connection.calls[-2:] == [("invalidate",), ("close",)]


def test_a_lock_held_past_the_deadline_refuses_and_still_discards(fast, monkeypatch):
    monkeypatch.setattr(migration_lock, "MIGRATION_LOCK_WAIT", 0.005)
    connection = Connection(*([False] * 1000))
    with pytest.raises(RuntimeError, match="Another migration is running on this database"):
        with migration_lock.migration_session_lock(connection):
            pytest.fail("the body must not run without the lock")
    assert connection.calls[-2:] == [("invalidate",), ("close",)]


def test_a_failing_migration_body_still_discards_the_connection():
    connection = Connection(True)
    with pytest.raises(ValueError, match="synthetic"):
        with migration_lock.migration_session_lock(connection):
            raise ValueError("synthetic")
    assert connection.calls[-2:] == [("invalidate",), ("close",)]


def test_the_lock_key_spells_the_product_name():
    assert migration_lock.MIGRATION_LOCK_KEY.to_bytes(8, "big") == b"HEALTHOS"
