"""Run the fresh v13 oracle against the migrated PostgreSQL trigger catalog."""

import asyncio
import time
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from alembic import command
from apple_norm_records import quantity
from derived_records import DAY, T0, store, summary
from sqlalchemy import create_engine, select, text, update
from support.migration_chain import SELECTED_DIRTY, SELECTED_INPUTS
from support.selection_oracle import KeyedOracle
from support.waits import blocked_or_done
from test_apple_readers import ingest
from test_migrations import check_selected_input_round_trip
from test_selected_input_invalidation import (
    APPLE_QUANTITIES,
    DIRECT_MODELS,
    DST_DAYS,
    GOOGLE_METRICS,
    ZONES,
    check_apple_boundaries,
    check_apple_daily_step_margin,
    check_apple_night_historical_version,
    check_apple_sleep_reach,
    check_direct_boundaries,
    check_garmin_bulk_retirement,
    check_google_boundaries,
    check_google_withdrawn_sighting,
    check_ingestion_parity,
    check_late_garmin_published_input,
    check_manual_and_choice,
)

from app.core.config import Settings
from app.core.providers import DEMO, GARMIN
from app.models.derived import DerivedDay
from app.models.derived_invalidation import BUILD_LOCK
from app.models.state import RawHealthData
from app.parsers.common import payload_hash
from app.services.dashboard_views import selected_build_context
from app.services.interpretation import derived
from app.services.umay.codex_health import read_health

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("metric", APPLE_QUANTITIES)
@pytest.mark.parametrize(("day", "zone"), zip(DST_DAYS, ZONES, strict=True))
async def test_pg_selected_apple_civil_boundaries(pg_sessions, day, zone, metric):
    await check_apple_boundaries(pg_sessions, day, zone, metric)


async def test_pg_selected_apple_sleep_reach(pg_sessions):
    await check_apple_sleep_reach(pg_sessions)


async def test_pg_selected_apple_daily_step_margin(pg_sessions):
    await check_apple_daily_step_margin(pg_sessions)


@pytest.mark.parametrize("provider", [GARMIN, DEMO])
@pytest.mark.parametrize("kind", DIRECT_MODELS)
async def test_pg_selected_direct_input_boundaries(pg_sessions, provider, kind):
    await check_direct_boundaries(pg_sessions, provider, kind)


async def test_pg_selected_late_garmin_published_input(pg_sessions):
    await check_late_garmin_published_input(pg_sessions)


@pytest.mark.parametrize(("publication", "raw_id"), [(42.0, 42), ("42", 42), (2**63, 2**63 - 1)])
async def test_pg_selected_late_garmin_input_ignores_invalid_publication(
    pg_sessions, publication, raw_id
):
    await check_late_garmin_published_input(pg_sessions, publication, raw_id)


async def test_pg_selected_garmin_bulk_retirement(pg_sessions):
    await check_garmin_bulk_retirement(pg_sessions)


async def test_pg_selected_apple_night_historical_version(pg_sessions):
    await check_apple_night_historical_version(pg_sessions)


@pytest.mark.parametrize("operation", ["delete", "backward"])
async def test_pg_selected_google_withdrawn_sighting(pg_sessions, operation):
    await check_google_withdrawn_sighting(pg_sessions, operation)


@pytest.mark.parametrize("kind", GOOGLE_METRICS)
async def test_pg_selected_google_input_boundaries(pg_sessions, kind):
    await check_google_boundaries(pg_sessions, kind)


@pytest.mark.parametrize("metric", ("weight", "height", "body_fat", "muscle"))
async def test_pg_selected_manual_flags_and_sleep_choice(pg_sessions, metric):
    await check_manual_and_choice(pg_sessions, metric)


@pytest.mark.parametrize("provider", ["apple", "garmin"])
async def test_pg_selected_warm_matches_fresh_after_ingestion(pg_sessions, provider):
    await check_ingestion_parity(pg_sessions, provider)


def test_pg_selected_inputs_restore_0058_guards(database_url, alembic_config):
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        check_selected_input_round_trip(
            alembic_config,
            engine,
            """
            SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid), p.prosrc, t.tgenabled
            FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
            JOIN pg_class c ON c.oid = t.tgrelid
            WHERE NOT t.tgisinternal AND c.relnamespace = 'public'::regnamespace
            ORDER BY c.relname, t.tgname
        """,
        )
    finally:
        engine.dispose()


