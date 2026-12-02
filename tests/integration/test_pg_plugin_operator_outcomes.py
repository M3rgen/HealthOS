"""Verify conditional webhook reopening and its audit under the PostgreSQL app role."""

import asyncio
import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_pg_app_role import provisioned as provisioned
from test_plugin_archive import seed_plugins

from app.models.plugin_archive import PluginImportOperation, PluginPayload, PluginWebhookDelivery
from app.models.plugins import PluginAudit
from app.services.operations.plugin_operator_actions import OutcomeNotUnknown, reopen_outcome
from app.services.operations.plugin_operator_reads import OutcomeTarget, uncertain_outcomes

pytestmark = pytest.mark.integration

OWNER = "fixture.operator"
SCOPE = "paper-hook"
BODY = b"paper tiles"


async def seed_receipt(sessions):
    await seed_plugins(sessions, OWNER)
    payload_id, import_id = str(uuid4()), str(uuid4())
    digest = hashlib.sha256(BODY).hexdigest()
    delivery_id = "body:" + digest
    async with sessions.begin() as session:
        session.add_all(
            [
                PluginPayload(
                    id=payload_id,
                    plugin_id=OWNER,
                    channel="paper",
                    source=SCOPE,
                    media_type="application/octet-stream",
                    headers={},
                    body=BODY,
                    body_sha256=digest,
                    body_size=len(BODY),
                    complete=True,
                ),
                PluginImportOperation(
                    id=import_id,
                    plugin_id=OWNER,
                    channel=SCOPE,
                    status="incomplete",
                    error_code="outcome_unknown",
                    bytes_read=len(BODY),
                    progress={"stage": "processing", "completed": 0},
                ),
            ]
        )
        await session.flush()
        session.add(
            PluginWebhookDelivery(
                plugin_id=OWNER,
                source=SCOPE,
                delivery_id=delivery_id,
                status="pending",
                error_code="outcome_unknown",
                payload_id=payload_id,
                import_id=import_id,
            )
        )
    return OutcomeTarget(OWNER, "webhook", delivery_id, SCOPE), payload_id, import_id


async def test_two_operators_reopen_one_webhook_with_one_audit(provisioned):
    owner, engine = provisioned
    target, payload_id, import_id = await seed_receipt(owner)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    [receipt] = await uncertain_outcomes(sessions, OWNER)
    assert (receipt["receipt_id"], receipt["error_code"]) == (target.receipt_id, "outcome_unknown")

    both_attempted = asyncio.Event()
    attempts = 0

    def count_attempts(_conn, _cursor, statement, _params, _context, _many):
        nonlocal attempts
        if statement.startswith("UPDATE plugin_webhook_deliveries"):
            attempts += 1
            if attempts == 2:
                both_attempted.set()

    async def act():
        try:
            await reopen_outcome(sessions, target)
        except OutcomeNotUnknown as error:
            return str(error)
        return "reopened"

    event.listen(engine.sync_engine, "before_cursor_execute", count_attempts)
    tasks = []
    try:
        async with owner.begin() as lock:
            await lock.get(
                PluginWebhookDelivery, (OWNER, SCOPE, target.receipt_id), with_for_update=True
            )
            tasks = [asyncio.create_task(act()) for _ in range(2)]
            await asyncio.wait_for(both_attempted.wait(), 8)
        assert sorted(await asyncio.wait_for(asyncio.gather(*tasks), 8)) == [
            "outcome_not_unknown",
            "reopened",
        ]
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        event.remove(engine.sync_engine, "before_cursor_execute", count_attempts)

    assert not await uncertain_outcomes(sessions, OWNER)
    async with sessions() as session:
        delivery = await session.get(PluginWebhookDelivery, (OWNER, SCOPE, target.receipt_id))
        operation = await session.get(PluginImportOperation, import_id)
        payload = await session.get(PluginPayload, payload_id)
        [audit] = (await session.scalars(select(PluginAudit).filter_by(plugin_id=OWNER))).all()
        assert (delivery.status, delivery.error_code) == ("pending", None)
        assert (delivery.payload_id, delivery.import_id) == (payload.id, operation.id)
        assert (operation.status, operation.error_code, payload.body) == ("incomplete", None, BODY)
        assert (audit.action, audit.actor_category, audit.result) == (
            "reopen_outcome",
            "operator",
            "succeeded",
        )
        assert set(audit.changed_keys) == {
            "kind=webhook",
            f"receipt_id={target.receipt_id}",
            f"scope={SCOPE}",
        }
