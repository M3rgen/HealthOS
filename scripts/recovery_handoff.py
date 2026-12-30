"""Admit a bundled cold deployment and transfer its two owned volumes."""

from __future__ import annotations

import json
import os
import re
import socket
import stat
import subprocess
import sys
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from app.core.secret_strength import strong_secret

from .recovery_resources import (
    KINDS,
    NONCE_LABEL,
    PGDATA,
    PROJECT,
    PROJECT_LABEL,
    ROLE_LABEL,
    ROLES,
    Attempt,
    Endpoint,
    Engine,
    RecoveryError,
    _open_state_directory,
    child_env,
    state_root,
)

BASE = "docker-compose.yml"
OVERRIDE = "recovery.volumes.yml"
HANDOFF = "handoff.json"
READY = "ready.json"
PLUGINS = "recovery.plugins.yml"
PLUGIN_STORAGE = "plugin-storage.json"
PORT_IN_USE = (
    "An application port is already in use / Bir uygulama bağlantı noktası zaten kullanımda"
)
INSTALLER_CHECK = "Installer .env check failed / Kurulumun .env denetimi başarısız"
MODEL_CHECK = "Handoff Compose model check failed / Devrin Compose modeli doğrulanamadı"
STORAGE_CHECK = "Handoff storage check failed / Devir depolaması doğrulanamadı"
IMAGE_CHECK = "Recovery image check failed / Kurtarma imajları doğrulanamadı"
BACKUP_CONFIG_CHECK = "Backup configuration check failed / Yedek yapılandırması doğrulanamadı"
RUNNING_POSTGRES_CHECK = "Running PostgreSQL check failed / Çalışan PostgreSQL doğrulanamadı"
OCCUPANCY_CHECK = (
    "Docker project occupancy check failed / Docker projesindeki kaynaklar denetlenemedi"
)
RECEIPT_CHECK = "Handoff receipt could not be read / Devir makbuzu okunamadı"
RESERVATION_CHECK = (
    "Recovery reservation could not be inspected / Kurtarma rezervasyonu denetlenemedi"
)
VOLUMES = {"postgres_data": "pgdata", "plugin_credential": "helper"}
# Release inputs are pinned independently of the files Compose is about to read.
RELEASE_FILES = {
    BASE: "e8cb0028728ead838e6b5c5fa9264583ed63548c5bb0034c0a846088c532c5f9",
    "docker-compose.apple.yml": "f1e58d1b0a6efeab4268270d13fd348d708df8cc9b833806eb9cd9aacdd730c3",
    "docker-compose.garmin.yml": "46a505c93f2e0ef85f189c40b1d9489be91fe1625d9d7c344ffe08659799cabb",
    "docker-compose.map.yml": "f8133d696556d99a5be783c989d8221acb211ba3e2ddfd8b4d7221a538626006",
    "docker-compose.read-source.yml": (
        "7e3559e518730344847f54c4839a117812dce6e4d2714823bc99a225142a32d4"
    ),
}
SELECTORS = {"COMPOSE_FILE", "COMPOSE_PROJECT_NAME", "COMPOSE_PATH_SEPARATOR"}
CONVENTIONAL = (
    "compose.override.yaml",
    "compose.override.yml",
    "docker-compose.override.yaml",
    "docker-compose.override.yml",
)
APP_SERVICES = {"app", "migrate", "provision-app-role", "plugin-migrations"}
SETTING = re.compile(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)")
PASSWORD = re.compile(r"[A-Za-z0-9_.~-]{32,512}")
ROLE = re.compile(r"[a-z_][a-z0-9_]{0,62}")
MAX_CONFIG = 256 * 1024


class ColdRefusal(ValueError):
    """Fixed operator messages. Never include a resolved model or dotenv value."""


ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    OverflowError,
    RecursionError,
    subprocess.SubprocessError,
)


def cold_check(message: str, check: Callable, /, *args, **kwargs):
    """Name an existing generic refusal without exposing its exception contents."""
    try:
        return check(*args, **kwargs)
    except ColdRefusal:
        raise
    except ERRORS as exc:
        raise ColdRefusal(message) from exc


def admitted(condition: bool, message: str) -> None:
    if not condition:
        raise ColdRefusal(message)


def _digest(document: dict) -> str:
    return sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def release_file(path: Path) -> bool:
    return sha256(_regular_bytes(path)).hexdigest() == RELEASE_FILES[path.name]


