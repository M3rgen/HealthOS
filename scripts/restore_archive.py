"""Restore a HealthOS backup in a private drill / Yedeği yalıtılmış ortamda sınayın."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from select import select
from time import monotonic, sleep
from typing import BinaryIO

from . import plugin_volume_backup as plugin_backup
from . import recovery_handoff as handoff
from .backup_files import CHUNK_SIZE, INVENTORY_LIMIT, MAX_SYSTEM_ID, inventory_path, read_inventory
from .recovery_drill_status import (
    DRILL_FILE,
    DrillAttempt,
    active_drill_start,
    clear_drill_active,
    drill_is_active,
    mark_drill_active,
    read_recovery_drill,
    record_drill,
)
from .recovery_handoff import ERRORS, cold_check
from .recovery_resources import (
    DIRECTORY_FLAGS,
    HELPER,
    NONCE,
    PGDATA,
    PROJECT_LABEL,
    Attempt,
    Engine,
    Journals,
    Plan,
    RecoveryError,
    child_env,
    directory_lock,
    docker_engine,
    state_root,
)

ROOT = Path(__file__).resolve().parents[1]
GIB = 1024**3
MAX_DUMP = 1024 * GIB
MAX_DATABASE = 16 * MAX_DUMP
HEADROOM = 2 * GIB
IO_TIMEOUT = 3600
CONNECT_TIMEOUT = 90
DATABASE = "health"
RUNTIME_ROLE = "healthos_app"
PYTHON = "/app/.venv/bin/python"
PASSWORD_FILE = "/var/run/postgresql/recovery-password"
DUMP_NAME = re.compile(r"health-([0-9]{8}T[0-9]{6}Z)(?:-[0-9a-f]{32})?\.dump(?:\.(age|gpg))?")
SUPPORTED = (".dump", ".dump.age", ".dump.gpg")
# `healthos verify` stdout (app/cli/archive_commands.py): its summary line; when there is a
# breakdown, a line for Google (only with records set apart) and then always Garmin, Apple and
# Plugin/Eklenti, each with the records that cannot be reproduced (Garmin and Apple) or were not
# tried (Google, past the respelling bound) when there are any (lines may add those verified
# after respelling, which are no part of the count); and last the sentence that follows each
# nonzero count, in that order. Nothing else is printed there.
# Counts are bounded so that no line can cost the conversion more than a short integer.
_COUNT = "[0-9]{1,18}"
VERIFY_SUMMARY = re.compile(
    f"Verified {_COUNT} raw records, {_COUNT} earlier versions, "
    f"{_COUNT} stored Google responses and {_COUNT} identity aliases"
)
VERIFY_FAMILIES = ("Google", "Garmin", "Apple", "Plugin/Eklenti")
# The families a breakdown always lists, in order; Google's line may precede them.
VERIFY_LISTED = list(VERIFY_FAMILIES[1:])
VERIFY_UNTRIED = (
    "not tried, more than 8 respellable numbers / denenmedi, 8'den çok yeniden yazılabilir sayı"
)
VERIFY_FAMILY = re.compile(
    "("
    + "|".join(map(re.escape, VERIFY_FAMILIES))
    + f"): checked / denetlenen {_COUNT}, unavailable / erişilemeyen {_COUNT}, "
    f"mismatches / uyuşmazlık {_COUNT}"
    f"(?:, cannot be reproduced / yeniden üretilemez ({_COUNT}))?"
    f"(?:, {re.escape(VERIFY_UNTRIED)} ({_COUNT}))?"
    f"(?:, verified after respelling / yeniden yazımla doğrulanan {_COUNT})?"
    f"(?:, unsupported historical text / desteklenmeyen eski metin {_COUNT})?"
    f"(?:, reader limit / okuyucu sınırı {_COUNT})?"
)
VERIFY_NOTE = (
    "The database may have stored some numbers in its own form (-0.0 as 0.0, 1e+16 as "
    "10000000000000000), so these digests cannot be reproduced; a changed record holding "
    "such numbers may be counted here too. / Veritabanı bazı sayıları kendi biçiminde "
    "saklamış olabilir (-0.0'ı 0.0, 1e+16'yı 10000000000000000 olarak); bu yüzden bu kayıt "
    "özetleri yeniden üretilemez; böyle sayılar taşıyan değişmiş bir kayıt da burada "
    "sayılabilir."
)
VERIFY_UNTRIED_NOTE = (
    "The database may have stored numbers in its own form (-0.0 as 0.0, 1e+16 as "
    "10000000000000000); records holding more than 8 such numbers were not tried, so their "
    "digests are neither verified nor refused, and a changed record among them is counted there "
    "too. / Veritabanı sayıları kendi biçiminde saklamış olabilir (-0.0'ı 0.0, 1e+16'yı "
    "10000000000000000 olarak); böyle 8'den çok sayı taşıyan kayıtlar denenmedi, özetleri ne "
    "doğrulandı ne reddedildi; aralarındaki değişmiş bir kayıt da orada sayılır."
)
RESTORE_FLAGS = ("--no-owner", "--no-privileges", "--single-transaction", "--exit-on-error")
COLD_PHASES_BEFORE_RESTORE = frozenset({"reserved", "starting_postgres", "authenticating_dump"})
COLD_STATE_CHECK = "Private recovery state could not be opened / Özel kurtarma durumu açılamadı"
COLD_DOCKER_CHECK = "Docker daemon could not be selected / Docker sunucusu seçilemedi"
COLD_PORT_CHECK = "Application port check failed / Uygulama bağlantı noktaları denetlenemedi"
COLD_INPUT_CHECK = (
    "Restore dump or decryption file check failed / "
    "Kurtarma dökümü ya da şifre çözme dosyası doğrulanamadı"
)
SOCKET_OPTIONS = (
    "--no-password",
    "--username",
    DATABASE,
    "--dbname",
    DATABASE,
    "--host",
    "/var/run/postgresql",
)
PHYSICAL_SQL = """
SELECT system_identifier::text, current_database(), oid::text,
       current_setting('listen_addresses')
FROM pg_catalog.pg_control_system()
CROSS JOIN pg_catalog.pg_database WHERE datname=current_database();
"""
RELATIONS_SQL = """
SELECT coalesce(json_agg(r), '[]'::json) FROM (
    SELECT n.nspname AS schema, c.relname AS name, c.relkind AS kind,
           c.relpersistence='p' AND c.reltablespace=0 AND c.relkind IN ('r','p') AS supported
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
    WHERE (c.relkind IN ('r','p','f') OR c.relpersistence='u' OR c.reltablespace<>0)
      AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C"
    LIMIT 4097
) AS r;
"""
REVISION_SQL = (
    "SELECT coalesce(json_agg(version_num ORDER BY version_num), '[]') FROM public.alembic_version;"
)
PLUGIN_SQL = """
SELECT EXISTS (SELECT FROM public.plugin_applied_revisions)
    OR EXISTS (SELECT FROM public.installed_plugins)
    OR EXISTS (
        SELECT FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname = 'healthos_plugins' AND c.relkind IN ('r','p','v','m','S')
    );
"""
BOOTSTRAP = (
    "for i in $(seq 1 90); do "
    '[ ! -s "$POSTGRES_PASSWORD_FILE" ] || exec /usr/local/bin/docker-entrypoint.sh "$@"; '
    "sleep 1; done; exit 1"
)
INSTALL_PASSWORD = (
    f"umask 077; cat > {PASSWORD_FILE}.new; "
    f"test -s {PASSWORD_FILE}.new; mv {PASSWORD_FILE}.new {PASSWORD_FILE}"
)
LOAD_JOB_ENV = (
    "import json, os, sys; "
    "environment = os.environ | json.load(sys.stdin); "
    "os.execve(sys.argv[1], sys.argv[1:], environment)"
)
RELEASE_PROBE = """
import json
import sys
from alembic.config import Config
from alembic.script import ScriptDirectory
import app.models
from app.db.base import Base
from migrations.apple_legacy_stamp import CORE_PARENTS

release = ScriptDirectory.from_config(Config('/app/alembic.ini'))
heads = release.get_heads()
revisions = json.load(sys.stdin)
known = {step.revision for step in release.walk_revisions()}
# The online migration path also translates a sole retired Apple stamp.
if len(revisions) == 1 and CORE_PARENTS.get(revisions[0]) in known:
    known.add(revisions[0])
