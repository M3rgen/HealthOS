"""Disposable archive verification and session-bound installation consent."""

import asyncio
import fcntl
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import time
import unicodedata
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import BinaryIO, TypedDict, cast

from app.core.plugin_http import PluginHttpClient
from app.core.plugin_manifest import (
    configuration_requirements,
    read_manifest,
    validate_public_receivers,
    validate_settings,
)
from app.core.plugin_paths import (
    pinned_directory,
    read_project_file,
    read_regular_file,
    relative_path,
)
from app.core.plugin_types import (
    DEFAULT_BUDGETS,
    ActivationBusy,
    ActorId,
    ArchiveDigest,
    Budgets,
    Candidate,
    CandidateHandle,
    CandidateIdentity,
    ConfigurationRequirements,
    Manifest,
    ManifestDigest,
    PluginId,
    PublicReceiver,
    Release,
)
from app.core.plugin_validation import (
    INDEX_BYTES,
    MANIFEST_BYTES,
    PluginValidationError,
    enforce_worker_memory_limit,
)

from .plugin_catalog import (
    CHUNK_BYTES,
    CatalogWarnings,
    PluginCatalog,
    await_worker,
    digest_bytes,
    release_warnings,
    utc_now,
)

if sys.platform != "win32":  # POSIX-only; Windows hosts still import the app (installer tests)
    import resource

MIB = 1024 * 1024
WORKER_MEMORY = 256 * MIB
MEMBER_METADATA = MIB
TOTAL_METADATA = 8 * MIB
RESULT_BYTES = 512 * 1024
HANDLE_TTL = timedelta(minutes=10)
FORBIDDEN_SUFFIXES = frozenset(
    (
        ".pyc .pyo .pyd .so .dylib .dll .jnilib .node .exe .com .bat .cmd .sh .ps1 .o .a .wasm .whl"
    ).split()
)
VERSIONED_SHARED_LIBRARY = re.compile(r"\.so(?:\.[0-9]+)+\Z", re.IGNORECASE)
WORKER_BOOTSTRAP = (
    "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
    "runpy.run_module('app.services.operations.plugin_install', run_name='__main__')"
)


WORKER_ERRORS = frozenset(
    (
        "archive_compressed_limit archive_copy_limit archive_entry_limit archive_expanded_limit "
        "archive_hash_mismatch archive_member_size archive_memory_limit "
        "archive_memory_limit_unavailable "
        "archive_metadata_limit archive_path_collision archive_ratio_limit archive_root "
        "archive_worker_failed archive_worker_message_limit executable_sidecar invalid_archive "
        "invalid_archive_manifest invalid_archive_member invalid_archive_path invalid_tar_end "
        "trailing_gzip_data truncated_gzip truncated_tar unsupported_archive_member"
    ).split()
)


class ArchiveError(ValueError):
    """Value-free archive or consent failure."""


def new_file(path: Path, *, dir_fd: int | None = None) -> BinaryIO:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=dir_fd)
    return os.fdopen(fd, "wb")


@contextmanager
def locked_staging_directory(root: Path) -> Iterator[tuple[int, int, Path]]:
    with ExitStack() as stack:
        try:
            directory = stack.enter_context(pinned_directory(root, create=True))
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ArchiveError("unsafe_staging_root")
            lock = os.open(
                "inspection.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory
            )
            # Closing our copy never unlocks an open file description inherited by the worker.
            stack.callback(os.close, lock)
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ArchiveError("unsafe_staging_lock")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ArchiveError("archive_busy") from None
        except OSError:
            raise ArchiveError("staging_unavailable") from None
        yield directory, lock, root.absolute() / "inspection"


@contextmanager
def staging_lock(root: Path) -> Iterator[tuple[int, Path]]:
    with locked_staging_directory(root) as (_, lock, work):
        yield lock, work


