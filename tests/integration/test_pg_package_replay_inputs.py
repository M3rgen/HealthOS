"""Replay inputs and cache comparisons from a PostgreSQL export snapshot."""

import io
import json
from datetime import timedelta
from zipfile import ZipFile

import pytest
from derived_records import point, steps, store
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from test_heart_corrections import heart
from test_package_export import CONFIGURED_DB, set_export_bind_password, table_rows
from test_package_export import export_settings as export_settings
from test_package_options import WHEN, archive_at, jsonl
from test_package_replay_inputs import CHECKS, seed_projection_with_correction

from app.models.coverage_projection import CoverageDirty
from app.models.derived import DerivedDay
from app.models.heart_projection import HeartHour, HeartProjectionState
from app.models.step_projection import StepHour
from app.services.archive.package import export
from app.services.archive.package.rebuild_contract import (
    DERIVED_DIGESTS,
    PLUGIN_INPUTS,
    REBUILD_KEYS,
)
from app.services.interpretation.canonical_daily import METHOD, bounds, canonical_day
from app.services.readers import heart_maintenance, step_maintenance

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("plan", [True, False], ids=["plan", "export"])
async def test_package_open_portals_stay_bounded_over_64_days(pg_sessions, monkeypatch, plan):
    set_export_bind_password(pg_sessions, monkeypatch, CONFIGURED_DB)
    await store(
        pg_sessions,
        "steps",
        *(steps(f"day-{day}", 8, start=WHEN + timedelta(days=day)) for day in range(64)),
    )
    await step_maintenance.refresh_step_hours(pg_sessions, budget=30)
    stream = AsyncSession.stream
    counts = []

    async def sample(session, *args, **kwargs):
        counts.append(
            await session.scalar(
                text("SELECT count(*) FROM pg_cursors WHERE starts_with(name, '__asyncpg_portal_')")
            )
        )
        return await stream(session, *args, **kwargs)

    async with pg_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(StepHour)) >= 64
    monkeypatch.setattr(AsyncSession, "stream", sample)
    async with pg_sessions() as session:
        options = export.ExportOptions()
        if plan:
            await export.plan_export(session, options, CHECKS)
        else:
            await export.export_snapshot(session, io.BytesIO(), options, CHECKS)
        assert not session.in_transaction()
    assert len(counts) >= 64
    # A table or replay cursor may remain open during an inner read.
    assert max(counts) <= 3, counts


async def test_snapshot_projection_links_and_cache_contract(pg_sessions, monkeypatch):
    set_export_bind_password(pg_sessions, monkeypatch, CONFIGURED_DB)
    old_id, new_id, provider = await seed_projection_with_correction(pg_sessions)
    day = WHEN.date()
    timezone = "Europe/Brussels"
    start, stop = bounds(day, timezone)
    async with pg_sessions.begin() as session:
        session.add(
            DerivedDay(
                day=day,
                timezone=timezone,
                method=METHOD,
                window_start=start,
                window_stop=stop,
                civil_start=start,
                civil_stop=stop,
                revision=2,
                built_revision=1,
                result={"stale-fixture": True},
            )
        )

    async def checked_snapshot(session, snapshot):
        assert await session.scalar(text("SHOW transaction_read_only")) == "on"
        assert await session.scalar(text("SHOW transaction_isolation")) == "repeatable read"
        return await CHECKS(session, snapshot)

    async with pg_sessions() as session:
        result = await canonical_day(session, day, timezone)
    with await archive_at(
        pg_sessions, export.ExportOptions(derived=False), checked_snapshot
    ) as archive:
        [projection] = jsonl(archive, PLUGIN_INPUTS)
        records = {row["id"]: row for row in table_rows(archive, "plugin_records")}
        assert old_id in records and new_id in records
        assert projection["record_id"] == old_id
        assert projection["content_hash"] == records[old_id]["content_hash"]
        assert projection["provider"] == provider
        [key] = [
            entry for entry in jsonl(archive, REBUILD_KEYS) if entry["table"] == "derived_days"
        ]
        assert key["key"]["timezone"] == timezone
        assert key["source_readiness"] == "stale"
        assert b"stale-fixture" not in archive.read(REBUILD_KEYS)
        expected = next(
            row for row in jsonl(archive, DERIVED_DIGESTS) if row["table"] == "derived_days"
        )
        assert json.loads(archive.read("MANIFEST.json"))["read_context"]["timezone"] == timezone

    async with pg_sessions.begin() as session:
        cache = await session.get(DerivedDay, (day, timezone, METHOD))
        cache.result = result
        cache.built_revision = cache.revision
    with await archive_at(pg_sessions, export.ExportOptions(), CHECKS) as archive:
        assert (
            next(row for row in jsonl(archive, REBUILD_KEYS) if row["table"] == "derived_days")[
                "source_readiness"
            ]
            == "ready"
        )
        assert (
            next(row for row in jsonl(archive, DERIVED_DIGESTS) if row["table"] == "derived_days")
            == expected
        )


