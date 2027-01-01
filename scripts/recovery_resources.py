"""Private ownership and Docker transport for host recovery operations."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from typing import BinaryIO

from .recovery_drill_status import DrillAttempt, _validated_attempt
from .write_backup_status import utc_timestamp

PATH = (
    "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"
    ":/Applications/Docker.app/Contents/Resources/bin"
)
TRANSPORT_ENV = (
    "HOME",
    "DOCKER_CONFIG",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS",
    "DOCKER_TLS_VERIFY",
    "SSH_AUTH_SOCK",
)
NONCE = re.compile(r"[0-9a-f]{32}")
DOCKER_ID = re.compile(r"[0-9a-f]{64}")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
ENGINE_ID = re.compile(r"[A-Za-z0-9:_-]{1,128}")
PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
# The Docker client configuration and the Compose model live in these temporary
# directories of the state root. A killed wrapper cannot remove its own.
SCRATCH = re.compile(r"(?:docker|model)-[a-z0-9_]{8}")
SCRATCH_FILES = frozenset({"config.json", "compose.json", "empty.env"})
NONCE_LABEL = "org.healthos.recovery.nonce"
ROLE_LABEL = "org.healthos.recovery.role"
PROJECT_LABEL = "com.docker.compose.project"
PGDATA = "/var/lib/postgresql/data"
HELPER = "/var/lib/healthos/plugin-helper"
ROLES = (
    "reservation",
    "network",
    "pgdata",
    "helper",
    "disk",
    "postgres",
    "release",
    "role-check",
    "migrate",
    "role",
    "verify",
)
KINDS = ("container", "network", "volume")
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
COMMAND_SECONDS = 30
# How long to look for a container whose creation outlived its Docker client.
SETTLE_SECONDS = 120
SETTLE_PAUSE = 2
LINE_BYTES = 4096


class RecoveryError(Exception):
    """Fixed reason codes can cross the CLI and public status boundary."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ChildFailed(subprocess.CalledProcessError):
    """The step's own program failed, not a Docker command before it."""


def child_env(*names: str) -> dict[str, str]:
    return {
        "PATH": PATH,
        "LC_ALL": "C",
        **{name: os.environ[name] for name in names if name in os.environ},
    }


def _process(
    argv: list[str], env: dict[str, str], *, stderr: int = subprocess.DEVNULL, **kwargs
) -> subprocess.CompletedProcess:
    return subprocess.run(argv, env=env, stderr=stderr, check=True, **kwargs)


@contextmanager
def line_sink(consume: Callable[[bytes], None]) -> Iterator[int]:
    """A descriptor whose lines reach ``consume`` one by one and are stored nowhere."""
    source, sink = os.pipe()

    def read() -> None:
        with os.fdopen(source, "rb") as stream:
            continued = False
            while piece := stream.readline(LINE_BYTES):
                # A longer line counts once, by its start.
                if not continued:
                    consume(piece)
                continued = not piece.endswith(b"\n")

    reader = Thread(target=read, daemon=True)
    try:
        reader.start()
        yield sink
    finally:
        os.close(sink)
        # The child has exited; only a stray descendant could still hold the other end.
        reader.join(timeout=10)


