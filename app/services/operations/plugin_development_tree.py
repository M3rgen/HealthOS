"""Hash and pin an explicitly trusted local development tree."""

import hashlib
import json
import time
from contextlib import ExitStack
from pathlib import Path

from app.core.plugin_code import tree_inventory
from app.core.plugin_manifest import read_manifest
from app.core.plugin_paths import frontend_assets, pinned_directory, read_regular_file
from app.core.plugin_types import DEFAULT_BUDGETS
from app.core.plugin_validation import MANIFEST_BYTES
from app.core.plugin_versions import is_compatible
from app.services.operations.plugin_loader import PluginLoadError, RecordedPlugin


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def checkout_tree(
    path: Path, version: str, stack: ExitStack
) -> tuple[RecordedPlugin, int, dict[str, str]]:
    root = stack.enter_context(pinned_directory(path))
    raw = read_regular_file(Path("healthos-plugin.toml"), MANIFEST_BYTES, dir_fd=root)
    manifest = read_manifest(
        raw, root=root, deadline=time.monotonic() + DEFAULT_BUDGETS.code_extract_seconds
    )
    if not is_compatible(dict(manifest["compatibility"]), version):
        raise PluginLoadError("incompatible_plugin")
    top = manifest["entrypoint"].split(".")[0].split(":")[0]
    try:
        with pinned_directory(Path(top), dir_fd=root) as directory:
            inventory = {
                f"{top}/{name}": value for name, value in tree_inventory(directory).items()
            }
            inventory[top] = "directory"
    except FileNotFoundError:
        inventory = {}
    try:
        data = read_regular_file(Path(top + ".py"), DEFAULT_BUDGETS.code_file_bytes, dir_fd=root)
        inventory[top + ".py"] = digest(data)
    except FileNotFoundError:
        pass
    if frontend := manifest.get("frontend"):
        for asset in frontend_assets(frontend).union(
            (frontend["strings"]["tr"], frontend["strings"]["en"])
        ):
            inventory[asset] = digest(
                read_regular_file(Path(asset), DEFAULT_BUDGETS.code_file_bytes, dir_fd=root)
            )
    inventory["healthos-plugin.toml"] = digest(raw)
    tree_hash = digest(json.dumps(inventory, sort_keys=True).encode())
    # Keep the generation JS-safe. The full digest identifies the exact development tree.
    generation = 2**52 + int(tree_hash[:13], 16)
    record = RecordedPlugin(
        manifest["id"], manifest["version"], tree_hash, digest(raw), manifest, generation
    )
    return record, root, inventory
