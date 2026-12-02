"""Admission, ownership, audit and version records for durable plugin operations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, cast
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugin_types import (
    ActivationLease,
    CandidateIdentity,
    Manifest,
    PluginState,
    PluginStateError,
    Release,
)
from app.core.plugin_versions import PluginVersion as SemVer
from app.models.plugins import (
    InstalledPlugin,
    PluginActivationSlot,
    PluginAudit,
    PluginOperation,
    PluginVersion,
)
from app.schemas.plugins import PluginOperationStatus

from .plugin_state_storage import SHA256, ActivePointer, check_id, digest, utc

if TYPE_CHECKING:
    from .plugin_loader import RecordedPlugin


type ActivationAction = Literal["install", "update", "enable", "disable", "remove"]
type ActorCategory = Literal["operator", "cli", "host", "recovery"]
type WorkerFailureCode = Literal[
    "worker_crashed", "worker_timeout", "worker_limit", "worker_protocol", "worker_start_failed"
]
WORKER_FAILURE_CODES = frozenset(
    {"worker_crashed", "worker_timeout", "worker_limit", "worker_protocol", "worker_start_failed"}
)

type FailureCode = (
    WorkerFailureCode
    | Literal[
        "cancelled",
        "migration_failed",
        "promotion_failed",
        "restart_failed",
        "retirement_failed",
        "privileged_runtime",
        "startup_failed",
        "incompatible_schema",
        "configuration_unavailable",
        "candidate_invalidated",
        "interrupted_start",
        "pointer_conflict",
    ]
)

FAILURE_CODES = WORKER_FAILURE_CODES | frozenset(
    {
        "cancelled",
        "migration_failed",
        "promotion_failed",
        "restart_failed",
        "retirement_failed",
        "privileged_runtime",
        "startup_failed",
        "incompatible_schema",
        "configuration_unavailable",
        "candidate_invalidated",
        "interrupted_start",
        "pointer_conflict",
    }
)


@dataclass(frozen=True)
class ActivationRequest:
    plugin_id: str
    action: ActivationAction
    actor: str
    actor_category: ActorCategory
    key: str
    request_digest: str
    candidate: CandidateIdentity | None = None
    reenroll: bool = False
    prepare_configuration: bool = False


@dataclass(frozen=True)
class ActivationAdmission:
    operation: PluginOperationStatus
    lease: ActivationLease | None


def operation_status(row: PluginOperation) -> PluginOperationStatus:
    return {
        "id": row.id,
        "plugin_id": row.plugin_id,
        "action": row.action,
        "stage": row.stage,
        "status": row.status,
        "desired_generation": row.desired_generation,
        "error_code": row.error_code,
        "created_at": utc(row.created_at).isoformat(),
        "finished_at": utc(row.finished_at).isoformat() if row.finished_at else None,
    }


@dataclass(frozen=True)
class AuditDetails:
    operation: PluginOperation | None = None
    old_state: PluginState | None = None
    new_state: PluginState | None = None
    error_code: str | None = None
    changed_keys: Sequence[str] = ()
    id: str | None = None
    archive_sha256: str | None = None
    version: str | None = None
    grant_sha256: str | None = None


def append_audit(
    session: AsyncSession,
    plugin_id: str | None,
    actor_category: ActorCategory,
    action: str,
    result: str,
    details: AuditDetails,
) -> str:
    operation = details.operation
    candidate = operation.candidate if operation else {}
    audit_id = details.id or str(uuid4())
    session.add(
        PluginAudit(
            id=audit_id,
            plugin_id=plugin_id,
            operation_id=operation.id if operation else None,
            actor_category=actor_category,
            action=action,
            result=result,
            version=details.version or candidate.get("version"),
            archive_sha256=details.archive_sha256 or candidate.get("archive_digest"),
            grant_sha256=details.grant_sha256,
            old_state=details.old_state,
            new_state=details.new_state,
            error_code=details.error_code,
            changed_keys=sorted(set(details.changed_keys)),
        )
    )
    return audit_id


def check_request_identity(request: ActivationRequest) -> None:
    check_id(request.plugin_id)
    if (
        not 1 <= len(request.actor) <= 128
        or not 1 <= len(request.key) <= 128
        or not SHA256.fullmatch(request.request_digest)
    ):
        raise PluginStateError("invalid_request_identity")


def candidate_evidence(request: ActivationRequest) -> dict:
    check_request_identity(request)
    evidence = {"reenroll": request.reenroll, "actor_category": request.actor_category}
    candidate = request.candidate
    if candidate is None:
        if request.action in {"install", "update", "enable"}:
            raise PluginStateError("verified_candidate_required")
        return evidence
    if candidate.actor != request.actor or candidate.plugin_id != request.plugin_id:
        raise PluginStateError("candidate_identity_mismatch")
    return {
        **evidence,
        "registry": candidate.registry,
        "session_hash": candidate.session_hash,
        "snapshot_generation": candidate.snapshot_generation,
        "snapshot_digest": candidate.snapshot_digest,
        "version": candidate.version,
        "commit": candidate.commit,
        "archive_digest": candidate.archive_digest,
        "manifest_digest": candidate.manifest_digest,
    }


async def existing_request(
    session: AsyncSession, request: ActivationRequest, evidence: dict | None
) -> PluginOperation | None:
    operation = await session.scalar(
        select(PluginOperation).filter_by(
            actor=digest(request.actor.encode()),
            action=request.action,
            plugin_id=request.plugin_id,
            idempotency_key=digest(request.key.encode()),
        )
    )
    if operation and (
        operation.request_sha256 != request.request_digest
        or (evidence is not None and request_evidence(operation.candidate) != evidence)
    ):
        raise PluginStateError("idempotency_conflict")
    return operation


@dataclass
class OwnedActivation:
    slot: PluginActivationSlot
    operation: PluginOperation
    plugin: InstalledPlugin

    def lease(self) -> ActivationLease:
        return ActivationLease(
            self.operation.id,
            self.plugin.id,
            self.operation.desired_generation,
            self.slot.boot_generation,
            self.slot.fencing_token,
        )

    def stage(self, stage: Literal["migrating", "pending_restart", "starting"]) -> None:
        self.operation.stage, self.plugin.state = stage, stage

    def target(self) -> ActivePointer:
        archive = self.slot.candidate.get("archive_digest")
        return ActivePointer(self.operation.desired_generation, archive)


async def assigned(session: AsyncSession, slot: PluginActivationSlot) -> OwnedActivation:
    operation = await session.get(PluginOperation, slot.operation_id)
    evidence = {
        key: value
        for key, value in slot.candidate.items()
        if key
        not in {
            "before_pointer",
            "before_state",
            "restart_boot_generation",
            "drain_failed",
            "configuration_pending",
        }
    }
    if operation is None or operation.status != "running" or operation.candidate != evidence:
        raise PluginStateError("activation_owner_missing")
    plugin = await session.get(InstalledPlugin, operation.plugin_id)
    if (
        plugin is None
        or plugin.operation_id != operation.id
        or plugin.generation != operation.desired_generation
    ):
        raise PluginStateError("activation_owner_missing")
    return OwnedActivation(slot, operation, plugin)


async def borrowed_worker_lease(
    session: AsyncSession, plugin: InstalledPlugin
) -> ActivationLease | None:
    if plugin.operation_id is None:
        return None
    operation = await session.get(PluginOperation, plugin.operation_id)
    boot = operation.candidate.get("last_boot") if operation else None
    if (
        operation is None
        or operation.plugin_id != plugin.id
        or operation.status != "succeeded"
        or type(boot) is not int
    ):
        return None
    # Zero is reserved for a local command with no durable activation or failure authority.
    return ActivationLease(operation.id, plugin.id, plugin.generation, boot, 0)


@dataclass(frozen=True)
class WorkerPublication:
    lease: ActivationLease
    version: str
    archive_digest: str
    manifest_digest: str

    @classmethod
    def from_record(cls, lease: ActivationLease, record: RecordedPlugin) -> WorkerPublication:
        if (record.plugin_id, record.generation) != (lease.plugin_id, lease.generation):
            raise PluginStateError("stale_activation_owner")
        return cls(lease, record.version, record.archive_sha256, record.manifest_sha256)


async def ready_worker_operation(
    session: AsyncSession, publication: WorkerPublication
) -> tuple[InstalledPlugin, PluginOperation] | None:
    lease = publication.lease
    if lease.fencing_token == 0:
        return None
    plugin = await session.get(InstalledPlugin, lease.plugin_id)
    if (
        plugin is None
        or not plugin.enabled
        or plugin.state != "active"
        or plugin.operation_id != lease.operation_id
        or (plugin.generation, plugin.current_version) != (lease.generation, publication.version)
    ):
        return None
    operation = await session.get(PluginOperation, lease.operation_id)
    version = await session.get(PluginVersion, (plugin.id, publication.version))
    if (
        operation is None
        or operation.plugin_id != plugin.id
        or operation.status != "succeeded"
        or operation.candidate.get("last_boot") != lease.boot_generation
        or version is None
        or (version.archive_sha256, version.manifest_sha256)
        != (publication.archive_digest, publication.manifest_digest)
    ):
        return None
    return plugin, operation


async def fail_worker_publication(
    session: AsyncSession, publication: WorkerPublication, code: WorkerFailureCode
) -> None:
    current = await ready_worker_operation(session, publication)
    if current is None:
        return
    plugin, operation = current
    mark_worker_failed(session, plugin, operation, code)


async def fail_corrupt_worker_marker(
    session: AsyncSession, plugin_id: str, operation_id: str
) -> None:
    """Use only the filename identity for a corrupt failure marker.

    The contents are untrustworthy. The file lives in the private state directory and
    can only deny boot for the active publication with that operation ID.
    """
    plugin = await session.get(InstalledPlugin, plugin_id)
    if (
        plugin is None
        or not plugin.enabled
        or plugin.state != "active"
        or plugin.operation_id != operation_id
    ):
        return
    operation = await session.get(PluginOperation, operation_id)
    if operation is not None and operation.plugin_id != plugin_id:
        operation = None
    mark_worker_failed(session, plugin, operation, "worker_crashed")


def mark_worker_failed(
    session: AsyncSession,
    plugin: InstalledPlugin,
    operation: PluginOperation | None,
    code: WorkerFailureCode,
) -> None:
    plugin.state, plugin.enabled, plugin.error_code = "failed", False, code
    append_audit(
        session,
        plugin.id,
        "host",
        "worker",
        "failed",
        AuditDetails(operation=operation, old_state="active", new_state="failed", error_code=code),
    )


def finalize(
    owned: OwnedActivation,
    session: AsyncSession,
    *,
    failure: FailureCode | None = None,
    restore: bool = False,
) -> None:
    plugin, operation = owned.plugin, owned.operation
    old_state = plugin.state
    if failure:
        if restore:
            before = owned.slot.candidate["before_state"]
            plugin.state, plugin.enabled, plugin.desired_version, plugin.error_code = before
        else:
            plugin.state, plugin.enabled = "failed", False
        operation.status = "cancelled" if failure == "cancelled" else "failed"
    else:
        if operation.action == "remove":
            plugin.state, plugin.current_version = "removed", None
        elif operation.action == "disable":
            plugin.state = "disabled"
        else:
            plugin.state, plugin.current_version = "active", operation.candidate["version"]
        plugin.enabled = plugin.state == "active"
        operation.status = "succeeded"
    if not restore:
        plugin.error_code = failure
    operation.error_code = failure
    operation.stage = operation.status
    operation.finished_at = datetime.now(UTC)
    append_audit(
        session,
        plugin.id,
        cast(ActorCategory, operation.candidate["actor_category"]),
        "boot" if operation.candidate.get("ordinary_boot") else operation.action,
        operation.status,
        AuditDetails(
            operation=operation, old_state=old_state, new_state=plugin.state, error_code=failure
        ),
    )


async def enrolled_plugin(session: AsyncSession, request: ActivationRequest) -> InstalledPlugin:
    plugin = await session.get(InstalledPlugin, request.plugin_id)
    candidate = request.candidate
    if plugin is None:
        if candidate is None or request.action != "install":
            raise PluginStateError("plugin_not_installed")
        plugin = InstalledPlugin(
            id=request.plugin_id, registry_identity=candidate.registry, state="removed"
        )
        session.add(plugin)
        await session.flush()
    if candidate is not None and plugin.registry_identity != candidate.registry:
        if not request.reenroll or request.action not in {"install", "update"}:
            raise PluginStateError("origin_reenrollment_required")
    check_installed_release(plugin, request)
    return plugin


def check_installed_release(plugin: InstalledPlugin, request: ActivationRequest) -> None:
    action, candidate = request.action, request.candidate
    current = plugin.current_version
    if plugin.state == "removed" and action != "install":
        raise PluginStateError("plugin_not_installed")
    if action in {"update", "enable"} and current is None:
        raise PluginStateError("plugin_not_installed")
    if action == "install" and current is not None:
        raise PluginStateError("plugin_already_installed")
    if action == "enable" and (candidate is None or candidate.version != current):
        raise PluginStateError("enable_requires_installed_release")
    if action == "update" and candidate is not None and current is not None:
        if SemVer.parse(candidate.version) <= SemVer.parse(current):
            raise PluginStateError("update_requires_newer_release")


def request_evidence(candidate: Mapping) -> dict:
    return {
        key: value
        for key, value in candidate.items()
        if key not in {"receiver_epochs", "last_boot"}
    }


async def previous_evidence(session: AsyncSession, plugin: InstalledPlugin) -> dict:
    if plugin.operation_id is None:
        return {}
    previous = await session.get(PluginOperation, plugin.operation_id)
    return previous.candidate if previous else {}


async def receiver_epochs(session: AsyncSession, plugin: InstalledPlugin) -> dict[str, str]:
    return (await previous_evidence(session, plugin)).get("receiver_epochs", {})


def restored_pointer(owned: OwnedActivation) -> ActivePointer:
    before = owned.slot.candidate["before_pointer"]
    return ActivePointer(owned.operation.desired_generation, before[1] if before else None)


def receiver_descriptor_identity(origin: str, version: PluginVersion, descriptor: Mapping) -> tuple:
    return (origin, version.publisher["owner_id"], version.publisher["repository_id"], descriptor)


def receiver_epoch(version: PluginVersion, epochs: Mapping[str, str], handler: str) -> str:
    return epochs.get(handler, str(version.directory_generation))


async def advance_receiver_epochs(session: AsyncSession, owned: OwnedActivation) -> None:
    operation, plugin = owned.operation, owned.plugin
    if operation.action == "disable":
        return
    epochs = {}
    if operation.action != "remove":
        target = await session.get(PluginVersion, (plugin.id, operation.candidate["version"]))
        before = (
            await session.get(PluginVersion, (plugin.id, plugin.current_version))
            if plugin.current_version
            else None
        )
        if target is None:
            raise PluginStateError("release_evidence_missing")
        old = (
            {item["handler"]: item for item in before.manifest.get("public_receivers", [])}
            if before
            else {}
        )
        for descriptor in target.manifest.get("public_receivers", []):
            handler = descriptor["handler"]
            unchanged = (
                before is not None
                and handler in old
                and (
                    receiver_descriptor_identity(plugin.registry_identity, before, old[handler])
                    == receiver_descriptor_identity(
                        operation.candidate["registry"], target, descriptor
                    )
                )
            )
            epochs[handler] = (
                receiver_epoch(before, operation.candidate.get("receiver_epochs", {}), handler)
                if unchanged and before is not None
                else str(operation.desired_generation)
            )
    operation.candidate = {**operation.candidate, "receiver_epochs": epochs}


async def store_release(
    session: AsyncSession,
    owned: OwnedActivation,
    release: Release,
    manifest: Manifest,
    checker_version: str,
) -> None:
    version = release["version"]
    previous = owned.plugin.current_version
    fields = dict(
        repository=release["publisher"]["repository"],
        tag=release["tag"],
        commit=release["commit"],
        archive_sha256=release["sha256"],
        manifest_sha256=owned.slot.candidate["manifest_digest"],
        migrations=[dict(item) for item in release["migrations"]],
        publisher=dict(release["publisher"]),
        manifest=manifest,
    )
    existing = await session.get(PluginVersion, (owned.plugin.id, version))
    if existing is not None:
        if any(getattr(existing, name) != value for name, value in fields.items()):
            raise PluginStateError("release_evidence_changed")
        return
    session.add(
        PluginVersion(
            plugin_id=owned.plugin.id,
            version=version,
            directory_generation=owned.plugin.generation,
            previous_version=previous,
            checker_version=checker_version,
            **fields,
        )
    )
