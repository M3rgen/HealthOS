"""Injective names and bounded checks of declared plugin files."""

import errno
import hashlib
import ipaddress
import os
import re
import stat
import sys
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from app.core.plugin_types import DEFAULT_BUDGETS, MigrationFile
from app.core.plugin_validation import MANIFEST_BYTES, PluginValidationError, decode_document, fail

PLUGIN_ID = re.compile(r"(?!.*--)[a-z][a-z0-9-]{0,14}[a-z0-9]\.[a-z][a-z0-9-]{0,14}[a-z0-9]")
LOCAL_ID = re.compile(r"[a-z][a-z0-9-]{0,47}")
MIME_TYPES = {
    ".js": "text/javascript",
    ".css": "text/css",
    ".png": "image/png",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
}


def sql_prefix(plugin_id: str) -> str:
    if PLUGIN_ID.fullmatch(plugin_id) is None:
        fail("invalid_plugin_id")
    return "plg_" + plugin_id.replace("-", "_").replace(".", "__") + "_"


def sql_name(plugin_id: str, suffix: str) -> str:
    if re.fullmatch(r"[a-z][a-z0-9_]*", suffix) is None:
        fail("invalid_sql_suffix")
    name = sql_prefix(plugin_id) + suffix
    if len(name.encode()) > 63:
        fail("sql_name_limit")
    return name


def tool_name(plugin_id: str, local_id: str) -> str:
    if LOCAL_ID.fullmatch(local_id) is None or "--" in local_id:
        fail("invalid_local_id")
    name = sql_prefix(plugin_id) + local_id.replace("-", "_")
    if len(name) > 64:
        fail("tool_name_limit")
    return name


def unique_names(
    plugin_ids: Iterable[str], tools: Mapping[str, Iterable[str]] | None = None
) -> None:
    ids, sql, names = set(), set(), set()
    for plugin_id in plugin_ids:
        prefix = sql_prefix(plugin_id)
        if plugin_id in ids or prefix in sql:
            fail("plugin_identity_collision")
        ids.add(plugin_id)
        sql.add(prefix)
        for local in (tools or {}).get(plugin_id, ()):
            name = tool_name(plugin_id, local)
            if name in names:
                fail("tool_identity_collision")
            names.add(name)


def validate_hostname(host: str) -> str:
    if len(host) > 253 or host != host.lower() or "." not in host:
        fail("invalid_hostname")
    labels = host.split(".")
    if any(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", x) is None for x in labels):
        fail("invalid_hostname")
    if labels[-1].isdigit() or all(re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", x) for x in labels):
        fail("numeric_hostname")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    fail("numeric_hostname")
    return ""


def repository_coordinates(repository: str) -> tuple[str, str]:
    if len(repository) > 512:
        fail("repository_limit")
    match = re.fullmatch(
        r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9_.-]+)", repository
    )
    if match is None:
        fail("invalid_repository")
    owner, name = match.groups()
    if name in {".", ".."} or name.lower().endswith(".git"):
        fail("invalid_repository")
    return owner, name


def relative_path(value: str) -> PurePosixPath:
    if (
        not value
        or len(value.encode()) > 240
        or "\\" in value
        or "\x00" in value
        or any(part in {"", ".", ".."} for part in value.split("/"))
        or PurePosixPath(value).is_absolute()
    ):
        fail("invalid_relative_path")
    return PurePosixPath(value)


