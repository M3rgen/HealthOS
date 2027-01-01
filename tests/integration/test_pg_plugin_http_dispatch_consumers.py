"""PostgreSQL commit and lease evidence through the published HTTP dispatch port."""

import asyncio
import os
import signal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from support.plugin_http_consumers import request, rows, setup_consumers, verify_success
from test_plugin_archive import capacity as capacity
from test_plugin_dispatch import client
from test_plugin_dispatch_http_regressions import (
    exercise_import_checkout_denial,
    exercise_webhook_projection_checkout,
)
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.models.plugin_archive import (
    PluginImportOperation,
    PluginPayload,
    PluginRecord,
    PluginWebhookDelivery,
)
from app.models.plugins import PluginSendDelivery

pytestmark = pytest.mark.integration


@pytest.fixture
async def http_owners(pg_sessions, capacity, worker, tmp_path):
    return await setup_consumers(pg_sessions, capacity, worker, tmp_path)


async def test_webhook_lost_commit_ack_reads_the_same_delivery(
    http_owners, pg_sessions, monkeypatch
):
    original = AsyncSession.commit
    lost = []

    async def without_ack(session):
        await original(session)
        if session.bind is pg_sessions.kw["bind"] and not lost:
            lost.append(True)
            raise OSError("fictional acknowledgement loss after commit")

    monkeypatch.setattr(AsyncSession, "commit", without_ack)
    async with client(http_owners.app) as api:
        result = await request(api, "webhook")
        verify_success(result, "webhook")
        assert (await request(api, "webhook")).json() == result.json()
    assert lost == [True]
    [delivery] = await rows(pg_sessions, PluginWebhookDelivery)
    assert delivery.status == "succeeded"
    assert len(await rows(pg_sessions, PluginPayload)) == 1
    assert len(await rows(pg_sessions, PluginRecord)) == 1
    assert pg_sessions.kw["bind"].pool.checkedout() == 0


@pytest.mark.parametrize("surface", ["import", "sender"])
async def test_worker_death_after_durable_effect_reads_owner_state(
    http_owners,
    pg_sessions,
    worker,
    surface,
):
    http_owners.settings["mode"] = f"after-{surface if surface == 'import' else 'send'}"
    async with client(http_owners.app) as api:
        pending = asyncio.create_task(request(api, surface))
        try:
            await http_owners.signals.wait("sample_token")
            os.kill(worker.loaded.process.pid, signal.SIGKILL)
            response = await asyncio.wait_for(pending, 8)
            if surface == "import":
                assert (response.status_code, response.json()) == (
                    503,
                    {"detail": "outcome_unknown"},
                )
                [operation] = await rows(pg_sessions, PluginImportOperation)
                [record] = await rows(pg_sessions, PluginRecord)
                assert record.import_id == operation.id
                assert (operation.status, operation.error_code, operation.lease_owner) == (
                    "incomplete",
                    "outcome_unknown",
                    None,
                )
            else:
                verify_success(response, "sender")
                [saved] = await rows(pg_sessions, PluginSendDelivery)
                assert saved.id == response.json()["id"]
                assert (await request(api, "sender")).json() == response.json()
                assert len(http_owners.transport.requests) == 1
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
    assert pg_sessions.kw["bind"].pool.checkedout() == 0


@pytest.mark.checkout_limit
@pytest.mark.parametrize("committed", [False, True])
async def test_import_checkout_denial_keeps_a_durable_receipt(
    http_owners, pg_sessions, worker, tmp_path, committed
):
    await exercise_import_checkout_denial(http_owners, worker, tmp_path, committed)
    assert pg_sessions.kw["bind"].pool.checkedout() == 0


@pytest.mark.checkout_limit
async def test_webhook_projection_read_observes_one_credit(
    http_owners, pg_sessions, worker, tmp_path
):
    await exercise_webhook_projection_checkout(http_owners, worker, tmp_path)
    assert pg_sessions.kw["bind"].pool.checkedout() == 0
