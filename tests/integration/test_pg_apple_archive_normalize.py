"""Apple projections and concurrent archive writers against the migrated PostgreSQL schema."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, insert, select, text

from app.apple.records import EXPORT, HAE
from app.core.providers import APPLE, GOOGLE, apple_record_key
from app.core.timeutil import as_utc
from app.models.apple import AppleRawRecord, AppleSource
from app.models.health import Steps
from app.services.providers import apple_archive, apple_normalize
from tests.apple_norm_records import hae_metric, quantity, sleep, workout

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
T = datetime(2032, 4, 8, 10, tzinfo=UTC)
SOURCE = "Synthetic Blackbird Watch"

TARGETS = {
    "distance",
    "energy_expenditure",
    "exercise_sessions",
    "heart_rate",
    "heart_rate_variability",
    "oxygen_saturation",
    "respiratory_rate",
    "resting_heart_rate",
    "scalar_metrics",
    "sleep_sessions",
    "steps",
    "temperature",
    "vo2_max",
    "weight",
}


def _vectors(start):
    quantities = (
        ("StepCount", "99999999999999999", "count"),
        ("DistanceCycling", "1.25", "km"),
        ("ActiveEnergyBurned", "41.25", "kcal"),
        ("HeartRate", "71", "count/min"),
        ("RestingHeartRate", "59", "count/min"),
        ("HeartRateVariabilitySDNN", "27.5", "ms"),
        ("OxygenSaturation", "0.96", "%"),
        ("RespiratoryRate", "14.5", "count/min"),
        ("VO2Max", "43.25", "mL/min·kg"),
        ("BodyMass", "63.25", "kg"),
        ("BodyTemperature", "97.7", "degF"),
        ("SyntheticQuantity", "4", "u"),
    )
    end = start + timedelta(minutes=5)
    return [
        *(quantity(name, value, unit, start, end) for name, value, unit in quantities),
        sleep("AsleepCore", start, end),
        workout("Running", start, end),
    ]


async def _rows_for_provider(session, model, provider):
    table = model.__table__
    return [
        dict(row)
        for row in (
            await session.execute(select(table).where(table.c.provider == provider))
        ).mappings()
    ]


async def test_all_14_tables_preserve_same_key_google_rows(pg_sessions):
    blocked = _vectors(T)
    fresh = _vectors(T + timedelta(days=1))
    collisions, skipped = apple_normalize.build_rows(blocked)
    assert skipped == 0
    assert {model.__tablename__ for model in collisions} == TARGETS
    async with pg_sessions.begin() as session:
        for model, (fields,) in collisions.items():
            google = {**fields, "provider": GOOGLE, "device": "Synthetic HealthKit Relay"}
            await session.execute(insert(model.__table__).values(google))
        before = {model: await _rows_for_provider(session, model, GOOGLE) for model in collisions}
    async with pg_sessions.begin() as session:
        new = await apple_archive.write_records(session, [*blocked, *fresh])
        result = await apple_normalize.normalize_records(session, new)
        assert (result.inserted, result.updated, result.unchanged, result.skipped) == (14, 0, 14, 0)
        assert result.tables == {
            name: {"inserted": 1, "updated": 0, "unchanged": 1} for name in TARGETS
        }
    expected_keys = {apple_record_key(item.channel, item.kind, item.key) for item in fresh}
    async with pg_sessions.begin() as session:
        again = await apple_normalize.normalize_archive(session, batch=3)
        assert (again.inserted, again.updated, again.unchanged, again.skipped) == (0, 0, 28, 0)
        actual_keys = set()
        for model in collisions:
            assert await _rows_for_provider(session, model, GOOGLE) == before[model]
            (apple,) = await _rows_for_provider(session, model, APPLE)
            actual_keys.add(apple["google_data_point_id"])
            assert apple["source_record_id"].startswith("export:")
        assert actual_keys == expected_keys
        exact = await session.scalar(select(Steps.count).where(Steps.provider == APPLE))
        assert exact == Decimal("99999999999999999")


async def _wait_until_blocked(owner_session, owner_pid, waiter_pid):
    while True:
        blocked = await owner_session.scalar(
            text("SELECT :owner = ANY(pg_blocking_pids(:waiter)) FROM pg_sleep(0.02)"),
            {"owner": owner_pid, "waiter": waiter_pid},
        )
        if blocked:
            return


@pytest.mark.parametrize("commit_owner", [True, False], ids=["owner-commits", "owner-rolls-back"])
async def test_concurrent_archive_returns_only_inserted_versions(pg_sessions, commit_owner):
    shared = [
        quantity("StepCount", 17, "count", T, source=SOURCE),
        quantity("StepCount", 23, "count", T + timedelta(minutes=2), source=SOURCE),
    ]
    async with pg_sessions() as owner, pg_sessions() as waiter:
        owner_pid = await owner.scalar(text("SELECT pg_backend_pid()"))
        waiter_pid = await waiter.scalar(text("SELECT pg_backend_pid()"))
        owner_new = await apple_archive.write_records(owner, shared, now=T)
        assert owner_new == shared
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            pending = group.create_task(apple_archive.write_records(waiter, shared, now=T))
            await _wait_until_blocked(owner, owner_pid, waiter_pid)
            if commit_owner:
                await owner.commit()
            else:
                await owner.rollback()
            waiter_new = await pending
        assert waiter_new == ([] if commit_owner else shared)
        await waiter.commit()

    async with pg_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(AppleRawRecord)) == 2
        source = await session.get(AppleSource, SOURCE)
        assert source is not None and source.records == 2
        assert source.channels == [EXPORT]
        assert as_utc(source.last_data_at) == shared[-1].end


async def test_concurrent_first_source_merges_counts_channels_and_metadata(pg_sessions):
    newer = T + timedelta(hours=2)
    older = quantity("StepCount", 23, "count", T, source=SOURCE)
    later = hae_metric(
        "heart_rate", "bpm", {"date": newer.isoformat(), "qty": 71, "source": SOURCE}
    )
    async with pg_sessions() as first, pg_sessions() as second:
        first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
        second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
        # The newer import wins the first INSERT. The older import still contributes its
        # counters, channel, type, earliest timestamp and the first available device.
        await apple_archive.note_sources(first, [later], newer)
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            waiting = group.create_task(apple_archive.note_sources(second, [older], T))
            await _wait_until_blocked(first, first_pid, second_pid)
            await first.commit()
            await waiting
        await second.commit()

    async with pg_sessions() as session:
        (source,) = (await session.scalars(select(AppleSource))).all()
        assert source.source_name == SOURCE and source.device == older.device
        assert source.records == 2 and source.channels == [EXPORT, HAE]
        assert source.data_types == sorted([older.type, later.type])
        assert as_utc(source.first_seen_at) == T
        assert as_utc(source.last_seen_at) == as_utc(source.last_data_at) == newer