# Alembic owns the revision table outside the ORM.
tables = {table.name for table in Base.metadata.tables.values()}
tables.update({'alembic_version'})
print(json.dumps([sorted(heads), sorted(tables), sorted(set(revisions) - known)]))
"""


class Interrupted(RecoveryError):
    def __init__(self) -> None:
        super().__init__("interrupted")


@contextmanager
def stage(reason: str) -> Iterator[None]:
    try:
        yield
    except ERRORS as exc:
        raise RecoveryError(reason) from exc


@contextmanager
def _creation_receipt() -> Iterator[None]:
    # Let an in-flight create settle and persist the receipt before ordinary
    # signal unwinding. SIGKILL still leaves the durable intent for reconciliation.
    watched = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, watched)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def timestamp() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def backup_timestamp(name: str) -> str | None:
    match = DUMP_NAME.fullmatch(name)
    if match is not None:
        with suppress(ValueError):
            return datetime.strptime(match[1], "%Y%m%dT%H%M%SZ").isoformat() + "Z"
    return None


def _regular(directory: int, name: str, *, private: bool = False) -> BinaryIO:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o444:
            raise ValueError("readable regular file required")
        if private and (info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError("private file required")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    fd = os.open(path, DIRECTORY_FLAGS)
    try:
        yield fd
    finally:
        os.close(fd)


def _newest(directory: int) -> tuple[str, os.stat_result]:
    candidates: list[tuple[int, str, os.stat_result]] = []
    for name in os.listdir(directory):
        if not name.startswith("health-") or not name.endswith(SUPPORTED):
            continue
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            candidates.append((info.st_mtime_ns, name, info))
    if not candidates:
        raise ValueError("no supported backup")
    _, name, info = max(candidates)
    return name, info


def _config_value(raw: str) -> str:
    if raw[:1] not in ("'", '"'):
        return re.split(r"\s+#", raw, maxsplit=1)[0].strip()
    match = re.match(r"""(['"])((?:\\.|(?!\1)[^\\\n])*)\1\s*(?:#.*)?$""", raw)
    if match is None:
        raise ValueError("invalid backup path setting")
    return match[2].replace("\\" + match[1], match[1])


def _host_config(path: Path, *, optional: bool) -> dict[str, str]:
    keys = {"BACKUP_HOST_DIR", "BACKUP_STATUS_HOST_DIR"}
    settings = {}
    try:
        with (
            _directory(path.parent.resolve(strict=True)) as parent,
            _regular(parent, path.name) as stream,
        ):
            raw = stream.read(65_537)
            if len(raw) > 65_536:
                raise ValueError("backup configuration is oversize")
            for line in raw.decode().splitlines():
                match = re.fullmatch(r"\s*(?:export\s+)?([A-Z_]+)\s*=\s*(.*)", line)
                if match is not None and match[1] in keys:
                    settings[match[1]] = _config_value(match[2])
    except FileNotFoundError:
        if not optional:
            raise
    return settings


@dataclass(frozen=True)
class HostPaths:
    installation: Path
    backups: Path
    status: Path
    spool: Path
    state: Path

    @classmethod
    def resolve(cls, args: argparse.Namespace) -> HostPaths:
        install = args.install_dir.expanduser().resolve(strict=True)
        config_file = args.backup_config or Path("/etc/healthos/backup.env")
        settings = _host_config(config_file, optional=args.backup_config is None)
        backups = (
            install / (args.backup_dir or settings.get("BACKUP_HOST_DIR") or "backups")
        ).resolve()
        status = (
            install / (args.status_dir or settings.get("BACKUP_STATUS_HOST_DIR") or "backup-status")
        ).resolve()
        state = state_root(install)
        if any(
            state.is_relative_to(path) or path.is_relative_to(state)
            for path in (ROOT, install, backups, status)
        ):
            raise ValueError("recovery state overlaps installation files")
        if status.is_relative_to(backups) or backups.is_relative_to(status):
            raise ValueError("backup and app-readable directories overlap")
        return cls(install, backups, status, args.spool_dir or Path(tempfile.gettempdir()), state)


@dataclass
class Backup:
    directory: int
    name: str
    archive: BinaryIO
    key: BinaryIO | None

    @property
    def method(self) -> str:
        return Path(self.name).suffix

    def open_inventory(self) -> BinaryIO | None:
        if self.method not in (".age", ".gpg"):
            return None
        name = inventory_path(Path(self.name)).name
        try:
            return _regular(self.directory, name)
        except FileNotFoundError:
            return None

    def crypto(self) -> tuple[list[str], tuple[int, ...]]:
        if self.key is None:
            raise ValueError("selected backup decryption input required")
        self.key.seek(0)
        fd = self.key.fileno()
        if self.method == ".age":
            return ["age", "--decrypt", "--identity", f"/dev/fd/{fd}"], (fd,)
        return [
            "gpg",
            "--no-options",
            "--batch",
            "--quiet",
            "--no-tty",
            "--pinentry-mode",
            "loopback",
            "--passphrase-fd",
            str(fd),
            "--decrypt",
        ], (fd,)


def open_backup(stack: ExitStack, paths: HostPaths, args: argparse.Namespace) -> Backup:
    selection = (
        args.file if args.file is not None else (os.environ.get("HEALTHOS_RESTORE_FILE") or None)
    )
    path = Path(selection) if selection is not None else None
    directory = stack.enter_context(
        _directory(path.parent.resolve(strict=True) if path is not None else paths.backups)
    )
    name, selected = (path.name, None) if path is not None else _newest(directory)
    if not name.endswith(SUPPORTED):
        raise ValueError("unsupported backup extension")
    archive = stack.enter_context(_regular(directory, name))
    opened = os.fstat(archive.fileno())
    if selected is not None and (opened.st_dev, opened.st_ino) != (
        selected.st_dev,
        selected.st_ino,
    ):
        raise ValueError("backup changed during selection")
    key = None
    key_path = (
        args.identity_file
        if name.endswith(".age")
        else args.passphrase_file
        if name.endswith(".gpg")
        else None
    )
    if key_path is not None:
        parent = stack.enter_context(_directory(key_path.parent.resolve(strict=True)))
        key = stack.enter_context(_regular(parent, key_path.name, private=True))
    return Backup(directory, name, archive, key)


@contextmanager
def _child(argv: list[str], env: dict[str, str], **kwargs) -> Iterator[subprocess.Popen]:
    with subprocess.Popen(argv, env=env, stderr=subprocess.DEVNULL, **kwargs) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                with suppress(ProcessLookupError):
                    process.kill()
                process.wait()


@contextmanager
def _plaintext(backup: Backup, source: BinaryIO) -> Iterator[Iterator[bytes]]:
    source.seek(0)
    if backup.method == ".dump":
        yield iter(lambda: source.read(CHUNK_SIZE), b"")
        return
    command, fds = backup.crypto()
    env = child_env("HOME", "GNUPGHOME", "GPG_TTY", "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK")
    with _child(command, env, stdin=source, stdout=subprocess.PIPE, pass_fds=fds) as process:
        if process.stdout is None:
            raise ValueError("decryptor pipe unavailable")
        yield _chunks(process.stdout, monotonic() + IO_TIMEOUT)
        if process.wait(timeout=10) != 0:
            raise ValueError("decryptor failed")


def _chunks(stream: BinaryIO, deadline: float) -> Iterator[bytes]:
    while True:
        seconds = deadline - monotonic()
        if seconds <= 0 or not select([stream], [], [], seconds)[0]:
            raise TimeoutError("recovery stream timed out")
        chunk = os.read(stream.fileno(), CHUNK_SIZE)
        if not chunk:
            return
        yield chunk


def checked_inventory(backup: Backup, args: argparse.Namespace) -> dict | None:
    with stage("inventory_invalid"), ExitStack() as stack:
        source = backup.open_inventory()
        if source is None:
            return None
        stack.enter_context(source)
        raw = source.read(2 * INVENTORY_LIMIT + 1)
        if not raw or len(raw) > 2 * INVENTORY_LIMIT:
            raise ValueError("inventory ciphertext size")
        # A bounded immutable ciphertext copy prevents growth after its size check.
        private = stack.enter_context(tempfile.TemporaryFile())
        private.write(raw)
        private.flush()
        plain = bytearray()
        with _plaintext(backup, private) as chunks:
            for chunk in chunks:
                plain.extend(chunk)
                if len(plain) > INVENTORY_LIMIT:
                    raise ValueError("inventory plaintext size")
        inventory = read_inventory(io.BytesIO(plain))
        if inventory["source_database_name"] != DATABASE:
            raise ValueError("unsupported source database")
        for field in ("source_system_identifier", "source_database_name"):
            option = "expect_source_database" if field.endswith("_name") else "expect_" + field
            expected = getattr(args, option)
            if expected is not None and inventory[field] != expected:
                raise ValueError("source coordinates differ")
        return inventory


@dataclass(frozen=True)
class Capacity:
    dump: int
    database: int

    @property
    def pg(self) -> int:
        return (6 * self.database + 4) // 5 + HEADROOM

    def total(self, written: int = 0, *, loaded: int = 0) -> int:
        # Docker Desktop and remote daemons can share storage behind distinct
        # device numbers. Keep the conservative combined reserve at each end.
        return self.dump - written + HEADROOM + max(HEADROOM, self.pg - loaded)


def _legacy_size(backup: Backup) -> int:
    with stage("decrypt_failed"):
        if backup.method == ".dump":
            return os.fstat(backup.archive.fileno()).st_size
        size = 0
        with _plaintext(backup, backup.archive) as chunks:
            for chunk in chunks:
                size += len(chunk)
                if size > MAX_DUMP:
                    raise RecoveryError("space_failed")
        return size


def capacity_for(backup: Backup, inventory: dict | None, estimate: int) -> Capacity:
    size = inventory["dump_bytes"] if inventory else _legacy_size(backup)
    database = inventory["source_database_bytes"] if inventory else max(4 * size, GIB, estimate)
    if not 0 < size <= MAX_DUMP or not 0 < database <= MAX_DATABASE:
        raise RecoveryError("space_failed")
    return Capacity(size, database)


def host_space(spool: BinaryIO, minimum: int) -> None:
    with stage("space_failed"):
        space = os.fstatvfs(spool.fileno())
        if space.f_bavail * space.f_frsize < minimum:
            raise ValueError("insufficient spool space")


def spool_dump(backup: Backup, spool: BinaryIO, capacity: Capacity, inventory: dict | None) -> None:
    digest = hashlib.sha256()
    total = 0
    header = b""
    host_space(spool, capacity.total())
    with stage("decrypt_failed"), _plaintext(backup, backup.archive) as chunks:
        for chunk in chunks:
            if len(header) < 5:
                header = (header + chunk)[:5]
            new_total = total + len(chunk)
            if new_total > capacity.dump:
                raise RecoveryError("inventory_invalid" if inventory else "space_failed")
            with stage("space_failed"):
                host_space(spool, capacity.total(total))
                if spool.write(chunk) != len(chunk):
                    raise OSError("short spool write")
            total = new_total
            digest.update(chunk)
    if inventory and (
        total != inventory["dump_bytes"] or digest.hexdigest() != inventory["dump_sha256"]
    ):
        raise RecoveryError("inventory_invalid")
    if total < 12 or header != b"PGDMP":
        raise RecoveryError("restore_failed")
    with stage("space_failed"):
        spool.flush()
        os.fsync(spool.fileno())
        host_space(spool, capacity.total(total))
        spool.seek(0)


@dataclass(frozen=True)
class Job:
    role: str
    program: str
    arguments: tuple[str, ...] = ()
    environment: dict[str, str] | None = None
    user: str = "10001:10001"


class Target:
    def __init__(self, engine: Engine, attempt: Attempt) -> None:
        self.engine = engine
        self.attempt = attempt
        self.plan = attempt.plan
        self.identity: tuple[str, str, str] | None = None

    def _labels(self, role: str) -> list[str]:
        return [
            arg
            for key, value in self.plan.labels(role).items()
            for arg in ("--label", f"{key}={value}")
        ]

    def _create(self, role: str, command: list[str], *, env: dict[str, str] | None = None) -> str:
        with _creation_receipt():
            self.attempt.begin(role)
            # If the wrapper is killed, the Docker client holds this lock
            # until it finishes. A later wrapper cannot race the pending create.
            output = (
                subprocess.run(
                    self.engine.argv(*command),
                    env=self.engine.env | (env or {}),
                    pass_fds=(self.attempt.journals.fd,),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=60,
                )
                .stdout.decode("ascii")
                .strip()
            )
            return self.attempt.accept(self.engine, role, output).id

    def reserve(self) -> None:
        self._container(Job("reservation", "/bin/false"))
        self.plan.check_occupancy(self.engine, reserved=True)

    def allocate(self) -> None:
        self._create(
            "network",
            [
                "network",
                "create",
                "--driver",
                "bridge",
                "--internal",
                *self._labels("network"),
                "--",
                self.plan.name("network"),
            ],
        )
        for role in ("pgdata", "helper"):
            self._container(Job(role, "/bin/false"))

    def _container(self, job: Job) -> str:
        role = job.role
        network = "none"
        if role not in ("reservation", "pgdata", "helper", "disk"):
            network = "container:" + self.check()
        options = [
            "--name",
            self.plan.name(role),
            "--network",
            network,
            "--user",
            job.user,
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--log-driver",
            "none",
            "--restart",
            "no",
            "--no-healthcheck",
            "--pids-limit",
            "128",
            "--memory",
            "2g",
            "--interactive",
            "--entrypoint",
            job.program,
            *self._labels(role),
        ]
        for key in job.environment or {}:
            options.extend(["--env", key])
        mounts = {
            "pgdata": f"type=volume,target={PGDATA}",
            "helper": f"type=volume,target={HELPER}",
            "disk": f"type=volume,source={self.attempt.get('pgdata').volume},target={PGDATA}"
            + ",readonly"
            if role == "disk"
            else "",
            "role": f"type=volume,source={self.attempt.get('helper').volume},target={HELPER}"
            if role == "role"
            else "",
        }
        if mount := mounts.get(role):
            options.extend(["--mount", mount])
        # Docker obtains values from the client environment, not argv. Build it
        # anew so a role secret cannot reach inspect, exec, Compose or crypto.
        return self._create(
            role,
            ["container", "create", *options, self.plan.app_image, *job.arguments],
            env=job.environment,
        )

    def job(self, job: Job, *, stdin: BinaryIO | int = subprocess.DEVNULL) -> bytes:
        cold = isinstance(self.attempt, handoff.ColdAttempt)
        data = None
        launch = job
        if cold and job.environment:
            if stdin != subprocess.DEVNULL:
                raise ValueError("cold job accepts either input or a private environment")
            # Keep installer passwords out of Docker's persistent container config.
            data = json.dumps(job.environment).encode()
            launch = Job(
                job.role,
                PYTHON,
                ("-c", LOAD_JOB_ENV, job.program, *job.arguments),
                user=job.user,
            )
        identifier = self._container(launch)
        if job.role != "disk":
            self.check()
        self.attempt.check(self.engine, job.role, identifier)
        if cold:
            self._check_cold_job(identifier, launch, job.environment or {})
        source = {"stdin": stdin} if data is None else {"data": data}
        return self.engine.run(
            "container",
            "start",
            "--attach",
            "--interactive",
            identifier,
            timeout=IO_TIMEOUT,
            **source,
        )

    def _check_cold_job(self, identifier: str, job: Job, private_env: dict[str, str]) -> None:
        config = self.engine.inspect("container", identifier)["Config"]
        environment = dict(item.split("=", 1) for item in config["Env"] or ())
        if (
            config["Entrypoint"] != [job.program]
            or tuple(config["Cmd"] or ()) != job.arguments
            or config["User"] != job.user
            or environment.keys() & private_env.keys()
        ):
            raise RecoveryError("target_changed")

    def _postgres_model(self) -> dict:
        return {
            "services": {
                "postgres": {
                    "image": self.plan.postgres_image,
                    "pull_policy": "never",
                    "container_name": self.plan.name("postgres"),
                    "entrypoint": ["/bin/sh", "-ec", BOOTSTRAP.replace("$", "$$"), "recovery"],
                    "command": [
                        "postgres",
                        "-c",
                        "listen_addresses=127.0.0.1",
                        "-c",
                        "log_statement=none",
                    ],
                    "environment": {
                        "POSTGRES_USER": DATABASE,
                        "POSTGRES_DB": DATABASE,
                        "POSTGRES_PASSWORD_FILE": PASSWORD_FILE,
                    },
                    "restart": "no",
                    "stop_grace_period": "60s",
                    "read_only": True,
                    "logging": {"driver": "none"},
                    "cap_drop": ["ALL"],
                    "cap_add": ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"],
                    "security_opt": ["no-new-privileges:true"],
                    "mem_limit": "4g",
                    "pids_limit": 256,
                    "tmpfs": [
                        "/var/run/postgresql:rw,nosuid,nodev,noexec,mode=3775",
                        "/tmp:rw,nosuid,nodev,noexec,mode=1777",
                    ],
                    "volumes": ["pgdata:" + PGDATA],
                    "networks": {"isolated": {"aliases": ["postgres"]}},
                    # Compose supplies its reserved project label on the one-off.
                    "labels": {
                        key: value
                        for key, value in self.plan.labels("postgres").items()
                        if key != PROJECT_LABEL
                    },
                }
            },
            "volumes": {"pgdata": {"external": True, "name": self.attempt.get("pgdata").volume}},
            "networks": {"isolated": {"external": True, "name": self.plan.name("network")}},
        }

    def start(self, password: str) -> None:
        self.attempt.check(self.engine, "pgdata", self.attempt.get("pgdata").id)
        self.attempt.check(self.engine, "network", self.attempt.get("network").id)
        with tempfile.TemporaryDirectory(
            prefix="model-", dir=self.attempt.journals.root
        ) as directory:
            home = Path(directory)
            (home / "empty.env").touch()
            model = home / "compose.json"
            model.write_text(json.dumps(self._postgres_model()))
            self._create(
                "postgres",
                [
                    "compose",
                    "--project-directory",
                    directory,
                    "--project-name",
                    self.plan.project,
                    "--env-file",
                    str(home / "empty.env"),
                    "--file",
                    str(model),
                    "run",
                    "--no-deps",
                    "--detach",
                    "--use-aliases",
                    "--name",
                    self.plan.name("postgres"),
                    "--pull",
                    "never",
                    "postgres",
                ],
            )
        self._start_postmaster(password)

    def _start_postmaster(self, password: str) -> None:
        data = (password + "\n").encode()
        if isinstance(self.attempt, handoff.ColdAttempt):
            self.engine.run(
                "exec", "-i", self.check(), "/bin/sh", "-ec", INSTALL_PASSWORD, data=data
            )
        else:
            with tempfile.TemporaryFile() as secret:
                secret.write(data)
                secret.seek(0)
                self.exec("/bin/sh", "-ec", INSTALL_PASSWORD, stdin=secret)
        deadline = monotonic() + CONNECT_TIMEOUT
        while monotonic() < deadline:
            try:
                # The entrypoint's temporary initdb server has no TCP listener.
                candidate = self._physical()
                if candidate is not None:
                    self.identity = candidate
                    self.attempt.target_identity = candidate
                    self.attempt.save()
                    self.exec("/bin/rm", "-f", PASSWORD_FILE)
                    return
            except subprocess.CalledProcessError:
                pass
            sleep(0.5)
        raise ValueError("PostgreSQL readiness timeout")

    def check(self) -> str:
        identifier = self.attempt.get("postgres").id
        self.attempt.check(self.engine, "postgres", identifier)
        if self.identity is not None:
            network = self.attempt.get("network").id
            if set(self.engine.inspect("network", network).get("Containers") or ()) != {identifier}:
                raise RecoveryError("target_changed")
            if self._physical(checked=True) != self.identity:
                raise RecoveryError("target_changed")
        return identifier

    def exec(
        self, *args: str, stdin: BinaryIO | int = subprocess.DEVNULL, checked: bool = False
    ) -> bytes:
        # _physical does a direct exec after the same ownership check, without recursion.
        target = self.attempt.get("postgres").id if checked else self.check()
        return self.engine.run("exec", "-i", target, *args, stdin=stdin, timeout=IO_TIMEOUT)

    def sql(self, sql: str, *, checked: bool = False) -> str:
        identifier = self.attempt.get("postgres").id if checked else self.check()
        return (
            self.engine.run(
                "exec",
                "-i",
                "-e",
                "PGOPTIONS=-c search_path=pg_catalog "
                "-c statement_timeout=900000 -c lock_timeout=15000",
                identifier,
                "/usr/local/bin/psql",
                "-XqAt",
                *SOCKET_OPTIONS,
                "--set",
                "ON_ERROR_STOP=1",
                "--file",
                "-",
                data=sql.encode(),
                timeout=910,
            )
            .decode()
            .strip()
        )

    def _physical(self, *, checked: bool = False) -> tuple[str, str, str] | None:
        fields = self.sql(PHYSICAL_SQL, checked=checked).split("|")
        if (
            len(fields) != 4
            or fields[1] != DATABASE
            or not fields[0].isdigit()
            or not fields[2].isdigit()
        ):
            raise RecoveryError("target_changed")
        if self.identity is None and fields[3] == "":
            return None
        if fields[3] != "127.0.0.1":
            raise RecoveryError("target_changed")
        return fields[0], fields[1], fields[2]

    def disk_space(self, *, probe: bool = False) -> int:
        with stage("space_failed"):
            command = ("/bin/df", "-Pk", PGDATA)
            raw = self.job(Job("disk", command[0], command[1:])) if probe else self.exec(*command)
            lines = raw.decode("ascii").splitlines()
            if (
                len(lines) != 2
                or not lines[0].startswith("Filesystem")
                or len(lines[1].split()) != 6
            ):
                raise ValueError("unexpected df report")
            blocks = int(lines[1].split()[3])
            if blocks < 0:
                raise ValueError("invalid free space")
            return blocks * 1024

    def restore(self, spool: BinaryIO, capacity: Capacity, inventory: dict | None) -> None:
        with stage("restore_failed"):
            if inventory is not None:
                with stage("inventory_invalid"):
                    # With no --dbname, -l only reads the archive's TOC.
                    listing = self.exec("/usr/local/bin/pg_restore", "--list", stdin=spool)
                    validate_archive_database(listing, inventory["source_database_name"])
                    spool.seek(0)
            self._load(spool, capacity)

    def _load(self, spool: BinaryIO, capacity: Capacity) -> None:
        available = self.disk_space()
        minimum = capacity.total(capacity.dump)
        host_space(spool, minimum)
        if available < minimum:
            raise RecoveryError("space_failed")
        identifier = self.check()
        command = self.engine.argv(
            "exec",
            "-i",
            "-e",
            "PGAPPNAME=healthos-recovery-restore",
            identifier,
            "/usr/local/bin/pg_restore",
            *SOCKET_OPTIONS,
            *RESTORE_FLAGS,
        )
        with _child(command, self.engine.env, stdin=spool, stdout=subprocess.DEVNULL) as process:
            try:
                self._monitor(process, spool, capacity, available)
            except BaseException:
                # A Docker CLI exit does not necessarily terminate its exec'd
                # client. Stop this owned server so an open transaction rolls back.
                self.attempt.check(self.engine, "postgres", identifier)
                self.engine.run("container", "stop", "--time", "5", identifier)
                raise

    def _monitor(
        self, process: subprocess.Popen, spool: BinaryIO, capacity: Capacity, available: int
    ) -> None:
        until = monotonic() + IO_TIMEOUT
        while True:
            try:
                code = process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                code = None
            if code:
                raise ValueError("restore exited unsuccessfully")
            free = self.disk_space()
            needed = capacity.total(capacity.dump, loaded=max(0, available - free))
            host_space(spool, needed)
            if free < needed:
                raise RecoveryError("space_failed")
            if code == 0:
                return
            if monotonic() >= until:
                raise TimeoutError("restore deadline")


def validate_archive_database(listing: bytes, expected: str) -> None:
    # Header fields follow the fixed pg_restore -l comment preamble.
    header = listing.split(b"\n", 16)
    if len(header) < 7 or header[0] != b";" or not header[1].startswith(b"; Archive created at "):
        raise ValueError("missing archive preamble")
    metadata = header[2:] if header[2] != b";" else header[3:]
    if metadata[0] != f";     dbname: {expected}".encode() or not re.fullmatch(
        rb";     TOC Entries: [0-9]+", metadata[1]
    ):
        raise ValueError("archive source database differs")


def _quote(name: str) -> str:
    if not isinstance(name, str) or not 0 < len(name.encode()) <= 63 or "\0" in name:
        raise ValueError("invalid database identifier")
    return '"' + name.replace('"', '""') + '"'


def count_statement(relations: list[dict]) -> str:
    clauses = []
    for position, relation in enumerate(relations):
        if relation.pop("supported") is not True:
            raise ValueError("unsupported relation")
        name = _quote(relation["schema"]) + "." + _quote(relation["name"])
        clauses.append(f"({position}, (SELECT count(*) FROM ONLY {name}))")
    return (
        "SELECT json_agg(physical.row_total ORDER BY physical.ordinal) FROM (VALUES "
        + ", ".join(clauses)
        + ") AS physical(ordinal, row_total);"
    )


def read_snapshot(query: Callable[[str], str]) -> tuple[list[dict], list[str]]:
    relations = json.loads(query(RELATIONS_SQL))
    if not isinstance(relations, list) or not 1 <= len(relations) <= 4096:
        raise ValueError("invalid relation inventory")
    counts = json.loads(query(count_statement(relations)))
    if not isinstance(counts, list) or len(counts) != len(relations):
        raise ValueError("invalid relation counts")
    for relation, count in zip(relations, counts, strict=True):
        if type(count) is not int or count < 0:
            raise ValueError("invalid relation count")
        relation["rows"] = count
    public = {row["name"] for row in relations if row["schema"] == "public"}
    if "alembic_version" not in public or not public & {"raw_health_data", "manual_measurements"}:
        raise ValueError("unrecognized HealthOS archive")
    heads = json.loads(query(REVISION_SQL))
    if not heads or any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,31}", x) for x in heads):
        raise ValueError("unrecognized HealthOS revision")
    return relations, heads


def check_snapshot(
    query: Callable[[str], str], inventory: dict | None
) -> tuple[list[dict], list[str]]:
    with stage("inventory_invalid" if inventory is not None else "counts_failed"):
        actual = read_snapshot(query)
        if inventory is not None and actual != (inventory["tables"], inventory["alembic_heads"]):
            raise ValueError("restored snapshot differs")
        return actual


def _inspect_release(target: Target, stamps: list[str]) -> tuple[list[str], set[str]]:
    with stage("migrate_failed"), tempfile.TemporaryFile() as revisions:
        revisions.write(json.dumps(stamps).encode())
        revisions.seek(0)
        heads, tables, unknown = json.loads(
            target.job(Job("release", PYTHON, ("-c", RELEASE_PROBE)), stdin=revisions)
        )
        if not heads or unknown:
            raise ValueError("incompatible archive revision")
        return heads, set(tables)


@dataclass(frozen=True)
class Credentials:
    owner: str
    runtime: str
    runtime_role: str = RUNTIME_ROLE

    def environment(self, *, runtime: bool = False, provision: bool = False) -> dict[str, str]:
        account = self.runtime_role if runtime else DATABASE
        password = self.runtime if runtime else self.owner
        hostname = "postgres" if provision else "127.0.0.1"
        return {
            "APP_ENV": "test",
            "APP_HOST": "127.0.0.1",
            "HEALTHOS_SOURCES": "none",
            "DATABASE_URL": f"postgresql+asyncpg://{account}:{password}@{hostname}:5432/{DATABASE}",
        }


def unreproducible_count(output: bytes) -> int | None:
    """Records `healthos verify` counted as not reproducible or not tried; None if its output
    is unreadable."""
    try:
        lines = output.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return None
    if not lines or VERIFY_SUMMARY.fullmatch(lines[0]) is None:
        return None
    breakdown = lines[1:]
    # The notes follow the provider lines in this order, each only after its nonzero count.
    noted = []
    for note in (VERIFY_UNTRIED_NOTE, VERIFY_NOTE):
        noted.insert(0, bool(breakdown) and breakdown[-1] == note)
        if noted[0]:
            breakdown = breakdown[:-1]
    counts, families = [0, 0], []
    # Every line is read: a cut, unknown, missing or repeated one would leave out a count.
    for line in breakdown:
        if (found := VERIFY_FAMILY.fullmatch(line)) is None:
            return None
        # Only Google's line carries "not tried"; "cannot be reproduced" stays readable on any
        # line, as earlier images printed it for Google too. No command prints both for one line.
        if found[3] is not None and (found[1] != "Google" or found[2] is not None):
            return None
        families.append(found[1])
        counts[0] += int(found[2] or 0)
        counts[1] += int(found[3] or 0)
    if breakdown and families not in (VERIFY_LISTED, ["Google", *VERIFY_LISTED]):
        return None
    if noted != [count > 0 for count in counts]:
        return None
    return sum(counts)


def verify_core(target: Target, revisions: list[str], credentials: Credentials) -> int | None:
    """Check the restored core; returns `healthos verify`'s not reproducible count (or None)."""
    heads, expected = _inspect_release(target, revisions)
    role_env = {
        "POSTGRES_APP_USER": credentials.runtime_role,
        "POSTGRES_APP_PASSWORD": credentials.runtime,
    }
    provision = credentials.environment(provision=True) | role_env | {"PGHOSTADDR": "127.0.0.1"}
    with stage("role_failed"):
        check_env = role_env | {"DATABASE_URL": "postgresql://health@127.0.0.1:5432/health"}
        target.job(
            Job(
                "role-check",
                PYTHON,
                ("-m", "scripts.provision_app_role", "--check-only"),
                check_env,
            )
        )
    with stage("migrate_failed"):
        target.job(
            Job("migrate", "/app/.venv/bin/alembic", ("upgrade", "head"), credentials.environment())
        )
        schemas = json.loads(target.sql(RELATIONS_SQL))
        observed = {
            row["name"] for row in schemas if row["schema"] == "public" and row["supported"]
        }
        if not expected <= observed or json.loads(target.sql(REVISION_SQL)) != heads:
            raise ValueError("restored database differs from release schema")
    with stage("role_failed"):
        target.job(
            Job(
                "role",
                PYTHON,
                ("-m", "scripts.provision_app_role", "--plugin-credential", HELPER + "/connection"),
                provision,
                "10002:10002",
            )
        )
    with stage("verify_failed"):
        output = target.job(
            Job(
                "verify",
                "/app/.venv/bin/healthos",
                ("verify",),
                credentials.environment(runtime=True),
            )
        )
    return unreproducible_count(output)


@dataclass
class Summary:
    backup_at: str | None = None
    inventory: dict | None = None
    snapshot: tuple[list[dict], list[str]] | None = None
    plugin: str = "not checked / denetlenmedi"
    timings: list[tuple[str, int]] = field(default_factory=list)
    # From `healthos verify`; printed only when not 0, never part of the drill record.
    unreproducible: int | None = 0

    def unreproducible_line(self) -> str | None:
        if self.unreproducible == 0:
            return None
        count = "unknown / bilinmiyor" if self.unreproducible is None else self.unreproducible
        return f"Records not reproducible / Yeniden üretilemeyen kayıtlar: {count}"

    @contextmanager
    def measure(self, name: str) -> Iterator[None]:
        start = monotonic()
        yield
        self.timings.append((name, int(monotonic() - start)))


def _perform(
    target: Target,
    backup: Backup,
    args: argparse.Namespace,
    summary: Summary,
    *,
    credentials: Credentials | None = None,
) -> None:
    cold = target.attempt if isinstance(target.attempt, handoff.ColdAttempt) else None
    with summary.measure("Inventory / Envanter"):
        summary.inventory = checked_inventory(backup, args)
    if summary.inventory:
        summary.backup_at = summary.inventory["backup_created_at"]
        target.attempt.backup_at = summary.backup_at
        target.attempt.source_identity = (
            summary.inventory["source_system_identifier"],
            summary.inventory["source_database_name"],
        )
        target.attempt.save()
    capacity = capacity_for(backup, summary.inventory, args.legacy_database_bytes)
    if credentials is None:
        credentials = Credentials(secrets.token_hex(32), secrets.token_hex(32))
    with stage("space_failed"), tempfile.TemporaryFile(dir=args.paths.spool, buffering=0) as spool:
        host_space(spool, capacity.total())
        with stage("target_changed"):
            target.allocate()
        if target.disk_space(probe=True) < capacity.total():
            raise RecoveryError("space_failed")
        if cold is not None:
            cold.advance("starting_postgres")
            with stage("restore_failed"):
                target.start(credentials.owner)
            cold.advance("authenticating_dump")
        with summary.measure("Spool / Geçici dosya"):
            spool_dump(backup, spool, capacity, summary.inventory)
        if cold is None:
            with stage("restore_failed"):
                target.start(credentials.owner)
        if (
            summary.inventory
            and target.identity
            and target.identity[0] == summary.inventory["source_system_identifier"]
        ):
            raise RecoveryError("target_changed")
        with summary.measure("Restore / Geri yükleme"):
            if cold is not None:
                cold.advance("restore_may_commit")
            target.restore(spool, capacity, summary.inventory)
            if cold is not None:
                cold.advance("restore_committed")
    with summary.measure("Snapshot comparison / Anlık görüntü karşılaştırması"):
        summary.snapshot = check_snapshot(target.sql, summary.inventory)
    with summary.measure("Core verification / Çekirdek doğrulaması"):
        if cold is not None:
            cold.revisions = tuple(summary.snapshot[1])
            cold.advance("verifying_core")
        summary.unreproducible = verify_core(target, summary.snapshot[1], credentials)
    with stage("verify_failed"):
        plugin = (
            inventory_plugin_companion(backup)
            or args.plugins_present
            or target.sql(PLUGIN_SQL) == "t"
        )
        if plugin:
            summary.plugin = "pending / beklemede"
            if cold is not None:
                cold.plugin = "pending"
        elif args.no_plugins:
            summary.plugin = "none declared / eklenti olmadığı bildirildi"
            if cold is not None:
                cold.plugin = "none_declared"
        elif cold is not None:
            cold.plugin = "not_checked"
    if args.compare_live is not None:
        compare_live(args.compare_live, target, summary)


def inventory_plugin_companion(backup: Backup) -> bool:
    # Presence alone implies follow-up. Never read or decrypt plugin files here.
    for suffix in (".tar.age", ".tar.gpg"):
        try:
            os.stat(
                "plugins-" + backup.name + suffix, dir_fd=backup.directory, follow_symlinks=False
            )
        except FileNotFoundError:
            continue
        return True
    return False


def _comparison_env(path: Path) -> dict[str, str]:
    with (
        _directory(path.parent.resolve(strict=True)) as parent,
        _regular(parent, path.name, private=True) as stream,
    ):
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("comparison connection is oversize")
    data = json.loads(raw)
    if set(data) != {"host", "database", "port", "user", "password"}:
        raise ValueError("invalid comparison fields")
    if (
        not re.fullmatch(r"[a-zA-Z0-9._:-]+", data["host"])
        or type(data["port"]) is not int
        or not 1 <= data["port"] <= 65535
        or not data["password"]
        or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,62}", data["database"])
        or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,62}", data["user"])
        or data["user"] in ("postgres", DATABASE, RUNTIME_ROLE)
    ):
        raise ValueError("invalid comparison endpoint")
    return child_env() | {
        "PGHOST": data["host"],
        "PGPORT": str(data["port"]),
        "PGDATABASE": data["database"],
        "PGUSER": data["user"],
        "PGPASSWORD": data["password"],
        "PGCONNECT_TIMEOUT": "5",
        "PGOPTIONS": (
            "-c statement_timeout=15000 -c lock_timeout=3000 -c default_transaction_read_only=on "
            "-c search_path=pg_catalog -c row_security=off"
        ),
        "PGPASSFILE": "/dev/null",
        "PGSSLMODE": "verify-full",
        "PGSSLROOTCERT": str(Path.home() / ".postgresql" / "root.crt"),
        "PGGSSENCMODE": "disable",
        "PGAPPNAME": "healthos-drill-observation",
    }


