"""A Garmin backfill whose ownership is lost, whose kind fails before any request, or whose
final chunk publishes its completion only after it is finished."""

from datetime import date, timedelta

import pytest
from garmin_records import daily_steps
from sqlalchemy import select
from test_garmin_pull import Clock, service
from test_garmin_pull import fake as fake
from test_garmin_pull import key_file as key_file

from app.core.config import Settings
from app.db.contracts import OwnershipLost
from app.models.garmin import GarminPullState
from app.services.providers.garmin_pull import OWNERSHIP_LOST, GarminPull

SINCE, UNTIL = date(2026, 9, 1), date(2026, 9, 3)


async def test_a_lost_owner_leaves_the_checkpoint_to_its_replacement(sessions, fake, key_file):
    pull = service(sessions, fake, key_file, Clock())

    async def lost(owned, kind, since, until):
        raise OwnershipLost("synthetic replacement owner")

    pull.checkpoints.checkpoint = lost
    try:
        report = await pull.backfill(SINCE, UNTIL, kinds=["steps"])
    finally:
        await pull.aclose()
    assert report["kinds"]["steps"]["error"] == OWNERSHIP_LOST
    assert report["failed"] and fake.requests == []
    async with sessions() as session:
        assert (await session.scalars(select(GarminPullState))).all() == []


async def test_a_kind_failing_before_its_requests_is_recorded(sessions, fake, key_file):
    pull = service(sessions, fake, key_file, Clock())

    async def broken(owned, kind, since, until):
        raise ValueError("synthetic detail")

    pull.checkpoints.checkpoint = broken
    try:
        report = await pull.backfill(SINCE, UNTIL, kinds=["steps"])
    finally:
        await pull.aclose()
    assert report["kinds"]["steps"]["error"] == "ValueError"
    assert report["kinds"]["steps"]["requests"] == 0 and report["failed"]
    async with sessions() as session:
        state = await session.get(GarminPullState, "steps")
    assert state.last_error == "ValueError"


async def test_the_final_chunk_publishes_its_completion_once_finished(sessions, fake, key_file):
    pull = service(sessions, fake, key_file, Clock())
    days = [SINCE + timedelta(days=offset) for offset in range(3)]
    fake.bodies[f"/usersummary-service/stats/steps/daily/{SINCE}/{UNTIL}"] = [
        daily_steps(day) for day in days
    ]
    published = []

    async def record(session, summary):
        # Published in the transaction that finishes the bounds.
        state = await session.get(GarminPullState, "steps")
        published.append((summary, state.backfill_next))
        return "event"

    pull.record_completion = record
    try:
        report = await pull.backfill(SINCE, UNTIL, kinds=["steps"])
    finally:
        await pull.aclose()
    steps = report["kinds"]["steps"]
    assert steps["complete"] and not report["failed"]
    ((summary, following),) = published
    assert following is None
    assert summary.source == "garmin"
    assert summary.counts == {"records": 3, "new": 3, "invalid": 0}
    async with sessions() as session:
        state = await session.get(GarminPullState, "steps")
    assert state.backfill_next is None and state.last_success_at is not None


def test_an_injected_source_has_no_client_of_this_pull(sessions, key_file):
    settings = Settings(_env_file=None, garmin_enabled=True, garmin_api_key_file=key_file)
    pull = GarminPull(settings, sessions, source=object())
    with pytest.raises(RuntimeError, match="injected source owns its client"):
        _ = pull.client
