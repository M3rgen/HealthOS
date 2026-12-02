"""Ownership checks and content evidence shared by the promotion helper and plugin loader."""

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from app.core.plugin_paths import pinned_directory, system_directory_parts
from app.core.plugin_types import DEFAULT_BUDGETS

DIGEST = re.compile(r"[0-9a-f]{64}")
RECEIPT_BYTES = len(b"v1\n") + 3 * (64 + 1)


class PluginCodeError(ValueError):
    """An immutable code artifact failed its storage contract."""


@contextmanager
def configured_directory(path: Path, *, owner_uid: int | None = None) -> Iterator[int]:
    """Check each parent can only be replaced by the helper or the system administrator."""
    owner = os.geteuid() if owner_uid is None else owner_uid
    if not path.is_absolute() or ".." in path.parts:
        raise PluginCodeError("unsafe_configuration")
    parts = system_directory_parts(path.anchor, path.parts[1:])
    with pinned_directory(Path(path.anchor)) as anchor:
        current = os.dup(anchor)
        try:
            for part in parts:
                info = os.fstat(current)
                sticky_system = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
                if info.st_uid not in {0, owner} or (info.st_mode & 0o022 and not sticky_system):
                    raise PluginCodeError("unsafe_configuration")
                with pinned_directory(Path(part), dir_fd=current) as child:
                    replacement = os.dup(child)
                os.close(current)
                current = replacement
            leaf = os.fstat(current)
            if leaf.st_uid not in {0, owner} or leaf.st_mode & 0o022:
                raise PluginCodeError("unsafe_configuration")
            yield current
        finally:
            os.close(current)


def tree_inventory(
    root: Path | int,
    *,
    seal: bool = False,
    published: bool = False,
    private_root: bool = False,
    owner_uid: int | None = None,
) -> dict[str, str]:
    """Hash bounded files and persist bytes and permissions when sealing the tree."""
    owner = os.geteuid() if owner_uid is None else owner_uid
    entries: dict[str, str] = {}
    size = 0

    def walk(directory: int, prefix: str) -> None:
        nonlocal size
        metadata = os.fstat(directory)
        if metadata.st_uid != owner or (
            published
            and stat.S_IMODE(metadata.st_mode) != (0o700 if private_root and not prefix else 0o555)
        ):
            raise PluginCodeError("publication_failed")
        with os.scandir(directory) as children:
            for child in children:
                name = prefix + child.name
                if len(name.encode()) > 240 or len(entries) >= DEFAULT_BUDGETS.code_entries:
                    raise PluginCodeError("publication_failed")
                if child.is_dir(follow_symlinks=False):
                    entries[name] = "directory"
                    with pinned_directory(Path(child.name), dir_fd=directory) as subdir:
                        walk(subdir, name + "/")
                else:
                    with os.fdopen(
                        os.open(
                            child.name,
                            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                            dir_fd=directory,
                        ),
                        "rb",
                    ) as file:
                        info = os.fstat(file.fileno())
                        if (
                            not stat.S_ISREG(info.st_mode)
                            or info.st_nlink != 1
                            or info.st_uid != owner
                            or info.st_size > DEFAULT_BUDGETS.code_file_bytes
                            or (published and stat.S_IMODE(info.st_mode) != 0o444)
                        ):
                            raise PluginCodeError("publication_failed")
                        size += info.st_size
                        if size > DEFAULT_BUDGETS.code_uncompressed_bytes:
                            raise PluginCodeError("publication_failed")
                        data = file.read(info.st_size + 1)
                        if len(data) != info.st_size:
                            raise PluginCodeError("publication_failed")
                        entries[name] = hashlib.sha256(data).hexdigest()
                        if seal:
                            os.fchmod(file.fileno(), 0o444)
                            os.fsync(file.fileno())
        if seal:
            os.fchmod(directory, 0o555)
            os.fsync(directory)

    with pinned_directory(root) as directory:
        walk(directory, "")
    return entries


def receipt_contents(archive: str, inventory: Mapping[str, str]) -> bytes:
    manifest = inventory.get("healthos-plugin.toml", "")
    if not DIGEST.fullmatch(archive) or not DIGEST.fullmatch(manifest):
        raise PluginCodeError("publication_failed")
    raw = json.dumps(sorted(inventory.items()), separators=(",", ":"), ensure_ascii=True).encode()
    return f"v1\n{archive}\n{manifest}\n{hashlib.sha256(raw).hexdigest()}\n".encode()


@contextmanager
def open_receipt(directory: int, archive: str, owner_uid: int) -> Iterator[int]:
    if not DIGEST.fullmatch(archive):
        raise PluginCodeError("publication_failed")
    fd = os.open(
        archive + ".tree-sha256", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory
    )
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != owner_uid
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o444
            or info.st_size != RECEIPT_BYTES
        ):
            raise PluginCodeError("publication_failed")
        yield fd
    finally:
        os.close(fd)


def read_receipt(fd: int) -> bytes:
    return os.pread(fd, RECEIPT_BYTES + 1, 0)


@contextmanager
def installed_tree(
    root: Path, archive: str, manifest: str, owner_uid: int
) -> Iterator[tuple[int, dict[str, str]]]:
    """Keep the receipt shared-locked while loaded, including late package-relative imports."""
    with configured_directory(root, owner_uid=owner_uid) as directory:
        if os.fstat(directory).st_uid != owner_uid:
            raise PluginCodeError("unsafe_configuration")
        fcntl.flock(directory, fcntl.LOCK_SH | fcntl.LOCK_NB)
        with (
            open_receipt(directory, archive, owner_uid) as receipt,
            pinned_directory(Path(archive), dir_fd=directory) as tree,
        ):
            fcntl.flock(receipt, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(directory, fcntl.LOCK_UN)
            inventory = tree_inventory(tree, published=True, owner_uid=owner_uid)
            if inventory.get("healthos-plugin.toml") != manifest or receipt_contents(
                archive, inventory
            ) != read_receipt(receipt):
                raise PluginCodeError("publication_failed")
            yield tree, inventory
