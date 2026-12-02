"""Exercise the installed command tree through file ingestion and atomic PostgreSQL replay."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from test_pg_app_role import provisioned as provisioned
from test_plugin_adoption import SessionTransaction, transaction_session
from test_plugin_archive import PLUGIN, raw_record, seed_plugins
from test_plugin_archive import capacity as capacity
from test_plugin_imports import ZERO, host
from typer.testing import CliRunner

from app.cli.main import app
from app.cli.plugin_commands import PluginCommands
from app.cli.plugin_operator import PluginOperator, ReceiverStatus, ReplayBinding
from app.models.health import HeartRate
from app.services.archive.plugin_records import ArchiveContext, PluginArchive
from app.services.operations.plugin_settings import PluginConfiguration
from app.services.providers.plugin_imports import PluginImports
from app.services.providers.plugin_sources import PluginProjectionWriter

pytestmark = pytest.mark.integration


async def test_real_cli_import_status_and_atomic_replay(provisioned, capacity, tmp_path):
    owner, app_engine = provisioned
    await seed_plugins(owner, PLUGIN)
    # CLI commands create their own event loops. Each gets a fresh app-role connection.
    engine = create_async_engine(app_engine.url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    admission = capacity()

    def parse(blocks):
        data = b"".join(blocks)
        assert data == b"synthetic records"
        yield raw_record("first", {"value": 60})
        yield raw_record("second", {"value": 71})

    async def importer(call, incoming, operation):
        count = await operation.parse(incoming, parse, call.archive.append_records)
        return ZERO | {"records": count}

    service = PluginImports(host(sessions, admission, importer=importer, upload=4))
    writer = PluginProjectionWriter(PLUGIN)
    archive = PluginArchive(
        sessions,
        writer.binding,
        admission,
        context=writer.archive_context(
            sessions, context=ArchiveContext(transaction_session=transaction_session)
        ),
    )
    fail_after_write = True

    @asynccontextmanager
    async def transaction():
        async with sessions.begin() as session:
            yield SessionTransaction(session)

    async def normalize(call, batch, page):
        for record in page:
            await batch.project(
                "heart_rate",
                {
                    "start_time": datetime(2026, 1, 1, tzinfo=UTC),
                    "value": record["body"]["value"],
                    "unit": "bpm",
                },
                record_id=record["record_id"],
                key=record["key"],
            )
            if fail_after_write:
                raise RuntimeError("private fixture detail")
        return len(page)

    @asynccontextmanager
    async def scope(plugin):
        assert plugin == PLUGIN
        call = SimpleNamespace(
            plugin_id=plugin, archive=archive, db=SimpleNamespace(transaction=transaction)
        )
        yield ReplayBinding(call, {"quantity": normalize})

    async def flags(plugin):
        return ReceiverStatus(handler_enabled=True)

    def unavailable():
        pytest.fail("unexpected CLI host binding")

    operator = PluginOperator(
        sessions,
        PluginConfiguration(sessions, tmp_path / "secrets", tmp_path / "cache"),
        service,
        flags,
        scope,
    )
    commands = PluginCommands(lambda: operator, unavailable, unavailable)

    async def invoke(*args):
        return await asyncio.to_thread(CliRunner().invoke, app, ["plugin", *args], obj=commands)

    async def count():
        async with sessions() as session:
            return await session.scalar(select(func.count()).select_from(HeartRate))

    try:
        path = tmp_path / "selected.bin"
        path.write_bytes(b"synthetic records")
        loaded = await invoke("import", PLUGIN, "file", str(path))
        assert loaded.exit_code == 0 and json.loads(loaded.stdout) == ZERO | {"records": 2}
        assert "transfer" in loaded.stderr and "processing" in loaded.stderr
        status = await invoke("status", PLUGIN)
        flags_and_imports = json.loads(status.stdout)
        assert status.exit_code == 0 and flags_and_imports["active"]
        assert not flags_and_imports["public_grant"]
        assert flags_and_imports["imports"][0]["records_read"] == 2
        replay = ("replay", PLUGIN, "--since", "2026-01-01")
        failed = await invoke(*replay)
        assert failed.exit_code == 1 and failed.stdout == ""
        assert "private fixture detail" not in failed.stderr
        assert await count() == 0
        fail_after_write = False
        for _ in range(2):
            result = await invoke(*replay)
            assert result.exit_code == 0 and json.loads(result.stdout) == {"records": 2, "rows": 2}
            assert await count() == 2
        empty = await invoke("replay", PLUGIN, "--since", "2026-01-02")
        assert empty.exit_code == 0 and json.loads(empty.stdout) == {"records": 0, "rows": 0}
    finally:
        await engine.dispose()
