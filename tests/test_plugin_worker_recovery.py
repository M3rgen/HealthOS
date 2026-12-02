"""Regressions for terminal worker decisions and independent operator commands."""

import asyncio
import json
import os
import signal
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from support.plugin_managed_releases import OTHER, install_pair, source
from test_plugin_composition import PLUGIN, UI_TOKEN, application
from test_plugin_worker_managed import client, installed, pid
from test_plugin_worker_managed import sessions as sessions
from test_plugin_worker_managed import spawns as spawns
from test_plugin_worker_managed import storage as storage

from app.cli.plugin_supervisor import locked_ledger, mark_safe_boot
from app.core.plugin_types import PluginStateError
from app.models.plugins import PluginAudit
from scripts.plugin_migration_worker import unseal_directories

COMMAND_SOURCE = """
async def receive(call, chunks, operation):
    data = b"".join([chunk async for chunk in chunks])
    async with call.archive.batch() as batch:
        await batch.append_records([dict(key="synthetic-file", kind="quantity",
            body={"length": len(data)}, start_time="2042-03-07T00:00:00Z")])
    return dict(status="complete", records=1, new=1, rows=0, skipped=0, invalid=0)

async def normalize(call, batch, records):
    receipts = await batch.append_records([dict(key="synthetic-derived", kind="derived", body=13)])
    return sum(not item.duplicate for item in receipts)

def register_commands(ctx):
    ctx.imports.add("file", receive, media_types=["application/octet-stream"],
                    max_upload_bytes=1024, max_uncompressed_bytes=1024)
    ctx.normalizers.add("quantity", normalize)
"""


def tracked(root, *, commands=False):
    module_marker = (
        f'with open({str(root / "imports")!r}, "a") as marker: marker.write("imported\\n")\n'
    )
    base = module_marker + source()
    if not commands:
        return base
    return (
        base.replace("def setup(ctx):", "def setup(ctx):\n    register_commands(ctx)")
        + COMMAND_SOURCE
    )


@pytest.fixture
def release(sessions, tmp_path):
    yield tmp_path
    if (tmp_path / "code").exists():
        unseal_directories(tmp_path / "code")


@pytest.fixture
def command_manifest(monkeypatch):
    from support import plugin_managed_releases as releases

    manifest = releases.manifest

    def with_commands(release, owner):
        raw = manifest(release, owner)
        if owner == PLUGIN:
            return raw.replace(b'["routes","jobs"]', b'["routes","jobs","imports","sources"]')
        return raw

    monkeypatch.setattr(releases, "manifest", with_commands)


@asynccontextmanager
async def child(root, *args):
    env = os.environ | {"PYTHONPATH": os.pathsep.join((".", "tests"))}
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).with_name("support") / "plugin_operator_process.py"),
        str(root),
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.communicate(), 20)


async def command(root, *args):
    async with child(root, "command", *args) as process:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 20)
        return process.returncode, stdout.decode(), stderr.decode()


def fail_writes(monkeypatch, state, name, *, remains_offline):
    writes = []
    original = getattr(state, name)

    async def temporarily_offline(*args):
        writes.append(args)
        if len(writes) <= 4 or remains_offline:
            raise OperationalError(None, None, OSError())
        return await original(*args)

    monkeypatch.setattr(state, name, temporarily_offline)
    return writes


async def crash(app, browser):
    run = app.state.runtime.plugins.lifecycle._loaded[PLUGIN]
    assert (await browser.get(f"/api/plugins/{PLUGIN}/fault/exit")).status_code == 503
    await asyncio.wait_for(asyncio.shield(run.watch), 10)
    assert run.worker.process.returncode is not None