async def test_packet_fallback_hashes_equal_rebuilt_packets(pg_sessions, monkeypatch):
    set_export_bind_password(pg_sessions, monkeypatch, CONFIGURED_DB)
    await store(pg_sessions, "steps", steps("fixture-step", 8, start=WHEN))
    await store(pg_sessions, "heart-rate", heart("fixture-pulse", WHEN, beatsPerMinute=67))
    await heart_maintenance.backfill_heart_hours(pg_sessions)
    await step_maintenance.refresh_step_hours(pg_sessions, budget=30)
    assert await heart_maintenance.fill_is_ready(pg_sessions)
    assert await step_maintenance.fill_is_ready(pg_sessions)

    options = export.ExportOptions(derived=False)
    tables = {"google_step_hours", "google_heart_hours"}
    with await archive_at(pg_sessions, options, CHECKS) as ready:
        found = [row for row in jsonl(ready, REBUILD_KEYS) if row["table"] in tables]
        assert {row["table"] for row in found} == tables
        assert {row["source_readiness"] for row in found} == {"ready"}
        expected = [row for row in jsonl(ready, DERIVED_DIGESTS) if row["table"] in tables]
    async with pg_sessions() as warmed:
        old_packet = await warmed.get(HeartHour, WHEN)
        old_state = await warmed.get(HeartProjectionState, 1)
        await warmed.commit()
        async with pg_sessions.begin() as session:
            await session.execute(update(StepHour).values(digest="0" * 64))
            await session.execute(update(HeartHour).values(digest="0" * 64))
        assert old_state.ready and old_packet.digest != "0" * 64
        sink = io.BytesIO()
        await export.export_snapshot(warmed, sink, options, CHECKS)
    with ZipFile(sink) as reused, await archive_at(pg_sessions, options, CHECKS) as stale:
        assert reused.read(REBUILD_KEYS) == stale.read(REBUILD_KEYS)
        assert reused.read(DERIVED_DIGESTS) == stale.read(DERIVED_DIGESTS)
        found = [row for row in jsonl(stale, REBUILD_KEYS) if row["table"] in tables]
        assert {row["source_readiness"] for row in found} == {"stale"}
        assert [row for row in jsonl(stale, DERIVED_DIGESTS) if row["table"] in tables] == expected


async def _coverage_hour_export(sessions):
    with await archive_at(sessions, export.ExportOptions(derived=False), CHECKS) as archive:
        [key] = [row for row in jsonl(archive, REBUILD_KEYS) if row["table"] == "coverage_hours"]
        [proof] = [
            row for row in jsonl(archive, DERIVED_DIGESTS) if row["table"] == "coverage_hours"
        ]
        return key, proof


def _distance(name: str, millimeters: int, source: dict):
    # A projected interval type: steps (like heart rate) has no coverage cells on PostgreSQL
    # (UNPROJECTED_TYPES in app/models/coverage_projection.py), so its fill never starts.
    return point(
        "distance",
        name,
        {
            "interval": {
                "startTime": WHEN.isoformat(),
                "endTime": (WHEN + timedelta(minutes=30)).isoformat(),
            },
            "millimeters": millimeters,
        },
        source,
    )


async def _build_coverage(sessions) -> None:
    from app.services.readers import coverage_maintenance

    for _ in range(20):
        await coverage_maintenance.refresh_coverage_hours(sessions, budget=30)
        async with sessions() as session:
            dirty = await session.scalar(select(func.count()).select_from(CoverageDirty))
        if not dirty and await coverage_maintenance.fill_is_ready(sessions, "distance"):
            return
    raise AssertionError("the coverage cells never became ready")


async def test_stale_coverage_hash_includes_new_source_after_correction(pg_sessions, monkeypatch):
    set_export_bind_password(pg_sessions, monkeypatch, CONFIGURED_DB)
    original = {"platform": "FITBIT", "device": {"displayName": "Synthetic band"}}
    moved = {"platform": "FITBIT", "device": {"displayName": "Synthetic replacement"}}
    await store(pg_sessions, "distance", _distance("fixture-shift", 1100, original))
    await _build_coverage(pg_sessions)
    _, before = await _coverage_hour_export(pg_sessions)

    await store(pg_sessions, "distance", _distance("fixture-shift", 1100, moved))
    stale, after_move = await _coverage_hour_export(pg_sessions)
    assert stale["source_readiness"] == "stale"
    assert stale["physical"]["source_count"] == 1
    assert after_move != before

    await store(pg_sessions, "distance", _distance("fixture-second", 1300, moved))
    _, after_add = await _coverage_hour_export(pg_sessions)
    assert after_add != after_move

    await _build_coverage(pg_sessions)
    ready, rebuilt = await _coverage_hour_export(pg_sessions)
    assert ready["source_readiness"] == "ready"
    assert ready["physical"]["source_count"] == 2  # includes the zeroed source
    assert rebuilt == after_add