COMPARE_SQL = r"""
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT json_build_array(system_identifier::text, current_database(), oid::text)
FROM pg_catalog.pg_control_system()
CROSS JOIN pg_catalog.pg_database WHERE datname=current_database();
SELECT (system_identifier::text <> :'target' AND NOT
    (SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls
     FROM pg_catalog.pg_roles WHERE rolname=current_user)
    AND NOT EXISTS (
        SELECT FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND c.relkind IN ('r','p')
        AND (has_table_privilege(c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER')
             OR has_any_column_privilege(c.oid, 'INSERT,UPDATE'))
    )) AS allowed FROM pg_catalog.pg_control_system()
\gset
\if :allowed
SELECT coalesce(json_agg(r), '[]'::json) FROM (
    SELECT n.nspname AS schema, c.relname AS name, c.relkind AS kind,
           ((xpath('/row/count/text()', query_to_xml(
               format('SELECT count(*) FROM ONLY %I.%I', n.nspname, c.relname),
               false, true, ''
           )))[1]::text)::bigint AS rows
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND c.relkind IN ('r','p')
    ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C"
    LIMIT 4097
) AS r;
\endif
COMMIT;
"""


def compare_live(path: Path, target: Target, summary: Summary) -> None:
    try:
        # First establish a distinct cluster and a SELECT-only login in the
        # same transaction that will read counts.
        match = re.fullmatch("[0-9]+", target.identity[0] if target.identity else "")
        if match is None:
            raise ValueError("target identity unavailable")
        result = subprocess.run(
            ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-v", "target=" + match[0], "-f", "-"],
            env=_comparison_env(path),
            input=COMPARE_SQL.encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=30,
        )
        identity, tables = (json.loads(row) for row in result.stdout.splitlines())
        if identity[0] == match[0] or len(tables) > 4096 or summary.snapshot is None:
            raise ValueError("comparison unavailable")
        same = tables == summary.snapshot[0]
    except subprocess.CalledProcessError:
        print(
            "Live comparison unavailable: server identity or read-only access could not be "
            "verified / Canlı karşılaştırma yapılamadı: sunucu kimliği veya salt okunur erişim "
            "doğrulanamadı"
        )
    except ERRORS:
        print("Live comparison unavailable / Canlı karşılaştırma yapılamadı")
    else:
        print(
            "Live counts match / Canlı sayılar eşleşiyor"
            if same
            else "Live counts differ / Canlı sayılar farklı"
        )


