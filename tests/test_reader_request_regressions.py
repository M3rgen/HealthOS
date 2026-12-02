"""Regression coverage for reader admission, response coverage and local policy order."""

import asyncio
import os
import signal

import pytest
from test_dashboard_worker_readers import (
    DASHBOARD,
    DEVICES,
    HEALTHY,
    OWNER,
    SOURCE,
    WINDOW,
    get,
    install_host_context,
    load,
)
from test_dashboard_worker_readers import reads as reads
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core import plugin_sdk as sdk
from app.core.plugin_wire import WorkerCode
from app.services.dashboard_views.plugin_devices import device_views
from app.services.identities import Policy
from app.services.readers import BoundReader, PluginReaders
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker


async def test_dashboard_admits_both_slots_once_with_one_free_credit(reads, worker, tmp_path):
    registry, client, app = reads
    runtime = app.state.plugin_readers.runtime
    install_host_context(app)
    await load(worker, tmp_path / "reader", SOURCE)
    registry.publish(worker.loaded.registrations)
    runtime.capacity = 1
    admissions = []

    async def ready(owner):
        admissions.append(owner)
        return True

    runtime.ready = ready
    result = await get(client, DASHBOARD)
    assert result["days"][0]["steps"] == 314159
    assert result["charts"]["heart_rate"][0] == 42
    assert "unavailable_readers" not in result
    assert admissions == [OWNER]
    assert runtime.in_use == 0 and worker.loaded.process.returncode is None


async def test_dashboard_prefetch_keeps_distinct_owners_parallel(reads, worker, tmp_path):
    registry, client, app = reads
    runtime = app.state.plugin_readers.runtime
    install_host_context(app)
    await load(worker, tmp_path / "reader", SOURCE)
    healthy = PluginWorker(tmp_path / "second-worker")
    try:
        await load(healthy, tmp_path / "second", SOURCE.replace(OWNER, HEALTHY), HEALTHY)
        registry.publish(worker.loaded.registrations)
        registry.publish(healthy.loaded.registrations)
        runtime.capacity = 2
        ready = asyncio.Barrier(2)
        owners = []

        async def arrive(owner):
            owners.append(owner)
            await ready.wait()
            return True

        runtime.ready = arrive
        result = await get(client, DASHBOARD)
        assert sorted(owners) == [HEALTHY, OWNER]
        for metric in ("steps", "heart_rate"):
            source = result["charts"]["sources"][metric]
            assert {source["source"], *(alt["source"] for alt in source["alternatives"])} == {
                HEALTHY,
                OWNER,
            }
        assert "unavailable_readers" not in result
    finally:
        await healthy.close()


async def test_only_response_that_requested_dead_reader_reports_it(reads, worker, tmp_path):
    registry, client, app = reads
    install_host_context(app)
    empty_dashboard = await client.get(DASHBOARD)
    code = SOURCE.replace("daily=daily, heart_rate=heart, ", "")
    await load(worker, tmp_path / "devices", code)
    registry.publish(worker.loaded.registrations)
    healthy = await get(client, DEVICES)
    assert healthy["devices"]
    assert "unavailable_readers" not in healthy

    os.kill(worker.loaded.process.pid, signal.SIGKILL)
    assert await worker.loaded.wait_closed() is WorkerCode.CRASHED
    unchanged = await client.get(DASHBOARD)
    assert unchanged.status_code == empty_dashboard.status_code == 200
    assert unchanged.content == empty_dashboard.content
    affected = await get(client, DEVICES)
    assert affected["devices"] == []
    assert affected["unavailable_readers"] == [{"plugin_id": OWNER, "reason": "unavailable"}]


async def test_dashboard_reports_occupied_host_credit_without_hiding_empty_values(
    reads, worker, tmp_path
):
    registry, client, app = reads
    runtime = app.state.plugin_readers.runtime
    install_host_context(app)
    empty = await get(client, DASHBOARD)
    await load(worker, tmp_path / "reader", SOURCE)
    published = worker.loaded.registrations
    registry.publish(published)
    runtime.capacity = 1

    async with runtime.admit(OWNER, expected=published):
        partial = await get(client, DASHBOARD)
        assert partial.pop("unavailable_readers") == [{"plugin_id": OWNER, "reason": "capacity"}]
        assert partial == empty
        assert runtime.in_use == 1
    healthy = await get(client, DASHBOARD)
    assert healthy["days"][0]["steps"] == 314159
    assert healthy["charts"]["heart_rate"][0] == 42
    assert "unavailable_readers" not in healthy


def local_reader(**policies):
    binding = sdk.LegacySourceBinding(OWNER, "FIXTURE", "fixture:", OWNER)
    return BoundReader(binding, None, sdk.ArchiveReaders("fixture"), **policies)


@pytest.mark.parametrize("invalid_host", [False, True])
async def test_local_device_host_policy_runs_and_validates_first(invalid_host):
    calls = []
    key = sdk.CandidateKey("fixture.core", "FIXTURE", "device")

    def host(items):
        calls.append("host")
        return [sdk.DeviceMerge(key, (), ("FIXTURE",), None)] if invalid_host else []

    def plugin(items):
        calls.append("plugin")
        return []

    registry = PluginReaders([local_reader(merge_devices=plugin)])
    candidates = [sdk.DeviceCandidate(key, "Fixture")]
    if invalid_host:
        with pytest.raises(ValueError, match="^invalid_device_members$"):
            await device_views(registry, WINDOW, candidates, [host])
        assert calls == ["host"]
    else:
        await device_views(registry, WINDOW, candidates, [host])
        assert calls == ["host", "plugin"]


async def test_local_workout_invalid_selection_stops_next_callback():
    calls = []

    def first(items):
        calls.append("first")
        return sdk.SourceSelection((sdk.CandidateKey(OWNER, "FIXTURE", "missing"),))

    def second(items):
        calls.append("second")
        raise RuntimeError("second_failure")

    registry = PluginReaders([local_reader(duplicate_policy=first, source_match=second)])
    with pytest.raises(ValueError, match="^invalid_source_selection$"):
        await registry.workout_selection(WINDOW, [], Policy.from_settings())
    assert calls == ["first"]


async def test_mixed_publication_preserves_local_policy_order(reads, worker, tmp_path):
    registry, _, app = reads
    install_host_context(app)
    await load(worker, tmp_path / "remote", SOURCE.replace(OWNER, HEALTHY), HEALTHY)
    registry.publish(worker.loaded.registrations)
    host = app.state.plugin_readers
    calls = []

    def host_devices(items):
        calls.append("host")
        return []

    def plugin_devices(items):
        calls.append("plugin")
        return []

    def invalid(items):
        calls.append("first")
        return sdk.SourceSelection((sdk.CandidateKey(OWNER, "FIXTURE", "missing"),))

    def second(items):
        pytest.fail("the next local policy ran before validating the first")

    local = local_reader(
        merge_devices=plugin_devices, duplicate_policy=invalid, source_match=second
    )
    readers = PluginReaders((*host.snapshot().plugins.readers, local))
    await device_views(readers, WINDOW, [], [host_devices])
    assert calls == ["host", "plugin"]

    readers = PluginReaders((*host.snapshot().plugins.readers, local))
    with pytest.raises(ValueError, match="^invalid_source_selection$"):
        await readers.workout_selection(WINDOW, [], Policy.from_settings())
    assert calls == ["host", "plugin", "first"]
