"""A reviewed release goes from actual click to private startup, service and retirement."""

import asyncio
import os
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.plugin_lifecycle_worker import worker_loader, worker_route
from test_pg_plugin_ddl_role import roles as ddl_roles  # noqa: F401
from test_pg_plugin_migration_worker import consent
from test_plugin_migration_worker import connected_request, prepare
from test_plugin_models import OWNER

from app.core.plugin_dispatch_errors import WorkerUnavailable
from app.db.role_check import database_role_risk
from app.models.plugins import (
    InstalledPlugin,
    PluginAppliedRevision,
    PluginAudit,
    PluginOperation,
    PluginVersion,
)
from app.plugin_context import Database, HostLoader
from app.plugin_dispatch_adapters import worker_dispatch
from app.services.operations.plugin_lifecycle import PluginLifecycle
from app.services.operations.plugin_process import WorkerCode
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder
from app.services.operations.plugin_settings import PluginConfiguration
from app.services.operations.plugin_state import ActivationRequest
from app.services.synchronization.plugin_runtime import PluginRuntime
from scripts.plugin_migration_protocol import RetirementRequest
from scripts.plugin_migration_worker import unseal_directories

pytestmark = pytest.mark.integration

ENTRYPOINT = b"""
started = False
async def status(call):
    return {"started": started}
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


def application_sessions(admin, application, runtime):
    # Exact ordinary application table grants. Neither the helper nor the runtime owns the DB.
    with admin.begin() as c:
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE ON public.installed_plugins, public.plugin_operations, "
            f"public.plugin_catalog_snapshots TO {runtime}"
        )
        c.exec_driver_sql(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.plugin_activation_slot TO {runtime}"
        )
        c.exec_driver_sql(
            f"GRANT SELECT, INSERT ON public.plugin_audit, public.plugin_versions TO {runtime}"
        )
        c.exec_driver_sql(f"GRANT SELECT ON public.plugin_settings TO {runtime}")
        c.exec_driver_sql(f"GRANT SELECT, UPDATE ON public.plugin_read_source_grants TO {runtime}")
    engine = create_async_engine(application.url.set(drivername="postgresql+asyncpg"))
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def test_operator_install_fenced_restart_callback_and_safe_removal(request, tmp_path):
    admin, helper, application, runtime, _ = request.getfixturevalue("ddl_roles")
    config, candidate, row = prepare(tmp_path, with_migration=True, entrypoint=ENTRYPOINT)
    config = replace(config, runtime_role=runtime)
    config.credential_file.touch(mode=0o600)
    config.credential_file.write_text(helper.url.render_as_string(hide_password=False))
    engine, sessions = application_sessions(admin, application, runtime)
    archive = config.code_root / candidate.archive_hash
    events = []

    async def migrate(payload):
        events.append("helper:migrate")
        return await asyncio.to_thread(connected_request, config, payload)

    async def retire(lease):
        events.append("helper:retire")
        await asyncio.to_thread(connected_request, config, RetirementRequest(**asdict(lease)))

    async def drain(plugin):
        events.append("drain:" + plugin)

    def service(store, generation, *, safe=False):
        return PluginLifecycle(
            state=store,
            boot_generation=generation,
            safe_mode=safe,
            loader=worker_loader(config.code_root, os.geteuid(), "0.3.1"),
            registry=PluginRegistry(),
            configuration=PluginConfiguration(sessions, tmp_path / "secrets", tmp_path / "cache"),
            builder=lambda record, settings: RegistrationBuilder(
                record.manifest, settings=settings, resources=Mock(), work=Mock()
            ),
            migrate=migrate,
            drain=drain,
            retire_code=retire,
        )

    active = None
    try:
        async with sessions() as session:
            assert await database_role_risk(session) is None
        _, store, lease = await consent(sessions, config, row, candidate, mark_migrating=False)
        staging = service(store, lease.boot_generation)
        assert (await staging.stage(lease)).status == "pending_restart"
        assert events == ["helper:migrate"] and not staging.registry.snapshot()
        assert archive.is_dir()
        active = service(store, lease.boot_generation + 1)
        [ready] = await active.boot()
        assert ready.status == "active"
        descriptor = active.registry.snapshot()[OWNER].descriptors[0]
        worker = await active.active_plugin(OWNER)
        assert worker.process.pid != os.getpid()
        assert await worker_route(worker, descriptor) == {"started": True}
        async with sessions() as session:
            assert (await session.get(InstalledPlugin, OWNER)).current_version == row["candidate"][
                "version"
            ]
            assert (
                await session.scalar(
                    select(PluginAppliedRevision.revision).where(
                        PluginAppliedRevision.plugin_id == OWNER
                    )
                )
                == "p1"
            )
        remove = ActivationRequest(
            OWNER, "remove", "operator", "operator", "finish-removal", "e" * 64
        )
        removal = (await store.admit(remove, boot_generation=active.boot_generation)).lease
        assert (await active.stage(removal)).status == "pending_restart"
        assert not active.registry.snapshot() and archive.is_dir()
        assert worker.process.returncode == 0 and await worker.wait_closed() is None
        with pytest.raises(WorkerUnavailable):
            await worker_route(worker, descriptor)
        [removed] = await service(store, active.boot_generation + 1, safe=True).boot()
        assert removed.status == "removed" and not archive.exists()
        assert events == ["helper:migrate", "drain:" + OWNER, "helper:retire"]
        async with sessions() as session:
            assert (await session.get(InstalledPlugin, OWNER)).state == "removed"
            assert (
                await session.scalar(
                    select(PluginVersion.archive_sha256).where(PluginVersion.plugin_id == OWNER)
                )
                == candidate.archive_hash
            )
            assert (
                await session.scalar(
                    select(PluginAppliedRevision.revision).where(
                        PluginAppliedRevision.plugin_id == OWNER
                    )
                )
                == "p1"
            )
    finally:
        if active is not None:
            await active.shutdown()
        unseal_directories(archive)
        await engine.dispose()


FAULT_SOURCE = b"""
import os
import sys

