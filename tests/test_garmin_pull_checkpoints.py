"""Garmin pull bookkeeping: fenced transactions, the final chunk, failures and the checkpoint."""

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy.exc import DBAPIError

from app.db.contracts import OwnershipLost
from app.garmin.client import GarminError
from app.models.garmin import GarminPullState
from app.services.providers.garmin_checkpoints import Checkpoints, Fenced

NOW = datetime(2026, 5, 4, 9, tzinfo=UTC)
SINCE, UNTIL = date(2026, 5, 1), date(2026, 5, 3)


def utc(moment):
    return moment if moment is None or moment.tzinfo else moment.replace(tzinfo=UTC)


async def state(sessions, kind="sleep"):
    async with sessions() as session:
        return await session.get(GarminPullState, kind)


class Broken:
    """A transaction source whose connection fails as the driver reports it."""

    def __init__(self, invalidated):
        self.invalidated = invalidated

    @asynccontextmanager
    async def begin(self):
        raise DBAPIError(
            "COMMIT", None, OSError("synthetic"), connection_invalidated=self.invalidated
        )
        yield


async def test_a_lost_connection_is_lost_ownership_other_errors_pass():
    with pytest.raises(OwnershipLost, match="connection was lost"):
        async with Fenced(Broken(True)).begin():
            pass
    with pytest.raises(DBAPIError):
        async with Fenced(Broken(False)).begin():
            pass


async def test_fenced_transactions_commit(sessions):
    async with Fenced(sessions).begin() as session:
        session.add(GarminPullState(kind="sleep", last_error="kept"))
    assert (await state(sessions)).last_error == "kept"


async def test_the_final_chunk_finishes_only_this_runs_bounds(sessions):
    checkpoints = Checkpoints(lambda: NOW)
    assert await checkpoints.checkpoint(sessions, "sleep", SINCE, UNTIL) == SINCE
    await checkpoints.advance(sessions, "sleep", SINCE, UNTIL, SINCE)
    with pytest.raises(OwnershipLost, match="another run"):
        await checkpoints.finish(sessions, "sleep", NOW, None, (SINCE, UNTIL + timedelta(1), SINCE))
    with pytest.raises(OwnershipLost, match="changed during normalization"):
        await checkpoints.finish(sessions, "sleep", NOW, None, (SINCE, UNTIL, SINCE))
    published = []

    async def record(session, summary):
        published.append(summary)

    final = (SINCE, UNTIL, SINCE + timedelta(1))
    await checkpoints.finish(sessions, "sleep", NOW, (record, "summary"), final)
    found = await state(sessions)
    assert found.backfill_next is None
    assert utc(found.last_attempt_at) == utc(found.last_success_at) == NOW
    assert published == ["summary"]
    # A concurrent retry already finished these bounds: nothing is published twice.
    await checkpoints.finish(sessions, "sleep", NOW + timedelta(1), (record, "again"), final)
    assert published == ["summary"]
    assert utc((await state(sessions)).last_success_at) == NOW


async def test_finishing_never_moves_times_backwards(sessions):
    checkpoints = Checkpoints(lambda: NOW)
    await checkpoints.mark(sessions, "sleep", success=True)
    await checkpoints.finish(sessions, "sleep", NOW - timedelta(hours=1), None)
    found = await state(sessions)
    assert utc(found.last_attempt_at) == utc(found.last_success_at) == NOW
    await checkpoints.finish(sessions, "sleep", NOW + timedelta(hours=1), None)
    assert utc((await state(sessions)).last_success_at) == NOW + timedelta(hours=1)


async def test_failures_are_recorded_without_values_and_survive_a_lost_owner(sessions, caplog):
    checkpoints = Checkpoints(lambda: NOW)
    error = await checkpoints.record_failure(
        sessions, "sleep", GarminError("Garmin answered 503"), "GARMIN_KIND_FAILED"
    )
    assert error == "Garmin answered 503"
    assert (await state(sessions)).last_error == "Garmin answered 503"
    error = await checkpoints.record_failure(
        sessions, "sleep", ValueError("synthetic value 72"), "GARMIN_KIND_FAILED"
    )
    assert error == "ValueError"
    found = await state(sessions)
    assert found.last_error == "ValueError" and utc(found.last_error_at) == NOW
    assert "synthetic value 72" not in caplog.text
    # The owner's connection is gone: nothing is written, the failure is still reported.
    error = await checkpoints.record_failure(
        Fenced(Broken(True)), "sleep", ValueError("lost"), "GARMIN_KIND_FAILED"
    )
    assert error == "ValueError"


async def test_the_checkpoint_resumes_restarts_and_belongs_to_its_bounds(sessions):
    checkpoints = Checkpoints(lambda: NOW)
    assert await checkpoints.checkpoint(sessions, "sleep", SINCE, UNTIL) == SINCE
    await checkpoints.advance(sessions, "sleep", SINCE, UNTIL, SINCE + timedelta(1))
    assert await checkpoints.checkpoint(sessions, "sleep", SINCE, UNTIL) == UNTIL
    await checkpoints.advance(sessions, "sleep", SINCE, UNTIL, UNTIL)
    assert await checkpoints.checkpoint(sessions, "sleep", SINCE, UNTIL) is None  # finished
    later = UNTIL + timedelta(days=5)
    assert await checkpoints.checkpoint(sessions, "sleep", SINCE, later) == SINCE  # new bounds
    with pytest.raises(OwnershipLost, match="another run"):
        await checkpoints.advance(sessions, "sleep", SINCE, UNTIL, SINCE)