@pytest.mark.parametrize("remains_offline", [False, True])
async def test_terminal_worker_decision_survives_clean_shutdown(
    sessions, monkeypatch, release, spawns, remains_offline
):
    app = application(monkeypatch, sessions, release, ui=UI_TOKEN)
    state = app.state.runtime.plugins.lifecycle.state
    writes = fail_writes(monkeypatch, state, "fail_worker", remains_offline=remains_offline)
    await install_pair(app, release, first=source(), second=source())
    async with app.router.lifespan_context(app), client(app) as browser:
        await crash(app, browser)
        assert len(writes) == 4 and (await installed(sessions)).state == "active"
    row = await installed(sessions)
    assert row.state == ("active" if remains_offline else "failed")

    next_app = application(monkeypatch, sessions, release, ui=UI_TOKEN, generation=4)
    async with next_app.router.lifespan_context(next_app), client(next_app) as browser:
        row = await installed(sessions)
        assert (row.state, row.enabled, row.error_code) == ("failed", False, "worker_crashed")
        assert await pid(browser, OTHER) == spawns[-1].pid
        assert len(spawns) == 3
        async with sessions() as session:
            audits = list(
                await session.scalars(
                    select(PluginAudit).filter_by(
                        plugin_id=PLUGIN, action="worker", result="failed"
                    )
                )
            )
        assert len(audits) == 1


def corrupt_marker(state, operation_id):
    root = state.worker_failure_markers.root
    root.mkdir(mode=0o700, exist_ok=True)
    marker = root / f"{PLUGIN}.{operation_id}"
    marker.touch(mode=0o600)
    marker.write_bytes(b"synthetic invalid marker")
    return marker


async def worker_failure_audits(sessions):
    async with sessions() as session:
        return (
            await session.scalars(
                select(PluginAudit).filter_by(plugin_id=PLUGIN, action="worker", result="failed")
            )
        ).all()


async def test_corrupt_current_marker_records_failure_without_starting_worker(
    sessions, monkeypatch, release, spawns
):
    app = application(monkeypatch, sessions, release, ui=UI_TOKEN)
    await install_pair(app, release, first=source(), second=source())
    operation = (await installed(sessions)).operation_id
    marker = corrupt_marker(app.state.runtime.plugins.lifecycle.state, operation)

    async with app.router.lifespan_context(app), client(app) as browser:
        assert len(spawns) == 1
        assert await pid(browser, OTHER) == spawns[0].pid
        row = await installed(sessions)
        assert (row.state, row.enabled, row.error_code) == ("failed", False, "worker_crashed")
        audits = await worker_failure_audits(sessions)
        assert [(entry.operation_id, entry.error_code) for entry in audits] == [
            (operation, "worker_crashed")
        ]
        assert not marker.exists()

    next_app = application(monkeypatch, sessions, release, ui=UI_TOKEN, generation=4)
    async with next_app.router.lifespan_context(next_app), client(next_app) as browser:
        assert len(spawns) == 2
        assert await pid(browser, OTHER) == spawns[1].pid
        assert (await installed(sessions)).operation_id == operation
        assert len(await worker_failure_audits(sessions)) == 1


async def test_corrupt_old_marker_leaves_newer_operation_eligible_for_boot(
    sessions, monkeypatch, release, spawns
):
    first_app = application(monkeypatch, sessions, release, ui=UI_TOKEN)
    await install_pair(first_app, release, first=source(), second=source())
    old_operation = (await installed(sessions)).operation_id
    async with first_app.router.lifespan_context(first_app):
        before = await installed(sessions)
        assert before.operation_id != old_operation

    next_app = application(monkeypatch, sessions, release, ui=UI_TOKEN, generation=4)
    marker = corrupt_marker(next_app.state.runtime.plugins.lifecycle.state, old_operation)
    async with next_app.router.lifespan_context(next_app), client(next_app) as browser:
        assert len(spawns) == 4
        assert await pid(browser, PLUGIN) == spawns[2].pid
        assert await pid(browser, OTHER) == spawns[3].pid
        after = await installed(sessions)
        assert (after.state, after.enabled, after.error_code) == ("active", True, None)
        assert (after.generation, after.current_version) == (
            before.generation,
            before.current_version,
        )
        assert not marker.exists()
        assert await worker_failure_audits(sessions) == []