MESSAGES = {
    "decrypt_failed": "Decryption failed / Şifre çözülemedi",
    "restore_failed": "Restore failed / Geri yükleme başarısız",
    "inventory_invalid": "Inventory verification failed / Envanter doğrulanamadı",
    "target_changed": "Recovery target could not be established / Kurtarma hedefi doğrulanamadı",
    "space_failed": "Recovery storage check failed / Kurtarma alanı denetimi başarısız",
    "counts_failed": "Restored archive could not be identified / Geri yüklenen arşiv tanınamadı",
    "role_failed": "Recovery database roles failed verification / Kurtarma rolleri doğrulanamadı",
    "migrate_failed": "Recovery migration failed / Kurtarma göçü başarısız",
    "verify_failed": "Archive verification failed / Arşiv doğrulanamadı",
    "cleanup_failed": "Recovery cleanup failed / Kurtarma kaynakları temizlenemedi",
    "interrupted": "Recovery interrupted / Kurtarma yarıda kaldı",
}


def _outcome(summary: Summary, duration: int, reason: str | None) -> DrillAttempt:
    return {
        "result": "failed"
        if reason
        else "passed"
        if summary.inventory is not None
        else "restored_unverified",
        "reason": reason
        if reason
        else None
        if summary.inventory is not None
        else "inventory_missing",
        "backup_created_at": summary.backup_at,
        "duration_seconds": duration,
        "finished_at": timestamp(),
    }


