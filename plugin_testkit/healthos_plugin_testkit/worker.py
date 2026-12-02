"""Run a synthetic local project with the fixed worker and installed-tree checks."""

import asyncio
import hashlib
import json
import os
import shutil
from importlib.metadata import version
from pathlib import Path

from app.cli.plugin_authoring import check_project
from app.core.plugin_code import receipt_contents, tree_inventory
from app.core.plugin_manifest import validate_settings
from app.core.plugin_paths import pinned_project, read_project_file
from app.core.plugin_validation import MANIFEST_BYTES
from app.plugin_dispatch_adapters import worker_dispatch
from app.services.operations.plugin_loader import RecordedPlugin
from app.services.operations.plugin_registry import POLICIES, PluginRegistry, RegistrationBuilder
from app.services.operations.plugin_worker_loader import ApprovedRelease, WorkerLoader


class _HostSetup:
    """The host-side builder reconstructs descriptions without running setup code."""

    def add(self, *args, **kwargs):
        raise RuntimeError("host setup is unavailable")

    async def run(self, *args):
        raise RuntimeError("host setup is unavailable")


class PluginWorker:
    def __init__(self, root, *, host_version=None):
        self.root = root
        self.version = host_version or version("healthos")
        self.code = root / "code"
        self.code.mkdir(parents=True, mode=0o700)
        self.registry = PluginRegistry()
        self.generation = 0
        self.loaded = None

    def stage(self, project):
        """Stage a test-only release. The receipt binds this fixture's copied files."""
        project = Path(project).absolute()
        self.generation += 1
        staged = self.code / f"staged-{self.generation}"
        shutil.copytree(
            project,
            staged,
            symlinks=True,
            ignore=shutil.ignore_patterns(
                ".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"
            ),
        )
        manifest = check_project(staged)
        with pinned_project(staged) as directory:
            raw = read_project_file(directory, "healthos-plugin.toml", MANIFEST_BYTES)
        hashes = tree_inventory(staged)
        digest = hashlib.sha256(json.dumps(sorted(hashes.items())).encode()).hexdigest()
        archive = self.code / digest
        if archive.exists():
            shutil.rmtree(staged)
        else:
            tree_inventory(staged, seal=True)
            staged.rename(archive)
            receipt = self.code / (digest + ".tree-sha256")
            receipt.write_bytes(receipt_contents(digest, hashes))
            receipt.chmod(0o444)
        return RecordedPlugin(
            manifest["id"],
            manifest["version"],
            digest,
            hashlib.sha256(raw).hexdigest(),
            manifest,
            self.generation,
        )

    async def load(self, project, *, settings=None):
        await self.stop()
        record = await asyncio.to_thread(self.stage, project)
        schema = record.manifest.get(
            "settings_schema", {"type": "object", "properties": {}, "additionalProperties": False}
        )
        snapshot = validate_settings(schema, settings or {})
        builder = RegistrationBuilder(
            record.manifest, settings=snapshot, resources=_HostSetup(), work=_HostSetup()
        )
        self.loaded = await self.loader().start(
            record, builder, self.registry, approved=ApprovedRelease.from_record(record)
        )
        return self

    def loader(self) -> WorkerLoader:
        return WorkerLoader(self.code, os.geteuid(), self.version, dispatch_factory=worker_dispatch)

    async def call(self, interface, local_id, *, slot=None, args=(), context=None, seconds=15):
        if self.loaded is None:
            raise ValueError("plugin_not_loaded")
        for descriptor in self.loaded.registrations.descriptors:
            if descriptor.interface != interface or descriptor.registration.local_id != local_id:
                continue
            callback = (
                descriptor.registration.callback if slot is None else descriptor.options.get(slot)
            )
            if callback is None:
                raise ValueError("callback_unavailable")
            address = callback.address
            if context is None and address.slot not in POLICIES:
                context = {}
            return await self.loaded.call(
                address,
                list(args),
                context,
                deadline=asyncio.get_running_loop().time() + seconds,
            )
        raise ValueError("callback_unavailable")

    async def stop(self):
        if self.loaded is not None:
            await self.loaded.close()
            self.loaded = None

    async def close(self):
        try:
            await self.stop()
        finally:
            await asyncio.to_thread(self._unseal)

    def _unseal(self):
        for tree in self.code.iterdir():
            if tree.is_dir():
                for directory, _, _ in os.walk(tree):
                    Path(directory).chmod(0o700)