def _regular_bytes(path: Path, *, private: bool = False) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        admitted(
            stat.S_ISREG(info.st_mode)
            and info.st_uid in (0, os.geteuid())
            and not info.st_mode & (0o077 if private else 0o022)
            and (not private or info.st_nlink == 1),
            "Use trusted regular configuration files / "
            "Güvenilir, normal yapılandırma dosyaları kullanın",
        )
        data = stream.read(MAX_CONFIG + 1)
    if len(data) > MAX_CONFIG:
        raise ValueError("configuration too large")
    return data


def _selectors(raw: bytes, *, backup: bool = False) -> dict[str, str]:
    result = {}
    seen = set()
    for line in raw.decode().splitlines():
        if not (line := line.strip()) or line.startswith("#"):
            continue
        match = SETTING.fullmatch(line)
        if match is None or match[1] in seen:
            raise ValueError("ambiguous installer settings")
        key, value = match.groups()
        seen.add(key)
        if key in SELECTORS:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
            if value[:1] == value[-1:] and value[:1] in ("'", '"'):
                value = value[1:-1]
            if any(char in value for char in "$\\\r\n'\""):
                raise ValueError("nonliteral Compose selector")
            result[key] = value
        elif key.startswith(("COMPOSE_", "DOCKER_", "BUILDX_")) or (
            backup and not key.startswith("BACKUP_")
        ):
            raise ValueError("unexpected deployment setting")
        elif value and (
            key == "DATABASE_URL"
            or key.startswith("PG")
            or key in {"POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD_FILE"}
        ):
            raise ValueError("redirected database setting")
        elif value[:1] in ("'", '"'):
            # No multiline value can disguise a later Compose selector.
            if re.fullmatch(r"""(['"])(?:\\.|(?!\1)[^\\\n])*\1\s*(?:#.*)?""", value) is None:
                raise ValueError("nonliteral installer setting")
    return result


@dataclass(frozen=True)
class Selection:
    install: Path
    project: str
    files: tuple[Path, ...]

    @property
    def env_file(self) -> Path:
        return self.install / ".env"

    @property
    def state(self) -> Path:
        return state_root(self.install) / ("cold-" + self.project)

    @property
    def app_ref(self) -> str:
        return self.project + "-app:latest"

    def compose(
        self, *, extra: tuple[Path, ...] = (), backup_config: Path | None = None
    ) -> list[str]:
        argv = [
            "compose",
            "--project-directory",
            str(self.install),
            "--project-name",
            self.project,
            "--env-file",
            str(self.env_file),
        ]
        if backup_config is not None:
            argv.extend(("--env-file", str(backup_config)))
        for path in (*self.files, *extra):
            argv.extend(("--file", str(path)))
        return argv

    def resolve(
        self, engine: Engine, *, extra: Path | None = None, backup_config: Path | None = None
    ) -> dict:
        argv = self.compose(extra=(extra,) if extra else (), backup_config=backup_config)
        return json.loads(engine.run(*argv, "--profile", "*", "config", "--format", "json"))

    def check_selectors(self, selectors: dict[str, str], *, extra: tuple[Path, ...] = ()) -> None:
        files = (*self.files, *extra)
        if selectors.get("COMPOSE_PATH_SEPARATOR", ":") != ":":
            raise ColdRefusal(
                "Compose path separator check failed / Compose yol ayırıcısı denetimi başarısız"
            )
        if selectors.get("COMPOSE_PROJECT_NAME", self.project) != self.project:
            raise ColdRefusal(
                "Compose project in .env or backup configuration differs / "
                ".env ya da yedek yapılandırmasındaki Compose projesi uyuşmuyor"
            )
        declared = selectors.get("COMPOSE_FILE")
        if declared is None and not extra:
            return
        admitted(
            declared is not None
            and tuple(self.install / name for name in declared.split(":")) == files
            and (not extra or selectors.get("COMPOSE_PROJECT_NAME") == self.project),
            "Compose file list differs; supply the complete ordered list / "
            "Compose dosyalarının tam sırasını belirtin",
        )

    def check_files(self, release: Path) -> bytes:
        base_check = (
            "Bundled Compose input check failed / Paketle gelen Compose girdisi doğrulanamadı"
        )
        admitted(
            self.files == (self.install / BASE,)
            and cold_check(base_check, release_file, self.files[0])
            and cold_check(base_check, release_file, release / BASE),
            "Cold recovery requires the bundled Compose base / "
            "Soğuk kurtarma paketle gelen Compose dosyasını gerektirir",
        )
        admitted(
            not any(os.path.lexists(self.install / name) for name in CONVENTIONAL),
            "Review and remove the conventional override from cold selection / "
            "Geleneksel Compose ek dosyasını inceleyip soğuk seçimden çıkarın",
        )
        return cold_check(INSTALLER_CHECK, _regular_bytes, self.env_file, private=True)


