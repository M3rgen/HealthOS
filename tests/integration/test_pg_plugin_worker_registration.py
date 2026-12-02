"""A PostgreSQL-fenced candidate is verified and started without a child DB connection."""

import asyncio
import os
from dataclasses import replace
from unittest.mock import Mock

import pytest
from test_pg_plugin_ddl_role import roles as ddl_roles  # noqa: F401
from test_pg_plugin_lifecycle import application_sessions
from test_pg_plugin_migration_worker import consent
from test_plugin_migration_worker import connected_request, prepare
from test_plugin_models import OWNER

from app.core.plugin_types import PluginStateError
from app.core.plugin_wire import WorkerCode
from app.plugin_dispatch_adapters import worker_dispatch
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder
from app.services.operations.plugin_worker_loader import ApprovedRelease, WorkerLoader
from plugin_testkit.healthos_plugin_testkit.pytest_plugin import worker_stub_sdk  # noqa: F401
from scripts.plugin_migration_worker import unseal_directories

pytestmark = pytest.mark.integration

ENTRY = b"""
import os
import sys

async def status(call):
    return {"pid": os.getpid(), "db_imported": "sqlalchemy" in sys.modules}
class Hooks:
    async def start(self):
        START_ACTION
    async def stop(self):
        pass
def setup(ctx):
    ctx.routes.add("GET", "/status", status)
    return Hooks()
"""


@pytest.mark.parametrize("crash", [False, True])
@pytest.mark.usefixtures("worker_stub_sdk")
async def test_fenced_candidate_worker_start_and_registry_publication(request, tmp_path, crash):
    admin, helper, application, runtime, _ = request.getfixturevalue("ddl_roles")
    entry = ENTRY.replace(b"START_ACTION", b"os._exit(31)" if crash else b"pass")
    config, candidate, row = prepare(tmp_path, entrypoint=entry)
    config = replace(config, runtime_role=runtime)
    config.credential_file.touch(mode=0o600)
    config.credential_file.write_text(helper.url.render_as_string(hide_password=False))
    engine, sessions = application_sessions(admin, application, runtime)
    archive = config.code_root / candidate.archive_hash
    registry = PluginRegistry()
    try:
        migration, store, prior = await consent(sessions, config, row, candidate)
        graph = await asyncio.to_thread(connected_request, config, migration)
        await store.mark_pending_restart(prior, resolved_graph=graph)
        await store.publish_pointer(prior)
        lease = await store.recover(boot_generation=prior.boot_generation + 1)
        assert lease is not None
        pointer = await store.begin_start(lease)
        with pytest.raises(PluginStateError, match="^stale_activation_owner$"):
            await store.boot_release(prior)
        record = await store.boot_release(lease)
        approved = ApprovedRelease(
            lease.plugin_id,
            row["candidate"]["version"],
            candidate.archive_hash,
            candidate.manifest_hash,
            lease.generation,
        )
        builder = RegistrationBuilder(record.manifest, settings={}, resources=Mock(), work=Mock())
        loader = WorkerLoader(
            config.code_root, os.geteuid(), "0.3.1", dispatch_factory=worker_dispatch
        )
        if crash:
            with pytest.raises(WorkerUnavailable) as caught:
                await loader.start(record, builder, registry, approved=approved)
            assert caught.value.code == WorkerCode.CRASHED
            await store.finish_failure(lease, "startup_failed")
            assert await store.ready_release(OWNER) is None
            assert not registry.snapshot()
            return

        loaded = await loader.start(record, builder, registry, approved=approved)
        try:
            assert not registry.snapshot()
            assert await store.ready_release(OWNER) is None
            await store.finish_ready(
                lease, pointer, publish=lambda: registry.publish(loaded.registrations)
            )
            published = registry.snapshot()[OWNER]
            assert await store.ready_release(OWNER) == record
            [descriptor] = published.descriptors
            frame = await loaded.call(
                descriptor.registration.callback.address,
                [],
                {},
                deadline=asyncio.get_running_loop().time() + 15,
            )
            assert frame.payload == {"value": {"pid": loaded.process.pid, "db_imported": False}}
        finally:
            await loaded.close()
    finally:
        unseal_directories(archive)
        await engine.dispose()