@dataclass(frozen=True)
class Endpoint:
    host: str
    tls: tuple[str, ...] = ()
    cert_path: str | None = None

    @classmethod
    def resolve(
        cls, env: dict[str, str], *, ambient: bool = True, context: str | None = None
    ) -> Endpoint:
        if ambient:
            context = os.environ.get("DOCKER_CONTEXT")
        host = os.environ.get("DOCKER_HOST") if ambient else None
        if host and not context:
            return cls._ambient(host, env)
        command = ["docker", "context", "inspect"]
        if context:
            command.extend(["--", context])
        data = _process(command, env, stdout=subprocess.PIPE, timeout=COMMAND_SECONDS).stdout
        info = _one(data)
        endpoint = info["Endpoints"]["docker"]
        if info["Name"] == "default":
            return cls._ambient(endpoint["Host"], env)
        tls_material = info.get("TLSMaterial", {}).get("docker", [])
        if endpoint.get("SkipTLSVerify"):
            return cls(
                endpoint["Host"],
                ("--tls",),
                str(Path(info["Storage"]["TLSPath"]) / "docker") if tls_material else None,
            )
        if tls_material:
            if "ca.pem" not in tls_material:
                raise ValueError("unrecognized Docker context TLS material")
            return cls(
                endpoint["Host"], ("--tlsverify",), str(Path(info["Storage"]["TLSPath"]) / "docker")
            )
        return cls(endpoint["Host"])

    @classmethod
    def _ambient(cls, host: str, env: dict[str, str]) -> Endpoint:
        tls = (
            ("--tlsverify",)
            if env.get("DOCKER_TLS_VERIFY")
            else ("--tls",)
            if env.get("DOCKER_TLS")
            else ()
        )
        cert_path = (
            env.get("DOCKER_CERT_PATH") or env.get("DOCKER_CONFIG") or str(Path.home() / ".docker")
        )
        return cls(host, tls, cert_path if tls else None)


class Engine:
    """Always use the resolved endpoint, and check its engine before each operation."""

    def __init__(self, endpoint: Endpoint, config: Path) -> None:
        if not endpoint.host.startswith(("unix://", "tcp://", "ssh://")):
            raise ValueError("unsupported Docker endpoint")
        self.endpoint = endpoint
        self.env = child_env("HOME", "SSH_AUTH_SOCK")
        if endpoint.cert_path:
            self.env["DOCKER_CERT_PATH"] = endpoint.cert_path
        self.command = ["docker", "--config", str(config), "--host", endpoint.host, *endpoint.tls]
        self.id = self._identity()

    def _identity(self) -> str:
        value = (
            _process(
                [*self.command, "info", "--format", "{{.ID}}"],
                self.env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                timeout=COMMAND_SECONDS,
            )
            .stdout.decode("ascii")
            .strip()
        )
        if not ENGINE_ID.fullmatch(value):
            raise RecoveryError("target_changed")
        return value

    def argv(self, *args: str) -> list[str]:
        if self._identity() != self.id:
            raise RecoveryError("target_changed")
        return [*self.command, *args]

    def run(
        self,
        *args: str,
        stdin: BinaryIO | int = subprocess.DEVNULL,
        timeout: int = COMMAND_SECONDS,
        data: bytes | None = None,
        errors: Callable[[bytes], None] | None = None,
    ) -> bytes:
        """Return standard output. Standard error is dropped unless ``errors`` reads its lines."""
        source = {"stdin": stdin} if data is None else {"input": data}
        source |= {"stdout": subprocess.PIPE, "timeout": timeout}
        if errors is None:
            return _process(self.argv(*args), self.env, **source).stdout
        argv = self.argv(*args)
        with line_sink(errors) as sink:
            try:
                return _process(argv, self.env, **source, stderr=sink).stdout
            except subprocess.CalledProcessError as exc:
                raise ChildFailed(exc.returncode, exc.cmd, exc.output) from None

    def inspect(self, kind: str, identifier: str) -> dict:
        return _one(self.run(kind, "inspect", "--", identifier))

    def image(self, reference: str, *, volumes: frozenset[str] | None = frozenset()) -> str:
        info = self.inspect("image", reference)
        identifier = info["Id"]
        if volumes is not None and set(info["Config"].get("Volumes") or {}) != volumes:
            raise RecoveryError("target_changed")
        if not IMAGE_ID.fullmatch(identifier):
            raise RecoveryError("target_changed")
        return identifier

    def names(self, kind: str, *filters: str) -> set[str]:
        field = "Names" if kind == "container" else "Name"
        args = ["--all"] if kind == "container" else []
        # The full set includes stopped containers and resources with no project label.
        for value in filters:
            args.extend(["--filter", value])
        result = self.run(kind, "ls", *args, "--format", "{{." + field + "}}").decode().splitlines()
        names = {name for row in result for name in row.split(",")}
        if "" in names or any(any(char.isspace() for char in name) for name in names):
            raise RecoveryError("target_changed")
        return names


