"""Load an explicit developer checkout privately for one non-production process."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from pathlib import Path

from app.cli.plugin_authoring import verified_share_manifest
from app.cli.plugin_development import development_directory
from app.core.config import Settings
from app.core.plugin_manifest import validate_settings
from app.plugin_context import Contexts, HostLoader
from app.plugin_dispatch_adapters import worker_dispatch
from app.schemas.plugins import DevelopmentStatus, ShareDetails
from app.services.operations.plugin_catalog import await_worker
from app.services.operations.plugin_development_tree import checkout_tree
from app.services.operations.plugin_loader import PluginLoadError, RecordedPlugin
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.operations.plugin_registry import PluginRegistry
from app.services.operations.plugin_worker_loader import ApprovedRelease, WorkerPlugin
from app.services.operations.plugin_worker_ownership import worker_claim
from app.services.synchronization.plugin_runtime import PluginRuntime


def checkout(path: Path, version: str, stack: ExitStack) -> RecordedPlugin:
    return checkout_tree(development_directory(path), version, stack)[0]


def verified_share(path: Path, host_version: str, record: RecordedPlugin) -> ShareDetails | None:
    tag = "v" + record.version
    try:
        manifest = verified_share_manifest(path, tag=tag)
        if manifest != record.manifest:
            return None
        # A clean, retagged checkout may contain different code for the same version.
        # Compare the current backend and asset hashes with the actual serving generation.
        with ExitStack() as stack:
            current = checkout(path, host_version, stack)
        if current != record:
            return None
    except Exception:
        return None
    return {"repository": manifest["repository"], "version": record.version, "tag": tag}


class DevelopmentLoader(HostLoader):
    development = True


class DevelopmentRuntime:
    def __init__(
        self,
        settings: Settings,
        runtime: PluginRuntime,
        registry: PluginRegistry,
        contexts: Contexts,
        version: str,
    ):
        self.settings, self.runtime, self.registry = settings, runtime, registry
        self.contexts, self.version = contexts, version
        self.loaded: WorkerPlugin | None = None
        self.registrations_changed: Callable[[], Awaitable[None]] | None = None
        self._claim = ExitStack()
        self._watch: asyncio.Task[None] | None = None

    def active(self, owner: str) -> WorkerPlugin | None:
        item = self.loaded
        if item is None or not item.available or item.record.plugin_id != owner:
            return None
        return item if self.registry.snapshot().get(owner) is item.registrations else None

    async def inventory(self, include_share: bool) -> DevelopmentStatus | None:
        loaded = self.loaded
        path = self.settings.healthos_plugin_dev_dir
        if loaded is None or path is None or self.active(loaded.record.plugin_id) is None:
            return None
        record = loaded.record
        status: DevelopmentStatus = {
            "id": record.plugin_id,
            "version": record.version,
            "generation": record.generation,
            "archive_sha256": record.archive_sha256,
        }
        if include_share:
            share = await await_worker(
                asyncio.to_thread(verified_share, path, self.version, record)
            )
            if self.active(record.plugin_id) is not loaded:
                return None
            if share is not None:
                status["share"] = share
        return status

    async def boot(self, *, safe_mode: bool) -> None:
        if (
            safe_mode
            or self.settings.production
            or self.settings.healthos_plugins_safe_mode
            or not self.settings.healthos_plugins_enabled
        ):
            return
        path = self.settings.healthos_plugin_dev_dir
        if path is None or self.loaded is not None:
            return

        def inspect() -> RecordedPlugin:
            with ExitStack() as stack:
                return checkout(path, self.version, stack)

        try:
            record = await await_worker(asyncio.to_thread(inspect))
            owner = record.plugin_id
            if owner in self.registry.snapshot() or owner in self.contexts.candidates:
                raise PluginLoadError("development_identity_in_use")
            schema = record.manifest.get("settings_schema")
            values = validate_settings(schema, {}) if schema else {}
            builder = self.contexts.builder(record, values)
            self.contexts.development_owner = owner
            try:
                self._claim.enter_context(
                    worker_claim(self.settings.healthos_plugin_state_dir / "active", owner)
                )
                loader = DevelopmentLoader(
                    path.absolute(),
                    os.geteuid(),
                    self.version,
                    runtime=self.runtime,
                    dispatch_factory=worker_dispatch,
                )
                loaded = await loader.start(
                    record, builder, self.registry, approved=ApprovedRelease.from_record(record)
                )
                try:
                    if not loaded.available:
                        raise PluginLoadError("worker_start_failed")
                    self.registry.publish(loaded.registrations)
                except (ValueError, asyncio.CancelledError):
                    await loaded.close()
                    raise
                self.loaded = loaded
                self._watch = asyncio.create_task(self._withdraw_failed(loaded))
            finally:
                if self.loaded is None:
                    self._forget(owner)
        except (OSError, ValueError, WorkerUnavailable):
            raise PluginLoadError("development_load_failed") from None

    def _forget(self, owner: str) -> None:
        self._claim.close()
        self.contexts.development_owner = None
        self.contexts.candidates.pop(owner, None)

    async def _withdraw_failed(self, worker: WorkerPlugin) -> None:
        await worker.wait_unavailable()
        if self.loaded is not worker:
            return
        owner = worker.record.plugin_id
        self.registry.withdraw(owner)
        await worker.wait_closed()
        try:
            await self.runtime.drain(owner)
        finally:
            if self.loaded is worker:
                self.loaded = None
                self._forget(owner)
                if self.registrations_changed is not None:
                    await self.registrations_changed()

    async def shutdown(self, *, deadline: float) -> None:
        loaded = self.loaded
        if loaded is None:
            return
        owner = loaded.record.plugin_id
        self.loaded = None
        self.registry.withdraw(owner)
        if self._watch is not None:
            self._watch.cancel()
            await asyncio.gather(self._watch, return_exceptions=True)
        try:
            async with asyncio.timeout_at(deadline - 1):
                await self.runtime.drain(owner)
        except (ValueError, TimeoutError):
            pass
        finally:
            try:
                await loaded.close(deadline=deadline)
            finally:
                self._forget(owner)
