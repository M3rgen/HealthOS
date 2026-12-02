"""Real PostgreSQL owner locks and transaction visibility for history writers."""

import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import async_sessionmaker
from support.metric_history import METRIC, OWNER, digest, prepared, row_values
from test_pg_app_role import provisioned as provisioned

from app.db.metric_history import HISTORY_LOCK_NAMESPACE, history_lock_key, open_history_write
from app.db.migration_lock import MIGRATION_LOCK_KEY
from app.models.plugin_metric_history import PluginMetricResult
from app.services.operations import metric_history_store as history
from app.services.operations.metric_history_store import (
    HistoryOwner,
    MetricHistoryError,
    MetricHistoryStore,
)

pytestmark = pytest.mark.integration


async def waiting(observer):
    query = text(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_locks "
        "WHERE database = "
        "(SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database()) "
        "AND locktype = 'advisory' AND objsubid = 2 AND classid = :namespace "
        "AND objid = :key AND NOT granted)"
    )
    args = {
        "namespace": HISTORY_LOCK_NAMESPACE,
        "key": history_lock_key(OWNER.plugin_id, OWNER.owner_key) % 2**32,
    }
    async with asyncio.timeout(4):
        while not await observer.scalar(query, args):  # noqa: ASYNC110 - PostgreSQL lock state
            await asyncio.sleep(0.005)


async def publish(store, result, error):
    if error is None:
        return await store.append(result)
    with pytest.raises(MetricHistoryError, match=f"^{error}$"):
        await store.append(result)
    return None


@pytest.mark.parametrize("mode", ["same", "different", "conflict", "quota", "rollback"])
async def test_pg_waiting_writer_observes_commit_or_rollback_in_its_next_statement(
    provisioned, monkeypatch, mode
):
    owner_sessions, app_engine = provisioned
    if mode == "quota":
        monkeypatch.setattr(history, "OWNER_ROWS", 1)
    result, error = {
        "same": (prepared(), None),
        "different": (prepared(2), None),
        "conflict": (
            replace(prepared(), result_digest=digest("different output")),
            "result_conflict",
        ),
        "quota": (prepared(2, metric="different_counter"), "history_quota"),
        "rollback": (prepared(), None),
    }[mode]
    store = MetricHistoryStore(async_sessionmaker(app_engine))
    async with owner_sessions() as holder, owner_sessions() as observer:
        await open_history_write(holder, OWNER.plugin_id, OWNER.owner_key)
        first = await holder.scalar(
            insert(PluginMetricResult).values(**row_values()).returning(PluginMetricResult.id)
        )
        assert not (await store.page(OWNER, METRIC, None, None, "full", 4)).items
        async with asyncio.TaskGroup() as tasks:
            waiter = tasks.create_task(publish(store, result, error))
            await waiting(observer)
            assert not waiter.done()
            if mode == "rollback":
                await holder.rollback()
            else:
                await holder.commit()
    item = waiter.result()
    if mode == "same":
        assert (item.id, item.result_version) == (first, 1)
    elif mode == "different":
        assert item.id > first and item.result_version == 2
    elif mode == "rollback":
        assert item.id > first and item.result_version == 1
    records = (await store.page(OWNER, METRIC, None, None, "full", 4)).items
    assert len(records) == (2 if mode == "different" else 1)


async def test_pg_history_lock_does_not_share_the_migration_key_or_lock_other_owners(pg_sessions):
    store = MetricHistoryStore(pg_sessions)
    other = HistoryOwner(OWNER.plugin_id, digest("other pg history owner"))
    async with pg_sessions() as migration, pg_sessions() as held:
        key = {"key": MIGRATION_LOCK_KEY}
        await migration.execute(text("SELECT pg_catalog.pg_advisory_lock(:key)"), key)
        try:
            async with asyncio.timeout(3):
                assert (await store.append(prepared())).result_version == 1
                await open_history_write(held, OWNER.plugin_id, OWNER.owner_key)
                assert (await store.append(prepared(owner=other))).result_version == 1
                # Holding the very same two-int key must block a different transaction.
                with pytest.raises(MetricHistoryError, match="^history_busy$"):
                    await store.append(prepared(2))
        finally:
            await migration.execute(text("SELECT pg_catalog.pg_advisory_unlock(:key)"), key)
    assert (await store.append(prepared(2))).result_version == 2