async def test_corrupt_current_marker_survives_failed_database_write(
    sessions, monkeypatch, release, spawns
):
    app = application(monkeypatch, sessions, release, ui=UI_TOKEN)
    await install_pair(app, release, first=source(), second=source())
    state = app.state.runtime.plugins.lifecycle.state
    operation = (await installed(sessions)).operation_id
    marker = corrupt_marker(state, operation)
    attempts = []

    def fail_audit_flush(session, _context):
        for entry in session.new:
            if isinstance(entry, PluginAudit) and entry.action == "worker":
                attempts.append(entry.operation_id)
                raise OperationalError(None, None, OSError())

    event.listen(AsyncSession.sync_session_class, "after_flush", fail_audit_flush)
    try:
        async with app.router.lifespan_context(app), client(app) as browser:
            assert attempts == [operation]
            assert len(spawns) == 1
            assert await pid(browser, OTHER) == spawns[0].pid
            with pytest.raises(PluginStateError, match="^worker_failure_pending$"):
                await state.begin_boot(PLUGIN, boot_generation=4)
            row = await installed(sessions)
            assert (row.state, row.enabled, row.operation_id) == ("active", True, operation)
            assert await worker_failure_audits(sessions) == []
        assert marker.exists()
    finally:
        event.remove(AsyncSession.sync_session_class, "after_flush", fail_audit_flush)

    next_app = application(monkeypatch, sessions, release, ui=UI_TOKEN, generation=4)
    async with next_app.router.lifespan_context(next_app):
        assert len(spawns) == 2
        assert (await installed(sessions)).state == "failed"
        assert not marker.exists()
        assert len(await worker_failure_audits(sessions)) == 1


async def test_status_and_ordinary_boot_cannot_take_a_pending_failure(
    sessions, monkeypatch, release, spawns
):
    app = application(monkeypatch, sessions, release, ui=UI_TOKEN, scheduler=True)
    state = app.state.runtime.plugins.lifecycle.state
    fail_writes(monkeypatch, state, "fail_worker", remains_offline=False)
    await install_pair(app, release, first=tracked(release), second=source())
    async with app.router.lifespan_context(app), client(app) as browser:
        before = await installed(sessions)
        await crash(app, browser)
        status, out, err = await command(release, "status", PLUGIN)
        assert status == 0, err
        assert json.loads(out)["installed"]
        assert (release / "imports").read_text().splitlines() == ["imported"]
        assert (await installed(sessions)).operation_id == before.operation_id
        with pytest.raises(PluginStateError, match="^worker_failure_pending$"):
            await state.begin_boot(PLUGIN, boot_generation=4)
        await app.state.runtime.scheduler.get_job("plugin-core:maintenance").func()
        after = await installed(sessions)
        assert (after.state, after.operation_id) == ("failed", before.operation_id)


async def test_maintenance_resumes_a_healthy_start_that_never_got_the_slot(
    sessions, monkeypatch, release, spawns
):
    app = application(monkeypatch, sessions, release, ui=UI_TOKEN, scheduler=True)
    state = app.state.runtime.plugins.lifecycle.state
    writes = fail_writes(monkeypatch, state, "finish_failure", remains_offline=False)
    await install_pair(app, release, first=source(REFUSE_START=True), second=source())
    async with app.router.lifespan_context(app), client(app) as browser:
        assert len(writes) == 4 and len(spawns) == 1
        assert (await browser.get("/health/live")).status_code == 200
        maintenance = app.state.runtime.scheduler.get_job("plugin-core:maintenance")
        await maintenance.func()
        assert (await installed(sessions)).state == "failed"
        assert await pid(browser, OTHER) == spawns[1].pid
        await maintenance.func()
        assert len(spawns) == 2


async def test_old_bad_lock_file_cannot_stop_a_serving_boot(sessions, monkeypatch, release, spawns):
    app = application(monkeypatch, sessions, release, ui=UI_TOKEN)
    await install_pair(app, release, first=source(), second=source())
    lock = release / "state" / "active" / f".worker-{PLUGIN}.lock"
    lock.touch(mode=0o600)
    lock.chmod(0o640)
    async with app.router.lifespan_context(app), client(app) as browser:
        assert (await browser.get("/health/live")).status_code == 200
        assert await pid(browser, PLUGIN) == spawns[0].pid
        assert await pid(browser, OTHER) == spawns[1].pid


