"""Durable activation, registry and migration evidence for host adapters."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING, Literal, cast
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.plugin_manifest import migration_paths, read_index, read_manifest
from app.core.plugin_types import (
    DEFAULT_BUDGETS,
    ActivationBusy,
    ActivationLease,
    AppliedRevision,
    CatalogDocument,
    CatalogSnapshot,
    Manifest,
    PluginStateError,
    RegistryIdentity,
    Release,
    SecurityNotice,
    SnapshotDigest,
)
from app.core.plugin_validation import (
    INDEX_BYTES,
    MANIFEST_BYTES,
    PluginValidationError,
    utc_timestamp,
)
from app.db.role_check import database_role_risk
from app.models.plugins import (
    InstalledPlugin,
    PluginActivationSlot,
    PluginAppliedRevision,
    PluginCatalogSnapshot,
    PluginOperation,
    PluginVersion,
)
from app.schemas.plugins import PluginOperationStatus

from .plugin_activation_records import (
    FAILURE_CODES,
    ActivationAdmission,
    ActivationRequest,
    AuditDetails,
    FailureCode,
    OwnedActivation,
    WorkerFailureCode,
    WorkerPublication,
    advance_receiver_epochs,
    append_audit,
    assigned,
    borrowed_worker_lease,
    candidate_evidence,
    check_request_identity,
    enrolled_plugin,
    existing_request,
    fail_corrupt_worker_marker,
    fail_worker_publication,
    finalize,
    operation_status,
    previous_evidence,
    ready_worker_operation,
    request_evidence,
    restored_pointer,
    store_release,
)
from .plugin_read_sources import check_read_source_reservation, invalidate_read_source
from .plugin_state_storage import (
    CATALOG_LOCK,
    GLOBAL_LOCK,
    SHA256,
    ActivationPointers,
    ActivePointer,
    canonical_json,
    check_id,
    database_lock,
    digest,
    receiver_owner,
    state_transaction,
    utc,
)
from .plugin_worker_ownership import FailureMarker, WorkerFailureMarker, WorkerFailureMarkers

if TYPE_CHECKING:
    from .plugin_loader import RecordedPlugin


def snapshot_from_row(row: PluginCatalogSnapshot) -> CatalogSnapshot:
    return CatalogSnapshot(
        RegistryIdentity(row.registry_identity),
        row.generation,
        SnapshotDigest(row.digest),
        utc(row.generated_at),
        utc(row.verified_at),
    )


class DatabaseCatalogStore:
    """P01 CatalogStateStore implemented with a per-origin transaction lock."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self.sessions = sessions

    async def read(self, origin: RegistryIdentity) -> tuple[CatalogSnapshot, bytes] | None:
        async with self.sessions() as session:
            row = await session.get(PluginCatalogSnapshot, origin)
            return (snapshot_from_row(row), row.raw) if row else None

    async def release_notice(
        self, origin: RegistryIdentity, plugin_id: str, version: str, archive_sha256: str
    ) -> SecurityNotice | None:
        """Boot checks consult the installed origin, including in registry-off mode."""
        async with self.sessions() as session:
            row = await session.get(PluginCatalogSnapshot, origin)
            if row is None:
                return None
            for notice in row.security_notices:
                if (notice["plugin_id"], notice["version"], notice["sha256"]) == (
                    plugin_id,
                    version,
                    archive_sha256,
                ):
                    return cast(
                        SecurityNotice,
                        {key: value for key, value in notice.items() if key != "plugin_id"},
                    )
            return None

    async def accept(
        self, snapshot: CatalogSnapshot, raw: bytes, *, previous: CatalogSnapshot | None
    ) -> None:
        baseline = await self.read(snapshot.registry)
        if (baseline[0] if baseline else None) != previous:
            raise PluginStateError("catalog_changed")
        notices = await asyncio.to_thread(checked_snapshot, snapshot, raw, baseline)
        async with state_transaction(self.sessions, CATALOG_LOCK + snapshot.registry) as session:
            row = await session.get(PluginCatalogSnapshot, snapshot.registry)
            if ((snapshot_from_row(row), row.raw) if row else None) != baseline:
                raise PluginStateError("catalog_changed")
            if row is None:
                row = PluginCatalogSnapshot(registry_identity=snapshot.registry)
                session.add(row)
            row.generation, row.digest = snapshot.generation, snapshot.digest
            row.generated_at, row.verified_at = snapshot.generated_at, snapshot.verified_at
            row.raw = raw
            row.security_notices = notices


