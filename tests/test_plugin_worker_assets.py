"""Verify code and asset leases on both sides of a real process."""

import asyncio
import fcntl
import os
from contextlib import suppress
from dataclasses import replace
from threading import Event

import pytest
from test_plugin_worker_registration import (
    MODULE,
    ROUTE,
    builder,
    deadline,
    project,
    worker_fixture,  # noqa: F401
    worker_stub_sdk,  # noqa: F401
)

from app.core.plugin_types import DEFAULT_BUDGETS
from app.core.plugin_wire import Kind, ReplyCode, WorkerCode
from app.services.operations import plugin_process
from app.services.operations.plugin_loader import PluginLoadError
from app.services.operations.plugin_process import PluginProcess, WorkerIdentity
from app.services.operations.plugin_process_limits import LIMIT_EXIT, PROTOCOL_EXIT
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.operations.plugin_worker_loader import (
    ApprovedRelease,
    LoadCandidate,
    _registered,
)


def receipt_path(worker, record):
    return worker.code / (record.archive_sha256 + ".tree-sha256")


def replace_content(path, data):
    path.chmod(0o644)
    path.write_bytes(data)
    path.chmod(0o444)


def lease_available(path):
    with path.open("rb") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


async def raw_worker(worker, record, **overrides):
    candidate = LoadCandidate(
        worker.code,
        os.geteuid(),
        record,
        ApprovedRelease.from_record(record),
        {},
        DEFAULT_BUDGETS,
        {},
    )
    candidate = replace(candidate, **overrides)
    identity = WorkerIdentity(
        1, worker.version, record.generation, record.archive_sha256, record.manifest_sha256
    )
    process = await PluginProcess.start(identity)
    return process, candidate


async def test_worker_rechecks_tree_after_parent_verifies(tmp_path, worker, monkeypatch):
    marker = tmp_path / "imported"
    source = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n" + ROUTE
    record = worker.stage(project(tmp_path, source))
    filename = worker.code / record.archive_sha256 / MODULE / "__init__.py"
    original = plugin_process._launch

    async def change_before_exec(*args):
        replace_content(filename, b"# changed after host verification")
        return await original(*args)

    monkeypatch.setattr(plugin_process, "_launch", change_before_exec)
    loader = worker.loader()
    with pytest.raises(PluginLoadError, match="^candidate_invalidated$"):
        await loader.start(
            record, builder(record), worker.registry, approved=ApprovedRelease.from_record(record)
        )
    assert not marker.exists()
    assert lease_available(receipt_path(worker, record))


async def test_worker_checks_recorded_digests_against_hello(tmp_path, worker):
    record = worker.stage(project(tmp_path))
    wrong = replace(record, manifest_sha256="7" * 64)
    process, candidate = await raw_worker(worker, record)
    candidate = replace(candidate, record=wrong, approved=ApprovedRelease.from_record(wrong))
    try:
        with pytest.raises(PluginLoadError, match="^candidate_invalidated$"):
            await _registered(process, candidate.encode(), deadline())
    finally:
        await process.close()


async def test_worker_checks_helper_receipt_owner(tmp_path, worker, monkeypatch):
    record = worker.stage(project(tmp_path))
    receipt = receipt_path(worker, record)
    inode = receipt.stat().st_ino
    # Emulate only the receipt's stat result so the ownership branch is testable
    # under an ordinary uid on both supported development platforms.
    bootstrap = plugin_process._BOOTSTRAP.replace(
        "from app.plugin_worker import main",
        f"""
import os
actual_fstat = os.fstat
def fixture_fstat(fd):
    value = actual_fstat(fd)
    if value.st_ino != {inode}:
        return value
    fields = list(value)
    fields[4] = value.st_uid + 1
    return os.stat_result(fields)
os.fstat = fixture_fstat
from app.plugin_worker import main""",
    )
    monkeypatch.setattr(plugin_process, "_BOOTSTRAP", bootstrap)
    process, candidate = await raw_worker(worker, record)
    try:
        with pytest.raises(PluginLoadError, match="^candidate_invalidated$"):
            await _registered(process, candidate.encode(), deadline())
    finally:
        await process.close()
    assert lease_available(receipt)