def _publish_terminal(attempt: Attempt) -> int:
    result = attempt.outcome
    if result is None:
        raise ValueError("missing terminal recovery outcome")
    status = Path(attempt.plan.status_dir)
    record_drill(status, "backup_restore", result)
    if _matching_marker(attempt):
        clear_drill_active(status)
    if not attempt.retained:
        attempt.journals.remove(attempt.plan.nonce)
    return {"passed": 0, "failed": 1, "restored_unverified": 3}[result["result"]]


def _cleanup_failure(attempt: Attempt, summary: Summary, duration: int) -> int:
    status = Path(attempt.plan.status_dir)
    record_drill(status, "backup_restore", _outcome(summary, duration, "cleanup_failed"))
    if _matching_marker(attempt):
        clear_drill_active(status)
    print(MESSAGES["cleanup_failed"], file=sys.stderr)
    return 1


def _pending_attempt(journals: Journals) -> Attempt | None:
    pending = []
    for nonce in journals.ids():
        attempt = journals.read(nonce)
        if not attempt.retained or attempt.cleanup_requested_at or _matching_marker(attempt):
            pending.append(attempt)
    if len(pending) > 1:
        raise RecoveryError("cleanup_failed")
    return pending[0] if pending else None


def reconcile(journals: Journals, engine: Engine | None, status_dir: Path) -> int | None:
    attempt = _pending_attempt(journals)
    if attempt is None:
        if drill_is_active(status_dir):
            raise RecoveryError("interrupted")
        return None
    if attempt.outcome is None or attempt.retained:
        with ExitStack() as stack:
            selected = (
                engine if engine is not None else stack.enter_context(docker_engine(journals.root))
            )
            if not _reconcile_owned(attempt, selected):
                return 1
    _publish_terminal(attempt)
    print(
        "Previous recovery reconciled / Önceki kurtarma girişimi sonuçlandırıldı", file=sys.stderr
    )
    return 1


