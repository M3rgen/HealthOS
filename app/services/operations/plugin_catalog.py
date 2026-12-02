"""Configured-origin catalogs and immutable release selection."""

import asyncio
import hashlib
import io
import os
import re
import stat
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlsplit

from app.core.plugin_http import PluginHttpClient, validate_url
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_manifest import read_index
from app.core.plugin_paths import repository_coordinates
from app.core.plugin_sdk import CatalogStateStore
from app.core.plugin_types import (
    DEFAULT_BUDGETS,
    CatalogSnapshot,
    RegistryEntry,
    RegistryIdentity,
    RegistryIndex,
    Release,
    SecurityNotice,
    SnapshotDigest,
)
from app.core.plugin_validation import INDEX_BYTES, utc_timestamp
from app.core.plugin_versions import PluginVersion, is_compatible

CHUNK_BYTES = 64 * 1024


class CatalogError(ValueError):
    """Value-free catalog failure category."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def digest_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def copy_local(root: Path, name: str, limit: int, output: BinaryIO) -> None:
    """Walk from a pinned directory descriptor, with no symlink following."""
    parts = (*root.parts[1:], *name.split("/"))
    descriptors = []
    try:
        descriptors.append(os.open(root.anchor, os.O_RDONLY | os.O_DIRECTORY))
        for index, part in enumerate(parts):
            if part in {"", ".", ".."}:
                raise CatalogError("invalid_local_path")
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if index < len(parts) - 1:
                flags |= os.O_DIRECTORY
            descriptors.append(os.open(part, flags, dir_fd=descriptors[-1]))
        source = descriptors[-1]
        info = os.fstat(source)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise CatalogError("invalid_local_file")
        remaining = limit
        while chunk := os.read(source, min(CHUNK_BYTES, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise CatalogError("local_file_limit")
            output.write(chunk)
    except OSError:
        raise CatalogError("local_file_unavailable") from None
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def read_local(root: Path, name: str, limit: int) -> bytes:
    output = io.BytesIO()
    copy_local(root, name, limit, output)
    return output.getvalue()


async def await_worker[T](work: Coroutine[Any, Any, T]) -> T:
    """Keep admission until a thread or subprocess has stopped using its inputs."""
    worker = asyncio.create_task(work)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.wait((worker,))
            except asyncio.CancelledError:
                continue
        if not worker.cancelled():
            worker.exception()
        raise


@dataclass(frozen=True)
class CatalogView:
    snapshot: CatalogSnapshot
    index: RegistryIndex
    raw: bytes


def read_catalog(
    raw: bytes, previous: CatalogView | None = None
) -> tuple[RegistryIndex, SnapshotDigest]:
    index = read_index(raw, previous=dict(previous.index) if previous else None)
    return index, SnapshotDigest(digest_bytes(raw))


@dataclass(frozen=True)
class CatalogWarnings:
    discovery_hidden: bool
    withdrawn: bool
    revoked: bool
    installed: bool
    notices: tuple[SecurityNotice, ...]


def release_warnings(
    entry: RegistryEntry, version: str, *, installed: bool = False, host_version: str | None = None
) -> CatalogWarnings:
    compatible = {
        release["version"]
        for release in entry["releases"]
        if host_version is not None and is_compatible(dict(release["compatibility"]), host_version)
    }
    notices: list[SecurityNotice] = []
    for notice in entry["security_status"]:
        if notice["version"] == version:
            warning = notice.copy()
            if warning.get("replacement_version") not in compatible:
                warning.pop("replacement_version", None)
            notices.append(warning)
    return CatalogWarnings(
        not entry["listed"],
        any(notice["state"] == "withdrawn" for notice in notices),
        any(notice["state"] == "revoked" for notice in notices),
        installed,
        tuple(notices),
    )


def remote_origin(url: str) -> tuple[RegistryIdentity, str]:
    try:
        host = urlsplit(url).hostname or ""
        host, path = validate_url(url, frozenset({host}))
    except (ValueError, PluginHttpError):
        raise CatalogError("invalid_registry_origin") from None
    if "?" in url or "#" in url:
        raise CatalogError("invalid_registry_origin")
    return RegistryIdentity(f"https://{host}{path}"), host


class PluginCatalog:
    def __init__(
        self,
        origin: str | Path,
        store: CatalogStateStore,
        *,
        http: PluginHttpClient | None = None,
        clock: Callable[[], datetime] = utc_now,
    ):
        self.store, self.clock = store, clock
        self._lock = asyncio.Lock()
        self._admitted = 0
        self.local_root: Path | None = None
        self.http = http
        if origin == "off":
            self.mode, self.origin = "off", RegistryIdentity("off")
        elif isinstance(origin, str) and origin.startswith("https://"):
            self.mode = "remote"
            self.origin, host = remote_origin(origin)
            self.http = http or PluginHttpClient([host], response_limit=INDEX_BYTES)
        else:
            if isinstance(origin, str) and "://" in origin:
                raise CatalogError("invalid_registry_origin")
            self.mode = "local"
            self.local_root = Path(os.path.abspath(origin))
            self.origin = RegistryIdentity(self.local_root.as_uri())
        if len(self.origin) > 1024:
            raise CatalogError("invalid_registry_origin")

    @asynccontextmanager
    async def _admission(self) -> AsyncIterator[None]:
        # One active check and two queued callers per catalog instance.
        if self._admitted >= 3:
            raise CatalogError("catalog_busy")
        self._admitted += 1
        try:
            async with self._lock:
                yield
        finally:
            self._admitted -= 1

    async def cached(
        self, *, retained_origin: RegistryIdentity | None = None
    ) -> CatalogView | None:
        origin = retained_origin if self.mode == "off" and retained_origin else self.origin
        if self.mode != "off" and retained_origin is not None and retained_origin != self.origin:
            raise CatalogError("origin_reenrollment_required")
        async with self._admission():
            return await self._cached(origin)

    async def _cached(self, origin: RegistryIdentity) -> CatalogView | None:
        saved = await self.store.read(origin)
        if saved is None:
            return None
        snapshot, raw = saved
        index, digest = await await_worker(asyncio.to_thread(read_catalog, raw))
        if (
            snapshot.registry != origin
            or digest != snapshot.digest
            or snapshot.generation != index["generation"]
            or snapshot.generated_at != utc_timestamp(index["generated_at"])
        ):
            raise CatalogError("corrupt_catalog_state")
        return CatalogView(snapshot, index, raw)

    async def _index_bytes(self) -> bytes:
        if self.local_root is not None:
            return await await_worker(
                asyncio.to_thread(read_local, self.local_root, "index.json", INDEX_BYTES)
            )
        if self.http is None:
            raise CatalogError("registry_transport_unavailable")
        response = await await_worker(self.http.request("GET", self.origin))
        if response.status_code != 200:
            raise CatalogError("registry_unavailable")
        if len(response.body) > INDEX_BYTES:
            raise CatalogError("metadata_limit")
        return response.body

    async def refresh(self) -> CatalogView:
        if self.mode == "off":
            raise CatalogError("registry_off")
        async with self._admission():
            previous = await self._cached(self.origin)
            raw = await self._index_bytes()
            index, digest = await await_worker(asyncio.to_thread(read_catalog, raw, previous))
            return await self._accept(index, raw, digest, previous)

    async def _accept(
        self, index: RegistryIndex, raw: bytes, digest: SnapshotDigest, previous: CatalogView | None
    ) -> CatalogView:
        generation = index["generation"]
        if previous and (
            generation < previous.snapshot.generation
            or (generation == previous.snapshot.generation and digest != previous.snapshot.digest)
        ):
            raise CatalogError("catalog_rollback")
        issued, now = utc_timestamp(index["generated_at"]), self.clock()
        if (issued - now).total_seconds() > DEFAULT_BUDGETS.snapshot_clock_skew_seconds:
            raise CatalogError("future_catalog")
        snapshot = CatalogSnapshot(self.origin, generation, digest, issued, now)
        await self.store.accept(snapshot, raw, previous=previous.snapshot if previous else None)
        return CatalogView(snapshot, index, raw)

    async def refresh_if_due(self) -> CatalogView:
        view = await self.cached()
        if self.mode != "off" and view is not None:
            now = self.clock()
            elapsed = (now - view.snapshot.verified_at).total_seconds()
            age = (now - view.snapshot.generated_at).total_seconds()
            if elapsed < 12 * 3600 and age < DEFAULT_BUDGETS.snapshot_max_age_seconds - 300:
                return view
        return await self.refresh()

    def require_fresh(self, view: CatalogView) -> None:
        if self.mode == "off":
            raise CatalogError("registry_off")
        if view.snapshot.registry != self.origin:
            raise CatalogError("origin_reenrollment_required")
        age = (self.clock() - view.snapshot.generated_at).total_seconds()
        if age >= DEFAULT_BUDGETS.snapshot_max_age_seconds:
            raise CatalogError("stale_catalog")
        if age < -DEFAULT_BUDGETS.snapshot_clock_skew_seconds:
            raise CatalogError("future_catalog")

    async def select(
        self,
        plugin_id: str,
        version: str,
        *,
        host_version: str,
        prereleases: bool = False,
        enrolled_origin: str | None = None,
        current_version: str | None = None,
    ) -> tuple[CatalogView, RegistryEntry, Release]:
        if enrolled_origin is not None and enrolled_origin != self.origin:
            raise CatalogError("origin_reenrollment_required")
        view = await self.refresh()
        self.require_fresh(view)
        entry = next((item for item in view.index["plugins"] if item["id"] == plugin_id), None)
        if entry is None or (not entry["listed"] and current_version is None):
            raise CatalogError("release_not_available")
        release = next((item for item in entry["releases"] if item["version"] == version), None)
        if release is None or not is_compatible(dict(release["compatibility"]), host_version):
            raise CatalogError("release_not_compatible")
        parsed_version = PluginVersion.parse(version)
        if parsed_version.prerelease and not prereleases:
            raise CatalogError("prerelease_opt_in_required")
        warning = release_warnings(entry, version)
        # Only re-enable can claim the installed version at its enrolled origin.
        # The state store checks the action and durable enrollment again at admission.
        installed_release = enrolled_origin == self.origin and current_version == version
        if warning.revoked or (warning.withdrawn and not installed_release):
            raise CatalogError("release_" + ("revoked" if warning.revoked else "withdrawn"))
        if current_version and parsed_version < PluginVersion.parse(current_version):
            raise CatalogError("distinct_downgrade_required")
        return view, entry, release

    async def archive(
        self, release: Release, destination: BinaryIO, http: PluginHttpClient | None = None
    ) -> None:
        if self.mode == "off":
            raise CatalogError("registry_off")
        url = archive_url(release)
        limit = DEFAULT_BUDGETS.code_compressed_bytes
        if self.local_root is not None:
            name = f"archives/{release['sha256']}.tar.gz"
            await await_worker(
                asyncio.to_thread(copy_local, self.local_root, name, limit, destination)
            )
            return
        client = http or PluginHttpClient(["codeload.github.com"], response_limit=limit)
        response = await await_worker(client.request("GET", url, response_sink=destination))
        if response.status_code != 200:
            raise CatalogError("archive_unavailable")


def archive_url(release: Release) -> str:
    if (
        re.fullmatch(r"[0-9a-f]{64}", release["sha256"]) is None
        or re.fullmatch(r"[0-9a-f]{40}", release["commit"]) is None
    ):
        raise CatalogError("invalid_archive_coordinates")
    owner, repository = repository_coordinates(release["publisher"]["repository"])
    return f"https://codeload.github.com/{owner}/{repository}/tar.gz/{release['commit']}"
