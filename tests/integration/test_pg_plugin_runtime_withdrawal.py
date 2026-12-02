"""One published plugin shares its withdrawal boundary across jobs, imports and chat."""

import asyncio

import pytest
import test_pg_app_role as role_fixtures
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_plugin_archive import PLUGIN, seed_plugins
from test_plugin_archive import capacity as capacity
from test_plugin_imports import HEADERS, MEDIA, chunks
from test_plugin_registry import LABEL, SCHEMA, builder

from app.core.plugin_paths import tool_name
from app.services.operations.plugin_registry import PluginRegistry
from app.services.providers.plugin_imports import IngressError, PluginImports
from app.services.providers.plugin_ingress import IngressHost
from app.services.synchronization.plugin_jobs import PluginJobs
from app.services.synchronization.plugin_runtime import PluginRuntime, PluginRuntimeError
from app.services.umay.plugin_tools import PluginTools, ToolInvocation
from app.services.umay.plugin_transfer import ToolGrants

pytestmark = pytest.mark.integration
restricted_app_db = role_fixtures.provisioned


async def test_withdrawal_cancels_all_interfaces_and_persists_import_outcome(
    restricted_app_db, capacity
):
    owner, engine = restricted_app_db
    pg_sessions = async_sessionmaker(engine, expire_on_commit=False)
    await seed_plugins(owner, PLUGIN)
    ready = {name: asyncio.Event() for name in ("job", "import", "tool")}
    finished = set()
    operations = []

    async def block(name):
        ready[name].set()
        try:
            await asyncio.Future()
        finally:
            finished.add(name)

    async def job(context):
        await block("job")

    async def file_import(context, source, operation):
        operations.append(operation.id)
        async for _chunk in source:
            await block("import")

    async def tool(context, args):
        await block("tool")

    setup = builder(["jobs", "imports", "umay_tools"], plugin_id=PLUGIN)
    setup.context.jobs.add("refresh", job, interval_seconds=60)
    setup.context.imports.add(
        "file", file_import, media_types=[MEDIA], max_upload_bytes=32, max_uncompressed_bytes=256
    )
    setup.context.umay.add("status", tool, description=LABEL, input_schema=SCHEMA, effect="read")
    registry = PluginRegistry()
    registry.publish(setup.seal())
    runtime = PluginRuntime(registry.snapshot)
    jobs = PluginJobs(pg_sessions, runtime, lambda owner: owner)
    imports = PluginImports(
        IngressHost(pg_sessions, capacity(), registry, runtime, lambda call: call)
    )
    tools = PluginTools(registry, runtime, lambda *args: None, lambda *args: "local")
    catalog = tools.snapshot()
    await jobs.bind(PLUGIN).enqueue("refresh", dedupe_key="withdrawal-check")

    async def no_proposal(frame):
        pytest.fail("A read-only tool proposed a write")

    async def dispatch():
        return await tools.dispatch(
            catalog,
            tool_name(PLUGIN, "status"),
            {},
            ToolInvocation(
                session="session",
                thread="thread",
                authorized=lambda: True,
                grants=ToolGrants(),
                notify=no_proposal,
            ),
        )

    work = [
        asyncio.create_task(operation)
        for operation in (
            jobs.dispatch_one(PLUGIN, "refresh"),
            imports.upload(PLUGIN, "file", HEADERS, chunks(b"example")),
            dispatch(),
        )
    ]
    try:
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in ready.values())), 5)
        registry.withdraw(PLUGIN)
        await runtime.drain(PLUGIN)
        outcomes = await asyncio.gather(*work, return_exceptions=True)
        assert all(isinstance(outcome, asyncio.CancelledError) for outcome in outcomes)
        assert finished == set(ready) and runtime.in_use == 0
        assert (await imports.status(PLUGIN, operations[0])).stage == "cancelled"
        with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
            await jobs.run(PLUGIN, "refresh")
        with pytest.raises(IngressError, match="handler_unavailable"):
            await imports.upload(PLUGIN, "file", HEADERS, chunks(b"another"))
        assert await dispatch() == ({"error": "plugin_tool_refused"}, False)
    finally:
        for task in work:
            task.cancel()
        await asyncio.gather(*work, return_exceptions=True)