def _reconcile_owned(attempt: Attempt, engine: Engine) -> bool:
    if attempt.plan.engine != engine.id:
        if attempt.outcome is not None:
            raise RecoveryError("cleanup_failed")
        _cleanup_failure(attempt, Summary(), 0)
        return False
    if attempt.outcome is None or attempt.cleanup_requested_at is not None:
        try:
            attempt.cleanup(engine)
        except Interrupted:
            raise
        except (RecoveryError, *ERRORS):
            _cleanup_failure(attempt, Summary(), 0)
            return False
        started = attempt.cleanup_requested_at or attempt.plan.started_at
        elapsed = (datetime.now(UTC) - datetime.fromisoformat(started)).total_seconds()
        attempt.outcome = _outcome(
            Summary(backup_at=attempt.backup_at), max(0, int(elapsed)), "interrupted"
        )
        attempt.retained = False
        # Keep the cleanup timestamp available until the marker is cleared.
        attempt.save()
    return True


def _matching_marker(attempt: Attempt) -> bool:
    # A retained terminal must still finish publication if interruption occurred
    # after its durable disposition and before its own marker was cleared.
    started = attempt.cleanup_requested_at or attempt.plan.started_at
    return active_drill_start(Path(attempt.plan.status_dir)) == started


def _summary(summary: Summary, target: Target, outcome: DrillAttempt, install: Path) -> None:
    result = outcome["result"]
    if result == "failed":
        print(MESSAGES[outcome["reason"]], file=sys.stderr)
        return
    if summary.inventory is not None:
        source = summary.inventory
        print(
            f"Source / Kaynak: {source['source_system_identifier']}"
            f" / {source['source_database_name']}"
        )
    if target.identity is not None:
        print(f"Target / Hedef: {' / '.join(target.identity)}")
    if target.attempt.target_identity is not None:
        print(f"Attempt / Girişim: {target.attempt.plan.nonce}")
    if summary.snapshot is not None:
        rows, revisions = summary.snapshot
        print("Backup revisions / Yedek göçleri: " + ", ".join(revisions))
        print("Qualified table, expected, restored / Şemalı tablo, beklenen, yüklenen")
        expected_rows = (
            {(row["schema"], row["name"]): row["rows"] for row in summary.inventory["tables"]}
            if summary.inventory is not None
            else {}
        )
        for table in rows:
            expected = expected_rows.get((table["schema"], table["name"]), "-")
            print(f"{_quote(table['schema'])}.{_quote(table['name'])}\t{expected}\t{table['rows']}")
    print(f"Plugin recovery / Eklenti kurtarması: {summary.plugin}")
    if line := summary.unreproducible_line():
        print(line)
    for name, seconds in summary.timings:
        print(f"{name}: {seconds} s")
    print(f"Duration / Süre: {outcome['duration_seconds']} s")
    if result == "passed":
        print("Restored, content verified / Geri yüklendi, içerik doğrulandı")
    else:
        print("Restored, content not verified / Geri yüklendi, içerik doğrulanmadı")
    if target.attempt.retained:
        nonce = target.plan.nonce
        command = shlex.join(
            [
                *(["sudo"] if os.geteuid() == 0 and os.environ.get("SUDO_UID") else []),
                sys.executable,
                "-m",
                "scripts.restore_archive",
                "cleanup",
                "--install-dir",
                str(install),
                "--attempt",
                nonce,
            ]
        )
        print(f"Cleanup / Temizlik: {command}")


def _attempt_drill(target: Target, args: argparse.Namespace, backup: Backup) -> int:
    started = monotonic()
    attempt = target.attempt
    summary = Summary(backup_timestamp(backup.name))
    attempt.backup_at = summary.backup_at
    reason = None
    try:
        attempt.save()
        mark_drill_active(args.paths.status, attempt.plan.started_at)
        with stage("target_changed"):
            target.reserve()
        _perform(target, backup, args, summary)
    except RecoveryError as exc:
        reason = exc.reason
    except ERRORS:
        reason = "verify_failed"
    attempt.retained = attempt.plan.keep and reason is None
    if not attempt.retained:
        try:
            attempt.cleanup(target.engine)
        except (RecoveryError, *ERRORS):
            return _cleanup_failure(attempt, summary, int(monotonic() - started))
    attempt.outcome = _outcome(summary, int(monotonic() - started), reason)
    attempt.save()
    result = _publish_terminal(attempt)
    _summary(summary, target, attempt.outcome, args.paths.installation)
    return result


def _postgres_image() -> str:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    block = compose.partition("\n  postgres:\n")[2]
    result = re.match(r"    image: (postgres:[^\s]+@sha256:[0-9a-f]{64})\n", block)
    if result is None:
        raise ValueError("PostgreSQL image pin unavailable")
    return result[1]


def _cleanup_retained(journals: Journals, engine: Engine, nonce: str) -> int:
    if not NONCE.fullmatch(nonce):
        raise ValueError("invalid attempt ID")
    attempt = journals.read(nonce)
    pending = _pending_attempt(journals)
    if not attempt.retained or (
        pending is not None
        and (pending.plan.nonce != nonce or attempt.cleanup_requested_at is None)
    ):
        raise ValueError("attempt has not completed retention")
    if attempt.plan.engine != engine.id:
        raise RecoveryError("cleanup_failed")
    status = Path(attempt.plan.status_dir)
    if drill_is_active(status) and not _matching_marker(attempt):
        raise RecoveryError("cleanup_failed")
    if attempt.cleanup_requested_at is None:
        attempt.cleanup_requested_at = timestamp()
        attempt.save()
    mark_drill_active(status, attempt.cleanup_requested_at)
    try:
        attempt.cleanup(engine)
    except Interrupted:
        raise
    except (RecoveryError, *ERRORS):
        return _cleanup_failure(attempt, Summary(), 0)
    clear_drill_active(status)
    journals.remove(nonce)
    print("Retained resources removed / Saklanan kaynaklar temizlendi")
    return 0


def _status_preflight(directory: Path) -> None:
    status = read_recovery_drill(directory / DRILL_FILE)
    if status["status"] in ("invalid", "unreadable"):
        raise ValueError("unreadable drill status")
    if directory.exists() and not directory.is_dir():
        raise ValueError("invalid status directory")


def _cipher_digest(stream: BinaryIO) -> str:
    stream.seek(0)
    digest = hashlib.file_digest(stream, "sha256").hexdigest()
    stream.seek(0)
    return digest


def _plugin_companion(backup: Backup) -> str:
    return f"plugins-{backup.name}.tar{backup.method}"


def _cold_backup(backup: Backup, path: Path) -> dict:
    companion = None
    if backup.method != ".dump":
        try:
            with _regular(backup.directory, _plugin_companion(backup)) as stream:
                companion = _cipher_digest(stream)
        except (OSError, ValueError):
            pass
    return {
        "path": str(path),
        "sha256": _cipher_digest(backup.archive),
        "companion_sha256": companion,
    }


def _recover_cold(
    target: Target,
    cold: handoff.ColdModel,
    backup: Backup,
    args: argparse.Namespace,
    directory: int,
    images: dict[str, str],
) -> int:
    attempt = target.attempt
    if not isinstance(attempt, handoff.ColdAttempt):
        raise ValueError("cold journal required")
    started = monotonic()
    summary = Summary(backup_timestamp(backup.name))
    attempt.backup_at = summary.backup_at
    attempt.selected = {
        "endpoint": target.engine.endpoint.host,
        "tls": target.engine.endpoint.tls,
        "files": [str(path) for path in cold.selection.files],
        "images": images,
    }
    try:
        attempt.save()
        target.reserve()
        cold.occupancy(target.engine, reserved=attempt.plan.name("reservation"))
        cold.ports_available(target.engine)
        attempt.backup = _cold_backup(backup, args.file)
        _perform(target, backup, args, summary, credentials=Credentials(*cold.credentials))
        target.check()
        if _cipher_digest(backup.archive) != attempt.backup["sha256"]:
            raise RecoveryError("inventory_invalid")
        attempt.content = "verified" if summary.inventory else "restored_unverified"
        attempt.advance("core_verified")
        receipt = handoff.transfer_storage(target.engine, cold, attempt, directory, images)
        handoff.mark_ready(directory, receipt)
    except (RecoveryError, *ERRORS) as exc:
        reason = exc.reason if isinstance(exc, RecoveryError) else "verify_failed"
        _record_cold_failure(target.engine, attempt, reason)
        return 1
    evidence = "verified / doğrulandı" if summary.inventory else "not verified / doğrulanmadı"
    print("Core restored / Çekirdek geri yüklendi")
    print(f"Content evidence / İçerik kanıtı: {evidence}")
    print(f"Plugin recovery / Eklenti kurtarma: {summary.plugin}")
    if line := summary.unreproducible_line():
        print(line)
    print(f"Duration / Süre: {int(monotonic() - started)} s")
    print(f"Handoff / Devir: {cold.selection.state / handoff.HANDOFF}")
    print(f"COMPOSE_PROJECT_NAME={cold.selection.project}")
    print(f"COMPOSE_FILE={':'.join(receipt['files'])}")
    return 0


