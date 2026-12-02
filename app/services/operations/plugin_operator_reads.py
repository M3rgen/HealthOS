"""Read retained plugin receipts without exposing archived values."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from re import fullmatch
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import func, literal, null, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.core.plugin_paths import LOCAL_ID, PLUGIN_ID
from app.core.plugin_types import Manifest
from app.models.plugin_archive import PluginImportOperation, PluginWebhookDelivery
from app.models.plugins import (
    InstalledPlugin,
    PluginEventDelivery,
    PluginEventOutbox,
    PluginJobRun,
    PluginVersion,
)

type OutcomeKind = Literal["webhook", "import", "job", "event"]

OUTCOME_UNKNOWN = "outcome_unknown"
OPERATOR_REOPENED = "operator_reopened"
WORKER_IMPORT_ERRORS = frozenset(
    {OUTCOME_UNKNOWN, "worker_unavailable", "runtime_capacity", "callback_timeout"}
)


class InvalidOutcomeReceipt(ValueError):
    """A receipt identity is malformed."""


@dataclass(frozen=True)
class OutcomeTarget:
    plugin_id: str
    kind: OutcomeKind
    receipt_id: str
    scope: str | None = None

    def __post_init__(self) -> None:
        scoped = self.kind in ("event", "webhook")
        if (
            self.kind not in ("webhook", "import", "job", "event")
            or not PLUGIN_ID.fullmatch(self.plugin_id)
            or scoped != (self.scope is not None)
            or (self.scope is not None and not LOCAL_ID.fullmatch(self.scope))
            or not valid_outcome_id(self.kind, self.receipt_id)
        ):
            raise InvalidOutcomeReceipt("invalid_outcome_receipt")


def valid_outcome_id(kind: OutcomeKind, value: str) -> bool:
    if kind == "webhook":
        return fullmatch(r"(id|body):[a-f0-9]{64}", value) is not None
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


class InvalidImportReceipt(ValueError):
    """Retained operation identity could not be safely rendered."""


@dataclass(frozen=True)
class OperatorHistory:
    installed: bool
    active: bool
    imports: list[dict]


async def release_manifest(
    sessions: async_sessionmaker[AsyncSession], plugin_id: str
) -> Manifest | None:
    async with sessions() as session:
        plugin = await session.get(InstalledPlugin, plugin_id)
        version = (plugin.current_version or plugin.desired_version) if plugin else None
        row = await session.get(PluginVersion, (plugin_id, version)) if version else None
        return cast(Manifest, row.manifest) if row is not None else None


def import_receipt(row: PluginImportOperation) -> dict:
    stage = row.progress.get("stage")
    try:
        operation = str(UUID(row.id))
    except ValueError:
        raise InvalidImportReceipt("invalid_import_receipt") from None
    completed, total = row.progress.get("completed"), row.progress.get("total")
    return {
        "operation_id": operation,
        "completed": completed if type(completed) is int else None,
        "total": total if type(total) is int else None,
        "status": row.status,
        "stage": stage
        if stage in ("transfer", "processing", "complete", "failed", "cancelled")
        else None,
        "bytes_read": row.bytes_read,
        "records_read": row.records_read,
        "failed": row.status in ("failed", "incomplete"),
        "error_code": safe_import_error(row),
    }


def safe_import_error(row: PluginImportOperation) -> str | None:
    if row.status not in ("failed", "incomplete"):
        return None
    codes = {"import_stalled", "import_lease_expired", "incomplete_import", "import_lease_lost"}
    if row.status == "incomplete":
        codes.update(WORKER_IMPORT_ERRORS | {OPERATOR_REOPENED})
    return row.error_code if row.error_code in codes else "import_failed"


def standalone_import() -> ColumnElement[bool]:
    return (
        ~select(PluginWebhookDelivery.delivery_id)
        .where(
            PluginWebhookDelivery.plugin_id == PluginImportOperation.plugin_id,
            PluginWebhookDelivery.import_id == PluginImportOperation.id,
        )
        .exists()
    )


async def operator_history(
    sessions: async_sessionmaker[AsyncSession], plugin_id: str
) -> OperatorHistory:
    async with sessions() as session:
        plugin = await session.get(InstalledPlugin, plugin_id)
        imports = await session.scalars(
            select(PluginImportOperation)
            .where(
                PluginImportOperation.plugin_id == plugin_id,
                standalone_import(),
            )
            .order_by(PluginImportOperation.started_at.desc(), PluginImportOperation.id.desc())
            .limit(10)
        )
        return OperatorHistory(
            installed=plugin is not None and plugin.state != "removed",
            active=plugin is not None and plugin.state == "active" and plugin.enabled,
            imports=[import_receipt(row) for row in imports],
        )


async def uncertain_outcomes(
    sessions: async_sessionmaker[AsyncSession], plugin_id: str
) -> list[dict]:
    hook, operation, job, event = (
        PluginWebhookDelivery,
        PluginImportOperation,
        PluginJobRun,
        PluginEventDelivery,
    )
    receipts = union_all(
        select(
            literal("webhook").label("kind"),
            hook.delivery_id.label("receipt_id"),
            hook.source.label("scope"),
            hook.received_at.label("recorded_at"),
            hook.status,
        ).where(
            hook.plugin_id == plugin_id,
            hook.status == "pending",
            hook.error_code == OUTCOME_UNKNOWN,
        ),
        select(
            literal("import"),
            operation.id,
            null(),
            func.coalesce(operation.finished_at, operation.started_at),
            operation.status,
        ).where(
            operation.plugin_id == plugin_id,
            operation.status == "incomplete",
            operation.error_code == OUTCOME_UNKNOWN,
            standalone_import(),
        ),
        select(literal("job"), job.id, null(), job.created_at, job.status).where(
            job.plugin_id == plugin_id, job.status == OUTCOME_UNKNOWN
        ),
        select(
            literal("event"),
            event.event_id,
            event.subscriber,
            PluginEventOutbox.created_at,
            event.status,
        )
        .join(PluginEventOutbox, PluginEventOutbox.id == event.event_id)
        .where(event.plugin_id == plugin_id, event.status == OUTCOME_UNKNOWN),
    ).subquery()
    async with sessions() as session:
        result = await session.execute(
            select(receipts).order_by(
                receipts.c.recorded_at, receipts.c.kind, receipts.c.receipt_id, receipts.c.scope
            )
        )
    items = []
    for kind, receipt_id, scope, recorded_at, status in result:
        target = OutcomeTarget(plugin_id, cast(OutcomeKind, kind), receipt_id, scope)
        time = (
            recorded_at.replace(tzinfo=UTC)
            if recorded_at.tzinfo is None
            else recorded_at.astimezone(UTC)
        )
        items.append(
            {
                "kind": target.kind,
                "plugin_id": target.plugin_id,
                "receipt_id": target.receipt_id,
                "scope": target.scope,
                "recorded_at": time.isoformat(),
                "status": status,
                "error_code": OUTCOME_UNKNOWN,
            }
        )
    return items
