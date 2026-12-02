"""A record returned unchanged is a sighting (raw_health_data_seen), not a raw row rewrite."""

from datetime import timedelta

from sqlalchemy import func, select

from app.core.timeutil import as_utc
from app.google_health.data_types import REGISTRY
from app.models.raw_seen import RawHealthDataSeen, last_seen, seen_since, unseen_since
from app.models.raw_versions import RawHealthDataVersion
from app.models.state import RawHealthData
from app.services.archive.storage import store_records


def heart_rate(bpm=60):
    return {
        "name": "users/1/dataTypes/heart-rate/dataPoints/abc",
        "heartRate": {
            "sampleTime": {"physicalTime": "2026-08-01T10:00:00Z", "utcOffset": "0s"},
            "beatsPerMinute": bpm,
        },
    }


async def _store(sessions, *records):
    async with sessions.begin() as session:
        return await store_records(session, REGISTRY["heart-rate"], list(records))


async def _state(sessions):
    async with sessions() as session:
        row = await session.scalar(select(RawHealthData))
        seen = await session.scalar(select(RawHealthDataSeen))
        effective = await session.scalar(select(last_seen(RawHealthData)))
    assert row is not None
    return row, seen, as_utc(effective)


async def _count(sessions, predicate) -> int:
    async with sessions() as session:
        found = await session.scalar(
            select(func.count()).select_from(RawHealthData).where(predicate)
        )
    return int(found or 0)


async def test_unchanged_record_is_a_sighting_not_a_rewrite(sessions):
    await _store(sessions, heart_rate(60))
    first, seen, effective = await _state(sessions)
    assert seen is None and effective == as_utc(first.last_seen_at)

    stats = await _store(sessions, heart_rate(60))
    again, seen, effective = await _state(sessions)
    assert stats.unchanged == 1 and stats.updated == 0
    # The raw row is exactly as it was: no new row version, no moved last_seen_at.
    assert as_utc(again.updated_at) == as_utc(first.updated_at)
    assert as_utc(again.last_seen_at) == as_utc(first.last_seen_at)
    assert seen is not None and as_utc(seen.last_seen_at) > as_utc(first.last_seen_at)
    assert effective == as_utc(seen.last_seen_at)


async def test_a_later_sighting_never_moves_back(sessions):
    await _store(sessions, heart_rate(60))
    await _store(sessions, heart_rate(60))
    _, seen, _ = await _state(sessions)
    assert seen is not None
    newest = as_utc(seen.last_seen_at)
    async with sessions.begin() as session:
        await session.execute(
            RawHealthDataSeen.__table__.update().values(last_seen_at=newest + timedelta(days=1))
        )
    await _store(sessions, heart_rate(60))
    _, seen, effective = await _state(sessions)
    assert seen is not None and effective == newest + timedelta(days=1)


async def test_a_changed_payload_keeps_its_last_sighting_in_the_version(sessions):
    await _store(sessions, heart_rate(60))
    await _store(sessions, heart_rate(60))
    _, seen, _ = await _state(sessions)
    assert seen is not None
    stats = await _store(sessions, heart_rate(65))
    row, _, effective = await _state(sessions)
    async with sessions() as session:
        version = await session.scalar(select(RawHealthDataVersion))
    assert stats.updated == 1 and version is not None
    # The replaced payload was last returned by the second fetch, not the first.
    assert as_utc(version.last_seen_at) == as_utc(seen.last_seen_at)
    assert effective == as_utc(row.last_seen_at) > as_utc(seen.last_seen_at)


async def test_seen_and_unseen_follow_the_later_sighting(sessions):
    await _store(sessions, heart_rate(60))
    first, _, _ = await _state(sessions)
    after_first = as_utc(first.last_seen_at) + timedelta(microseconds=1)
    assert await _count(sessions, unseen_since(RawHealthData, after_first)) == 1
    assert await _count(sessions, seen_since(RawHealthData, after_first)) == 0

    await _store(sessions, heart_rate(60))
    assert await _count(sessions, unseen_since(RawHealthData, after_first)) == 0
    assert await _count(sessions, seen_since(RawHealthData, after_first)) == 1