def select_install(install: Path, project: str, files: list[Path] | None) -> Selection:
    if not PROJECT.fullmatch(project):
        raise ValueError("invalid Compose project")
    install = install.expanduser().resolve(strict=True)
    if any(char in str(state_root(install)) + str(install) for char in ":$\\\r\n'\""):
        raise ValueError("path cannot be represented in COMPOSE_FILE")
    # Keep final components intact so file checks refuse a symlink.
    return Selection(install, project, tuple(install / file for file in files or [Path(BASE)]))


def cold_engine(context: str | None, *, host: str | None = None) -> tuple[Endpoint, Engine]:
    env = child_env("HOME")
    if host is None:
        endpoint = Endpoint.resolve(env, ambient=False, context=context)
    else:
        if not host.startswith("unix://") or not Path(host.removeprefix("unix://")).is_absolute():
            raise ValueError("use a named Docker context for non-Unix endpoints")
        endpoint = Endpoint(host)
    config = Path.home() / ".docker"
    return endpoint, Engine(endpoint, config)


def check_shell(
    engine: Engine, selection: Selection, files: tuple[Path, ...], context: str | None
) -> None:
    expected = {
        "COMPOSE_FILE": ":".join(map(str, files)),
        "COMPOSE_PROJECT_NAME": selection.project,
        "COMPOSE_PATH_SEPARATOR": ":",
        "COMPOSE_ENV_FILES": str(selection.env_file),
        "DOCKER_HOST": engine.endpoint.host,
        "DOCKER_CONTEXT": context,
        "DOCKER_CONFIG": str(Path.home() / ".docker"),
    }
    admitted(
        all(
            expected.get(key) == value
            for key, value in os.environ.items()
            if key.startswith(("COMPOSE_", "DOCKER_", "BUILDX_"))
        ),
        "Shell selectors differ from the handoff / Kabuk ayarları devir makbuzuyla uyuşmuyor",
    )


