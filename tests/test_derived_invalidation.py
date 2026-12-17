"""Commit/rollback, identity undo, flags and persistent bounded refresh contracts."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from derived_records import (
    ADAPTER_KINDS,
    DAY,
    RAW_MUTATIONS,
    T0,
    cache,
    manual,
    read,
    sleep,
    snapshot,
    steps,
    store,
    streams,
    summary,
)
from sqlalchemy import select, update
from sqlalchemy.exc import DataError, InterfaceError, OperationalError
from support.invalidation import drain_invalidations

from app.core.providers import DEMO, GARMIN
from app.google_health.data_types import REGISTRY
from app.models.derived import DerivedDay
from app.models.health import RestingHeartRate, SleepSession, Steps
from app.models.state import RawHealthData
from app.services.archive.manual_flags import record_flag
from app.services.archive.source_deletions import mark_source_deletions
from app.services.archive.storage import store_records
from app.services.dashboard_views import selected_build_context
from app.services.identities.identity_options import SourceDecision
from app.services.interpretation import derived
from app.services.interpretation.canonical_daily import METHOD
from app.services.interpretation.canonical_types import prepared_day_inputs
from app.services.interpretation.derived import DerivedRefresh, register_range


async def test_refetch_only_changes_seen_time_and_never_recalculates(sessions):
    record = steps()
    await store(sessions, "steps", record)
    original = await read(sessions)
    before = await cache(sessions)
    for _ in range(3):
        await store(sessions, "steps", deepcopy(record))
        assert await read(sessions) == original
    after = await cache(sessions)
    assert (after.build_count, after.revision) == (before.build_count, before.revision)
    assert await DerivedRefresh(sessions).run() == 0


async def test_date_and_value_corrections_invalidate_both_days_and_registered_zones(sessions):
    await store(sessions, "steps", steps())
    for zone in ("UTC", "Europe/Paris"):
        await read(sessions, DAY, DAY + timedelta(days=1), zone)
    await store(sessions, "steps", steps(count=240, start=T0 + timedelta(days=1)))
    for zone in ("UTC", "Europe/Paris"):
        for day in (DAY, DAY + timedelta(days=1)):
            row = await cache(sessions, day, zone)
            assert row.revision > row.built_revision
        card = await read(sessions, DAY, DAY + timedelta(days=1), zone)
        assert streams(card, "steps", 0) == []
        assert streams(card, "steps", 1)[0]["value"] == 240


async def test_summary_date_correction_invalidates_old_and_new_civil_dates(sessions):
    kind = "daily-resting-heart-rate"
    await store(sessions, kind, summary(kind, beatsPerMinute=50))
    await read(sessions, DAY, DAY + timedelta(days=1), "Pacific/Honolulu")
    await store(sessions, kind, summary(kind, day=DAY + timedelta(days=1), beatsPerMinute=60))
    card = await read(sessions, DAY, DAY + timedelta(days=1), "Pacific/Honolulu")
    assert streams(card, "resting_bpm", 0) == []
    assert streams(card, "resting_bpm", 1)[0]["value"] == 60


async def test_deletion_service_and_revival_refresh_values_without_deleting_archive(sessions):
    await store(sessions, "steps", steps())
    await read(sessions)
    async with sessions() as session, session.begin():
        count = await mark_source_deletions(
            # Any fetch instant after the record was stored; a fixed date failed once the
            # calendar overtook T0 + 365 days.
            session,
            REGISTRY["steps"],
            T0,
            T0 + timedelta(days=1),
            datetime(9999, 1, 1, tzinfo=UTC),
        )
        assert count == 1
    assert streams(await read(sessions)) == []
    await store(sessions, "steps", steps())
    assert streams(await read(sessions))[0]["value"] == 120
    async with sessions() as session:
        assert len((await session.scalars(select(RawHealthData))).all()) == 1


@pytest.mark.parametrize("normalized", [False, True])
@pytest.mark.parametrize("kind", ["steps", "sleep"])
async def test_quarantine_and_release_rebuild_eligibility(sessions, normalized, kind):
    await store(sessions, kind, steps() if kind == "steps" else sleep())
    if kind == "sleep":
        await store(sessions, kind, sleep(duration="1e20s"))
    await read(sessions)
    model = {"steps": Steps, "sleep": SleepSession}[kind] if normalized else RawHealthData
    for flag in (True, False):
        async with sessions() as session, session.begin():
            await session.execute(update(model).values(is_quarantined=flag))
        assert bool(streams(await read(sessions))) is not flag


async def test_normalized_correction_invalidates_but_raw_supplies_value_and_time(sessions):
    await store(sessions, "steps", steps())
    await read(sessions, DAY, DAY + timedelta(days=1))
    async with sessions() as session, session.begin():
        await session.execute(
            update(Steps).values(
                start_time=T0 + timedelta(days=1),
                end_time=T0 + timedelta(days=1, hours=1),
                count=25,
            )
        )
    card = await read(sessions, DAY, DAY + timedelta(days=1))
    assert streams(card, day=0)[0]["value"] == 120 and streams(card, day=1) == []


async def test_manual_flags_invalidate_future_latest_profile_and_are_reversible(sessions):
    older = await manual(sessions, 70, T0 - timedelta(days=30))
    newest = await manual(sessions, 80)
    await read(sessions, DAY, DAY + timedelta(days=2))
    for mark, expected in ((True, 70), (False, 80)):
        async with sessions() as session, session.begin():
            assert await record_flag(session, newest, "test", mark)
        for offset in range(3):
            row = await cache(sessions, DAY + timedelta(days=offset))
            assert row.revision > row.built_revision
        card = await read(sessions, DAY, DAY + timedelta(days=2))
        assert [item["result"]["manual_profile"][0]["value"] for item in card["days"]] == [
            expected
        ] * 3
    assert older != newest
    # A newly inserted latest measurement also invalidates a day computed beforehand.
    await manual(sessions, 85, T0 + timedelta(hours=1))
    assert (await read(sessions))["days"][0]["result"]["manual_profile"][0]["value"] == 85


async def test_prepared_day_is_rechecked_under_its_fence(sessions, monkeypatch):
    day_before, moved_to, excluded_day, competing = (
        DAY + timedelta(days=offset) for offset in (-1, 1, 2, 3)
    )
    await manual(sessions, 70, T0 - timedelta(days=2))
    flagged = await manual(sessions, 80)
    async with sessions.begin() as session:
        moving = Steps(
            provider=DEMO,
            google_data_point_id="synthetic-moving-direct",
            source_record_id=f"steps:{DAY}",
            start_time=T0,
            end_time=T0 + timedelta(hours=1),
            count=35,
        )
        excluded = RestingHeartRate(
            provider=GARMIN,
            google_data_point_id="synthetic-rejected-direct",
            source_record_id=f"resting-heart-rate:{excluded_day}",
            bpm=65,
            timestamp=T0 + timedelta(days=2),
            is_quarantined=True,
        )
        session.add_all((moving, excluded))
        await session.flush()
    context = selected_build_context()
    prepare, build_day = derived._prepare_chunk, derived.build_day
    builds, revision_at_preparation = {}, {}

    async def change_after_preparation(*args, **kwargs):
        prepared = await prepare(*args, **kwargs)
        revision_at_preparation.update({day: row.revision for day, row in prepared.items()})
        assert not prepared[moved_to].inputs.occupied(DEMO, "steps")
        async with sessions.begin() as session:
            await session.execute(
                update(Steps)
                .where(Steps.id == moving.id)
                .values(
                    source_record_id=f"steps:{moved_to}",
                    start_time=T0 + timedelta(days=1),
                    end_time=T0 + timedelta(days=1, hours=1),
                )
            )
            await record_flag(session, flagged, "test", True)
        return prepared

    async def change_between_commits(factory, day, timezone, *args, **kwargs):
        result = await build_day(factory, day, timezone, *args, **kwargs)
        if day == day_before:
            async with sessions.begin() as session:
                await session.execute(
                    update(RestingHeartRate)
                    .where(RestingHeartRate.id == excluded.id)
                    .values(bpm=6555)
                )
            rival = await build_day(factory, competing, timezone, context=context)
            assert rival["state"] == "current"
        return result

    async def observe(session, day, timezone, **kwargs):
        builds[day] = prepared_day_inputs(session, day, timezone, context.selection_key) is not None
        return await context.build(session, day, timezone, **kwargs)

    monkeypatch.setattr(derived, "_prepare_chunk", change_after_preparation)
    monkeypatch.setattr(derived, "build_day", change_between_commits)
    assert (
        await derived.build_range(
            sessions, day_before, competing, "UTC", context=replace(context, build=observe)
        )
        == 5
    )
    assert builds == {day_before: True, DAY: False, moved_to: False, excluded_day: False}
    async with sessions() as session:
        rows = (await session.scalars(select(DerivedDay).order_by(DerivedDay.day))).all()
        for row in rows:
            fresh = await context.build(session, row.day, row.timezone)
            stored = dict(row.result)
            assert sorted(
                (
                    (table, key, size, tuple(scopes))
                    for table, key, size, scopes in stored.pop("_scoped_input_members")
                )
            ) == sorted(fresh.input_members)
            assert stored == fresh.model_dump(mode="json", exclude_unset=True)
            assert row.revision == row.built_revision and row.build_count == 1
            assert (row.revision == revision_at_preparation[row.day]) == (row.day == day_before)
    assert [row.result["selected"]["steps"]["value"] for row in rows] == [
        None,
        None,
        35,
        None,
        None,
    ]
    assert rows[-2].result["selected"]["resting_bpm"]["value"] is None
    assert rows[-2].result["input_rows"] == 3


async def test_rollback_reverts_source_revision_flags_and_partial_build(sessions):
    await store(sessions, "steps", steps())
    identifier = await manual(sessions, 80)
    original = await read(sessions)
    before = await cache(sessions)
    with pytest.raises(RuntimeError):
        async with sessions() as session, session.begin():
            await store_records(session, REGISTRY["steps"], [steps(count=999)])
            await record_flag(session, identifier, "test", True)
            await drain_invalidations(session)
            assert streams(await derived.derived_range(session, DAY, DAY, "UTC"))[0]["value"] == 999
            raise RuntimeError("synthetic rollback")
    assert await read(sessions) == original
    after = await cache(sessions)
    assert (after.revision, after.build_count) == (before.revision, before.build_count)


async def test_change_during_build_stays_pending_and_is_not_returned_current(sessions, monkeypatch):
    await store(sessions, "steps", steps())
    original = derived.canonical_day
    changed = False

    async def changing(session, day, timezone):
        nonlocal changed
        result = await original(session, day, timezone)
        if not changed:
            changed = True
            await store_records(session, REGISTRY["steps"], [steps(count=999)])
            await drain_invalidations(session)
        return result

    monkeypatch.setattr(derived, "canonical_day", changing)
    result = await read(sessions)
    assert result["days"][0]["state"] == "stale" and result["days"][0]["result"] is None
    assert (await cache(sessions)).revision != (await cache(sessions)).built_revision
    # A new worker instance after restart sees the outstanding revision.
    assert await DerivedRefresh(sessions).run() == 1
    assert streams(await read(sessions))[0]["value"] == 999


async def test_bounded_refresh_persists_progress_and_never_discovers_full_archive(
    sessions, monkeypatch
):
    await store(sessions, "steps", steps(), steps(count=240))
    await manual(sessions, 80)
    first, last = DAY - timedelta(days=20), DAY
    async with sessions() as session, session.begin():
        await register_range(session, first, last, "UTC")
        before = await snapshot(session)
    assert await DerivedRefresh(sessions).run() == 16
    async with sessions() as session:
        rows = list((await session.scalars(select(DerivedDay).order_by(DerivedDay.day))).all())
        assert [row.build_count for row in rows] == [1] * 16 + [0] * 5
    original = derived.canonical_day

    # An interruption (cancelled worker, shutdown) is not a failed build: it rolls back
    # and the day stays pending. Ordinary build errors are isolated, tested below.
    async def fail(session, day, timezone):
        raise asyncio.CancelledError

    monkeypatch.setattr(derived, "canonical_day", fail)
    with pytest.raises(asyncio.CancelledError):
        await DerivedRefresh(sessions).run()
    monkeypatch.setattr(derived, "canonical_day", original)
    assert await DerivedRefresh(sessions).run() == 5
    assert await DerivedRefresh(sessions).run() == 0
    await read(sessions, first, last)
    async with sessions() as session:
        assert await snapshot(session) == before
        assert len((await session.scalars(select(DerivedDay))).all()) == 21


async def test_failing_day_is_isolated_recorded_skipped_and_retried_after_a_change(
    sessions, monkeypatch, caplog
):
    first, last = DAY - timedelta(days=2), DAY
    for offset in range(3):
        await store(sessions, "steps", steps(f"day{offset}", start=T0 - timedelta(days=offset)))
    async with sessions() as session, session.begin():
        await register_range(session, first, last, "UTC")
    original = derived.canonical_day
    broken = {DAY - timedelta(days=1)}

    async def fail_one(session, day, timezone):
        if day in broken:
            raise ValueError("synthetic-private-value 998877")
        return await original(session, day, timezone)

    monkeypatch.setattr(derived, "canonical_day", fail_one)
    # The queue builds the other days and records the failure instead of stopping on it.
    assert await DerivedRefresh(sessions).run() == 3
    assert await DerivedRefresh(sessions).run() == 0
    row = await cache(sessions, DAY - timedelta(days=1))
    assert row.revision == row.built_revision and row.result["build_error"]["reason_codes"] == [
        derived.BUILD_FAILED
    ]
    assert "998877" not in caplog.text and "ValueError" in caplog.text
    # A range read returns the healthy days and an explicit error day; no exception.
    card = await read(sessions, first, last)
    assert [item["state"] for item in card["days"]] == ["current", "error", "current"]
    assert card["days"][1]["result"] is None
    assert card["days"][1]["reason_codes"] == [derived.BUILD_FAILED]
    # The record is not lost: a source change on that day makes it pending again.
    monkeypatch.setattr(derived, "canonical_day", original)
    await store(sessions, "steps", steps("day1", count=7, start=T0 - timedelta(days=1)))
    assert await DerivedRefresh(sessions).run() == 1
    assert streams(await read(sessions, first, last), day=1)[0]["value"] == 7


@pytest.mark.parametrize("error_type", [DataError, OperationalError, InterfaceError])
@pytest.mark.parametrize("between", ["success", "source", "alone"])
@pytest.mark.parametrize("initial", ["cold", "dirty", "empty"])
async def test_database_error_after_rollback_only_marks_pending_revision(
    sessions, monkeypatch, caplog, error_type, between, initial
):
    first = DAY - timedelta(days=1)
    for offset in range(2):
        await store(sessions, "steps", steps(f"day{offset}", start=T0 - timedelta(days=offset)))
    await manual(sessions, 80)
    await store(sessions, "steps", steps("day1", count=121, start=T0 - timedelta(days=1)))
    async with sessions() as session, session.begin():
        await register_range(session, first, DAY, "UTC")
    if initial == "dirty":
        await derived.build_day(sessions, first, "UTC")
        await store(sessions, "steps", steps("day1", count=122, start=T0 - timedelta(days=1)))
    elif initial == "empty":
        async with sessions() as session, session.begin():
            await session.execute(update(DerivedDay).values(built_revision=DerivedDay.revision))
    async with sessions() as session:
        before = await snapshot(session)
    original = derived.canonical_day
    attempted = False

    async def fail(session, day, timezone):
        nonlocal attempted
        if day == first and not attempted:
            attempted = True
            await original(session, day, timezone)
            await session.execute(
                update(DerivedDay).where(DerivedDay.day == day).values(build_count=99)
            )
            raise error_type("998877", {"health": 998877}, Exception("998877"))
        return await original(session, day, timezone)

    @asynccontextmanager
    async def interleaved_sessions():
        nonlocal before, completed
        try:
            async with sessions() as session:
                yield session
        except error_type:
            # session.begin() has rolled back and the failed session is closed.
            if between == "success":
                await derived.build_day(sessions, first, "UTC")
            elif between == "source":
                await store(
                    sessions, "steps", steps("day1", count=123, start=T0 - timedelta(days=1))
                )
            completed = await cache(sessions, first)
            async with sessions() as session:
                if between == "source":
                    before = await snapshot(session)  # exclude the intentional source write
                else:
                    assert await snapshot(session) == before
            raise

    completed = None
    monkeypatch.setattr(derived, "canonical_day", fail)
    assert await DerivedRefresh(interleaved_sessions).run() == 2
    row = await cache(sessions, first)
    assert completed is not None
    if between == "alone" and error_type is DataError:
        assert row.revision == row.built_revision and derived.build_failed(row.result)
        assert row.build_count == completed.build_count + 1 and "998877" not in repr(row.result)
    else:
        fields = ("result", "built_revision", "computed_at", "build_count")
        assert [getattr(row, key) for key in fields] == [getattr(completed, key) for key in fields]
    pending = between == "source" or (between == "alone" and error_type is not DataError)
    assert (row.revision != row.built_revision or row.result is None) is pending
    assert (await cache(sessions)).revision == (await cache(sessions)).built_revision
    assert "998877" not in caplog.text
    assert await DerivedRefresh(sessions).run() == int(pending)
    card = await read(sessions, first, DAY)
    expected = "error" if between == "alone" and error_type is DataError else "current"
    assert [item["state"] for item in card["days"]] == [expected, "current"]
    async with sessions() as session:
        assert await snapshot(session) == before


async def test_range_build_commits_each_day_before_the_next(sessions, monkeypatch):
    first = DAY - timedelta(days=2)
    for offset in range(3):
        await store(sessions, "steps", steps(f"day{offset}", start=T0 - timedelta(days=offset)))
    original = derived.canonical_day

    async def interrupt_last(session, day, timezone):
        if day == DAY:
            raise asyncio.CancelledError
        return await original(session, day, timezone)

    monkeypatch.setattr(derived, "canonical_day", interrupt_last)
    with pytest.raises(asyncio.CancelledError):
        await derived.build_range(sessions, first, DAY, "UTC")
    async with sessions() as session:
        rows = (await session.scalars(select(DerivedDay).order_by(DerivedDay.day))).all()
        # Every day was registered up front; the two built days were already committed.
        assert [row.build_count for row in rows] == [1, 1, 0]
    monkeypatch.setattr(derived, "canonical_day", original)
    assert await derived.build_range(sessions, first, DAY, "UTC") == 1
    assert await derived.build_range(sessions, first, DAY, "UTC") == 0


async def test_cold_day_failure_is_recorded_and_a_daily_read_still_answers(sessions, monkeypatch):
    from sqlalchemy.exc import DataError

    from app.services.umay import codex_health

    first = DAY - timedelta(days=1)
    for offset in range(2):
        await store(sessions, "steps", steps(f"day{offset}", start=T0 - timedelta(days=offset)))
    from dataclasses import replace

    original = codex_health.selected_build_context

    def context(*args, **kwargs):
        selected = original(*args, **kwargs)

        async def fail_first(session, day, timezone):
            if day == first:
                raise DataError("synthetic", {}, Exception())
            return await selected.build(session, day, timezone)

        return replace(selected, build=fail_first)

    monkeypatch.setattr(codex_health, "selected_build_context", context)
    args = {"action": "daily", "start_date": str(first), "end_date": str(DAY), "timezone": "UTC"}
    result = await codex_health.read_health(sessions, args)
    assert [item["state"] for item in result["derived"]["days"]] == ["error", "current"]
    assert result["days"][0]["steps"] == 120  # legacy scalars are unaffected
    # Interpretation actions refuse explicitly instead of failing the whole tool call.
    refused = await codex_health.read_health(sessions, dict(args, action="sleep"))
    assert refused["code"] == derived.BUILD_FAILED


@pytest.mark.parametrize("days", [0, 367])
async def test_rebuild_range_is_bounded(sessions, days):
    with pytest.raises(ValueError, match="366"):
        await read(sessions, DAY, DAY + timedelta(days=days - 1))


async def test_method_version_has_a_separate_cache_key(sessions):
    await store(sessions, "steps", steps())
    await read(sessions)
    async with sessions() as session, session.begin():
        await session.execute(update(DerivedDay).values(method="source-daily/3"))
    await store(sessions, "steps", steps(count="1e100"))
    await read(sessions)
    async with sessions() as session:
        rows = (await session.scalars(select(DerivedDay))).all()
        assert {row.method: row.result["streams"][0]["value"] for row in rows} == {
            "source-daily/3": 120,
            METHOD: 1e100,
        }


async def test_identity_link_and_owner_undo_invalidate_existing_results(sessions, clock):
    from identity_records import STEPS, fitbit
    from identity_records import steps as unnamed_steps
    from identity_records import store as identity_store

    from app.parsers.identity import source_fingerprint
    from app.services.identities.identity_backfill import identity_backfill
    from app.services.identities.identity_decisions import decide_sources

    first, second = fitbit("Synthetic A"), fitbit("Synthetic B")
    for minute in range(2):
        at = T0 + timedelta(minutes=minute)
        await identity_store(
            sessions, STEPS, unnamed_steps(10, at, first), unnamed_steps(10, at, second)
        )
    await identity_backfill(sessions)
    assert len(streams(await read(sessions))) == 2
    a, b = source_fingerprint(first), source_fingerprint(second)
    await decide_sources(sessions, "steps", request=SourceDecision("link", a[:12], b[:12]))
    assert (await cache(sessions)).revision > (await cache(sessions)).built_revision
    assert sum(row["value"] for row in streams(await read(sessions))) == 20
    await decide_sources(sessions, "steps", request=SourceDecision("reject", a[:12], b[:12]))
    assert (await cache(sessions)).revision > (await cache(sessions)).built_revision
    assert sorted(row["value"] for row in streams(await read(sessions))) == [20, 20]


async def test_deleted_holder_invalidates_a_held_record_on_another_day(sessions):
    from app.models.identity_tables import RawHealthDataSupersession

    await store(sessions, "steps", steps("old"), steps("new", start=T0 + timedelta(days=1)))
    async with sessions() as session, session.begin():
        old, new = (
            await session.scalars(select(RawHealthData).order_by(RawHealthData.source_start_time))
        ).all()
        session.add(
            RawHealthDataSupersession(
                old_raw_id=old.id,
                new_raw_id=new.id,
                data_type="steps",
                old_google_data_point_id=old.google_data_point_id,
                new_google_data_point_id=new.google_data_point_id,
                reason="duplicate",
                old_fingerprint="a" * 64,
                new_fingerprint="a" * 64,
                same_reading=True,
                new_payload_hash=new.payload_hash,
            )
        )
    assert streams(await read(sessions)) == []
    async with sessions() as session, session.begin():
        await session.execute(
            update(RawHealthData).where(RawHealthData.id == new.id).values(source_deleted_at=T0)
        )
    assert streams(await read(sessions))[0]["value"] == 120


@pytest.mark.parametrize("kind", ["heart-rate", *ADAPTER_KINDS])
@pytest.mark.parametrize("operation", RAW_MUTATIONS)
async def test_raw_and_identity_mutations_only_dirty_adapter_days(sessions, kind, operation):
    from derived_records import raw_mutation

    mutation = await raw_mutation(sessions, kind, operation)
    last = DAY + timedelta(days=1)
    async with sessions.begin() as session:
        await register_range(session, DAY, last, "UTC")
    before = [(await cache(sessions, day)).revision for day in (DAY, last)]
    async with sessions.begin() as session:
        await session.execute(mutation)
    after = [(await cache(sessions, day)).revision for day in (DAY, last)]
    affected = [] if kind == "heart-rate" or operation == "unchanged" else [0]
    if affected and operation in ("move", "supersession"):
        affected.append(1)
    assert [right - left for left, right in zip(before, after, strict=True)] == [
        int(index in affected) for index in range(2)
    ]


SELECTED_METHODS = ("source-daily/15:0123456789abcdef", "source-daily/15:fedcba9876543210")
SELECTED_ZONES = ("UTC", "Europe/Paris")


async def register_selected(sessions, first, last, *, methods=SELECTED_METHODS):
    async with sessions.begin() as session:
        for zone in SELECTED_ZONES:
            await register_range(session, first, last, zone)
        rows = (await session.scalars(select(DerivedDay))).all()
        session.add_all(
            DerivedDay(
                day=row.day,
                timezone=row.timezone,
                method=method,
                window_start=row.window_start,
                window_stop=row.window_stop,
                civil_start=row.civil_start,
                civil_stop=row.civil_stop,
            )
            for row in rows
            for method in methods
        )


async def revision_map(sessions):
    async with sessions() as session:
        rows = await session.execute(
            select(DerivedDay.day, DerivedDay.timezone, DerivedDay.method, DerivedDay.revision)
        )
        return {(day, zone, method): revision for day, zone, method, revision in rows}


def selected_changes(before, after):
    return {
        (day, zone, method)
        for (day, zone, method), old in before.items()
        if method in SELECTED_METHODS and after[day, zone, method] != old
    }


def selected_on(*days_and_zones):
    return {(day, zone, method) for day, zone in days_and_zones for method in SELECTED_METHODS}


async def test_selected_revision_changes_for_direct_values_choices_and_evidence(sessions):
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    from apple_norm_records import quantity
    from sqlalchemy import insert

    from app.core.providers import APPLE, DEMO, GARMIN, apple_record_key
    from app.models.garmin import GarminRawRecord
    from app.models.health import HeartRate, RestingHeartRate
    from app.models.sleep_choices import SleepMainChoiceEvent
    from app.services.providers import apple_archive, apple_readers

    tomorrow = DAY + timedelta(days=1)
    late = T0 + timedelta(hours=23)
    await register_selected(sessions, DAY, tomorrow)
    same_day = selected_on((DAY, "UTC"), (DAY, "Europe/Paris"))
    split_day = selected_on((DAY, "UTC"), (tomorrow, "Europe/Paris"))
    before = await revision_map(sessions)
    async with sessions.begin() as session:
        session.add_all(
            Steps(
                provider=provider,
                google_data_point_id=f"synthetic-{provider}",
                source_record_id=f"steps:{DAY}",
                start_time=late,
                end_time=late + timedelta(days=1),
                count=0,
            )
            for provider in (GARMIN, DEMO)
        )
    direct = await revision_map(sessions)
    assert selected_changes(before, direct) == same_day

    async with sessions.begin() as session:
        session.add(
            GarminRawRecord(
                kind="steps",
                key=str(DAY),
                body={"totalSteps": -1},
                body_sha256="b" * 64,
                first_seen_at=T0,
            )
        )
    fallback = await revision_map(sessions)
    assert selected_changes(direct, fallback) == same_day

    record = quantity("RestingHeartRate", 56, "count/min", late)
    gid = apple_record_key(record.channel, record.kind, record.key)
    async with sessions.begin() as session:
        await apple_archive.write_records(session, [record])
        session.add(
            RestingHeartRate(
                provider=APPLE,
                google_data_point_id=gid,
                source_record_id="synthetic-resting",
                timestamp=late,
                bpm=56,
            )
        )
    apple = await revision_map(sessions)
    assert selected_changes(fallback, apple) == split_day

    async def apple_read():
        from app.services.readers import ArchiveTrace, daily_window

        zone = ZoneInfo("UTC")
        trace = ArchiveTrace()
        async with sessions() as session:
            await apple_readers.daily_values(
                session, daily_window(DAY, 1, zone), zone, {"resting_bpm"}, trace=trace
            )
        return trace.scalars[DAY, "resting_bpm", "HEALTH_KIT"].ids

    origin = await apple_read()
    async with sessions.begin() as session:
        await apple_archive.write_records(
            session, [replace(record, body=record.body | {"value": "57"}, digest="")]
        )
    evidence = await revision_map(sessions)
    assert selected_changes(apple, evidence) == split_day
    assert await apple_read() != origin

    async with sessions.begin() as session:
        await session.execute(
            update(RestingHeartRate)
            .where(RestingHeartRate.google_data_point_id == gid)
            .values(timestamp=late + timedelta(hours=2), bpm=57)
        )
    moved = await revision_map(sessions)
    assert selected_changes(evidence, moved) == split_day | selected_on((tomorrow, "UTC"))

    async with sessions.begin() as session:
        session.add(
            SleepMainChoiceEvent(
                provider=APPLE,
                source="HEALTH_KIT",
                method="stages/1",
                start_time=late - timedelta(hours=7),
                end_time=late,
                action="main",
            )
        )
        await session.execute(
            insert(HeartRate).values(
                provider=APPLE,
                google_data_point_id="synthetic-heart",
                timestamp=T0,
                bpm=80,
            )
        )
    chosen = await revision_map(sessions)
    assert selected_changes(moved, chosen) == split_day
    assert all(chosen[key] == moved[key] for key in chosen if key[2] == METHOD)


async def test_rival_sighting_reselects_without_dirtying_single_summary(sessions, clock):
    from app.core.config import Settings
    from app.services.dashboard_views.selected_read import traced_dashboard_cell
    from app.services.readers import DashboardQuery

    kind = "daily-resting-heart-rate"
    one = summary(kind, "first", beatsPerMinute=61)
    two = summary(kind, "second", beatsPerMinute=57)
    await register_selected(sessions, DAY, DAY)
    await store(sessions, kind, one)
    solitary = await revision_map(sessions)
    clock.advance(minutes=1)
    await store(sessions, kind, one)
    # Every change of a daily summary's sighting expires its days for the selected reader,
    # which ranks rivals by sighting, whether or not a rival is visible (unit F, closing fix:
    # a rival's concurrent change cannot be seen); the canonical method never reads sightings.
    resighted = await revision_map(sessions)
    assert resighted.keys() == solitary.keys()
    assert selected_changes(solitary, resighted) == selected_on(
        *((DAY, zone) for zone in SELECTED_ZONES)
    )
    assert all(resighted[key] == solitary[key] for key in resighted if key[2] == METHOD)
    clock.advance(minutes=1)
    await store(sessions, kind, two)

    async def cell():
        async with sessions() as session:
            return await traced_dashboard_cell(
                session,
                DashboardQuery(DAY, 1, "UTC"),
                DAY,
                "resting_bpm",
                settings=Settings(healthos_sources=["google"]),
            )

    winner = await cell()
    assert winner.value == 57 and winner.evidence is not None
    before = await revision_map(sessions)
    clock.advance(minutes=1)
    await store(sessions, kind, two)
    assert await cell() == winner
    kept = await revision_map(sessions)
    assert kept.keys() == before.keys()
    assert selected_changes(before, kept) == selected_on(*((DAY, zone) for zone in SELECTED_ZONES))
    assert all(kept[key] == before[key] for key in kept if key[2] == METHOD)
    before = kept
    async with sessions() as session:
        archive = dict(
            (await session.execute(select(RawHealthData.id, RawHealthData.payload_hash))).all()
        )
    clock.advance(minutes=1)
    await store(sessions, kind, one)
    after = await revision_map(sessions)
    assert after.keys() == before.keys()
    assert selected_changes(before, after) == selected_on(*((DAY, zone) for zone in SELECTED_ZONES))
    assert all(after[key] == before[key] for key in after if key[2] == METHOD)
    replacement = await cell()
    assert replacement.value == 61 and replacement.evidence is not None
    assert replacement.evidence.digest != winner.evidence.digest
    async with sessions() as session:
        assert (
            dict(
                (await session.execute(select(RawHealthData.id, RawHealthData.payload_hash))).all()
            )
            == archive
        )

    # A quarantined rival no longer changes the ordering of eligible keys; the sighting still
    # expires the selected days (no arm compares ranks), never the canonical ones.
    async with sessions.begin() as session:
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.google_data_point_id.endswith("/second"))
            .values(is_quarantined=True)
        )
    quarantined = await revision_map(sessions)
    clock.advance(minutes=1)
    await store(sessions, kind, one)
    sighted = await revision_map(sessions)
    assert sighted.keys() == quarantined.keys()
    assert selected_changes(quarantined, sighted) == selected_on(
        *((DAY, zone) for zone in SELECTED_ZONES)
    )
    assert all(sighted[key] == quarantined[key] for key in sighted if key[2] == METHOD)
    assert (await cell()).value == 61


async def test_projection_null_retires_old_wake_day(sessions):
    from zoneinfo import ZoneInfo

    from app.core.providers import GARMIN, garmin_record_key
    from app.models.garmin import GarminDailyProjection, GarminRawRecord
    from app.services.providers.garmin_sleep_values import sleep_days

    tomorrow = DAY + timedelta(days=1)
    end = T0 + timedelta(hours=23)
    key = garmin_record_key("sleep", str(DAY), "v2")
    source_key = f"sleep:{DAY}"
    await register_selected(sessions, DAY, tomorrow)
    async with sessions.begin() as session:
        raw = GarminRawRecord(
            kind="sleep",
            key=str(DAY),
            body={"sleepTimeSeconds": 25200},
            body_sha256="b" * 64,
            first_seen_at=T0,
        )
        session.add(raw)
        session.add(
            SleepSession(
                provider=GARMIN,
                google_data_point_id=key,
                source_record_id=source_key,
                start_time=end - timedelta(hours=7),
                end_time=end,
                duration_seconds=25200,
            )
        )
        await session.flush()
        session.add(
            GarminDailyProjection(
                source_record_id=source_key,
                normalized_key=key,
                raw_record_ids={"sleep": raw.id},
            )
        )

    async def values():
        async with sessions() as session:
            return await sleep_days(session, T0, T0 + timedelta(days=2), ZoneInfo("UTC"))

    assert await values() == {DAY: 25200}
    before = await revision_map(sessions)
    async with sessions.begin() as session:
        session.add(
            GarminDailyProjection(
                source_record_id=source_key,
                normalized_key=None,
                raw_record_ids={},
            )
        )
    after = await revision_map(sessions)
    assert selected_changes(before, after) == selected_on((DAY, "UTC"), (tomorrow, "Europe/Paris"))
    assert all(before[key] == after[key] for key in before if key[2] == METHOD)
    assert await values() == {}
    async with sessions() as session:
        assert (await session.scalars(select(SleepSession.google_data_point_id))).all() == [key]


async def test_garmin_legacy_observation_dirties_without_inserting_raw(sessions):
    from garmin_records import daily_steps, store_page

    from app.core.providers import GARMIN, garmin_record_key
    from app.models.garmin import GarminRawRecord
    from app.services.providers.garmin_steps import step_values

    await register_selected(sessions, DAY, DAY)
    async with sessions.begin() as session:
        session.add(
            Steps(
                provider=GARMIN,
                google_data_point_id=garmin_record_key("steps", str(DAY)),
                source_record_id=f"steps:{DAY}",
                start_time=T0,
                end_time=T0 + timedelta(days=1),
                count=123,
            )
        )
    negative = daily_steps(DAY, steps=-1)
    await store_page(sessions, "steps", [negative], T0)
    positive = daily_steps(DAY, steps=123)
    await store_page(sessions, "steps", [positive], T0 + timedelta(minutes=1))
    before = await revision_map(sessions)

    async def traced_values():
        evidence = {}
        async with sessions() as session:
            values = [row async for row in step_values(session, DAY, DAY, evidence=evidence)]
        return values, evidence

    async with sessions() as session:
        raw = (await session.scalars(select(GarminRawRecord.id).order_by(GarminRawRecord.id))).all()
        assert len(raw) == 2
        assert [row async for row in step_values(session, DAY, DAY)] == [(f"steps:{DAY}", 123)]
    traced = await traced_values()
    await store_page(sessions, "steps", [positive], T0 + timedelta(minutes=2))
    assert await traced_values() == traced
    assert await revision_map(sessions) == before
    await store_page(sessions, "steps", [negative], T0 + timedelta(minutes=3))
    async with sessions() as session:
        assert (
            await session.scalars(select(GarminRawRecord.id).order_by(GarminRawRecord.id))
        ).all() == raw
        assert [row async for row in step_values(session, DAY, DAY)] == []
    after = await revision_map(sessions)
    assert selected_changes(before, after) == selected_on(*((DAY, zone) for zone in SELECTED_ZONES))


async def test_apple_step_metadata_and_connected_sleep_cover_the_reader_dates(sessions):
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    from apple_norm_records import hae_metric, stamp
    from apple_norm_records import sleep as apple_stage

    from app.core.providers import APPLE
    from app.services.providers import apple_archive, apple_readers
    from app.services.providers.apple_normalize import normalize_records
    from app.services.readers import ArchiveTrace, daily_window

    tomorrow = DAY + timedelta(days=1)
    first, last = DAY - timedelta(days=4), DAY + timedelta(days=4)
    await register_selected(sessions, first, last)
    late = T0 + timedelta(hours=23)
    step = hae_metric(
        "step_count",
        "count",
        {
            "date": stamp(late),
            "qty": 240,
            "timeZone": "Europe/Paris",
            "device": "Synthetic device",
        },
        aggregation="daily",
    )
    first_stage = apple_stage("AsleepCore", late - timedelta(hours=1), late + timedelta(minutes=45))
    next_stage = apple_stage(
        "AsleepREM",
        late + timedelta(minutes=55),
        late + timedelta(hours=3),
    )
    async with sessions.begin() as session:
        new = await apple_archive.write_records(session, [step, first_stage, next_stage])
        await normalize_records(session, new)

    async def apple_values(day, metrics, timezone="UTC"):
        zone = ZoneInfo(timezone)
        trace = ArchiveTrace()
        async with sessions() as session:
            days, _ = await apple_readers.daily_values(
                session,
                daily_window(day, 1, zone),
                zone,
                metrics,
                trace=trace,
            )
        return days, trace

    async def step_cells():
        cells = {}
        for offset in range((last - first).days + 1):
            date = first + timedelta(days=offset)
            for zone in SELECTED_ZONES:
                values, trace = await apple_values(date, {"steps"}, zone)
                cells[date, zone] = (dict(values), trace.scalars)
        return cells

    _, trace = await apple_values(DAY, {"steps"})
    initial = trace.scalars[DAY, "steps", "HEALTH_KIT"].ids
    prior_cells = await step_cells()
    before = await revision_map(sessions)
    point = step.body["point"] | {"timeZone": "UTC"}
    async with sessions.begin() as session:
        assert await apple_archive.write_records(
            session, [replace(step, body=step.body | {"point": point}, digest="")]
        )
    metadata = await revision_map(sessions)
    changed = selected_changes(before, metadata)
    changed_cells = {key for key, cell in (await step_cells()).items() if cell != prior_cells[key]}
    assert changed_cells == {
        (DAY, "UTC"),
        (DAY, "Europe/Paris"),
        (tomorrow, "UTC"),
        (tomorrow, "Europe/Paris"),
    }
    # The daily bucket also enters the input budget for adjacent reader windows.
    budget_cells = {
        (DAY + timedelta(days=offset), zone) for offset in (-1, 0, 1, 2) for zone in SELECTED_ZONES
    } | {(DAY - timedelta(days=2), "UTC"), (DAY + timedelta(days=3), "Europe/Paris")}
    assert changed == selected_on(*budget_cells)
    assert changed_cells <= budget_cells
    _, trace = await apple_values(DAY, {"steps"})
    assert trace.scalars[DAY, "steps", "HEALTH_KIT"].ids != initial

    earlier, _ = await apple_values(tomorrow, {"sleep_seconds"})
    async with sessions.begin() as session:
        await session.execute(
            update(SleepSession)
            .where(
                SleepSession.provider == APPLE,
                SleepSession.end_time == first_stage.end,
            )
            .values(is_quarantined=True)
        )
    after = await revision_map(sessions)
    assert selected_on((tomorrow, "UTC"), (tomorrow, "Europe/Paris")) <= selected_changes(
        metadata, after
    )
    shorter, _ = await apple_values(tomorrow, {"sleep_seconds"})
    assert shorter[tomorrow]["sleep_seconds"] < earlier[tomorrow]["sleep_seconds"]


async def test_apple_offset_bucket_dirties_display_day_with_mask_evidence(sessions):
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    from apple_norm_records import hae_metric, stamp

    from app.services.providers import apple_archive, apple_readers
    from app.services.providers.apple_normalize import normalize_records
    from app.services.readers import ArchiveTrace, daily_window

    tomorrow = DAY + timedelta(days=1)
    await register_selected(sessions, DAY - timedelta(days=1), tomorrow + timedelta(days=1))
    bucket = hae_metric(
        "step_count",
        "count",
        {"date": stamp(T0), "qty": 120, "device": "Synthetic watch", "source": "Synthetic watch"},
        aggregation="daily",
    )
    timed = [
        hae_metric(
            "step_count",
            "count",
            {
                "date": stamp(T0 + timedelta(hours=23)),
                "qty": 20,
                "device": device,
                "source": device,
            },
            aggregation="hours",
        )
        for device in ("Synthetic watch", "Synthetic phone")
    ]
    async with sessions.begin() as session:
        await normalize_records(
            session, await apple_archive.write_records(session, [bucket, *timed])
        )

    async def next_day():
        zone = ZoneInfo("Europe/Paris")
        trace = ArchiveTrace()
        async with sessions() as session:
            values, _ = await apple_readers.daily_values(
                session, daily_window(tomorrow, 1, zone), zone, {"steps"}, trace=trace
            )
        return values[tomorrow]["steps"], trace.scalars[tomorrow, "steps", "HEALTH_KIT"].ids

    before = await revision_map(sessions)
    value, evidence = await next_day()
    async with sessions.begin() as session:
        point = bucket.body["point"] | {"qty": 140}
        assert await apple_archive.write_records(
            session, [replace(bucket, body=bucket.body | {"point": point}, digest="")]
        )
    amount, proof = await next_day()
    assert amount == value == 20
    assert proof != evidence
    assert selected_changes(before, await revision_map(sessions)) == selected_on(
        *(
            (DAY + timedelta(days=offset), zone)
            for offset in (-1, 0, 1, 2)
            for zone in SELECTED_ZONES
        )
    )


@pytest.mark.parametrize("gap_us", [3_599_999_999, 3_600_000_000])
async def test_selected_sleep_stage_gap_preserves_microseconds(sessions, gap_us):
    from zoneinfo import ZoneInfo

    from app.services.providers import apple_readers
    from app.services.readers import daily_window

    tomorrow = DAY + timedelta(days=1)
    await register_selected(sessions, DAY, tomorrow)
    edge = T0 + timedelta(hours=23, microseconds=500000)
    spans = [
        (edge - timedelta(hours=2), edge),
        (edge + timedelta(microseconds=gap_us), edge + timedelta(hours=4)),
    ]
    async with sessions.begin() as session:
        for index, (start, end) in enumerate(spans):
            session.add(
                SleepSession(
                    provider="APPLE",
                    google_data_point_id=f"synthetic-stage-{index}",
                    source_record_id=f"export:synthetic:{index}:deep",
                    device="Synthetic device",
                    start_time=start,
                    end_time=end,
                    duration_seconds=(end - start).total_seconds(),
                )
            )

    async def next_day():
        zone = ZoneInfo("UTC")
        async with sessions() as session:
            values, _ = await apple_readers.daily_values(
                session, daily_window(tomorrow, 1, zone), zone, {"sleep_seconds"}
            )
        return values[tomorrow]["sleep_seconds"]

    before = await revision_map(sessions)
    duration = await next_day()
    async with sessions.begin() as session:
        await session.execute(
            update(SleepSession)
            .where(SleepSession.google_data_point_id == "synthetic-stage-0")
            .values(is_quarantined=True)
        )
    connected = gap_us < 3_600_000_000
    assert (await next_day() < duration) == connected
    dirty = selected_changes(before, await revision_map(sessions))
    # Both cases consider the fragment for the budget, even with separate sessions.
    assert selected_on((tomorrow, "UTC")) <= dirty