async def test_worker_module_cannot_replace_top_level_distribution(tmp_path, worker):
    root = project(tmp_path)
    manifest = root / "healthos-plugin.toml"
    manifest.write_text(manifest.read_text().replace(f"{MODULE}:setup", "packaging:setup"))
    (root / MODULE).rename(root / "packaging")
    record = worker.stage(root)
    process, candidate = await raw_worker(worker, record)
    try:
        with pytest.raises(PluginLoadError, match="^candidate_invalidated$"):
            await _registered(process, candidate.encode(), deadline())
    finally:
        await process.close()


@pytest.mark.usefixtures("worker_stub_sdk")
async def test_changed_asset_and_late_private_source_are_rejected(tmp_path, worker):
    source = f"""
async def status(call):
    from {MODULE}.late import MESSAGE
    return {{"message": MESSAGE}}
def setup(ctx):
    ctx.routes.add("GET", "/status", status)
"""
    root = project(tmp_path, source)
    (root / MODULE / "late.py").write_text('MESSAGE = "fixture-late-import"')
    await worker.load(root)
    loaded = worker.loaded
    [route] = loaded.registrations.descriptors
    code = worker.code / loaded.record.archive_sha256
    name = "frontend/main.js"
    assert await loaded.read_asset(name) == (code / name).read_bytes()
    assert loaded.strings["en"]["title"] == "Plugin status"
    replace_content(code / name, b"// changed asset")
    with pytest.raises(PluginLoadError, match="^asset_unavailable$"):
        await loaded.read_asset(name)
    replace_content(code / MODULE / "late.py", b'MESSAGE = "changed private source"')
    frame = await worker.call("routes", route.registration.local_id)
    assert frame.payload == {"code": "route_failed"}


@pytest.mark.parametrize("raw", [True, False], ids=["wire", "owner"])
async def test_stop_error_closes_resources_and_code_in_worker(tmp_path, worker, raw):
    notes = tmp_path / "resource-notes"
    source = f"""
from pathlib import Path
import sys
def note(value):
    with Path({str(notes)!r}).open("a") as stream:
        stream.write(value + "\\n")
async def status(call):
    return {{}}
class Hooks:
    async def start(self):
        note("start")
    async def stop(self):
        note("stop")
        raise RuntimeError("SYNTHETIC STOP TEXT")
def setup(ctx):
    async def first():
        note("first")
    async def second():
        note("second-present" if __name__ in sys.modules else "second-absent")
    assert ctx.resources.add("marker", close=first) == "marker"
    ctx.resources.add(None, close=second)
    ctx.routes.add("GET", "/status", status)
    return Hooks()
"""
    path = project(tmp_path, source)
    if raw:
        await assert_raw_stop_failure(worker, worker.stage(path), notes)
        return

    await worker.load(path)
    loaded = worker.loaded
    receipt = receipt_path(worker, loaded.record)
    assert not lease_available(receipt)
    closed, observed, repeated = await asyncio.gather(
        loaded.close(), loaded.wait_closed(), loaded.close()
    )
    assert loaded.process.returncode is not None
    assert lease_available(receipt)
    assert notes.read_text().splitlines() == ["start", "stop", "second-present", "first"]
    assert closed == observed == repeated == ReplyCode.STOP_FAILED
    assert await loaded.close() == ReplyCode.STOP_FAILED