@dataclass(frozen=True)
class ColdModel:
    selection: Selection
    model: dict

    @property
    def credentials(self) -> tuple[str, str, str]:
        services = self.model["services"]
        pg = services["postgres"]["environment"]
        role = services["provision-app-role"]["environment"]
        return pg["POSTGRES_PASSWORD"], role["POSTGRES_APP_PASSWORD"], role["POSTGRES_APP_USER"]

    def validate(self, postgres_ref: str) -> None:
        selection = self.selection
        services = self.model["services"]
        if self.model["name"] != selection.project or set(services) != APP_SERVICES | {
            "postgres",
            "backup",
            "caddy",
        }:
            raise ValueError("incomplete production Compose model")
        self._validate_storage()
        owner, runtime, role = self.credentials
        if (
            not ROLE.fullmatch(role)
            or role.startswith("pg_")
            or role in {"health", "postgres", "public", "healthos_plugin_ddl"}
            or not all(
                PASSWORD.fullmatch(value) and strong_secret(value) for value in (owner, runtime)
            )
            or owner == runtime
        ):
            raise ValueError("unsafe destination credentials")
        pg = services["postgres"]
        if pg["image"] != postgres_ref or services["backup"]["image"] != postgres_ref:
            raise ValueError("unexpected PostgreSQL image")
        if any(services[name]["image"] != selection.app_ref for name in APP_SERVICES):
            raise ValueError("unexpected release image reference")
        if Path(services["app"]["build"]["context"]) != selection.install:
            raise ValueError("unexpected release build context")
        self._validate_destinations(owner, runtime, role)
        self._validate_binds()

    def _validate_storage(self) -> None:
        for section in ("volumes", "networks"):
            for key, resource in self.model[section].items():
                if (
                    resource["name"] != f"{self.selection.project}_{key}"
                    or resource.get("external")
                    or resource.get("driver_opts")
                    or resource.get("driver", "local" if section == "volumes" else "bridge")
                    != ("local" if section == "volumes" else "bridge")
                ):
                    raise ValueError("non-project storage or network")
        if self.model["networks"]["database"].get("internal") is not True:
            raise ValueError("database network is not internal")

    def _validate_destinations(self, owner: str, password: str, role: str) -> None:
        services = self.model["services"]
        pg = services["postgres"]
        if pg.get("ports") or set(pg["networks"]) != {"database"}:
            raise ValueError("PostgreSQL must stay private")
        if pg["environment"] != {
            "POSTGRES_DB": "health",
            "POSTGRES_USER": "health",
            "POSTGRES_PASSWORD": owner,
        } or services["backup"]["environment"] != {
            "PGHOST": "postgres",
            "PGUSER": "health",
            "PGDATABASE": "health",
            "PGPASSWORD": owner,
        }:
            raise ValueError("unexpected PostgreSQL or backup destination")
        for name in ("app", "migrate", "provision-app-role"):
            url = services[name]["environment"]["DATABASE_URL"]
            login = f"{role}:{password}" if name == "app" else f"health:{owner}"
            if url != f"postgresql+asyncpg://{login}@postgres:5432/health":
                raise ValueError("unexpected application or owner destination")
        for name, service in services.items():
            if service.get("env_file") or service.get("configs") or service.get("secrets"):
                raise ValueError("unexpected side input in Compose model")
            if name in APP_SERVICES | {"postgres"} and service.get("entrypoint"):
                raise ValueError("unexpected entrypoint in Compose model")
        if pg.get("command") or pg.get("dns") or pg.get("extra_hosts"):
            raise ValueError("unexpected PostgreSQL command or name resolution")

    def _validate_binds(self) -> None:
        install = self.selection.install
        for service in self.model["services"].values():
            for bind in service.get("volumes", []):
                if bind["type"] != "bind":
                    continue
                target, source = bind["target"], Path(bind["source"])
                expected = {
                    "/run/healthos-backup": install / "backup-status",
                    "/etc/caddy/Caddyfile": install / "Caddyfile",
                }
                if (
                    source != expected.get(target)
                    or source.resolve() != source
                    or not bind["read_only"]
                ):
                    raise ValueError("unexpected host bind")

    def occupancy(
        self, engine: Engine, *, reserved: str | None = None, running: str | None = None
    ) -> None:
        project = self.selection.project
        for kind in KINDS:
            names = engine.names(kind)
            labelled = engine.names(kind, f"label={PROJECT_LABEL}={project}")
            if kind == "container":
                staged = {f"{project}-{role}" for role in (*ROLES, "recovery-reservation")}
                services = "|".join(re.escape(name) for name in self.model["services"])
                compose = re.compile(rf"{project}[-_](?:{services})[-_](?:[0-9]+|run[-_].+)")
                concrete = names & (staged | {project})
                concrete |= {name for name in names if compose.fullmatch(name)}
                allowed = {name for name in (reserved, running) if name is not None}
            else:
                section = "networks" if kind == "network" else "volumes"
                concrete = names & {item["name"] for item in self.model[section].values()}
                allowed = {f"{project}_database"} if running and kind == "network" else set()
            if (concrete | labelled) - allowed:
                raise RecoveryError("target_changed")
        for name in engine.names("container", "label=com.docker.compose.project.working_dir"):
            if (found := _listed(engine, "container", name)) is None:
                continue
            labels = found["Config"]["Labels"]
            directory = labels["com.docker.compose.project.working_dir"]
            if (
                labels.get(PROJECT_LABEL) != project
                and Path(directory).resolve() == self.selection.install
            ):
                raise RecoveryError("target_changed")

    def ports_available(self, engine: Engine, *, webhook: bool = False) -> None:
        services = ("app", "caddy") if webhook else ("app",)
        ports = [
            port for name in services for port in self.model["services"][name].get("ports", [])
        ]
        if not ports:
            return
        admitted(
            engine.endpoint.host.startswith("unix://"),
            "Check ports on the local Docker host / "
            "Bağlantı noktalarını yerel Docker sunucusunda denetleyin",
        )
        # Docker can reserve a port without a userspace listener (for example with NAT).
        for name in engine.names("container"):
            if (info := _listed(engine, "container", name)) is None:
                continue
            for key, bindings in (info["NetworkSettings"].get("Ports") or {}).items():
                for binding in bindings or ():
                    if any(_same_port(port, key, binding) for port in ports):
                        print(PORT_IN_USE, file=sys.stderr)
                        raise RecoveryError("target_changed")
        for port in ports:
            address = port.get("host_ip", "0.0.0.0")
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            kind = socket.SOCK_DGRAM if port.get("protocol") == "udp" else socket.SOCK_STREAM
            with socket.socket(family, kind) as probe:
                # Permit an immediate retry after an old TCP connection reaches TIME_WAIT.
                if kind == socket.SOCK_STREAM:
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    probe.bind((address, int(port["published"])))
                except OSError:
                    # Name the check: the generic refusal leaves the operator guessing.
                    print(PORT_IN_USE, file=sys.stderr)
                    raise


def _listed(engine: Engine, kind: str, name: str) -> dict | None:
    """Inspect an object a listing returned; None only if a fresh listing no longer has it.

    Other projects' one-off containers (``compose run --rm``) can vanish between the
    listing and the inspection. Any other inspection failure still refuses.
    """
    try:
        return engine.inspect(kind, name)
    except subprocess.CalledProcessError:
        if name in engine.names(kind):
            raise
        return None