def checked_snapshot(
    snapshot: CatalogSnapshot, raw: bytes, baseline: CatalogDocument | None
) -> list[dict]:
    previous = baseline[0] if baseline else None
    if previous is not None and (
        snapshot.generation < previous.generation
        or (snapshot.generation == previous.generation and snapshot.digest != previous.digest)
        or utc(snapshot.verified_at) < utc(previous.verified_at)
    ):
        raise PluginStateError("catalog_rollback")
    old = dict(read_index(baseline[1])) if baseline else None
    index = read_index(raw, previous=old)
    if (
        snapshot.digest != digest(raw)
        or snapshot.generation != index["generation"]
        or snapshot.generated_at != utc_timestamp(index["generated_at"])
        or (snapshot.generated_at - snapshot.verified_at).total_seconds()
        > DEFAULT_BUDGETS.snapshot_clock_skew_seconds
    ):
        raise PluginStateError("invalid_catalog_snapshot")
    return [
        {"plugin_id": entry["id"], **notice}
        for entry in index["plugins"]
        for notice in entry["security_status"]
    ]


def check_catalog_candidate(snapshot: CatalogSnapshot | None, candidate: Mapping) -> None:
    if snapshot is None or (snapshot.generation, snapshot.digest) != (
        candidate["snapshot_generation"],
        candidate["snapshot_digest"],
    ):
        raise PluginStateError("candidate_changed_refresh_consent")
    age = (datetime.now(UTC) - utc(snapshot.generated_at)).total_seconds()
    if (
        not -DEFAULT_BUDGETS.snapshot_clock_skew_seconds
        <= age
        < DEFAULT_BUDGETS.snapshot_max_age_seconds
    ):
        raise PluginStateError("catalog_not_fresh")


def release_from_catalog(raw: bytes, plugin_id: str, action: str, candidate: Mapping) -> Release:
    if len(raw) > INDEX_BYTES or digest(raw) != candidate["snapshot_digest"]:
        raise PluginStateError("invalid_catalog_snapshot")
    index = read_index(raw)
    entry = next((item for item in index["plugins"] if item["id"] == plugin_id), None)
    if entry is None or (not entry["listed"] and action == "install"):
        raise PluginStateError("candidate_unavailable")
    release = next(
        (item for item in entry["releases"] if item["version"] == candidate["version"]), None
    )
    if (
        release is None
        or (release["commit"], release["sha256"])
        != (candidate["commit"], candidate["archive_digest"])
        or not SHA256.fullmatch(candidate["manifest_digest"])
    ):
        raise PluginStateError("candidate_identity_mismatch")
    if any(
        notice["version"] == candidate["version"]
        and (notice["state"] == "revoked" or action != "enable")
        for notice in entry["security_status"]
    ):
        raise PluginStateError("candidate_unavailable")
    return release


async def validated_catalog_release(
    sessions: async_sessionmaker[AsyncSession], plugin_id: str, action: str, candidate: Mapping
) -> tuple[CatalogDocument, Release]:
    origin = candidate.get("registry")
    if origin is None:
        raise PluginStateError("verified_candidate_required")
    document = await DatabaseCatalogStore(sessions).read(origin)
    check_catalog_candidate(document[0] if document else None, candidate)
    if document is None:
        raise PluginStateError("candidate_changed_refresh_consent")
    release = await asyncio.to_thread(
        release_from_catalog, document[1], plugin_id, action, candidate
    )
    return document, release


async def verify_catalog_pin(
    session: AsyncSession, candidate: Mapping, *, validated: CatalogDocument | None = None
) -> None:
    origin = candidate.get("registry")
    if origin is None:
        return
    await database_lock(session, CATALOG_LOCK + origin)
    row = await session.get(PluginCatalogSnapshot, origin)
    check_catalog_candidate(snapshot_from_row(row) if row else None, candidate)
    # A successful refetch of identical bytes advances verified_at without changing consent.
    if validated is not None and (
        row is None or utc(row.generated_at) != validated[0].generated_at or row.raw != validated[1]
    ):
        raise PluginStateError("candidate_changed_refresh_consent")


def verified_manifest(raw: bytes, plugin_id: str, candidate: Mapping, release: Release) -> Manifest:
    if (
        type(raw) is not bytes
        or len(raw) > MANIFEST_BYTES
        or digest(raw) != candidate["manifest_digest"]
    ):
        raise PluginStateError("release_identity_mismatch")
    try:
        return read_manifest(raw, release=release, plugin_id=plugin_id)
    except PluginValidationError:
        raise PluginStateError("release_identity_mismatch") from None


