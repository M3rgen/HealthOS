"""Host-side stream validation and no-clobber publication, using only the stdlib."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from select import select
from time import monotonic, sleep, time
from typing import BinaryIO
from uuid import uuid4

INVENTORY_LIMIT = 1024 * 1024
TABLE_LIMIT = 4096
MAX_BIGINT = 2**63 - 1
MAX_SYSTEM_ID = 2**64 - 1
SNAPSHOT = re.compile(rb"[0-9A-F]{8}-[0-9A-F]{8}-[1-9][0-9]{0,9}")
CHUNK_SIZE = 64 * 1024
COMMAND_TIMEOUT = 30
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
# Longer than an orderly stop: _client gives each of at most three children 2 + 2 seconds.
CLEANUP_TIMEOUT = 15
# All inventory queries share one limit: the base plus the rate for each GiB started of the source
# database (30 GiB: 2710 s, 60 GiB: 4510 s, 90 GiB: 6310 s). The counts of about 30 GiB took
# 475 s when measured. The base alone holds until the size is read. This is the `snapshot`
# step of recovery_limits.py, which counts the same rows after a restore; this file cannot
# import it, because the root backup unit runs only the files it has checked. A test keeps this
# limit from being the lower one.
GIB = 1024**3
INVENTORY_BASE = 910
INVENTORY_PER_GIB = 60
# 23 days. PostgreSQL's statement_timeout counts milliseconds in 31 bits.
INVENTORY_MAX = 2_000_000
FALLBACK = 75
PUBLICATION_FAILED = 3
EMPTY_CIPHERTEXT = 4
ALLOCATION_FAILED = 5
DUMP_FAILED = 6
BASE_ENV = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TZ")
DOCKER_ENV = (
    "DOCKER_CONFIG",
    "DOCKER_CONTEXT",
    "DOCKER_HOST",
    "DOCKER_TLS",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "DOCKER_API_VERSION",
    "SSH_AUTH_SOCK",
    "XDG_CONFIG_HOME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)
CRYPTO_ENV = ("GNUPGHOME", "GPG_TTY", "TERM", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR")
UNAVAILABLE_NOTICE = "backup: inventory unavailable / yedek envanteri oluşturulamadı"
INVENTORY_FIELDS = {
    "schema_version",
    "backup_created_at",
    "source_system_identifier",
    "source_database_name",
    "dump_sha256",
    "dump_bytes",
    "source_database_bytes",
    "alembic_heads",
    "tables",
}


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate inventory field")
    return result


def _json(raw: bytes | bytearray):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)


def _matches(pattern: str, value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _identifier(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value.encode("utf-8")) <= 63 and "\0" not in value


def _integer(value: object, minimum: int, maximum: int = MAX_BIGINT) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _table_key(table: object) -> tuple[str, str]:
    if not isinstance(table, dict) or set(table) != {"schema", "name", "kind", "rows"}:
        raise ValueError("invalid inventory table fields")
    schema, name, kind, rows = (table[key] for key in ("schema", "name", "kind", "rows"))
    if not _identifier(schema) or not _identifier(name):
        raise ValueError("invalid inventory table identifier")
    if schema.startswith("pg_") or schema == "information_schema":
        raise ValueError("system relation in inventory")
    if kind not in ("r", "p") or not _integer(rows, 0) or (kind == "p" and rows != 0):
        raise ValueError("invalid inventory table kind or count")
    return schema, name


def read_inventory(stream: BinaryIO) -> dict:
    """Read and validate one decrypted v1 document from a binary stream."""
    raw = bytearray()
    while len(raw) <= INVENTORY_LIMIT and (
        chunk := stream.read(min(CHUNK_SIZE, INVENTORY_LIMIT + 1 - len(raw)))
    ):
        raw.extend(chunk)
    if len(raw) > INVENTORY_LIMIT:
        raise ValueError("inventory exceeds byte limit")
    try:
        doc = _json(raw)
        _validate_inventory(doc)
    except (RecursionError, UnicodeError) as exc:
        raise ValueError("invalid inventory encoding") from exc
    return doc


def _validate_inventory(doc: object) -> None:
    if not isinstance(doc, dict) or set(doc) != INVENTORY_FIELDS:
        raise ValueError("invalid inventory fields")
    if not _integer(doc["schema_version"], 1, 1):
        raise ValueError("unsupported inventory version")
    stamp = doc["backup_created_at"]
    if not _matches(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", stamp):
        raise ValueError("invalid inventory timestamp")
    datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    source_id = doc["source_system_identifier"]
    if not _matches(r"[1-9][0-9]{0,19}", source_id) or int(source_id) > MAX_SYSTEM_ID:
        raise ValueError("invalid source system identifier")
    if not _identifier(doc["source_database_name"]):
        raise ValueError("invalid source database name")
    if not _matches(r"[0-9a-f]{64}", doc["dump_sha256"]):
        raise ValueError("invalid dump digest")
    if any(not _integer(doc[key], 1) for key in ("dump_bytes", "source_database_bytes")):
        raise ValueError("invalid inventory byte count")
    heads = doc["alembic_heads"]
    if (
        not isinstance(heads, list)
        or not heads
        or not all(_matches(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,31}", rev) for rev in heads)
        or heads != sorted(set(heads))
    ):
        raise ValueError("invalid source revision stamps")
    _validate_tables(doc["tables"])


def _validate_tables(tables: object) -> None:
    if not isinstance(tables, list) or not 1 <= len(tables) <= TABLE_LIMIT:
        raise ValueError("invalid inventory table list")
    keys = [_table_key(table) for table in tables]
    if keys != sorted(set(keys)):
        raise ValueError("unsorted or duplicate inventory relations")
    if not _has_core_tables(set(keys)):
        raise ValueError("inventory lacks HealthOS tables")


def _has_core_tables(keys: set[tuple[str, str]]) -> bool:
    return ("public", "alembic_version") in keys and bool(
        keys & {("public", "raw_health_data"), ("public", "manual_measurements")}
    )


def _encode_inventory(doc: dict) -> bytes:
    _validate_inventory(doc)
    raw = (
        json.dumps(doc, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n"
    ).encode()
    if len(raw) > INVENTORY_LIMIT:
        raise ValueError("inventory exceeds byte limit")
    return raw


def verify_dump(stream: BinaryIO, inventory: dict) -> None:
    """Verify plaintext archive length and digest against a validated inventory."""
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(CHUNK_SIZE):
        digest.update(chunk)
        size += len(chunk)
    if size != inventory["dump_bytes"] or digest.hexdigest() != inventory["dump_sha256"]:
        raise ValueError("dump does not match inventory")


def forward_nonempty(source: BinaryIO, destination: BinaryIO) -> int:
    """Count plaintext bytes in bounded memory, forwarding only through the pipe."""
    size = 0
    while chunk := source.read(1024 * 1024):
        destination.write(chunk)
        size += len(chunk)
    destination.flush()
    if not size:
        raise ValueError("pg_dump stream is empty")
    return size


def create_partial(target: Path) -> Path:
    """Exclusively reserve a private file beside the intended final artifact."""
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".partial", dir=target.parent)
    os.close(fd)
    return Path(name)


def inventory_path(dump: Path) -> Path:
    method = dump.suffix.removeprefix(".")
    if method not in ("age", "gpg") or not dump.stem.endswith(".dump"):
        raise ValueError("encrypted dump required")
    return dump.with_name(f"inventory-{dump.name}.json.{method}")


def _sync_partial(partial: Path, target: Path) -> None:
    if partial.parent.resolve() != target.parent.resolve() or partial == target:
        raise ValueError("a separate temporary file in the backup directory is required")
    with partial.open("rb") as stream:
        if os.fstat(stream.fileno()).st_size == 0:
            raise ValueError("encrypted artifact is empty")
        os.fsync(stream.fileno())


def _finish_publication(partial: Path, target: Path) -> None:
    directory_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
        partial.unlink()
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _publish_inventory(partial: Path, target: Path) -> None:
    _sync_partial(partial, target)
    os.link(partial, target)
    _finish_publication(partial, target)


def publish(partial: Path, target: Path) -> Path:
    """Link complete ciphertext atomically; an existing name is never replaced.

    Both paths must be on the same filesystem. Unsupported hard links or exhausted
    name retries fail closed, leaving the caller's partial available for cleanup.
    Keep the .dump.age/.dump.gpg suffix for discovery, retention and restore.
    """
    stem, separator, method = target.name.rpartition(".dump.")
    if not stem or not separator or method not in ("age", "gpg"):
        raise ValueError("encrypted dump target required")
    _sync_partial(partial, target)

    candidate = target
    for _ in range(10):
        try:
            if os.path.lexists(inventory_path(candidate)):
                raise FileExistsError
            # Unlike rename/replace, link is an atomic create-if-absent operation,
            # including when candidate is a dangling symlink or a directory.
            os.link(partial, candidate)
            if os.path.lexists(inventory_path(candidate)):
                candidate.unlink()
                raise FileExistsError
        except FileExistsError:
            candidate = target.with_name(f"{stem}-{uuid4().hex}.dump.{method}")
        else:
            _finish_publication(partial, candidate)
            return candidate
    raise FileExistsError("could not allocate an unused backup name")


class EvidenceUnavailable(ValueError):
    """The snapshot path cannot provide evidence."""


class SnapshotRejected(EvidenceUnavailable):
    """The snapshot client could not connect or import the snapshot."""


@dataclass(frozen=True)
class BackupEnvironment:
    compose: dict[str, str]
    docker: dict[str, str]
    crypto: dict[str, str]


def _read_environment(stream: BinaryIO) -> BackupEnvironment:
    compose = {key: os.environ[key] for key in BASE_ENV if key in os.environ}
    compose.update(
        os.fsdecode(entry).split("=", 1) for entry in stream.read().split(b"\0") if entry
    )
    docker = {key: compose[key] for key in (*BASE_ENV, *DOCKER_ENV) if key in compose}
    crypto = {key: compose[key] for key in (*BASE_ENV, *CRYPTO_ENV) if key in compose}
    return BackupEnvironment(compose, docker, crypto)


def _capture(command: list[str], env: dict[str, str]) -> bytes:
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=COMMAND_TIMEOUT,
        env=env,
    ).stdout


def _bundled_database(model: dict) -> tuple[str, str]:
    services = model["services"]
    backup, postgres = services["backup"], services["postgres"]
    source, server = backup["environment"], postgres["environment"]
    entrypoint = backup["entrypoint"]
    # Confirm that the resolved service still runs the bundled full dump and
    # that libpq cannot pick a different endpoint through an override.
    prefix = (
        "if [ -t 1 ]; then echo 'Refusing to write an unencrypted dump to a terminal; "
        "run scripts/backup.sh.' >&2; exit 2; fi; exec pg_dump --format=custom --compress=9"
    )
    if (
        not isinstance(entrypoint, list)
        or len(entrypoint) != 3
        or entrypoint[:2] != ["/bin/sh", "-c"]
        or " ".join(entrypoint[2].split()) != prefix
        or backup.get("command")
        or backup["image"] != postgres["image"]
        or not postgres["image"].startswith("postgres:17.")
        or any(
            backup.get(key)
            for key in (
                "build",
                "network_mode",
                "links",
                "external_links",
                "extra_hosts",
                "volumes",
                "configs",
                "secrets",
            )
        )
        or set(source) != {"PGHOST", "PGUSER", "PGDATABASE", "PGPASSWORD"}
    ):
        raise EvidenceUnavailable("unsupported backup service")
    if (
        source["PGHOST"] != "postgres"
        or not _matches(r"[a-z_][a-z0-9_]{0,62}", source["PGUSER"])
        or not _matches(r"[a-z_][a-z0-9_]{0,62}", source["PGDATABASE"])
        or server["POSTGRES_USER"] != source["PGUSER"]
        or server["POSTGRES_DB"] != source["PGDATABASE"]
        or not source["PGPASSWORD"]
        or server["POSTGRES_PASSWORD"] != source["PGPASSWORD"]
        or set(backup["networks"]) != {"database"}
        or "database" not in postgres["networks"]
        or model["networks"]["database"].get("external")
    ):
        raise EvidenceUnavailable("unsupported backup source")
    for service, config in services.items():
        network = (config.get("networks") or {}).get("database") or {}
        if service != "postgres" and (
            config.get("container_name") == "postgres" or "postgres" in network.get("aliases", [])
        ):
            raise EvidenceUnavailable("ambiguous backup source")
    return source["PGUSER"], source["PGDATABASE"]


def _snapshot_source(
    compose: list[str], env: BackupEnvironment
) -> tuple[list[str], list[str], str]:
    model = _json(_capture([*compose, "config", "--format", "json"], env.compose))
    user, database = _bundled_database(model)
    container_id = (
        _capture([*compose, "ps", "-q", "--no-trunc", "postgres"], env.compose).strip().decode()
    )
    pinned = env.compose.get("HEALTHOS_RECOVERY_POSTGRES_ID")
    if not _matches(r"[0-9a-f]{64}", container_id) or (pinned and pinned != container_id):
        raise EvidenceUnavailable("expected one running PostgreSQL container")
    (container,) = _json(
        _capture(["docker", "inspect", "--type", "container", container_id], env.docker)
    )
    labels = container["Config"]["Labels"]
    server = model["services"]["postgres"]["environment"]
    environment = dict(item.split("=", 1) for item in container["Config"]["Env"])
    endpoint = container["NetworkSettings"]["Networks"][model["networks"]["database"]["name"]]
    if (
        container["Id"] != container_id
        or not container["State"]["Running"]
        or labels.get("com.docker.compose.project") != model["name"]
        or labels.get("com.docker.compose.service") != "postgres"
        or labels.get("com.docker.compose.oneoff", "").lower() != "false"
        or "postgres" not in endpoint["Aliases"]
        or container["Config"]["Image"] != model["services"]["postgres"]["image"]
        or any(
            environment.get(key) != server[key]
            for key in (
                "POSTGRES_USER",
                "POSTGRES_DB",
                "POSTGRES_PASSWORD",
            )
        )
    ):
        raise EvidenceUnavailable("running container does not match the backup service")
    # Explicit socket, credentials and clean libpq environment for both clients.
    client = [
        "docker",
        "exec",
        "-i",
        "--user",
        "postgres",
        container_id,
        "env",
        "-i",
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "LC_ALL=C",
    ]
    return client, ["-w", "-h", "/var/run/postgresql", "-U", user, "-d", database], database


@contextmanager
def _client(command: list[str], **pipes) -> Iterator[subprocess.Popen]:
    with subprocess.Popen(command, bufsize=0, **pipes) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                # Close input first so a remote psql can see EOF even if the
                # local Docker client needs to be terminated.
                if process.stdin is not None:
                    process.stdin.close()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


def inventory_seconds(database_bytes: int) -> int:
    grown = INVENTORY_BASE + INVENTORY_PER_GIB * -(-database_bytes // GIB)
    return min(grown, INVENTORY_MAX)


@contextmanager
def _named_limit(english: str, turkish: str, seconds: float) -> Iterator[None]:
    """Name the time limit that cost the backup its inventory; the dump is already published."""
    try:
        yield
    except (TimeoutError, subprocess.TimeoutExpired):
        print(
            f"backup: time limit reached: {english} did not finish in {seconds} s / "
            f"Süre sınırı aşıldı: {turkish} {seconds} saniyede bitmedi",
            file=sys.stderr,
        )
        raise


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("backup client timed out")
    return remaining


def _write_pipe(pipe: BinaryIO, raw: bytes, deadline: float) -> None:
    pending = memoryview(raw)
    os.set_blocking(pipe.fileno(), False)
    while pending:
        if not select([], [pipe], [], _remaining(deadline))[1]:
            raise TimeoutError("backup client input timed out")
        try:
            written = os.write(pipe.fileno(), pending)
        except BlockingIOError:
            continue
        pending = pending[written:]


class _Exporter:
    def __init__(self, process: subprocess.Popen):
        self.process = process
        self.buffer = b""
        self.bound_statements = False

    def query(self, sql: str, deadline: float) -> bytes:
        if self.bound_statements:
            # Rounded up: a statement the server cancels has then reached the deadline here too.
            millis = int(_remaining(deadline) * 1000) + 1
            sql = f"SET LOCAL statement_timeout = {millis}; {sql.lstrip()}"
        _write_pipe(self.process.stdin, (sql + "\n").encode(), deadline)
        while b"\0" not in self.buffer:
            if not select([self.process.stdout], [], [], _remaining(deadline))[0]:
                raise TimeoutError("snapshot exporter timed out")
            chunk = os.read(self.process.stdout.fileno(), CHUNK_SIZE)
            if not chunk:
                _remaining(deadline)  # psql leaves when the server cancels its statement.
            if not chunk or len(self.buffer) + len(chunk) > INVENTORY_LIMIT + 1:
                raise EvidenceUnavailable("incomplete or oversized exporter result")
            self.buffer += chunk
        record, _, self.buffer = self.buffer.partition(b"\0")
        return record

    def finish(self, deadline: float) -> None:
        if self.query("COMMIT; SELECT true;", deadline) != b"t":
            raise EvidenceUnavailable("snapshot transaction did not complete")
        self.process.stdin.close()
        if self.process.wait(timeout=_remaining(deadline)) != 0 or self.buffer:
            raise EvidenceUnavailable("snapshot exporter did not exit cleanly")


IDENTITY_SQL = """
SELECT json_build_object(
    'source_system_identifier', system_identifier::text,
    'source_database_name', current_database(),
    'source_database_bytes', pg_database_size(current_database())
) FROM pg_catalog.pg_control_system();
"""

RELATIONS_SQL = """
SELECT coalesce(json_agg(r), '[]'::json) FROM (
    SELECT n.nspname AS schema, c.relname AS name, c.relkind AS kind, c.oid::bigint AS oid,
           c.relfilenode::bigint AS filenode,
           c.relpersistence = 'p' AND c.reltablespace = 0 AND c.relkind IN ('r', 'p') AS supported
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE (c.relkind IN ('r', 'p', 'f') OR c.relpersistence = 'u' OR c.reltablespace <> 0)
      AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    LIMIT 4097
) AS r;
"""


def _quote(name: str) -> str:
    if not _identifier(name):
        raise EvidenceUnavailable("invalid source identifier")
    return '"' + name.replace('"', '""') + '"'


def _source_relations(exporter: _Exporter, deadline: float) -> list[dict]:
    relations = _json(exporter.query(RELATIONS_SQL, deadline))
    if not isinstance(relations, list) or not 1 <= len(relations) <= TABLE_LIMIT:
        raise EvidenceUnavailable("unexpected relation list")
    if not _has_core_tables({(table["schema"], table["name"]) for table in relations}):
        raise EvidenceUnavailable("source lacks HealthOS tables")
    if any(table.pop("supported") is not True for table in relations):
        raise EvidenceUnavailable("unsupported relation")
    return relations


def _inventory_tables(exporter: _Exporter, tables: list[dict], deadline: float) -> list[dict]:
    for table in tables:
        qualified = f"{_quote(table['schema'])}.{_quote(table['name'])}"
        # The dump has already released its own locks. Take only immediate read
        # locks, then reject replacements or rewrites since the snapshot.
        literal = "E'" + qualified.replace("\\", "\\\\").replace("'", "''") + "'"
        oid, filenode = table.pop("oid"), table.pop("filenode")
        observed = exporter.query(
            f"LOCK TABLE ONLY {qualified} IN ACCESS SHARE MODE NOWAIT; "
            f"SELECT to_regclass({literal})::oid, "
            f"coalesce(pg_relation_filenode({literal}), 0::oid);",
            deadline,
        )
        if observed != f"{oid}|{filenode}".encode():
            raise EvidenceUnavailable("relation changed since the snapshot")
        table["rows"] = _json(exporter.query(f"SELECT count(*) FROM ONLY {qualified};", deadline))
    return sorted(tables, key=_table_key)


def _collect_inventory(
    exporter: _Exporter,
    database: str,
    stamp: str,
    dump: tuple[str, int],
) -> bytes:
    started = monotonic()
    exporter.bound_statements = True
    deadline = started + INVENTORY_BASE
    with _named_limit("reading the database size", "veritabanı boyutunun okunması", INVENTORY_BASE):
        relations = _source_relations(exporter, deadline)
        source = _json(exporter.query(IDENTITY_SQL, deadline))
    if source["source_database_name"] != database:
        raise EvidenceUnavailable("source database mismatch")
    if not _integer(source["source_database_bytes"], 1):
        raise EvidenceUnavailable("unreadable source database size")
    seconds = inventory_seconds(source["source_database_bytes"])
    deadline = started + seconds
    with _named_limit("the inventory counts", "envanter sayımı", seconds):
        if (
            exporter.query(
                "SELECT t.spcname = 'pg_default' FROM pg_catalog.pg_database d "
                "JOIN pg_catalog.pg_tablespace t ON t.oid = d.dattablespace "
                "WHERE d.datname = current_database();",
                deadline,
            )
            != b"t"
        ):
            raise EvidenceUnavailable("unsupported database tablespace")
        tables = _inventory_tables(exporter, relations, deadline)
        heads = _json(
            exporter.query(
                "SELECT coalesce(json_agg(version_num), '[]'::json) FROM public.alembic_version;",
                deadline,
            )
        )
        exporter.finish(deadline)
    timestamp = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").isoformat() + "Z"
    return _encode_inventory(
        {
            **source,
            "schema_version": 1,
            "backup_created_at": timestamp,
            "dump_sha256": dump[0],
            "dump_bytes": dump[1],
            "alembic_heads": sorted(heads),
            "tables": tables,
        }
    )


def _snapshot_connection_failed(errors: bytes, snapshot: str) -> bool:
    expired = (
        b'ERROR:  invalid snapshot identifier: "' + snapshot.encode() + b'"' in errors
        and f"SET TRANSACTION SNAPSHOT '{snapshot}'".encode() in errors
    )
    return expired or errors.startswith(
        (b"pg_dump: error: connection to server", b"Error response from daemon: ")
    )


def _forward_snapshot(
    dump: subprocess.Popen, destination: BinaryIO, snapshot: str
) -> tuple[str, int]:
    inputs = [dump.stdout, dump.stderr]
    digest, size, header, errors = hashlib.sha256(), 0, b"", b""
    while inputs:
        for pipe in select(inputs, [], [])[0]:
            chunk = os.read(pipe.fileno(), CHUNK_SIZE)
            if not chunk:
                inputs.remove(pipe)
            elif pipe is dump.stderr:
                errors = (errors + chunk)[-CHUNK_SIZE:]
            else:
                if len(header) < 5:
                    header = (header + chunk)[:5]
                # FileIO can return a short write when a signal interrupts it.
                pending = memoryview(chunk)
                while pending:
                    pending = pending[destination.write(pending) :]
                digest.update(chunk)
                size += len(chunk)
    if dump.wait() != 0:
        if not size and _snapshot_connection_failed(errors, snapshot):
            raise SnapshotRejected("snapshot connection or import failed")
        raise ValueError("pg_dump failed")
    if header != b"PGDMP" or size < 12:
        raise ValueError("pg_dump returned a short or invalid custom stream")
    return digest.hexdigest(), size


def _encrypt_dump(
    command: list[str], snapshot: str, encrypt: list[str], partial: Path, env: BackupEnvironment
):
    with (
        partial.open("wb") as ciphertext,
        _client(encrypt, stdin=subprocess.PIPE, stdout=ciphertext, env=env.crypto) as crypto,
        _client(
            [*command, "--format=custom", "--compress=9", "--snapshot", snapshot],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env.docker,
        ) as dump,
    ):
        result = _forward_snapshot(dump, crypto.stdin, snapshot)
        crypto.stdin.close()
        if crypto.wait() != 0:
            raise ValueError("dump encryption failed")
        return result


@contextmanager
def _snapshot_export(compose: list[str], env: BackupEnvironment):
    with ExitStack() as cleanup:
        try:
            client, connection, database = _snapshot_source(compose, env)
            process = cleanup.enter_context(
                _client(
                    [
                        *client,
                        "PGCLIENTENCODING=UTF8",
                        "PGCONNECT_TIMEOUT=10",
                        # This statement_timeout covers only the snapshot export: every inventory
                        # query sets its own from the limit that grows with the database.
                        "PGOPTIONS=-c search_path=pg_catalog -c row_security=off "
                        "-c lock_timeout=15000 -c statement_timeout=900000",
                        "psql",
                        *connection,
                        "-XqAt",
                        "-0",
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-f",
                        "-",
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=env.docker,
                )
            )
            exporter = _Exporter(process)
            token = exporter.query(
                "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; "
                "SELECT pg_catalog.pg_export_snapshot();",
                monotonic() + COMMAND_TIMEOUT,
            )
            if not SNAPSHOT.fullmatch(token):
                raise EvidenceUnavailable("invalid snapshot identifier")
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
            subprocess.SubprocessError,
        ) as exc:
            raise EvidenceUnavailable("could not export snapshot") from exc
        yield (
            [*client, "pg_dump", *connection],
            token.decode("ascii"),
            exporter,
            database,
        )


def _write_inventory(raw: bytes, encrypt: list[str], dump: Path, env: BackupEnvironment) -> None:
    target = inventory_path(dump)
    partial = create_partial(target)
    try:
        with partial.open("wb") as ciphertext:
            with _named_limit("inventory encryption", "envanteri şifreleme", COMMAND_TIMEOUT):
                subprocess.run(
                    encrypt,
                    input=raw,
                    stdout=ciphertext,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=COMMAND_TIMEOUT,
                    env=env.crypto,
                )
        _publish_inventory(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def _already_stopping(_signum, _frame) -> None:
    pass


def _cancel(signum, _frame) -> None:
    """Stop once, and bound the cleanup.

    backup.sh passes on a stop the whole process group has already received. An exception raised
    just after Popen takes its wait lock leaves that lock held, and the next wait for the child
    never returns. So later stops are ignored, and the timer ends a wait the first one broke.
    """
    status = 130 if signum == signal.SIGINT else 143

    def give_up(_signum, _frame) -> None:
        raise SystemExit(status)

    for stop in STOP_SIGNALS:
        signal.signal(stop, _already_stopping)
    signal.signal(signal.SIGALRM, give_up)
    # Repeated, because the same lock can be waited for again on the way out.
    signal.setitimer(signal.ITIMER_REAL, CLEANUP_TIMEOUT, 1)
    raise SystemExit(status)


def _send_record(value: str) -> None:
    print(value, end="\0", flush=True)


def _record_dump(dump: Path) -> bool:
    """Let the shell record success before optional work consumes any space."""
    acknowledged = False

    def acknowledge(_signum, _frame):
        nonlocal acknowledged
        acknowledged = True

    previous = signal.signal(signal.SIGUSR1, acknowledge)
    try:
        _send_record("published")
        _send_record(str(dump))
        _send_record(str(os.getpid()))
        deadline = monotonic() + COMMAND_TIMEOUT
        with (
            suppress(TimeoutError),
            _named_limit(
                "recording the finished dump", "biten yedeğin kaydedilmesi", COMMAND_TIMEOUT
            ),
        ):
            while not acknowledged:
                _remaining(deadline)
                sleep(0.02)
        return acknowledged
    finally:
        signal.signal(signal.SIGUSR1, previous)


def _finish_inventory(
    dump: Path, encrypt: list[str], raw: bytes | None, env: BackupEnvironment
) -> Path:
    if raw is not None:
        try:
            _write_inventory(raw, encrypt, dump, env)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        else:
            return dump
    print(UNAVAILABLE_NOTICE, file=sys.stderr)
    if os.path.lexists(inventory_path(dump)):
        # Preserve a racing archive copy. Publish our dump under a new name
        # before removing its old link, so relocation cannot lose the dump.
        stem, method = dump.name.rsplit(".dump.", 1)
        try:
            return publish(dump, dump.with_name(f"{stem}-{uuid4().hex}.dump.{method}"))
        except OSError:
            print("backup: inventory name conflict / yedek envanteri adı çakıştı", file=sys.stderr)
    return dump


def _snapshot_backup(
    compose: list[str],
    encrypt: list[str],
    partial: Path,
    target: Path,
    stamp: str,
    env: BackupEnvironment,
) -> int:
    raw = None
    with _snapshot_export(compose, env) as (command, snapshot, exporter, database):
        digest = _encrypt_dump(command, snapshot, encrypt, partial, env)
        try:
            if partial.stat().st_size == 0:
                return EMPTY_CIPHERTEXT
            dump = publish(partial, target)
        except (OSError, ValueError):
            return PUBLICATION_FAILED
        if _record_dump(dump):
            try:
                raw = _collect_inventory(exporter, database, stamp, digest)
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                RecursionError,
                subprocess.SubprocessError,
            ):
                pass
    _send_record(f"path:{_finish_inventory(dump, encrypt, raw, env)}")
    return 0


def _create_backup(args: list[str]) -> int:
    target_arg, _, stamp, *commands = args
    separator = commands.index("--")
    compose = ["docker", "compose", *commands[:separator], "--profile", "backup"]
    encrypt = commands[separator + 1 :]
    target = Path(target_arg)
    env = _read_environment(sys.stdin.buffer)
    for signum in STOP_SIGNALS:
        signal.signal(signum, _cancel)
    try:
        partial = create_partial(target)
    except OSError:
        return ALLOCATION_FAILED
    handed_off = False
    try:
        try:
            return _snapshot_backup(compose, encrypt, partial, target, stamp, env)
        except EvidenceUnavailable as exc:
            if isinstance(exc, SnapshotRejected):
                # Discard this attempt after both clients have been reaped.
                partial.unlink()
                try:
                    partial = create_partial(target)
                except OSError:
                    return ALLOCATION_FAILED
            print(UNAVAILABLE_NOTICE, file=sys.stderr)
            _send_record("fallback")
            _send_record(str(partial))
            handed_off = True
            return FALLBACK
        except (OSError, ValueError, subprocess.SubprocessError):
            return DUMP_FAILED
    finally:
        if not handed_off:
            partial.unlink(missing_ok=True)


def _is_dump(path: Path) -> bool:
    return path.name.startswith("health-") and path.name.endswith(
        (".dump", ".dump.age", ".dump.gpg")
    )


def _old_regular_file(path: Path, cutoff: float) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_mtime <= cutoff


def _prune_companion(companion: Path, dump: Path) -> bool:
    if os.path.lexists(dump):
        return False
    try:
        companion.unlink(missing_ok=True)
    except OSError:
        print(
            "backup: could not prune inventory / eski yedek envanteri silinemedi", file=sys.stderr
        )
        return False
    return True


@contextmanager
def _prune_state(directory: Path):
    # The lock covers only this retention record, never the active backup.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _settle_prune(staged: Path, dump: Path, companion: Path) -> bool:
    removed = _prune_companion(companion, dump)
    if not removed:
        # Keep the original pair when an immutable or otherwise protected
        # companion cannot be removed. Never replace a racing dump.
        if not os.path.lexists(dump):
            os.link(staged, dump)
        if not staged.samefile(dump):
            raise FileExistsError("retention name is now occupied")
    _sync_directory(dump.parent)
    staged.unlink()
    return removed


def _prune_dump(dump: Path) -> bool:
    if dump.suffix not in (".age", ".gpg"):
        dump.unlink()
        return True
    companion = inventory_path(dump)
    if not os.path.lexists(companion):
        dump.unlink()
        return True

    directory = Path(tempfile.mkdtemp(prefix=".backup-prune-", dir=dump.parent))
    try:
        with _prune_state(directory) as fd:
            staged = directory / dump.name
            os.link(dump, staged)
            try:
                os.fsync(fd)
                _sync_directory(dump.parent)
                dump.unlink()
            except OSError:
                staged.unlink()
                raise
            return _settle_prune(staged, dump, companion)
    finally:
        with suppress(OSError):
            directory.rmdir()


def _recover_prunes(directory: Path) -> None:
    for marker in directory.glob(".backup-prune-*"):
        try:
            with _prune_state(marker):
                for staged in marker.iterdir():
                    if _is_dump(staged) and staged.suffix in (".age", ".gpg"):
                        dump = directory / staged.name
                        _settle_prune(staged, dump, inventory_path(dump))
                        with suppress(OSError):
                            marker.rmdir()
        except (FileNotFoundError, BlockingIOError):
            continue
        except OSError:
            print(
                "backup: could not resume pruning / yedek temizliği sürdürülemedi", file=sys.stderr
            )


def prune_backups(current: Path, days: int) -> int:
    # Preserve find's +N semantics, which round elapsed age down to whole days.
    cutoff = time() - (days + 1) * 86400
    _recover_prunes(current.parent)
    count = 0
    for dump in current.parent.iterdir():
        if dump == current or not _is_dump(dump) or not _old_regular_file(dump, cutoff):
            continue
        try:
            removed = _prune_dump(dump)
        except FileNotFoundError:
            continue
        except OSError:
            print("backup: could not prune dump / eski yedek silinemedi", file=sys.stderr)
            continue
        if removed:
            print(dump, file=sys.stderr)
            count += 1
    # Clean expired companions left by an older producer or a manual prune.
    # Give freshly copied companions the same grace period as dumps.
    for companion in current.parent.glob("inventory-health-*.dump.*.json.*"):
        name = companion.name.removeprefix("inventory-")
        dump_name, separator, method = name.rpartition(".json.")
        if (
            separator
            and method in ("age", "gpg")
            and dump_name.endswith(f".dump.{method}")
            and _old_regular_file(companion, cutoff)
        ):
            _prune_companion(companion, current.with_name(dump_name))
    return count


def main(args: list[str]) -> int:
    """Create an artifact or fallback partial, or forward the ordinary dump stream."""
    try:
        if len(args) >= 6 and args[0] == "create" and args[2] == "--snapshot":
            return _create_backup(args[1:])
        if len(args) == 3 and args[0] == "prune":
            print(prune_backups(Path(args[1]), int(args[2])))
            return 0
        if args == ["check-stream"]:
            forward_nonempty(sys.stdin.buffer, sys.stdout.buffer)
            return 0
        if len(args) == 2 and args[0] == "create":
            path = create_partial(Path(args[1]))
        elif len(args) == 3 and args[0] == "publish":
            path = publish(Path(args[1]), Path(args[2]))
        else:
            raise ValueError("invalid operation or arguments")
        print(path)
    except (OSError, ValueError):
        message = (
            "pg_dump stream is empty or could not be forwarded"
            if args == ["check-stream"]
            else "could not allocate or publish encrypted dump"
        )
        print(f"backup: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
