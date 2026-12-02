"""Development runtime loading, withdrawal and shutdown with a controlled local worker."""

import asyncio
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from app import plugin_development_runtime as development
from app.plugin_development_runtime import DevelopmentRuntime, verified_share
from app.services.operations.plugin_loader import PluginLoadError, RecordedPlugin

OWNER = "example.starter"
RECORD = RecordedPlugin(OWNER, "0.1.0", "a" * 64, "b" * 64, {"id": OWNER}, 1)


class Registry:
    def __init__(self, published=()):
        self.published = {owner: object() for owner in published}
        self.events = []

    def snapshot(self):
        return self.published

    def publish(self, registrations):
        self.events.append("publish")
        self.published[OWNER] = registrations

    def withdraw(self, owner):
        self.events.append(("withdraw", owner))
        self.published.pop(owner, None)


class Worker:
    def __init__(self, *, available=True):
        self.record = RECORD
        self.available = available
        self.registrations = object()
        self.events = []
        self.gone = asyncio.Event()

    async def wait_unavailable(self):
        await self.gone.wait()
        self.available = False

    async def wait_closed(self):
        return None

    async def close(self, *, deadline=None):
        self.events.append("close")


class Runtime:
    def __init__(self, drain_error=None):
        self.drain_error = drain_error
        self.drained = []

    async def drain(self, owner):
        self.drained.append(owner)
        if self.drain_error is not None:
            raise self.drain_error


def runtime_for(tmp_path, monkeypatch, *, worker=None, registry=None, drain_error=None):
    settings = SimpleNamespace(
        production=False,
        healthos_plugins_safe_mode=False,
        healthos_plugins_enabled=True,
        healthos_plugin_dev_dir=tmp_path / "project",
        healthos_plugin_state_dir=tmp_path / "state",
    )
    contexts = SimpleNamespace(
        candidates={}, development_owner=None, builder=lambda record, values: ("builder", values)
    )
    monkeypatch.setattr(development, "checkout", lambda path, version, stack: RECORD)
    started = worker or Worker()

    class Loader:
        def __init__(self, *args, **kwargs):
            pass

        async def start(self, record, builder, registry_value, *, approved):
            assert builder == ("builder", {})
            return started

    monkeypatch.setattr(development, "DevelopmentLoader", Loader)
    service = DevelopmentRuntime(
        settings, Runtime(drain_error), registry or Registry(), contexts, "0.3.0"
    )
    return service, started


async def test_boot_without_project_or_twice_does_nothing(tmp_path, monkeypatch):
    service, _ = runtime_for(tmp_path, monkeypatch)
    service.settings.healthos_plugin_dev_dir = None
    await service.boot(safe_mode=False)
    assert service.loaded is None
    service.settings.healthos_plugin_dev_dir = tmp_path / "project"
    await service.boot(safe_mode=False)
    loaded = service.loaded
    await service.boot(safe_mode=False)
    assert service.loaded is loaded
    await service.shutdown(deadline=asyncio.get_running_loop().time() + 5)


async def test_installed_identity_blocks_development_load(tmp_path, monkeypatch):
    service, worker = runtime_for(tmp_path, monkeypatch, registry=Registry([OWNER]))
    with pytest.raises(PluginLoadError, match="^development_load_failed$"):
        await service.boot(safe_mode=False)
    assert service.loaded is None and worker.events == []
    assert service.contexts.development_owner is None


async def test_unavailable_worker_is_closed_and_claim_released(tmp_path, monkeypatch):
    service, worker = runtime_for(tmp_path, monkeypatch, worker=Worker(available=False))
    with pytest.raises(PluginLoadError, match="^development_load_failed$"):
        await service.boot(safe_mode=False)
    assert worker.events == ["close"] and "publish" not in service.registry.events
    assert service.contexts.development_owner is None
    second, _ = runtime_for(tmp_path, monkeypatch)
    await second.boot(safe_mode=False)
    assert second.loaded is not None
    await second.shutdown(deadline=asyncio.get_running_loop().time() + 5)


async def test_failed_worker_is_withdrawn_drained_and_reported(tmp_path, monkeypatch):
    service, worker = runtime_for(tmp_path, monkeypatch)
    changed = []

    async def notify():
        changed.append(True)

    service.registrations_changed = notify
    await service.boot(safe_mode=False)
    assert service.active(OWNER) is worker
    assert service.active("example.other") is None
    worker.gone.set()
    await asyncio.wait_for(service._watch, 5)
    assert service.loaded is None and changed == [True]
    assert ("withdraw", OWNER) in service.registry.events
    assert service.runtime.drained == [OWNER]
    await service.shutdown(deadline=asyncio.get_running_loop().time() + 5)


async def test_shutdown_closes_worker_even_when_drain_fails(tmp_path, monkeypatch):
    service, worker = runtime_for(tmp_path, monkeypatch, drain_error=ValueError("synthetic"))
    await service.boot(safe_mode=False)
    await service.shutdown(deadline=asyncio.get_running_loop().time() + 5)
    assert worker.events == ["close"] and service.loaded is None
    assert service._watch.cancelled()
    assert service.contexts.development_owner is None


async def test_inventory_hides_share_details_that_do_not_verify(tmp_path, monkeypatch):
    service, worker = runtime_for(tmp_path, monkeypatch)
    await service.boot(safe_mode=False)
    monkeypatch.setattr(development, "verified_share", lambda path, version, record: None)
    status = await service.inventory(include_share=True)
    assert status == {
        "id": OWNER,
        "version": "0.1.0",
        "generation": 1,
        "archive_sha256": "a" * 64,
    }
    share = {"repository": "https://github.com/example/starter", "version": "0.1.0", "tag": "v"}
    monkeypatch.setattr(development, "verified_share", lambda path, version, record: share)
    assert (await service.inventory(include_share=True))["share"] == share

    def replaced(path, version, record):
        service.loaded = Worker()
        return share

    monkeypatch.setattr(development, "verified_share", replaced)
    assert await service.inventory(include_share=True) is None
    service.loaded = worker
    await service.shutdown(deadline=asyncio.get_running_loop().time() + 5)


def test_share_requires_manifest_and_code_matching_serving_record(tmp_path, monkeypatch):
    monkeypatch.setattr(development, "verified_share_manifest", lambda path, tag: {"id": "other"})
    assert verified_share(tmp_path, "0.3.0", RECORD) is None
    manifest = {"id": OWNER, "repository": "https://github.com/example/starter"}
    record = RecordedPlugin(OWNER, "0.1.0", "a" * 64, "b" * 64, manifest, 1)
    monkeypatch.setattr(development, "verified_share_manifest", lambda path, tag: manifest)
    monkeypatch.setattr(development, "checkout", lambda path, version, stack: RECORD)
    assert verified_share(tmp_path, "0.3.0", record) is None
    monkeypatch.setattr(development, "checkout", lambda path, version, stack: record)
    assert verified_share(tmp_path, "0.3.0", record) == {
        "repository": manifest["repository"],
        "version": "0.1.0",
        "tag": "v0.1.0",
    }


def test_checkout_resolves_the_development_directory(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        development,
        "checkout_tree",
        lambda path, version, stack: calls.append((path, version)) or (RECORD, None),
    )
    with ExitStack() as stack:
        assert development.checkout(tmp_path, "0.3.0", stack) is RECORD
    assert calls == [(tmp_path.absolute(), "0.3.0")]