async def checked_boot_version(
    session: AsyncSession, plugin_id: str, version: str, origin: str
) -> PluginVersion:
    row = await session.get(PluginVersion, (plugin_id, version))
    if row is None:
        raise PluginStateError("release_evidence_missing")
    await database_lock(session, CATALOG_LOCK + origin)
    catalog = await session.get(PluginCatalogSnapshot, origin)
    if catalog is None or any(
        (item["plugin_id"], item["version"], item["sha256"], item["state"])
        == (plugin_id, version, row.archive_sha256, "revoked")
        for item in catalog.security_notices
    ):
        raise PluginStateError("candidate_invalidated")
    rows = await session.scalars(
        select(PluginAppliedRevision).filter_by(plugin_id=plugin_id).limit(1025)
    )
    inventory: list[AppliedRevision] = [
        {
            "revision": item.revision,
            "parents": item.parents,
            "path": item.path,
            "sha256": item.sha256,
        }
        for item in rows
    ]
    try:
        resolved_revisions(
            inventory, row.migrations, row.manifest.get("migrations", {}).get("head")
        )
    except (ValueError, PluginStateError):
        raise PluginStateError("incompatible_schema") from None
    return row


class PluginStateStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], pointers: ActivationPointers):
        self.sessions, self.pointers = sessions, pointers
        self.worker_failure_markers = WorkerFailureMarkers(pointers.root)

    async def active_ids(self) -> tuple[str, ...]:
        async with self.sessions() as session:
            return tuple(
                await session.scalars(
                    select(InstalledPlugin.id)
                    .where(
                        InstalledPlugin.enabled.is_(True),
                        InstalledPlugin.state.in_(("active", "pending_restart")),
                    )
                    .order_by(InstalledPlugin.id)
                )
            )

    async def begin_boot(self, plugin_id: str, *, boot_generation: int) -> ActivationLease:
        """Commit an ordinary boot attempt before consulting files or executing plugin code."""
        check_id(plugin_id)
        async with state_transaction(self.sessions, GLOBAL_LOCK, plugin_id) as session:
            if await session.get(PluginActivationSlot, 1) is not None:
                raise ActivationBusy("activation_busy")
            plugin = await session.get(InstalledPlugin, plugin_id)
            if (
                plugin is None
                or not plugin.enabled
                or plugin.state not in {"active", "pending_restart"}
            ):
                raise PluginStateError("plugin_not_active")
            evidence_before_boot = await previous_evidence(session, plugin)
            if self.worker_failure_markers.contains(plugin_id, plugin.operation_id):
                raise PluginStateError("worker_failure_pending")
            if boot_generation <= evidence_before_boot.get("last_boot", -1):
                raise PluginStateError("stale_boot_generation")
            version = await session.get(PluginVersion, (plugin_id, plugin.current_version))
            evidence = {
                "ordinary_boot": True,
                "actor_category": "host",
                "registry": plugin.registry_identity,
                "version": plugin.current_version,
                "archive_digest": version.archive_sha256 if version else None,
                "manifest_digest": version.manifest_sha256 if version else None,
                "receiver_epochs": evidence_before_boot.get("receiver_epochs", {}),
                "last_boot": boot_generation,
            }
            operation = PluginOperation(
                id=str(uuid4()),
                plugin_id=plugin_id,
                actor="host:boot",
                action="enable",
                idempotency_key=str(boot_generation),
                request_sha256=digest(canonical_json(evidence)),
                candidate=evidence,
                before_generation=plugin.generation,
                desired_generation=plugin.generation,
                stage="starting",
                status="running",
            )
            session.add(operation)
            await session.flush()
            slot = PluginActivationSlot(
                id=1,
                operation_id=operation.id,
                candidate=evidence,
                boot_generation=boot_generation,
                fencing_token=1,
            )
            session.add(slot)
            append_audit(
                session,
                plugin_id,
                "host",
                "boot",
                "attempt",
                AuditDetails(operation=operation, old_state=plugin.state, new_state="starting"),
            )
            plugin.operation_id, plugin.state = operation.id, "starting"
            return OwnedActivation(slot, operation, plugin).lease()

    async def ready_release(self, plugin_id: str) -> RecordedPlugin | None:
        binding = await self.operator_release(plugin_id)
        return binding[1] if binding else None

    async def operator_release(
        self, plugin_id: str
    ) -> tuple[ActivationLease, RecordedPlugin] | None:
        """Read a usable release and its owner without acquiring the activation slot."""
        from .plugin_loader import RecordedPlugin

        async with self.sessions() as session:
            plugin = await session.get(InstalledPlugin, plugin_id)
            if (
                not plugin
                or not plugin.enabled
                or plugin.state != "active"
                or not plugin.current_version
                or self.worker_failure_markers.contains(plugin_id, plugin.operation_id)
            ):
                return None
            lease = await borrowed_worker_lease(session, plugin)
            if lease is None:
                return None
            if await database_role_risk(session):
                raise PluginStateError("privileged_runtime")
            version = await checked_boot_version(
                session, plugin_id, plugin.current_version, plugin.registry_identity
            )
            if self.pointers.read(plugin_id) != ActivePointer(
                plugin.generation, version.archive_sha256
            ):
                raise PluginStateError("pointer_conflict")
            return lease, RecordedPlugin(
                plugin_id,
                version.version,
                version.archive_sha256,
                version.manifest_sha256,
                cast(Manifest, version.manifest),
                plugin.generation,
                receiver_owner(plugin.registry_identity, version.publisher),
            )

    async def boot_release(self, lease: ActivationLease) -> RecordedPlugin:
        from .plugin_loader import RecordedPlugin

        async with self.fenced(lease) as (session, owned):
            if await database_role_risk(session):
                raise PluginStateError("privileged_runtime")
            target, candidate = owned.target(), owned.operation.candidate
            if owned.operation.stage != "starting" or self.pointers.read(lease.plugin_id) != target:
                raise PluginStateError("activation_not_published")
            row = await checked_boot_version(
                session, lease.plugin_id, candidate["version"], candidate["registry"]
            )
            if (row.archive_sha256, row.manifest_sha256) != (
                target.archive_sha256,
                candidate["manifest_digest"],
            ):
                raise PluginStateError("release_evidence_missing")
            # Match the registry that finish_ready will publish after re-enrollment.
            origin = owned.slot.candidate.get("registry") or owned.plugin.registry_identity
            return RecordedPlugin(
                lease.plugin_id,
                row.version,
                row.archive_sha256,
                row.manifest_sha256,
                cast(Manifest, row.manifest),
                lease.generation,
                receiver_owner(origin, row.publisher),
            )

    async def fail_worker(
        self, lease: ActivationLease, record: RecordedPlugin, code: WorkerFailureCode
    ) -> None:
        await self.apply_worker_failure(
            WorkerFailureMarker(WorkerPublication.from_record(lease, record), code)
        )

    async def apply_worker_failure(self, marker: FailureMarker) -> None:
        async with state_transaction(self.sessions, GLOBAL_LOCK, marker.plugin_id) as session:
            if isinstance(marker, WorkerFailureMarker):
                await fail_worker_publication(session, marker.publication, marker.code)
            else:
                await fail_corrupt_worker_marker(session, marker.plugin_id, marker.operation_id)

    async def record_warning(
        self,
        lease: ActivationLease,
        code: Literal["stop_failed", "drain_failed"],
        *,
        record: RecordedPlugin | None = None,
    ) -> None:
        if code not in {"stop_failed", "drain_failed"}:
            raise PluginStateError("invalid_failure_code")
        if record is not None:
            async with state_transaction(self.sessions, GLOBAL_LOCK, lease.plugin_id) as session:
                current = await ready_worker_operation(
                    session, WorkerPublication.from_record(lease, record)
                )
                if current is not None:
                    plugin, operation = current
                    append_audit(
                        session,
                        plugin.id,
                        "host",
                        "worker",
                        "warning",
                        AuditDetails(operation=operation, error_code=code),
                    )
            return
        async with self.fenced(lease) as (session, owned):
            if code == "drain_failed":
                owned.slot.candidate = {**owned.slot.candidate, "drain_failed": True}
            append_audit(
                session,
                lease.plugin_id,
                "host",
                owned.operation.action,
                "warning",
                AuditDetails(operation=owned.operation, error_code=code),
            )

    async def restore_previous(self, lease: ActivationLease, failure: FailureCode) -> bool:
        """Only the previous ready release with exactly its proven applied schema can restart."""
        if failure not in FAILURE_CODES:
            raise PluginStateError("invalid_failure_code")
        async with self.fenced(lease) as (session, owned):
            before = owned.slot.candidate.get("before_state", [])
            previous = owned.plugin.current_version
            before_pointer = owned.slot.candidate.get("before_pointer")
            if (
                owned.operation.action == "update"
                and before[:2] == ["active", True]
                and previous
                and before_pointer
            ):
                original = ActivePointer(*before_pointer)
                restored = ActivePointer(lease.generation, original.archive_sha256)
                try:
                    if self.pointers.read(lease.plugin_id) not in {
                        original,
                        restored,
                        owned.target(),
                    }:
                        raise PluginStateError("pointer_conflict")
                    row = await checked_boot_version(
                        session, lease.plugin_id, previous, owned.plugin.registry_identity
                    )
                    if row.archive_sha256 != restored.archive_sha256:
                        raise PluginStateError("release_evidence_missing")
                except PluginStateError as exc:
                    failure = cast(
                        FailureCode,
                        {
                            "incompatible_schema": "incompatible_schema",
                            "pointer_conflict": "pointer_conflict",
                        }.get(str(exc), "candidate_invalidated"),
                    )
                else:
                    self.pointers.write(lease.plugin_id, restored)
                    finalize(owned, session, failure=failure, restore=True)
                    owned.plugin.state = "pending_restart"
                    owned.operation.candidate = {
                        **owned.operation.candidate,
                        "last_boot": lease.boot_generation,
                    }
                    append_audit(
                        session,
                        lease.plugin_id,
                        "recovery",
                        "restore_previous",
                        "pending_restart",
                        AuditDetails(
                            operation=owned.operation,
                            archive_sha256=row.archive_sha256,
                            version=previous,
                            old_state="active",
                            new_state="pending_restart",
                        ),
                    )
                    await session.delete(owned.slot)
                    return True
            finalize(owned, session, failure=self.quarantine(owned, failure))
            await session.delete(owned.slot)
            return False

    async def replay(self, request: ActivationRequest) -> PluginOperationStatus | None:
        """Poll an exact replay before resolving a possibly expired consent handle.

        The host fingerprints the whole request, including the opaque handle,
        before resolution. A fresh operation still requires a verified candidate.
        """
        check_request_identity(request)
        evidence = candidate_evidence(request) if request.candidate is not None else None
        async with self.sessions() as session:
            operation = await existing_request(session, request, evidence)
            return operation_status(operation) if operation else None

    async def admit(
        self, request: ActivationRequest, *, boot_generation: int, core_repair: bool = False
    ) -> ActivationAdmission:
        evidence = candidate_evidence(request)
        if boot_generation < 0:
            raise PluginStateError("invalid_boot_generation")
        async with self.sessions() as session:
            existing = await existing_request(session, request, evidence)
            if existing is not None:
                return ActivationAdmission(operation_status(existing), None)
        validated = None
        if request.candidate is not None:
            validated, _ = await validated_catalog_release(
                self.sessions, request.plugin_id, request.action, evidence
            )
        async with state_transaction(self.sessions, GLOBAL_LOCK, request.plugin_id) as session:
            existing = await existing_request(session, request, evidence)
            if existing is not None:
                return ActivationAdmission(operation_status(existing), None)
            if await session.get(PluginActivationSlot, 1) is not None:
                raise ActivationBusy("activation_busy")
            await verify_catalog_pin(session, evidence, validated=validated)
            plugin = await enrolled_plugin(session, request)
            previous = await previous_evidence(session, plugin)
            if epochs := previous.get("receiver_epochs"):
                evidence["receiver_epochs"] = epochs
            if core_repair:
                if request.action not in {"disable", "remove"} or request.actor != "local-cli":
                    raise PluginStateError("invalid_repair")
                boot_generation = max(boot_generation, previous.get("last_boot", 0))
            if "last_boot" in previous:
                if boot_generation < previous["last_boot"]:
                    raise PluginStateError("stale_boot_generation")
                evidence["last_boot"] = previous["last_boot"]
            before_state = [plugin.state, plugin.enabled, plugin.desired_version, plugin.error_code]
            old_state, generation = plugin.state, plugin.generation + 1
            before = self.pointers.read(plugin.id)
            if before is not None and before.generation != plugin.generation:
                # Only explicit core repair can supersede a pointer from a newer backup.
                if (
                    plugin.state != "failed"
                    or plugin.enabled
                    or request.action not in {"disable", "remove"}
                ):
                    raise PluginStateError("pointer_conflict")
                generation = max(plugin.generation, before.generation) + 1
                if generation >= 2**63:
                    raise PluginStateError("pointer_conflict")
            if request.action in {"disable", "remove"} and request.candidate is not None:
                raise PluginStateError("unexpected_candidate")
            operation = PluginOperation(
                id=str(uuid4()),
                plugin_id=plugin.id,
                actor=digest(request.actor.encode()),
                action=request.action,
                idempotency_key=digest(request.key.encode()),
                request_sha256=request.request_digest,
                candidate=evidence,
                before_generation=plugin.generation,
                desired_generation=generation,
                stage="staged",
                status="running",
            )
            session.add(operation)
            await session.flush()
            await invalidate_read_source(session, plugin.id, actor=request.actor_category)
            plugin.state, plugin.generation, plugin.operation_id = (
                "staged",
                generation,
                operation.id,
            )
            plugin.error_code = None
            plugin.desired_version = (
                request.candidate.version
                if request.candidate
                else (plugin.current_version if request.action == "disable" else None)
            )
            slot = PluginActivationSlot(
                id=1,
                operation_id=operation.id,
                candidate={
                    **evidence,
                    **({"configuration_pending": True} if request.prepare_configuration else {}),
                    "before_state": before_state,
                    "before_pointer": (
                        [before.generation, before.archive_sha256] if before else None
                    ),
                },
                boot_generation=boot_generation,
                fencing_token=1,
            )
            session.add(slot)
            append_audit(
                session,
                plugin.id,
                request.actor_category,
                request.action,
                "attempt",
                AuditDetails(operation=operation, old_state=old_state, new_state="staged"),
            )
            return ActivationAdmission(
                operation_status(operation), OwnedActivation(slot, operation, plugin).lease()
            )

    @asynccontextmanager
    async def fenced(
        self, lease: ActivationLease
    ) -> AsyncIterator[tuple[AsyncSession, OwnedActivation]]:
        """Hold the transaction locks through a fenced write or pointer replacement."""
        async with state_transaction(self.sessions, GLOBAL_LOCK, lease.plugin_id) as session:
            slot = await session.get(PluginActivationSlot, 1)
            if slot is None or slot.operation_id != lease.operation_id:
                raise PluginStateError("stale_activation_owner")
            owned = await assigned(session, slot)
            if owned.lease() != lease:
                raise PluginStateError("stale_activation_owner")
            yield session, owned

    async def recover(
        self, *, boot_generation: int, check_worker: Callable[[str], None] | None = None
    ) -> ActivationLease | None:
        """Claim an older boot once. An interrupted plugin start is quarantined."""
        async with state_transaction(self.sessions, GLOBAL_LOCK) as session:
            slot = await session.get(PluginActivationSlot, 1)
            if slot is None:
                return None
            if boot_generation <= slot.boot_generation:
                raise PluginStateError("activation_busy")
            operation = await session.get(PluginOperation, slot.operation_id)
            if operation is None:
                raise PluginStateError("activation_owner_missing")
            await database_lock(session, operation.plugin_id)
            if check_worker is not None:
                check_worker(operation.plugin_id)
            owned = await assigned(session, slot)
            slot.boot_generation, slot.fencing_token = boot_generation, slot.fencing_token + 1
            if operation.stage == "staged" and not slot.candidate.get("drain_failed"):
                try:
                    cancelled = self.pointers.read(owned.plugin.id) == restored_pointer(owned)
                except PluginStateError:
                    finalize(owned, session, failure="pointer_conflict")
                    await session.delete(slot)
                    return None
                if cancelled:
                    finalize(owned, session, failure="cancelled", restore=True)
                    await session.delete(slot)
                    return None
            if operation.stage == "starting" and operation.action not in {"disable", "remove"}:
                finalize(owned, session, failure=self.quarantine(owned, "interrupted_start"))
                await session.delete(slot)
                return None
            return owned.lease()

    async def mark_migrating(self, lease: ActivationLease) -> None:
        async with self.fenced(lease) as (session, owned):
            await verify_catalog_pin(session, owned.operation.candidate)
            if owned.slot.candidate.get("configuration_pending"):
                raise PluginStateError("candidate_configuration_pending")
            if owned.operation.stage != "staged" or owned.target().archive_sha256 is None:
                raise PluginStateError("invalid_activation_stage")
            owned.stage("migrating")

    async def mark_pending_restart(
        self, lease: ActivationLease, *, resolved_graph: Sequence[AppliedRevision] = ()
    ) -> None:
        async with self.fenced(lease) as (session, owned):
            await verify_catalog_pin(session, owned.operation.candidate)
            target = owned.target()
            if owned.operation.stage not in {"staged", "migrating"}:
                raise PluginStateError("invalid_activation_stage")
            if target.archive_sha256 is not None:
                version = await session.get(
                    PluginVersion, (lease.plugin_id, owned.plugin.desired_version)
                )
                if (
                    version is None
                    or version.archive_sha256 != target.archive_sha256
                    or (version.manifest_sha256 != owned.slot.candidate["manifest_digest"])
                ):
                    raise PluginStateError("release_evidence_missing")
                await verify_applied_graph(
                    session,
                    lease.plugin_id,
                    resolved_graph,
                    files=version.migrations,
                    head=version.manifest.get("migrations", {}).get("head"),
                )
            elif resolved_graph:
                raise PluginStateError("unexpected_migration_graph")
            owned.stage("pending_restart")
            owned.slot.candidate = {
                **owned.slot.candidate,
                "restart_boot_generation": lease.boot_generation,
            }

    async def publish_pointer(self, lease: ActivationLease) -> None:
        """Repeat safely when the process exits after rename and before its next DB write."""
        async with self.fenced(lease) as (session, owned):
            await verify_catalog_pin(session, owned.operation.candidate)
            if owned.operation.stage != "pending_restart":
                raise PluginStateError("invalid_activation_stage")
            target, current = owned.target(), self.pointers.read(lease.plugin_id)
            if current == target:
                return
            before = owned.slot.candidate["before_pointer"]
            expected = ActivePointer(*before) if before else None
            if current != expected:
                raise PluginStateError("pointer_conflict")
            self.pointers.write(lease.plugin_id, target)

    async def begin_start(self, lease: ActivationLease) -> ActivePointer:
        async with self.fenced(lease) as (session, owned):
            await verify_catalog_pin(session, owned.operation.candidate)
            target = owned.target()
            if (
                owned.operation.stage != "pending_restart"
                or self.pointers.read(lease.plugin_id) != target
            ):
                raise PluginStateError("activation_not_published")
            if lease.boot_generation <= owned.slot.candidate["restart_boot_generation"]:
                raise PluginStateError("activation_restart_required")
            owned.stage("starting")
            return target

    async def finish_ready(
        self,
        lease: ActivationLease,
        ready: ActivePointer,
        *,
        publish: Callable[[], None] | None = None,
    ) -> None:
        async with self.fenced(lease) as (session, owned):
            candidate = owned.operation.candidate
            if candidate.get("ordinary_boot"):
                await checked_boot_version(
                    session, lease.plugin_id, candidate["version"], candidate["registry"]
                )
            else:
                await verify_catalog_pin(session, candidate)
            if owned.operation.stage != "starting" or (
                ready != owned.target() or self.pointers.read(lease.plugin_id) != ready
            ):
                raise PluginStateError("activation_not_ready")
            await advance_receiver_epochs(session, owned)
            if origin := owned.slot.candidate.get("registry"):
                owned.plugin.registry_identity = origin
            owned.operation.candidate = {
                **owned.operation.candidate,
                "last_boot": lease.boot_generation,
            }
            finalize(owned, session)
            await session.delete(owned.slot)
            if publish is not None:
                # Publication failure rolls back the operation and its attempt marker.
                await session.flush()
                publish()

    async def finish_failure(self, lease: ActivationLease, failure: FailureCode) -> None:
        if failure not in FAILURE_CODES:
            raise PluginStateError("invalid_failure_code")
        async with self.fenced(lease) as (session, owned):
            restore = owned.operation.stage == "staged" and (
                failure == "cancelled"
                or failure == "configuration_unavailable"
                and owned.slot.candidate.get("configuration_pending") is True
            )
            if restore:
                try:
                    self.restore_unpromoted(owned)
                except PluginStateError:
                    failure, restore = "pointer_conflict", False
            else:
                failure = self.quarantine(owned, failure)
            finalize(owned, session, failure=failure, restore=restore)
            await session.delete(owned.slot)

    def restore_unpromoted(self, owned: OwnedActivation) -> None:
        before = owned.slot.candidate["before_pointer"]
        expected = ActivePointer(*before) if before else None
        current = self.pointers.read(owned.plugin.id)
        restored = restored_pointer(owned)
        if current == restored:
            return
        if current != expected:
            raise PluginStateError("pointer_conflict")
        self.pointers.write(owned.plugin.id, restored)

    def quarantine(self, owned: OwnedActivation, failure: FailureCode) -> FailureCode:
        """Never overwrite a newer pointer. Database quarantine still releases this owner."""
        try:
            current = self.pointers.read(owned.plugin.id)
            if current is not None and current.generation > owned.operation.desired_generation:
                return "pointer_conflict"
            self.pointers.write(
                owned.plugin.id, ActivePointer(owned.operation.desired_generation, None)
            )
        except PluginStateError:
            return "pointer_conflict"
        return failure

    async def status(
        self, operation_id: str, *, actor: str | None = None
    ) -> PluginOperationStatus | None:
        async with self.sessions() as session:
            row = await session.get(PluginOperation, operation_id)
            if row is None or (actor is not None and row.actor != digest(actor.encode())):
                return None
            return operation_status(row)

    async def record_release(
        self,
        lease: ActivationLease,
        release: Release,
        manifest_bytes: bytes,
        *,
        checker_version: str,
    ) -> None:
        async with self.sessions() as session:
            operation = await session.get(PluginOperation, lease.operation_id)
            if operation is None or operation.plugin_id != lease.plugin_id:
                raise PluginStateError("stale_activation_owner")
            candidate = request_evidence(operation.candidate)
            action = operation.action
        validated, expected = await validated_catalog_release(
            self.sessions, lease.plugin_id, action, candidate
        )
        if release != expected:
            raise PluginStateError("release_identity_mismatch")
        manifest = await asyncio.to_thread(
            verified_manifest, manifest_bytes, lease.plugin_id, candidate, expected
        )
        async with self.fenced(lease) as (session, owned):
            if request_evidence(owned.operation.candidate) != candidate:
                raise PluginStateError("stale_activation_owner")
            await verify_catalog_pin(session, candidate, validated=validated)
            if owned.operation.stage not in {"staged", "migrating"}:
                raise PluginStateError("invalid_activation_stage")
            await check_read_source_reservation(session, lease.plugin_id, manifest)
            await store_release(session, owned, expected, manifest, checker_version)


