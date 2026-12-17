"""Validated settings, private file secrets and operator-owned receiver grants."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.plugin_manifest import configuration_requirements
from app.core.plugin_types import (
    ActivationLease,
    ConfigurationRequirements,
    PluginStateError,
    PublicReceiver,
)
from app.core.receiver_endpoints import canonical_receiver_endpoint
from app.models.plugins import (
    InstalledPlugin,
    PluginActivationSlot,
    PluginAudit,
    PluginReadSourceGrant,
    PluginSettings,
    PluginVersion,
)
from app.schemas.plugins import PluginSettingsResponse
from app.services.operations.plugin_activation_records import (
    ActivationRequest,
    ActorCategory,
    AuditDetails,
    append_audit,
    assigned,
    candidate_evidence,
    receiver_epoch,
    receiver_epochs,
)
from app.services.operations.plugin_catalog import await_worker
from app.services.operations.plugin_read_sources import read_source_reservations
from app.services.operations.plugin_state import (
    validated_catalog_release,
    verified_manifest,
    verify_catalog_pin,
)
from app.services.operations.plugin_state_storage import (
    GLOBAL_LOCK,
    SHA256,
    atomic_file,
    canonical_json,
    check_id,
    digest,
    private_directory,
    read_private_file,
    receiver_owner,
    state_transaction,
    utc,
)

from .plugin_configuration_files import (
    EMPTY_SCHEMA,
    JOURNAL_BYTES,
    MANIFEST_FIELD,
    PROFILE_KEY,
    CandidateConfiguration,
    CandidateSetup,
    ConfigurationScope,
    Mutation,
    PluginSettingsError,
    PrivateSecrets,
    PurgePreview,
    SecretWrite,
    cache_inventory,
    candidate_document,
    candidate_inputs,
    changed_settings,
    check_remaining_secrets,
    clear_mutation,
    configuration_folders,
    create_profile,
    delete_cache,
    draft_name,
    file_exists,
    journal_name,
    legacy_candidate_document,
    mutation_directory,
    mutation_stamp,
    ordinary_secrets,
    pending_configurations,
    profile_root,
    purge_members,
    read_mutation,
    read_source_files,
    release_key,
    remove_detached_cache,
    retained_secret_files,
    retained_secret_stamp,
    save_mutation,
    scoped_secrets,
    secret_filename,
    setting_values,
    stored_settings,
    unlink_file,
)

GRANT_BYTES = 1024 * 1024
GRANT_FILE = "receiver-grants.json"
GRANT_LOCK = "plugin-receiver-grants"


def receiver_endpoint(value: str, *, path: str) -> str:
    try:
        return canonical_receiver_endpoint(value, path=path)
    except ValueError:
        raise PluginSettingsError("invalid_receiver_endpoint") from None


async def require_plugin(session: AsyncSession, plugin_id: str) -> InstalledPlugin:
    check_id(plugin_id)
    plugin = await session.get(InstalledPlugin, plugin_id)
    if plugin is None:
        raise PluginSettingsError("plugin_not_installed")
    return plugin


@dataclass(frozen=True)
class ConfiguredSecrets:
    config: PluginConfiguration
    plugin_id: str
    manifest: Mapping

    async def read(self, name: str) -> str | None:
        scope = await self.config.scope(self.plugin_id, self.manifest)
        return await scoped_secrets(scope).read(name)


class PluginConfiguration:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], secret_root: Path, cache_root: Path
    ):
        self.sessions, self.secret_root, self.cache_root = sessions, secret_root, cache_root
        self._draft_scan = None
        self._draft_cleanup_lock = asyncio.Lock()

    def secrets(self, plugin_id: str, manifest: Mapping) -> ConfiguredSecrets:
        return ConfiguredSecrets(self, plugin_id, manifest)

    async def scope(
        self, target: str | CandidateSetup, manifest: Mapping | None
    ) -> ConfigurationScope:
        if isinstance(target, str):
            check_id(target)
            if manifest is None:
                raise PluginSettingsError("configuration_manifest_required")
            async with self.sessions() as session:
                row = await session.get(PluginSettings, target)
                values = row.values if row else {}
            return ConfigurationScope(
                target, manifest, profile_root(self.secret_root, target, values, manifest)
            )
        candidate = target.candidate
        identity = candidate.identity
        if manifest is not None or utc(candidate.expires_at) <= datetime.now(UTC):
            raise PluginSettingsError("invalid_configuration_candidate")
        evidence = candidate_evidence(
            ActivationRequest(
                identity.plugin_id, "install", identity.actor, "host", "setup", "0" * 64, identity
            )
        )
        async with self.sessions() as session:
            owner = await session.get(InstalledPlugin, identity.plugin_id)
            action = "install"
            if owner is not None and owner.registry_identity != identity.registry:
                raise PluginSettingsError("configuration_origin_changed")
            if owner is not None and owner.current_version and owner.state != "removed":
                action = "enable" if owner.current_version == identity.version else "update"
        snapshot, release = await validated_catalog_release(
            self.sessions, identity.plugin_id, action, evidence
        )
        parsed = await asyncio.to_thread(
            verified_manifest, target.manifest_bytes, identity.plugin_id, evidence, release
        )
        binding = draft_name(target)
        return ConfigurationScope(
            identity.plugin_id,
            parsed,
            self.secret_root / binding,
            evidence,
            snapshot,
            candidate.expires_at,
        )

    async def read(
        self, target: str | CandidateSetup, manifest: Mapping | None = None
    ) -> PluginSettingsResponse:
        scope = await self.scope(target, manifest)
        await self.reconcile_scope(scope)
        return await self.inspect(scope)

    async def inspect(self, scope: ConfigurationScope) -> PluginSettingsResponse:
        """A side-effect-free snapshot for management GETs."""
        if scope.candidate is not None:
            config = await self.candidate_configuration(scope)
            return {
                "schema_version": 1,
                "generation": config.generation,
                "values": config.values,
                "secrets_present": {
                    s["name"]: s["name"] in config.presence
                    for s in ordinary_secrets(scope.manifest)
                },
            }
        async with self.sessions() as session:
            row = await session.get(PluginSettings, scope.plugin_id)
            values = stored_settings(row.values, scope.manifest) if row else {}
        fields = scope.manifest.get("settings_schema", EMPTY_SCHEMA)["properties"]
        return {
            "schema_version": row.schema_version if row else 1,
            "generation": row.generation if row else 0,
            "values": setting_values(
                scope.manifest, {k: v for k, v in values.items() if k in fields}, partial=True
            ),
            "secrets_present": await asyncio.to_thread(scoped_secrets(scope).presence),
        }

    async def candidate_configuration(self, scope: ConfigurationScope) -> CandidateConfiguration:
        if scope.candidate is None:
            raise PluginSettingsError("invalid_configuration_candidate")
        stage = candidate_document(scope)
        async with self.sessions() as session:
            owner = await session.get(InstalledPlugin, scope.plugin_id)
            version = owner.current_version if owner and owner.state != "removed" else None
            if owner is not None and owner.registry_identity != scope.candidate["registry"]:
                raise PluginSettingsError("configuration_origin_changed")
            source_version = (
                scope.candidate["version"] if owner and owner.state == "removed" else version
            )
            release = (
                await session.get(PluginVersion, (scope.plugin_id, source_version))
                if source_version
                else None
            )
            predecessor = release.manifest if release else {}
            row = await session.get(PluginSettings, scope.plugin_id)
            prior = stored_settings(row.values, predecessor) if row else {}
            generation = row.generation if row else 0
        existing = PrivateSecrets(
            profile_root(self.secret_root, scope.plugin_id, row.values if row else {}, predecessor),
            scope.plugin_id,
            ordinary_secrets(scope.manifest),
        )
        staged = scoped_secrets(scope)
        available = await asyncio.to_thread(existing.presence)
        staged_values = {}
        for name, present in (await asyncio.to_thread(staged.presence)).items():
            if present:
                staged_values[name] = await asyncio.to_thread(staged.read_file, name)
        stamp = await asyncio.to_thread(retained_secret_stamp, existing.root, scope.plugin_id)
        return CandidateConfiguration(
            candidate_inputs(scope.manifest, prior, stage["values"]),
            tuple(sorted({n for n, present in available.items() if present}.union(staged_values))),
            staged_values,
            stage["values"],
            stage["generation"],
            version,
            source_version if release else None,
            owner.generation if owner else 0,
            digest(canonical_json([generation, stamp])),
        )

    async def promotion_owner(
        self,
        session: AsyncSession,
        scope: ConfigurationScope,
        config: CandidateConfiguration,
        lease: ActivationLease,
    ):
        evidence = scope.candidate
        if evidence is None:
            raise PluginSettingsError("invalid_configuration_candidate")
        slot = await session.get(PluginActivationSlot, 1)
        if slot is None or slot.operation_id != lease.operation_id:
            raise PluginStateError("stale_activation_owner")
        owned = await assigned(session, slot)
        if (
            owned.lease() != lease
            or owned.operation.stage != "staged"
            or owned.plugin.current_version != config.predecessor
            or owned.operation.before_generation != config.plugin_generation
            or any(
                owned.operation.candidate.get(k) != evidence.get(k)
                for k in (
                    "archive_digest",
                    "manifest_digest",
                    "version",
                    "registry",
                    "session_hash",
                    "snapshot_generation",
                    "snapshot_digest",
                    "commit",
                )
            )
        ):
            raise PluginStateError("stale_activation_owner")
        await verify_catalog_pin(session, evidence, validated=scope.snapshot)
        return slot, owned

    async def promote_candidate(
        self, scope: ConfigurationScope, config: CandidateConfiguration, lease: ActivationLease
    ) -> None:
        """Select all release inputs in one commit after checking their owner and predecessor."""
        if scope.candidate is None or scope.plugin_id != lease.plugin_id:
            raise PluginSettingsError("invalid_configuration_candidate")
        key = release_key(scope.manifest)
        if key is None:
            raise PluginSettingsError("invalid_configuration_candidate")
        candidate_secrets = scoped_secrets(scope)
        # Writes use private, unique files first. The database alone selects a usable
        # capsule, together with its non-secret values, in the same fenced commit.
        async with state_transaction(self.sessions, GLOBAL_LOCK, scope.plugin_id) as session:
            slot, owned = await self.promotion_owner(session, scope, config, lease)
            row = await session.get(PluginSettings, scope.plugin_id)
            document = row.values if row else {}
            revision = (
                await session.get(PluginVersion, (scope.plugin_id, config.source_version))
                if config.source_version
                else None
            )
            source = profile_root(
                self.secret_root, scope.plugin_id, document, revision.manifest if revision else {}
            )
            existing = PrivateSecrets(source, scope.plugin_id, ordinary_secrets(scope.manifest))
            previous = await asyncio.to_thread(retained_secret_stamp, source, scope.plugin_id)
            if digest(canonical_json([row.generation if row else 0, previous])) != config.stamp:
                raise PluginSettingsError("configuration_inventory_changed")
            current_stage = candidate_document(scope)
            if (
                current_stage["generation"] != config.generation
                or current_stage["values"] != config.staged_values
            ):
                raise PluginSettingsError("configuration_inventory_changed")
            staged_now = {
                name: await asyncio.to_thread(candidate_secrets.read_file, name)
                for name, present in (await asyncio.to_thread(candidate_secrets.presence)).items()
                if present
            }
            if staged_now != config.staged_secrets:
                raise PluginSettingsError("configuration_inventory_changed")
            if slot.candidate.get("configuration_pending"):
                slot.candidate = {
                    k: v for k, v in slot.candidate.items() if k != "configuration_pending"
                }
            if not (
                config.staged_secrets
                or config.staged_values
                or document.get(PROFILE_KEY)
                or (config.predecessor and config.predecessor != scope.candidate["version"])
            ):
                return
            capsule = uuid4().hex
            folder = self.secret_root / f".profile-{scope.plugin_id}-{capsule}"
            await await_worker(
                asyncio.to_thread(create_profile, folder, existing, candidate_secrets, config)
            )
            if row is None:
                row = PluginSettings(plugin_id=scope.plugin_id, schema_version=1, generation=0)
                session.add(row)
            profiles = document.get(PROFILE_KEY, {})
            row.values = {
                **document,
                PROFILE_KEY: {**profiles, key: {"values": config.values, "capsule": capsule}},
            }
            row.generation += 1
            append_audit(
                session,
                scope.plugin_id,
                "operator",
                "settings",
                "succeeded",
                AuditDetails(operation=owned.operation, changed_keys=tuple(config.staged_values)),
            )
            if config.staged_secrets:
                append_audit(
                    session,
                    scope.plugin_id,
                    "operator",
                    "secret_set",
                    "succeeded",
                    AuditDetails(
                        operation=owned.operation, changed_keys=tuple(config.staged_secrets)
                    ),
                )

    async def requirements(
        self, target: str | CandidateSetup, manifest: Mapping | None, values: Mapping[str, object]
    ) -> ConfigurationRequirements:
        scope = await self.scope(target, manifest)
        await self.reconcile_scope(scope)
        normalized = setting_values(scope.manifest, values, partial=True)
        if scope.candidate is not None:
            config = await self.candidate_configuration(scope)
            return configuration_requirements(
                scope.manifest, {**config.values, **values}, config.presence
            )
        presence = await asyncio.to_thread(scoped_secrets(scope).presence)
        return configuration_requirements(
            scope.manifest, normalized, [name for name, available in presence.items() if available]
        )

    async def write(
        self,
        target: str | CandidateSetup,
        manifest: Mapping | None,
        values: Mapping[str, object],
        *,
        actor_category: ActorCategory,
    ) -> int:
        scope = await self.scope(target, manifest)
        validated = setting_values(scope.manifest, values, partial=scope.candidate is not None)
        if scope.candidate is not None:
            return await self.write_candidate(
                scope, {k: validated[k] for k in values}, actor_category
            )
        async with self.sessions() as session:
            await require_plugin(session, scope.plugin_id)
        async with self.locked_scope(scope):
            async with state_transaction(self.sessions, scope.plugin_id) as session:
                await self.check_scope(session, scope)
                row = await session.get(PluginSettings, scope.plugin_id)
                keys = changed_settings(
                    stored_settings(row.values, scope.manifest) if row else {}, validated
                )
                if row is None:
                    row = PluginSettings(plugin_id=scope.plugin_id, schema_version=1, generation=0)
                    session.add(row)
                profiles = (row.values or {}).get(PROFILE_KEY, {})
                release = release_key(scope.manifest)
                if release in profiles:
                    row.values = {
                        **row.values,
                        PROFILE_KEY: {
                            **profiles,
                            release: {**profiles[release], "values": validated},
                        },
                    }
                else:
                    row.values = {**validated, **({PROFILE_KEY: profiles} if profiles else {})}
                if keys:
                    row.generation += 1
                    append_audit(
                        session,
                        scope.plugin_id,
                        actor_category,
                        "settings",
                        "succeeded",
                        AuditDetails(changed_keys=keys),
                    )
                return row.generation

    async def discard_candidate(self, setup: CandidateSetup) -> None:
        folder = self.secret_root / draft_name(setup)
        if await asyncio.to_thread(os.path.lexists, folder):
            await self._discard_draft(folder, setup.candidate.identity.plugin_id)

    async def _discard_draft(self, folder: Path, owner: str) -> None:
        check_id(owner)
        scope = ConfigurationScope(owner, {}, folder)
        async with mutation_directory(folder, owner) as directory:
            await self.reconcile(scope, directory)
            # Rename while locked, then erase only that detached, host-owned draft.
            # A concurrent holder of its old fd cannot modify the selected capsule.
            with private_directory(self.secret_root) as parent:
                if not file_exists(parent, folder.name):
                    return
                if not os.path.samestat(
                    os.fstat(directory), os.stat(folder.name, dir_fd=parent, follow_symlinks=False)
                ):
                    return
                detached = ".discard-" + folder.name.removeprefix(".candidate-")
                os.rename(folder.name, detached, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
                await await_worker(asyncio.to_thread(delete_cache, parent, detached))

    async def cleanup_expired_candidates(self) -> None:
        """Advance a bounded directory scan. Each request resumes after the last checked entry."""
        async with self._draft_cleanup_lock:
            if self._draft_scan is None:
                try:
                    self._draft_scan = os.scandir(self.secret_root)
                except FileNotFoundError:
                    return
            for _ in range(64):
                entry = next(self._draft_scan, None)
                if entry is None:
                    self._draft_scan.close()
                    self._draft_scan = None
                    return
                name = entry.name
                if name.startswith(".discard-") and SHA256.fullmatch(name[9:]):
                    with private_directory(self.secret_root) as parent:
                        if file_exists(parent, name):
                            await await_worker(asyncio.to_thread(delete_cache, parent, name))
                    continue
                if not name.startswith(".candidate-") or not SHA256.fullmatch(name[11:]):
                    continue
                folder = self.secret_root / name
                try:
                    with private_directory(folder) as directory:
                        try:
                            owner, expires = json.loads(
                                read_private_file(directory, ".expiry", 512)
                            )
                        except FileNotFoundError:
                            # Historical API-1 drafts predate expiry receipts. Their maximum
                            # lifetime was ten minutes after issuance, before any last write.
                            owners = [
                                file[1:-5]
                                for file in os.listdir(directory)
                                if file.startswith(".") and file.endswith(".lock")
                            ]
                            if len(owners) != 1:
                                continue
                            owner = owners[0]
                            expires = (
                                os.fstat(directory).st_mtime + timedelta(minutes=10).total_seconds()
                            )
                except FileNotFoundError:
                    continue
                if expires <= time.time():
                    await self._discard_draft(folder, owner)

    @asynccontextmanager
    async def locked_scope(self, scope: ConfigurationScope) -> AsyncIterator[int]:
        # This lock spans the intent and mutation transactions, including recovery.
        with private_directory(self.secret_root, create=True):
            async with mutation_directory(scope.root, scope.plugin_id) as directory:
                await self.reconcile(scope, directory)
                if scope.candidate is not None:
                    if scope.expires_at is None or scope.expires_at <= datetime.now(UTC):
                        raise PluginSettingsError("invalid_configuration_candidate")
                    if not file_exists(directory, ".expiry"):
                        atomic_file(
                            directory,
                            ".expiry",
                            canonical_json([scope.plugin_id, scope.expires_at.timestamp()]),
                            replace=False,
                        )
                yield directory

    async def write_candidate(
        self, scope: ConfigurationScope, values: dict, actor: ActorCategory
    ) -> int:
        async with self.locked_scope(scope) as directory:
            before = candidate_document(scope)
            keys = changed_settings(before["values"], values)
            if not keys:
                return before["generation"]
            generation = before["generation"] + 1
            raw = canonical_json({"values": values, "generation": generation})
            if len(raw) > JOURNAL_BYTES:
                raise PluginSettingsError("configuration_limit")
            mutation = Mutation(
                str(uuid4()), "settings", keys, actor, mutation_stamp(scope, "settings", keys)
            )
            await self.run_mutation(
                scope,
                directory,
                mutation,
                lambda: atomic_file(directory, scope.settings_file(), raw),
            )
            return generation

    async def set_secret(
        self,
        target: str | CandidateSetup,
        manifest: Mapping | None,
        name: str,
        change: SecretWrite,
        *,
        actor_category: ActorCategory,
    ) -> None:
        scope = await self.scope(target, manifest)
        secrets = scoped_secrets(scope)
        secrets.descriptor(name)
        effective_rotation = change.rotate
        if scope.candidate is not None:
            config = await self.candidate_configuration(scope)
            if name not in config.staged_secrets and name in config.presence:
                if not change.rotate:
                    raise PluginSettingsError("secret_already_set")
                async with self.sessions() as session:
                    row = await session.get(PluginSettings, scope.plugin_id)
                    source = (
                        await session.get(PluginVersion, (scope.plugin_id, config.source_version))
                        if config.source_version
                        else None
                    )
                    inherited = profile_root(
                        self.secret_root,
                        scope.plugin_id,
                        row.values if row else {},
                        source.manifest if source else {},
                    )
                with private_directory(inherited) as directory:
                    if file_exists(directory, secret_filename(scope.plugin_id, name) + ".source"):
                        raise PluginSettingsError("rotate_at_source")
                # The authorized rotation creates the first override in the private draft.
                effective_rotation = False
        await self.secret_mutation(
            scope,
            name,
            actor_category,
            "secret_rotate" if change.rotate else "secret_set",
            lambda: secrets.write(name, change.value, rotate=effective_rotation),
        )

    async def generate_secret(
        self,
        target: str | CandidateSetup,
        manifest: Mapping | None,
        name: str,
        *,
        actor_category: ActorCategory,
        rotate: bool = False,
    ) -> str:
        scope = await self.scope(target, manifest)
        _, minimum = scoped_secrets(scope).descriptor(name)
        value = token_urlsafe(max(32, minimum))
        await self.set_secret(
            target, manifest, name, SecretWrite(value, rotate), actor_category=actor_category
        )
        return value

    async def adopt_secret(
        self,
        target: str | CandidateSetup,
        manifest: Mapping | None,
        name: str,
        path: Path,
        *,
        actor_category: ActorCategory,
    ) -> None:
        scope = await self.scope(target, manifest)
        secrets = scoped_secrets(scope)
        secrets.descriptor(name)
        await self.secret_mutation(
            scope, name, actor_category, "secret_adopt", lambda: secrets.bind(name, path)
        )

    async def rotate_adopted_secret(
        self, plugin_id: str, manifest: Mapping, name: str, selected: Path
    ) -> str:
        scope = await self.scope(plugin_id, manifest)
        secrets = scoped_secrets(scope)
        _, minimum = secrets.descriptor(name)
        value = token_urlsafe(max(32, minimum))
        await self.secret_mutation(
            scope,
            name,
            "operator",
            "secret_rotate_source",
            lambda: secrets.rotate_source(name, selected, value),
        )
        return value

    async def remove_secret(
        self,
        target: str | CandidateSetup,
        manifest: Mapping | None,
        name: str,
        *,
        actor_category: ActorCategory,
    ) -> None:
        scope = await self.scope(target, manifest)
        secrets = scoped_secrets(scope)
        secrets.descriptor(name)
        await self.secret_mutation(
            scope, name, actor_category, "secret_remove", lambda: secrets.remove(name)
        )

    async def secret_mutation(
        self,
        scope: ConfigurationScope,
        name: str,
        actor: ActorCategory,
        action: str,
        change: Callable[[], None],
    ) -> None:
        async with self.locked_scope(scope) as directory:
            mutation = Mutation(
                str(uuid4()),
                action,
                (name,),
                actor,
                mutation_stamp(scope, action, (name,)),
                members=retained_secret_files(scope.root, scope.plugin_id, (name,))
                if action == "secret_remove"
                else None,
            )
            await self.run_mutation(scope, directory, mutation, change)

    async def check_scope(self, session: AsyncSession, scope: ConfigurationScope) -> None:
        if scope.candidate is None:
            plugin = await require_plugin(session, scope.plugin_id)
            row = await session.get(PluginSettings, scope.plugin_id)
            if profile_root(
                self.secret_root, scope.plugin_id, row.values if row else {}, scope.manifest
            ) != scope.root or (
                plugin.current_version
                and scope.manifest.get("version")
                and plugin.current_version != scope.manifest["version"]
            ):
                raise PluginSettingsError("configuration_inventory_changed")
            return
        if scope.expires_at is None or utc(scope.expires_at) <= datetime.now(UTC):
            raise PluginSettingsError("invalid_configuration_candidate")
        plugin = await session.get(InstalledPlugin, scope.plugin_id)
        if plugin is not None and plugin.state != "removed":
            if plugin.state not in {"active", "disabled", "failed"} or not plugin.current_version:
                raise PluginSettingsError("configuration_candidate_already_installed")
            if plugin.registry_identity != scope.candidate["registry"]:
                raise PluginSettingsError("configuration_origin_changed")
        await verify_catalog_pin(session, scope.candidate, validated=scope.snapshot)

    async def run_mutation(
        self,
        scope: ConfigurationScope,
        directory: int,
        mutation: Mutation,
        change: Callable[[], None] | None = None,
    ) -> None:
        async with state_transaction(self.sessions, scope.plugin_id) as session:
            await self.check_scope(session, scope)
            if mutation.purge is not None and mutation.purge != await self.purge_inventory(
                session, scope.plugin_id
            ):
                raise PluginSettingsError("purge_confirmation_changed")
            save_mutation(directory, scope, mutation, replace_file=False)
            mutation_audit(session, scope, mutation, "attempt", audit_id=mutation.id)
        try:
            async with state_transaction(self.sessions, scope.plugin_id) as session:
                await self.check_scope(session, scope)
                if mutation.purge is not None and mutation.purge != await self.purge_inventory(
                    session, scope.plugin_id
                ):
                    raise PluginSettingsError("purge_confirmation_changed")
                if mutation.action == "secret_remove":
                    check_remaining_secrets(scope, mutation, mutation.keys)
                mutation = replace(mutation, started=True)
                save_mutation(directory, scope, mutation, replace_file=True)
                if mutation.purge is not None:
                    await self.finish_purge(session, scope, mutation)
                elif change is not None:
                    change()
                mutation_audit(session, scope, mutation, "succeeded", audit_id=mutation.result_id())
        except PluginSettingsError:
            await self.reconcile(scope, directory)
            raise
        clear_mutation(directory, scope)

    async def reconcile(self, scope: ConfigurationScope, directory: int) -> None:
        mutation = read_mutation(directory, scope)
        if mutation is None:
            return
        async with state_transaction(self.sessions, scope.plugin_id) as session:
            attempt = await session.get(PluginAudit, mutation.id)
            result = await session.get(PluginAudit, mutation.result_id())
            if attempt is not None and result is None:
                validate_mutation_attempt(
                    scope, mutation, attempt, candidate=scope.root.name.startswith(".candidate-")
                )
                code = await self.reconcile_result(session, scope, mutation)
                append_audit(
                    session,
                    attempt.plugin_id,
                    mutation.actor,
                    mutation.action,
                    "failed" if code else "succeeded",
                    AuditDetails(
                        id=mutation.result_id(),
                        error_code=code,
                        changed_keys=mutation.keys,
                        archive_sha256=attempt.archive_sha256,
                    ),
                )
        clear_mutation(directory, scope)

    async def reconcile_result(
        self, session: AsyncSession, scope: ConfigurationScope, mutation: Mutation
    ) -> str | None:
        # An external owner can replace a bound file independently. Only this command's
        # committed receipt proves that its own source rotation reached completion.
        if not mutation.started or mutation.action == "secret_rotate_source":
            return "configuration_mutation_interrupted"
        if mutation.purge is not None:
            try:
                await self.finish_purge(session, scope, mutation)
            except PluginSettingsError as error:
                if str(error) in {"purge_confirmation_changed", "configuration_inventory_changed"}:
                    return "purge_confirmation_changed"
                raise
        elif mutation.action == "secret_remove":
            try:
                check_remaining_secrets(scope, mutation, mutation.keys)
            except PluginSettingsError:
                return "configuration_inventory_changed"
            scoped_secrets(scope).remove_retained(mutation.keys[0])
        elif mutation.before == mutation_stamp(scope, mutation.action, mutation.keys):
            return "configuration_mutation_interrupted"
        return None

    async def reconcile_configuration(
        self, target: str | CandidateSetup, manifest: Mapping | None = None
    ) -> None:
        """Recover after restart before using configuration managed by this scope."""
        await self.reconcile_scope(await self.scope(target, manifest))

    async def reconcile_scope(self, scope: ConfigurationScope) -> None:
        if not await asyncio.to_thread(os.path.lexists, scope.root / journal_name(scope)):
            return
        async with mutation_directory(scope.root, scope.plugin_id) as directory:
            await self.reconcile(scope, directory)

    async def reconcile_pending(self) -> None:
        """Recover installed and candidate intents, including expired candidate handles."""
        for root, plugin_id in await asyncio.to_thread(pending_configurations, self.secret_root):
            scope = ConfigurationScope(plugin_id, {}, root)
            async with mutation_directory(root, plugin_id) as directory:
                await self.reconcile(scope, directory)
        await self.cleanup_expired_candidates()

    async def preview_purge(self, plugin_id: str) -> PurgePreview:
        await self.reconcile_configuration(plugin_id, {})
        async with state_transaction(self.sessions, plugin_id) as session:
            return await self.purge_inventory(session, plugin_id)

    async def purge_inventory(self, session: AsyncSession, plugin_id: str) -> PurgePreview:
        plugin = await require_plugin(session, plugin_id)
        if plugin.state != "removed" or plugin.enabled:
            raise PluginSettingsError("purge_requires_removed_plugin")
        row = await session.get(PluginSettings, plugin_id)
        secret_keys = set()
        if read_source_files(self.secret_root, plugin_id):
            secret_keys.update(await read_source_reservations(session, plugin_id))
        settings_keys = set(row.values if row else {}) - {PROFILE_KEY}
        for item in row.values.get(PROFILE_KEY, {}).values() if row else ():
            settings_keys.update(item["values"])
        stamps = {}
        for folder in configuration_folders(self.secret_root, plugin_id):
            names = set(PrivateSecrets(folder, plugin_id, ()).retained_names())
            if folder.name.startswith(".candidate-") and "settings" in names:
                with private_directory(folder) as directory:
                    if legacy_candidate_document(directory, plugin_id) is not None:
                        names.discard("settings")
            secret_keys.update(names)
            stamps[folder.name] = await asyncio.to_thread(retained_secret_stamp, folder, plugin_id)
            if folder.name.startswith(".candidate-"):
                settings_keys.update(
                    candidate_document(ConfigurationScope(plugin_id, {}, folder))["values"]
                )
        secret_stamp = digest(canonical_json([stamps, purge_members(self.secret_root, plugin_id)]))
        count, cache_stamp = await asyncio.to_thread(cache_inventory, self.cache_root / plugin_id)
        return PurgePreview(
            plugin_id,
            plugin.generation,
            row.generation if row else None,
            tuple(sorted(settings_keys)),
            tuple(sorted(secret_keys)),
            count,
            secret_stamp,
            cache_stamp,
        )

    async def purge(
        self, plugin_id: str, *, confirmed: PurgePreview, actor_category: ActorCategory
    ) -> None:
        if plugin_id != confirmed.plugin_id:
            raise PluginSettingsError("purge_confirmation_changed")
        scope = await self.scope(plugin_id, {})
        async with self.locked_scope(scope) as directory:
            mutation = Mutation(
                str(uuid4()),
                "purge",
                confirmed.setting_keys + confirmed.secret_keys,
                actor_category,
                None,
                confirmed,
                purge_members(scope.root, plugin_id),
            )
            await self.run_mutation(scope, directory, mutation)

    async def finish_purge(
        self, session: AsyncSession, scope: ConfigurationScope, mutation: Mutation
    ) -> None:
        confirmed = mutation.purge
        if confirmed is None:
            raise PluginSettingsError("purge_confirmation_changed")
        plugin_id = confirmed.plugin_id
        plugin = await require_plugin(session, plugin_id)
        row = await session.get(PluginSettings, plugin_id)
        if (
            plugin.enabled
            or plugin.state != "removed"
            or plugin.generation != confirmed.plugin_generation
            or (row.generation if row else None) != confirmed.settings_generation
        ):
            raise PluginSettingsError("purge_confirmation_changed")
        check_remaining_secrets(scope, mutation)
        path = self.cache_root / plugin_id
        detached = f".{plugin_id}.{mutation.id}.purge"
        cache = await asyncio.to_thread(cache_inventory, path)
        with private_directory(self.cache_root, create=True) as directory:
            if file_exists(directory, detached):
                await remove_detached_cache(directory, detached)
                if cache[1] is not None:
                    raise PluginSettingsError("purge_confirmation_changed")
            elif cache[1] is not None:
                if cache[1] != confirmed.cache_stamp:
                    raise PluginSettingsError("purge_confirmation_changed")
                os.rename(plugin_id, detached, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
                await remove_detached_cache(directory, detached)
        for folder in configuration_folders(self.secret_root, plugin_id):
            files = PrivateSecrets(folder, plugin_id, ())
            for name in files.retained_names():
                files.remove_retained(name)
            if folder.name.startswith(".candidate-"):
                with private_directory(folder) as draft:
                    unlink_file(draft, "." + plugin_id + ".settings.json")
                    os.fsync(draft)

        source_files = read_source_files(self.secret_root, plugin_id)
        if source_files:
            with private_directory(self.secret_root / "read-sources") as directory:
                for name in source_files:
                    unlink_file(directory, name)
                os.fsync(directory)
        if source := await session.get(PluginReadSourceGrant, plugin_id):
            await session.delete(source)
        if row:
            await session.delete(row)


def validate_mutation_attempt(
    scope: ConfigurationScope, mutation: Mutation, attempt: PluginAudit, *, candidate: bool
) -> None:
    if (
        attempt.result != "attempt"
        or attempt.action != mutation.action
        or attempt.actor_category != mutation.actor
        or attempt.changed_keys != sorted(set(mutation.keys))
        or attempt.plugin_id != (None if candidate else scope.plugin_id)
        or (mutation.purge is not None and mutation.purge.plugin_id != scope.plugin_id)
    ):
        raise PluginSettingsError("configuration_journal_unavailable")


def mutation_audit(
    session: AsyncSession,
    scope: ConfigurationScope,
    mutation: Mutation,
    result: str,
    *,
    audit_id: str,
    error: str | None = None,
) -> None:
    candidate = scope.candidate
    append_audit(
        session,
        scope.plugin_id if candidate is None else None,
        mutation.actor,
        mutation.action,
        result,
        AuditDetails(
            id=audit_id,
            changed_keys=mutation.keys,
            error_code=error,
            archive_sha256=candidate["archive_digest"] if candidate else None,
        ),
    )


@dataclass(frozen=True)
class ReceiverGrant:
    plugin_id: str
    handler: str
    owner: str
    descriptor_digest: str
    endpoint: str


def receiver_grant(
    plugin_id: str, owner: str, descriptor: PublicReceiver, endpoint: str
) -> ReceiverGrant:
    check_id(plugin_id)
    handler = descriptor["handler"]
    if not MANIFEST_FIELD.fullmatch(handler) or not SHA256.fullmatch(owner):
        raise PluginSettingsError("invalid_receiver_identity")
    return ReceiverGrant(
        plugin_id,
        handler,
        owner,
        digest(canonical_json(descriptor)),
        receiver_endpoint(endpoint, path=descriptor["path"]),
    )


def grant_digest(request: ReceiverGrant, epoch: str) -> str:
    return digest(canonical_json({"grant": asdict(request), "epoch": epoch}))


class ReceiverGrants:
    """Outside the settings API. Mutations require guarded operator confirmation."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], root: Path):
        self.sessions, self.root = sessions, root

    def inventory(self, directory: int, *, create: bool = False) -> dict[str, dict]:
        try:
            content = read_private_file(directory, GRANT_FILE, GRANT_BYTES)
            values = json.loads(content)
            if not isinstance(values, dict):
                raise ValueError
            return values
        except FileNotFoundError:
            if create:
                atomic_file(directory, GRANT_FILE, b"{}", replace=False)
            return {}
        except (OSError, ValueError):
            raise PluginSettingsError("receiver_grants_unavailable") from None

    async def initialize(self) -> None:
        async with state_transaction(self.sessions, GRANT_LOCK):
            with private_directory(self.root, create=True) as directory:
                self.inventory(directory, create=True)

    async def grant(
        self,
        request: ReceiverGrant,
        *,
        actor_category: ActorCategory,
        confirmed_epoch: str | None = None,
        previous_decision: str | None = None,
    ) -> None:
        async with state_transaction(self.sessions, request.plugin_id, GRANT_LOCK) as session:
            epoch = await matching_epoch(session, request)
            if epoch is None or (confirmed_epoch is not None and epoch != confirmed_epoch):
                raise PluginSettingsError("receiver_grant_target_changed")
            if previous_decision is not None:
                previous = await latest_grant_decision(session, request.plugin_id, request.handler)
                if (previous.id if previous else "") != previous_decision:
                    raise PluginSettingsError("receiver_grant_target_changed")
            audit_id = await record_grant_decision(
                session,
                request.plugin_id,
                request.handler,
                actor_category,
                "receiver_grant",
                grant_sha256=grant_digest(request, epoch),
            )
            with private_directory(self.root, create=True) as directory:
                values = self.inventory(directory)
                values[grant_key(request)] = {
                    "grant": asdict(request),
                    "epoch": epoch,
                    "audit_id": audit_id,
                }
                content = canonical_json(values)
                if len(content) > GRANT_BYTES:
                    raise PluginSettingsError("receiver_grant_limit")
                atomic_file(directory, GRANT_FILE, content)

    async def revoke(self, plugin_id: str, handler: str, *, actor_category: ActorCategory) -> None:
        if not MANIFEST_FIELD.fullmatch(handler):
            raise PluginSettingsError("invalid_receiver_identity")
        async with state_transaction(self.sessions, plugin_id, GRANT_LOCK) as session:
            await require_plugin(session, plugin_id)
            await record_grant_decision(
                session, plugin_id, handler, actor_category, "receiver_revoke"
            )
        # The durable decision is authoritative even if the file still contains the old grant.
        async with state_transaction(self.sessions, plugin_id, GRANT_LOCK) as session:
            latest = await latest_grant_decision(session, plugin_id, handler)
            if latest is None or latest.action != "receiver_revoke":
                return
            with private_directory(self.root, create=True) as directory:
                values = self.inventory(directory)
                values.pop(f"{plugin_id}.{handler}", None)
                atomic_file(directory, GRANT_FILE, canonical_json(values))

    async def allows(self, request: ReceiverGrant, *, handler_enabled: bool) -> bool:
        if not handler_enabled:
            return False
        async with state_transaction(self.sessions, request.plugin_id, GRANT_LOCK) as session:
            epoch = await matching_epoch(session, request)
            if epoch is None:
                return False
            try:
                with private_directory(self.root) as directory:
                    evidence = self.inventory(directory).get(grant_key(request))
            except (OSError, ValueError):
                return False
            if not isinstance(evidence, dict) or (evidence.get("grant"), evidence.get("epoch")) != (
                asdict(request),
                epoch,
            ):
                return False
            latest = await latest_grant_decision(session, request.plugin_id, request.handler)
            return latest is not None and (latest.id, latest.action, latest.grant_sha256) == (
                evidence.get("audit_id"),
                "receiver_grant",
                grant_digest(request, epoch),
            )