async def test_local_commands_keep_the_web_worker_and_its_operation(
    sessions, monkeypatch, release, spawns, command_manifest
):
    app = application(monkeypatch, sessions, release, ui=UI_TOKEN)
    await install_pair(app, release, first=tracked(release, commands=True), second=source())
    path = release / "fixture.bin"
    path.write_bytes(b"fixture")
    async with app.router.lifespan_context(app), client(app) as browser:
        original = await pid(browser, PLUGIN)
        before = await installed(sessions)
        actions = (
            (("status", PLUGIN), {"active": True}, 1),
            (("import", PLUGIN, "file", str(path)), {"records": 1}, 2),
            (("replay", PLUGIN, "--since", "2042-03-07"), {"records": 1, "rows": 1}, 3),
            (("replay", PLUGIN, "--since", "2042-03-07"), {"records": 1, "rows": 0}, 4),
        )
        for args, expected, starts in actions:
            exit_code, out, err = await command(release, *args)
            assert exit_code == 0, err
            assert expected.items() <= json.loads(out).items()
            assert (release / "imports").read_text().splitlines() == ["imported"] * starts
            assert await pid(browser, PLUGIN) == original
            current = await installed(sessions)
            assert (current.operation_id, current.generation, current.state) == (
                before.operation_id,
                before.generation,
                "active",
            )


async def wait_for_file(path, process):
    async with asyncio.timeout(15):
        while not path.exists() and process.returncode is None:  # noqa: ASYNC110 - Other process.
            await asyncio.sleep(0.02)
    assert path.exists() and process.returncode is None


async def test_supervised_safe_mode_blocks_independent_local_workers(
    sessions, monkeypatch, release, spawns, command_manifest
):
    app = application(monkeypatch, sessions, release, ui=UI_TOKEN)
    await install_pair(app, release, first=tracked(release, commands=True), second=source())
    state = release / "state"
    with locked_ledger(state) as ledger:
        ledger.begin()
        ledger.begin()
    mark_safe_boot(True, state)
    path = release / "fixture.bin"
    path.write_bytes(b"fixture")
    async with child(release, "supervise") as supervisor:
        await wait_for_file(release / "serving", supervisor)
        status, out, err = await command(release, "status", PLUGIN)
        assert status == 0, err
        assert json.loads(out)["installed"]
        for args in (
            ("import", PLUGIN, "file", str(path)),
            ("replay", PLUGIN, "--since", "2042-03-07"),
        ):
            status, _, err = await command(release, *args)
            assert status == 1 and err.strip() == "safe_mode_active"
        status, out, err = await command(release, "disable", PLUGIN)
        assert status == 0, err
        assert json.loads(out)["status"] == "pending_restart"
        assert not (release / "imports").exists()
        supervisor.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(supervisor.wait(), 20) == 0


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
async def test_web_can_start_during_a_local_import_and_signal_reaps_its_worker(
    sessions, monkeypatch, release, spawns, command_manifest, signum
):
    app = application(monkeypatch, sessions, release, ui=UI_TOKEN)
    callback = release / "import-callback"
    program = tracked(release, commands=True).replace(
        '    data = b"".join([chunk async for chunk in chunks])',
        '    data = b"".join([chunk async for chunk in chunks])\n'
        f'    with open({str(callback)!r}, "w") as handle: handle.write(str(os.getpid()))\n'
        "    await asyncio.Event().wait()",
    )
    await install_pair(app, release, first=program, second=source())
    path = release / "fixture.bin"
    path.write_bytes(b"fixture")
    async with child(release, "command", "import", PLUGIN, "file", str(path)) as process:
        await wait_for_file(callback, process)
        local_pid = int(callback.read_text())
        async with app.router.lifespan_context(app), client(app) as browser:
            web_pid = await pid(browser, PLUGIN)
            before = await installed(sessions)
            assert local_pid != web_pid
            process.send_signal(signum)
            _, err = await asyncio.wait_for(process.communicate(), 20)
            assert process.returncode == 1 and b"plugin_command_interrupted" in err
            with pytest.raises(ProcessLookupError):
                os.kill(local_pid, 0)
            assert await pid(browser, PLUGIN) == web_pid
            after = await installed(sessions)
            assert (after.operation_id, after.state) == (before.operation_id, "active")
