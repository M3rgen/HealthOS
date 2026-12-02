"""Recorded code verification, private module ownership, lifecycle cleanup and safe retirement."""

import asyncio
import fcntl
import hashlib
import os
import shutil
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from support.plugin_lifecycle_worker import WorkerSignal, start_worker, worker_loader, worker_route
from test_plugin_archives import MANIFEST

from app.core.plugin_code import tree_inventory
from app.core.plugin_manifest import read_manifest
from app.core.plugin_types import DEFAULT_BUDGETS
from app.plugin_context import HostLoader
from app.plugin_dispatch_adapters import worker_dispatch
from app.services.operations.plugin_loader import PluginLoadError, RecordedPlugin
from app.services.operations.plugin_process import PluginProcess
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder
from app.services.operations.plugin_worker_loader import ApprovedRelease
from app.services.synchronization.plugin_runtime import PluginRuntimeError
from scripts.plugin_migration_protocol import HelperError
from scripts.plugin_migration_worker import publish, retire_published_tree, unseal_directories

NORMAL = """
from .helpers import VERSION
started = False
async def status(call):
    from daily_plugin.late import VALUE
    return [VERSION, VALUE, started]
class Hooks:
    async def start(self):
        global started
        started = True
    async def stop(self):
        global started
        started = False
def setup(ctx):
    ctx.routes.add("GET", "/status", status)
    return Hooks()
"""


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class Releases:
    def __init__(self, tmp_path):
        self.parent = tmp_path
        self.root = tmp_path / "code"
        self.root.mkdir(mode=0o755)
        self.loader = worker_loader(self.root, os.geteuid(), "0.3.1")
        self.trees = []

    def publish(self, body=NORMAL, *, version="0.1.0", top="daily_plugin", nested=False):
        entry = top + (".entry" if nested else "")
        raw = MANIFEST.replace(b"0.1.0", version.encode()).replace(
            b"daily_plugin:setup", (entry + ":setup").encode()
        )
        archive = digest(body.encode() + raw)
        source = self.parent / ("source-" + archive)
        package = source / top
        package.mkdir(parents=True)
        (source / "healthos-plugin.toml").write_bytes(raw)
        for name in ("LICENSE", "README.md", "PROVENANCE.md"):
            (source / name).write_text("Synthetic fixture")
        (package / "__init__.py").write_text("" if nested else body)
        if nested:
            (package / "entry.py").write_text(body)
        (package / "helpers.py").write_text("VERSION = " + repr(version))
        (package / "late.py").write_text("VALUE = " + repr(version))
        expected = tree_inventory(source, seal=True)
        publish(self.root, source, archive, expected)
        if source.exists():
            unseal_directories(source)
            shutil.rmtree(source)
        self.trees.append(self.root / archive)
        return RecordedPlugin(
            "example.daily", version, archive, digest(raw), read_manifest(raw), len(self.trees)
        )

    def start(self, record):
        return start_worker(self.loader, record, self.builder(record), PluginRegistry())

    @staticmethod
    def builder(record):
        return RegistrationBuilder(record.manifest, settings={}, resources=Mock(), work=Mock())


@pytest.fixture
def releases(tmp_path):
    value = Releases(tmp_path)
    try:
        yield value
    finally:
        for root in value.trees:
            unseal_directories(root)


def private_modules():
    return {name for name in sys.modules if name.startswith("_healthos_plugin_")}


async def test_exact_generations_coexist_and_late_imports_follow_their_owner(releases):
    first = releases.publish()
    second = releases.publish(version="0.1.1", nested=True)
    baseline, search = private_modules(), tuple(sys.path)
    old = await releases.start(first)
    try:
        new = await releases.start(second)
        assert old.process.pid != new.process.pid != os.getpid()
        try:
            assert await worker_route(old) == ["0.1.0", "0.1.0", True]
            assert await worker_route(new) == ["0.1.1", "0.1.1", True]
            assert tuple(sys.path) == search and "daily_plugin" not in sys.modules
            with pytest.raises(HelperError, match="^candidate_in_use$"):
                retire_published_tree(releases.root, first.archive_sha256, first.manifest_sha256)
            await old.close()
            assert await worker_route(new) == ["0.1.1", "0.1.1", True]
            retire_published_tree(releases.root, first.archive_sha256, first.manifest_sha256)
            retire_published_tree(releases.root, first.archive_sha256, first.manifest_sha256)
            assert not (releases.root / first.archive_sha256).exists()
            assert (releases.root / second.archive_sha256).is_dir()
        finally:
            await new.close()
    finally:
        await old.close()
    assert private_modules() == baseline


