"""Concurrent writers cannot deadlock on ``derived_days``; a day is bumped once per commit.

The race is made deterministic with a barrier: each writer takes its first lock and waits
for the other before taking its second, the shape that produced PostgreSQL 40P01 when the
row triggers updated ``derived_days`` directly. No test relies on sleeps or timing.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from alembic import command
from derived_records import steps as raw_steps
from derived_records import summary as raw_summary
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.providers import FIT, GARMIN, GOOGLE, garmin_record_key
from app.google_health.data_types import REGISTRY
from app.models.derived import DerivedDay, DerivedDayPending
from app.models.health import SleepSession, Steps
from app.services.archive.raw_history_verification import verify_guards
from app.services.archive.storage import store_records
from app.services.interpretation.derived import register_range

pytestmark = pytest.mark.integration

FIRST_DAY = date(2026, 9, 1)
TIMEZONE = "UTC"
DAYS = 10


def at(day: int, hour: int = 12) -> datetime:
    return datetime(2026, 9, 1, tzinfo=UTC) + timedelta(days=day, hours=hour)


def steps_row(day: int, provider: str = GOOGLE, key: str | None = None) -> Steps:
    identifier = key or f"synthetic-steps-{uuid.uuid4().hex}"
    return Steps(
        google_data_point_id=identifier,
        provider=provider,
        start_time=at(day),
        end_time=at(day) + timedelta(minutes=30),
        count=100,
    )


async def _register(sessions, days: int = DAYS) -> None:
    async with sessions.begin() as session:
        await register_range(session, FIRST_DAY, FIRST_DAY + timedelta(days=days - 1), TIMEZONE)


async def _revisions(sessions) -> dict[date, int]:
    async with sessions() as session:
        rows = await session.execute(select(DerivedDay.day, DerivedDay.revision))
        return dict(rows.all())


async def test_writers_touching_days_in_opposite_order_do_not_deadlock(pg_sessions):
    await _register(pg_sessions, 2)
    barrier = asyncio.Barrier(2)

    async def write(first: int, second: int):
        async with pg_sessions() as session, session.begin():
            session.add(steps_row(first))
            await session.flush()
            await barrier.wait()  # both hold what the first statement took, then cross
            session.add(steps_row(second))
            await session.flush()

    results = await asyncio.gather(write(0, 1), write(1, 0), return_exceptions=True)
    assert [r for r in results if isinstance(r, BaseException)] == []
    revisions = await _revisions(pg_sessions)
    assert revisions == {
        FIRST_DAY: 3,  # two commits touched it: 1 + 1 + 1
        FIRST_DAY + timedelta(days=1): 3,
    }


async def test_three_writers_over_shared_days_all_commit_and_count_each_page(pg_sessions):
    await _register(pg_sessions)
    rng = random.Random(20261108)
    conflicts: list[str] = []
    expected = dict.fromkeys(range(DAYS), 0)

    async def write(kind, records, days):
        try:
            async with pg_sessions() as session, session.begin():
                await store_records(session, REGISTRY[kind], records)
        except DBAPIError as exc:
            conflicts.append(getattr(exc.orig, "sqlstate", "?"))
            return
        for day in days:
            expected[day] += 1

    for _ in range(40):
        step_days = [rng.randrange(DAYS) for _ in range(120)]
        pages = (
            write(
                "steps",
                [
                    raw_steps(uuid.uuid4().hex, count=10, start=at(d, h % 23))
                    for h, d in enumerate(step_days)
                ],
                set(step_days),
            ),
            write(
                "daily-resting-heart-rate",
                [
                    raw_summary(
                        "daily-resting-heart-rate",
                        uuid.uuid4().hex,
                        day=FIRST_DAY + timedelta(days=d),
                        beatsPerMinute=60,
                    )
                    for d in rng.sample(range(DAYS), DAYS)
                ],
                set(range(DAYS)),
            ),
            write(
                "daily-oxygen-saturation",
                [
                    raw_summary(
                        "daily-oxygen-saturation",
                        uuid.uuid4().hex,
                        day=FIRST_DAY + timedelta(days=d),
                        averagePercentage=97.0,
                    )
                    for d in rng.sample(range(DAYS), DAYS)
                ],
                set(range(DAYS)),
            ),
        )
        await asyncio.gather(*pages)

    assert conflicts == []
    revisions = await _revisions(pg_sessions)
    assert revisions == {
        FIRST_DAY + timedelta(days=day): 1 + count for day, count in expected.items()
    }
    async with pg_sessions() as session:
        assert (await session.execute(select(DerivedDayPending))).first() is None


@pytest.mark.parametrize(
    ("model", "start", "end"),
    [(Steps, at(1), at(1) + timedelta(minutes=30)), (SleepSession, at(0), at(1))],
)
@pytest.mark.parametrize("provider", [GOOGLE, FIT])
async def test_garmin_rows_do_not_invalidate_but_other_providers_do(
    pg_sessions, model, start, end, provider
):
    await _register(pg_sessions, 2)
    before = await _revisions(pg_sessions)
    common = {"start_time": start, "end_time": end}
    google = {"count": 5} if model is Steps else {"duration_seconds": 3600, "awake_seconds": 0}
    garmin_key = garmin_record_key("steps" if model is Steps else "sleep", "2026-09-02", "v2")

    async with pg_sessions() as session, session.begin():
        session.add(model(google_data_point_id=garmin_key, provider=GARMIN, **common, **google))
    assert await _revisions(pg_sessions) == before

    async with pg_sessions() as session, session.begin():
        row = (await session.execute(select(model))).scalar_one()
        row.start_time = start - timedelta(minutes=1)
    assert await _revisions(pg_sessions) == before

    async with pg_sessions() as session, session.begin():
        session.add(
            model(google_data_point_id="synthetic-other", provider=provider, **common, **google)
        )
    after = await _revisions(pg_sessions)
    day = FIRST_DAY + timedelta(days=1)
    assert after[day] == before[day] + 1
    assert after[FIRST_DAY] == before[FIRST_DAY]


async def test_upgrade_from_previous_head_keeps_rows_and_drains(database_url, alembic_config):
    command.upgrade(alembic_config, "20261108_0027")
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions.begin() as session:
            await register_range(session, FIRST_DAY, FIRST_DAY, TIMEZONE)
            await session.execute(
                text(
                    "INSERT INTO steps (id, google_data_point_id, start_time, end_time, count) "
                    "VALUES (:id, 'synthetic-steps', :start, :stop, 10)"
                ),
                {"id": uuid.uuid4(), "start": at(0), "stop": at(0) + timedelta(minutes=30)},
            )
        before = await _revisions(sessions)
        async with sessions() as session:
            method = (await session.execute(select(DerivedDay.method))).scalar_one()
            assert method == "source-daily/14"
        # Current registration starts at 1 even on 0027, whose step trigger bumps directly.
        assert before == {FIRST_DAY: 2}

        await engine.dispose()
        command.upgrade(alembic_config, "head")
        command.check(alembic_config)
        async with sessions() as session:
            assert await verify_guards(session) == []
        # 0063 expires the incoming /14 generation once.
        assert await _revisions(sessions) == {FIRST_DAY: 3}

        async with sessions.begin() as session:
            session.add(steps_row(0))
        # The step commit drains the pending key once.
        assert await _revisions(sessions) == {FIRST_DAY: 4}
        async with sessions() as session:
            assert (await session.execute(select(DerivedDayPending))).first() is None

        # A row committed here would mean invalidation did not run: downgrade refuses.
        async with sessions.begin() as session:
            await session.execute(
                text("ALTER TABLE derived_day_pending DISABLE TRIGGER derived_day_pending_drain")
            )
            await session.execute(
                text(
                    "INSERT INTO derived_day_pending (xact, day, timezone, method) "
                    "VALUES (1, :day, 'UTC', 'source-daily/6')"
                ),
                {"day": FIRST_DAY},
            )
        with pytest.raises(RuntimeError, match="holds 1 row"):
            command.downgrade(alembic_config, "20261108_0027")
        async with sessions.begin() as session:
            await session.execute(text("DELETE FROM derived_day_pending"))
            await session.execute(
                text(
                    "ALTER TABLE derived_day_pending "
                    "ENABLE ALWAYS TRIGGER derived_day_pending_drain"
                )
            )
        command.downgrade(alembic_config, "20261108_0027")
        # Downgrading 0063 expires only the /12 and /13 generations used by the earlier release.
        assert await _revisions(sessions) == {FIRST_DAY: 4}
        async with sessions() as session:
            found = await session.scalar(text("SELECT to_regclass('derived_day_pending')"))
            assert found is None
        command.upgrade(alembic_config, "head")
        command.check(alembic_config)
        # Re-upgrading expires the retained /14 row again.
        assert await _revisions(sessions) == {FIRST_DAY: 5}
    finally:
        await engine.dispose()


async def test_selected_writers_drain_once_in_key_order(pg_sessions):
    from app.models.sleep_choices import SleepMainChoiceEvent
    from tests.test_derived_invalidation import SELECTED_METHODS, register_selected, revision_map

    last = FIRST_DAY + timedelta(days=1)
    await register_selected(pg_sessions, FIRST_DAY, last)
    before = await revision_map(pg_sessions)
    barrier = asyncio.Barrier(2)

    async def write(first, second, *, rollback=False):
        async with pg_sessions() as session, session.begin():
            for index in (first, second):
                steps = steps_row(index, GARMIN)
                steps.source_record_id = f"steps:{FIRST_DAY + timedelta(days=index)}"
                session.add(steps)
                session.add(
                    SleepMainChoiceEvent(
                        provider=GARMIN,
                        source=GARMIN,
                        method="normalized/1",
                        start_time=at(index, 4),
                        end_time=at(index, 9),
                        action="main",
                    )
                )
                await session.flush()
                if index == first and not rollback:
                    await barrier.wait()
            pending = await session.scalars(
                select(DerivedDayPending).where(
                    DerivedDayPending.xact == text("pg_current_xact_id()::text::bigint")
                )
            )
            assert len(pending.all()) == 8  # two days × two zones × two selection keys
            if rollback:
                await session.rollback()

    await write(0, 1, rollback=True)
    assert await revision_map(pg_sessions) == before
    await asyncio.wait_for(asyncio.gather(write(0, 1), write(1, 0)), timeout=15)
    after = await revision_map(pg_sessions)
    assert after == {
        key: revision + (2 if key[2] in SELECTED_METHODS else 0) for key, revision in before.items()
    }
    async with pg_sessions() as session:
        assert (await session.execute(select(DerivedDayPending))).first() is None


@pytest.mark.parametrize("rollback", [False, True])
async def test_google_resighting_fences_build_after_rival_commits(pg_sessions, clock, rollback):
    from app.core.config import Settings
    from app.db.postgres import BUILD_LOCK
    from app.services.dashboard_views.selected_read import traced_dashboard_cell
    from app.services.interpretation.derived import build_fence
    from app.services.readers import DashboardQuery
    from tests.test_derived_invalidation import SELECTED_METHODS, register_selected

    kind = "daily-resting-heart-rate"
    first = raw_summary(kind, "first", day=FIRST_DAY, beatsPerMinute=55)
    # Separate source fingerprints avoid contending on source-activity bookkeeping.
    # Both raw values must still compete in the reader's FITBIT group.
    second = raw_summary(
        kind,
        "second",
        day=FIRST_DAY,
        source={"platform": "FITBIT", "device": {"displayName": "Synthetic rival band"}},
        beatsPerMinute=63,
    )
    key = FIRST_DAY, TIMEZONE, SELECTED_METHODS[0]
    await register_selected(pg_sessions, FIRST_DAY, FIRST_DAY)
    async with pg_sessions.begin() as writer:
        await store_records(writer, REGISTRY[kind], [first])

    async def live(session):
        return await traced_dashboard_cell(
            session,
            DashboardQuery(FIRST_DAY, 1, TIMEZONE),
            FIRST_DAY,
            "resting_bpm",
            settings=Settings(healthos_sources=["google"]),
        )

    async with pg_sessions() as rival, pg_sessions() as sighting, pg_sessions() as builder:
        clock.advance(minutes=1)
        await store_records(rival, REGISTRY[kind], [second])
        clock.advance(minutes=1)
        await store_records(sighting, REGISTRY[kind], [first])
        pending = await sighting.scalar(
            text("""
                SELECT count(*) FROM derived_day_pending
                WHERE xact = pg_current_xact_id()::text::bigint
            """)
        )
        # S cannot yet see R's rival, and does not need to: its sighting change queues its day
        # for both selection keys in both zones whatever it sees (unit F, closing fix).
        assert pending == 4
        await builder.connection()
        await rival.commit()
        assert (await live(builder)).value == 63  # R is visible while S remains uncommitted.
        assert not await builder.scalar(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": BUILD_LOCK}
        )
        if rollback:
            await sighting.rollback()
        else:
            await sighting.commit()
        assert await build_fence(builder)
        cell = await live(builder)
        assert cell.value == (63 if rollback else 55)
        row = await builder.get(DerivedDay, key)
        row.built_revision = row.revision
        row.result = {"resting_bpm": cell.value}
        await builder.commit()

    async with pg_sessions() as check:
        row = await check.get(DerivedDay, key)
        assert row.built_revision == row.revision
        assert row.result == {"resting_bpm": (await live(check)).value}


async def test_selected_apple_batch_bumps_each_affected_key_once(pg_sessions):
    from dataclasses import replace

    from apple_norm_records import hae_metric, stamp

    from app.services.providers import apple_archive
    from app.services.providers.apple_normalize import normalize_records
    from tests.test_derived_invalidation import register_selected, revision_map, selected_on

    await register_selected(pg_sessions, FIRST_DAY, FIRST_DAY + timedelta(days=1))
    records = [
        hae_metric(
            "step_count",
            "count",
            {"date": stamp(at(0, hour)), "qty": 40, "device": "Synthetic device"},
            aggregation="hours",
        )
        for hour in (8, 9, 10)
    ]
    async with pg_sessions.begin() as writer:
        await normalize_records(writer, await apple_archive.write_records(writer, records[:2]))
    before = await revision_map(pg_sessions)
    changed = [
        replace(record, body=record.body | {"point": record.body["point"] | {"qty": 60}}, digest="")
        for record in records[:2]
    ]
    async with pg_sessions.begin() as writer:
        assert len(await apple_archive.write_records(writer, [*changed, records[2]])) == 3
    after = await revision_map(pg_sessions)
    keys = selected_on((FIRST_DAY, "UTC"), (FIRST_DAY, "Europe/Paris"))
    assert after == {key: value + int(key in keys) for key, value in before.items()}


async def test_selected_keys_expire_after_downgrade_and_changed_apple_input(
    pg_sessions, alembic_config
):
    from tests.test_derived_migration import assert_selected_upgrade_round_trip

    await assert_selected_upgrade_round_trip(alembic_config, pg_sessions)


def test_m1_lock_timeout_preserves_previous_triggers(database_url, alembic_config):
    from types import SimpleNamespace

    from sqlalchemy import create_engine
    from support.migration_chain import PREVIOUS_SELECTED_MIGRATION, READ_SOURCE, SELECTED_DIRTY

    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    # Compare trigger enablement and the frozen function body as well as the stamp.
    catalog = text("""
        SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid), p.prosrc, t.tgenabled
        FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
        JOIN pg_class c ON c.oid = t.tgrelid
        WHERE NOT t.tgisinternal AND c.relnamespace = 'public'::regnamespace
        ORDER BY c.relname, t.tgname
    """)

    def state():
        with engine.connect() as connection:
            return (
                connection.scalar(text("SELECT version_num FROM alembic_version")),
                connection.execute(catalog).all(),
                connection.execute(
                    text("SELECT google_data_point_id, count FROM steps ORDER BY 1")
                ).all(),
            )

    try:
        command.upgrade(alembic_config, "head")
        command.check(alembic_config)
        command.downgrade(alembic_config, SELECTED_DIRTY)
        command.downgrade(alembic_config, READ_SOURCE)
        with engine.begin() as writer:
            writer.execute(
                Steps.__table__.insert().values(
                    provider=GARMIN,
                    google_data_point_id="synthetic-pre-m1-steps",
                    source_record_id=f"steps:{FIRST_DAY}",
                    start_time=at(0),
                    end_time=at(1),
                    count=42,
                )
            )
        before = state()
        assert before[0] == READ_SOURCE
        with engine.begin() as writer:
            writer.execute(text("LOCK TABLE public.steps IN ROW EXCLUSIVE MODE"))
            alembic_config.cmd_opts = SimpleNamespace(x=["lock-timeout=100ms"])
            with pytest.raises(RuntimeError, match="could not lock the invalidation tables"):
                command.upgrade(alembic_config, SELECTED_DIRTY)
            assert state() == before
        # The same migration succeeds once the writer leaves, preserving the old data.
        command.upgrade(alembic_config, SELECTED_DIRTY)
        stamp, guards, preserved = state()
        assert stamp == SELECTED_DIRTY and preserved == before[2]
        assert {row.tgname for row in guards} >= PREVIOUS_SELECTED_MIGRATION.PG_TRIGGERS.keys()
        with engine.begin() as reader:
            reader.execute(text("SET LOCAL idle_in_transaction_session_timeout = '10s'"))
            reader.execute(text("SELECT count(*) FROM public.steps"))
            with pytest.raises(RuntimeError, match="could not lock the invalidation tables"):
                command.downgrade(alembic_config, READ_SOURCE)
            assert state() == (stamp, guards, preserved)
        with engine.begin() as writer:
            writer.execute(
                text("ALTER TABLE derived_day_pending DISABLE TRIGGER derived_day_pending_drain")
            )
            writer.execute(
                text(
                    "INSERT INTO derived_day_pending (xact, day, timezone, method) "
                    "VALUES (1, :day, 'UTC', 'source-daily/13:test')"
                ),
                {"day": FIRST_DAY},
            )
            writer.execute(
                text(
                    "ALTER TABLE derived_day_pending "
                    "ENABLE ALWAYS TRIGGER derived_day_pending_drain"
                )
            )
        with pytest.raises(RuntimeError, match="derived_day_pending holds 1 row"):
            command.downgrade(alembic_config, READ_SOURCE)
        assert state() == (stamp, guards, preserved)
        with engine.begin() as writer:
            writer.execute(text("DELETE FROM derived_day_pending WHERE xact = 1"))
        command.downgrade(alembic_config, READ_SOURCE)
        assert state() == before
    finally:
        engine.dispose()