async def _revisions(sessions):
    async with sessions() as session:
        rows = await session.execute(
            select(DerivedDay.day, DerivedDay.method, DerivedDay.revision).order_by(
                DerivedDay.day, DerivedDay.method
            )
        )
        return [tuple(row) for row in rows]


async def _until_fence_waiter(sessions, writer):
    async with sessions() as session, asyncio.timeout(10):
        while not await session.scalar(  # noqa: ASYNC110 - PostgreSQL lock observation
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                "AND NOT granted AND objid = :key AND database = "
                "(SELECT oid FROM pg_database WHERE datname = current_database()))"
            ),
            {"key": BUILD_LOCK},
        ):
            assert not writer.done(), writer.result()
            await asyncio.sleep(0.01)  # poll interval of the bounded pg_locks wait


@pytest.mark.parametrize("sighting", ["below-rival", "past-rival"])
async def test_pg_raw_sighting_fences_and_expires_only_when_it_passes_a_rival(
    pg_sessions, sighting
):
    """A summary sighted again on its raw row waits for a builder and expires its day whether
    or not the new sighting passes a visible rival: a rival's own concurrent change cannot be
    seen here (unit F, closing fix). Before that fix only "past-rival" expired the day."""
    kind = "daily-resting-heart-rate"
    context = selected_build_context(Settings(_env_file=None, healthos_sources="google"))

    def raw(name, seen):
        return RawHealthData(
            data_type=kind,
            google_data_point_id=f"synthetic/{kind}/{name}",
            raw_json={"synthetic": name},
            payload_hash=payload_hash({"synthetic": name}),
            source_start_time=T0,
            source_end_time=T0 + timedelta(hours=1),
            first_seen_at=T0,
            last_seen_at=seen,
        )

    async with pg_sessions.begin() as session:
        session.add_all([raw("a", T0), raw("b", T0 + timedelta(hours=1))])
        await derived.register_range(session, DAY, DAY + timedelta(days=1), "UTC", context=context)
    before = await _revisions(pg_sessions)
    moved = T0 + (timedelta(minutes=30) if sighting == "below-rival" else timedelta(hours=2))
    sighted = (
        update(RawHealthData)
        .where(RawHealthData.google_data_point_id == f"synthetic/{kind}/a")
        .values(raw_json=RawHealthData.raw_json, last_seen_at=moved)
    )

    async def write():
        async with pg_sessions.begin() as session:
            await session.execute(text("SET LOCAL statement_timeout = '8s'"))
            await session.execute(sighted)

    writer = None
    try:
        async with pg_sessions.begin() as builder:
            await builder.execute(text(f"SELECT pg_advisory_xact_lock({BUILD_LOCK})"))
            writer = asyncio.create_task(write())
            await _until_fence_waiter(pg_sessions, writer)
            assert await _revisions(pg_sessions) == before
        await asyncio.wait_for(writer, 30)
    finally:
        if writer is not None:
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
    after = await _revisions(pg_sessions)
    expired = [
        (day, method)
        for (day, method, old), (_, _, new) in zip(before, after, strict=True)
        if new != old
    ]
    assert expired == [(DAY, derived._method(context))]


def _catalog(connection):
    return connection.execute(
        text(
            "SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid), p.prosrc, t.tgenabled "
            "FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid "
            "JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE NOT t.tgisinternal AND c.relnamespace = 'public'::regnamespace "
            "ORDER BY c.relname, t.tgname"
        )
    ).all()


