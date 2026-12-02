"""Private release imports resolve only verified sources and refuse unsafe setup results."""

import hashlib
import importlib
import os
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest
from test_plugin_registry import builder

from app.services.operations.plugin_loader import (
    PluginLoadError,
    PrivateModules,
    RecordedPlugin,
    private_entry,
    setup_plugin,
    verify_tree,
)

TOP = "synthetic_private_pkg"


def write_tree(root: Path, files: dict[str, str]) -> dict[str, str]:
    inventory = {}
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        inventory[name] = hashlib.sha256(body.encode()).hexdigest()
    return inventory


@pytest.fixture
def private_tree(tmp_path):
    files = {
        f"{TOP}/__init__.py": "from synthetic_private_pkg.helper import VALUE\n",
        f"{TOP}/helper.py": "VALUE = 41\n",
        f"{TOP}/entry.py": (
            "import json\n"
            "from . import helper\n"
            "import synthetic_private_pkg.helper as absolute\n"
            "RESULT = helper.VALUE + 1\n"
            "SAME = absolute is helper\n"
            "ENCODED = json.dumps(RESULT)\n"
        ),
        f"{TOP}/data/notes.txt": "not python\n",
    }
    inventory = write_tree(tmp_path, files)
    inventory[f"{TOP}/data"] = "directory"
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    with ExitStack() as stack:
        stack.callback(os.close, fd)
        modules = PrivateModules(tmp_path, fd, inventory, TOP)
        modules.install(stack)
        yield modules, inventory, tmp_path


def test_private_modules_import_verified_sources_under_a_unique_prefix(private_tree):
    modules, _, root = private_tree
    entry = importlib.import_module(modules.prefix + f".{TOP}.entry")
    assert entry.RESULT == 42 and entry.SAME is True and entry.ENCODED == "42"
    assert entry.__file__ == str(root / TOP / "entry.py")
    assert TOP not in sys.modules
    namespace = importlib.import_module(modules.prefix + f".{TOP}.data")
    assert namespace.__spec__.submodule_search_locations is not None
    modules.close()
    assert not any(name.startswith(modules.prefix) for name in sys.modules)
    assert modules not in sys.meta_path


def test_private_modules_refuse_unlisted_or_rewritten_sources(private_tree):
    modules, _, root = private_tree
    (root / TOP / "helper.py").write_text("VALUE = 0\n")
    with pytest.raises(PluginLoadError, match="^plugin_origin_mismatch$"):
        importlib.import_module(modules.prefix + f".{TOP}.helper")
    (root / TOP / "helper.py").write_text("VALUE = 41\n")
    with pytest.raises(ModuleNotFoundError, match="plugin_module_unavailable"):
        importlib.import_module(modules.prefix + f".{TOP}.missing")
    assert modules.find_spec("unrelated.module") is None


def test_ambiguous_package_and_module_sources_are_refused(tmp_path):
    inventory = write_tree(tmp_path, {"dual/__init__.py": "", "dual.py": ""})
    modules = PrivateModules(tmp_path, -1, inventory, "dual")
    with pytest.raises(ModuleNotFoundError, match="plugin_module_unavailable"):
        modules.find_spec(modules.prefix + ".dual")


def test_module_without_spec_is_refused(tmp_path):
    modules = PrivateModules(tmp_path, -1, {}, "absent")
    module = type(sys)("detached")
    module.__spec__ = None
    with pytest.raises(PluginLoadError, match="^plugin_origin_mismatch$"):
        modules.exec_module(module)
    assert modules.create_module(None) is None


def test_entry_point_cannot_shadow_importable_top_level_module(tmp_path):
    manifest = {"entrypoint": "json.decoder:setup"}
    with pytest.raises(PluginLoadError, match="^plugin_origin_mismatch$"):
        private_entry(tmp_path, -1, {}, manifest)
    modules, module, attribute = private_entry(
        tmp_path, -1, {}, {"entrypoint": f"{TOP}.entry:setup"}
    )
    assert (module, attribute, modules.top) == (f"{TOP}.entry", "setup", TOP)


@pytest.mark.parametrize(
    "record",
    [
        RecordedPlugin("Bad Id", "1.0.0", "a" * 64, "b" * 64, {}, 1),
        RecordedPlugin("example.daily", "1.0.0", "short", "b" * 64, {}, 1),
        RecordedPlugin("example.daily", "1.0.0", "a" * 64, "B" * 64, {}, 1),
        RecordedPlugin("example.daily", "1.0.0", "a" * 64, "b" * 64, {}, 0),
    ],
    ids=["plugin-id", "archive-digest", "manifest-digest", "generation"],
)
def test_malformed_release_records_are_invalidated_before_reading(tmp_path, record):
    with ExitStack() as stack:
        with pytest.raises(PluginLoadError, match="^candidate_invalidated$"):
            verify_tree(tmp_path, os.geteuid(), "0.3.0", record, stack)


SETUPS = {
    "valid": "def setup(ctx):\n    return None\n",
    "hooks": (
        "class Hooks:\n"
        "    async def start(self): pass\n"
        "    async def stop(self): pass\n"
        "def setup(ctx):\n    return Hooks()\n"
    ),
    "async-setup": "async def setup(ctx):\n    return None\n",
    "not-callable": "setup = 3\n",
    "sync-hooks": (
        "class Hooks:\n"
        "    def start(self): pass\n"
        "    def stop(self): pass\n"
        "def setup(ctx):\n    return Hooks()\n"
    ),
    "coroutine": "async def later():\n    return None\ndef setup(ctx):\n    return later()\n",
}


@pytest.mark.parametrize("kind", list(SETUPS))
def test_setup_must_be_synchronous_and_return_async_hooks(tmp_path, kind):
    inventory = write_tree(
        tmp_path, {"setup_pkg/__init__.py": "", "setup_pkg/entry.py": SETUPS[kind]}
    )
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    with ExitStack() as stack:
        stack.callback(os.close, fd)
        modules = PrivateModules(tmp_path, fd, inventory, "setup_pkg")
        modules.install(stack)
        pending = builder(["routes"])
        if kind in {"valid", "hooks"}:
            hooks = setup_plugin(modules, "setup_pkg.entry", "setup", pending)
            assert (hooks is None) == (kind == "valid")
        else:
            with pytest.raises(PluginLoadError, match="^setup_failed$"):
                setup_plugin(modules, "setup_pkg.entry", "setup", pending)