def _record_cold_failure(engine: Engine, attempt: handoff.ColdAttempt, reason: str) -> None:
    attempt.reason = reason
    with suppress(RecoveryError, *ERRORS):
        attempt.save()
    try:
        handoff.stop_staged(engine, attempt)
    except (RecoveryError, *ERRORS):
        print(
            "Check whether staged PostgreSQL stopped / Geçici PostgreSQL'in durduğunu denetleyin",
            file=sys.stderr,
        )
    print(MESSAGES[reason], file=sys.stderr)
    # The journal enters restore_may_commit before pg_restore; until then no row was loaded.
    print(
        "Target retained; no rows were restored / Hedef saklandı; hiçbir satır geri yüklenmedi"
        if attempt.phase in COLD_PHASES_BEFORE_RESTORE
        else "Target retained; rows may already be committed / "
        "Hedef saklandı; satırlar işlenmiş olabilir",
        file=sys.stderr,
    )
    print(f"Private journal / Özel günlük: {attempt.journals.root}", file=sys.stderr)


def _pinned_plaintext(stack: ExitStack, backup: Backup, expected: str, spool: Path) -> BinaryIO:
    # Authenticate the same bytes eventually fed to the target, even if the input is replaced.
    plaintext = stack.enter_context(tempfile.TemporaryFile(dir=spool))
    with tempfile.TemporaryFile(dir=spool) as ciphertext:
        digest = hashlib.sha256()
        while chunk := backup.archive.read(CHUNK_SIZE):
            digest.update(chunk)
            ciphertext.write(chunk)
        if digest.hexdigest() != expected:
            raise RecoveryError("inventory_invalid")
        ciphertext.seek(0)
        command, fds = backup.crypto()
        subprocess.run(
            command,
            stdin=ciphertext,
            stdout=plaintext,
            stderr=subprocess.DEVNULL,
            env=child_env("HOME", "GNUPGHOME", "GPG_TTY", "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK"),
            pass_fds=fds,
            check=True,
            timeout=IO_TIMEOUT,
        )
    plaintext.seek(0)
    return plaintext


def _restore_pinned_plugins(
    engine: Engine,
    cold: handoff.ColdModel,
    checked: handoff.CheckedHandoff,
    args: argparse.Namespace,
    directory: int,
) -> None:
    receipt = checked.receipt
    recorded = receipt["backup"]
    identifier = checked.postgres
    handoff.admitted(
        receipt["content"] == "verified" and recorded["companion_sha256"] is not None,
        "A verified backup and its recorded plugin companion are required / "
        "Doğrulanmış yedek ve kayıtlı eklenti eki gerekli",
    )
    state = cold.selection.state
    mapping = state / handoff.PLUGINS
    if os.path.lexists(state / handoff.PLUGIN_STORAGE):
        override = handoff.checked_plugin_override(engine, cold.selection, receipt, recovery=True)
        if not os.path.lexists(mapping):
            handoff.publish(directory, handoff.PLUGINS, override)
        print(f"Plugin volumes / Eklenti birimleri: {mapping}")
        return
    if os.path.lexists(mapping):
        raise RecoveryError("target_changed")
    if identifier is None:
        raise RecoveryError("target_changed")
    args.file = recorded["path"]
    psql = (
        "exec",
        "-i",
        identifier,
        "psql",
        "-XAtqw",
        *SOCKET_OPTIONS[1:],
        "--set=ON_ERROR_STOP=1",
    )
    runtime = cold.credentials[2]
    with ExitStack() as stack:
        backup = open_backup(stack, args.paths, args)
        spool = args.paths.spool
        dump = _pinned_plaintext(stack, backup, recorded["sha256"], spool)
        encrypted = stack.enter_context(_regular(backup.directory, _plugin_companion(backup)))
        companion = Backup(backup.directory, backup.name, encrypted, backup.key)
        archive = _pinned_plaintext(stack, companion, recorded["companion_sha256"], spool)
        preflight = plugin_backup.projection_preflight(runtime, live=True)
        if engine.run(*psql, "-c", preflight).strip() != b"t":
            raise RecoveryError("target_changed")
        volumes = {}
        try:
            for key in plugin_backup.VOLUMES:
                name = engine.run("volume", "create").decode().strip()
                volumes[key] = handoff.volume_identity(engine, name)
            names = {key: item["Name"] for key, item in volumes.items()}
            image = receipt["images"][cold.selection.app_ref]
            command = plugin_backup.archive_command(image, names, recorded["sha256"], restore=True)
            engine.run("run", "--pull", "never", *command[2:], stdin=archive, timeout=IO_TIMEOUT)
            engine.run(
                "exec",
                "-i",
                identifier,
                *plugin_backup.projection_restore(DATABASE),
                "--host",
                "/var/run/postgresql",
                "--no-password",
                stdin=dump,
                timeout=IO_TIMEOUT,
            )
            engine.run(
                *psql,
                "--set",
                f"runtime={runtime}",
                "--file=-",
                data=plugin_backup.PROJECTION_GRANTS.encode(),
            )
            # Keep ownership evidence before publishing the Compose mappings.
            handoff.record_plugins(directory, receipt, volumes)
        except BaseException:
            if not os.path.lexists(state / handoff.PLUGIN_STORAGE):
                for item in volumes.values():
                    with suppress(RecoveryError, *ERRORS):
                        if handoff.volume_identity(engine, item["Name"]) == item:
                            engine.run("volume", "rm", "--", item["Name"])
            raise
        handoff.publish(
            directory,
            handoff.PLUGINS,
            {"volumes": {key: {"external": True, "name": name} for key, name in names.items()}},
        )
    print(f"Plugin volumes / Eklenti birimleri: {mapping}")


def _cold_paths(selection: handoff.Selection, args: argparse.Namespace) -> HostPaths:
    return HostPaths(
        selection.install,
        selection.install / "backups",
        selection.install / "backup-status",
        args.spool_dir
        or Path(
            cold_check(
                "Recovery spool directory could not be selected / "
                "Kurtarma geçici dosya dizini seçilemedi",
                tempfile.gettempdir,
            )
        ),
        selection.state,
    )


def _backup_handoff(
    engine: Engine,
    selection: handoff.Selection,
    checked: handoff.CheckedHandoff,
    args: argparse.Namespace,
) -> None:
    if args.backup_config is None:
        raise handoff.ColdRefusal(
            "Select a private backup configuration / Özel yedek yapılandırmasını belirtin"
        )
    if checked.postgres is None:
        raise RecoveryError("target_changed")
    engine.argv()  # Confirm the endpoint before passing it to the shipped backup tools.
    env = (
        child_env("TMPDIR", "GNUPGHOME", "GPG_TTY", "XDG_RUNTIME_DIR")
        | engine.env
        | {
            "DOCKER_HOST": engine.endpoint.host,
            "DOCKER_CONFIG": str(Path.home() / ".docker"),
            "COMPOSE_ENV_FILES": str(selection.env_file),
            "COMPOSE_PROJECT_NAME": selection.project,
            "COMPOSE_FILE": ":".join(map(str, (*selection.files, *checked.extra))),
            "COMPOSE_PATH_SEPARATOR": ":",
            "BACKUP_ENV_FILE": str(args.backup_config.resolve(strict=True)),
            "BACKUP_HOST_DIR": str(args.paths.backups),
            "BACKUP_STATUS_HOST_DIR": str(args.paths.status),
            "BACKUP_RETENTION_DAYS": "0",
            "HEALTHOS_RECOVERY_POSTGRES_ID": checked.postgres,
        }
    )
    if "--tlsverify" in engine.endpoint.tls:
        env["DOCKER_TLS_VERIFY"] = "1"
    elif "--tls" in engine.endpoint.tls:
        env["DOCKER_TLS"] = "1"
    result = subprocess.run(
        ["bash", str(selection.install / "scripts/backup.sh"), "--pinned-handoff"],
        cwd=selection.install,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        text=True,
        timeout=IO_TIMEOUT,
    )
    args.file = selection.install / result.stdout.rstrip("\n")
    args.expect_source_system_identifier, args.expect_source_database, _ = checked.receipt["target"]
    with ExitStack() as stack:
        backup = open_backup(stack, args.paths, args)
        if not checked_inventory(backup, args):
            raise RecoveryError("inventory_invalid")
    if selection.state / handoff.PLUGINS in checked.extra:
        engine.argv()
        subprocess.run(
            [
                sys.executable,
                str(selection.install / "scripts/plugin_volume_backup.py"),
                "save",
                str(args.file),
            ],
            cwd=selection.install,
            env=env,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            check=True,
            timeout=IO_TIMEOUT,
        )
    print(args.file)


def _start_handoff_postgres(engine: Engine, cold: handoff.ColdModel, compose: list[str]) -> None:
    cold_check(
        "PostgreSQL startup command failed / PostgreSQL başlatma komutu başarısız",
        engine.run,
        *compose,
        "up",
        "-d",
        "--wait",
        "--no-deps",
        "--no-recreate",
        "--no-build",
        "--pull",
        "never",
        "postgres",
        timeout=IO_TIMEOUT,
    )
    cold_check(
        handoff.RECEIPT_CHECK,
        handoff.check_handoff,
        engine,
        cold,
        running=True,
        backup_config=None,
    )


