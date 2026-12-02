"""Verified, private startup of one recorded API-1 plugin release."""

from __future__ import annotations

import asyncio
import builtins
import hashlib
import importlib
import importlib.util
import inspect
import os
import sys
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from importlib.abc import Loader, MetaPathFinder
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType
from typing import Protocol, cast
from uuid import uuid4

from app.core.plugin_code import DIGEST, installed_tree
from app.core.plugin_manifest import read_manifest
from app.core.plugin_paths import PLUGIN_ID, read_regular_file
from app.core.plugin_types import DEFAULT_BUDGETS, Budgets, Manifest
from app.core.plugin_validation import MANIFEST_BYTES, json_equal
from app.core.plugin_versions import is_compatible
from app.services.operations.plugin_registry import PluginRegistrations, RegistrationBuilder


class PluginLoadError(ValueError):
    """A value-free preflight, registration or lifecycle failure."""


@dataclass(frozen=True)
class RecordedPlugin:
    plugin_id: str
    version: str
    archive_sha256: str
    manifest_sha256: str
    manifest: Manifest
    generation: int
    receiver_owner: str | None = None


class LifecycleHooks(Protocol):
    async def start(self) -> None: ...
    async def stop(self) -> None: ...


class PrivateModules(MetaPathFinder, Loader):
    """Only resolve the private generation's imports from its verified, pinned Python sources."""

    def __init__(self, root: Path, fd: int, inventory: Mapping[str, str], top: str):
        self.root, self.fd, self.inventory, self.top = root, fd, inventory, top
        self.prefix = "_healthos_plugin_" + uuid4().hex

    def find_spec(
        self, fullname: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        if fullname == self.prefix:
            return ModuleSpec(fullname, self, is_package=True)
        if not fullname.startswith(self.prefix + "."):
            return None
        relative = fullname[len(self.prefix) + 1 :].replace(".", "/")
        package, module = relative + "/__init__.py", relative + ".py"
        sources = [name for name in (package, module) if name in self.inventory]
        if not sources and self.inventory.get(relative) == "directory":
            return ModuleSpec(fullname, self, is_package=True)
        if len(sources) != 1:
            raise ModuleNotFoundError("plugin_module_unavailable")
        source = sources[0]
        spec = ModuleSpec(
            fullname, self, origin=str(self.root / source), is_package=source == package
        )
        spec.has_location = True
        spec.loader_state = source
        return spec

    def create_module(self, spec: ModuleSpec) -> ModuleType | None:
        return None

    def exec_module(self, module: ModuleType) -> None:
        spec = module.__spec__
        if spec is None:
            raise PluginLoadError("plugin_origin_mismatch")
        source = spec.loader_state
        if source is None:  # Private root and namespace packages have no executable origin.
            return
        raw = read_regular_file(Path(source), DEFAULT_BUDGETS.code_file_bytes, dir_fd=self.fd)
        if hashlib.sha256(raw).hexdigest() != self.inventory[source]:
            raise PluginLoadError("plugin_origin_mismatch")
        module.__dict__["__builtins__"] = vars(builtins) | {"__import__": self.package_import}
        exec(compile(raw, str(self.root / source), "exec", dont_inherit=True), module.__dict__)

    def package_import(
        self,
        name: str,
        globals: dict | None = None,
        locals: dict | None = None,
        fromlist: Sequence[str] = (),
        level: int = 0,
    ) -> ModuleType:
        # Also support absolute self-imports without giving this release a public sys.modules name.
        if level or (name != self.top and not name.startswith(self.top + ".")):
            return __import__(name, globals, locals, fromlist, level)
        result = __import__(self.prefix + "." + name, globals, locals, fromlist, level)
        return result if fromlist else sys.modules[self.prefix + "." + self.top]

    def install(self, stack: ExitStack) -> None:
        sys.meta_path.insert(0, self)
        stack.callback(self.close)

    def close(self) -> None:
        if self in sys.meta_path:
            sys.meta_path.remove(self)
        for name in tuple(sys.modules):
            if name == self.prefix or name.startswith(self.prefix + "."):
                sys.modules.pop(name, None)


def verify_tree(
    root: Path, helper_uid: int, version: str, record: RecordedPlugin, stack: ExitStack
) -> tuple[int, dict[str, str], Manifest]:
    if (
        not PLUGIN_ID.fullmatch(record.plugin_id)
        or not DIGEST.fullmatch(record.archive_sha256)
        or not DIGEST.fullmatch(record.manifest_sha256)
        or record.generation < 1
    ):
        raise PluginLoadError("candidate_invalidated")
    tree, inventory = stack.enter_context(
        installed_tree(root, record.archive_sha256, record.manifest_sha256, helper_uid)
    )
    raw = read_regular_file(Path("healthos-plugin.toml"), MANIFEST_BYTES, dir_fd=tree)
    manifest = read_manifest(raw, root=tree, plugin_id=record.plugin_id)
    if (
        hashlib.sha256(raw).hexdigest() != record.manifest_sha256
        or not json_equal(manifest, record.manifest)
        or manifest["version"] != record.version
        or not is_compatible(dict(manifest["compatibility"]), version)
    ):
        raise PluginLoadError("candidate_invalidated")
    return tree, inventory, manifest


def verify(
    root: Path, helper_uid: int, version: str, record: RecordedPlugin, stack: ExitStack
) -> tuple[PrivateModules, str, str]:
    tree, inventory, manifest = verify_tree(root, helper_uid, version, record, stack)
    return private_entry(root / record.archive_sha256, tree, inventory, manifest)


def private_entry(
    root: Path, tree: int, inventory: Mapping[str, str], manifest: Manifest
) -> tuple[PrivateModules, str, str]:
    module, attribute = manifest["entrypoint"].split(":")
    top = module.split(".")[0]
    if top in sys.modules or importlib.util.find_spec(top) is not None:
        raise PluginLoadError("plugin_origin_mismatch")
    return PrivateModules(root, tree, inventory, top), module, attribute


def setup_plugin(
    modules: PrivateModules, module: str, attribute: str, builder: RegistrationBuilder
) -> LifecycleHooks | None:
    entry = importlib.import_module(modules.prefix + "." + module)
    spec = entry.__spec__
    if (
        spec is None
        or spec.loader is not modules
        or not spec.origin
        or entry.__file__ != spec.origin
    ):
        raise PluginLoadError("plugin_origin_mismatch")
    setup = getattr(entry, attribute)
    if not callable(setup) or inspect.iscoroutinefunction(setup):
        raise PluginLoadError("setup_failed")
    hooks = setup(builder.context)
    if hooks is not None and not all(
        inspect.iscoroutinefunction(getattr(hooks, name, None)) for name in ("start", "stop")
    ):
        if inspect.iscoroutine(hooks):
            hooks.close()
        raise PluginLoadError("setup_failed")
    return cast(LifecycleHooks | None, hooks)


@dataclass
class LoadedPlugin:
    record: RecordedPlugin
    registrations: PluginRegistrations
    _stack: ExitStack
    _budgets: Budgets
    _tree_fd: int
    _asset_hashes: Mapping[str, str]
    strings: dict[str, dict[str, str]]
    _closed: bool = False

    async def read_asset(self, name: str) -> bytes:
        from app.services.operations.plugin_catalog import await_worker

        expected = self._asset_hashes.get(name)
        if self._closed or expected is None:
            raise PluginLoadError("asset_unavailable")

        def read(tree: int) -> bytes:
            raw = read_regular_file(Path(name), self._budgets.code_file_bytes, dir_fd=tree)
            if hashlib.sha256(raw).hexdigest() != expected:
                raise PluginLoadError("asset_unavailable")
            return raw

        # Pin the directory before yielding. Keep ownership until the file worker
        # has stopped, including cancellation while lifecycle drains this release.
        tree = os.dup(self._tree_fd)
        try:
            return await await_worker(asyncio.to_thread(read, tree))
        finally:
            os.close(tree)

    def close(self) -> None:
        """Release module names and the digest lease without calling plugin code."""
        self._closed = True
        self._stack.close()
