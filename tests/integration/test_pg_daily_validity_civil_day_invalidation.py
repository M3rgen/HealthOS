"""The civil summary invalidation vectors on PostgreSQL (migration 0063)."""

import pytest
from support.civil_day_invalidation import (
    CivilOracle,
    check_canonical_civil_expiry,
    check_correction_expires_old_and_new_civil_days,
    check_cross_midnight_eligibility_and_sighting_withdrawal,
    check_cross_midnight_identity_eligibility,
    check_equal_fingerprint_links_ignore_device_decisions,
    check_identity_endpoints_on_distinct_civil_days,
    check_late_cross_midnight_insert,
    check_normalized_quarantine_membership,
    check_physical_day_move_keeps_civil_day,
    check_reactivated_holder_hides_point_on_another_civil_day,
    check_rejected_remote_zero_expires_input_accounting,
    check_remote_same_key_replacement,
    check_resighting_same_civil_day_rival,
    check_sighting_withdrawal_and_byte_tie,
    check_unchanged_sightings_expire_nothing,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def oracle(pg_sessions):
    return CivilOracle(pg_sessions)


@pytest.mark.parametrize("hours", [1, 24])
@pytest.mark.parametrize("write", ["insert-sighting", "raw-last-seen", "update-sighting"])
async def test_pg_resighting_same_civil_day_rival(pg_sessions, oracle, hours, write):
    await check_resighting_same_civil_day_rival(pg_sessions, oracle, hours, write)


@pytest.mark.parametrize(
    "write",
    [
        "quarantine",
        "release",
        "normalized-quarantine",
        "normalized-release",
        "source-delete",
        "source-revive",
        "remove-sighting",
    ],
)
async def test_pg_cross_midnight_eligibility_and_sighting_withdrawal(pg_sessions, oracle, write):
    await check_cross_midnight_eligibility_and_sighting_withdrawal(pg_sessions, oracle, write)


async def test_pg_late_cross_midnight_insert(pg_sessions, oracle, clock):
    await check_late_cross_midnight_insert(pg_sessions, oracle, clock)


@pytest.mark.parametrize("write", ["supersession", "join-devices", "split-devices"])
async def test_pg_cross_midnight_identity_eligibility(pg_sessions, oracle, write):
    await check_cross_midnight_identity_eligibility(pg_sessions, oracle, write)


async def test_pg_correction_expires_old_and_new_civil_days(pg_sessions, oracle):
    await check_correction_expires_old_and_new_civil_days(pg_sessions, oracle)


async def test_pg_rejected_remote_zero_expires_input_accounting(pg_sessions, oracle):
    await check_rejected_remote_zero_expires_input_accounting(pg_sessions, oracle)


@pytest.mark.parametrize(
    "change,before,after",
    [
        ("rejected-correction", 61, None),
        ("payload-only", 61, 62),
        ("platform", 61, 59),
        ("valid-to-invalid", 61, None),
        ("invalid-to-valid", None, 61),
    ],
)
async def test_pg_remote_same_key_replacement(pg_sessions, oracle, change, before, after):
    await check_remote_same_key_replacement(pg_sessions, oracle, change, before, after)


async def test_pg_physical_day_move_keeps_civil_day(pg_sessions, oracle, monkeypatch):
    await check_physical_day_move_keeps_civil_day(pg_sessions, oracle, monkeypatch)


@pytest.mark.parametrize("change", ["backwards", "reassign"])
async def test_pg_sighting_withdrawal_and_byte_tie(pg_sessions, oracle, change):
    await check_sighting_withdrawal_and_byte_tie(pg_sessions, oracle, change)


@pytest.mark.parametrize("change", ["insert", "delete", "key-move"])
async def test_pg_normalized_quarantine_membership(pg_sessions, oracle, change):
    await check_normalized_quarantine_membership(pg_sessions, oracle, change)


@pytest.mark.parametrize(
    "change",
    ["link", "join-left", "join-right", "split-left", "split-right", "delete", "quarantine"],
)
async def test_pg_identity_endpoints_on_distinct_civil_days(pg_sessions, oracle, change):
    await check_identity_endpoints_on_distinct_civil_days(pg_sessions, oracle, change)


@pytest.mark.parametrize("change", ["source-revive", "raw-release"])
async def test_pg_reactivated_holder_hides_point_on_another_civil_day(pg_sessions, oracle, change):
    await check_reactivated_holder_hides_point_on_another_civil_day(pg_sessions, oracle, change)


@pytest.mark.parametrize("write", ["late-insert", "civil-move", "holder-quarantine"])
async def test_pg_canonical_civil_expiry(pg_sessions, write):
    await check_canonical_civil_expiry(pg_sessions, write)


async def test_pg_late_civil_insert_waits_for_builder(pg_sessions):
    """A late +24 h summary cannot slip past a builder of its civil day: it waits on the
    build fence, then expires the day the builder has just published."""
    import asyncio

    from derived_records import DAY, store, summary
    from sqlalchemy import text
    from support.daily_validity_google import REST, discordant_rest
    from test_pg_selected_input_invalidation import _until_fence_waiter

    from app.google_health.data_types import REGISTRY
    from app.models.derived import DerivedDay
    from app.services.archive.storage import store_records
    from app.services.dashboard_views import selected_build_context
    from app.services.identities import Policy
    from app.services.interpretation import derived
    from app.services.interpretation.canonical_daily import SELECTED_METHOD

    context = selected_build_context(policy=Policy())
    method = f"{SELECTED_METHOD}:{context.selection_key}"
    await store(pg_sessions, REST, summary(REST, "b", beatsPerMinute=59))
    await derived.build_range(pg_sessions, DAY, DAY, "UTC", context=context)

    async def write():
        async with pg_sessions.begin() as writer:
            await writer.execute(text("SET LOCAL statement_timeout = '8s'"))
            await store_records(writer, REGISTRY[REST], [discordant_rest("a")])

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        async with pg_sessions.begin() as builder:
            assert await derived.build_fence(builder)
            row = await builder.get(DerivedDay, (DAY, "UTC", method))
            row.revision += 1
            await builder.flush()
            writing = tasks.create_task(write())
            await _until_fence_waiter(pg_sessions, writing)
            result = await derived.rebuild_day(builder, DAY, "UTC", context=context)
            assert result["state"] == "current"
            assert result["result"]["selected"]["resting_bpm"]["value"] == 59
    async with pg_sessions() as session:
        row = await session.get(DerivedDay, (DAY, "UTC", method))
        assert row.revision == row.built_revision + 1
    async with pg_sessions.begin() as session:
        rebuilt = await derived.rebuild_day(session, DAY, "UTC", context=context)
    assert rebuilt["result"]["selected"]["resting_bpm"]["value"] == 61


@pytest.mark.parametrize("write", ["raw-last-seen", "insert-sighting"])
async def test_pg_spring_forward_concordant_rival(pg_sessions, oracle, database_url, write):
    """A writer in Europe/Brussels on the spring-forward day still finds the concordant rival
    that starts in the UTC day's last hour (the civil day is 24 UTC hours, never a wall day)."""
    from datetime import date, timedelta

    from derived_records import T0, store, summary
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from support.daily_validity_google import REST

    from app.db.engine import ASYNCPG_SERVER_SETTINGS
    from app.models.raw_seen import RawHealthDataSeen
    from app.models.state import RawHealthData

    spring = date(2026, 3, 29)

    def point(name, value, physical):
        return summary(
            REST, name, spring, beatsPerMinute=value, sampleTime={"physicalTime": physical}
        )

    a = point("a", 61, "2026-03-30T00:00:00+00:00")  # civil day only: an index row
    b = point("b", 59, "2026-03-29T23:30:00+00:00")  # concordant: no index row
    await store(pg_sessions, REST, a, b)
    async with pg_sessions.begin() as session:
        for record in (a, b):
            raw = await session.scalar(
                select(RawHealthData).where(RawHealthData.google_data_point_id == record["name"])
            )
            raw.last_seen_at = T0
    (warm,) = await oracle.warm(spring)
    assert warm.cell["value"] == 59
    brussels = create_async_engine(
        database_url,
        connect_args={
            "server_settings": {"TimeZone": "Europe/Brussels", **ASYNCPG_SERVER_SETTINGS}
        },
    )
    try:
        async with async_sessionmaker(brussels).begin() as writer:
            raw = await writer.scalar(
                select(RawHealthData).where(RawHealthData.google_data_point_id == a["name"])
            )
            seen = T0 + timedelta(days=2)
            if write == "insert-sighting":
                writer.add(RawHealthDataSeen(raw_id=raw.id, last_seen_at=seen))
            else:
                raw.last_seen_at = seen
    finally:
        await brussels.dispose()
    await oracle.verify({spring: 61})


@pytest.mark.parametrize("start", ["remote", "same-start"])
async def test_pg_concurrent_rank_changes_expire_the_day(pg_sessions, oracle, start):
    """Two writers move two summaries of one day past each other: a forward from 01:00 to
    03:00, b backward from 04:00 to 02:00. Both statements finish before either commits, so
    each sees the other's old sighting; the day must still expire (a=61 now wins)."""
    from datetime import timedelta

    from derived_records import DAY, T0, store, summary
    from sqlalchemy import text
    from support.daily_validity_google import REST, _raw, discordant_rest

    if start == "remote":
        a, b = discordant_rest("a", hours=24), discordant_rest("b", hours=48, value=59)
    else:
        a, b = summary(REST, "a", beatsPerMinute=61), summary(REST, "b", beatsPerMinute=59)
    # Same transaction as a's move, two more days: c moves forward but stays below d (its day
    # expires with the value unchanged: every sighting change expires), and e's sighting is
    # rewritten unchanged (its day stays current).
    control, unchanged = DAY - timedelta(days=5), DAY - timedelta(days=7)
    c = discordant_rest("c", day=control, hours=24 - 5 * 24, value=63)
    d = discordant_rest("d", day=control, hours=48 - 5 * 24, value=57)
    e = discordant_rest("e", day=unchanged, hours=24 - 7 * 24, value=66)
    await store(pg_sessions, REST, a, b, c, d, e)
    hour = timedelta(hours=1)
    async with pg_sessions.begin() as session:
        for record, seen in ((a, 1), (b, 4), (c, 1), (d, 4), (e, 1)):
            (await _raw(session, record)).last_seen_at = T0 + seen * hour
    first, other, kept = await oracle.warm(DAY, control, unchanged)
    assert (first.cell["value"], other.cell["value"], kept.cell["value"]) == (59, 57, 66)
    async with pg_sessions() as one, pg_sessions() as two:
        for session, record, seen in ((one, a, 3), (two, b, 2), (one, c, 3)):
            await session.execute(text("SET LOCAL statement_timeout = '8s'"))
            (await _raw(session, record)).last_seen_at = T0 + seen * hour
            await session.flush()
        await one.execute(
            text("UPDATE raw_health_data SET last_seen_at = last_seen_at WHERE id = :id"),
            {"id": (await _raw(one, e)).id},
        )
        await one.commit()
        await two.commit()
    await oracle.verify({DAY: 61, control: 57})


async def test_pg_equal_fingerprint_links_ignore_device_decisions(pg_sessions, oracle):
    await check_equal_fingerprint_links_ignore_device_decisions(pg_sessions, oracle)


def _two_summaries(start):
    from derived_records import summary
    from support.daily_validity_google import REST, discordant_rest

    if start == "remote":
        return discordant_rest("a", hours=24), discordant_rest("b", hours=48, value=59)
    return summary(REST, "a", beatsPerMinute=61), summary(REST, "b", beatsPerMinute=59)


async def _sightings(sessions, records, raw, side):
    """Set raw and side sightings (hours after T0) of ``records`` (side None: no side row)."""
    from datetime import timedelta

    from derived_records import T0
    from support.daily_validity_google import _raw

    from app.models.raw_seen import RawHealthDataSeen

    async with sessions.begin() as session:
        for record, hours, side_hours in zip(records, raw, side, strict=True):
            row = await _raw(session, record)
            row.last_seen_at = T0 + timedelta(hours=hours)
            if side_hours is not None:
                session.add(
                    RawHealthDataSeen(raw_id=row.id, last_seen_at=T0 + timedelta(hours=side_hours))
                )


async def _move(session, record, *, raw=None, side=None):
    from datetime import timedelta

    from derived_records import T0
    from sqlalchemy import text
    from support.daily_validity_google import _raw

    from app.models.raw_seen import RawHealthDataSeen

    await session.execute(text("SET LOCAL statement_timeout = '8s'"))
    row = await _raw(session, record)
    if raw is not None:
        row.last_seen_at = T0 + timedelta(hours=raw)
    if side is not None:
        (await session.get(RawHealthDataSeen, row.id)).last_seen_at = T0 + timedelta(hours=side)
    await session.flush()


@pytest.mark.parametrize("start", ["remote", "same-start"])
async def test_pg_masked_raw_and_side_decreases_expire_the_day(pg_sessions, oracle, start):
    """b's raw sighting falls behind its side row (no visible effective change) while another
    writer lowers that side row; both statements finish before either commits. Neither sees
    the other's change, and the day must still expire: a=61 (03:00) now beats b (02:00)."""
    from derived_records import DAY
    from support.daily_validity_google import REST

    a, b = _two_summaries(start)
    from derived_records import store

    await store(pg_sessions, REST, a, b)
    await _sightings(pg_sessions, (a, b), (3, 4), (None, 4))
    (warm,) = await oracle.warm(DAY)
    assert warm.cell["value"] == 59
    async with pg_sessions() as one, pg_sessions() as two:
        await _move(one, b, raw=2)
        await _move(two, b, side=2)
        await one.commit()
        await two.commit()
    await oracle.verify({DAY: 61})


@pytest.mark.parametrize("start", ["remote", "same-start"])
async def test_pg_masked_raw_increase_outlives_a_rebuild(pg_sessions, oracle, start):
    """b's raw sighting rises behind its side row (02:00 → 03:00 under 04:00) and stays open;
    another writer lowers the side row to 01:00 and commits; a builder then rebuilds the day
    while the raw rise is uncommitted. After the raw rise commits, b (03:00) beats a (02:00):
    the day must not stay current at 61."""
    import asyncio

    from derived_records import DAY, store
    from sqlalchemy import text
    from support.civil_day_invalidation import _stored
    from support.daily_validity_google import REST

    from app.services.interpretation.derived import build_day

    a, b = _two_summaries(start)
    await store(pg_sessions, REST, a, b)
    await _sightings(pg_sessions, (a, b), (2, 1), (None, 4))
    (warm,) = await oracle.warm(DAY)
    assert warm.cell["value"] == 59

    async def rebuild():
        for context in oracle.contexts:
            await build_day(pg_sessions, DAY, "UTC", context=context)

    async def settled(task):
        # The builder either finishes or waits on the writers' build fence.
        async with pg_sessions() as session, asyncio.timeout(10):
            while not task.done() and not await session.scalar(  # noqa: ASYNC110
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks "
                    "WHERE locktype = 'advisory' AND NOT granted AND database = "
                    "(SELECT oid FROM pg_database WHERE datname = current_database()))"
                )
            ):
                await asyncio.sleep(0.01)  # poll interval of the bounded pg_locks wait

    async with pg_sessions() as one:
        await _move(one, b, raw=3)
        async with pg_sessions.begin() as two:
            await _move(two, b, side=1)
        builder = asyncio.create_task(rebuild())
        await settled(builder)
        await one.commit()
    await asyncio.wait_for(builder, 30)
    async with pg_sessions() as session:
        for context in oracle.contexts:
            row = await _stored(session, context, DAY)
            if row.revision == row.built:
                assert row.cell["value"] == 59, "stale day current"
    for context in oracle.contexts:
        await build_day(pg_sessions, DAY, "UTC", context=context)
    async with pg_sessions() as session:
        for context in oracle.contexts:
            assert (await _stored(session, context, DAY)).cell["value"] == 59


