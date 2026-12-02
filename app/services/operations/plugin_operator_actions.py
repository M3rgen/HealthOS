"""Reopen an uncertain receipt and record the operator decision in one transaction."""

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.plugin_archive import PluginImportOperation, PluginWebhookDelivery
from app.models.plugins import PluginEventDelivery, PluginJobRun
from app.services.operations.plugin_activation_records import AuditDetails, append_audit
from app.services.operations.plugin_operator_reads import (
    OPERATOR_REOPENED,
    OUTCOME_UNKNOWN,
    OutcomeTarget,
    standalone_import,
)


class OutcomeNotUnknown(ValueError):
    """The exact target does not have a reopenable uncertain outcome."""


async def reopen_outcome(sessions: async_sessionmaker[AsyncSession], target: OutcomeTarget) -> None:
    async with sessions.begin() as session:
        await reopen_receipt(session, target)
        keys = [f"kind={target.kind}", f"receipt_id={target.receipt_id}"]
        if target.scope is not None:
            keys.append(f"scope={target.scope}")
        append_audit(
            session,
            target.plugin_id,
            "operator",
            "reopen_outcome",
            "succeeded",
            AuditDetails(error_code=OUTCOME_UNKNOWN, changed_keys=keys),
        )


async def reopen_receipt(session: AsyncSession, target: OutcomeTarget) -> None:
    operation = PluginImportOperation
    if target.kind == "webhook":
        await reopen_webhook(session, target)
        return
    if target.kind == "import":
        # Keep the receipt terminal. A fresh file intake gets its own lease and stream identity.
        statement = (
            update(operation)
            .where(
                operation.id == target.receipt_id,
                operation.plugin_id == target.plugin_id,
                operation.status == "incomplete",
                operation.error_code == OUTCOME_UNKNOWN,
                standalone_import(),
            )
            .values(error_code=OPERATOR_REOPENED)
            .returning(operation.id)
        )
    elif target.kind == "job":
        job = PluginJobRun
        statement = (
            update(job)
            .where(
                job.plugin_id == target.plugin_id,
                job.id == target.receipt_id,
                job.status == OUTCOME_UNKNOWN,
            )
            .values(status="pending", lease_owner=None, lease_expires_at=None)
            .returning(job.id)
        )
    else:
        event = PluginEventDelivery
        statement = (
            update(event)
            .where(
                event.plugin_id == target.plugin_id,
                event.event_id == target.receipt_id,
                event.subscriber == target.scope,
                event.status == OUTCOME_UNKNOWN,
            )
            .values(status="pending", error_code=None, lease_owner=None, lease_expires_at=None)
            .returning(event.event_id)
        )
    if await session.scalar(statement) is None:
        raise OutcomeNotUnknown("outcome_not_unknown")


async def reopen_webhook(session: AsyncSession, target: OutcomeTarget) -> None:
    # The webhook processor takes the delivery row before touching its import receipt.
    hook, operation = PluginWebhookDelivery, PluginImportOperation
    import_id = await session.scalar(
        update(hook)
        .where(
            hook.plugin_id == target.plugin_id,
            hook.source == target.scope,
            hook.delivery_id == target.receipt_id,
            hook.status == "pending",
            hook.error_code == OUTCOME_UNKNOWN,
            hook.payload_id.is_not(None),
        )
        .values(error_code=None)
        .returning(hook.import_id)
    )
    if import_id is None:
        raise OutcomeNotUnknown("outcome_not_unknown")
    retained = await session.scalar(
        update(operation)
        .where(
            operation.plugin_id == target.plugin_id,
            operation.id == import_id,
            operation.status == "incomplete",
            operation.error_code == OUTCOME_UNKNOWN,
        )
        .values(error_code=None)
        .returning(operation.id)
    )
    if retained is None:
        raise OutcomeNotUnknown("outcome_not_unknown")