def _dispatch_handoff(
    args: argparse.Namespace,
    engine: Engine,
    cold: handoff.ColdModel,
    directory: int,
    additional: tuple[Path, ...],
) -> int:
    selection = cold.selection
    running = args.running or args.action in ("restore-plugins", "backup", "start-writers")
    checked = cold_check(
        handoff.RECEIPT_CHECK,
        handoff.check_handoff,
        engine,
        cold,
        running=running,
        backup_config=args.backup_config,
        additional=additional,
    )
    compose = selection.compose(extra=checked.extra)
    args.paths = _cold_paths(selection, args)
    if args.action == "start-postgres":
        _start_handoff_postgres(engine, cold, compose)
    elif args.action == "restore-plugins":
        cold_check(
            "Pinned plugin replay failed / Eklentiler sabitlenmiş yedekten geri yüklenemedi",
            _restore_pinned_plugins,
            engine,
            cold,
            checked,
            args,
            directory,
        )
    elif args.action in ("backup", "start-writers"):
        handoff.admitted(
            checked.receipt["plugin"] == "none_declared"
            or selection.state / handoff.PLUGINS in checked.extra,
            "Complete plugin recovery before continuing / Önce eklenti kurtarmasını tamamlayın",
        )
        if args.action == "backup":
            cold_check(
                "Replacement backup check or creation failed / "
                "Yeni kurtarma yedeği oluşturulamadı ya da doğrulanamadı",
                _backup_handoff,
                engine,
                selection,
                checked,
                args,
            )
        else:
            final = handoff.ColdModel(selection, checked.model)
            cold_check(COLD_PORT_CHECK, final.ports_available, engine, webhook=args.webhook)
            services = ("app", "caddy") if args.webhook else ("app",)
            cold_check(
                "Writer startup command failed / Yazma yapan servislerin başlatma komutu başarısız",
                engine.run,
                *compose,
                "up",
                "-d",
                "--wait",
                "--no-recreate",
                "--no-build",
                "--pull",
                "never",
                *services,
                timeout=IO_TIMEOUT,
            )
            cold_check(
                handoff.RESERVATION_CHECK, handoff.check_reservation, engine, cold, checked.receipt
            )
            cold_check(
                "Recovery reservation removal command failed / "
                "Kurtarma rezervasyonunu kaldırma komutu başarısız",
                engine.run,
                "container",
                "rm",
                "--",
                checked.receipt["reservation"],
            )
    else:
        print("Handoff checked / Devir doğrulandı")
    return 0


def _dispatch_cold(args: argparse.Namespace) -> int:
    selection = cold_check(
        "Recovery installation selection failed / Kurtarma kurulumu seçilemedi",
        handoff.select_install,
        args.install_dir,
        args.project,
        args.compose_file,
    )
    postgres = cold_check(
        "PostgreSQL image pin could not be read / PostgreSQL imaj sabitlemesi okunamadı",
        _postgres_image,
    )
    with ExitStack() as stack:
        cold_check(
            "Recovery installation could not be locked / Kurtarma kurulumu kilitlenemedi",
            lambda: stack.enter_context(directory_lock(selection.install)),
        )
        checking = args.command != "into-empty"
        additional = ()
        directory = None
        if checking:
            directory = cold_check(
                COLD_STATE_CHECK, stack.enter_context, handoff.cold_state(selection)
            )
            if args.action in ("backup", "start-writers") or args.running:
                additional = handoff.additional_files(selection)
        else:
            cold_check(COLD_STATE_CHECK, handoff.assert_new, selection)
        endpoint, read_only = cold_check(
            COLD_DOCKER_CHECK, handoff.cold_engine, args.docker_context, host=args.docker_host
        )
        if checking:
            files = (*selection.files, selection.state / handoff.OVERRIDE, *additional)
            handoff.check_shell(read_only, selection, files, args.docker_context)
        cold = handoff.resolve_cold(
            read_only, selection, ROOT, postgres, handoff=checking, additional=additional
        )
        if checking:
            return _dispatch_handoff(args, read_only, cold, directory, additional)
        cold_check(handoff.OCCUPANCY_CHECK, cold.occupancy, read_only)
        cold_check(COLD_PORT_CHECK, cold.ports_available, read_only)
        images = cold_check(handoff.IMAGE_CHECK, handoff.pin_images, read_only, cold)
        plan = Plan(
            secrets.token_hex(16),
            read_only.id,
            selection.project,
            images[postgres],
            images[selection.app_ref],
            timestamp(),
            str(selection.install / "backup-status"),
            False,
        )
        cold_check(handoff.OCCUPANCY_CHECK, plan.check_occupancy, read_only)
        args.paths = _cold_paths(selection, args)
        supplied = Path(args.file)
        args.file = (
            cold_check(COLD_INPUT_CHECK, supplied.parent.resolve, strict=True) / supplied.name
        )
        backup = cold_check(COLD_INPUT_CHECK, open_backup, stack, args.paths, args)
        if backup.method != ".dump" and backup.key is None:
            raise handoff.ColdRefusal("Decryption file required / Şifre çözme dosyası gerekli")
        directory = cold_check(
            COLD_STATE_CHECK, stack.enter_context, handoff.cold_state(selection, create=True)
        )
        journals = cold_check(COLD_STATE_CHECK, stack.enter_context, Journals.open(selection.state))
        engine = cold_check(
            COLD_DOCKER_CHECK,
            stack.enter_context,
            docker_engine(selection.state, endpoint=endpoint),
        )
        cold_check(handoff.OCCUPANCY_CHECK, plan.check_occupancy, engine)
        return _recover_cold(
            Target(engine, handoff.ColdAttempt(journals, plan)),
            cold,
            backup,
            args,
            directory,
            images,
        )


def _dispatch(args: argparse.Namespace) -> int:
    if args.command in ("into-empty", "check-handoff"):
        return _dispatch_cold(args)
    if args.command == "cleanup":
        installation = args.install_dir.expanduser().resolve(strict=True)
        root = state_root(installation)
        with (
            directory_lock(installation),
            Journals.open(root) as journals,
            docker_engine(root) as engine,
        ):
            return _cleanup_retained(journals, engine, args.attempt)
    paths = args.paths = HostPaths.resolve(args)
    with (
        directory_lock(paths.installation),
        Journals.open(paths.state) as journals,
        ExitStack() as engine_stack,
    ):
        _status_preflight(paths.status)
        with stage("cleanup_failed"):
            if (result := reconcile(journals, None, paths.status)) is not None:
                return result
        engine = engine_stack.enter_context(docker_engine(journals.root))
        nonce = secrets.token_hex(16)
        plan = Plan(
            nonce,
            engine.id,
            "healthos-drill-" + nonce,
            engine.image(_postgres_image(), volumes=frozenset({PGDATA})),
            engine.image(args.app_image),
            timestamp(),
            str(paths.status),
            args.keep,
        )
        plan.check_occupancy(engine)
        with ExitStack() as stack:
            backup = open_backup(stack, paths, args)
            plan.check_occupancy(engine)
            try:
                return _attempt_drill(Target(engine, Attempt(journals, plan)), args, backup)
            except ERRORS:
                print(
                    "Drill outcome could not be published / Tatbikat sonucu kaydedilemedi",
                    file=sys.stderr,
                )
                return 1


def _options(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    drill = commands.add_parser("drill", allow_abbrev=False)
    cleanup = commands.add_parser("cleanup", allow_abbrev=False)
    cold = commands.add_parser("into-empty", allow_abbrev=False)
    check = commands.add_parser("check-handoff", allow_abbrev=False)
    for command in (cold, check):
        command.add_argument("--install-dir", type=Path, required=True)
        command.add_argument("--project", required=True)
        command.add_argument("--compose-file", type=Path, action="append")
        docker_selection = command.add_mutually_exclusive_group()
        docker_selection.add_argument("--docker-context")
        docker_selection.add_argument("--docker-host")
    check.add_argument("--running", action="store_true")
    check.add_argument("--backup-config", type=Path)
    check.add_argument(
        "--action", choices=("start-postgres", "restore-plugins", "backup", "start-writers")
    )
    check.add_argument("--webhook", action="store_true")
    check.add_argument("--spool-dir", type=Path)
    check_key = check.add_mutually_exclusive_group()
    check_key.add_argument("--identity-file", type=Path)
    check_key.add_argument("--passphrase-file", type=Path)
    for command in (drill, cleanup):
        command.add_argument("--install-dir", type=Path, default=ROOT)
    drill.add_argument("--backup-config", type=Path)
    drill.add_argument("--backup-dir", type=Path)
    drill.add_argument("--status-dir", type=Path)
    drill.add_argument("--app-image", default="healthos-app:latest")
    for command in (drill, cold):
        command.add_argument("--spool-dir", type=Path)
        command.add_argument("--identity-file", type=Path)
        command.add_argument("--passphrase-file", type=Path)
        command.add_argument("--expect-source-system-identifier")
        command.add_argument("--expect-source-database")
        command.add_argument("--legacy-database-bytes", type=int, default=0)
        plugins = command.add_mutually_exclusive_group()
        plugins.add_argument("--plugins-present", action="store_true")
        plugins.add_argument("--no-plugins", action="store_true")
    drill.add_argument("--compare-live", type=Path, metavar="CONNECTION_FILE")
    cold.set_defaults(compare_live=None)
    drill.add_argument("--keep", action="store_true")
    drill.add_argument("file", nargs="?")
    cold.add_argument("file")
    cleanup.add_argument("--attempt", required=True)
    args = parser.parse_args(argv)
    if args.command == "check-handoff" and (
        (args.running and args.action is not None)
        or (args.webhook and args.action != "start-writers")
        or (
            args.action in ("backup", "restore-plugins")
            and not (args.identity_file or args.passphrase_file)
        )
    ):
        parser.error("incompatible handoff options / Uyumsuz devir seçenekleri")
    if args.command in ("drill", "into-empty"):
        source = args.expect_source_system_identifier
        if source is not None and (
            not re.fullmatch(r"[1-9][0-9]{0,19}", source) or int(source) > MAX_SYSTEM_ID
        ):
            parser.error("invalid source identifier / kaynak kimliği geçersiz")
        if not 0 <= args.legacy_database_bytes <= MAX_DATABASE:
            parser.error("invalid expansion estimate / genişleme tahmini geçersiz")
    return args


def _interrupt(_signum, _frame) -> None:
    raise Interrupted()


def main(argv: list[str] | None = None) -> int:
    args = _options(argv)
    previous = {
        sig: signal.signal(sig, _interrupt)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    try:
        return _dispatch(args)
    except Interrupted:
        print(MESSAGES["interrupted"], file=sys.stderr)
        return 1
    except handoff.ColdRefusal as exc:
        print(exc, file=sys.stderr)
        return 2
    except RecoveryError as exc:
        print(MESSAGES[exc.reason], file=sys.stderr)
        return (
            2
            if args.command in ("into-empty", "check-handoff") or exc.reason == "target_changed"
            else 1
        )
    except ERRORS:
        print("Recovery could not proceed / Kurtarma sürdürülemedi", file=sys.stderr)
        return 2
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    sys.exit(main())
