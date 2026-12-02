"""Local migration and publication helper for a consented plugin promotion."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import os
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID

from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from app.core.plugin_code import (
    DIGEST,
    PluginCodeError,
    configured_directory,
    open_receipt,
    read_receipt,
    receipt_contents,
    tree_inventory,
)
from app.core.plugin_paths import pinned_directory
from app.core.plugin_types import (
    AppliedRevision,
    CatalogSnapshot,
    Manifest,
    ManifestDigest,
    RegistryIdentity,
    Release,
    SnapshotDigest,
)
from app.db.postgres import CREDENTIAL_LOCK_KEY
from app.services.operations.plugin_catalog import CatalogError, PluginCatalog
from app.services.operations.plugin_install import (
    ArchiveError,
    locked_staging_directory,
    verified_archive,
)
from app.services.operations.plugin_state import check_catalog_candidate, release_from_catalog
from app.services.operations.plugin_state_storage import (
    CATALOG_LOCK,
    GLOBAL_LOCK,
    advisory_key,
    read_private_file,
    utc,
)
from scripts.plugin_migration_protocol import (
    ERROR_CODES,
    REQUEST_BYTES,
    RESULT_BYTES,
    HelperError,
    HelperRequest,
    MigrationRequest,
    RetirementRequest,
    decode_request,
    dispatched_result,
    peer_uid,
    receive,
    send,
)

# Use explicit columns so provisioning can grant SELECT on only the required intent evidence.
INTENT_QUERY = text("""
SELECT o.candidate, o.action, s.candidate AS slot_candidate, p.registry_identity AS enrolled,
       v.repository, v.tag, v.commit, v.archive_sha256, v.manifest_sha256, v.manifest,
       v.migrations, v.publisher, c.generation, c.digest, c.generated_at, c.verified_at, c.raw
  FROM public.plugin_activation_slot s
  JOIN public.plugin_operations o ON o.id=s.operation_id
  JOIN public.installed_plugins p ON p.id=o.plugin_id AND p.operation_id=o.id
  JOIN public.plugin_versions v ON v.plugin_id=p.id AND v.version=p.desired_version
  JOIN public.plugin_catalog_snapshots c ON c.registry_identity=:origin
 WHERE s.id=1 AND o.id=:operation AND p.id=:plugin AND p.generation=:generation
   AND o.desired_generation=p.generation AND s.boot_generation=:boot AND s.fencing_token=:token
   AND o.status='running' AND o.stage='migrating' AND p.state='migrating'
   AND o.action IN ('install','update','enable')
   AND v.version=(o.candidate->>'version')
