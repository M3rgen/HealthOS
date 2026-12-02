"""Host-owned activation pointers, private files and transaction locks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.plugin_paths import PLUGIN_ID
from app.core.plugin_types import PluginStateError
from app.db.dialect import database
from app.db.postgres import CREDENTIAL_LOCK_KEY

SHA256 = re.compile(r"[0-9a-f]{64}")
CATALOG_LOCK = "plugin-catalog:"
GLOBAL_LOCK = "plugin-activation"


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def receiver_owner(registry: str, publisher: Mapping[str, object]) -> str:
    return digest(canonical_json([registry, publisher["owner_id"], publisher["repository_id"]]))


def check_id(plugin_id: str) -> None:
    if PLUGIN_ID.fullmatch(plugin_id) is None:
        raise PluginStateError("invalid_plugin_id")


def advisory_key(name: str) -> int:
    return int.from_bytes(
        hashlib.sha256(f"plugins:{name}".encode()).digest()[:4], "big", signed=True
    )


async def database_lock(session: AsyncSession, name: str) -> None:
    await database(session).control(
        session,
        text("SELECT pg_advisory_xact_lock(:namespace, :key)"),
        {"namespace": advisory_key(name), "key": CREDENTIAL_LOCK_KEY},
    )


@asynccontextmanager
async def state_transaction(
    sessions: async_sessionmaker[AsyncSession], first: str, *locks: str
) -> AsyncIterator[AsyncSession]:
    async with sessions.begin() as session:
        # Each read after an advisory-lock wait must see the previous owner's commit.
        # Set the isolation before the first SELECT, even when the role defaults to repeatable read.
        backend = database(session)
        await backend.control(session, text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        await backend.credential_lock(session, advisory_key(first))
        for lock in locks:
            await database_lock(session, lock)
        yield session


@contextmanager
def private_directory(path: Path, *, create: bool = False) -> Iterator[int]:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PluginStateError("private_directory_required")
        yield fd
    finally:
        os.close(fd)


def atomic_file(directory: int, filename: str, content: bytes, *, replace: bool = True) -> None:
    temporary = f".{filename}.{uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
        else:
            os.link(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass
        os.fsync(directory)


def read_private_file(directory: int, filename: str, limit: int) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(filename, flags, dir_fd=directory), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > limit
        ):
            raise PluginStateError("invalid_private_file")
        content = stream.read(limit + 1)
        if len(content) > limit:
            raise PluginStateError("invalid_private_file")
        return content


@dataclass(frozen=True)
class ActivePointer:
    generation: int
    archive_sha256: str | None


class ActivationPointers:
    """Host-owned pointer directory. An empty digest records disable/removal."""

    def __init__(self, root: Path):
        self.root = root

    def read(self, plugin_id: str) -> ActivePointer | None:
        check_id(plugin_id)
        try:
            with private_directory(self.root) as directory:
                value = json.loads(read_private_file(directory, plugin_id, 256))
            generation, archive = value
            if (
                type(generation) is not int
                or generation < 0
                or (
                    archive is not None
                    and (not isinstance(archive, str) or not SHA256.fullmatch(archive))
                )
            ):
                raise ValueError
            return ActivePointer(generation, archive)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError):
            raise PluginStateError("pointer_conflict") from None

    def write(self, plugin_id: str, pointer: ActivePointer) -> None:
        check_id(plugin_id)
        try:
            with private_directory(self.root, create=True) as directory:
                atomic_file(
                    directory,
                    plugin_id,
                    canonical_json([pointer.generation, pointer.archive_sha256]),
                )
        except OSError:
            raise PluginStateError("pointer_conflict") from None
