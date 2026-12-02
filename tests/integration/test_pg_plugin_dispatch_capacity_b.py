"""Exercise capacity retry against the real PostgreSQL receipt owner."""

import asyncio

import pytest
from support.plugin_capacity_delivery_b import exercise_capacity
from test_plugin_archive import capacity as capacity
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.db.plugin_connection_credits import connection_credits

pytestmark = pytest.mark.integration


async def test_postgres_worker_capacity_keeps_the_receipt_pending(
    pg_sessions, capacity, tmp_path, worker
):
    await exercise_capacity(pg_sessions, capacity, tmp_path, worker)
    assert pg_sessions.kw["bind"].pool.checkedout() == 0
    async with connection_credits(pg_sessions).take(asyncio.get_running_loop().time() + 1):
        assert pg_sessions.kw["bind"].pool.checkedout() == 0