def grant_decision_prefix(plugin_id: str, handler: str) -> str:
    return digest(canonical_json(["receiver", plugin_id, handler]))[:24]


async def latest_grant_decision(
    session: AsyncSession, plugin_id: str, handler: str
) -> PluginAudit | None:
    # Fixed-width private scope + sequence makes this a reverse range lookup on the audit PK.
    prefix = grant_decision_prefix(plugin_id, handler)
    row = await session.scalar(
        select(PluginAudit)
        .where(PluginAudit.id.between(prefix + "0" * 12, prefix + "f" * 12))
        .order_by(PluginAudit.id.desc())
        .limit(1)
    )
    if row is not None and (
        row.plugin_id != plugin_id
        or row.changed_keys != [handler]
        or row.action not in {"receiver_grant", "receiver_revoke"}
        or row.result != "succeeded"
    ):
        raise PluginSettingsError("invalid_receiver_grant_evidence")
    return row


async def record_grant_decision(
    session: AsyncSession,
    plugin_id: str,
    handler: str,
    actor: ActorCategory,
    action: str,
    *,
    grant_sha256: str | None = None,
) -> str:
    latest = await latest_grant_decision(session, plugin_id, handler)
    sequence = int(latest.id[24:], 16) + 1 if latest else 1
    if sequence >= 16**12:
        raise PluginSettingsError("receiver_grant_limit")
    audit_id = f"{grant_decision_prefix(plugin_id, handler)}{sequence:012x}"
    return append_audit(
        session,
        plugin_id,
        actor,
        action,
        "succeeded",
        AuditDetails(id=audit_id, changed_keys=(handler,), grant_sha256=grant_sha256),
    )


def grant_key(request: ReceiverGrant) -> str:
    return f"{request.plugin_id}.{request.handler}"


async def matching_epoch(session: AsyncSession, request: ReceiverGrant) -> str | None:
    check_id(request.plugin_id)
    plugin = await session.get(InstalledPlugin, request.plugin_id)
    if (
        plugin is None
        or plugin.state != "active"
        or not plugin.enabled
        or plugin.current_version is None
    ):
        return None
    version = await session.get(PluginVersion, (plugin.id, plugin.current_version))
    if version is not None and matches_release(request, plugin.registry_identity, version):
        return receiver_epoch(version, await receiver_epochs(session, plugin), request.handler)
    return None


def matches_release(request: ReceiverGrant, origin: str, version: PluginVersion) -> bool:
    owner = receiver_owner(origin, version.publisher)
    descriptor = next(
        (
            item
            for item in version.manifest.get("public_receivers", [])
            if item["handler"] == request.handler
        ),
        None,
    )
    if descriptor is None:
        return False
    try:
        return receiver_grant(request.plugin_id, owner, descriptor, request.endpoint) == request
    except PluginSettingsError:
        return False