def clear_scratch(directory: int) -> None:
    """Remove an abandoned inspection under the same directory that owns the lock."""
    try:
        shutil.rmtree("inspection", dir_fd=directory)
    except FileNotFoundError:
        try:
            os.stat("inspection", dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise ArchiveError("staging_cleanup_failed") from None
    except OSError:
        raise ArchiveError("staging_cleanup_failed") from None


@contextmanager
def new_scratch(directory: int) -> Iterator[int]:
    with ExitStack() as stack:
        try:
            os.mkdir("inspection", mode=0o700, dir_fd=directory)
            scratch = stack.enter_context(pinned_directory(Path("inspection"), dir_fd=directory))
        except OSError:
            raise ArchiveError("staging_unavailable") from None
        yield scratch


def remove_current_scratch(directory: int, scratch: int) -> None:
    """Clean through the held descriptor; only remove its name if still bound."""
    try:
        with os.scandir(scratch) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.name, dir_fd=scratch)
                else:
                    os.unlink(entry.name, dir_fd=scratch)
        current = os.stat("inspection", dir_fd=directory, follow_symlinks=False)
        if not os.path.samestat(current, os.fstat(scratch)):
            raise ArchiveError("staging_cleanup_failed")
        os.rmdir("inspection", dir_fd=directory)
    except OSError:
        raise ArchiveError("staging_cleanup_failed") from None


def inflate(source: BinaryIO, output: BinaryIO, budgets: Budgets) -> None:
    """Use the gzip decoder's consumption counters, excluding read-ahead."""
    gzip = zlib.decompressobj(zlib.MAX_WBITS + 16)
    pending = b""
    size = consumed = 0
    while not gzip.eof:
        compressed = pending or source.read(CHUNK_BYTES)
        if not compressed:
            raise ArchiveError("truncated_gzip")
        chunk = gzip.decompress(compressed, CHUNK_BYTES)
        pending = gzip.unconsumed_tail
        unused = gzip.unused_data if gzip.eof else pending
        consumed += len(compressed) - len(unused)
        size += len(chunk)
        if size > budgets.code_uncompressed_bytes:
            raise ArchiveError("archive_expanded_limit")
        if size > MIB and size > budgets.code_ratio * consumed:
            raise ArchiveError("archive_ratio_limit")
        output.write(chunk)
    if gzip.unused_data or source.read(1):
        raise ArchiveError("trailing_gzip_data")


class TarInput(io.BufferedReader):
    """Bound bytes tarfile can allocate for metadata before yielding a member."""

    member_left = MEMBER_METADATA
    total_left = TOTAL_METADATA
    headers = True

    def read(self, size: int | None = -1, /) -> bytes:
        if self.headers:
            if size is None or not 0 <= size <= min(self.member_left, self.total_left):
                raise ArchiveError("archive_metadata_limit")
            self.member_left -= size
            self.total_left -= size
        return super().read(size)


def member_path(member: tarfile.TarInfo, destination: Path) -> PurePosixPath:
    directory = member.type == tarfile.DIRTYPE
    name = member.name
    if len(name.encode("utf-8")) > 240 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ArchiveError("invalid_archive_path")
    # Treat one terminal directory slash as a delimiter. Check all other components verbatim.
    path = relative_path(name.removesuffix("/") if directory else name)
    if member.type not in {tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE}:
        raise ArchiveError("unsupported_archive_member")
    if (
        member.sparse is not None
        or any(
            key.startswith("GNU.sparse") or key == "SCHILY.realsize" for key in member.pax_headers
        )
        or member.pax_headers.get("SCHILY.filetype") == "sparse"
    ):
        raise ArchiveError("unsupported_archive_member")
    if (
        path.suffix.lower() in FORBIDDEN_SUFFIXES
        or VERSIONED_SHARED_LIBRARY.search(path.name)
        or "__pycache__" in path.parts
        or (not directory and member.mode & 0o111 and path.suffix != ".py")
    ):
        raise ArchiveError("executable_sidecar")
    tarfile.data_filter(member, str(destination))
    return path


