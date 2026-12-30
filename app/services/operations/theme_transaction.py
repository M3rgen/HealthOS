"""Recoverable changes to a locked directory of private theme packages.

A complete undo record is durable before the first live name changes. Its removal commits
the batch. A process dying on either side leaves the next lock holder an unambiguous choice.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from contextlib import suppress

from app.core.plugin_types import PluginStateError
from app.core.theme_package import MAX_INSTALLED, THEME_ID, ThemeError

from .plugin_state_storage import atomic_file, read_private_file

JOURNAL = ".theme-undo"
# Old inode (zero if new), replacement inode (zero if deleting). A rename keeps its inode,
# so a second recovery knows which reversals already succeeded, even after losing a backup.
type Undo = dict[str, tuple[int, int]]


def sweep(directory: int) -> None:
    """Only before preparing a change or after retiring its undo record."""
    for name in os.listdir(directory):
        if name.startswith(".") and name.endswith(".tmp"):
            with suppress(OSError):
                os.unlink(name, dir_fd=directory)


def _inode(directory: int, name: str) -> int:
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False).st_ino
    except FileNotFoundError:
        return 0


def _prepare(directory: int, files: Mapping[str, bytes | None]) -> Undo:
    undo: Undo = {}
    for name, content in files.items():
        new, old = f".{name}.new.tmp", f".{name}.old.tmp"
        if content is not None:
            atomic_file(directory, new, content)
        previous = _inode(directory, name)
        if previous:
            os.link(name, old, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        undo[name] = (previous, _inode(directory, new) if content is not None else 0)
    # Both the old links and every staged file must survive whenever the undo record does.
    os.fsync(directory)
    atomic_file(directory, JOURNAL, json.dumps(undo).encode())
    return undo


def _read_undo(directory: int) -> Undo:
    raw = read_private_file(directory, JOURNAL, MAX_INSTALLED * 128)
    try:
        entries = json.loads(raw)
        if not isinstance(entries, dict) or not entries or len(entries) > MAX_INSTALLED:
            raise ValueError
        undo: Undo = {}
        for name, pair in entries.items():
            if not name.endswith(".json") or not THEME_ID.fullmatch(name[:-5]):
                raise ValueError
            if not isinstance(pair, list) or len(pair) != 2 or not any(pair):
                raise ValueError
            if not all(type(v) is int and v >= 0 for v in pair):
                raise ValueError
            undo[name] = (pair[0], pair[1])
        return undo
    except (ValueError, RecursionError):
        raise PluginStateError("invalid_theme_undo") from None


def _restore(directory: int, name: str, previous: int, replacement: int) -> None:
    current = _inode(directory, name)
    if current == previous:
        return
    if current != replacement:
        raise PluginStateError("unexpected_theme_file")
    if previous:
        backup = f".{name}.old.tmp"
        if _inode(directory, backup) != previous:
            raise PluginStateError("missing_theme_backup")
        os.replace(backup, name, src_dir_fd=directory, dst_dir_fd=directory)
    else:
        os.unlink(name, dir_fd=directory)


def _finish(directory: int) -> None:
    os.fsync(directory)
    os.unlink(JOURNAL, dir_fd=directory)
    # Commit point passed. Never discard the spare links before the unlink is durable.
    with suppress(OSError):
        os.fsync(directory)
        sweep(directory)


def _undo(directory: int, undo: Undo, *, report: bool = False) -> list[str]:
    left = []
    for name in reversed(undo):
        try:
            _restore(directory, name, *undo[name])
        except (OSError, PluginStateError):
            left.append(name)
    # Preserve the command's documented partial-failure report for an extra new copy that
    # cannot be unlinked. Never abandon the backup of a replaced or deleted package.
    if not left or (report and all(not undo[name][0] for name in left)):
        _finish(directory)
    return sorted(name.removesuffix(".json") for name in left)


def recover(directory: int) -> None:
    """Before reading, comparing versions, or sweeping any staging names."""
    if not _inode(directory, JOURNAL):
        return
    if _undo(directory, _read_undo(directory)):
        raise PluginStateError("theme_recovery_pending")


def replace_all(directory: int, files: Mapping[str, bytes | None]) -> None:
    """Publish a complete batch. A None entry removes the file under the same undo protocol."""
    if not files:
        return
    sweep(directory)
    try:
        undo = _prepare(directory, files)
    except BaseException:
        # atomic_file can fail during the directory sync after publishing the journal.
        with suppress(OSError, PluginStateError):
            recover(directory)
            sweep(directory)
        raise
    try:
        for name, content in files.items():
            if content is None:
                os.unlink(name, dir_fd=directory)
            else:
                os.replace(f".{name}.new.tmp", name, src_dir_fd=directory, dst_dir_fd=directory)
        _finish(directory)
    except BaseException as error:
        # An interrupt can arrive after unlinking the journal, even midway through sweeping
        # the backups. As in recover(), only a journal still on disk authorizes rollback.
        if not _inode(directory, JOURNAL):
            raise
        left = _undo(directory, undo, report=True)
        if isinstance(error, OSError):
            raise ThemeError("theme_storage_unavailable", left) from None
        raise


def remove_without_record(directory: int, name: str) -> None:
    """Remove one file on a full disk, where no undo record can be written.

    A single rename leaves no state between "installed" and "removed", and takes no room. The
    spare name survives until the change is durable, so a failure before that puts it back. A
    process dying after the rename has removed the file; the next change sweeps the spare name.
    """
    if _inode(directory, JOURNAL):
        raise PluginStateError("theme_recovery_pending")
    spare = f".{name}.old.tmp"
    # The refused record may have left the spare name as a link to this very file, and renaming
    # one name of a file to another does nothing. Nothing has changed if it cannot be cleared.
    with suppress(FileNotFoundError):
        os.unlink(spare, dir_fd=directory)
    os.replace(name, spare, src_dir_fd=directory, dst_dir_fd=directory)
    try:
        os.fsync(directory)
    except BaseException as error:
        try:
            os.replace(spare, name, src_dir_fd=directory, dst_dir_fd=directory)
        except OSError:
            if isinstance(error, OSError):
                gone = [name.removesuffix(".json")]
                raise ThemeError("theme_storage_unavailable", gone) from None
        raise
    with suppress(OSError):
        os.unlink(spare, dir_fd=directory)
        os.fsync(directory)
