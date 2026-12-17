"""Real PostgreSQL schema guards and lifecycle serialization for approved reads."""

import asyncio
from threading import Event

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError
from support.migration_chain import CONTEXT_JOURNAL, READ_SOURCE
from support.plugin_read_source import BASE, ID, Wire, bound, prepare, revision

from app.core.plugin_http_types import PluginHttpError
from app.models.plugins import InstalledPlugin
from app.services.operations.plugin_read_sources import (
    PluginReadSources,
    ToolReadHttp,
    invalidate_read_source,
)
from app.services.operations.plugin_state_storage import GLOBAL_LOCK, state_transaction
from tests.test_plugin_read_source_migration import add_read_evidence, audit_rows, seed_audit

pytestmark = pytest.mark.integration
GUARDS = text("""
    SELECT tgname, tgenabled, pg_get_triggerdef(oid)
    FROM pg_trigger WHERE tgrelid = 'public.plugin_audit'::regclass AND NOT tgisinternal
    ORDER BY tgname
""")


def test_upgrade_and_empty_downgrade_preserve_guards(database_url, alembic_config):
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        command.upgrade(alembic_config, CONTEXT_JOURNAL)
        with engine.begin() as connection:
            seed_audit(connection)
            before = audit_rows(connection)
            guards = connection.execute(GUARDS).all()
            assert guards and all(row.tgenabled == "A" for row in guards)
        command.upgrade(alembic_config, "head")
        with engine.begin() as connection:
            assert audit_rows(connection) == before
            assert connection.execute(GUARDS).all() == guards
        command.check(alembic_config)
        command.downgrade(alembic_config, READ_SOURCE)
        command.downgrade(alembic_config, CONTEXT_JOURNAL)
        with engine.begin() as connection:
            assert audit_rows(connection) == before and connection.execute(GUARDS).all() == guards
            assert "plugin_read_source_grants" not in inspect(connection).get_table_names()
            with pytest.raises(DBAPIError, match="UPDATE refused"):
                connection.execute(text("UPDATE plugin_audit SET result='failed'"))
    finally:
        engine.dispose()


@pytest.mark.parametrize("occupied", ["grant", "audit"])
def test_nonempty_refuses_before_any_drop(database_url, alembic_config, occupied):
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        command.upgrade(alembic_config, "head")
        command.downgrade(alembic_config, READ_SOURCE)
        with engine.begin() as connection:
            seed_audit(connection)
            add_read_evidence(connection, occupied)
        with pytest.raises(RuntimeError, match="downgrade refused"):
            command.downgrade(alembic_config, CONTEXT_JOURNAL)
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == READ_SOURCE
            assert "plugin_read_source_grants" in inspect(connection).get_table_names()
            assert "read_source_host" in {
                column["name"] for column in inspect(connection).get_columns("plugin_audit")
            }
    finally:
        engine.dispose()


async def test_parallel_revoke_and_update_fail_closed(pg_sessions, tmp_path, monkeypatch):
    service, network = await prepare(pg_sessions, tmp_path)
    earlier = await bound(service)
    view, _ = await service.view(ID)
    entered, finish = Event(), Event()
    withdrawn = asyncio.Event()
    withdraw = service.withdraw

    def signal(owner):
        withdraw(owner)
        withdrawn.set()

    monkeypatch.setattr(service, "withdraw", signal)

    def respond():
        entered.set()
        if not finish.wait(3):
            raise RuntimeError("fixture barrier elapsed")
        return Wire()

    async def replace_release():
        async with state_transaction(pg_sessions, GLOBAL_LOCK, ID) as session:
            await invalidate_read_source(session, ID, actor="operator")
            owner = await session.get(InstalledPlugin, ID)
            owner.generation += 1

    network.respond = respond
    pending = asyncio.create_task(earlier.request("GET", BASE))
    assert await asyncio.to_thread(entered.wait, 3)
    revoked = asyncio.create_task(service.revoke(ID, revision(view)))
    replaced = asyncio.create_task(replace_release())
    try:
        await asyncio.wait_for(withdrawn.wait(), 2)
        assert not revoked.done() and not replaced.done()
    finally:
        finish.set()
    with pytest.raises(PluginHttpError, match="network_disabled"):
        await pending
    await asyncio.gather(revoked, replaced, return_exceptions=True)
    assert await bound(service) is None
    with pytest.raises(PluginHttpError, match="network_disabled"):
        await earlier.request("GET", BASE)
    assert len(network.requests) == 1


async def test_used_tool_grant_detects_revocation_from_another_service(pg_sessions, tmp_path):
    service, network = await prepare(pg_sessions, tmp_path)
    client = ToolReadHttp(await bound(service))
    assert (await client.request("GET", BASE)).body == b"synthetic-result"
    assert await client.approval_current()

    operator = PluginReadSources(pg_sessions, tmp_path)
    view, _ = await operator.view(ID)
    await operator.revoke(ID, revision(view))
    assert not await client.approval_current()
    assert len(network.requests) == 1