def _same_port(port: dict, key: str, binding: dict) -> bool:
    requested = port.get("host_ip", "0.0.0.0")
    occupied = binding["HostIp"]
    return (
        str(port["published"]) == binding["HostPort"]
        and port.get("protocol", "tcp") == key.split("/")[-1]
        and (requested == occupied or bool({requested, occupied} & {"", "0.0.0.0", "::"}))
    )


class ColdAttempt(Attempt):
    phase = "reserved"
    revisions: tuple[str, ...] = ()
    reason: str | None = None
    detail: tuple[str, ...] = ()
    content = "unchecked"
    plugin = "unchecked"
    selected: dict | None = None
    backup: dict | None = None

    def advance(self, phase: str) -> None:
        self.phase = phase
        self.save()

    def save(self) -> None:
        document = self.document()
        document.update(
            operation="cold",
            phase=self.phase,
            reason=self.reason,
            detail=self.detail,
            before_migration=self.revisions,
            content=self.content,
            plugin=self.plugin,
            selection=self.selected,
        )
        self.journals.write(self.plan.nonce, document)


@contextmanager
def cold_state(selection: Selection, *, create: bool = False):
    root, name = selection.state.parent, selection.state.name
    parent = _open_state_directory(root, create=create)
    try:
        if create:
            os.mkdir(name, 0o700, dir_fd=parent)
            os.fsync(parent)
        directory = _open_state_directory(selection.state, create=False)
        try:
            yield directory
        finally:
            os.close(directory)
    finally:
        os.close(parent)


