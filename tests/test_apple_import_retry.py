"""Replaying a failed Apple transaction preserves evidence, counters and errors."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from support.apple_import import chunks, count, run, xml

from app.db import conflicts
from app.models.apple import AppleImport, AppleRawRecord, AppleSource
from app.models.health import Steps
from app.services.providers import apple_normalize
from app.sync import errors


class DriverError(Exception):
    def __init__(self, state: str, constraint: str | None = None):
        super().__init__("synthetic driver detail")
        self.sqlstate = state
        self.__cause__ = NativeConstraint(constraint) if constraint else None


class NativeConstraint(Exception):
    def __init__(self, constraint: str):
        super().__init__("synthetic constraint diagnostic")
        self.constraint_name = constraint


@pytest.mark.parametrize(
    "state,constraint,failures,retried",
    [
        ("40P01", None, 1, True),
        ("40001", None, 1, True),
        ("23505", "pk_apple_sources", 1, True),
        ("23505", "uq_synthetic_version", 1, False),
        ("23514", "synthetic_check", 1, False),
        ("40P01", None, 4, True),
    ],
)
async def test_transaction_retry_is_bounded_and_never_counts_failed_writes(
    sessions, monkeypatch, state, constraint, failures, retried
):
    sql_error = IntegrityError if state.startswith("23") else DBAPIError
    real_normalize = apple_normalize.normalize_records
    tries = 0
    monkeypatch.setattr(conflicts, "CONFLICT_BACKOFF", 0)

    async def fail_before_commit(session, records):
        nonlocal tries
        tries += 1
        stats = await real_normalize(session, records)
        if tries <= failures:
            raise sql_error("synthetic statement", {}, DriverError(state, constraint))
        return stats

    monkeypatch.setattr(apple_normalize, "normalize_records", fail_before_commit)
    succeeded = retried and failures < errors.CONFLICT_ATTEMPTS
    if succeeded:
        result = await run(sessions, chunks(xml(2)))
        assert result["records_read"] == result["records_new"] == result["rows_written"] == 2
        assert tries == 2
    else:
        with pytest.raises(sql_error):
            await run(sessions, chunks(xml(2)))
        assert tries == (errors.CONFLICT_ATTEMPTS if retried else 1)

    expected = 2 if succeeded else 0
    assert await count(sessions, AppleRawRecord) == await count(sessions, Steps) == expected
    async with sessions() as session:
        item = await session.scalar(select(AppleImport))
        assert item.status == ("done" if succeeded else "failed")
        assert item.records_read == item.records_new == item.rows_written == expected
        assert await session.scalar(select(AppleSource.records)) == (2 if succeeded else None)
        assert item.error == (None if succeeded else "archive_unavailable")


def test_psycopg_primary_key_diagnostic_uses_the_native_constraint_name():
    class PsycopgShape(Exception):
        sqlstate = "23505"
        diag = SimpleNamespace(constraint_name="apple_imports_pkey")

    assert errors.primary_key_collision(IntegrityError(None, None, PsycopgShape()))


async def test_a_commit_conflict_replays_the_batch_without_advancing_progress(
    sessions, monkeypatch
):
    from sqlalchemy import event

    from app.services.providers import apple_import

    normalize = apple_normalize.normalize_records
    commits = 0
    saved = []

    async def mark(session, records):
        session.info["fixture_batch"] = True
        return await normalize(session, records)

    def fail_first_commit(session):
        nonlocal commits
        if session.info.get("fixture_batch"):
            commits += 1
            if commits == 1:
                raise DBAPIError("synthetic commit", {}, DriverError("40001"))

    batch = apple_import._archive_batch

    async def observe(owner, records, progress, source):
        await batch(owner, records, progress, source)
        saved.append(progress.counters())

    monkeypatch.setattr(apple_normalize, "normalize_records", mark)
    monkeypatch.setattr(apple_import, "_archive_batch", observe)
    monkeypatch.setattr(conflicts, "CONFLICT_BACKOFF", 0)
    target = sessions.class_.sync_session_class
    event.listen(target, "before_commit", fail_first_commit)
    try:
        result = await run(sessions, chunks(xml(2)))
    finally:
        event.remove(target, "before_commit", fail_first_commit)
    assert commits == 2
    assert saved == [dict(bytes_read=len(xml(2)), records_read=2, records_new=2, rows_written=2)]
    assert result["records_read"] == result["records_new"] == 2
    assert await count(sessions, AppleRawRecord) == await count(sessions, Steps) == 2
    async with sessions() as session:
        assert await session.scalar(select(AppleSource.records)) == 2