def _state(engine):
    with engine.connect() as connection:
        return (
            connection.scalar(text("SELECT version_num FROM alembic_version")),
            connection.execute(
                text("SELECT method, revision, built_revision FROM derived_days ORDER BY method")
            ).all(),
            _catalog(connection),
        )


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_pg_selected_inputs_give_up_on_a_held_writer_lock_and_change_nothing(
    database_url, alembic_config, monkeypatch, direction
):
    """0059 takes its table locks without queueing: a sync transaction left open on the
    archive makes it give up within its bound and change nothing, and writers of the other
    tables are not held back behind it while it retries."""
    command.upgrade(alembic_config, "head")
    command.downgrade(alembic_config, SELECTED_DIRTY if direction == "upgrade" else SELECTED_INPUTS)
    # Safety net for the test only: a queued lock would otherwise wait for the blocker.
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=20000")
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    blocker = engine.connect()
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO derived_days (day, timezone, method, window_start, window_stop, "
                    "civil_start, civil_stop, revision, built_revision) VALUES ('2026-10-25', "
                    "'UTC', 'source-daily/13:synthetic', '2026-10-25 00:00+00', "
                    "'2026-10-26 00:00+00', '2026-10-25 00:00+00', '2026-10-26 00:00+00', 7, 7)"
                )
            )
        before = _state(engine)
        # What an uncommitted sync page holds on the Google archive.
        blocker.execute(text("LOCK TABLE raw_health_data IN ROW EXCLUSIVE MODE"))
        alembic_config.cmd_opts = Namespace(x=["lock-timeout=5s"])
        target = SELECTED_INPUTS if direction == "upgrade" else SELECTED_DIRTY
        run = getattr(command, direction)
        with ThreadPoolExecutor(1) as pool:
            attempt = pool.submit(run, alembic_config, target)
            with engine.connect() as probe:
                deadline = time.monotonic() + 10
                while not probe.scalar(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE "
                        "datname = current_database() AND (query LIKE 'LOCK TABLE public.%' "
                        "OR query LIKE 'ROLLBACK TO SAVEPOINT%'))"
                    )
                ):
                    if attempt.done():
                        attempt.result()
                    assert time.monotonic() < deadline
                    probe.rollback()  # pg_stat_activity is read once per transaction
                    time.sleep(0.01)
            # A writer of another invalidated table is not queued behind the migration.
            with engine.begin() as writer:
                writer.execute(text("SET LOCAL lock_timeout = '1s'"))
                writer.execute(
                    text(
                        "INSERT INTO manual_measurements (id, metric, value, measured_at) "
                        "VALUES (gen_random_uuid(), 'weight', 71, '2026-10-27 08:00+00')"
                    )
                )
            assert not attempt.done()
            with pytest.raises(RuntimeError, match="could not lock the invalidation tables"):
                attempt.result(timeout=30)
        blocker.rollback()
        assert _state(engine) == before
        alembic_config.cmd_opts = None
        monkeypatch.delenv("PGOPTIONS")
        run(alembic_config, target)  # once the sync commits, it just works
        version, rows, catalog = _state(engine)
        assert version == (SELECTED_INPUTS if direction == "upgrade" else SELECTED_DIRTY)
        assert catalog != before[2]
        assert rows == [("source-daily/13:synthetic", 8 if direction == "upgrade" else 7, 7)]
    finally:
        blocker.close()
        engine.dispose()


def test_pg_selected_inputs_downgrade_gives_up_on_an_open_sightings_reader(
    database_url, alembic_config, monkeypatch
):
    """The downgrade's DROP TRIGGER on the sightings table needs ACCESS EXCLUSIVE there. It is
    taken with NOWAIT in the bounded attempt: a reader left open on the sightings table makes
    the downgrade give up with nothing changed, and while it retries, later readers of the
    sightings table (and of the archive) are not queued behind it."""
    command.upgrade(alembic_config, "head")
    command.downgrade(alembic_config, SELECTED_INPUTS)
    # Safety net for the test only: a queued lock would otherwise wait for the open reader.
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=20000")
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    reader = engine.connect()
    pool = ThreadPoolExecutor(1)
    try:
        before = _state(engine)
        # A dashboard read transaction that has read the sightings and is still open.
        assert reader.scalar(text("SELECT count(*) FROM raw_health_data_seen")) == 0
        alembic_config.cmd_opts = Namespace(x=["lock-timeout=5s"])
        attempt = pool.submit(command.downgrade, alembic_config, SELECTED_DIRTY)
        with engine.connect() as probe:
            deadline = time.monotonic() + 10
            # Retrying its locks, or (the failure this pins) waiting at the DROP itself.
            while not probe.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE "
                    "datname = current_database() AND (query LIKE 'LOCK TABLE public.%' "
                    "OR query LIKE 'ROLLBACK TO SAVEPOINT%' OR query LIKE 'DROP TRIGGER %'))"
                )
            ):
                if attempt.done():
                    attempt.result()
                assert time.monotonic() < deadline
                probe.rollback()  # pg_stat_activity is read once per transaction
                time.sleep(0.01)
        # Second readers, of the sightings and of the archive, are not queued behind it.
        for _ in range(3):
            with engine.begin() as second:
                second.execute(text("SET LOCAL lock_timeout = '1s'"))
                assert second.scalar(text("SELECT count(*) FROM raw_health_data_seen")) == 0
                assert second.scalar(text("SELECT count(*) FROM raw_health_data")) == 0
            time.sleep(0.2)
        assert not attempt.done()
        with pytest.raises(RuntimeError, match="could not lock the invalidation tables"):
            attempt.result(timeout=30)
        reader.rollback()
        assert _state(engine) == before
        alembic_config.cmd_opts = None
        monkeypatch.delenv("PGOPTIONS")
        command.downgrade(alembic_config, SELECTED_DIRTY)  # once the read ends, it just works
        version, _, catalog = _state(engine)
        assert version == SELECTED_DIRTY
        assert catalog != before[2]
    finally:
        reader.close()  # releases a downgrade that waits for it before the pool is joined
        pool.shutdown(wait=True)
        engine.dispose()


