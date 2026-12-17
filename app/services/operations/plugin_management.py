"""Operator workflows over the verified catalog and durable activation authority."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from inspect import isawaitable
from json import JSONDecodeError
from typing import Literal, cast

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.plugin_manifest import (
    CHECKER_VERSION,
    check_shape,
    configuration_requirements,
    schema_document,
)
from app.core.plugin_release_changes import ReleaseChanges, release_changes
from app.core.plugin_types import (
    DEFAULT_BUDGETS,
    CandidateHandle,
    CandidateIdentity,
    Manifest,
    Publisher,
    RegistryIdentity,
)
from app.core.plugin_validation import PluginValidationError, bounded_value, validate_schema
from app.models.plugins import InstalledPlugin, PluginCatalogSnapshot, PluginVersion
from app.schemas.plugins import DevelopmentStatus, PluginOperationStatus, PluginStatus

from .plugin_activation_records import ActivationAction, ActivationRequest
from .plugin_catalog import await_worker
from .plugin_install import PluginPreflight, Preview, PreviewMaterial
from .plugin_lifecycle import PluginLifecycle
from .plugin_read_sources import (
    PluginReadSources,
    ReadSourceBinding,
    ReadSourceRevision,
    ReadSourceView,
)
from .plugin_sending import PluginSending
from .plugin_settings import (
    CandidateConfiguration,
    CandidateSetup,
    ReceiverGrants,
    SecretWrite,
    latest_grant_decision,
    matching_epoch,
    receiver_grant,
    receiver_owner,
)
from .plugin_state import DatabaseCatalogStore
from .plugin_state_storage import canonical_json, check_id, digest


class ManagementError(ValueError):
    """A public, host-owned category."""


@dataclass(frozen=True)
class ReceiverDeployment:
    endpoint: str | None = None
    handler_enabled: bool = False
    ingress_verified: bool = False
    last_ingress_check: datetime | None = None
    effective_max_body_bytes: int | None = None
    effective_requests_per_minute: int | None = None


@dataclass(frozen=True)
class ManagementPolicy:
    host_version: str
    prereleases: bool = False
    receiver_owners: Callable[[], Mapping[str, str]] = dict
    receiver_deployment: Callable[
        [str, str], ReceiverDeployment | Awaitable[ReceiverDeployment]
    ] = lambda owner, handler: ReceiverDeployment()


@dataclass(frozen=True)
class ConfigurationTarget:
    target: str | CandidateSetup
    manifest: Manifest | None


class PluginManagement:
    def __init__(
        self,
        preflight: PluginPreflight,
        lifecycle: PluginLifecycle,
        policy: ManagementPolicy,
        *,
        grants: ReceiverGrants | None = None,
        sending: PluginSending | None = None,
    ):
        self.preflight, self.lifecycle, self.policy = preflight, lifecycle, policy
        self.grants, self.sending = grants, sending
        self.state, self.config = lifecycle.state, lifecycle.configuration
        self.read_sources = PluginReadSources(self.state.sessions, self.config.secret_root)
        self.development_status: Callable[[bool], Awaitable[DevelopmentStatus | None]] | None = None
        self.source_status: Callable[[str], Awaitable[Literal["off", "ok"] | None]] | None = None
        self.supported: Callable[[str], Awaitable[bool]] | None = None
        self.request_restart: Callable[[str, str], Awaitable[None]] | None = None
        self._key = secrets.token_bytes(32)
        self._clicks: dict[
            tuple[str, str, str, str], tuple[str, asyncio.Task[PluginOperationStatus]]
        ] = {}

    async def installed(self) -> list[PluginStatus]:
        async with self.state.sessions() as db:
            rows = await db.scalars(select(InstalledPlugin).order_by(InstalledPlugin.id))
            plugins = [dict_status(row) for row in rows]
        if self.source_status is not None:
            for plugin in plugins:
                if plugin["state"] == "active":
                    try:
                        status = await self.source_status(plugin["id"])
                    except Exception:
                        # Availability is optional. A failing callback cannot hide the durable
                        # installation or the operator actions needed to recover it.
                        continue
                    if status is not None:
                        plugin["source_status"] = status
        return plugins

    async def catalog(self, *, refresh: bool = False) -> dict:
        catalog = self.preflight.catalog
        last_origin = None
        if catalog.mode == "off" and not refresh:
            async with self.state.sessions() as db:
                last_origin = await db.scalar(
                    select(PluginCatalogSnapshot.registry_identity)
                    .order_by(
                        PluginCatalogSnapshot.verified_at.desc(),
                        PluginCatalogSnapshot.registry_identity,
                    )
                    .limit(1)
                )
        view = (
            await catalog.refresh()
            if refresh
            else await catalog.cached(
                retained_origin=RegistryIdentity(last_origin) if last_origin else None
            )
        )
        if view is None:
            return {
                "mode": catalog.mode,
                "registry_identity": None if catalog.mode == "off" else catalog.origin,
                "snapshot": None,
                "plugins": [],
            }
        age = (catalog.clock() - view.snapshot.generated_at).total_seconds()
        return {
            "mode": catalog.mode,
            "registry_identity": view.snapshot.registry,
            "snapshot": {
                "generation": view.snapshot.generation,
                "digest": view.snapshot.digest,
                "generated_at": view.snapshot.generated_at,
                "verified_at": view.snapshot.verified_at,
                "age_seconds": max(0, int(age)),
                "stale": age >= DEFAULT_BUDGETS.snapshot_max_age_seconds,
            },
            "plugins": [entry for entry in view.index["plugins"] if entry["listed"]],
        }

    async def release(self, plugin_id: str, version: str) -> dict:
        check_id(plugin_id)
        async with self.state.sessions() as db:
            plugin = await db.get(InstalledPlugin, plugin_id)
            row = await db.get(PluginVersion, (plugin_id, version))
            if plugin is None or row is None:
                raise ManagementError("release_not_found")
            origin = RegistryIdentity(plugin.registry_identity)
            evidence = {
                "version": row.version,
                "tag": row.tag,
                "commit": row.commit,
                "publisher": row.publisher,
                "manifest": row.manifest,
                "archive_sha256": row.archive_sha256,
                "manifest_sha256": row.manifest_sha256,
                "generation": row.directory_generation,
            }
        evidence["security_notice"] = await DatabaseCatalogStore(
            self.state.sessions
        ).release_notice(origin, plugin_id, version, row.archive_sha256)
        return evidence

    async def enrollment(self, plugin_id: str) -> tuple[str | None, str | None]:
        check_id(plugin_id)
        async with self.state.sessions() as db:
            row = await db.get(InstalledPlugin, plugin_id)
            return (row.registry_identity, row.current_version) if row else (None, None)

    async def options(self, plugin_id: str) -> dict:
        origin, current = await self.enrollment(plugin_id)
        return dict(
            host_version=self.policy.host_version,
            prereleases=self.policy.prereleases,
            enrolled_origin=origin,
            current_version=current,
            receiver_owners=self.policy.receiver_owners(),
        )

    def preview(self, plugin_id: str, session: str, handle: str) -> Preview:
        preview = self.preflight.previews.resolve(CandidateHandle(handle), session, session)
        if preview.candidate.identity.plugin_id != plugin_id or preview.material is None:
            raise ManagementError("candidate_unavailable")
        return preview

    @staticmethod
    def setup_material(preview: Preview) -> PreviewMaterial:
        if preview.material is None:
            raise ManagementError("candidate_unavailable")
        return preview.material

    def setup(self, preview: Preview) -> CandidateSetup:
        return CandidateSetup(preview.candidate, self.setup_material(preview).manifest_bytes)

    async def details(self, plugin_id: str, version: str, session: str) -> dict:
        await self.config.cleanup_expired_candidates()
        details = await self.preflight.details(
            plugin_id, version, actor=session, session_hash=session, **await self.options(plugin_id)
        )
        handle = details.candidate.handle
        try:
            preview = self.preview(plugin_id, session, handle)
            release = self.setup_material(preview).release
            changes = await self.candidate_changes(details.manifest, release["publisher"])
            config = await self.candidate_configuration(preview)
        except BaseException:
            self.preflight.cancel(handle, actor=session, session_hash=session)
            raise
        required = configuration_requirements(details.manifest, config.values, config.presence)
        identity = details.candidate.identity
        return {
            "handle": handle,
            "expires_at": details.candidate.expires_at,
            "registry_identity": identity.registry,
            "manifest": details.manifest,
            "requested_receivers": details.requested_receivers,
            "requirements": asdict(required),
            "ready": required.ready,
            "warnings": asdict(details.warnings),
            "publisher": release["publisher"],
            "tag": release["tag"],
            "archive_sha256": identity.archive_digest,
            "manifest_sha256": identity.manifest_digest,
            "commit": identity.commit,
            "snapshot_generation": identity.snapshot_generation,
            "snapshot_digest": identity.snapshot_digest,
            "changes": changes,
        }

    async def candidate_changes(
        self, manifest: Manifest, publisher: Publisher
    ) -> ReleaseChanges | None:
        query = (
            select(InstalledPlugin.current_version, PluginVersion.manifest, PluginVersion.publisher)
            .outerjoin(
                PluginVersion,
                (PluginVersion.plugin_id == InstalledPlugin.id)
                & (PluginVersion.version == InstalledPlugin.current_version),
            )
            .where(
                InstalledPlugin.id == manifest["id"],
                InstalledPlugin.state != "removed",
                InstalledPlugin.current_version != manifest["version"],
            )
        )
        try:
            async with self.state.sessions() as db:
                baseline = (await db.execute(query)).one_or_none()
            if baseline is None:
                return None
            version, old_manifest, old_publisher = baseline
            bounded_value(old_manifest)
            check_shape(old_manifest, "manifest")
            validate_schema(old_publisher, schema_document("index")["$defs"]["publisher"])
            if (old_manifest["id"], old_manifest["version"], old_manifest["repository"]) != (
                manifest["id"],
                version,
                old_publisher["repository"],
            ):
                raise ManagementError("installed_manifest_unavailable")
            return release_changes(
                cast(Manifest, old_manifest), manifest, cast(Publisher, old_publisher), publisher
            )
        except (SQLAlchemyError, JSONDecodeError, PluginValidationError) as exc:
            raise ManagementError("installed_manifest_unavailable") from exc

    async def cancel(self, plugin_id: str, session: str, handle: str) -> None:
        preview = self.preview(plugin_id, session, handle)
        with self.preflight.previews.claiming(preview.candidate.handle, session, session):
            await await_worker(self.config.discard_candidate(self.setup(preview)))

    async def candidate_configuration(self, preview: Preview) -> CandidateConfiguration:
        scope = await self.config.scope(self.setup(preview), None)
        return await self.config.candidate_configuration(scope)

    async def target(self, plugin_id: str, session: str, handle: str | None) -> ConfigurationTarget:
        check_id(plugin_id)
        if handle:
            return ConfigurationTarget(self.setup(self.preview(plugin_id, session, handle)), None)
        async with self.state.sessions() as db:
            plugin = await db.get(InstalledPlugin, plugin_id)
            revision = plugin.current_version if plugin and plugin.state != "removed" else None
            row = await db.get(PluginVersion, (plugin_id, revision)) if revision else None
            if row is None:
                raise ManagementError("plugin_not_installed")
            return ConfigurationTarget(plugin_id, cast(Manifest, row.manifest))

    async def settings(self, target: ConfigurationTarget) -> dict:
        return dict(
            await self.config.inspect(await self.config.scope(target.target, target.manifest))
        )

    def editing(self, target: ConfigurationTarget) -> AbstractContextManager[None]:
        if isinstance(target.target, str):
            return nullcontext()
        candidate = target.target.candidate
        return self.preflight.previews.using(
            candidate.handle, candidate.identity.actor, candidate.identity.session_hash
        )

    async def write(self, target: ConfigurationTarget, values: Mapping) -> int:
        with self.editing(target):
            return await await_worker(
                self.config.write(target.target, target.manifest, values, actor_category="operator")
            )

    async def secret(
        self,
        target: ConfigurationTarget,
        name: str,
        action: Literal["set", "generate", "remove"],
        *,
        value: str = "",
        rotate: bool = False,
    ) -> str | None:
        with self.editing(target):
            return await await_worker(
                self._secret(target, name, action, SecretWrite(value, rotate))
            )

    async def _secret(
        self,
        target: ConfigurationTarget,
        name: str,
        action: Literal["set", "generate", "remove"],
        change: SecretWrite,
    ) -> str | None:
        if action == "generate":
            return await self.config.generate_secret(
                target.target,
                target.manifest,
                name,
                actor_category="operator",
                rotate=change.rotate,
            )
        if action == "remove":
            await self.config.remove_secret(
                target.target, target.manifest, name, actor_category="operator"
            )
        else:
            await self.config.set_secret(
                target.target,
                target.manifest,
                name,
                change,
                actor_category="operator",
            )
        return None

    async def operation(self, operation_id: str, session: str) -> PluginOperationStatus:
        operation = await self.state.status(operation_id, actor=session)
        if operation is None:
            raise ManagementError("operation_not_found")
        return operation

    async def activate(
        self, plugin_id: str, action: ActivationAction, session: str, key: str, handle: str | None
    ) -> PluginOperationStatus:
        fingerprint = digest(canonical_json([plugin_id, action, handle]))
        req = ActivationRequest(plugin_id, action, session, "operator", key, fingerprint)
        if result := await self.state.replay(req):
            return await self.restart_pending(result, session)
        if self.supported is not None and not await self.supported(session):
            raise ManagementError("unsupported_runtime")
        key_tuple = (session, plugin_id, action, key)
        current = self._clicks.get(key_tuple)
        if current is not None:
            if current[0] != fingerprint:
                raise ManagementError("idempotency_conflict")
            return await asyncio.shield(current[1])
        # No await between registration and publication of an identical in-process click.
        # P04 independently resolves retries across processes and after restart.
        worker = asyncio.create_task(self._activate(req, handle))
        self._clicks[key_tuple] = fingerprint, worker

        async def finish() -> PluginOperationStatus:
            try:
                return await worker
            finally:
                self._clicks.pop(key_tuple, None)

        return await await_worker(finish())

    async def _activate(self, req: ActivationRequest, handle: str | None) -> PluginOperationStatus:
        if req.action in {"disable", "remove"}:
            if handle is not None:
                raise ManagementError("unexpected_candidate")
            self.read_sources.withdraw(req.plugin_id)
            admission = await self.state.admit(req, boot_generation=self.lifecycle.boot_generation)
        else:
            if self.lifecycle.safe_mode:
                raise ManagementError("safe_mode")
            if handle is None:
                raise ManagementError("candidate_required")
            admission = await self.admit_candidate(req, handle)
        if admission.lease is not None:
            await self.lifecycle.stage(admission.lease)
        result = await self.operation(admission.operation["id"], req.actor)
        return await self.restart_pending(result, req.actor)

    async def restart_pending(
        self, result: PluginOperationStatus, actor: str
    ) -> PluginOperationStatus:
        if result["stage"] == "pending_restart" and self.request_restart is not None:
            await self.request_restart(result["id"], actor)
        return result

    async def admit_candidate(self, req: ActivationRequest, handle: str):
        preview = self.preview(req.plugin_id, req.actor, handle)
        options = await self.options(req.plugin_id)
        material = self.setup_material(preview)
        scope = await self.config.scope(self.setup(preview), None)
        async with self.config.locked_scope(scope):
            config = await self.config.candidate_configuration(scope)

            async def claim(identity: CandidateIdentity, key: str):
                self.read_sources.withdraw(req.plugin_id)
                return await self.state.admit(
                    replace(req, candidate=identity, prepare_configuration=True),
                    boot_generation=self.lifecycle.boot_generation,
                )

            admission = await self.preflight.admit(
                CandidateHandle(handle),
                req.key,
                claim,
                actor=req.actor,
                session_hash=req.actor,
                settings=config.values,
                present_secrets=config.presence,
                **options,
            )
            if admission.lease:
                try:
                    await self.state.record_release(
                        admission.lease,
                        material.release,
                        material.manifest_bytes,
                        checker_version=CHECKER_VERSION,
                    )
                    await self.config.promote_candidate(scope, config, admission.lease)
                except Exception:
                    await self.state.finish_failure(admission.lease, "configuration_unavailable")
                    raise
        return admission

    def signature(self, session: str, purpose: str, evidence: object, deadline: int) -> str:
        mac = hmac.new(
            self._key, canonical_json([session, purpose, evidence, deadline]), hashlib.sha256
        )
        return f"{deadline}.{mac.hexdigest()}"

    def confirmation(
        self, session: str, purpose: str, evidence: object, token: str | None = None
    ) -> str:
        now = int(time.monotonic())
        if token is None:
            return self.signature(session, purpose, evidence, now + 120)
        deadline, _, _ = token.partition(".")
        if (
            not deadline.isascii()
            or not deadline.isdecimal()
            or len(deadline) > 15
            or not now < int(deadline) <= now + 120
            or not hmac.compare_digest(
                self.signature(session, purpose, evidence, int(deadline)), token
            )
        ):
            raise ManagementError("confirmation_unavailable")
        return token

    async def receiver(
        self, plugin_id: str, handler: str, session: str, *, confirm: str | None = None
    ) -> dict:
        if self.grants is None:
            raise ManagementError("management_unavailable")
        deployment = self.policy.receiver_deployment(plugin_id, handler)
        info = await deployment if isawaitable(deployment) else deployment
        async with self.state.sessions() as db:
            plugin = await db.get(InstalledPlugin, plugin_id)
            version = (
                await db.get(PluginVersion, (plugin_id, plugin.current_version))
                if plugin and plugin.current_version
                else None
            )
            descriptor = (
                next(
                    (
                        item
                        for item in version.manifest.get("public_receivers", ())
                        if item["handler"] == handler
                    ),
                    None,
                )
                if version
                else None
            )
            if descriptor is None or plugin is None or version is None:
                raise ManagementError("receiver_not_found")
            request = (
                receiver_grant(
                    plugin_id,
                    receiver_owner(plugin.registry_identity, version.publisher),
                    descriptor,
                    info.endpoint,
                )
                if info.endpoint
                else None
            )
            epoch = await matching_epoch(db, request) if request else None
            decision = await latest_grant_decision(db, plugin_id, handler)
            prior = decision.id if decision else ""
            configuration = self.config.secrets(plugin_id, version.manifest)
        token = None
        if request and epoch and not self.lifecycle.safe_mode:
            token = self.confirmation(session, "receiver", [asdict(request), epoch, prior], confirm)
            if confirm:
                await self.grants.grant(
                    request,
                    actor_category="operator",
                    confirmed_epoch=epoch,
                    previous_decision=prior,
                )
        elif confirm is not None:
            raise ManagementError("confirmation_unavailable")
        allowed = bool(request and await self.grants.allows(request, handler_enabled=True))
        return {
            "granted": allowed,
            "handler_enabled": info.handler_enabled and not self.lifecycle.safe_mode,
            "token_present": await configuration.read(descriptor["secret"]) is not None,
            "endpoint": info.endpoint,
            "ingress_verified": info.ingress_verified,
            "last_ingress_check": info.last_ingress_check,
            "effective_max_body_bytes": info.effective_max_body_bytes,
            "effective_requests_per_minute": info.effective_requests_per_minute,
            "confirmation": token if confirm is None else None,
        }

    async def read_source(self, plugin_id: str, session: str) -> ReadSourceView:
        view, binding = await self.read_sources.view(plugin_id)
        if binding is not None and not self.lifecycle.safe_mode:
            view["confirmation"] = self.confirmation(session, "read_source", asdict(binding))
        return view

    def read_source_confirmation(
        self, session: str, token: str | None
    ) -> Callable[[ReadSourceBinding], None]:
        if token is None:
            raise ManagementError("confirmation_unavailable")

        def verify(binding: ReadSourceBinding) -> None:
            self.confirmation(session, "read_source", asdict(binding), token)

        return verify

    async def change_read_source(
        self,
        plugin_id: str,
        session: str,
        action: Literal["save", "approve", "revoke"],
        revision: ReadSourceRevision,
    ) -> ReadSourceView:
        if action == "revoke":
            await self.read_sources.revoke(plugin_id, revision)
        elif self.lifecycle.safe_mode:
            raise ManagementError("safe_mode")
        elif action == "save":
            await await_worker(self.read_sources.save(plugin_id, revision))
        else:
            verify = self.read_source_confirmation(session, revision.confirmation)
            await self.read_sources.approve(plugin_id, revision, verify)
        return await self.read_source(plugin_id, session)

    async def read_source_credential(
        self, plugin_id: str, session: str, name: str, change: SecretWrite | None, token: str | None
    ) -> None:
        if self.lifecycle.safe_mode:
            raise ManagementError("safe_mode")
        verify = self.read_source_confirmation(session, token)
        await await_worker(self.read_sources.credential(plugin_id, name, change, verify))

    async def purge(self, plugin_id: str, session: str, *, confirm: str | None = None) -> dict:
        plan = await self.config.preview_purge(plugin_id)
        token = self.confirmation(session, "purge", asdict(plan), confirm)
        if confirm is not None:
            await self.config.purge(plugin_id, confirmed=plan, actor_category="operator")
            return {"purged": True}
        return {
            "setting_keys": plan.setting_keys,
            "secret_keys": plan.secret_keys,
            "cache_entries": plan.cache_entries,
            "confirmation": token,
        }


def dict_status(row: InstalledPlugin) -> PluginStatus:
    return {
        "id": row.id,
        "desired_version": row.desired_version,
        "current_version": row.current_version,
        "enabled": row.enabled,
        "state": row.state,
        "generation": row.generation,
        "operation_id": row.operation_id,
        "error_code": row.error_code,
    }