def path_key(part: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", part).casefold())


class ArchiveTree:
    def __init__(self, destination: Path, budgets: Budgets):
        self.destination, self.budgets = destination, budgets
        self.paths: dict[tuple[str, ...], tuple[str, bool, bool]] = {}
        self.root: str | None = None
        self.copied = 0

    def place(self, path: PurePosixPath, directory: bool) -> Path:
        root = path.parts[0]
        if (len(path.parts) == 1 and not directory) or self.root not in {None, root}:
            raise ArchiveError("archive_root")
        self.root = root
        key: tuple[str, ...] = ()
        target = self.destination
        for index, name in enumerate(path.parts):
            key += (path_key(name),)
            target /= name
            explicit = index == len(path.parts) - 1
            is_dir = directory or not explicit
            prior = self.paths.get(key)
            if prior is not None:
                if prior[:2] != (name, is_dir) or (explicit and prior[2]):
                    raise ArchiveError("archive_path_collision")
                if not explicit:
                    continue
            else:
                if len(self.paths) >= self.budgets.code_entries:
                    raise ArchiveError("archive_entry_limit")
                if is_dir:
                    target.mkdir(mode=0o700)
            self.paths[key] = (name, is_dir, explicit)
        return target

    def copy(self, archive: tarfile.TarFile, member: tarfile.TarInfo, path: PurePosixPath) -> None:
        directory = member.type == tarfile.DIRTYPE
        limit = (
            MANIFEST_BYTES if path.name == "healthos-plugin.toml" else self.budgets.code_file_bytes
        )
        if not 0 <= member.size <= limit or (directory and member.size != 0):
            raise ArchiveError("archive_member_size")
        target = self.place(path, directory)
        if directory:
            return
        source = archive.extractfile(member)
        if source is None:
            raise ArchiveError("invalid_archive_member")
        remaining = member.size
        with source, new_file(target) as output:
            while chunk := source.read(min(CHUNK_BYTES, remaining + 1)):
                remaining -= len(chunk)
                self.copied += len(chunk)
                if remaining < 0 or self.copied > self.budgets.code_uncompressed_bytes:
                    raise ArchiveError("archive_copy_limit")
                output.write(chunk)
        if remaining:
            raise ArchiveError("truncated_tar")


class StreamingTar(tarfile.TarFile):
    # Python 3.12 retains every member; regular-file copying only needs the current one.
    members: list[tarfile.TarInfo]


def extract_tar(spool: Path, destination: Path, budgets: Budgets) -> Path:
    tree = ArchiveTree(destination, budgets)
    destination.mkdir(mode=0o700)
    with TarInput(io.FileIO(spool, "r")) as source:
        with StreamingTar.open(
            fileobj=source, mode="r:", encoding="utf-8", errors="strict"
        ) as archive:
            while (member := archive.next()) is not None:
                source.headers = False
                path = member_path(member, destination)
                tree.copy(archive, member, path)
                # Links are forbidden. There is no need to retain earlier TarInfo objects.
                archive.members.clear()
                source.headers = True
                source.member_left = MEMBER_METADATA
            # tarfile can stop at a bad header after valid entries. Accept only zero end padding.
            source.headers = False
            source.seek(archive.offset)
            if source.read(1024) != bytes(1024):
                raise ArchiveError("invalid_tar_end")
            while tail := source.read(CHUNK_BYTES):
                if tail.strip(b"\x00"):
                    raise ArchiveError("invalid_tar_end")
    if tree.root is None:
        raise ArchiveError("archive_root")
    return destination / tree.root


def bounded_json(path: Path, limit: int, *, dir_fd: int | None = None) -> object:
    try:
        data = read_regular_file(path, limit, dir_fd=dir_fd)
    except PluginValidationError as error:
        if str(error) == "input_size_limit":
            raise ArchiveError("archive_worker_message_limit") from None
        raise ArchiveError("archive_worker_failed") from None
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise ArchiveError("archive_worker_failed") from None


def write_json(path: Path, value: object, limit: int, *, dir_fd: int | None = None) -> None:
    remaining = limit
    with new_file(path, dir_fd=dir_fd) as output:
        for part in json.JSONEncoder(ensure_ascii=True, allow_nan=False).iterencode(value):
            data = part.encode("ascii")
            remaining -= len(data)
            if remaining < 0:
                raise ArchiveError("archive_worker_message_limit")
            output.write(data)


class ArchiveProof(TypedDict):
    manifest: Manifest
    manifest_digest: ManifestDigest


class WorkerError(TypedDict):
    error: str


def inspect_archive(work: Path, release: Release, plugin_id: str) -> ArchiveProof:
    budgets = DEFAULT_BUDGETS
    with (work / "archive.gz").open("rb") as source:
        if os.fstat(source.fileno()).st_size > budgets.code_compressed_bytes:
            raise ArchiveError("archive_compressed_limit")
        if hashlib.file_digest(source, "sha256").hexdigest() != release["sha256"]:
            raise ArchiveError("archive_hash_mismatch")
        source.seek(0)
        spool = work / "archive.tar"
        with new_file(spool) as output:
            inflate(source, output, budgets)
    root = extract_tar(spool, work / "tree", budgets)
    with (root / "healthos-plugin.toml").open("rb") as manifest_file:
        raw = manifest_file.read(MANIFEST_BYTES + 1)
    try:
        manifest = read_manifest(raw, root=root, release=release, plugin_id=plugin_id)
    except PluginValidationError:
        raise ArchiveError("invalid_archive_manifest") from None
    if (
        sys.platform == "darwin"
        and resource.getrusage(resource.RUSAGE_SELF).ru_maxrss > WORKER_MEMORY
    ):
        raise ArchiveError("archive_memory_limit")
    root.rename(work / "verified")
    return {"manifest": manifest, "manifest_digest": ManifestDigest(digest_bytes(raw))}


def limit_archive_worker_memory() -> None:
    # Use the same kernel ceiling and macOS fallback as the manifest worker.
    try:
        enforce_worker_memory_limit(WORKER_MEMORY)
    except (AttributeError, OSError, ValueError):
        raise ArchiveError("archive_memory_limit_unavailable") from None


def limit_worker_resource(kind: int, ceiling: int) -> None:
    soft, _ = resource.getrlimit(kind)
    if soft != resource.RLIM_INFINITY:
        ceiling = min(soft, ceiling)
    resource.setrlimit(kind, (ceiling, ceiling))


def archive_worker() -> None:
    work = Path(sys.argv[1])
    seconds = int(sys.argv[2])
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
    signal.alarm(seconds)
    limit_worker_resource(resource.RLIMIT_CPU, seconds)
    limit_worker_resource(resource.RLIMIT_FSIZE, DEFAULT_BUDGETS.code_uncompressed_bytes)
    result: ArchiveProof | WorkerError
    try:
        limit_archive_worker_memory()
        release, plugin_id = cast(tuple[Release, str], bounded_json(work / "request", INDEX_BYTES))
        result = inspect_archive(work, release, plugin_id)
    except ArchiveError as error:
        result = {"error": str(error)}
    except MemoryError:
        result = {"error": "archive_memory_limit"}
    except (OSError, ValueError, tarfile.TarError, zlib.error, RecursionError):
        result = {"error": "invalid_archive"}
    write_json(work / "result", result, RESULT_BYTES)


@dataclass(frozen=True)
class VerifiedArchive:
    root: Path
    manifest: Manifest
    manifest_digest: ManifestDigest


def archive_result(result: object, work: Path) -> VerifiedArchive:
    if not isinstance(result, dict):
        raise ArchiveError("archive_worker_failed")
    if "error" in result:
        code = result["error"]
        if isinstance(code, str) and code in WORKER_ERRORS:
            raise ArchiveError(code)
        raise ArchiveError("archive_worker_failed")
    if not isinstance(result.get("manifest"), dict) or not isinstance(
        result.get("manifest_digest"), str
    ):
        raise ArchiveError("archive_worker_failed")
    proof = cast(ArchiveProof, result)
    return VerifiedArchive(work / "verified", proof["manifest"], proof["manifest_digest"])


def run_archive_worker(
    work: Path, lock: int, release: Release, plugin_id: str, work_fd: int | None = None
) -> VerifiedArchive:
    seconds = DEFAULT_BUDGETS.code_extract_seconds
    host_root = Path(__file__).resolve().parents[3]
    try:
        with pinned_directory(work if work_fd is None else work_fd) as directory:
            write_json(Path("request"), (release, plugin_id), INDEX_BYTES, dir_fd=directory)
            bootstrap = f"import os; os.fchdir({directory}); " + WORKER_BOOTSTRAP
            process = subprocess.run(
                [sys.executable, "-I", "-c", bootstrap, str(host_root), ".", str(seconds)],
                pass_fds=(lock, directory),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=seconds,
                check=False,
            )
            if process.returncode in {-signal.SIGALRM, -signal.SIGXCPU}:
                raise ArchiveError("archive_timeout")
            if process.returncode:
                raise ArchiveError("archive_worker_failed")
            return archive_result(
                bounded_json(Path("result"), RESULT_BYTES, dir_fd=directory), work
            )
    except subprocess.TimeoutExpired:
        raise ArchiveError("archive_timeout") from None
    except OSError:
        raise ArchiveError("archive_worker_failed") from None


@asynccontextmanager
async def verified_archive(
    catalog: PluginCatalog,
    release: Release,
    plugin_id: str,
    staging_root: Path,
    *,
    archive_http: PluginHttpClient | None = None,
    expected_manifest: ManifestDigest | None = None,
) -> AsyncIterator[VerifiedArchive]:
    """Verify freshly fetched bytes. P06 may use the tree only inside this scope."""
    with locked_staging_directory(staging_root) as (directory, lock, work):
        await await_worker(asyncio.to_thread(clear_scratch, directory))
        with new_scratch(directory) as scratch:
            try:
                try:
                    with new_file(Path("archive.gz"), dir_fd=scratch) as destination:
                        await catalog.archive(release, destination, archive_http)
                    verified = await await_worker(
                        asyncio.to_thread(
                            run_archive_worker, work, lock, release, plugin_id, scratch
                        )
                    )
                    with pinned_directory(work) as named:
                        if not os.path.samestat(os.fstat(named), os.fstat(scratch)):
                            raise ArchiveError("staging_unavailable")
                except OSError:
                    raise ArchiveError("staging_unavailable") from None
                if expected_manifest is not None and verified.manifest_digest != expected_manifest:
                    raise ArchiveError("archive_manifest_mismatch")
                yield verified
            finally:
                await await_worker(asyncio.to_thread(remove_current_scratch, directory, scratch))


@dataclass(frozen=True)
class CandidateDetails:
    candidate: Candidate
    manifest: Manifest
    requirements: ConfigurationRequirements
    warnings: CatalogWarnings
    requested_receivers: tuple[PublicReceiver, ...]


@dataclass(frozen=True)
class PreviewMaterial:
    release: Release
    manifest_bytes: bytes


@dataclass(frozen=True)
class Preview:
    candidate: Candidate
    manifest: Manifest
    deadline: float
    material: PreviewMaterial | None = None


class PreviewStore:
    """Volatile consent for one host process. Share this instance across its entry points."""

    def __init__(
        self,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.clock = clock
        self.monotonic = monotonic
        self._previews: dict[CandidateHandle, Preview] = {}
        self._claiming: set[CandidateHandle] = set()

    def _expire(self) -> datetime:
        now, tick = self.clock(), self.monotonic()
        for handle, preview in tuple(self._previews.items()):
            if handle not in self._claiming and (
                preview.candidate.expires_at <= now or preview.deadline <= tick
            ):
                self._previews.pop(handle)
        return now

    def _require_room(self, actor: str) -> None:
        if (
            len(self._previews) >= 8
            or sum(p.candidate.identity.actor == actor for p in self._previews.values()) >= 2
        ):
            raise ArchiveError("preview_limit")

    def require_room(self, actor: str) -> None:
        self._expire()
        self._require_room(actor)

    def issue(
        self,
        identity: CandidateIdentity,
        manifest: Manifest,
        material: PreviewMaterial | None = None,
    ) -> Candidate:
        now = self._expire()
        self._require_room(identity.actor)
        candidate = Candidate(
            CandidateHandle(secrets.token_urlsafe(32)), identity, now + HANDLE_TTL
        )
        self._previews[candidate.handle] = Preview(
            candidate, deepcopy(manifest), self.monotonic() + HANDLE_TTL.total_seconds(), material
        )
        return candidate

    def resolve(self, handle: CandidateHandle, actor: str, session_hash: str) -> Preview:
        self._expire()
        preview = self._previews.get(handle)
        if preview is None or (
            preview.candidate.identity.actor,
            preview.candidate.identity.session_hash,
        ) != (actor, session_hash):
            raise ArchiveError("candidate_expired_or_unbound")
        if handle in self._claiming:
            raise ArchiveError("candidate_claim_in_progress")
        return preview

    def consume(self, handle: CandidateHandle, actor: str, session_hash: str) -> None:
        self.resolve(handle, actor, session_hash)
        self._previews.pop(handle)

    @contextmanager
    def using(self, handle: CandidateHandle, actor: str, session_hash: str) -> Iterator[None]:
        self.resolve(handle, actor, session_hash)
        self._claiming.add(handle)
        try:
            yield
        finally:
            self._claiming.remove(handle)

    @contextmanager
    def claiming(self, handle: CandidateHandle, actor: str, session_hash: str) -> Iterator[None]:
        with self.using(handle, actor, session_hash):
            try:
                yield
            except ActivationBusy:
                raise
            except BaseException:
                # An uncertain commit is resolved through durable idempotency replay.
                self._previews.pop(handle)
                raise
            else:
                self._previews.pop(handle)


class PluginPreflight:
    def __init__(
        self,
        catalog: PluginCatalog,
        previews: PreviewStore,
        staging_root: Path,
        *,
        archive_http: PluginHttpClient | None = None,
    ):
        self.catalog, self.previews, self.staging_root = catalog, previews, staging_root
        self.archive_http = archive_http

    async def details(
        self,
        plugin_id: str,
        version: str,
        *,
        actor: str,
        session_hash: str,
        host_version: str,
        settings: Mapping[str, object] | None = None,
        present_secrets: Sequence[str] = (),
        prereleases: bool = False,
        enrolled_origin: str | None = None,
        current_version: str | None = None,
        receiver_owners: Mapping[str, str] | None = None,
    ) -> CandidateDetails:
        self.previews.require_room(actor)
        view, entry, release = await self.catalog.select(
            plugin_id,
            version,
            host_version=host_version,
            prereleases=prereleases,
            enrolled_origin=enrolled_origin,
            current_version=current_version,
        )
        async with verified_archive(
            self.catalog, release, plugin_id, self.staging_root, archive_http=self.archive_http
        ) as verified:
            manifest, manifest_digest = verified.manifest, verified.manifest_digest
            raw = read_project_file(verified.root, "healthos-plugin.toml", MANIFEST_BYTES)
            if digest_bytes(raw) != manifest_digest:
                raise ArchiveError("archive_manifest_mismatch")
        validate_public_receivers(manifest, receiver_owners=receiver_owners)
        identity = CandidateIdentity(
            ActorId(actor),
            session_hash,
            view.snapshot.registry,
            view.snapshot.generation,
            view.snapshot.digest,
            PluginId(plugin_id),
            version,
            release["commit"],
            ArchiveDigest(release["sha256"]),
            manifest_digest,
        )
        requirements = configuration_requirements(manifest, settings or {}, present_secrets)
        candidate = self.previews.issue(identity, manifest, PreviewMaterial(deepcopy(release), raw))
        return CandidateDetails(
            candidate,
            manifest,
            requirements,
            release_warnings(
                entry, version, installed=current_version is not None, host_version=host_version
            ),
            tuple(manifest.get("public_receivers", [])),
        )

    def cancel(self, handle: CandidateHandle, *, actor: str, session_hash: str) -> None:
        self.previews.consume(handle, actor, session_hash)

    async def admit[T](
        self,
        handle: CandidateHandle,
        idempotency_key: str,
        claim: Callable[[CandidateIdentity, str], Awaitable[T]],
        *,
        actor: str,
        session_hash: str,
        host_version: str,
        settings: Mapping[str, object] | None = None,
        present_secrets: Sequence[str] = (),
        prereleases: bool = False,
        enrolled_origin: str | None = None,
        current_version: str | None = None,
        receiver_owners: Mapping[str, str] | None = None,
    ) -> T:
        """For a new claim. P04 handles exact durable idempotency replay separately."""
        preview = self.previews.resolve(handle, actor, session_hash)
        identity, manifest = preview.candidate.identity, preview.manifest
        if identity.registry != self.catalog.origin:
            raise ArchiveError("candidate_origin_changed")
        view, _, release = await self.catalog.select(
            identity.plugin_id,
            identity.version,
            host_version=host_version,
            prereleases=prereleases,
            enrolled_origin=enrolled_origin,
            current_version=current_version,
        )
        if (
            view.snapshot.generation != identity.snapshot_generation
            or view.snapshot.digest != identity.snapshot_digest
            or release["commit"] != identity.commit
            or release["sha256"] != identity.archive_digest
        ):
            raise ArchiveError("candidate_changed_refresh_consent")
        validate_public_receivers(manifest, receiver_owners=receiver_owners)
        if not configuration_requirements(manifest, settings or {}, present_secrets).ready:
            raise ArchiveError("candidate_configuration_required")
        validate_settings(manifest.get("settings_schema", {"properties": {}}), settings or {})
        with self.previews.claiming(handle, actor, session_hash):
            return await claim(identity, idempotency_key)


if __name__ == "__main__":
    archive_worker()