def publish(directory: int, name: str, document: dict) -> None:
    temp = ".publish-" + os.urandom(16).hex()
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(document, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        os.fsync(directory)
    finally:
        os.unlink(temp, dir_fd=directory)
        os.fsync(directory)


def volume_identity(engine: Engine, name: str) -> dict:
    info = engine.inspect("volume", name)
    if (
        info["Name"] != name
        or info["Driver"] != "local"
        or info["Scope"] != "local"
        or info.get("Options")
        or (info.get("Labels") or {}) not in ({}, {"com.docker.volume.anonymous": ""})
        or not info.get("CreatedAt")
    ):
        raise RecoveryError("target_changed")
    return {key: info[key] for key in ("Name", "Driver", "Scope", "Mountpoint", "CreatedAt")}


def _with_volumes(model: dict, volumes: dict) -> dict:
    return {**model, "volumes": {**model["volumes"], **volumes}}


def pin_images(engine: Engine, cold: ColdModel) -> dict[str, str]:
    services = cold.model["services"]
    pg, caddy = (services[name]["image"] for name in ("postgres", "caddy"))
    return {
        pg: engine.image(pg, volumes=frozenset({PGDATA})),
        cold.selection.app_ref: engine.image(cold.selection.app_ref),
        caddy: engine.image(caddy, volumes=None),
    }


def resolve_cold(
    engine: Engine,
    selection: Selection,
    release: Path,
    postgres: str,
    *,
    handoff: bool = False,
    additional: tuple[Path, ...] = (),
) -> ColdModel:
    raw = selection.check_files(release)
    selection.check_selectors(
        cold_check(INSTALLER_CHECK, _selectors, raw),
        extra=(selection.state / OVERRIDE, *additional) if handoff else (),
    )
    base_check = "Base Compose model check failed / Temel Compose modeli doğrulanamadı"
    cold = ColdModel(selection, cold_check(base_check, selection.resolve, engine))
    cold_check(base_check, cold.validate, postgres)
    if selection.check_files(release) != raw:
        raise ColdRefusal(INSTALLER_CHECK)
    return cold


def additional_files(selection: Selection) -> tuple[Path, ...]:
    raw = cold_check(INSTALLER_CHECK, _regular_bytes, selection.env_file, private=True)
    declared = cold_check(INSTALLER_CHECK, _selectors, raw).get("COMPOSE_FILE", "")
    return tuple(selection.install / name for name in declared.split(":")[2:])


def stop_staged(engine: Engine, attempt: ColdAttempt, *, clean: bool = False) -> None:
    if "postgres" in attempt.receipts and (receipt := attempt._find(engine, "postgres")):
        current = engine.inspect("container", receipt.id)
        if current["State"]["Running"]:
            engine.run("container", "stop", "--time", "60", "--", receipt.id, timeout=90)
        state = engine.inspect("container", receipt.id)["State"]
        if state["Running"] or (clean and (state["ExitCode"] != 0 or state["OOMKilled"])):
            raise RecoveryError("cleanup_failed")


def _mount_users(engine: Engine, storage: dict[str, dict], allowed: dict[str, set[str]]) -> None:
    for key, identity in storage.items():
        name = identity["Name"]
        if volume_identity(engine, name) != identity:
            raise RecoveryError("target_changed")
        if engine.names("container", f"volume={name}") != allowed.get(key, set()):
            raise RecoveryError("target_changed")


def transfer_storage(
    engine: Engine, cold: ColdModel, attempt: ColdAttempt, directory: int, images: dict[str, str]
) -> dict:
    selection = cold.selection
    stop_staged(engine, attempt, clean=True)
    attempt.advance("postgres_stopped")
    names = {key: attempt.get(role).volume for key, role in VOLUMES.items()}
    volumes = {key: {"external": True, "name": name} for key, name in names.items()}
    storage = {key: volume_identity(engine, name) for key, name in names.items()}
    consumers = {
        "postgres_data": ("pgdata", "disk", "postgres"),
        "plugin_credential": ("helper", "role"),
    }
    _mount_users(
        engine,
        storage,
        {
            key: {attempt.plan.name(role) for role in roles if role in attempt.receipts}
            for key, roles in consumers.items()
        },
    )
    override = {"volumes": volumes}
    publish(directory, OVERRIDE, override)  # JSON is a YAML subset.
    effective = _with_volumes(cold.model, volumes)
    if selection.resolve(engine, extra=selection.state / OVERRIDE) != effective:
        raise RecoveryError("target_changed")
    if pin_images(engine, cold) != images:
        raise RecoveryError("target_changed")
    receipt = {
        "version": 2,
        "engine": engine.id,
        "project": selection.project,
        "endpoint": engine.endpoint.host,
        "tls": engine.endpoint.tls,
        "files": [str(path) for path in (*selection.files, selection.state / OVERRIDE)],
        "model_sha256": _digest(effective),
        "images": images,
        "storage": storage,
        "target": attempt.target_identity,
        "source": attempt.source_identity,
        "before_migration": attempt.revisions,
        "attempt": attempt.plan.nonce,
        "reservation": attempt.get("reservation").id,
        "backup": attempt.backup,
        "core": "restored",
        "content": attempt.content,
        "plugin": attempt.plugin,
    }
    publish(directory, HANDOFF, receipt)
    attempt.advance("handoff_prepared")
    attempt.cleanup(engine, transfer=True)
    cold.occupancy(engine, reserved=reservation_name(receipt))
    _mount_users(engine, storage, {})
    attempt.advance("transferred")
    return receipt


def reservation_name(receipt: dict) -> str:
    return receipt["project"] + "-recovery-reservation"


def check_reservation(engine: Engine, cold: ColdModel, receipt: dict) -> str:
    name = reservation_name(receipt)
    info = engine.inspect("container", name)
    labels = info["Config"]["Labels"]
    if (
        info["Id"] != receipt["reservation"]
        or info["Name"] != "/" + name
        or info["Image"] != receipt["images"][cold.selection.app_ref]
        or info["State"]["Status"] != "created"
        or labels.get(PROJECT_LABEL) != receipt["project"]
        or labels.get(NONCE_LABEL) != receipt["attempt"]
        or labels.get(ROLE_LABEL) != "reservation"
    ):
        raise RecoveryError("target_changed")
    return name


def _normal_postgres(engine: Engine, cold: ColdModel, receipt: dict, image: str) -> tuple[str, str]:
    project = cold.selection.project
    name = f"{project}-postgres-1"
    inspected = engine.inspect("container", name)
    host = inspected["HostConfig"]
    labels = inspected["Config"]["Labels"]
    network_name = project + "_database"
    network = engine.inspect("network", network_name)
    release = engine.inspect("image", image)["Config"]
    endpoints = inspected["NetworkSettings"]["Networks"]
    mounts = [mount for mount in inspected["Mounts"] if mount["Type"] != "tmpfs"]
    expected_env = cold.model["services"]["postgres"]["environment"]
    actual_env = dict(item.split("=", 1) for item in inspected["Config"]["Env"])
    if (
        inspected["Name"] != "/" + name
        or not inspected["State"]["Running"]
        or inspected["Image"] != image
        or labels.get(PROJECT_LABEL) != project
        or labels.get("com.docker.compose.service") != "postgres"
        or labels.get("com.docker.compose.oneoff", "").lower() != "false"
        or labels.get("com.docker.compose.project.working_dir") != str(cold.selection.install)
        or labels.get("com.docker.compose.project.config_files") != ",".join(receipt["files"])
        or any(actual_env.get(key) != value for key, value in expected_env.items())
        or any(inspected["Config"][key] != release[key] for key in ("Cmd", "Entrypoint"))
        or host.get("PortBindings")
        or host.get("PublishAllPorts")
        or host.get("Privileged")
        or len(mounts) != 1
        or mounts[0]["Type"] != "volume"
        or not mounts[0]["RW"]
        or mounts[0]["Destination"] != PGDATA
        or mounts[0]["Name"] != receipt["storage"]["postgres_data"]["Name"]
        or set(endpoints) != {network_name}
        or endpoints[network_name]["NetworkID"] != network["Id"]
        or not network["Internal"]
        or network["Driver"] != "bridge"
        or network["Labels"].get(PROJECT_LABEL) != project
        or set(network.get("Containers") or ()) != {inspected["Id"]}
    ):
        raise RecoveryError("target_changed")
    return name, inspected["Id"]


@dataclass(frozen=True)
class CheckedHandoff:
    receipt: dict
    postgres: str | None
    model: dict
    extra: tuple[Path, ...]


def final_model(
    engine: Engine, selection: Selection, expected: dict, extra: tuple[Path, ...], receipt: dict
) -> dict:
    files = extra[1:]
    plugin_file = selection.state / PLUGINS
    model = expected
    if files and files[0] == plugin_file:
        override = cold_check(STORAGE_CHECK, checked_plugin_override, engine, selection, receipt)
        model = _with_volumes(model, override["volumes"])
        files = files[1:]
    if len(set(files)) != len(files) or any(
        path != selection.install / path.name
        or path.name not in RELEASE_FILES
        or path.name == BASE
        or not release_file(path)
        for path in files
    ):
        raise RecoveryError("target_changed")
    actual = json.loads(
        engine.run(*selection.compose(extra=extra), "--profile", "*", "config", "--format", "json")
    )
    if files:
        services = dict(actual["services"])
        for name in ("app", "migrate"):
            services[name] = _without_integrations(services[name], model["services"][name])
        candidate = {**actual, "services": services}
    else:
        candidate = actual
    if candidate != model:
        raise RecoveryError("target_changed")
    return actual


def _without_integrations(service: dict, base: dict) -> dict:
    mount_paths = {
        "/run/secrets/apple-receiver-token",
        "/run/secrets/garmin-personal-api-key",
        "/srv/healthos-map",
        "/run/healthos-read-source/inventory.json",
    }
    env_keys = {
        "APPLE_RECEIVER_ENABLED",
        "APPLE_RECEIVER_TOKEN_FILE",
        "APPLE_RECEIVER_ENDPOINT_URI",
        "APPLE_RECEIVER_MAX_BODY_BYTES",
        "APPLE_RECEIVER_REQUESTS_PER_MINUTE",
        "GARMIN_API_KEY_FILE",
        "MAP_TILES_FILE",
        "HEALTHOS_PLUGIN_READ_SOURCE_INVENTORY",
    }
    retained = []
    for mount in service.get("volumes", []):
        if mount["target"] not in mount_paths:
            retained.append(mount)
            continue
        source = Path(mount["source"])
        if (
            mount["type"] != "bind"
            or not mount["read_only"]
            or source.resolve() != source
            or not (source.is_dir() if mount["target"] == "/srv/healthos-map" else source.is_file())
        ):
            raise RecoveryError("target_changed")
    normalized = dict(service)
    if "volumes" in normalized:
        normalized["volumes"] = retained
    environment = {
        key: value for key, value in service["environment"].items() if key not in env_keys
    }
    environment.update(
        {key: value for key, value in base["environment"].items() if key in env_keys}
    )
    normalized["environment"] = environment
    normalized.pop("group_add", None)
    return normalized


def _check_handoff_receipt(engine: Engine, selection: Selection, extra: Path) -> dict:
    receipt = cold_check(
        RECEIPT_CHECK, lambda: json.loads(_regular_bytes(selection.state / HANDOFF, private=True))
    )
    ready = cold_check(
        "Handoff ready marker could not be read / Devir hazır işareti okunamadı",
        lambda: json.loads(_regular_bytes(selection.state / READY, private=True)),
    )
    if (
        receipt["version"] != 2
        or ready != {"receipt_sha256": _digest(receipt)}
        or receipt["engine"] != engine.id
        or receipt["project"] != selection.project
        or receipt["endpoint"] != engine.endpoint.host
        or receipt["tls"] != list(engine.endpoint.tls)
        or receipt["files"] != [str(path) for path in (*selection.files, extra)]
    ):
        raise RecoveryError("target_changed")
    return receipt


def check_handoff(
    engine: Engine,
    cold: ColdModel,
    *,
    running: bool,
    backup_config: Path | None,
    additional: tuple[Path, ...] = (),
) -> CheckedHandoff:
    selection = cold.selection
    extra = selection.state / OVERRIDE
    receipt = _check_handoff_receipt(engine, selection, extra)
    reserved = cold_check(RESERVATION_CHECK, check_reservation, engine, cold, receipt)
    extras = (extra, *additional)
    raw = cold_check(INSTALLER_CHECK, _regular_bytes, selection.env_file, private=True)
    selection.check_selectors(cold_check(INSTALLER_CHECK, _selectors, raw), extra=extras)
    backup_raw = None
    if backup_config is not None:
        backup_raw = cold_check(BACKUP_CONFIG_CHECK, _regular_bytes, backup_config, private=True)
        selection.check_selectors(
            cold_check(BACKUP_CONFIG_CHECK, _selectors, backup_raw, backup=True), extra=extras
        )
    storage = receipt["storage"]
    expected = {key: {"external": True, "name": storage[key]["Name"]} for key in VOLUMES}
    if cold_check(STORAGE_CHECK, lambda: json.loads(_regular_bytes(extra, private=True))) != {
        "volumes": expected
    }:
        raise RecoveryError("target_changed")
    model = cold_check(MODEL_CHECK, selection.resolve, engine, extra=extra)
    if (
        model != _with_volumes(cold.model, expected)
        or _digest(model) != receipt["model_sha256"]
        or cold_check(IMAGE_CHECK, pin_images, engine, cold) != receipt["images"]
        or cold_check(INSTALLER_CHECK, _regular_bytes, selection.env_file, private=True) != raw
    ):
        raise RecoveryError("target_changed")
    if additional:
        model = cold_check(MODEL_CHECK, final_model, engine, selection, model, extras, receipt)
    if backup_config is not None and (
        cold_check(
            BACKUP_CONFIG_CHECK,
            lambda: json.loads(
                engine.run(
                    *selection.compose(extra=extras, backup_config=backup_config),
                    "--profile",
                    "*",
                    "config",
                    "--format",
                    "json",
                )
            ),
        )
        != model
        or cold_check(BACKUP_CONFIG_CHECK, _regular_bytes, backup_config, private=True)
        != backup_raw
    ):
        raise RecoveryError("target_changed")
    allowed = {}
    name = identifier = None
    if running:
        pg = cold.model["services"]["postgres"]["image"]
        name, identifier = cold_check(
            RUNNING_POSTGRES_CHECK, _normal_postgres, engine, cold, receipt, receipt["images"][pg]
        )
        allowed["postgres_data"] = {name}
        physical = cold_check(
            RUNNING_POSTGRES_CHECK,
            lambda: engine.run(
                "exec",
                "-i",
                identifier,
                "psql",
                "-XAtqw",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "health",
                "-d",
                "health",
                "-h",
                "/var/run/postgresql",
                "-c",
                "SELECT system_identifier::text, current_database(), oid::text "
                "FROM pg_catalog.pg_control_system() CROSS JOIN pg_catalog.pg_database "
                "WHERE datname=current_database()",
            ).decode(),
        )
        if physical.strip().split("|") != receipt["target"]:
            raise RecoveryError("target_changed")
    cold_check(OCCUPANCY_CHECK, cold.occupancy, engine, reserved=reserved, running=name)
    cold_check(STORAGE_CHECK, _mount_users, engine, storage, allowed)
    return CheckedHandoff(receipt, identifier, model, extras)


def mark_ready(directory: int, receipt: dict) -> None:
    publish(directory, READY, {"receipt_sha256": _digest(receipt)})


def record_plugins(directory: int, receipt: dict, volumes: dict) -> None:
    publish(directory, PLUGIN_STORAGE, {"handoff_sha256": _digest(receipt), "storage": volumes})


def checked_plugin_override(
    engine: Engine, selection: Selection, receipt: dict, *, recovery: bool = False
) -> dict:
    stored = json.loads(_regular_bytes(selection.state / PLUGIN_STORAGE, private=True))
    if stored["handoff_sha256"] != _digest(receipt):
        raise RecoveryError("target_changed")
    volumes = stored["storage"]
    _mount_users(engine, volumes, {})
    override = {
        "volumes": {key: {"external": True, "name": item["Name"]} for key, item in volumes.items()}
    }
    path = selection.state / PLUGINS
    if (not recovery or os.path.lexists(path)) and (
        json.loads(_regular_bytes(path, private=True)) != override
    ):
        raise RecoveryError("target_changed")
    return override


def assert_new(selection: Selection) -> None:
    with suppress(FileNotFoundError):
        selection.state.lstat()
        raise ColdRefusal("Cold receipt already exists / Soğuk kurtarma makbuzu zaten var")
