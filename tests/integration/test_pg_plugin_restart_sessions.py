"""Exercise the durable handoff and race on separate PostgreSQL connections."""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_pg_app_role import provisioned as provisioned
from test_plugin_restart_auth import Host, finish, stage

pytestmark = pytest.mark.integration


async def test_two_new_processes_can_consume_once(provisioned):
    _, engine = provisioned
    pg_sessions = async_sessionmaker(engine, expire_on_commit=False)
    host = Host(pg_sessions)
    await stage(pg_sessions, host.actor)
    await host.arm()
    await finish(pg_sessions)
    first, second = host.start(), host.start()
    outcomes = await asyncio.gather(first.restore(host.boot), second.restore(host.boot))
    assert sorted(outcomes) == [False, True]
    assert sum(int(app.sessions.valid(host.cookie)) for app in (first, second)) == 1


async def test_logout_revocation_survives_drain_and_new_process(pg_sessions):
    host = Host(pg_sessions)
    await stage(pg_sessions, host.actor)
    await host.arm()
    await host.old.logout([host.cookie])
    await finish(pg_sessions)
    assert not await host.start().restore(host.boot)