if sys.platform != "win32":  # POSIX-only; Windows hosts still import the app (installer tests)
    DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def open_directory(part: str, parent: int, create: bool) -> int:
    try:
        return os.open(part, DIRECTORY_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        if not create:
            raise
    try:
        os.mkdir(part, mode=0o700, dir_fd=parent)
    except FileExistsError:
        pass
    return os.open(part, DIRECTORY_FLAGS, dir_fd=parent)


def system_directory_parts(anchor: str, parts: tuple[str, ...]) -> tuple[str, ...]:
    """Recognize macOS root aliases only when they name the known system directory."""
    if sys.platform != "darwin" or anchor != "/" or parts[:1] not in {("tmp",), ("var",)}:
        return parts
    name = parts[0]
    try:
        target = os.readlink(Path("/") / name)
    except OSError:
        return parts
    return ("private", *parts) if target in {f"private/{name}", f"/private/{name}"} else parts


@contextmanager
def pinned_directory(
    path: Path | int, *, dir_fd: int | None = None, create: bool = False
) -> Iterator[int]:
    """Walk from an open anchor, rejecting links at every candidate component."""
    if isinstance(path, int):
        current, parts = os.dup(path), ()
    else:
        anchor = path.anchor or "."
        parts = system_directory_parts(anchor, path.parts[1:] if path.anchor else path.parts)
        current = os.open(anchor, DIRECTORY_FLAGS, dir_fd=dir_fd)
    try:
        for part in parts:
            child = open_directory(part, current, create)
            os.close(current)
            current = child
        yield current
    finally:
        os.close(current)


def read_regular_file(path: Path, limit: int, *, dir_fd: int | None = None) -> bytes:
    """Pin a nonblocking, no-follow regular input before inspecting or reading it."""
    with pinned_directory(path.parent, dir_fd=dir_fd) as parent:
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            fail("non_regular_input")
        if metadata.st_size > limit:
            fail("input_size_limit")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            fail("input_size_limit")
        return raw
    finally:
        os.close(descriptor)


@contextmanager
def pinned_project(root: Path | int) -> Iterator[int]:
    try:
        with pinned_directory(root) as directory:
            yield directory
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise PluginValidationError("symlink_or_non_directory") from None
        raise PluginValidationError("missing_or_unreadable_file") from None


def read_project_file(root: Path | int, value: str, limit: int) -> bytes:
    path = Path(relative_path(value))
    with pinned_project(root) as directory:
        return read_regular_file(path, limit, dir_fd=directory)


def frontend_assets(frontend: Mapping) -> frozenset[str]:
    """The authenticated route can serve exactly this union of declared paths."""
    paths = frozenset(
        [frontend["module"], *frontend.get("styles", []), *frontend.get("assets", [])]
    )
    if len(paths) > 512 or len({path.casefold() for path in paths}) != len(paths):
        fail("asset_collision_or_limit")
    for path in paths:
        relative_path(path)
        if not path.startswith("frontend/") or PurePosixPath(path).suffix not in MIME_TYPES:
            fail("invalid_asset_type")
    if not frontend["module"].endswith(".js") or any(
        not path.endswith(".css") for path in frontend.get("styles", [])
    ):
        fail("invalid_asset_type")
    return paths


def validate_frontend_descriptor(frontend: Mapping) -> None:
    frontend_assets(frontend)
    for path in frontend["strings"].values():
        relative_path(path)
        if not path.endswith(".json"):
            fail("invalid_locale_file")


def check_frontend(root: Path | int, frontend: Mapping, *, deadline: float | None = None) -> None:
    for path in sorted(frontend_assets(frontend)):
        check_deadline(deadline)
        read_project_file(root, path, DEFAULT_BUDGETS.code_file_bytes)
    frontend_strings(root, frontend, deadline=deadline)


def frontend_strings(
    root: Path | int,
    frontend: Mapping,
    *,
    inventory: Mapping[str, str] | None = None,
    deadline: float | None = None,
) -> dict[str, dict[str, str]]:
    dictionaries: dict[str, dict[str, str]] = {}
    for language, path in frontend["strings"].items():
        check_deadline(deadline)
        raw = read_project_file(root, path, MANIFEST_BYTES)
        if inventory is not None and hashlib.sha256(raw).hexdigest() != inventory.get(path):
            fail("locale_file_changed")
        data = decode_document(raw, deadline=deadline)
        if not isinstance(data, dict) or any(not isinstance(x, str) for x in data.values()):
            fail("invalid_locale_dictionary")
        if {"__proto__", "constructor", "prototype"} & data.keys():
            fail("reserved_locale_key")
        dictionaries[language] = data
    if dictionaries["en"].keys() != dictionaries["tr"].keys():
        fail("locale_key_mismatch")
    return dictionaries


def check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        fail("document_deadline")


def revision_files(
    directory: int, folder: Path, deadline: float | None, budget: Iterator[int]
) -> Iterator[tuple[str, bytes]]:
    """Inspect and read each entry relative to the directory being enumerated."""
    with os.scandir(directory) as entries:
        for entry in entries:
            check_deadline(deadline)
            if next(budget, None) is None:
                fail("migration_limit")
            path = (folder / entry.name).as_posix()
            relative_path(path)
            if entry.is_dir(follow_symlinks=False):
                with pinned_directory(Path(entry.name), dir_fd=directory) as child:
                    yield from revision_files(child, Path(path), deadline, budget)
            elif not entry.is_file(follow_symlinks=False):
                fail("invalid_migration_file")
            elif entry.name.endswith(".py"):
                yield (
                    path,
                    read_regular_file(
                        Path(entry.name), DEFAULT_BUDGETS.code_file_bytes, dir_fd=directory
                    ),
                )


def migration_inventory(
    root: Path | int, migrations: Mapping | None, *, deadline: float | None = None
) -> list[MigrationFile]:
    if migrations is None:
        return []
    folder = Path(relative_path(migrations["directory"]))
    inventory: list[MigrationFile] = []
    total = 0
    budget = iter(range(DEFAULT_BUDGETS.code_entries))
    try:
        with (
            pinned_directory(root) as project,
            pinned_directory(folder, dir_fd=project) as directory,
        ):
            for path, raw in revision_files(directory, folder, deadline, budget):
                total += len(raw)
                if len(inventory) >= 1024 or total > DEFAULT_BUDGETS.code_uncompressed_bytes:
                    fail("migration_limit")
                inventory.append({"path": path, "sha256": hashlib.sha256(raw).hexdigest()})
    except OSError:
        raise PluginValidationError("missing_migrations") from None
    if not inventory:
        fail("missing_migrations")
    return sorted(inventory, key=lambda item: item["path"])


def check_entrypoint(root: Path | int, entrypoint: str) -> None:
    module = entrypoint.split(":")[0].replace(".", "/")
    count = 0
    with pinned_directory(root) as directory:
        for name in (module + ".py", module + "/__init__.py"):
            try:
                read_regular_file(
                    Path(relative_path(name)), DEFAULT_BUDGETS.code_file_bytes, dir_fd=directory
                )
            except FileNotFoundError:
                continue
            except OSError:
                raise PluginValidationError("symlink_or_non_directory") from None
            count += 1
    if count != 1:
        fail("missing_or_ambiguous_entrypoint")