@pytest.mark.parametrize(
    "changed",
    [
        "version",
        "digest",
        "manifest",
        "receipt",
        "bytes",
        "compatibility",
        "builder",
        "recorded_types",
        "helper_uid",
    ],
)
async def test_candidate_is_checked_before_any_import(releases, changed, monkeypatch):
    imported = releases.parent / "child-import"
    code = f"with open({str(imported)!r}, 'wb') as marker: marker.write(b'import')\n" + NORMAL
    record = releases.publish(code)
    spawn = Mock(wraps=PluginProcess.start)
    monkeypatch.setattr(PluginProcess, "start", spawn)
    builder, loader = releases.builder(record), releases.loader
    root = releases.root / record.archive_sha256
    if changed == "version":
        record = replace(record, version="0.1.1")
    elif changed == "digest":
        record = replace(record, archive_sha256="3" * 64)
    elif changed == "manifest":
        record = replace(record, manifest_sha256="2" * 64)
    elif changed == "receipt":
        (releases.root / (record.archive_sha256 + ".tree-sha256")).unlink()
    elif changed == "bytes":
        script = root / "daily_plugin/helpers.py"
        script.chmod(0o644)
        script.write_text("VERSION = 'changed fixture'")
        script.chmod(0o444)
    elif changed == "compatibility":
        loader = worker_loader(releases.root, os.geteuid(), "0.4.0")
    elif changed == "recorded_types":
        record = replace(record, manifest=record.manifest | {"manifest_version": True})
        builder = releases.builder(record)
    elif changed == "builder":
        builder = releases.builder(
            replace(record, manifest=record.manifest | {"authors": ["another"]})
        )
    else:
        loader = worker_loader(releases.root, os.geteuid() + 1, "0.3.1")
    before = private_modules()
    with pytest.raises(PluginLoadError, match="^candidate_invalidated$"):
        await start_worker(loader, record, builder, PluginRegistry())
    spawn.assert_not_called()
    assert not imported.exists()
    assert private_modules() == before


async def test_child_rejects_changed_tree_after_host_verification(releases, monkeypatch):
    imported = releases.parent / "child-import"
    code = f"with open({str(imported)!r}, 'wb') as marker: marker.write(b'import')\n" + NORMAL
    record = releases.publish(code)
    helper = releases.root / record.archive_sha256 / "daily_plugin" / "helpers.py"
    start = PluginProcess.start
    workers = []

    async def change_before_exec(*args, **kwargs):
        helper.chmod(0o644)
        helper.write_text("VERSION = 'changed after host verification'")
        helper.chmod(0o444)
        worker = await start(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(PluginProcess, "start", change_before_exec)
    with pytest.raises(PluginLoadError, match="^candidate_invalidated$"):
        await releases.start(record)
    (worker,) = workers
    assert worker.returncode is not None and not imported.exists()


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("raise RuntimeError('private fixture')", "setup_failed"),
        ("async def setup(ctx): pass", "setup_failed"),
        ("def setup(ctx): raise ValueError('private fixture')", "setup_failed"),
        (NORMAL.replace("started = True", "raise ValueError('private fixture')"), "startup_failed"),
    ],
)
async def test_failed_candidate_unloads_its_private_modules_and_leases(releases, body, error):
    record = releases.publish(body)
    baseline = private_modules()
    with pytest.raises(PluginLoadError, match="^" + error + "$"):
        await releases.start(record)
    assert private_modules() == baseline
    retire_published_tree(releases.root, record.archive_sha256, record.manifest_sha256)


async def test_stop_failure_is_contained_and_an_ordinary_reload_starts_clean(releases):
    record = releases.publish(
        NORMAL.replace("        started = False", "        raise RuntimeError('private fixture')")
    )
    baseline = private_modules()
    plugin = await releases.start(record)
    assert await plugin.close() == "stop_failed"
    assert await plugin.close() == "stop_failed"
    assert plugin.process.returncode is not None
    assert private_modules() == baseline
    second = await releases.start(record)
    await second.abort()
    assert private_modules() == baseline


async def test_cooperative_start_deadline_discards_candidate(releases):
    source = "import asyncio\n" + NORMAL.replace(
        "        started = True", "        await asyncio.Event().wait()"
    )
    record = releases.publish(source)
    loader = worker_loader(
        releases.root, os.geteuid(), "0.3.1", budgets=replace(DEFAULT_BUDGETS, startup_seconds=1)
    )
    baseline = private_modules()
    with pytest.raises(WorkerUnavailable, match="^worker_timeout$"):
        await asyncio.wait_for(
            start_worker(loader, record, releases.builder(record), PluginRegistry()), 5
        )
    assert private_modules() == baseline