async def test_pg_raw_rank_move_cannot_hide_behind_an_uncommitted_rival(pg_sessions):
    """A rank move checks rivals under the build fence: a rival made eligible by an
    uncommitted write cannot be published by a builder between the two commits."""
    kind = "daily-resting-heart-rate"
    settings = Settings(
        _env_file=None,
        healthos_sources="google,apple",
        source_precedence_health="HEALTH_KIT,FITBIT",
    )
    context = selected_build_context(settings)
    query = {"action": "daily", "start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    await store(pg_sessions, kind, summary(kind, "a", beatsPerMinute=55))
    await store(pg_sessions, kind, summary(kind, "b", beatsPerMinute=63))
    await ingest(
        pg_sessions, quantity("RestingHeartRate", 50, "count/min", T0 + timedelta(hours=8))
    )
    key = {name: RawHealthData.google_data_point_id == f"synthetic/{kind}/{name}" for name in "ab"}
    async with pg_sessions.begin() as session:
        # A was seen at 08:04; B, seen later at 08:05, is withdrawn by its source.
        await session.execute(
            update(RawHealthData).where(key["a"]).values(last_seen_at=T0 + timedelta(minutes=4))
        )
        await session.execute(
            update(RawHealthData)
            .where(key["b"])
            .values(last_seen_at=T0 + timedelta(minutes=5), source_deleted_at=T0)
        )
        await derived.register_range(session, DAY, DAY, "UTC", context=context)

    async def warm():
        return (await read_health(pg_sessions, query, settings=settings))["derived"]["days"][0]

    def cell(result):
        return result["selected"]["resting_bpm"]

    first = cell((await warm())["result"])
    assert first["value"] == 50
    assert [item["value"] for item in first["alternatives"]] == [55]
    builder = None
    async with pg_sessions() as rival, pg_sessions() as sighting:
        try:
            # R: B returns (its eligibility changes) and stays uncommitted.
            await rival.execute(
                update(RawHealthData).where(key["b"]).values(source_deleted_at=None)
            )
            # S: an archive fold moves A's effective rank past B (08:04 -> 08:06).
            await sighting.execute(text("SET LOCAL statement_timeout = '20s'"))
            await sighting.execute(
                update(RawHealthData)
                .where(key["a"])
                .values(raw_json=RawHealthData.raw_json, last_seen_at=T0 + timedelta(minutes=6))
            )
            await rival.commit()
            # A builder starts between the two commits; it must not publish R's B alone.
            builder = asyncio.create_task(warm())
            await blocked_or_done(pg_sessions, builder)
            await sighting.commit()
            await asyncio.wait_for(builder, 30)
        finally:
            if builder is not None and not builder.done():
                builder.cancel()
                await asyncio.gather(builder, return_exceptions=True)
    reply = await warm()
    async with pg_sessions() as session:
        fresh = (await context.build(session, DAY, "UTC")).model_dump(
            mode="json", exclude_unset=True
        )
    assert reply["state"] == "current"
    got, want = cell(reply["result"]), cell(fresh)
    assert [item["value"] for item in want["alternatives"]] == [55]  # A outranks B again
    assert got["value"] == want["value"] == 50
    assert got["alternatives"] == want["alternatives"]
    # P07/P08: the reply is Umay's keyed copy; the fresh build is the plain cache. The expected
    # side is keyed from the fresh build's own values (independent oracle).
    keyed = KeyedOracle(settings)
    assert got["evidence"] == keyed.evidence(want["evidence"])
    assert reply["result"] == keyed.derived_day({"result": fresh})["result"]
    assert 0 < fresh["input_bytes"] < reply["result"]["input_bytes"] == 65536
