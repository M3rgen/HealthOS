"""Exercise unified reads through nested callbacks in the production host."""

import asyncio
from dataclasses import replace

import pytest
import time_machine
from sqlalchemy.exc import DBAPIError
from support.metric_runtime import (
    METRIC,
    OWNER,
    REFERENCE,
    WINDOW,
    compute,
    history,
    legacy,
    make_host,
    record,
    record_measurement,
    refresh,
    register,
)
from support.plugin_lifecycle_worker import with_test_dispatch

from app.core.plugin_evidence_codec import encode_json
from app.core.plugin_health_contract import MAX_READS, HealthReadError
from app.services.dashboard_views import host_health_read
from app.services.synchronization.plugin_runtime import PluginRuntimeError


@pytest.mark.parametrize("end", ["cancel", "timeout"])
@pytest.mark.parametrize("surface", ["job", "route"])
async def test_refresh_in_ended_callback_cannot_publish(sessions, tmp_path, end, surface):
    host = make_host(sessions, tmp_path)
    entered = asyncio.Event()

    async def metric(_call, _window):
        return legacy(17)

    async def outer():
        try:
            entered.set()
            await asyncio.Future()
        finally:
            await getattr(host.contexts, surface)(OWNER).metrics.refresh(METRIC, window=WINDOW)

    register(host, metric)
    worker = asyncio.create_task(
        host.runtime.call(OWNER, outer, timeout_seconds=0.05 if end == "timeout" else 5)
    )
    await asyncio.wait_for(entered.wait(), 5)
    if end == "cancel":
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, 5)
    else:
        with pytest.raises(PluginRuntimeError, match="^callback_timeout$"):
            await asyncio.wait_for(worker, 5)
    assert len((await history(host)).items) == 0


@pytest.mark.parametrize("surface", ["metric", "job", "route"])
async def test_reader_generation_and_policy_are_captured_per_callback(sessions, tmp_path, surface):
    host = make_host(sessions, tmp_path)
    await record_measurement(sessions)
    pending = host.contexts.builder(record(["sources"], owner="example.fixture-reader"), {})

    windows = []

    async def daily(_call, window):
        windows.append(window)
        return []

    pending.context.readers.add(
        "day",
        source_code="example.fixture-reader",
        label={"en": "Sample", "tr": "Örnek"},
        daily=daily,
    )
    later = pending.seal()

    async def read_twice(call):
        first = await call.health.daily("resting_bpm", window=WINDOW)
        host.registry.publish(with_test_dispatch(later))
        host.settings.source_precedence_health = "GARMIN,FITBIT"
        second = await call.health.daily("resting_bpm", window=WINDOW)
        assert [page.rows[0].value for page in (first, second)] == [REFERENCE, REFERENCE]
        assert (first.scope, first.policy) == (second.scope, second.policy)
        assert first.cutoff_at < second.cutoff_at

    async def metric(call, _window):
        await read_twice(call)
        return legacy(19)

    register(host, metric)
    if surface == "metric":
        await refresh(host)
        assert (await history(host)).items[0].value == 19
    else:
        async with host.runtime.admit(OWNER):
            await read_twice(getattr(host.contexts, surface)(OWNER))
    assert not windows
    async with host.runtime.admit(OWNER):
        page = await host.contexts.job(OWNER).health.daily("resting_bpm", window=WINDOW)
    assert page.rows[0].value == REFERENCE
    assert [window.metrics for window in windows] == [("resting_bpm",)]


async def test_exact_delivery_budget_excludes_private_receipt_cost(sessions, tmp_path):
    host = make_host(sessions, tmp_path)
    await record_measurement(sessions)
    register(host, compute)
    async with host.runtime.admit(OWNER):
        page = await host.contexts.job(OWNER).health.daily("resting_bpm", window=WINDOW)
    host.contexts.metrics.budgets = replace(
        host.runtime.budgets, metric_input_bytes=len(encode_json(page)), metric_records=1
    )
    await refresh(host)
    [row] = (await history(host)).items
    assert row.value == REFERENCE and row.evidence.count == 1


@pytest.fixture
def sqlite_database_path(tmp_path):
    return tmp_path / "callback-reads.db"


@pytest.mark.parametrize("outcome", ["concurrent", "db_error"])
async def test_read_slots_are_reserved_before_database_work(
    sessions, tmp_path, monkeypatch, outcome
):
    host = make_host(sessions, tmp_path)
    register(host, compute)
    entered = 0
    release = asyncio.Event()
    load = host_health_read.read_host_health

    async def reader(*args, **kwargs):
        nonlocal entered
        entered += 1
        if outcome == "db_error":
            raise DBAPIError("SELECT", {}, ValueError("fixture read failure"))
        await release.wait()
        return await load(*args, **kwargs)

    monkeypatch.setattr(host_health_read, "read_host_health", reader)

    async def read(call):
        return await call.health.daily("resting_bpm", window=WINDOW)

    async with host.runtime.admit(OWNER):
        call = host.contexts.job(OWNER)
        if outcome == "db_error":
            for _ in range(MAX_READS):
                with pytest.raises(HealthReadError, match="^read_context_unavailable$"):
                    await read(call)
            with pytest.raises(HealthReadError, match="^metric_input_budget$"):
                await read(call)
        else:
            tasks = [asyncio.create_task(read(call)) for _ in range(MAX_READS + 1)]
            await asyncio.sleep(0)
            release.set()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            assert str(results[-1]) == "metric_input_budget"
            assert all(not isinstance(result, BaseException) for result in results[:-1])
    assert entered == MAX_READS


@pytest.mark.parametrize("allowed", [False, True])
@time_machine.travel("2004-03-20T00:00:00Z", tick=False)
async def test_nested_metric_refreshes_keep_the_origin_across_every_level(
    sessions, tmp_path, allowed
):
    from support.metric_runtime import METHOD, UNIT

    from app.core.plugin_metric_contract import MetricHistoryError

    host = make_host(sessions, tmp_path)
    await record_measurement(sessions)
    observations = []

    async def examine(call, _window):
        try:
            await call.health.daily("resting_bpm", window=WINDOW)
            await call.metrics.history(METRIC)
        except HealthReadError as exc:
            observations.append(exc.code)
            with pytest.raises(MetricHistoryError, match="^read_context_unavailable$"):
                await call.metrics.history(METRIC)
        else:
            observations.append("allowed")
        return legacy(23)

    async def middle(call, _window):
        await examine(call, _window)
        await call.metrics.refresh("inner", window=WINDOW)
        return legacy(24)

    register(
        host,
        middle,
        configure=lambda ctx: ctx.metrics.add("inner", examine, unit=UNIT, method_version=METHOD),
    )
    async with host.runtime.admit(OWNER):
        if allowed:
            await host.contexts.job(OWNER).metrics.refresh(METRIC, window=WINDOW)
        else:
            await host.contexts.call(OWNER).metrics.refresh(METRIC)
    assert observations == (["allowed"] * 2 if allowed else ["read_context_unavailable"] * 2)
    [saved] = (await history(host)).items
    assert saved.provenance == "declared" and saved.value == 24