def resolved_revisions(
    inventory: Sequence[AppliedRevision], files: Sequence[Mapping], head: str | None
) -> dict[str, AppliedRevision]:
    """Bind the helper's bounded, resolved DAG to the exact consented release files."""
    if len(inventory) > 1024 or len(files) > 1024:
        raise PluginStateError("migration_limit")
    if len(inventory) != len(files):
        raise PluginStateError("applied_graph_incomplete")
    nodes: dict[str, AppliedRevision] = {}
    parents = set()
    paths = []
    graph = TopologicalSorter[str]()
    for item in inventory:
        if not isinstance(item, dict) or item.keys() != {"revision", "parents", "path", "sha256"}:
            raise PluginStateError("invalid_resolved_revision")
        revision, previous = item["revision"], item["parents"]
        if (
            not isinstance(previous, list)
            or len(previous) > 8
            or not all(
                isinstance(r, str) and re.fullmatch(r"[A-Za-z0-9_]{1,32}", r)
                for r in (revision, *previous)
            )
            or len(set(previous)) != len(previous)
            or revision in nodes
            or not isinstance(item["path"], str)
            or not isinstance(item["sha256"], str)
        ):
            raise PluginStateError("invalid_resolved_revision")
        nodes[revision] = item
        paths.append({"path": item["path"], "sha256": item["sha256"]})
        parents.update(previous)
        graph.add(revision, *previous)
    if migration_paths(paths) != migration_paths(files):
        raise PluginStateError("migration_inventory_mismatch")
    if parents - nodes.keys() or nodes.keys() - parents != ({head} if head is not None else set()):
        raise PluginStateError("migration_graph_mismatch")
    try:
        return {revision: nodes[revision] for revision in graph.static_order()}
    except CycleError:
        raise PluginStateError("migration_cycle") from None


async def verify_applied_graph(
    session: AsyncSession,
    plugin_id: str,
    inventory: Sequence[AppliedRevision],
    *,
    files: Sequence[Mapping],
    head: str | None,
    complete: bool = True,
) -> tuple[AppliedRevision, ...]:
    """Compare helper-resolved history with the release inventory and immutable ledger."""
    revisions = resolved_revisions(inventory, files, head)
    rows = await session.scalars(
        select(PluginAppliedRevision).filter_by(plugin_id=plugin_id).limit(len(revisions) + 1)
    )
    applied = {row.revision: row for row in rows}
    for revision, row in applied.items():
        item = revisions.get(revision)
        if (
            item is None
            or (row.parents, row.path, row.sha256)
            != (item["parents"], item["path"], item["sha256"])
            or set(row.parents) - applied.keys()
        ):
            raise PluginStateError("applied_graph_changed")
    pending = tuple(item for revision, item in revisions.items() if revision not in applied)
    if complete and pending:
        raise PluginStateError("applied_graph_incomplete")
    return pending
