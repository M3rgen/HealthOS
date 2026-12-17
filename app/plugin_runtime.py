"""One serving process owns one plugin registry and the services bound to that registry."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import cast
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.cli.plugin_operator import PluginOperator, ReceiverStatus, ReplayBinding
from app.core.config import Settings
from app.core.plugin_dispatch_port import BrokerContext
from app.core.plugin_helper_protocol import retirement_client
from app.core.plugin_read_http import deployment_inventory
from app.core.plugin_sdk import CallContext
from app.core.plugin_types import PublicReceiver
from app.core.version import app_version
from app.plugin_context import Contexts, Database, HostLoader
from app.plugin_development_runtime import DevelopmentRuntime
from app.plugin_dispatch_adapters import worker_dispatch
from app.plugin_health_context import HostHealthReads
from app.schemas.plugin_extensions import OperatorStatusFields, ReceiverSource
from app.services.dashboard_views.active_readers import ActiveReaderHost, archive_window
from app.services.operations.plugin_catalog import PluginCatalog
from app.services.operations.plugin_export import PluginExport
from app.services.operations.plugin_install import PluginPreflight, PreviewStore
from app.services.operations.plugin_lifecycle import PluginLifecycle, local_migrations
from app.services.operations.plugin_loader import RecordedPlugin
from app.services.operations.plugin_management import (
    ManagementError,
    ManagementPolicy,
    PluginManagement,
    ReceiverDeployment,
)
from app.services.operations.plugin_operator_reads import operator_history
from app.services.operations.plugin_process import SHUTDOWN_SECONDS
from app.services.operations.plugin_read_sources import (
    ReadSourceDeployment,
    ToolReadHttp,
    read_source_ca_unused,
    read_source_transport,
)
from app.services.operations.plugin_registry import (
    PluginRegistrations,
    PluginRegistry,
    RegisteredDescriptor,
)
from app.services.operations.plugin_restart import (
    Boot,
    ManagedSupervisor,
    RestartContinuity,
    RestartUnavailable,
)
from app.services.operations.plugin_sending import ApprovedService, PluginSending, ToolTransfer
from app.services.operations.plugin_settings import (
    PluginConfiguration,
    ReceiverGrants,
    receiver_endpoint,
    receiver_grant,
)
from app.services.operations.plugin_state import (
    ActivationPointers,
    DatabaseCatalogStore,
    PluginStateStore,
)
from app.services.operations.plugin_state_storage import canonical_json, digest
from app.services.providers.plugin_imports import PluginImports
from app.services.providers.plugin_ingress import IngressHost
from app.services.providers.plugin_webhooks import PluginWebhooks, ReceiverPolicy
from app.services.readers.plugin_reading import PluginReaders
from app.services.synchronization.plugin_runtime import PluginRuntime, current_admission
from app.services.umay.plugin_tools import PluginTools, SourceCheck, ToolEntry


class PluginHost:
    def __init__(
        self,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
        supervisor: ManagedSupervisor,
        restart_sessions: RestartContinuity | None,
        approved_services: Mapping[tuple[str, str], ApprovedService],
    ):
        self.settings, self.sessions, self.supervisor = settings, sessions, supervisor
        self.boot_info: Boot | None = None
        self.restart_sessions = restart_sessions
        self._restart_lock = asyncio.Lock()
        self._requested_restart: str | None = None
        root, socket, uid = (
            settings.healthos_plugin_state_dir,
            settings.healthos_plugin_migration_socket,
            settings.healthos_plugin_helper_uid,
        )
        self.config = PluginConfiguration(
            sessions, settings.healthos_plugin_secrets_dir, root / "cache"
        )
        self.registry = PluginRegistry(require_dispatch=True)
        self.runtime = PluginRuntime(self.registry.snapshot)
        health = HostHealthReads(sessions, settings, lambda: self.readers.snapshot())
        self.contexts = Contexts(
            sessions, self.runtime, self.config, root / "archive-capacity", health
        )
        self.events, self.jobs = self.contexts.events, self.contexts.jobs
        state = PluginStateStore(sessions, ActivationPointers(root / "active"))
        self.lifecycle = PluginLifecycle(
            state=state,
            boot_generation=0,
            safe_mode=settings.healthos_plugins_safe_mode or not settings.healthos_plugins_enabled,
            loader=HostLoader(
                settings.healthos_plugin_code_dir,
                uid,
                app_version(),
                runtime=self.runtime,
                dispatch_factory=worker_dispatch,
            ),
            registry=self.registry,
            configuration=self.config,
            builder=self.contexts.builder,
            migrate=local_migrations(socket, uid),
            drain=self.runtime.drain,
            retire_code=retirement_client(socket, helper_uid=uid),
        )
        self.development = DevelopmentRuntime(
            settings, self.runtime, self.registry, self.contexts, app_version()
        )
        self.runtime.ready = self.active_plugin
        self.readers = ActiveReaderHost(
            self.runtime, self.contexts.read, verify_release=self.active_plugin, sessions=sessions
        )
        self.grants = ReceiverGrants(sessions, root / "grants")
        self.sending = PluginSending(
            sessions,
            self.runtime,
            self.contexts.call,
            approved_services,
        )
        self.sending.eligible = lambda owner: self.development.active(owner) is None
        self.tools = PluginTools(
            self.registry, self.runtime, self.tool_context, self.tool_destinations
        )
        self.tools.scoped_context = self.scoped_tool_context
        host = IngressHost(
            sessions,
            self.contexts.admission,
            self.registry,
            self.runtime,
            self.contexts.ingress,
            binding=lambda owner: self.contexts.writer(owner).binding,
            archive_context=self.contexts.archive_context,
        )
        self.imports = PluginImports(host)
        self.webhooks = PluginWebhooks(
            host, secret=self.secret, policy=self.receiver_policy, grants=self.grants
        )
        catalog = PluginCatalog(settings.healthos_plugin_registry, DatabaseCatalogStore(sessions))
        policy = ManagementPolicy(
            app_version(),
            receiver_owners=self.contexts.receiver_owners,
            receiver_deployment=self.deployment,
        )
        self.management = PluginManagement(
            PluginPreflight(catalog, PreviewStore(), root / "staging"),
            self.lifecycle,
            policy,
            grants=self.grants,
            sending=self.sending,
        )
        self.management.development_status = self.development.inventory
        self.management.source_status = self.source_status
        self.management.supported = self.supported
        self.management.request_restart = self.restart
        self.exports = PluginExport(self.runtime, self.contexts.call)
        self.operator = PluginOperator(
            sessions, self.config, self.imports, self.receiver_status, self.replay_scope
        )

    def configure_read_sources(self) -> None:
        settings = self.settings
        inventory = settings.healthos_plugin_read_source_inventory
        ca_file = settings.healthos_plugin_read_source_ca_file
        if inventory is None:
            if ca_file is not None:
                read_source_ca_unused()
            return
        protected = frozenset(
            str(host)
            for value in (settings.database_url, settings.codex_bridge_url)
            if (host := urlsplit(value).hostname) is not None
        )
        self.management.read_sources.deployment = ReadSourceDeployment(
            lambda: deployment_inventory(inventory, protected),
            transport=read_source_transport(ca_file),
        )

    async def route_read_source(
        self,
        owner: PluginRegistrations,
        deadline: float,
        *,
        authorized: Callable[[], bool] | None = None,
    ):
        plugin_id = owner.plugin_id
        if self.lifecycle.safe_mode or self.development.active(plugin_id) is not None:
            return None
        record, _ = self.contexts.record(plugin_id)
        if "read_source" not in record.manifest or record.archive_sha256 != owner.archive_sha256:
            return None
        active = self.runtime.work_guard(plugin_id)
        return await self.management.read_sources.bind(
            plugin_id,
            record.archive_sha256,
            record.generation,
            deadline,
            active if authorized is None else lambda: active() and authorized(),
        )

    def readonly_db(self, owner: str) -> Database:
        return Database(self.sessions, owner, readonly=True)

    async def boot(self):
        """Recover local journals before examining release records or importing any code."""
        self.configure_read_sources()
        await self.config.reconcile_pending()
        try:
            self.boot_info = await asyncio.to_thread(self.supervisor.probe)
        except RestartUnavailable:
            self.boot_info = None
        results = ()
        if self.boot_info is not None:
            self.lifecycle.boot_generation = self.boot_info.generation
            results = await self.lifecycle.boot()
        # Unmanaged web starts have no durable generation for importing installed code.
        await self.development.boot(safe_mode=self.lifecycle.safe_mode)
        return results

    async def active_plugin(self, owner: str):
        return self.development.active(owner) or await self.lifecycle.active_plugin(owner)

    async def load_operator(self, plugin_id: str | None = None):
        if self.lifecycle.safe_mode:
            return
        owners = (plugin_id,) if plugin_id else await self.lifecycle.state.active_ids()
        for owner in owners:
            await self.lifecycle.load_operator(owner)

    def close_admissions(self) -> None:
        self.lifecycle.close_admissions()

    async def shutdown(self):
        self.close_admissions()
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + SHUTDOWN_SECONDS
        if (self.lifecycle.needs_reconciliation or self.development.loaded) and isinstance(
            self.supervisor, ManagedSupervisor
        ):
            remaining = await asyncio.to_thread(self.supervisor.shutdown_remaining)
            if remaining is not None:
                deadline = min(deadline, started + remaining)
        async with asyncio.TaskGroup() as group:
            group.create_task(self.development.shutdown(deadline=deadline))
            group.create_task(self.lifecycle.shutdown(deadline=deadline))

    async def supported(self, actor: str) -> bool:
        return bool(
            self.settings.healthos_plugins_enabled
            and self.boot_info is not None
            and self.restart_sessions
            and self.restart_sessions.sessions.remaining_for_digest(actor) > 0
            and await asyncio.to_thread(
                self.supervisor.activation_supported,
                self.settings.healthos_plugin_migration_socket,
                self.settings.healthos_plugin_helper_uid,
            )
        )

    async def restart(self, operation: str, actor: str) -> None:
        if self.restart_sessions is None:
            raise ManagementError("unsupported_runtime")
        async with self._restart_lock:
            if self._requested_restart == operation:
                return
            try:
                await self.restart_sessions.restart(self.supervisor, UUID(operation), actor)
            except RestartUnavailable:
                raise ManagementError("unsupported_runtime") from None
            self._requested_restart = operation

    def tool_destinations(
        self, owner: PluginRegistrations, descriptor: RegisteredDescriptor
    ) -> tuple[str, ...]:
        if self.development.active(owner.plugin_id) is not None:
            return ("local",)
        targets = tuple(
            service.endpoint
            for (plugin, _), service in self.sending.services.items()
            if plugin == owner.plugin_id
            and self.contexts.record(plugin)[1].get(service.setting) == service.endpoint
        )
        return targets or ("local",)

    @asynccontextmanager
    async def scoped_tool_context(
        self,
        entry: ToolEntry,
        destination: str,
        arguments: Mapping,
        authorized: Callable[[], bool],
        *,
        watch_source: Callable[[SourceCheck], None] | None = None,
    ) -> AsyncIterator[BrokerContext]:
        owner = entry.owner.plugin_id
        if entry.descriptor.registration.effect == "read":
            admission = current_admission(owner)
            if admission is None or admission.published is not entry.owner or not authorized():
                raise ManagementError("plugin_unavailable")
            with self.contexts.read_tool(owner, authorized) as call:
                approved = await self.route_read_source(
                    entry.owner, admission.deadline, authorized=authorized
                )
                if not authorized():
                    raise ManagementError("plugin_unavailable")
                if approved is not None:
                    http = ToolReadHttp(approved)
                    call.read_source_url = approved.binding.endpoint
                    call.http = http
                    if watch_source is not None:
                        watch_source(http.approval_current)
                yield cast(BrokerContext, call)
            return
        if destination in {"", "local"}:
            yield self.tool_context(entry.owner, entry.descriptor, destination)
            return
        if self.development.active(owner) is not None or not authorized():
            raise ManagementError("destination_unavailable")
        senders = [
            name
            for (plugin, name), service in self.sending.services.items()
            if plugin == owner and service.endpoint == destination
        ]
        if len(senders) != 1:
            raise ManagementError("destination_unavailable")
        async with self.sending.tool_http(
            owner,
            senders[0],
            transfer=ToolTransfer(
                destination,
                entry.descriptor.registration.local_id,
                digest(canonical_json(arguments)),
            ),
            authorized=authorized,
        ) as http:
            yield self.contexts.call(owner, http)

    def tool_context(
        self, owner: PluginRegistrations, descriptor: RegisteredDescriptor, destination: str
    ) -> CallContext:
        if descriptor.registration.effect == "read":
            return self.contexts.read(owner.plugin_id)
        return self.contexts.call(owner.plugin_id)

    async def source_status(self, owner: str):
        snapshot = self.readers.snapshot()
        return await snapshot.source_status(owner, archive_window())

    async def sources(self, owner: str):
        published = self.registry.snapshot().get(owner)
        if published is None:
            return ()
        bindings = dict.fromkeys(item.binding for item in published.descriptors if item.binding)
        snapshot = self.readers.snapshot()
        readers = PluginReaders(
            [item for item in snapshot.plugins.readers if item.binding.plugin_id == owner]
        )
        devices = await readers.devices(archive_window())
        metadata = []
        for binding in bindings:
            owned = {
                item.identity: item
                for item in devices
                if (item.identity.source, item.identity.provider)
                == (binding.source_code, binding.provider)
            }
            counts = Counter()
            for item in owned.values():
                counts.update(item.record_counts)
            metadata.append(
                ReceiverSource(
                    plugin_id=owner,
                    source_code=binding.source_code,
                    provider=binding.provider,
                    key_prefix=binding.key_prefix,
                    first_import=min(
                        (d.first_import for d in owned.values() if d.first_import), default=None
                    ),
                    last_import=max(
                        (d.last_import for d in owned.values() if d.last_import), default=None
                    ),
                    last_data=max(
                        (d.last_data for d in owned.values() if d.last_data), default=None
                    ),
                    channels=tuple(
                        sorted({channel for d in owned.values() for channel in d.channels})
                    ),
                    record_counts=dict(counts),
                )
            )
        return tuple(metadata)

    async def deployment(self, owner: str, handler: str) -> ReceiverDeployment:
        published = self.registry.snapshot().get(owner)
        descriptor = (
            next((r for r in published.receivers if r["handler"] == handler), None)
            if published
            else None
        )
        if not descriptor or self.development.active(owner) is not None:
            return ReceiverDeployment()
        record, _ = self.contexts.record(owner)
        scope = await self.config.scope(owner, record.manifest)
        values = (await self.config.inspect(scope))["values"]
        body = values.get("receiver_max_body_bytes", descriptor["max_body_bytes"])
        rate = values.get("receiver_requests_per_minute", descriptor["requests_per_minute"])
        candidate = values.get("receiver_endpoint_uri")
        endpoint = None
        if isinstance(candidate, str) and candidate:
            try:
                endpoint = receiver_endpoint(candidate, path=descriptor["path"])
            except ValueError:
                pass
        return ReceiverDeployment(
            endpoint=endpoint,
            handler_enabled=values.get("receiver_enabled") is True,
            effective_max_body_bytes=min(descriptor["max_body_bytes"], body)
            if type(body) is int and body > 0
            else descriptor["max_body_bytes"],
            effective_requests_per_minute=min(descriptor["requests_per_minute"], rate)
            if type(rate) is int and rate > 0
            else descriptor["requests_per_minute"],
        )

    async def public_lookup(self, endpoint: str):
        path = urlsplit(endpoint).path
        for owner, published in self.registry.snapshot().items():
            for receiver in published.receivers:
                if receiver["path"] != path:
                    continue
                record, _ = self.contexts.record(owner)
                info = await self.deployment(owner, receiver["handler"])
                if record.receiver_owner and info.handler_enabled and info.endpoint == endpoint:
                    return receiver_grant(
                        owner, record.receiver_owner, cast(PublicReceiver, dict(receiver)), endpoint
                    )
        return None

    async def receiver_policy(self, owner: str, handler: str) -> ReceiverPolicy:
        published = self.registry.snapshot().get(owner)
        if published is None or await self.lifecycle.active_plugin(owner) is None:
            return ReceiverPolicy(enabled=False)
        if not any(r["handler"] == handler for r in published.receivers):
            return ReceiverPolicy()
        deployment = await self.deployment(owner, handler)
        return ReceiverPolicy(
            enabled=deployment.handler_enabled,
            check_public_endpoint=True,
            endpoint=deployment.endpoint,
            max_body_bytes=deployment.effective_max_body_bytes,
            authorized_per_minute=deployment.effective_requests_per_minute,
            unauthorized_per_minute=deployment.effective_requests_per_minute,
        )

    async def secret(self, owner: str, name: str):
        record, _ = self.contexts.record(owner)
        return await self.config.secrets(owner, record.manifest).read(name)

    async def receiver_status(self, owner: str) -> ReceiverStatus:
        published = self.registry.snapshot().get(owner)
        enabled = granted = token = False
        if published and await self.lifecycle.active_plugin(owner) is not None:
            for item in published.receivers:
                info = await self.deployment(owner, item["handler"])
                enabled |= info.handler_enabled
                grant = await self.public_lookup(info.endpoint) if info.endpoint else None
                granted |= bool(
                    grant and await self.grants.allows(grant, handler_enabled=info.handler_enabled)
                )
                token |= await self.secret(owner, item["secret"]) is not None
        return ReceiverStatus(handler_enabled=enabled, public_grant=granted, token_present=token)

    async def _retained_receiver_status(self, owner: str, record: RecordedPlugin) -> ReceiverStatus:
        receivers = record.manifest.get("public_receivers", ())
        if not receivers:
            return ReceiverStatus()
        scope = await self.config.scope(owner, record.manifest)
        configuration = await self.config.inspect(scope)
        values = configuration["values"]
        enabled = values.get("receiver_enabled") is True
        token = any(configuration["secrets_present"].get(item["secret"]) for item in receivers)
        endpoint = values.get("receiver_endpoint_uri")
        granted = False
        if enabled and isinstance(endpoint, str) and record.receiver_owner:
            for descriptor in receivers:
                try:
                    grant = receiver_grant(owner, record.receiver_owner, descriptor, endpoint)
                except ValueError:
                    continue
                if await self.grants.allows(grant, handler_enabled=True):
                    granted = True
                    break
        return ReceiverStatus(handler_enabled=enabled, public_grant=granted, token_present=token)

    async def status(self, owner: str, *, retained_only: bool = False) -> OperatorStatusFields:
        retained = await operator_history(self.sessions, owner)
        if retained_only:
            binding = (
                await self.lifecycle.state.operator_release(owner)
                if retained.active and not self.lifecycle.safe_mode
                else None
            )
            active = binding is not None
            flags = (
                await self._retained_receiver_status(owner, binding[1])
                if binding
                else ReceiverStatus()
            )
        else:
            flags = await self.receiver_status(owner)
            active = retained.active and await self.lifecycle.active_plugin(owner) is not None
        return {
            "handler_enabled": flags.handler_enabled,
            "public_grant": flags.public_grant,
            "ingress_verified": flags.ingress_verified,
            "token_present": flags.token_present,
            "installed": retained.installed,
            "active": active,
            "imports": retained.imports,
        }

    @asynccontextmanager
    async def replay_scope(self, owner: str):
        published = self.registry.snapshot().get(owner)
        if published is None:
            raise ValueError("plugin_unavailable")
        async with self.runtime.admit(owner, expected=published):
            normalizers = {
                item.registration.local_id: item.registration.callback
                for item in published.descriptors
                if item.interface == "normalizers"
            }
            yield ReplayBinding(self.contexts.call(owner), normalizers)


def build_plugin_host(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    *,
    supervisor: ManagedSupervisor | None = None,
    safe_mode: bool | None = None,
    restart_sessions: RestartContinuity | None = None,
    approved_services: Mapping[tuple[str, str], ApprovedService] | None = None,
) -> PluginHost:
    managed = supervisor or (
        ManagedSupervisor.from_environment()
        if settings.healthos_plugin_managed_restart == "auto"
        else ManagedSupervisor(None)
    )
    if safe_mode and not settings.healthos_plugins_safe_mode:
        settings = settings.model_copy(update={"healthos_plugins_safe_mode": True})
    return PluginHost(settings, sessions, managed, restart_sessions, approved_services or {})