def _one(raw: bytes) -> dict:
    data = json.loads(raw)
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise ValueError("expected one Docker object")
    return data[0]


@contextmanager
def docker_engine(root: Path, *, endpoint: Endpoint | None = None) -> Iterator[Engine]:
    env = child_env(*TRANSPORT_ENV, "DOCKER_CONTEXT", "DOCKER_HOST")
    client_config = env.get("DOCKER_CONFIG") if endpoint is None else None
    if endpoint is None:
        endpoint = Endpoint.resolve(env)
    with tempfile.TemporaryDirectory(prefix="docker-", dir=root) as directory:
        config = Path(directory)
        # Keep Compose discovery but discard client proxy and credential injection.
        plugins = plugin_directories(Path(client_config or Path.home() / ".docker"))
        (config / "config.json").write_text(json.dumps({"cliPluginsExtraDirs": plugins}))
        yield Engine(endpoint, config)


def plugin_directories(client: Path) -> list[str]:
    """The client's own plugin folder plus the absolute plugin folders its config adds.

    Homebrew installs Compose outside ``~/.docker/cli-plugins`` and asks for
    ``cliPluginsExtraDirs``; admission resolves the model with that config, so the staged
    run must find the same Compose. Only this one key is carried over.
    """
    directories = [str(client / "cli-plugins")]
    try:
        with open(client / "config.json", "rb") as stream:
            data = json.loads(stream.read(1 << 20))
    except (OSError, ValueError):
        return directories
    extra = data.get("cliPluginsExtraDirs") if isinstance(data, dict) else None
    if isinstance(extra, list):
        directories.extend(item for item in extra if isinstance(item, str) and os.path.isabs(item))
    return directories


@contextmanager
def directory_lock(directory: Path) -> Iterator[None]:
    fd = os.open(directory, DIRECTORY_FLAGS)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def state_root(installation: Path) -> Path:
    # macOS exposes its system directory through the root-owned /etc alias.
    # Resolve that platform alias only. The recovery tree itself is no-follow.
    base = (
        Path("/etc").resolve(strict=True) / "healthos"
        if os.geteuid() == 0
        else Path.home() / ".local/state/healthos"
    )
    return base / "recovery" / sha256(os.fsencode(installation)).hexdigest()


def _open_state_directory(path: Path, *, create: bool = True) -> int:
    """Use anchored no-follow traversal; only trusted owners can replace entries."""
    fd = os.open(path.anchor, DIRECTORY_FLAGS)
    try:
        for index, name in enumerate(path.parts[1:], 2):
            created = False
            try:
                entry = os.open(name, DIRECTORY_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(name, 0o700, dir_fd=fd)
                entry = os.open(name, DIRECTORY_FLAGS, dir_fd=fd)
                created = True
            try:
                info = os.fstat(entry)
                if info.st_uid not in (0, os.geteuid()) or (
                    info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX)
                ):
                    raise ValueError("unsafe recovery state parent")
                if index >= len(path.parts) - 2 and (
                    info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700
                ):
                    raise ValueError("unsafe recovery state directory")
                if created:
                    os.fsync(fd)
            except BaseException:
                os.close(entry)
                raise
            os.close(fd)
            fd = entry
    except BaseException:
        os.close(fd)
        raise
    return fd