def setup(ctx):
    async def sql(call):
        async with call.db.transaction() as tx:
            result = await tx.execute("SELECT 87 AS sample", {})
        return {
            "columns": list(result.columns),
            "rows": [list(row) for row in result.rows],
            "sqlalchemy": "sqlalchemy" in sys.modules,
        }

    async def crash(call):
        os._exit(37)

    ctx.routes.add("GET", "/sql", sql)
    ctx.routes.add("GET", "/crash", crash)
"""


@pytest.fixture
async def active_worker_pg(request, tmp_path):
    admin, helper, application, runtime_role, _ = request.getfixturevalue("ddl_roles")
    config, candidate, row = prepare(tmp_path, with_migration=True, entrypoint=FAULT_SOURCE)
    config = replace(config, runtime_role=runtime_role)
    config.credential_file.touch(mode=0o600)
    config.credential_file.write_text(helper.url.render_as_string(hide_password=False))
    engine, sessions = application_sessions(admin, application, runtime_role)
    registry = PluginRegistry(require_dispatch=True)
    runtime = PluginRuntime(registry.snapshot)
    try:
        _, store, lease = await consent(sessions, config, row, candidate, mark_migrating=False)
        lifecycle = PluginLifecycle(
            state=store,
            boot_generation=lease.boot_generation,
            safe_mode=False,
            loader=HostLoader(
                config.code_root,
                os.geteuid(),
                "0.3.1",
                runtime=runtime,
                dispatch_factory=worker_dispatch,
            ),
            registry=registry,
            configuration=PluginConfiguration(sessions, tmp_path / "secrets", tmp_path / "cache"),
            builder=lambda record, settings: RegistrationBuilder(
                record.manifest, settings=settings, resources=Mock(), work=runtime.work(OWNER)
            ),
            migrate=lambda payload: asyncio.to_thread(connected_request, config, payload),
            drain=runtime.drain,
            retire_code=Mock(),
        )
        try:
            assert (await lifecycle.stage(lease)).status == "pending_restart"
            lifecycle.boot_generation += 1
            runtime.ready = lifecycle.active_plugin
            assert (await lifecycle.boot())[0].status == "active"
            yield SimpleNamespace(
                lifecycle=lifecycle, sessions=sessions, operation=lease.operation_id
            )
        finally:
            await lifecycle.shutdown()
    finally:
        await engine.dispose()
        unseal_directories(config.code_root)


async def test_real_pg_worker_sql_and_crash_are_owned_by_the_host(active_worker_pg):
    host = active_worker_pg
    worker = await host.lifecycle.active_plugin(OWNER)
    assert worker.process.pid != os.getpid()
    routes = {item.options["path"]: item for item in worker.registrations.descriptors}
    db = Database(host.sessions, OWNER, readonly=True)
    async with host.lifecycle.failures.lock:
        async with host.lifecycle.state.sessions() as session:
            count = await session.scalar(
                select(PluginOperation.id).where(PluginOperation.id == host.operation)
            )
            assert count == host.operation
        assert await worker_route(worker, routes["/sql"], db=db) == {
            "columns": ["sample"],
            "rows": [[87]],
            "sqlalchemy": False,
        }
    (watcher,) = host.lifecycle.failures.tasks
    with pytest.raises(WorkerUnavailable, match="^worker_crashed$"):
        await asyncio.create_task(worker_route(worker, routes["/crash"], db=db))
    await asyncio.wait_for(asyncio.shield(watcher), 10)
    assert await worker.wait_closed() is WorkerCode.CRASHED
    assert await host.lifecycle.active_plugin(OWNER) is None
    async with host.sessions() as session:
        installed = await session.get(InstalledPlugin, OWNER)
        assert (installed.state, installed.enabled, installed.error_code) == (
            "failed",
            False,
            "worker_crashed",
        )
        op = await session.get(PluginOperation, host.operation)
        assert (op.status, op.error_code) == ("succeeded", None)
        entries = (
            await session.scalars(
                select(PluginAudit).where(
                    PluginAudit.plugin_id == OWNER, PluginAudit.action == "worker"
                )
            )
        ).all()
        assert [(entry.result, entry.error_code) for entry in entries] == [
            ("failed", "worker_crashed")
        ]