""")


@dataclass(frozen=True)
class HelperConfig:
    registry: str
    code_root: Path
    credential_file: Path
    runtime_role: str


@dataclass(frozen=True)
class Approved:
    snapshot: CatalogSnapshot
    raw: bytes
    release: Release
    manifest: Manifest


class PinnedCatalog:
    """A helper may verify or fetch the agreed snapshot; it cannot change the registry decision."""

    def __init__(self, approved: Approved):
        self.approved = approved

    async def read(self, origin: RegistryIdentity) -> tuple[CatalogSnapshot, bytes] | None:
        item = self.approved
        return (item.snapshot, item.raw) if origin == item.snapshot.registry else None

    async def accept(
        self, snapshot: CatalogSnapshot, raw: bytes, *, previous: CatalogSnapshot | None
    ) -> None:
        item = self.approved
        if previous != item.snapshot or raw != item.raw or snapshot.digest != item.snapshot.digest:
            raise HelperError("candidate_mismatch")


def fetch_intent(conn: Connection, request: MigrationRequest, origin: RegistryIdentity) -> Approved:
    row = (
        conn.execute(
            INTENT_QUERY,
            {
                "origin": origin,
                "operation": UUID(request.operation_id),
                "plugin": request.plugin_id,
                "generation": request.generation,
                "boot": request.boot_generation,
                "token": request.fencing_token,
            },
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HelperError("stale_operation")
    return check_intent(row, request, origin)


def check_intent(row: Mapping, request: MigrationRequest, origin: RegistryIdentity) -> Approved:
    candidate, slot = row["candidate"], row["slot_candidate"]
    if not isinstance(candidate, dict) or not isinstance(slot, dict):
        raise HelperError("stale_operation")
    ignored = {"before_pointer", "before_state", "restart_boot_generation", "drain_failed"}
    if {k: v for k, v in slot.items() if k not in ignored} != candidate:
        raise HelperError("stale_operation")
    if (
        candidate.get("registry") != origin
        or not candidate.get("session_hash")
        or candidate.get("archive_digest") != request.archive_hash
        or candidate.get("manifest_digest") != request.manifest_hash
        or row["archive_sha256"] != request.archive_hash
        or row["manifest_sha256"] != request.manifest_hash
        or (
            row["enrolled"] != origin
            and not (candidate.get("reenroll") is True and row["action"] in {"install", "update"})
        )
    ):
        raise HelperError("candidate_mismatch")
    snapshot = CatalogSnapshot(
        origin,
        row["generation"],
        SnapshotDigest(row["digest"]),
        utc(row["generated_at"]),
        utc(row["verified_at"]),
    )
    check_catalog_candidate(snapshot, candidate)
    release = release_from_catalog(row["raw"], request.plugin_id, row["action"], candidate)
    if (
        release["publisher"]["repository"],
        release["tag"],
        release["commit"],
        release["publisher"],
        release["migrations"],
    ) != (row["repository"], row["tag"], row["commit"], row["publisher"], row["migrations"]):
        raise HelperError("candidate_mismatch")
    manifest = row["manifest"]
    if (
        manifest.get("id"),
        manifest.get("version"),
        manifest.get("migrations", {}).get("head"),
    ) != (request.plugin_id, candidate["version"], request.target_revision):
        raise HelperError("candidate_mismatch")
    return Approved(snapshot, row["raw"], release, manifest)


@contextmanager
def fenced_connection(
    engine: Engine, request: HelperRequest, origin: RegistryIdentity | None
) -> Iterator[Connection]:
    with engine.begin() as conn:
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        conn.exec_driver_sql("SET LOCAL search_path TO pg_catalog, pg_temp")
        conn.exec_driver_sql("SET LOCAL lock_timeout TO '2s'")
        conn.exec_driver_sql("SET LOCAL statement_timeout TO '15s'")
        locks = (GLOBAL_LOCK, request.plugin_id)
        if origin is not None:
            locks += (CATALOG_LOCK + origin,)
        for lock in locks:
            conn.execute(
                text("SELECT pg_catalog.pg_advisory_xact_lock(:scope, :key)"),
                {"scope": advisory_key(lock), "key": CREDENTIAL_LOCK_KEY},
            )
        yield conn


def helper_engine(path: Path) -> Engine:
    try:
        with configured_directory(path.parent) as directory:
            raw = read_private_file(directory, path.name, 8192)
        url = make_url(raw.decode().strip())
        if url.get_backend_name() != "postgresql" or not url.username:
            raise HelperError("unsafe_configuration")
        return create_engine(
            url.set(drivername="postgresql+psycopg"),
            connect_args={"connect_timeout": 5},
            hide_parameters=True,
        )
    except (ValueError, SQLAlchemyError, OSError):
        raise HelperError("unsafe_configuration") from None


def registry_origin(configured: str) -> RegistryIdentity:
    if configured == "off":
        raise HelperError("archive_unavailable")
    if configured.startswith("https://"):
        from app.services.operations.plugin_catalog import remote_origin

        return remote_origin(configured)[0]
    if not Path(configured).is_absolute() or "://" in configured:
        raise HelperError("unsafe_configuration")
    return RegistryIdentity(Path(configured).as_uri())


def code_directory(root: Path) -> None:
    with configured_directory(root) as directory:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022 or not info.st_mode & 0o011:
            raise HelperError("unsafe_configuration")


def unseal_directories(root: Path, *, dir_fd: int | None = None) -> None:
    # P03 removes private scratch. A retry may find a directory sealed by a stopped helper.
    try:
        with pinned_directory(root, dir_fd=dir_fd) as directory:
            for _, _, _, child in os.fwalk(".", dir_fd=directory, follow_symlinks=False):
                os.fchmod(child, 0o700)
    except FileNotFoundError:
        pass


def recover_scratch(root: Path) -> None:
    with locked_staging_directory(root) as (directory, _, _):
        unseal_directories(Path("inspection/verified"), dir_fd=directory)


def publish(root: Path, candidate: Path, archive_hash: str, expected: dict[str, str]) -> None:
    with pinned_directory(root) as directory, pinned_directory(candidate.parent) as source:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if present(directory, "." + archive_hash + ".retiring"):
            raise HelperError("quarantine_required")
        try:
            os.stat(archive_hash, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            with pinned_directory(Path(candidate.name), dir_fd=source) as tree:
                # Darwin requires a writable moved directory to replace its parent entry.
                # A stopped publisher leaves a private root; a retry verifies/seals it below.
                os.fchmod(tree, 0o700)
                os.rename(candidate.name, archive_hash, src_dir_fd=source, dst_dir_fd=directory)
                os.fchmod(tree, 0o555)
                os.fsync(tree)
            os.fsync(directory)
            os.fsync(source)
        else:
            with pinned_directory(Path(archive_hash), dir_fd=directory) as tree:
                private = stat.S_IMODE(os.fstat(tree).st_mode) == 0o700
                try:
                    actual = tree_inventory(tree, published=True, private_root=private)
                except (PluginCodeError, OSError):
                    raise HelperError("quarantine_required") from None
                if actual != expected:
                    raise HelperError("quarantine_required")
                if private:
                    os.fchmod(tree, 0o555)
                    os.fsync(tree)
            os.fsync(directory)
        write_receipt(directory, archive_hash, expected)


def present(directory: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def write_receipt(directory: int, archive: str, expected: dict[str, str]) -> None:
    receipt = receipt_contents(archive, expected)
    name = archive + ".tree-sha256"
    if present(directory, name):
        try:
            with open_receipt(directory, archive, os.geteuid()) as fd:
                if read_receipt(fd) != receipt:
                    raise HelperError("quarantine_required")
        except (OSError, PluginCodeError):
            raise HelperError("quarantine_required") from None
        return
    # Publication is serialized by the code root flock. No partial receipt is ever public.
    temporary = ".pending-tree-receipt"
    if present(directory, temporary):
        os.unlink(temporary, dir_fd=directory)
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(receipt)
            stream.flush()
            os.fchmod(stream.fileno(), 0o444)
            os.fsync(stream.fileno())
        os.rename(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        if present(directory, temporary):
            os.unlink(temporary, dir_fd=directory)


def retire_published_tree(code_root: Path, archive_sha256: str, manifest_sha256: str) -> None:
    """Called only after the lifecycle/DB fence authorizes retiring this recorded release."""
    if not DIGEST.fullmatch(archive_sha256) or not DIGEST.fullmatch(manifest_sha256):
        raise HelperError("invalid_request")
    code_directory(code_root)
    archive, receipt = archive_sha256, archive_sha256 + ".tree-sha256"
    tomb = "." + archive + ".retiring"
    try:
        with configured_directory(code_root) as directory:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not any(present(directory, n) for n in (archive, tomb, receipt)):
                return
            with open_receipt(directory, archive, os.geteuid()) as fd:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                saved = read_receipt(fd)
                if saved.splitlines()[:3] != [b"v1", archive.encode(), manifest_sha256.encode()]:
                    raise HelperError("quarantine_required")
                if present(directory, archive):
                    if present(directory, tomb):
                        raise HelperError("quarantine_required")
                    with pinned_directory(Path(archive), dir_fd=directory) as tree:
                        inventory = tree_inventory(tree, published=True)
                        if saved != receipt_contents(archive, inventory):
                            raise HelperError("quarantine_required")
                    os.rename(archive, tomb, src_dir_fd=directory, dst_dir_fd=directory)
                    os.fsync(directory)
                if present(directory, tomb):
                    unseal_directories(Path(tomb), dir_fd=directory)
                    shutil.rmtree(tomb, dir_fd=directory)
                    os.fsync(directory)
                os.unlink(receipt, dir_fd=directory)
                os.fsync(directory)
    except BlockingIOError:
        raise HelperError("candidate_in_use") from None
    except (PluginCodeError, OSError):
        raise HelperError("quarantine_required") from None


def migrate_tree(
    engine: Engine, config: HelperConfig, request: MigrationRequest, approved: Approved, root: Path
) -> tuple[AppliedRevision, ...]:
    from scripts.plugin_migration_runner import MigrationRefused, run_migrations

    origin = approved.snapshot.registry
    published = False
    try:
        original = tree_inventory(root, seal=True)
        with fenced_connection(engine, request, origin) as conn:
            current = fetch_intent(conn, request, origin)
            if (current.raw, current.release, current.manifest) != (
                approved.raw,
                approved.release,
                approved.manifest,
            ):
                raise HelperError("stale_operation")
            try:
                graph = run_migrations(
                    conn, root, request, approved.release, approved.manifest, config.runtime_role
                )
            except MigrationRefused as error:
                if str(error) == "migration_history":
                    raise HelperError("quarantine_required") from None
                raise
            if tree_inventory(root, published=True) != original:
                raise HelperError("publication_failed")
            try:
                publish(config.code_root, root, request.archive_hash, original)
            except OSError:
                raise HelperError("quarantine_required") from None
            published = True
        return graph
    except SQLAlchemyError:
        if published:
            raise HelperError("quarantine_required") from None
        raise
    finally:
        unseal_directories(root)


async def handle(
    config: HelperConfig, engine: Engine, request: HelperRequest
) -> tuple[AppliedRevision, ...]:
    code_directory(config.code_root)
    if isinstance(request, RetirementRequest):
        from scripts.plugin_retirement import executable_inventory

        with fenced_connection(engine, request, None) as conn:
            for archive, manifest in executable_inventory(conn, request):
                retire_published_tree(config.code_root, archive, manifest)
        return ()
    origin = registry_origin(config.registry)
    with fenced_connection(engine, request, origin) as conn:
        approved = fetch_intent(conn, request, origin)
    catalog = PluginCatalog(config.registry, PinnedCatalog(approved))
    await catalog.refresh()
    staging = config.code_root / ".inspection"
    recover_scratch(staging)
    async with verified_archive(
        catalog,
        approved.release,
        request.plugin_id,
        staging,
        expected_manifest=ManifestDigest(request.manifest_hash),
    ) as artifact:
        if artifact.manifest != approved.manifest:
            raise HelperError("candidate_mismatch")
        return migrate_tree(engine, config, request, approved, artifact.root)


def child(channel_fd: int, config: HelperConfig) -> None:
    """One disposable process per request; the listener never imports plugin code."""
    with socket.socket(fileno=channel_fd) as channel:
        engine = None
        try:
            request = decode_request(receive(channel, REQUEST_BYTES))
            engine = helper_engine(config.credential_file)
            applied = asyncio.run(handle(config, engine, request))
            send(
                channel,
                {"retired": True}
                if isinstance(request, RetirementRequest)
                else {"applied": list(applied)},
                RESULT_BYTES,
            )
        except (HelperError, PluginCodeError) as error:
            code = str(error)
            send(
                channel,
                {"error": code if code in ERROR_CODES else "helper_unavailable"},
                RESULT_BYTES,
            )
        except (ArchiveError, CatalogError):
            send(channel, {"error": "archive_unavailable"}, RESULT_BYTES)
        except Exception:
            # Parser, DB-driver and plugin exception messages may contain private inputs.
            send(channel, {"error": "migration_refused"}, RESULT_BYTES)
        finally:
            if engine is not None:
                engine.dispose()


def run_child(config: HelperConfig, request: HelperRequest) -> tuple[AppliedRevision, ...]:
    host = str(Path(__file__).resolve().parents[1])
    bootstrap = (
        "import sys;sys.path.insert(0,sys.argv.pop(1));"
        "from scripts.plugin_migration_worker import child_entry;child_entry()"
    )
    local, remote = socket.socketpair()
    with local, remote:
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                bootstrap,
                host,
                str(remote.fileno()),
                config.registry,
                str(config.code_root),
                str(config.credential_file),
                config.runtime_role,
            ],
            pass_fds=(remote.fileno(),),
            env={"PATH": os.defpath},
            start_new_session=True,
            cwd=host,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        remote.close()
        try:
            send(local, asdict(request), REQUEST_BYTES)
            graph = dispatched_result(local, retirement=isinstance(request, RetirementRequest))
            try:
                if process.wait(timeout=5):
                    raise HelperError("quarantine_required")
            except subprocess.TimeoutExpired:
                raise HelperError("quarantine_required") from None
            return graph
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()


def child_entry() -> None:
    fd, registry, root, credential, role = sys.argv[1:]
    child(int(fd), HelperConfig(registry, Path(root), Path(credential), role))


@contextmanager
def listener(path: Path) -> Iterator[socket.socket]:
    """Only the helper may replace its socket; the shared group may connect."""
    with configured_directory(path.parent) as parent:
        info = os.fstat(parent)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise HelperError("unsafe_configuration")
        fd = os.open(
            path.name + ".lock",
            os.O_CREAT | os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        try:
            lock = os.fstat(fd)
            if (
                not stat.S_ISREG(lock.st_mode)
                or lock.st_uid != os.geteuid()
                or lock.st_mode & 0o077
            ):
                raise HelperError("unsafe_configuration")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                old = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.geteuid():
                    raise HelperError("unsafe_configuration")
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.settimeout(1)
                    try:
                        probe.connect(os.fspath(path))
                    except ConnectionRefusedError:
                        os.unlink(path.name, dir_fd=parent)
                    else:
                        raise HelperError("helper_unavailable")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(os.fspath(path))
                try:
                    os.chown(path.name, -1, info.st_gid, dir_fd=parent, follow_symlinks=False)
                    os.chmod(path.name, 0o660, dir_fd=parent)
                    server.listen(2)
                    yield server
                finally:
                    os.unlink(path.name, dir_fd=parent)
        finally:
            os.close(fd)


def serve_connection(channel: socket.socket, uid: int, config: HelperConfig) -> None:
    try:
        if peer_uid(channel) != uid:
            raise HelperError("peer_denied")
        send(channel, {"ready": True}, REQUEST_BYTES)
        request = decode_request(receive(channel, REQUEST_BYTES))
        graph = run_child(config, request)
        send(
            channel,
            {"retired": True}
            if isinstance(request, RetirementRequest)
            else {"applied": list(graph)},
            RESULT_BYTES,
        )
    except (HelperError, OSError, struct.error, subprocess.TimeoutExpired) as error:
        code = str(error)
        try:
            send(
                channel,
                {"error": code if code in ERROR_CODES else "helper_unavailable"},
                RESULT_BYTES,
            )
        except OSError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", default=os.getenv("HEALTHOS_PLUGIN_REGISTRY", "off"))
    parser.add_argument("--code-root", type=Path, default=os.getenv("HEALTHOS_PLUGIN_CODE_DIR"))
    parser.add_argument(
        "--socket", type=Path, default=os.getenv("HEALTHOS_PLUGIN_MIGRATION_SOCKET")
    )
    parser.add_argument(
        "--credential-file", type=Path, default=os.getenv("HEALTHOS_PLUGIN_MIGRATION_DSN_FILE")
    )
    parser.add_argument("--runtime-role", required=True)
    parser.add_argument("--peer-uid", required=True, type=int)
    options = parser.parse_args()
    paths = (options.code_root, options.socket, options.credential_file)
    if (
        not all(isinstance(path, Path) and path.is_absolute() for path in paths)
        or options.peer_uid <= 0
        or options.peer_uid == os.geteuid()
        or os.geteuid() == 0
    ):
        parser.error("require separate unprivileged identities and absolute configured paths")
    config = HelperConfig(
        options.registry, options.code_root, options.credential_file, options.runtime_role
    )
    try:
        code_directory(config.code_root)
        with listener(options.socket) as server:
            while True:
                channel, _ = server.accept()
                with channel:
                    serve_connection(channel, options.peer_uid, config)
    except (ValueError, OSError):
        raise SystemExit("helper_unavailable") from None


if __name__ == "__main__":
    main()
