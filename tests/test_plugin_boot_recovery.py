"""Process-level proof of durable startup, supervised recovery and safe-mode isolation."""

import asyncio
import multiprocessing
import os
import signal
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.plugin_lifecycle_worker import WorkerSignal, worker_loader

from app.core.plugin_code import tree_inventory
from app.core.plugin_types import ManifestDigest
from app.models.plugins import InstalledPlugin, PluginActivationSlot, PluginVersion
from app.services.operations.plugin_lifecycle import PluginLifecycle
from app.services.operations.plugin_process_limits import _wait_exit_notification
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder
from app.services.operations.plugin_settings import PluginConfiguration
from app.services.operations.plugin_state import (
    ActivationPointers,
    ActivePointer,
    PluginStateStore,
    digest,
)
from scripts.plugin_migration_worker import publish, unseal_directories
from tests import test_plugin_state as state_fixtures
from tests.test_plugin_state import PLUGIN, activate_release, seed_catalog

file_state = state_fixtures.storage

# The plugin announces entry into START over a synthetic FIFO. The host is then
# interrupted independently while its durable attempt still owns the slot.
PLUGIN_SOURCE = """
import asyncio
import os
def setup(ctx):
    async def status(call):
        return {}
    ctx.routes.add("GET", "/status", status)
    class Hooks:
        async def start(self):
            fd = os.open({marker!r}, os.O_WRONLY | os.O_NONBLOCK)
            with os.fdopen(fd, "wb") as stream:
                stream.write(str(os.getpid()).encode())
            await asyncio.Event().wait()
        async def stop(self):
            pass
    return Hooks()
"""


async def unused(*args):
    raise AssertionError("unexpected host operation")


async def run_boot(root: Path, boot, behavior):
    engine = create_async_engine(f"sqlite+aiosqlite:///{root / 'state.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    registry = PluginRegistry()
    lifecycle = PluginLifecycle(
        state=PluginStateStore(sessions, ActivationPointers(root / "pointers")),
        boot_generation=boot,
        safe_mode=behavior == "safe",
        loader=worker_loader(root / "code", os.geteuid(), "0.3.0"),
        registry=registry,
        configuration=PluginConfiguration(sessions, root / "secrets", root / "cache"),
        builder=lambda record, settings: RegistrationBuilder(
            record.manifest, settings=settings, resources=None, work=None
        ),
        migrate=unused,
        drain=unused,
        retire_code=unused,
    )
    try:
        await lifecycle.boot()
        return tuple(registry.snapshot())
    finally:
        await lifecycle.shutdown()
        await engine.dispose()


def child_boot(root, boot, behavior):
    from support.sqlite_database import install

    install()
    signal.signal(signal.SIGUSR1, lambda *_: os._exit(37))
    asyncio.run(run_boot(root, boot, behavior))


@pytest.mark.parametrize("behavior", ["exit", "hang"])
async def test_interrupted_host_boot_quarantines_without_reimport(file_state, tmp_path, behavior):
    sessions, pointers = file_state
    request, release, raw = await seed_catalog(sessions)
    raw = (
        raw.split(b"[settings_schema]")[0]
        .replace(b'["webhooks"]', b'["routes"]')
        .replace(b"secrets = true", b"secrets = false")
    )
    request = replace(
        request, candidate=replace(request.candidate, manifest_digest=ManifestDigest(digest(raw)))
    )
    code, candidate = tmp_path / "code", tmp_path / "candidate"
    code.mkdir(mode=0o755)
    candidate.mkdir()
    (candidate / "healthos-plugin.toml").write_bytes(raw)
    package = candidate / "daily_plugin"
    package.mkdir()
    (package / "__init__.py").write_text(
        PLUGIN_SOURCE.replace("{marker!r}", repr(str(tmp_path / "starts")))
    )
    for name in ("LICENSE", "README.md", "PROVENANCE.md"):
        (candidate / name).write_text("Test fixture")
    state = PluginStateStore(sessions, pointers)
    await activate_release(state, request, release, raw, boot=1)
    sha = release["sha256"]
    publish(code, candidate, sha, tree_inventory(candidate, seal=True))
    process = multiprocessing.get_context("spawn").Process(
        target=child_boot, args=(tmp_path, 3, behavior)
    )
    try:
        with WorkerSignal(tmp_path / "starts") as starts:
            process.start()
            pid = int(await starts.read())
            assert pid != process.pid
            async with sessions() as session:
                slot = await session.get(PluginActivationSlot, 1)
                assert slot is not None and slot.boot_generation == 3
                operation_id = slot.operation_id
                assert (await session.get(InstalledPlugin, PLUGIN)).state == "starting"
            assert process.is_alive()
            # The child is still in START. Arrange the exit observation before killing its host.
            dead = asyncio.create_task(_wait_exit_notification(pid))
            await asyncio.sleep(0)
            os.kill(process.pid, signal.SIGUSR1 if behavior == "exit" else signal.SIGTERM)
            await asyncio.to_thread(process.join, 10)
            await asyncio.wait_for(dead, 10)
            assert process.exitcode == (37 if behavior == "exit" else -signal.SIGTERM)
            assert await run_boot(tmp_path, 4, "safe" if behavior == "hang" else "normal") == ()
            assert (await state.status(operation_id))["error_code"] == "interrupted_start"
            assert pointers.read(PLUGIN) == ActivePointer(1, None)
            assert await run_boot(tmp_path, 5, "normal") == ()
            with pytest.raises(BlockingIOError):
                os.read(starts.fd, 1)
            async with sessions() as session:
                assert await session.scalar(select(PluginVersion)) is not None
                assert await session.get(PluginActivationSlot, 1) is None
                assert not (await session.get(InstalledPlugin, PLUGIN)).enabled
    finally:
        if process.is_alive():
            process.kill()
            process.join(10)
        unseal_directories(code)