async def test_host_distribution_name_cannot_be_replaced(releases):
    record = releases.publish(top="sqlalchemy")
    original = sys.modules["sqlalchemy"]
    with pytest.raises(PluginLoadError, match="^candidate_invalidated$"):
        await releases.start(record)
    assert sys.modules["sqlalchemy"] is original


async def test_legacy_tree_recovers_receipt_only_after_a_verified_helper_replay(releases):
    record = releases.publish()
    root = releases.root / record.archive_sha256
    inode = root.stat().st_ino
    receipt = releases.root / (record.archive_sha256 + ".tree-sha256")
    receipt.unlink()
    with pytest.raises(PluginLoadError, match="^candidate_invalidated$"):
        await releases.start(record)
    # The helper's publication path independently compares the approved fresh tree on retry.
    retried = releases.publish()
    assert root.stat().st_ino == inode and receipt.is_file()
    plugin = await releases.start(retried)
    await plugin.close()


async def test_cancelled_start_drains_failed_candidate_and_releases_durable_code(releases):
    with (
        WorkerSignal(releases.parent / "entered") as entered,
        WorkerSignal(releases.parent / "stopped") as stopped,
    ):
        code = f"""
import asyncio
def setup(ctx):
    async def status(call):
        return True
    ctx.routes.add("GET", "/status", status)
    class Hooks:
        async def start(self):
            with open({str(entered.path)!r}, "wb") as stream:
                stream.write(b"entered")
            await asyncio.Event().wait()
        async def stop(self):
            with open({str(stopped.path)!r}, "wb") as stream:
                stream.write(b"stopped")
    return Hooks()
"""
        record = releases.publish(code)
        baseline = private_modules()
        task = asyncio.create_task(releases.start(record))
        try:
            assert await entered.read() == b"entered"
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert await stopped.read() == b"stopped"
        assert private_modules() == baseline
    retire_published_tree(releases.root, record.archive_sha256, record.manifest_sha256)


async def test_late_start_reaps_real_worker_and_releases_its_resources(releases, monkeypatch):
    lock = releases.parent / "worker-resource"
    record = releases.publish(f"""
import fcntl
def setup(ctx):
    async def status(call):
        return True
    ctx.routes.add("GET", "/status", status)
    class Hooks:
        async def start(self):
            resource = open({str(lock)!r}, "xb")
            fcntl.flock(resource, fcntl.LOCK_EX | fcntl.LOCK_NB)
            async def close():
                resource.close()
            ctx.resources.add(resource, close=close)
        async def stop(self):
            pass
    return Hooks()
""")
    workers = []
    start = PluginProcess.start

    async def track(*args, **kwargs):
        worker = await start(*args, **kwargs)
        workers.append(worker)
        return worker

    @asynccontextmanager
    async def expires(owner):
        yield SimpleNamespace(deadline=asyncio.get_running_loop().time() + 10)
        (worker,) = workers
        assert worker.returncode is None
        with lock.open("rb") as stream, pytest.raises(BlockingIOError):
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise PluginRuntimeError("callback_timeout")

    monkeypatch.setattr(PluginProcess, "start", track)
    runtime = SimpleNamespace(startup=expires, budgets=DEFAULT_BUDGETS)
    loader = HostLoader(
        releases.root, os.geteuid(), "0.3.1", runtime=runtime, dispatch_factory=worker_dispatch
    )
    with pytest.raises(WorkerUnavailable, match="^worker_timeout$"):
        await loader.start(
            record,
            releases.builder(record),
            PluginRegistry(),
            approved=ApprovedRelease.from_record(record),
        )
    (worker,) = workers
    assert worker.returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(worker.pid, 0)
    with pytest.raises(ChildProcessError):
        await asyncio.to_thread(os.waitpid, worker.pid, os.WNOHANG)
    with lock.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    retire_published_tree(releases.root, record.archive_sha256, record.manifest_sha256)


def test_retirement_after_a_clean_rename_finishes_only_the_approved_digest(releases):
    record = releases.publish()
    root = releases.root / record.archive_sha256
    tomb = releases.root / ("." + record.archive_sha256 + ".retiring")
    with pytest.raises(HelperError, match="^quarantine_required$"):
        retire_published_tree(releases.root, record.archive_sha256, "0" * 64)
    assert root.is_dir()
    root.rename(tomb)
    retire_published_tree(releases.root, record.archive_sha256, record.manifest_sha256)
    assert not tomb.exists()
    assert not (releases.root / (record.archive_sha256 + ".tree-sha256")).exists()