async def assert_raw_stop_failure(worker, record, notes):
    receipt = receipt_path(worker, record)
    process, candidate = await raw_worker(worker, record)
    try:
        await _registered(process, candidate.encode(), deadline())
        assert not lease_available(receipt)
        assert not notes.exists()
        started = await process.request(Kind.START, {}, deadline=deadline())
        assert started.kind == Kind.OK
        stopped = await process.request(Kind.STOP, {}, deadline=deadline())
        assert stopped.payload == {"code": "stop_failed"}
        assert lease_available(receipt)
        stopped_again = await process.request(Kind.STOP, {}, deadline=deadline())
        assert stopped_again.kind == Kind.ERR
        assert stopped_again.payload == {"code": "stop_failed"}
        assert notes.read_text().splitlines() == ["start", "stop", "second-present", "first"]
    finally:
        await process.close()


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (0, WorkerCode.CRASHED),
        (17, WorkerCode.CRASHED),
        (LIMIT_EXIT, WorkerCode.LIMIT),
        (PROTOCOL_EXIT, WorkerCode.PROTOCOL),
    ],
)
async def test_exit_before_stop_ack_is_failure_for_all_observers(tmp_path, worker, status, code):
    await worker.load(
        project(
            tmp_path,
            f"""
import os
class Hooks:
    async def start(self):
        pass
    async def stop(self):
        os._exit({status})
def setup(ctx):
    async def status(call):
        return {{}}
    ctx.routes.add("GET", "/status", status)
    return Hooks()
""",
        )
    )
    loaded = worker.loaded
    receipt = receipt_path(worker, loaded.record)
    closed, observed, repeated, process_closed = await asyncio.gather(
        loaded.close(), loaded.wait_closed(), loaded.close(), loaded.process.close()
    )
    assert loaded.process.returncode == status
    assert lease_available(receipt)
    assert closed is observed is repeated is process_closed is code
    assert await loaded.process.wait_closed() is code


async def test_stop_hook_local_cancel_replies_with_stop_failed(tmp_path, worker):
    entered = tmp_path / "stop-entered"
    await worker.load(
        project(
            tmp_path,
            f"""
import asyncio
from pathlib import Path
class Hooks:
    async def start(self):
        pass
    async def stop(self):
        child = asyncio.create_task(asyncio.sleep(0))
        Path({str(entered)!r}).touch()
        child.cancel()
        await child
def setup(ctx):
    async def status(call):
        return {{}}
    ctx.routes.add("GET", "/status", status)
    return Hooks()
""",
        )
    )
    loaded = worker.loaded
    closed, observed, repeated = await asyncio.gather(
        loaded.close(deadline=deadline(3)), loaded.wait_closed(), loaded.close()
    )
    assert entered.exists()
    assert loaded.process.returncode is not None
    assert lease_available(receipt_path(worker, loaded.record))
    assert closed is observed is repeated is ReplyCode.STOP_FAILED


@pytest.mark.usefixtures("worker_stub_sdk")
async def test_crash_reaps_child_and_releases_host_and_worker_code(tmp_path, worker):
    source = """
import os
async def status(call):
    os._exit(22)
def setup(ctx):
    ctx.routes.add("GET", "/status", status)
"""
    await worker.load(project(tmp_path, source))
    loaded = worker.loaded
    receipt = receipt_path(worker, loaded.record)
    assert not lease_available(receipt)
    [route] = loaded.registrations.descriptors
    with pytest.raises(WorkerUnavailable) as caught:
        await worker.call("routes", route.registration.local_id)
    assert caught.value.code == WorkerCode.CRASHED
    await loaded.wait_closed()
    assert loaded.process.returncode == 22
    assert lease_available(receipt)
    with pytest.raises(PluginLoadError, match="^asset_unavailable$"):
        await loaded.read_asset("frontend/main.js")


async def test_start_deadline_releases_caller_before_local_verification_finishes(
    tmp_path, worker, monkeypatch
):
    record = worker.stage(project(tmp_path))
    loader = worker.loader()
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    released = Event()
    lease_closed = asyncio.Event()
    assets = loader._assets

    def block_after_verification(record, stack):
        stack.callback(loop.call_soon_threadsafe, lease_closed.set)
        result = assets(record, stack)
        loop.call_soon_threadsafe(entered.set)
        assert released.wait(10)
        return result

    monkeypatch.setattr(loader, "_assets", block_after_verification)
    boot = asyncio.create_task(
        loader.start(
            record,
            builder(record),
            worker.registry,
            approved=ApprovedRelease.from_record(record),
            deadline=deadline(1),
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(WorkerUnavailable) as caught:
            await asyncio.wait_for(asyncio.shield(boot), 2)
        assert caught.value.code == WorkerCode.TIMEOUT
        assert not lease_closed.is_set()
    finally:
        released.set()
        with suppress(WorkerUnavailable):
            await boot
        await asyncio.wait_for(lease_closed.wait(), 2)
    assert not worker.registry.snapshot()
