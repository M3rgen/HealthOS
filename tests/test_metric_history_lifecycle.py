"""Exercise durable publications through the production callback and SDK adapters."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from support.metric_runtime import (
    KEY,
    LATE,
    METRIC,
    OWNER,
    REFERENCE,
    WINDOW,
    compute,
    history,
    legacy,
    make_host,
    record_measurement,
    refresh,
    register,
)
from test_plugin_state import storage as storage

from app.core.plugin_metric_contract import MetricHistoryError, encode_history
from app.models.plugin_metric_history import PluginMetricResult
from app.models.state import RawHealthData
from app.services.interpretation.metric_publication import civil_read_window
from app.services.interpretation.plugin_metrics import PluginMetricError
from app.services.operations import metric_history_store
from app.services.synchronization.plugin_runtime import PluginRuntimeError


async def test_late_measurement_and_restart_read_the_immutable_original(sessions, tmp_path):
    host = make_host(sessions, tmp_path)
    register(host, compute)
    await record_measurement(sessions)
    await refresh(host)
    original = (await history(host, window=WINDOW)).items[0]
    assert original.value == REFERENCE and original.result_version == 1
    assert original.provenance == "host_read" and original.owner_key == KEY
    assert original.inputs.count == original.evidence.count == 1
    assert original.selection[0].selection_mode == "full_query"
    assert original.coverage.reads[0].closed_with_value == 1

    await refresh(host)
    assert (await history(host, window=WINDOW)).items == (original,)
    async with sessions() as db:
        raw_before = await db.scalar(select(func.count()).select_from(RawHealthData))
    await record_measurement(sessions, LATE)  # Update the same synthetic provider record.
    await refresh(host)
    await host.shutdown()

    new_host = make_host(sessions, tmp_path / "restart")
    register(new_host, compute)
    latest, prior = (await history(new_host, window=WINDOW)).items
    assert latest.value == LATE and latest.result_version == 2
    assert latest.input_digest != original.input_digest and latest.evidence != original.evidence
    assert prior == original
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(RawHealthData)) == raw_before


async def test_duplicate_at_storage_quota_and_conflicting_output(sessions, tmp_path, monkeypatch):
    monkeypatch.setattr(metric_history_store, "OWNER_ROWS", 1)
    host = make_host(sessions, tmp_path)
    adjust = 0

    async def metric(call, _window):
        data = await call.health.daily("resting_bpm", window=WINDOW)
        return call.metrics.result(
            value=data.rows[0].value + adjust, inputs=(data.ref,), parameters={}
        )

    register(host, metric)
    await record_measurement(sessions)
    await refresh(host)
    [original] = (await history(host)).items
    await refresh(host)
    adjust = 1
    with pytest.raises(MetricHistoryError, match="^result_conflict$"):
        await refresh(host)
    await record_measurement(sessions, LATE)
    with pytest.raises(MetricHistoryError, match="^history_quota$"):
        await refresh(host)
    assert (await history(host)).items == (original,)


async def test_legacy_output_hashes_private_references_and_free_text(sessions, tmp_path, caplog):
    host = make_host(sessions, tmp_path)

    async def metric(_call, _window):
        return legacy(None)

    register(host, metric, declaration="none")
    await refresh(host)
    await refresh(host)
    host.registry.withdraw(OWNER)
    register(host, metric, declaration="read")
    page = await history(host)
    assert [item.result_version for item in page.items] == [2, 1]
    result = page.items[0]
    assert result.provenance == "declared" and result.read_contract is None
    assert result.value is None and result.missing_reason == "plugin_reported_missing"
    assert result.uncertainty == "plugin_reported_uncertainty"
    assert result.evidence.ids[0].startswith("declared.")
    assert b"fixture-sentinel" not in encode_history(page)
    assert "fixture-sentinel" not in caplog.text


async def test_failed_commit_leaves_no_history(sessions, tmp_path, monkeypatch):
    host = make_host(sessions, tmp_path)
    register(host, compute)
    await record_measurement(sessions)
    with monkeypatch.context() as scope:
        commit = AsyncMock(side_effect=RuntimeError("fixture commit failure"))
        scope.setattr(AsyncSession, "commit", commit)
        with pytest.raises(RuntimeError, match="fixture commit failure"):
            await refresh(host)
        commit.assert_awaited_once()
    assert not (await history(host)).items
    await refresh(host)
    assert (await history(host)).items[0].result_version == 1


@pytest.mark.parametrize(
    "withdraw", [False, True], ids=["explicit-cancel", "withdraw-after-acceptance"]
)
async def test_cancellation_and_withdrawal_at_the_commit_boundary(
    sessions, tmp_path, monkeypatch, withdraw
):
    host = make_host(sessions, tmp_path)
    register(host, compute)
    await record_measurement(sessions)
    entered, resume = asyncio.Event(), asyncio.Event()
    commit = AsyncSession.commit

    async def paused_commit(session):
        entered.set()
        await resume.wait()
        await commit(session)

    with monkeypatch.context() as scope:
        scope.setattr(AsyncSession, "commit", paused_commit)
        call = asyncio.create_task(
            host.contexts.metrics.refresh(OWNER, METRIC, civil_read_window(WINDOW))
        )
        await asyncio.wait_for(entered.wait(), 5)
        if withdraw:
            host.registry.withdraw(OWNER)
            drain = asyncio.create_task(host.runtime.drain(OWNER))
            await asyncio.sleep(0)
            assert not drain.done() and not call.done()
            resume.set()
            await asyncio.wait_for(drain, 5)
            await call
        else:
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(PluginMetricResult)) == int(
            withdraw
        )


async def test_withdrawal_before_acceptance_and_deadline_leave_no_history(sessions, tmp_path):
    entered, resume = asyncio.Event(), asyncio.Event()
    host = make_host(sessions, tmp_path)

    async def metric(_call, _window):
        entered.set()
        try:
            await resume.wait()
        except asyncio.CancelledError:
            pass
        return legacy(0)

    register(host, metric)
    call = asyncio.create_task(refresh(host))
    await asyncio.wait_for(entered.wait(), 5)
    host.registry.withdraw(OWNER)
    await host.runtime.drain(OWNER)
    with pytest.raises((asyncio.CancelledError, PluginRuntimeError)):
        await call
    budgets = host.runtime.budgets
    host.runtime.budgets = replace(budgets, callback_seconds=0.02)
    register(host, metric)
    with pytest.raises(PluginRuntimeError, match="callback_timeout"):
        await refresh(host)
    host.runtime.budgets = budgets
    assert not (await history(host)).items


async def test_runtime_write_budget_counts_publications(sessions, tmp_path):
    host = make_host(sessions, tmp_path)

    async def metric(_call, _window):
        return legacy(0)

    host.runtime.budgets = replace(host.runtime.budgets, writes_per_minute=2)
    register(host, metric)
    await refresh(host)
    await refresh(host)
    with pytest.raises(PluginRuntimeError, match="^plugin_write_budget$"):
        await refresh(host)
    assert [item.result_version for item in (await history(host)).items] == [2, 1]


@pytest.mark.parametrize("prepared", [False, True])
async def test_no_numeric_publication_without_evidence(sessions, tmp_path, prepared):
    host = make_host(sessions, tmp_path)

    async def metric(call, _window):
        if not prepared:
            return legacy(0, ())
        page = await call.health.daily("resting_bpm", window=WINDOW)
        assert page.rows[0].value is None
        return call.metrics.result(value=0, inputs=(page.ref,), parameters={})

    register(host, metric)
    with pytest.raises((PluginMetricError, MetricHistoryError), match="^invalid_metric_result$"):
        await refresh(host)
    assert not (await history(host)).items


async def test_real_lifecycle_preserves_history_through_rollback_disable_remove_and_reinstall(
    storage, tmp_path
):
    from support.metric_runtime import METHOD, UNIT
    from support.plugin_lifecycle_worker import with_test_dispatch
    from test_plugin_lifecycle import Harness, consent, installed
    from test_plugin_state import PLUGIN, disable, next_release, seed_catalog

    from app.core.plugin_types import ManifestDigest
    from app.services.interpretation.metric_publication import HistoryQuery, history_page
    from app.services.operations.metric_history_store import HistoryOwner
    from app.services.operations.plugin_state_storage import digest

    sessions, pointers = storage

    def with_metric(bundle):
        request, release, manifest = bundle
        manifest = manifest.replace(
            b'extensions = ["webhooks"]', b'extensions = ["webhooks", "metrics"]'
        )
        candidate = replace(request.candidate, manifest_digest=ManifestDigest(digest(manifest)))
        return replace(request, candidate=candidate), release, manifest

    class MetricHost(Harness):
        def __init__(self):
            super().__init__(sessions, pointers)
            self.host = make_host(sessions, tmp_path / "runtime")
            self.registry = self.host.registry

        def service(self, boot, *, safe=False):
            service = super().service(boot, safe=safe)
            self.host.lifecycle = service
            return service

        def builder(self, record, settings):
            return self.host.contexts.builder(record, settings)

        async def start(self, record, builder, registry, *, approved):
            builder.context.metrics.add(METRIC, compute, unit=UNIT, method_version=METHOD)
            loaded = await super().start(record, builder, registry, approved=approved)
            loaded.registrations = with_test_dispatch(loaded.registrations)
            return loaded

        async def drain(self, plugin):
            assert plugin not in self.registry.snapshot()
            await self.host.runtime.drain(plugin)

    harness = MetricHost()
    initial = with_metric(await seed_catalog(sessions))
    serving = await installed(harness, initial)
    await record_measurement(sessions)
    await refresh(harness.host, PLUGIN)
    [original] = (await history(harness.host, PLUGIN)).items

    update = with_metric(await next_release(sessions, initial[0], "0.1.1", 30, "c"))
    lease = await consent(harness, update, 2)
    harness.fail.add("migrate")
    assert (await serving.stage(lease)).status == "pending_restart"
    assert PLUGIN not in harness.registry.snapshot()
    harness.fail.clear()
    serving = harness.service(3)
    [rollback] = await serving.boot()
    assert rollback.status == "active" and (await history(harness.host, PLUGIN)).items == (
        original,
    )

    action = disable(PLUGIN)
    disabled = (await harness.state.admit(action, boot_generation=3)).lease
    assert (await serving.stage(disabled)).status == "pending_restart"
    safe = harness.service(4, safe=True)
    assert (await safe.boot())[0].status == "disabled"
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        await refresh(harness.host, PLUGIN)

    removal = replace(action, action="remove", key="metric-fixture-remove")
    removed = (await harness.state.admit(removal, boot_generation=4)).lease
    assert (await safe.stage(removed)).status == "pending_restart"
    assert (await harness.service(5, safe=True).boot())[0].status == "removed"
    retained = await history_page(
        harness.host.contexts.history,
        HistoryOwner(PLUGIN, original.owner_key),
        HistoryQuery(METRIC),
    )
    assert retained.items == (original,)

    request, release, manifest = update
    reinstall = replace(request, action="install", key="metric-fixture-reinstall")
    lease = await consent(harness, (reinstall, release, manifest), 6)
    assert (await harness.service(6).stage(lease)).status == "pending_restart"
    reinstalled = harness.service(7)
    try:
        assert (await reinstalled.boot())[0].status == "active"
        assert (await history(harness.host, PLUGIN)).items == (original,)
        await refresh(harness.host, PLUGIN)
        newest, prior = (await history(harness.host, PLUGIN)).items
        assert newest.plugin_version == release["version"] and newest.result_version == 2
        assert prior == original
    finally:
        await reinstalled.shutdown()


async def test_foreign_publisher_cannot_read_history_by_reusing_plugin_id(sessions, tmp_path):
    host = make_host(sessions, tmp_path)
    register(host, compute)
    await record_measurement(sessions)
    await refresh(host)
    original_page = await history(host)

    host.registry.withdraw(OWNER)
    register(host, compute, key="9c" * 32)
    assert not (await history(host, cursor=str(original_page.items[0].id))).items
    assert not (await history(host)).items
    async with host.runtime.admit(OWNER):
        with pytest.raises(TypeError):
            await host.contexts.job(OWNER).metrics.history(METRIC, owner=KEY)
    await refresh(host)

    host.registry.withdraw(OWNER)
    register(host, compute)
    assert (await history(host)).items == original_page.items


async def test_draining_a_job_waits_for_commit_then_cancels_plugin_code(
    sessions, tmp_path, monkeypatch
):
    host = make_host(sessions, tmp_path)
    await record_measurement(sessions)
    commit = AsyncSession.commit
    entered, resume = asyncio.Event(), asyncio.Event()
    continued = False

    async def job(call):
        nonlocal continued
        await call.metrics.refresh(METRIC, window=WINDOW)
        continued = True
        await asyncio.Future()

    def configure(ctx):
        ctx.jobs.add("refresh", job, interval_seconds=120)

    async def paused_commit(session):
        entered.set()
        await resume.wait()
        await commit(session)

    pending = register(host, compute, extensions=("jobs",), configure=configure)
    monkeypatch.setattr(AsyncSession, "commit", paused_commit)
    task = asyncio.create_task(host.jobs.run(OWNER, "refresh", pending))
    await asyncio.wait_for(entered.wait(), 5)
    host.registry.withdraw(OWNER)
    drain = asyncio.create_task(host.runtime.drain(OWNER))
    await asyncio.sleep(0)
    assert not task.done() and not drain.done()
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(drain, 5)
    assert not continued
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(PluginMetricResult)) == 1
