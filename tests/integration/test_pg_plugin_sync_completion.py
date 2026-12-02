"""Real producer outcomes commit with subscriber receipts, including interrupted runs."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from garmin_records import activity
from retrieval_records import point
from sqlalchemy import func, select
from support.garmin_files import LIST, NOW, PREFIX, pull_service

from app.core.config import Settings
from app.google_health.client import Page
from app.google_health.data_types import REGISTRY
from app.google_health.pagination import PageBudget
from app.models.garmin import GarminPullState
from app.models.plugins import PluginEventDelivery, PluginEventOutbox
from app.models.state import BackfillJob, JobStatus, SyncState
from app.services.providers.ingestion import GoogleSource
from app.services.synchronization import plugin_events
from app.services.synchronization.plugin_capacity import IntakeLimits
from app.sync.backfill import BackfillService
from app.sync.incremental import IncrementalSync
from app.sync.ownership import garmin_ownership
from tests.integration.test_pg_plugin_events import PLUGIN, service

pytestmark = pytest.mark.integration


async def count(sessions, model=PluginEventOutbox):
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(model))


@pytest.mark.parametrize("lane", ["incremental", "backfill"])
async def test_google_rollback_after_outbox_insert_and_resume(pg_sessions, lane):
    seen = []

    async def handler(ctx, event):
        seen.append(event)

    events = await service(pg_sessions, handler)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=1)
    job_id = uuid4()
    model, key = (SyncState, "steps") if lane == "incremental" else (BackfillJob, job_id)

    class Client:
        async def list_data_points(self, spec, start, end, page_token=None):
            assert await count(pg_sessions) == 0
            return Page([], None if page_token is not None else "second")

    async def interrupted(session, event):
        assert (await session.get(model, key)).status == JobStatus.completed
        assert await events.record(session, event) == "accepted"
        # The owner sees the successful outcome. A separate connection sees neither write.
        async with pg_sessions() as other:
            assert (await other.get(model, key)).status == JobStatus.running
            assert await other.get(PluginEventOutbox, event.id) is None
        raise asyncio.CancelledError()

    args = (
        Settings(_env_file=None),
        pg_sessions,
        GoogleSource(Client()),
        {"steps": REGISTRY["steps"]},
    )
    if lane == "incremental":
        runner = IncrementalSync(*args, record_completion=interrupted)

        async def run():
            await runner.run("steps", start, end)
    else:
        async with pg_sessions.begin() as session:
            session.add(
                BackfillJob(id=job_id, data_type="steps", window_start=start, window_end=end)
            )
        runner = BackfillService(*args, record_completion=interrupted)

        async def run():
            return await runner._run_next_window("steps", PageBudget())

    with pytest.raises(asyncio.CancelledError):
        await run()
    assert await count(pg_sessions) == await count(pg_sessions, PluginEventDelivery) == 0
    runner.record_completion = events.record
    await run()
    assert await count(pg_sessions) == await count(pg_sessions, PluginEventDelivery) == 1
    async with pg_sessions() as session:
        assert (await session.get(model, key)).status == JobStatus.completed
    assert await events.dispatch_one(PLUGIN) == "delivered"
    assert len(seen) == 1 and seen[0].source == "google"
    assert (seen[0].window.start, seen[0].window.stop) == (start, end)
    if lane == "backfill":
        assert seen[0].id == str(job_id) and seen[0].counts == {"records": 0}
        assert await run() is None


@pytest.mark.parametrize("lane", ["incremental", "backfill"])
async def test_garmin_file_failure_only_withholds_activities_and_retry_completes(
    pg_sessions, tmp_path, lane
):
    seen = []

    async def handler(ctx, event):
        seen.append(event)

    events = await service(pg_sessions, handler)
    pull, server, _ = pull_service(pg_sessions, tmp_path)
    pull.owned_by(garmin_ownership(pg_sessions))
    pull.record_completion = events.record
    server.bodies[LIST] = [activity(1, NOW.date())]
    server.statuses[PREFIX + "1"] = [403]

    async def run(kinds):
        if lane == "incremental":
            return await pull.run(kinds)
        return await pull.backfill(NOW.date(), NOW.date(), kinds=kinds)

    try:
        await run(["activities", "steps"])
        assert await count(pg_sessions) == 1
        assert await events.dispatch_one(PLUGIN) == "delivered"
        assert "files" not in seen[0].counts
        if lane == "backfill":
            async with pg_sessions() as session:
                assert (
                    await session.get(GarminPullState, "activities")
                ).backfill_next == NOW.date()
                assert (await session.get(GarminPullState, "steps")).backfill_next is None
        await run(["activities"])
        assert await count(pg_sessions) == 2
        assert await events.dispatch_one(PLUGIN) == "delivered"
        assert seen[1].source == "garmin" and seen[1].counts["files"] == 1
        if lane == "backfill":
            await run(["activities", "steps"])
            assert await count(pg_sessions) == 2
    finally:
        await pull.aclose()


async def test_garmin_backfill_cancelled_before_commit_keeps_final_chunk(pg_sessions, tmp_path):
    async def handler(ctx, event):
        pass

    events = await service(pg_sessions, handler)
    pull, _, _ = pull_service(pg_sessions, tmp_path)
    pull.owned_by(garmin_ownership(pg_sessions))
    end = NOW.date()
    start = end - timedelta(days=1)

    async def interrupted(session, event):
        assert (await session.get(GarminPullState, "sleep")).backfill_next is None
        assert await events.record(session, event) == "accepted"
        raise asyncio.CancelledError()

    pull.record_completion = interrupted
    try:
        with pytest.raises(asyncio.CancelledError):
            await pull.backfill(start, end, kinds=["sleep"])
        assert await count(pg_sessions) == 0
        async with pg_sessions() as session:
            assert (await session.get(GarminPullState, "sleep")).backfill_next == end
        pull.record_completion = events.record
        report = await pull.backfill(start, end, kinds=["sleep"])
        assert report["kinds"]["sleep"]["requests"] == 1
        assert report["kinds"]["sleep"]["complete"]
        assert await count(pg_sessions) == 1
    finally:
        await pull.aclose()


async def test_garmin_normalization_and_fetch_failures_do_not_emit(
    pg_sessions, tmp_path, monkeypatch
):
    async def handler(ctx, event):
        pass

    events = await service(pg_sessions, handler)
    pull, server, _ = pull_service(pg_sessions, tmp_path)
    pull.owned_by(garmin_ownership(pg_sessions))
    pull.record_completion = events.record
    day = NOW.date()

    async def failed_normalization(*args, **kwargs):
        raise RuntimeError("synthetic normalization interruption")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(pull.source, "normalize", failed_normalization)
            with pytest.raises(RuntimeError, match="normalization interruption"):
                await pull.backfill(day, day, kinds=["steps", "activities"])
        assert await count(pg_sessions) == 0
        server.statuses[LIST] = [403]
        partial = await pull.backfill(day, day, kinds=["steps", "activities"])
        assert partial["failed"] and partial["kinds"]["steps"]["complete"]
        assert partial["kinds"]["activities"]["error"]
        assert await count(pg_sessions) == 1
        complete = await pull.backfill(day, day, kinds=["steps", "activities"])
        assert not complete["failed"] and complete["kinds"]["steps"]["requests"] == 0
        assert await count(pg_sessions) == 2
    finally:
        await pull.aclose()


async def test_saturated_intake_reports_only_a_code_and_commits_core_success(
    pg_sessions, caplog, monkeypatch
):
    # The migration fixture runs Alembic fileConfig, replacing pytest capture handlers.
    monkeypatch.setattr(plugin_events.logger, "disabled", False)
    monkeypatch.setattr(plugin_events.logger, "handlers", [caplog.handler])
    monkeypatch.setattr(plugin_events.logger, "propagate", False)

    async def unused(ctx, event):
        pytest.fail("The event was never admitted")

    events = await service(pg_sessions, unused, limits=IntakeLimits(rows=1))

    class Client:
        async def list_data_points(self, spec, start, end, page_token=None):
            return Page([], None)

    runner = IncrementalSync(
        Settings(_env_file=None),
        pg_sessions,
        GoogleSource(Client()),
        {"steps": REGISTRY["steps"]},
        record_completion=events.record,
    )
    await runner.run("steps")
    async with pg_sessions() as session:
        assert (await session.get(SyncState, "steps")).status == JobStatus.completed
    assert await count(pg_sessions) == 0
    reports = [
        r for r in caplog.records if getattr(r, "event", None) == "PLUGIN_SYNC_EVENT_DECLINED"
    ]
    assert [r.error_code for r in reports] == ["capacity"]
    assert reports[0].args == () and reports[0].exc_info is None


async def test_resumed_foreign_window_is_excluded_from_requested_event(pg_sessions):
    seen = []

    async def handler(ctx, event):
        seen.append(event)

    events = await service(pg_sessions, handler)
    previous = datetime(2026, 9, 1, tzinfo=UTC)
    requested = datetime(2026, 11, 1, tzinfo=UTC)
    day = timedelta(days=1)
    async with pg_sessions.begin() as session:
        session.add(
            SyncState(
                data_type="steps",
                status=JobStatus.pending,
                last_requested_from=previous,
                last_requested_to=previous + day,
                last_page_token="resume",
            )
        )

    class Client:
        async def list_data_points(self, spec, start, end, page_token=None):
            return Page([point(kind="steps")] if page_token == "resume" else [], None)

    runner = IncrementalSync(
        Settings(_env_file=None),
        pg_sessions,
        GoogleSource(Client()),
        {"steps": REGISTRY["steps"]},
        record_completion=events.record,
    )
    assert (await runner.run("steps", requested, requested + day)).inserted == 1
    assert await events.dispatch_one(PLUGIN) == "delivered" and len(seen) == 1
    assert (seen[0].window.start, seen[0].window.stop) == (requested, requested + day)
    assert seen[0].counts["inserted"] == 0
