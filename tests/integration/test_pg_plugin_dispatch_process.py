"""The real PostgreSQL webhook owner rolls back worker-owned changes only."""

import asyncio

import pytest
from support.plugin_dispatch_ingress import exercise_delivery
from test_plugin_archive import capacity as capacity
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.db.plugin_connection_credits import connection_credits

pytestmark = pytest.mark.integration


async def test_pg_worker_death_keeps_the_webhook_pending(pg_sessions, capacity, tmp_path, worker):
    await exercise_delivery(pg_sessions, capacity, tmp_path, worker)
    assert pg_sessions.kw["bind"].pool.checkedout() == 0
    async with connection_credits(pg_sessions).take(asyncio.get_running_loop().time() + 1):
        assert pg_sessions.kw["bind"].pool.checkedout() == 0
