"""Prove one credit can serve a reader and then the nested publication in PostgreSQL."""

import pytest
from test_plugin_health_refresh_credits import check_nested_refresh
from test_plugin_worker_registration import worker_fixture as worker_fixture

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("ready_sql", [False, True])
async def test_post_refresh_releases_credit_for_readonly_sql(
    pg_sessions, tmp_path, worker, monkeypatch, ready_sql
):
    await check_nested_refresh(
        pg_sessions, tmp_path, worker, monkeypatch, (1, "delayed-sql", ready_sql)
    )