async def test_pg_unchanged_sightings_expire_nothing(pg_sessions, oracle):
    await check_unchanged_sightings_expire_nothing(pg_sessions, oracle)


@pytest.mark.parametrize("order", ["builder-commits-first", "builder-holds-fence"])
@pytest.mark.parametrize("write", ["side", "raw"])
async def test_pg_fixed_snapshot_sighting_writer_is_refused(pg_sessions, order, write):
    """A sighting writer whose REPEATABLE READ snapshot predates a cold key's registration
    cannot see that key, so its pending insert would queue nothing: a (loser, 01:00 raw,
    02:00 side) overtakes b (03:00) after b=59 was built and published. Sighting writers
    must run READ COMMITTED (unit F, closure fix): the write is refused with SQLSTATE 25000
    in both orders, and the published day matches a fresh build."""
    import asyncio
    from datetime import timedelta

    from derived_records import DAY, T0, store, summary
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from support.daily_validity_google import REST, _raw

    from app.core.sqlstate import sqlstate
    from app.models.derived import DerivedDay
    from app.models.raw_seen import RawHealthDataSeen
    from app.services.dashboard_views import selected_build_context
    from app.services.identities import Policy
    from app.services.interpretation import derived
    from app.services.interpretation.canonical_daily import SELECTED_METHOD

    a, b = summary(REST, "a", beatsPerMinute=61), summary(REST, "b", beatsPerMinute=59)
    await store(pg_sessions, REST, a, b)
    hour = timedelta(hours=1)
    async with pg_sessions.begin() as session:
        loser, winner = await _raw(session, a), await _raw(session, b)
        loser.last_seen_at, winner.last_seen_at = T0 + hour, T0 + 3 * hour
        session.add(RawHealthDataSeen(raw_id=loser.id, last_seen_at=T0 + 2 * hour))
    context = selected_build_context(policy=Policy())
    key = DAY, "UTC", f"{SELECTED_METHOD}:{context.selection_key}"

    async def overtake(writer):
        row = await _raw(writer, a)
        if write == "side":
            (await writer.get(RawHealthDataSeen, row.id)).last_seen_at = T0 + 4 * hour
        else:
            row.last_seen_at = T0 + 4 * hour
        await writer.flush()

    refused = None
    async with pg_sessions() as writer:
        await writer.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        await writer.execute(text("SET LOCAL statement_timeout = '8s'"))
        assert len((await writer.execute(text("SELECT id FROM raw_health_data"))).all()) == 2
        async with pg_sessions() as session:
            assert await session.get(DerivedDay, key) is None  # the key is cold
        if order == "builder-commits-first":
            await derived.build_day(pg_sessions, DAY, "UTC", context=context)
            try:
                await overtake(writer)
                await writer.commit()
            except DBAPIError as error:
                refused = error
        else:
            async with pg_sessions.begin() as builder:
                assert await derived.build_fence(builder)
                await derived.register_range(builder, DAY, DAY, "UTC", context=context)
                await derived.rebuild_day(builder, DAY, "UTC", context=context)
                task = asyncio.create_task(overtake(writer))
                async with pg_sessions() as probe, asyncio.timeout(10):
                    while not task.done() and not await probe.scalar(  # noqa: ASYNC110
                        text(
                            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                            "AND NOT granted AND database = "
                            "(SELECT oid FROM pg_database WHERE datname = current_database()))"
                        )
                    ):
                        await asyncio.sleep(0.01)  # poll interval of the bounded pg_locks wait
            try:
                await asyncio.wait_for(task, 30)
                await writer.commit()
            except DBAPIError as error:
                refused = error
    async with pg_sessions() as session:
        row = await session.get(DerivedDay, key)
        fresh = await context.build(session, DAY, "UTC")
    cached = row.result["selected"]["resting_bpm"]["value"]
    if row.revision == row.built_revision:
        assert cached == fresh.selected["resting_bpm"].value, "stale day current"
    assert refused is not None and sqlstate(refused.orig) == "25000", refused
    assert fresh.selected["resting_bpm"].value == 59