@dataclass(frozen=True)
class Plan:
    nonce: str
    engine: str
    project: str
    postgres_image: str
    app_image: str
    started_at: str
    status_dir: str
    keep: bool

    @classmethod
    def from_document(cls, data: dict) -> Plan:
        plan = cls(**data)
        if (
            not NONCE.fullmatch(plan.nonce)
            or not PROJECT.fullmatch(plan.project)
            or not ENGINE_ID.fullmatch(plan.engine)
            or any(not IMAGE_ID.fullmatch(value) for value in (plan.postgres_image, plan.app_image))
            or plan.started_at != utc_timestamp(plan.started_at)
            or not Path(plan.status_dir).is_absolute()
            or type(plan.keep) is not bool
        ):
            raise ValueError("invalid recovery plan")
        return plan

    def name(self, role: str) -> str:
        suffix = "recovery-reservation" if role == "reservation" else role
        return f"{self.project}-{suffix}"

    def labels(self, role: str) -> dict[str, str]:
        return {PROJECT_LABEL: self.project, NONCE_LABEL: self.nonce, ROLE_LABEL: role}

    def kind(self, role: str) -> str:
        return "network" if role == "network" else "container"

    def image(self, role: str) -> str:
        return self.postgres_image if role == "postgres" else self.app_image

    def check_occupancy(self, engine: Engine, *, reserved: bool = False) -> None:
        if engine.id != self.engine:
            raise RecoveryError("target_changed")
        own = {self.name("reservation")} if reserved else set()
        for kind in KINDS:
            names = engine.names(kind)
            planned = {self.name(role) for role in ROLES} | {self.project}
            labelled = engine.names(kind, f"label={PROJECT_LABEL}={self.project}")
            if (names & planned | labelled) - (own if kind == "container" else set()):
                raise RecoveryError("target_changed")


def _remove_stale_scratch(attempts: int) -> None:
    """Remove temporary directories a killed wrapper left in the state root.

    Only a holder of the attempts lock calls this. A wrapper keeps that lock for
    as long as it exists, and so do its creating Docker and Compose children,
    which read the model. Other Docker clients read their configuration when
    they start. A directory found here is no longer needed. Unrecognized
    content stays.
    """
    root = os.open("..", DIRECTORY_FLAGS, dir_fd=attempts)
    try:
        for name in os.listdir(root):
            if not SCRATCH.fullmatch(name):
                continue
            try:
                entry = os.open(name, DIRECTORY_FLAGS, dir_fd=root)
            except OSError:
                continue
            try:
                info = os.fstat(entry)
                files = os.listdir(entry)
                if info.st_uid != os.geteuid() or not set(files) <= SCRATCH_FILES:
                    continue
                for file in files:
                    if not stat.S_ISREG(os.stat(file, dir_fd=entry, follow_symlinks=False).st_mode):
                        break
                else:
                    for file in files:
                        os.unlink(file, dir_fd=entry)
                    os.rmdir(name, dir_fd=root)
            finally:
                os.close(entry)
    finally:
        os.close(root)


class Journals:
    """Atomic replacements inside a pinned, exclusively owned attempts directory."""

    def __init__(self, fd: int, root: Path) -> None:
        self.fd = fd
        self.root = root

    @classmethod
    @contextmanager
    def open(cls, root: Path) -> Iterator[Journals]:
        fd = _open_state_directory(root / "attempts")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _remove_stale_scratch(fd)
            yield cls(fd, root)
        finally:
            os.close(fd)

    def ids(self) -> list[str]:
        names = os.listdir(self.fd)
        if any(
            not (
                name.startswith(".journal-")
                or (name.endswith(".json") and NONCE.fullmatch(name[:-5]))
            )
            for name in names
        ):
            raise ValueError("unrecognized recovery state")
        return sorted(name[:-5] for name in names if name.endswith(".json"))

    def read(self, nonce: str) -> Attempt:
        fd = os.open(nonce + ".json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise ValueError("unsafe recovery journal")
            raw = stream.read(65_537)
        if len(raw) > 65_536:
            raise ValueError("oversize recovery journal")
        doc = json.loads(raw, object_pairs_hook=_unique)
        attempt = Attempt.from_document(self, doc)
        if attempt.plan.nonce != nonce:
            raise ValueError("journal name mismatch")
        return attempt

    def write(self, nonce: str, data: dict) -> None:
        temporary = ".journal-" + os.urandom(16).hex()
        fd = os.open(
            temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=self.fd
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, nonce + ".json", src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=self.fd)

    def remove(self, nonce: str) -> None:
        os.unlink(nonce + ".json", dir_fd=self.fd)
        os.fsync(self.fd)


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate recovery journal field")
    return result


@dataclass
class Receipt:
    id: str
    volume: str | None = None


class Attempt:
    def __init__(self, journals: Journals, plan: Plan) -> None:
        self.journals = journals
        self.plan = plan
        self.receipts: dict[str, Receipt | None] = {}
        self.removing: str | None = None
        self.backup_at: str | None = None
        self.target_identity: tuple[str, str, str] | None = None
        self.source_identity: tuple[str, str] | None = None
        self.outcome: DrillAttempt | None = None
        self.retained = False
        self.cleanup_requested_at: str | None = None
        # Roles whose create outlived its client and has not been seen since (this process only).
        self.unsettled: set[str] = set()

    @classmethod
    def from_document(cls, journals: Journals, data: dict) -> Attempt:
        if (
            set(data) - {"cleanup_requested_at"}
            != {
                "version",
                "operation",
                "plan",
                "names",
                "backup_at",
                "target_identity",
                "source_identity",
                "receipts",
                "removing",
                "outcome",
                "retained",
            }
            or type(data["version"]) is not int
            or data["version"] != 1
            or data["operation"] != "drill"
        ):
            raise ValueError("unknown recovery journal")
        attempt = cls(journals, Plan.from_document(data["plan"]))
        if data["names"] != {role: attempt.plan.name(role) for role in ROLES}:
            raise ValueError("invalid recovery resource names")
        if data["backup_at"] is not None:
            attempt.backup_at = utc_timestamp(data["backup_at"])
        source, target = data["source_identity"], data["target_identity"]
        if source is not None:
            if len(source) != 2 or not source[0].isdigit() or source[1] != "health":
                raise ValueError("invalid private source identity")
            attempt.source_identity = tuple(source)
        if target is not None:
            if (
                len(target) != 3
                or not target[0].isdigit()
                or target[1] != "health"
                or not target[2].isdigit()
            ):
                raise ValueError("invalid private target identity")
            attempt.target_identity = tuple(target)
        for role, value in data["receipts"].items():
            if role not in ROLES:
                raise ValueError("invalid recovery role")
            receipt = Receipt(**value) if value is not None else None
            if receipt is not None:
                _validate_receipt(role, receipt)
            attempt.receipts[role] = receipt
        attempt.removing = data["removing"]
        attempt.retained = data["retained"]
        if data["outcome"] is not None:
            attempt.outcome = _validated_attempt(data["outcome"])
        requested = data.get("cleanup_requested_at")
        if requested is not None:
            attempt.cleanup_requested_at = utc_timestamp(requested)
        elif attempt.retained and attempt.removing is not None:
            # Earlier journals recorded removals but did not record the cleanup request.
            attempt.cleanup_requested_at = attempt.plan.started_at
        attempt._check_terminal()
        return attempt

    def _check_terminal(self) -> None:
        if self.removing is not None and not self.receipts.get(self.removing):
            raise ValueError("unregistered removal")
        if type(self.retained) is not bool or (
            self.retained and (not self.plan.keep or self.outcome is None)
        ):
            raise ValueError("invalid retention")
        if self.outcome is not None and not self.retained and self.receipts:
            raise ValueError("terminal journal still owns resources")
        if self.cleanup_requested_at is not None and not (
            self.retained
            or (self.plan.keep and self.outcome and self.outcome["reason"] == "interrupted")
        ):
            raise ValueError("cleanup request requires a retained attempt")

    def save(self) -> None:
        self.journals.write(self.plan.nonce, self.document())

    def document(self) -> dict:
        return {
            "version": 1,
            "operation": "drill",
            "plan": asdict(self.plan),
            "names": {role: self.plan.name(role) for role in ROLES},
            "backup_at": self.backup_at,
            "source_identity": self.source_identity,
            "target_identity": self.target_identity,
            "receipts": {
                role: asdict(value) if value is not None else None
                for role, value in self.receipts.items()
            },
            "removing": self.removing,
            "outcome": self.outcome,
            "retained": self.retained,
            "cleanup_requested_at": self.cleanup_requested_at,
        }

    def begin(self, role: str) -> None:
        if role in self.receipts:
            raise RecoveryError("target_changed")
        self.receipts[role] = None
        self.save()

    def check(
        self, engine: Engine, role: str, identifier: str, *, removal: bool = False
    ) -> Receipt:
        if engine.id != self.plan.engine or not DOCKER_ID.fullmatch(identifier):
            raise RecoveryError("target_changed")
        obj = engine.inspect(self.plan.kind(role), identifier)
        if removal and role == "postgres" and obj["State"]["Status"] == "created":
            self._name_unstarted_network(obj)
        receipt = self._match(role, obj, identifier)
        if role in self.receipts and self.receipts[role] not in (None, receipt):
            raise RecoveryError("target_changed")
        return receipt

    def _name_unstarted_network(self, obj: dict) -> None:
        # Docker leaves NetworkID empty until the first start. A create that outlived its Compose
        # client stays there; fill in the ID so that every ownership check still applies.
        endpoint = (obj["NetworkSettings"]["Networks"] or {}).get(self.plan.name("network"))
        if endpoint is not None and endpoint["NetworkID"] == "":
            endpoint["NetworkID"] = self.get("network").id

    def _match(self, role: str, obj: dict, identifier: str) -> Receipt:
        network = role == "network"
        labels = (obj if network else obj["Config"])["Labels"]
        if (
            obj["Id"] != identifier
            or obj["Name"] != ("" if network else "/") + self.plan.name(role)
            or any(labels.get(key) != value for key, value in self.plan.labels(role).items())
        ):
            raise RecoveryError("target_changed")
        if network:
            if obj["Driver"] != "bridge" or obj["Internal"] is not True:
                raise RecoveryError("target_changed")
            return Receipt(identifier)
        if obj["Image"] != self.plan.image(role):
            raise RecoveryError("target_changed")
        self._check_container(role, obj)
        return Receipt(identifier, self._mounts(role, obj))

    def _check_container(self, role: str, obj: dict) -> None:
        host = obj["HostConfig"]
        endpoints = obj["NetworkSettings"]["Networks"] or {}
        if host["RestartPolicy"]["Name"] not in ("", "no") or host["LogConfig"]["Type"] != "none":
            raise RecoveryError("target_changed")
        if host.get("PortBindings") or host.get("PublishAllPorts") or host.get("Privileged"):
            raise RecoveryError("target_changed")
        if role == "postgres":
            network = self.plan.name("network")
            if (
                set(endpoints) != {network}
                or endpoints[network]["NetworkID"] != self.get("network").id
            ):
                raise RecoveryError("target_changed")
            aliases = set(endpoints[network].get("Aliases") or ())
            if "postgres" not in aliases or aliases - {"postgres", self.plan.name(role)}:
                raise RecoveryError("target_changed")
        elif role in ("reservation", "pgdata", "helper", "disk"):
            if host["NetworkMode"] != "none" or set(endpoints) - {"none"}:
                raise RecoveryError("target_changed")
            if role != "disk" and obj["State"]["Status"] != "created":
                raise RecoveryError("target_changed")
        elif endpoints or host["NetworkMode"] != "container:" + self.get("postgres").id:
            raise RecoveryError("target_changed")

    def _mounts(self, role: str, obj: dict) -> str | None:
        mounts = [mount for mount in obj["Mounts"] if mount["Type"] != "tmpfs"]
        dependencies = {
            "disk": ("pgdata", False),
            "postgres": ("pgdata", True),
            "role": ("helper", True),
        }
        volume_roles = {"pgdata": PGDATA, "helper": HELPER}
        if role not in dependencies and role not in volume_roles:
            if mounts:
                raise RecoveryError("target_changed")
            return None
        target, writable = dependencies.get(role, (role, True))
        if len(mounts) != 1:
            raise RecoveryError("target_changed")
        mount = mounts[0]
        if (
            mount["Type"] != "volume"
            or mount["Driver"] != "local"
            or mount["Destination"] != volume_roles[target]
            or mount["RW"] is not writable
            or not DOCKER_ID.fullmatch(mount["Name"])
        ):
            raise RecoveryError("target_changed")
        if role == target:
            return mount["Name"]
        if self.get(target).volume != mount["Name"]:
            raise RecoveryError("target_changed")
        return None

    def get(self, role: str) -> Receipt:
        receipt = self.receipts.get(role)
        if receipt is None:
            raise RecoveryError("target_changed")
        return receipt

    def accept(self, engine: Engine, role: str, identifier: str) -> Receipt:
        receipt = self.check(engine, role, identifier)
        self.receipts[role] = receipt
        self.save()
        return receipt

    def _find(self, engine: Engine, role: str) -> Receipt | None:
        kind, name = self.plan.kind(role), self.plan.name(role)
        labelled = engine.names(
            kind, f"label={NONCE_LABEL}={self.plan.nonce}", f"label={ROLE_LABEL}={role}"
        )
        if labelled and labelled != {name}:
            raise RecoveryError("cleanup_failed")
        if not labelled:
            if self.receipts[role] is not None and (
                self.removing != role or name in engine.names(kind)
            ):
                raise RecoveryError("cleanup_failed")
            return None
        info = engine.inspect(kind, name)
        return self.check(engine, role, info["Id"], removal=True)

    def settle(self, engine: Engine, role: str) -> bool:
        """Remove what a create produced after its client was stopped; False if nothing came.

        Docker finishes a create it has started. Look by name and labels until it appears, then
        remove it with the ordinary ownership checks. Until then cleanup() keeps the journal.
        """
        self.unsettled.add(role)
        deadline = monotonic() + SETTLE_SECONDS
        while True:
            try:
                receipt = self._find(engine, role)
                if receipt is not None:
                    self.receipts[role] = receipt
                    self.save()
                    self._remove(engine, role)
                    self.unsettled.discard(role)
                    return True
            except RecoveryError as exc:
                if exc.reason == "interrupted":
                    raise
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
                # A container still being made can fail its checks; look again.
                pass
            if monotonic() >= deadline:
                return False
            sleep(SETTLE_PAUSE)

    def cleanup(self, engine: Engine, *, transfer: bool = False) -> None:
        if engine.id != self.plan.engine:
            raise RecoveryError("cleanup_failed")
        for kind in ("container", "network"):
            expected = {
                self.plan.name(role) for role in self.receipts if self.plan.kind(role) == kind
            }
            if engine.names(kind, f"label={NONCE_LABEL}={self.plan.nonce}") - expected:
                raise RecoveryError("cleanup_failed")
        # Validate all receipts before deleting anything. Dependencies remain
        # recorded until their consumers are gone, even after an interrupted rm.
        order = [role for role in reversed(ROLES) if role in self.receipts]
        for role in reversed(order):
            receipt = self._find(engine, role)
            if receipt is not None and self.receipts[role] is None:
                self.receipts[role] = receipt
                self.save()
        if any(role in self.receipts and self.receipts[role] is None for role in self.unsettled):
            # It may still appear: keep the journal, so that the next run looks once more.
            raise RecoveryError("cleanup_failed")
        for role in order:
            if not transfer or role != "reservation":
                self._remove(engine, role, transfer=transfer)

    def _remove(self, engine: Engine, role: str, *, transfer: bool = False) -> None:
        receipt = self._find(engine, role)
        if receipt is not None:
            self.removing = role
            self.save()
            kind = self.plan.kind(role)
            flags = (
                ("--force", "--volumes")
                if not transfer and role in ("pgdata", "helper")
                else ("--force",)
                if kind == "container"
                else ()
            )
            engine.run(kind, "rm", *flags, "--", receipt.id)
            if self._find(engine, role) is not None:
                raise RecoveryError("cleanup_failed")
        recorded = self.receipts[role]
        if recorded and recorded.volume:
            if (recorded.volume in engine.names("volume")) != transfer:
                raise RecoveryError("cleanup_failed")
        del self.receipts[role]
        self.removing = None
        self.save()


def _validate_receipt(role: str, receipt: Receipt) -> None:
    if not DOCKER_ID.fullmatch(receipt.id):
        raise ValueError("invalid Docker receipt ID")
    if role in ("pgdata", "helper"):
        if not isinstance(receipt.volume, str) or not DOCKER_ID.fullmatch(receipt.volume):
            raise ValueError("invalid anonymous volume receipt")
    elif receipt.volume is not None:
        raise ValueError("unexpected volume receipt")
