"""Build and verify an isolated, credential-free Compose stack."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

if __package__:
    from . import (
        compose_apple_receiver_probe,
        compose_plugin_deployment,
        compose_plugin_recovery_probe,
        compose_plugin_worker,
    )
    from .backup_files import inventory_path, read_inventory
    from .compose_probes import (
        APP_FILES_SMOKE_SCRIPT,
        APP_ROLE_PROBE_SCRIPT,
        GARMIN_KEY_PROBE_SCRIPT,
        HEALTH_SMOKE_SCRIPT,
        UI_SMOKE_SCRIPT,
        verify_completed_migration,
    )
else:
    import compose_apple_receiver_probe
    import compose_plugin_deployment
    import compose_plugin_recovery_probe
    import compose_plugin_worker
    from backup_files import inventory_path, read_inventory
    from compose_probes import (
        APP_FILES_SMOKE_SCRIPT,
        APP_ROLE_PROBE_SCRIPT,
        GARMIN_KEY_PROBE_SCRIPT,
        HEALTH_SMOKE_SCRIPT,
        UI_SMOKE_SCRIPT,
        verify_completed_migration,
    )

PROJECT_NAME = f"healthos-smoke-{os.getpid()}-{secrets.token_hex(4)}"
EXPECTED_REVISION = "20261213_0063_daily_validity"
HOST_PORT = "18080"
APP_ROLE = "healthos_app"
ROOT = Path(__file__).resolve().parents[1]
BACKUP_DIR = ROOT / f".compose-smoke-backups-{os.getpid()}"
STATUS_DIR = ROOT / f".compose-smoke-status-{os.getpid()}"
# Matches the `.env*` ignore rules, so it never enters Git or the image build context.
SMOKE_ENV_FILE = ROOT / f".env.compose-smoke-{os.getpid()}"
SMOKE_KEY_FILE = ROOT / f".env.compose-smoke-backup-key-{os.getpid()}"
# Empty on purpose: Compose reads this instead of the checkout's own .env, so an operator's real
# settings (POSTGRES_APP_USER above all) cannot reach this throwaway stack or the drills.
SMOKE_NO_ENV_FILE = ROOT / f".env.compose-smoke-empty-{os.getpid()}"
# Hidden files in the ignored set, removed in the same finally block as everything else.
SMOKE_DRILL_DIR = ROOT / f".env.compose-smoke-drills-{os.getpid()}"
BASH = shutil.which("bash")


def smoke_env_values() -> dict[str, str]:
    """The ``KEY=value`` lines of the smoke env file, as a project .env would supply them."""
    if not SMOKE_ENV_FILE.exists():
        return {}
    values: dict[str, str] = {}
    for line in SMOKE_ENV_FILE.read_text(encoding="utf-8").splitlines():
        name, separator, value = line.partition("=")
        name = name.strip()
        if separator and name and not name.startswith("#"):
            values[name] = value.strip()
    return values


def compose_image(service: str) -> str:
    """The pinned image of a service, read from the Compose file."""
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    block = text.split(f"\n  {service}:\n", 1)[1]
    match = re.search(r"^\s*image:\s*(\S+)", block, re.MULTILINE)
    if match is None:
        raise RuntimeError(f"{service} has no image in docker-compose.yml")
    return match.group(1)


def check_checkout_is_shared(env: dict[str, str]) -> None:
    """Stop with a clear message when the Docker Engine cannot see this checkout.

    A Docker Engine inside a VM (Colima, Docker Desktop) sees only the host directories shared
    with it (Colima: the home directory by default). Elsewhere a bind mount silently creates an
    empty directory, and the smoke test only failed much later, on its backup metadata.
    """
    probe_file = STATUS_DIR / ".share-probe"
    probe_file.write_text("visible\n", encoding="utf-8")
    try:
        probe = subprocess.run(
            [
                DOCKER_COMMAND or "docker",
                "run",
                "--rm",
                "--entrypoint",
                "/bin/sh",
                "-v",
                f"{STATUS_DIR}:/probe:ro",
                compose_image("postgres"),
                "-c",
                "test -f /probe/.share-probe",
            ],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
    finally:
        probe_file.unlink(missing_ok=True)
    if probe.returncode != 0:
        raise RuntimeError(
            f"The Docker Engine cannot see this checkout ({ROOT}): a bind mount from it comes up "
            "empty in the container. Run make compose-smoke from a path the Engine shares: on "
            "Colima, the home directory by default, or add one with `colima start --mount "
            "<path>:w`; on Docker Desktop, Settings > Resources > File sharing. "
            f"(docker run exit {probe.returncode}: {probe.stderr.strip()[-400:]})"
        )


def backup_key_env() -> dict[str, str]:
    """A throwaway key for the encrypted backup/restore round trip (age, else gpg)."""
    SMOKE_KEY_FILE.unlink(missing_ok=True)
    requested = os.environ.get("HEALTHOS_SMOKE_BACKUP_FORMAT", "")
    if requested not in ("", "age", "gpg"):
        raise RuntimeError("Unknown smoke backup encryption format")
    if requested != "gpg" and shutil.which("age") and shutil.which("age-keygen"):
        subprocess.run(["age-keygen", "-o", str(SMOKE_KEY_FILE)], check=True, capture_output=True)
    elif requested != "age" and shutil.which("gpg"):
        SMOKE_KEY_FILE.write_text(secrets.token_urlsafe(48) + "\n", encoding="utf-8")
    else:
        raise RuntimeError("Encrypted backup verification needs age or gpg on the host")
    SMOKE_KEY_FILE.chmod(0o600)
    return {
        "BACKUP_KEY_FILE": str(SMOKE_KEY_FILE),
        # The host's real backup settings must not reach this throwaway stack.
        "BACKUP_ENV_FILE": str(ROOT / ".env.compose-smoke-no-backup-env"),
        "COMPOSE_PROJECT_NAME": PROJECT_NAME,
    }


def write_smoke_env_file() -> None:
    """Synthetic, non-placeholder values so the production guard (APP_ENV) passes."""
    overrides = {
        "GOOGLE_CLIENT_ID": "smoke-test-client-id",
        "GOOGLE_CLIENT_SECRET": secrets.token_urlsafe(24),
        "GOOGLE_TOKEN_ENCRYPTION_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        "GOOGLE_HEALTH_WEBHOOK_ENDPOINT_URI": "https://webhook.example.com/webhooks/google-health",
        "GOOGLE_HEALTH_WEBHOOK_AUTHORIZATION": f"Bearer {secrets.token_urlsafe(24)}",
        # In the file on purpose, like a real .env: the container must ignore it (it would
        # otherwise move the listener away from the published port and the healthcheck).
        "APP_PORT": HOST_PORT,
    }
    lines = [
        line
        for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
        if line.partition("=")[0].strip() not in overrides
    ]
    lines += [f"{name}={value}" for name, value in overrides.items()]
    SMOKE_ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def free_port() -> str:
    """A random high port free on this host; parallel runs must not fight over one number.

    The Engine (possibly in a VM) can still hold it, so the range is wide on purpose.
    """
    for _ in range(50):
        port = str(secrets.randbelow(12000) + 20000)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", int(port)))
            except OSError:
                continue
            return port
    raise RuntimeError("no free high port for the smoke test")


def find_docker() -> str | None:
    discovered = shutil.which("docker")
    if discovered:
        return discovered
    if os.name == "nt":
        program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        docker_desktop_cli = (
            program_files / "Docker" / "Docker" / "resources" / "bin" / "docker.exe"
        )
        if docker_desktop_cli.is_file():
            return str(docker_desktop_cli)
    return None


DOCKER_COMMAND = find_docker()


def compose(
    *arguments: str,
    env: dict[str, str],
    capture: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    if DOCKER_COMMAND is None:
        raise RuntimeError("Docker CLI is unavailable")
    return subprocess.run(
        [DOCKER_COMMAND, "compose", "--project-name", PROJECT_NAME, *arguments],
        cwd=ROOT,
        env=env,
        check=check,
        text=True,
        capture_output=capture,
    )


def docker(
    *arguments: str,
    env: dict[str, str],
    capture: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    if DOCKER_COMMAND is None:
        raise RuntimeError("Docker CLI is unavailable")
    return subprocess.run(
        [DOCKER_COMMAND, *arguments],
        cwd=ROOT,
        env=env,
        check=check,
        text=True,
        capture_output=capture,
    )


def published_ports(service: str, *, env: dict[str, str]) -> dict[str, object]:
    container_id = compose("ps", "--quiet", service, env=env, capture=True).stdout.strip()
    if not container_id:
        raise RuntimeError(f"No running container found for {service}")
    output = docker(
        "inspect",
        "--format",
        "{{json .NetworkSettings.Ports}}",
        container_id,
        env=env,
        capture=True,
    ).stdout
    return json.loads(output)


def verify_runtime(service: str, inspection: dict) -> None:
    """Check actual Engine settings, including long-syntax tmpfs mounts."""
    config = inspection["HostConfig"]
    if config.get("ReadonlyRootfs") is not True:
        raise RuntimeError(f"{service}: container root filesystem is writable")
    if "ALL" not in (config.get("CapDrop") or []):
        raise RuntimeError(f"{service}: container did not drop all Linux capabilities")
    options = [
        option.replace("=", ":").split(":", 1)
        for option in config.get("SecurityOpt") or []
        if option.replace("=", ":").split(":", 1)[0] == "no-new-privileges"
    ]
    if not options or any(len(option) > 1 and option[1] != "true" for option in options):
        raise RuntimeError(f"{service}: container lacks enabled no-new-privileges")
    temporary = ["/tmp", "/var/run/postgresql"] if service == "postgres" else ["/tmp"]
    mounts = config.get("Mounts") or []
    for target in temporary:
        short = (config.get("Tmpfs") or {}).get(target)
        long = [mount for mount in mounts if mount.get("Target") == target]
        if short is not None:
            if "ro" not in short.split(","):
                continue
        elif len(long) == 1 and long[0].get("Type") == "tmpfs" and not long[0].get("ReadOnly"):
            continue
        raise RuntimeError(f"{service}: missing writable tmpfs at {target}")
    # 0 and -1 are the Engine's "unlimited"; a memory or PID cap is a hardening control too.
    if not (config.get("Memory") or 0) > 0:
        raise RuntimeError(f"{service}: container has no memory limit")
    if not (config.get("PidsLimit") or 0) > 0:
        raise RuntimeError(f"{service}: container has no PID limit")
    if service == "postgres":
        if inspection["Config"].get("StopTimeout") != 60:
            raise RuntimeError("postgres: stop_grace_period did not reach the container")
        data = [
            mount
            for mount in inspection.get("Mounts", [])
            if mount.get("Destination") == "/var/lib/postgresql/data"
        ]
        if len(data) != 1 or not (
            data[0].get("Type") == "volume"
            and data[0].get("RW") is True
            and data[0].get("Name") == f"{PROJECT_NAME}_postgres_data"
        ):
            raise RuntimeError(
                "postgres: data must use the isolated project's writable named volume"
            )


def verify_helper_healthy(*, env: dict[str, str], seconds: float = 90) -> None:
    """`up --wait` on newer Compose fails for a long-running service without a healthcheck."""
    deadline = time.monotonic() + seconds
    while True:
        helper = compose("ps", "--quiet", "plugin-migrations", env=env, capture=True)
        container_id = helper.stdout.strip()
        if not container_id:
            raise RuntimeError("No running container found for plugin-migrations")
        state = json.loads(docker("inspect", container_id, env=env, capture=True).stdout)[0]
        status = (state["State"].get("Health") or {}).get("Status")
        if status == "healthy":
            return
        if status != "starting" or time.monotonic() > deadline:
            raise RuntimeError(f"plugin-migrations healthcheck did not pass: {status}")
        time.sleep(2)


def check_running_hardening(*, env: dict[str, str]) -> None:
    migration_id = compose(
        "ps", "--all", "--quiet", "migrate", env=env, capture=True
    ).stdout.strip()
    if not migration_id:
        raise RuntimeError("No completed migrate container found")
    migration = json.loads(docker("inspect", migration_id, env=env, capture=True).stdout)[0]
    verify_completed_migration(migration)
    verify_runtime("migrate", migration)
    verify_helper_healthy(env=env)
    for service in ("app", "postgres"):
        container_id = compose("ps", "--quiet", service, env=env, capture=True).stdout.strip()
        if not container_id:
            raise RuntimeError(f"No running container found for {service}")
        inspection = json.loads(docker("inspect", container_id, env=env, capture=True).stdout)[0]
        verify_runtime(service, inspection)
        # Exercise the permissions as the actual application/database user; a root
        # exec would hide a bad tmpfs mode. PID 1 must already have dropped root.
        if service == "postgres":
            compose(
                "exec",
                "-T",
                "--user",
                "postgres",
                service,
                "sh",
                "-ec",
                'test "$(awk \'/^Uid:/ {print $2}\' /proc/1/status)" = "$(id -u)"; '
                "for dir in /tmp /var/run/postgresql; do "
                'probe=$(mktemp "$dir/healthos-smoke.XXXXXX"); rm "$probe"; done',
                env=env,
            )
        else:
            compose(
                "exec",
                "-T",
                service,
                "python",
                "-c",
                APP_FILES_SMOKE_SCRIPT,
                env=env,
            )


def check_app_role(role: str, *, env: dict[str, str]) -> None:
    """The login the app actually uses: not a superuser, unable to disable the guards."""
    compose(
        "exec",
        "-T",
        "-e",
        f"EXPECTED_ROLE={role}",
        "app",
        "python",
        "-c",
        APP_ROLE_PROBE_SCRIPT,
        env=env,
    )


def check_host_port_reachable(*, port: str) -> None:
    """The published mapping itself, seen from the host: this is what APP_PORT must not break."""
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health/live", timeout=5) as response:
        if response.status != 200:
            raise RuntimeError(f"app did not answer on host port {port}: {response.status}")


def key_file_owned_by(uid: int, directory: Path, *, env: dict[str, str]) -> None:
    """Create the synthetic key as the given owner, like `install -o` would on the host."""
    image = f"{PROJECT_NAME}-app"
    docker(
        "run",
        "--rm",
        "--user",
        "0:0",
        "--entrypoint",
        "/bin/sh",
        "-v",
        f"{directory}:/k",
        image,
        "-ec",
        f"printf synthetic-garmin-key > /k/key; chown {uid}:{uid} /k/key; chmod 600 /k/key",
        env=env,
    )


def app_login_probe() -> tuple[str, ...]:
    return (
        "exec",
        "-T",
        "app",
        "python",
        "-c",
        "import os; print(os.environ['DATABASE_URL'].split('//')[1].split(':')[0])",
    )


def run_garmin_drill(*, env: dict[str, str]) -> None:
    """Garmin without editing a tracked file; the guard passes on the supported path only."""
    SMOKE_DRILL_DIR.mkdir(exist_ok=True)
    key_dir = SMOKE_DRILL_DIR / "garmin"
    key_dir.mkdir(exist_ok=True)
    garmin_env = {
        **env,
        "COMPOSE_FILE": os.pathsep.join(
            [str(ROOT / "docker-compose.yml"), str(ROOT / "docker-compose.garmin.yml")]
        ),
        "GARMIN_API_KEY_HOST_FILE": str(key_dir / "key"),
        # What a real .env selects; Compose hands the listed name to the app and migrate.
        "HEALTHOS_SOURCES": "garmin",
    }
    # Supported ownership: the key belongs to the container's UID, mode 600 on the host.
    key_file_owned_by(10001, key_dir, env=garmin_env)
    for service in ("migrate", "app"):
        compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            service,
            "python",
            "-c",
            GARMIN_KEY_PROBE_SCRIPT,
            env=garmin_env,
        )
    # A key the container cannot read must abort the migration, by name, not with a
    # traceback or by silently running without the source.
    # A key the container cannot read must abort the migration, by name. On a real Linux
    # file system (not a VM file share, which ignores the owner) a named volume is the
    # portable way to hold a root-owned, mode-600 file; the guard is the same.
    volume = f"{PROJECT_NAME}-unreadable-key"
    docker("volume", "create", volume, env=garmin_env, capture=True)
    try:
        docker(
            "run",
            "--rm",
            "--user",
            "0:0",
            "--entrypoint",
            "/bin/sh",
            "-v",
            f"{volume}:/k",
            f"{PROJECT_NAME}-app",
            "-ec",
            "printf synthetic-garmin-key > /k/key; chown 0:0 /k/key; chmod 600 /k/key",
            env=garmin_env,
            capture=True,
        )
        refused = compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "-e",
            "GARMIN_API_KEY_FILE=/run/secrets/unreadable/key",
            "-v",
            f"{volume}:/run/secrets/unreadable:ro",
            "migrate",
            "alembic",
            "upgrade",
            "head",
            env=garmin_env,
            capture=True,
            check=False,
        )
    finally:
        docker("volume", "rm", "--force", volume, env=garmin_env, check=False, capture=True)
    if refused.returncode == 0 or "GARMIN_API_KEY_FILE" not in (refused.stderr or ""):
        raise RuntimeError(f"migrate did not refuse an unreadable key: {refused.stderr!r}")


def run_webhook_edge_drill(*, env: dict[str, str]) -> None:
    """Start the hardened caddy service; its published ports are removed for the test."""
    SMOKE_DRILL_DIR.mkdir(exist_ok=True)
    override = SMOKE_DRILL_DIR / "caddy-no-ports.yml"
    override.write_text("services:\n  caddy:\n    ports: !reset []\n", "utf-8")
    caddy_env = {
        **env,
        "COMPOSE_FILE": os.pathsep.join([str(ROOT / "docker-compose.yml"), str(override)]),
        "COMPOSE_PROFILES": "webhook",
    }
    compose("up", "--detach", "--no-deps", "caddy", env=caddy_env, capture=True)
    container = compose("ps", "--quiet", "caddy", env=caddy_env, capture=True).stdout.strip()
    if not container:
        raise RuntimeError("caddy did not start")
    inspection = json.loads(docker("inspect", container, env=caddy_env, capture=True).stdout)[0]
    verify_runtime("caddy", inspection)
    if inspection["HostConfig"].get("CapAdd") not in (
        ["NET_BIND_SERVICE"],
        ["CAP_NET_BIND_SERVICE"],
    ):
        raise RuntimeError(f"caddy: unexpected capabilities: {inspection['HostConfig']['CapAdd']}")
    # Binding 80/443 with only NET_BIND_SERVICE is what the capability set must allow.
    deadline = 40
    while deadline:
        logs = compose("logs", "caddy", env=caddy_env, capture=True, check=False).stdout or ""
        if "serving initial configuration" in logs or "server running" in logs:
            break
        status = docker(
            "inspect", "--format", "{{.State.Status}}", container, env=caddy_env, capture=True
        ).stdout.strip()
        if status != "running":
            raise RuntimeError(f"caddy exited: {logs[-2000:]}")
        deadline -= 1
        time.sleep(1)
    if not deadline:
        raise RuntimeError("caddy did not finish starting")
    compose("rm", "--force", "--stop", "caddy", env=caddy_env, capture=True)


def _check_legacy_provisioning(
    run: tuple[str, ...],
    stack: Callable[..., subprocess.CompletedProcess[str]],
    psql: Callable[[str], str],
) -> None:
    # Exercise the legacy command directly; the managed commands still require credentials.
    legacy = (*run, "migrate", "python", "-m", "scripts.provision_app_role")
    psql(
        "INSERT INTO installed_plugins (id, state, registry_identity) "
        "VALUES ('fixture.archive', 'disabled', 'fixture')"
    )
    refused = stack(*legacy, check=False)
    if refused.returncode != 2 or "new install" not in refused.stderr:
        raise RuntimeError("legacy provisioning accepted plugin configuration as an archive")
    psql(
        "INSERT INTO plugin_payload_chunks "
        "(stream_id, ordinal, plugin_id, channel, body, sha256, size_bytes) "
        "SELECT 'fixture-stream', 0, 'fixture.archive', 'fixture', body, "
        "encode(sha256(body), 'hex'), octet_length(body) "
        "FROM (SELECT convert_to('synthetic archive evidence', 'UTF8') AS body) fixture"
    )
    if "existing install" not in stack(*legacy).stdout:
        raise RuntimeError("legacy provisioning did not recognize the unfinished plugin stream")


def run_existing_install_upgrade_drill(*, env: dict[str, str]) -> None:
    """Upgrade a quiesced archive that previously used the owner login."""
    seed_revision = "20261122_0047"
    revision_sql = "SELECT version_num FROM alembic_version ORDER BY version_num"
    project = f"{PROJECT_NAME}-existing"
    drill_env = {**env, "POSTGRES_APP_USER": "", "POSTGRES_APP_PASSWORD": ""}
    drill_env["COMPOSE_PROJECT_NAME"] = project
    drill_env["APP_PORT"] = free_port()
    role_env = {
        **drill_env,
        "POSTGRES_APP_USER": APP_ROLE,
        "POSTGRES_APP_PASSWORD": secrets.token_hex(32),
    }

    def stack(
        *arguments: str, target: dict[str, str] = drill_env, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [DOCKER_COMMAND or "docker", "compose", "--project-name", project, *arguments],
            cwd=ROOT,
            env=target,
            check=check,
            text=True,
            capture_output=True,
        )

    def psql(sql: str, target: dict[str, str] = drill_env) -> str:
        output = stack(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "health",
            "-d",
            "health",
            "--tuples-only",
            "--no-align",
            "--set",
            "ON_ERROR_STOP=1",
            "--command",
            sql,
            target=target,
        )
        return output.stdout.strip()

    try:
        # Seed the old owner-operated archive with a real core migration and a record.
        # The managed image must never serve an HTTP request as that owner.
        stack("build", "app")
        stack("up", "--detach", "--wait", "postgres")
        run = ("run", "--rm", "--no-deps", "-T")
        stack(*run, "migrate", "alembic", "upgrade", seed_revision)
        _check_legacy_provisioning(run, stack, psql)
        psql(
            "INSERT INTO manual_measurements (metric, value, measured_at, id) "
            "VALUES ('muscle', 41.5, now(), gen_random_uuid()) ON CONFLICT DO NOTHING"
        )
        before = psql("SELECT count(*) FROM manual_measurements")
        if psql(revision_sql) != seed_revision:
            raise RuntimeError("the owner-operated archive did not start at the seed revision")
        message = "managed deployments require a separate application role and password"
        for service in ("migrate", "provision-app-role"):
            refused = stack(*run, service, check=False)
            if refused.returncode != 2 or message not in (refused.stderr or ""):
                raise RuntimeError(f"{service} did not refuse missing application credentials")
            if psql(revision_sql) != seed_revision:
                raise RuntimeError(f"{service} changed the archive revision before role opt-in")
        if psql("SELECT count(*) FROM pg_roles WHERE rolname = 'healthos_app'") != "0":
            raise RuntimeError("application role must not appear before the operator opts in")
        # Explicit opt-in: the two variables, then the normal `up`; no data is rewritten.
        stack("up", "--detach", "--wait", "--wait-timeout", "180", "app", target=role_env)
        if psql(revision_sql, role_env) != EXPECTED_REVISION:
            raise RuntimeError("application role opt-in did not migrate the archive to head")
        compose_user = stack(*app_login_probe(), target=role_env).stdout.strip()
        if compose_user != APP_ROLE:
            raise RuntimeError(f"opt-in did not switch the application login: {compose_user}")
        if psql("SELECT count(*) FROM manual_measurements", role_env) != before:
            raise RuntimeError("application role opt-in changed the archive")
        stack(
            "exec",
            "-T",
            "-e",
            f"EXPECTED_ROLE={APP_ROLE}",
            "app",
            "python",
            "-c",
            APP_ROLE_PROBE_SCRIPT,
            target=role_env,
        )
    finally:
        stack("--profile", "backup", "down", "--volumes", "--remove-orphans", check=False)


def verify_plugin_read_source_config(env: dict[str, str]) -> None:
    SMOKE_DRILL_DIR.mkdir(exist_ok=True)
    source = SMOKE_DRILL_DIR / "read-source-inventory.json"
    source.write_text(
        '{"services":{"postgres":["10.66.0.2"]},"networks":["10.66.0.0/24"]}', encoding="utf-8"
    )
    overlay = env | {"HEALTHOS_PLUGIN_READ_SOURCE_INVENTORY_HOST_FILE": str(source)}
    config = compose(
        "-f",
        env["COMPOSE_FILE"],
        "-f",
        "docker-compose.read-source.yml",
        "config",
        "--format",
        "json",
        env=overlay,
        capture=True,
    )
    app = json.loads(config.stdout)["services"]["app"]
    target = "/run/healthos-read-source/inventory.json"
    if app["environment"].get("HEALTHOS_PLUGIN_READ_SOURCE_INVENTORY") != target or not any(
        mount.get("type") == "bind"
        and mount.get("source") == str(source)
        and mount.get("target") == target
        and mount.get("read_only") is True
        for mount in app["volumes"]
    ):
        raise RuntimeError("app read source inventory environment and read-only bind must agree")


def run_deployment_drills(*, env: dict[str, str]) -> None:
    """Exercise deployment paths that require the running Compose services."""
    # The resolved base and Apple overlay are both checked by the isolated receiver drill.
    compose_apple_receiver_probe.run(env=env, compose=compose, docker=docker)
    verify_plugin_read_source_config(env)
    run_garmin_drill(env=env)
    run_webhook_edge_drill(env=env)
    run_existing_install_upgrade_drill(env=env)
    compose_plugin_worker.verify(env, SMOKE_DRILL_DIR, compose=compose, docker=docker)


def check_persisted_measurement(*, env: dict[str, str]) -> None:
    rows = compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "health",
        "-d",
        "health",
        "--tuples-only",
        "--no-align",
        "--set",
        "ON_ERROR_STOP=1",
        "--command",
        "SELECT count(*) FROM manual_measurements WHERE metric='muscle' AND value=42.5",
        env=env,
        capture=True,
    ).stdout.strip()
    if rows != "1":
        raise RuntimeError(f"postgres: synthetic measurement did not persist: {rows!r}")


def verify_postgres_lifecycle(*, env: dict[str, str]) -> None:
    # First exercise a process restart, then the entrypoint on an existing data
    # directory in a fresh container. Neither operation removes the named volume.
    compose("restart", "postgres", env=env, capture=True)
    compose("up", "--detach", "--wait", "--wait-timeout", "180", "app", env=env, capture=True)
    check_persisted_measurement(env=env)
    check_running_hardening(env=env)
    compose(
        "up",
        "--detach",
        "--force-recreate",
        "--wait",
        "--wait-timeout",
        "180",
        "postgres",
        "app",
        env=env,
        capture=True,
    )
    check_persisted_measurement(env=env)
    check_running_hardening(env=env)
    compose("exec", "-T", "app", "python", "-c", HEALTH_SMOKE_SCRIPT, env=env)


def verify_restore_counts(report: str, tables: set[str]) -> None:
    counts = {}
    try:
        rows = report.split("table\trestored\tlive\tcomparison\n", 1)[1].split(
            "\nCounts compare", 1
        )[0]
    except IndexError:
        raise RuntimeError("Missing restore comparison report") from None
    for line in rows.splitlines():
        fields = line.split("\t")
        if len(fields) != 4:
            raise RuntimeError("Invalid restore comparison row")
        table, restored, live, comparison = fields
        if table in counts or not restored.isdecimal() or restored != live or comparison != "equal":
            raise RuntimeError("Controlled backup drill has unequal or invalid table counts")
        counts[table] = restored
    if set(counts) != tables:
        raise RuntimeError("Controlled backup drill did not compare every table")
    if counts.get("manual_measurements") != "1" or counts.get("raw_health_data") != "0":
        raise RuntimeError("Controlled backup drill is missing expected synthetic tables")


def expected_backup_reasons(expected: dict) -> list[str]:
    """What /health must list for the backup state ``expected`` describes."""
    if expected["status"] == "missing":
        return ["backup_missing"]
    return ["backup_failed"] if expected["last_attempt"]["result"] == "failure" else []


def check_backup_health(expected: dict, *, env: dict[str, str], attempts: int = 1) -> None:
    reasons = expected_backup_reasons(expected)
    script = "\n".join(
        [
            "import json, os, urllib.error, urllib.request",
            "url = 'http://127.0.0.1:8000/health/backup'",
            "try:",
            "    urllib.request.urlopen(url, timeout=5)",
            "    raise SystemExit('Backup health accepted an anonymous request')",
            "except urllib.error.HTTPError as error:",
            "    assert error.code == 401",
            "headers = {'Authorization': 'Bearer ' + os.environ['APP_UI_TOKEN']}",
            "request = urllib.request.Request(url, headers=headers)",
            "result = json.load(urllib.request.urlopen(request, timeout=5))",
            f"assert result == json.loads({json.dumps(expected)!r}), 'Backup metadata mismatch'",
            "request = urllib.request.Request('http://127.0.0.1:8000/health', headers=headers)",
            "health = json.load(urllib.request.urlopen(request, timeout=5))",
            "named = [item for item in health['reasons'] if item.startswith('backup_')]",
            f"assert named == {reasons!r}, ('Backup reason mismatch', named)",
        ]
    )
    for attempt in range(attempts):
        try:
            compose("exec", "-T", "app", "python", "-c", script, env=env)
            return
        except subprocess.CalledProcessError:
            if attempt == attempts - 1:
                raise
            time.sleep(1)


def write_smoked_image_manifest(env: dict[str, str], *, target: str | None = None) -> None:
    """Record the tree of the image that passed, for release.yml to compare (set only in CI)."""
    target = target or os.environ.get("HEALTHOS_SMOKE_MANIFEST")
    if target:
        script = str(ROOT / ".github/scripts/compare_images.py")
        subprocess.run(
            [sys.executable, script, "--write-manifest", f"{PROJECT_NAME}-app", target],
            check=True,
            env=env,
            timeout=600,
        )


def check_port_publication(env) -> None:
    postgres_ports = published_ports("postgres", env=env)
    if postgres_ports.get("5432/tcp") is not None:
        raise RuntimeError(
            f"PostgreSQL unexpectedly has a host binding: {postgres_ports['5432/tcp']}"
        )
    app_bindings = published_ports("app", env=env).get("8000/tcp")
    expected_binding = [{"HostIp": "127.0.0.1", "HostPort": HOST_PORT}]
    if app_bindings != expected_binding:
        raise RuntimeError(f"Unexpected app host binding: {app_bindings!r}")


SMOKE_SUCCESS = (
    "Compose smoke test passed: build, PostgreSQL, migration, health (token required), "
    "UI assets, dashboard, "
    "manual measurement, CSV, API, CLI, "
    "PostgreSQL restart/recreation persistence, backup/restore, "
    "hardened runtime and limits, bindings, APP_PORT in .env, the non-superuser role, "
    "Garmin override and key ownership, caddy, the existing-install upgrade, "
    "and plugin worker deployment."
)


def main() -> int:
    if DOCKER_COMMAND is None:
        print(
            "Docker is unavailable; install/start Docker Engine or Docker Desktop.", file=sys.stderr
        )
        return 2
    if BASH is None:
        print("bash is required for scripts/backup.sh and scripts/restore.sh.", file=sys.stderr)
        return 2

    global HOST_PORT
    HOST_PORT = free_port()
    env = os.environ.copy()
    docker_bin = str(Path(DOCKER_COMMAND).parent)
    env.update(
        {
            # Pin the file for this process AND backup/restore subprocesses;
            # inherited development overrides must never select another database.
            "COMPOSE_FILE": str(ROOT / "docker-compose.yml"),
            "COMPOSE_PROFILES": "",
            "COMPOSE_ENV_FILES": str(SMOKE_NO_ENV_FILE),
            "APP_PORT": HOST_PORT,
            # Throwaway UI bearer token for the isolated stack (required in production).
            "APP_UI_TOKEN": secrets.token_urlsafe(32),
            "BACKUP_HOST_DIR": BACKUP_DIR.name,
            "BACKUP_STATUS_HOST_DIR": str(STATUS_DIR),
            # A throwaway database; do not demand the production 5 GiB headroom.
            "BACKUP_MIN_FREE_MB": "64",
            "PATH": docker_bin + os.pathsep + env.get("PATH", ""),
            # Generated like a real one: production holds the database password to the
            # same strength rule as every other secret.
            "POSTGRES_PASSWORD": secrets.token_hex(32),
            # A fresh install: the app connects as the non-superuser role, never the owner.
            "POSTGRES_APP_USER": APP_ROLE,
            "POSTGRES_APP_PASSWORD": secrets.token_hex(32),
            "RECONCILIATION_ENABLED": "false",
            "WATCHDOG_ENABLED": "false",
            "IDENTITY_RECONCILE_ENABLED": "false",
            "CATCH_UP_ENABLED": "false",
            **compose_plugin_worker.BOOT_ENV,
        }
    )
    cleanup_needed = False
    cleanup_started = False
    try:
        SMOKE_NO_ENV_FILE.write_text("", encoding="utf-8")
        write_smoke_env_file()
        # Compose reads the app's listed names from its own environment, like a project .env.
        for name, value in smoke_env_values().items():
            env.setdefault(name, value)
        compose("config", "--quiet", env=env)
        STATUS_DIR.mkdir(mode=0o755)  # host owns it; Docker must not create it as root
        STATUS_DIR.chmod(0o755)
        cleanup_needed = True
        check_checkout_is_shared(env)
        compose(
            "up",
            "--build",
            "--detach",
            "--wait",
            "--wait-timeout",
            "180",
            "app",
            env=env,
            capture=True,
        )

        verify_started_app(env)
        compose_plugin_deployment.verify(
            env, project=PROJECT_NAME, compose=compose, docker=docker, verify_runtime=verify_runtime
        )
        backup_env = compose_plugin_recovery_probe.verify_plugin_recovery(
            env,
            project=PROJECT_NAME,
            compose=compose,
            backup_restore=compose_plugin_recovery_probe.BackupChecks(
                verify_backup_restore, verify_new_machine_restore
            ),
        )
        verify_live_restore(env, backup_env)
        verify_backup_failure(env, backup_env)

        verify_migration_lifecycle(env)

        check_port_publication(env)
        run_deployment_drills(env=env)
        cleanup_started = True
        finish_smoke(env, cleanup_needed, publish_manifest=True)

        print(SMOKE_SUCCESS)
        return 0
    except (subprocess.CalledProcessError, RuntimeError, OSError) as exc:
        print(f"Compose smoke test failed: {exc}", file=sys.stderr)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            print(exc.stderr, file=sys.stderr)
        return 1
    finally:
        if not cleanup_started:
            finish_smoke(env, cleanup_needed)


def verify_migration_lifecycle(env):
    # Every migration both ways, on an empty scratch database: a downgrade of the real
    # archive would (rightly) refuse once it holds evidence. Only the owner can migrate.
    lifecycle_db = "health_lifecycle"
    compose("exec", "-T", "postgres", "createdb", "-U", "health", lifecycle_db, env=env)
    lifecycle_env = (
        "-e",
        f"DATABASE_URL=postgresql+asyncpg://health:{env['POSTGRES_PASSWORD']}"
        f"@postgres:5432/{lifecycle_db}",
    )
    for command in (("upgrade", "head"), ("downgrade", "base"), ("upgrade", "head")):
        compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            *lifecycle_env,
            "migrate",
            "alembic",
            *command,
            env=env,
        )
    revision = compose(
        "run",
        "--rm",
        "--no-deps",
        "-T",
        *lifecycle_env,
        "migrate",
        "alembic",
        "current",
        env=env,
        capture=True,
    ).stdout
    if EXPECTED_REVISION not in revision:
        raise RuntimeError(f"Expected Alembic revision after lifecycle test; got {revision!r}")
    compose("exec", "-T", "postgres", "dropdb", "-U", "health", lifecycle_db, env=env)
    # The provisioner is rerun by every `up`; rerun it here too against the live archive.
    compose("run", "--rm", "--no-deps", "-T", "provision-app-role", env=env)
    check_app_role(APP_ROLE, env=env)


def verify_started_app(env):
    revision = compose("exec", "-T", "app", "alembic", "current", env=env, capture=True).stdout
    if EXPECTED_REVISION not in revision:
        raise RuntimeError(f"Expected Alembic revision {EXPECTED_REVISION}; got {revision!r}")

    compose(
        "exec",
        "-T",
        "app",
        "python",
        "-c",
        HEALTH_SMOKE_SCRIPT,
        env=env,
    )
    compose("exec", "-T", "app", "healthos", "status", env=env)
    # Check local authoring in the shipped runtime, including its Git executable.
    compose(
        "exec",
        "-T",
        "app",
        "sh",
        "-ec",
        "project=$(mktemp -d); trap 'rm -rf \"$project\"' EXIT; "
        'healthos plugin new example.local "$project/plugin"; '
        'healthos plugin check "$project/plugin"; '
        'healthos plugin share "$project/plugin" --tag v0.1.0',
        env=env,
    )
    compose(
        "exec",
        "-T",
        "app",
        "python",
        "-c",
        UI_SMOKE_SCRIPT,
        env=env,
    )
    app_uid = compose("exec", "-T", "app", "id", "-u", env=env, capture=True).stdout.strip()
    if app_uid != "10001":
        raise RuntimeError(f"Application container has unexpected UID {app_uid!r}")

    check_running_hardening(env=env)
    check_app_role(APP_ROLE, env=env)
    check_host_port_reachable(port=HOST_PORT)
    verify_postgres_lifecycle(env=env)
    check_backup_health(
        {"status": "missing", "last_attempt": None, "last_success_at": None}, env=env
    )


def frozen_tables(env):
    # Freeze the synthetic archive during dump and comparison. All schedulers
    # are disabled; stopping app also excludes startup/HTTP background writes.
    compose("stop", "app", env=env, capture=True)
    tables = set(
        compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "health",
            "-d",
            "health",
            "--tuples-only",
            "--no-align",
            "--set",
            "ON_ERROR_STOP=1",
            "--command",
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' AND table_type='BASE TABLE'",
            env=env,
            capture=True,
        ).stdout.splitlines()
    )

    return tables


def _snapshot_probe(container_id: str, database: str, query: str, env: dict[str, str]) -> str:
    return docker(
        "exec",
        container_id,
        "psql",
        "-XAtw",
        "-U",
        "health",
        "-d",
        database,
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        query,
        env=env,
        capture=True,
    ).stdout


def _snapshot_counts(container_id: str, database: str, env: dict[str, str]) -> list[dict]:
    # Independent queries through the known smoke container. Count physical rows
    # directly, including those in non-public schemas and partition children.
    relations = json.loads(
        _snapshot_probe(
            container_id,
            database,
            "SELECT json_agg(json_build_object('schema', n.nspname, 'name', c.relname, "
            "'kind', c.relkind)) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE c.relkind IN ('r', 'p') AND left(n.nspname, 3) <> 'pg_' "
            "AND n.nspname <> 'information_schema'",
            env,
        )
    )
    for relation in relations:
        schema, name = (relation[key].replace('"', '""') for key in ("schema", "name"))
        relation["rows"] = int(
            _snapshot_probe(
                container_id,
                database,
                f'SELECT count(*) FROM ONLY "{schema}"."{name}"',
                env,
            )
        )
    return sorted(relations, key=lambda row: (row["schema"], row["name"]))


def _read_encrypted_pair(dump: Path, env: dict[str, str]) -> tuple[dict, bytes]:
    if dump.suffix == ".age":
        decrypt = ["age", "--decrypt", "--identity", str(SMOKE_KEY_FILE)]
    else:
        decrypt = [
            "gpg",
            "--batch",
            "--quiet",
            "--pinentry-mode",
            "loopback",
            "--passphrase-file",
            str(SMOKE_KEY_FILE),
            "--decrypt",
        ]
    raw = subprocess.check_output([*decrypt, str(inventory_path(dump))], env=env, timeout=30)
    evidence = read_inventory(io.BytesIO(raw))
    plaintext = subprocess.check_output([*decrypt, str(dump)], env=env, timeout=30)
    if (
        not plaintext.startswith(b"PGDMP")
        or len(plaintext) != evidence["dump_bytes"]
        or hashlib.sha256(plaintext).hexdigest() != evidence["dump_sha256"]
    ):
        raise RuntimeError("Decrypted dump does not match the inventory")
    return evidence, plaintext


def _check_encrypted_inventory(dump: Path, expected: dict, env: dict[str, str]) -> None:
    evidence, _ = _read_encrypted_pair(dump, env)
    if any(evidence[field] != value for field, value in expected.items()):
        raise RuntimeError("Backup inventory differs from the independently queried source")


def _drill_args(dump, install):
    key_flag = "--identity-file" if dump.suffix == ".age" else "--passphrase-file"
    return [
        "drill",
        "--install-dir",
        str(install),
        "--status-dir",
        str(STATUS_DIR),
        "--backup-config",
        str(SMOKE_NO_ENV_FILE),
        "--app-image",
        PROJECT_NAME + "-app:latest",
        key_flag,
        str(SMOKE_KEY_FILE),
    ]


def _drill_command(arguments, env, *, wrapper=None, expected=0):
    entry = ["-m", "scripts.restore_archive"] if wrapper is None else ["-c", wrapper]
    result = subprocess.run(
        [sys.executable, *entry, *arguments],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=900,
        check=False,
    )
    if result.returncode != expected:
        raise RuntimeError(
            f"Recovery drill returned {result.returncode}, expected {expected}: {result.stderr}"
        )
    return result.stdout


def _recovery_objects(env, kind, nonce, role=None):
    if kind == "volume":
        raise ValueError("Volumes must be confirmed through their keeper receipts")
    args = ("--all", "--no-trunc") if kind == "container" else ("--no-trunc",)
    filters = ["--filter", f"label=org.healthos.recovery.nonce={nonce}"]
    if role:
        filters += ["--filter", f"label=org.healthos.recovery.role={role}"]
    return docker(kind, "ls", *args, *filters, "--quiet", env=env, capture=True).stdout.splitlines()


def _inspect_owned(env, kind, identifier):
    return json.loads(docker(kind, "inspect", identifier, env=env, capture=True).stdout)[0]


def _drill_target(env, nonce):
    (identifier,) = _recovery_objects(env, "container", nonce, "postgres")
    (keeper,) = _recovery_objects(env, "container", nonce, "pgdata")
    (helper,) = _recovery_objects(env, "container", nonce, "helper")
    (network,) = _recovery_objects(env, "network", nonce)
    pg, pgdata, credential = (
        _inspect_owned(env, "container", item) for item in (identifier, keeper, helper)
    )
    target_mount, data_mount, helper_mount = (
        next(mount for mount in item["Mounts"] if mount["Type"] == "volume")
        for item in (pg, pgdata, credential)
    )
    if (
        pg["Id"] != identifier
        or target_mount["Name"] != data_mount["Name"]
        or target_mount["Destination"] != "/var/lib/postgresql/data"
        or helper_mount["Destination"] != "/var/lib/healthos/plugin-helper"
        or pg["HostConfig"]["PortBindings"]
        or {endpoint["NetworkID"] for endpoint in pg["NetworkSettings"]["Networks"].values()}
        != {network}
    ):
        raise RuntimeError("Retained target has unexpected mounts, network or published ports")
    if pg["HostConfig"]["LogConfig"]["Type"] != "none":
        raise RuntimeError("Retained target unexpectedly captures private logs")
    return identifier, (data_mount["Name"], helper_mount["Name"])


def _require_drill_removed(env, nonce, volumes=()):
    for kind in ("container", "network"):
        if _recovery_objects(env, kind, nonce):
            raise RuntimeError("Recovery left an owned object behind")
    if volumes:
        existing = docker("volume", "ls", "--quiet", env=env, capture=True).stdout.splitlines()
        if set(volumes).intersection(existing):
            raise RuntimeError("Recovery left an owned volume behind")


def _drill_status(expected, reason=None):
    report = json.loads((STATUS_DIR / "recovery-drill.json").read_text())
    kind = report["kinds"]["backup_restore"]
    if (
        report["schema_version"] != 2
        or kind["last_attempt"]["result"] != expected
        or kind["last_attempt"]["reason"] != reason
        or (STATUS_DIR / "recovery-drill-active.json").exists()
    ):
        raise RuntimeError("Unexpected public recovery evidence")
    return kind


def _drill_database(env, identifier):
    def query(statement):
        return _snapshot_probe(identifier, "health", statement, env).strip()

    coordinates = query(
        "SELECT system_identifier::text, current_database(), oid "
        "FROM pg_catalog.pg_control_system() CROSS JOIN pg_catalog.pg_database "
        "WHERE datname=current_database()"
    ).split("|")
    digests = {}
    for table, sql in compose_plugin_recovery_probe.drill_digest_queries().items():
        rows = query(sql)
        if not rows:
            raise RuntimeError("The smoke needs a seeded row for each content check")
        digests[table] = hashlib.sha256(rows.encode()).hexdigest()
    return identifier, coordinates, _snapshot_counts(identifier, "health", env), digests


def _assert_drill_matches(source, target):
    if (
        source[0] == target[0]
        or source[1][0] == target[1][0]
        or source[1][1] != target[1][1]
        or source[2:] != target[2:]
    ):
        raise RuntimeError("Distinct restored database differs from the frozen source")


def _negative_digest_control(env, source, target):
    identifier = target[0]
    _snapshot_probe(
        identifier,
        "health",
        "UPDATE healthos_plugins.plg_recovery__demo_metrics SET value=value+1",
        env,
    )
    altered = _drill_database(env, identifier)
    if altered[2] != source[2]:
        raise RuntimeError("Same-count mutation control changed the inventory")
    for comparison in (source, altered):
        try:
            _assert_drill_matches(source, comparison)
        except RuntimeError:
            continue
        raise RuntimeError("Drill harness accepted a self-comparison or a same-count mutation")


def verify_cold_drill_against_frozen_source(env, dump, source):
    install = SMOKE_DRILL_DIR / "recovery"
    install.mkdir(parents=True, mode=0o700)
    cli = [*_drill_args(dump, install), "--expect-source-system-identifier", source[1][0]]
    output = _drill_command([*cli, "--keep", "--", str(dump)], env)
    match = re.search(r"--attempt ([0-9a-f]{32})$", output, re.MULTILINE)
    if match is None:
        raise RuntimeError("Retained drill did not print a cleanup command")
    nonce = match[1]
    volumes = ()
    try:
        identifier, volumes = _drill_target(env, nonce)
        if (
            _snapshot_probe(identifier, "health", "SHOW listen_addresses", env).strip()
            != "127.0.0.1"
        ):
            raise RuntimeError("The recovered database listens outside its own loopback")
        target = _drill_database(env, identifier)
        _assert_drill_matches(source, target)
        _prepare_cli_mismatches(env, dump, install, identifier)
        _negative_digest_control(env, source, target)
        passed = _drill_status("passed")["last_passed_at"]
    finally:
        _drill_command(["cleanup", "--install-dir", str(install), "--attempt", nonce], env)
    _require_drill_removed(env, nonce, volumes)
    verify_drill_ownership_and_interruption(env, dump, install, passed)
    print("The retained recovery drill independently matched the frozen source.")


DRILL_FAULT_CODE = """
import json
import os
import signal
import sys
from contextlib import contextmanager
from scripts import restore_archive as cli

fault, nonce, *args = sys.argv[1:]
original_nonce = cli.secrets.token_hex
cli.secrets.token_hex = lambda n: nonce if n == 16 else original_nonce(n)

def stop_now():
    os.kill(os.getpid(), signal.SIGTERM if fault == 'signal' else signal.SIGKILL)

accept = cli.Attempt.accept
def receipt(self, engine, role, identifier):
    if fault in ('keeper', 'signal') and role == 'pgdata':
        print(identifier, flush=True)
        stop_now()
    return accept(self, engine, role, identifier)
cli.Attempt.accept = receipt

load = cli.Target.restore
def restore(self, *args):
    load(self, *args)
    print(json.dumps([self.attempt.get('pgdata').volume, self.attempt.get('helper').volume]),
          flush=True)
    stop_now()
if fault == 'load':
    cli.Target.restore = restore

run_job = cli.Target.job
def damage_guard(self, job, **kwargs):
    output = run_job(self, job, **kwargs)
    if job.role == 'role':
        self.sql('ALTER TABLE public.raw_health_data DISABLE TRIGGER raw_health_data_no_delete')
    return output
if fault == 'guard':
    cli.Target.job = damage_guard

engine_context = cli.docker_engine
@contextmanager
def different_engine(root):
    with engine_context(root) as engine:
        engine.id = 'synthetic-different-engine'
        yield engine
if fault == 'engine':
    cli.docker_engine = different_engine

reserve = cli.Target.reserve
def racing_reserve(self):
    winner = self.engine.run(
        'container', 'create', '--name', self.plan.name('reservation'),
        '--network', 'none', '--entrypoint', '/bin/false', self.plan.app_image,
    )
    print(winner.decode().strip(), flush=True)
    reserve(self)
if fault == 'race':
    cli.Target.reserve = racing_reserve

sys.exit(cli.main(args))
"""


def _fault_drill(fault, nonce, cli, env, expected):
    return _drill_command([fault, nonce, *cli], env, wrapper=DRILL_FAULT_CODE, expected=expected)


def _collision_resource(kind, name, project, env):
    label = ("--label", "com.docker.compose.project=" + project)
    if kind == "container":
        args = (
            "--name",
            name,
            "--network",
            "none",
            "--entrypoint",
            "/bin/sh",
            PROJECT_NAME + "-app:latest",
            "-ec",
            "printf smoke-marker > /tmp/marker",
        )
        identifier = docker(kind, "create", *label, *args, env=env, capture=True).stdout.strip()
        docker(kind, "start", "-a", identifier, env=env, capture=True)
        return identifier
    args = (*label, name) if kind == "network" else (name,)
    return docker(kind, "create", *args, env=env, capture=True).stdout.strip()


def _verify_collision(kind, cli, env):
    nonce = secrets.token_hex(16)
    project = "healthos-drill-" + nonce
    # The unattached volume is unlabelled. The other resources are visible by project only.
    name = project + ("-pgdata" if kind == "volume" else "-foreign")
    identifier = _collision_resource(kind, name, project, env)
    try:
        before = _inspect_owned(env, kind, identifier)
        status_before = (STATUS_DIR / "recovery-drill.json").read_bytes()
        _fault_drill("occupied", nonce, cli, env, 2)
        after = _inspect_owned(env, kind, identifier)
        if before != after or status_before != (STATUS_DIR / "recovery-drill.json").read_bytes():
            raise RuntimeError("Preflight changed a foreign resource or public status")
        if kind == "container":
            marker = subprocess.run(
                [DOCKER_COMMAND, "cp", identifier + ":/tmp/marker", "-"],
                cwd=ROOT,
                env=env,
                check=True,
                capture_output=True,
                timeout=30,
            ).stdout
            if b"smoke-marker" not in marker:
                raise RuntimeError("The stopped sentinel's data marker did not survive")
    finally:
        docker(kind, "rm", identifier, env=env, capture=True)


def _verify_interrupted_drill(fault, cli, env, previous_pass):
    nonce = secrets.token_hex(16)
    exit_code = 1 if fault == "signal" else -int(signal.SIGKILL)
    output = _fault_drill(fault, nonce, cli, env, exit_code).strip()
    if fault == "load":
        volumes = json.loads(output)
    elif fault == "keeper":
        keeper = _inspect_owned(env, "container", output)
        volumes = [keeper["Mounts"][0]["Name"]]
    else:
        volumes = []
    if fault != "signal":
        if not (STATUS_DIR / "recovery-drill-active.json").is_file():
            raise RuntimeError("Interrupted drill lost the unfinished marker")
        # A missing replacement input proves reconciliation runs before selection.
        _drill_command([*cli[:-2], "--", "missing.dump"], env, expected=1)
    if _drill_status("failed", "interrupted")["last_passed_at"] != previous_pass:
        raise RuntimeError("Interruption overwrote the last verified pass")
    _require_drill_removed(env, nonce, volumes)


def _verify_recovery_refuses_foreign_replacement(env, cli, previous_pass):
    nonce = secrets.token_hex(16)
    output = _fault_drill("keeper", nonce, cli, env, -int(signal.SIGKILL)).strip()
    keeper = _inspect_owned(env, "container", output)
    volume = keeper["Mounts"][0]["Name"]
    (reservation,) = _recovery_objects(env, "container", nonce, "reservation")
    name = "healthos-drill-" + nonce + "-recovery-reservation"
    replacement_cli = [*cli[:-2], "--", "missing.dump"]
    _fault_drill("engine", nonce, replacement_cli, env, 1)
    if _inspect_owned(env, "container", output)["Id"] != keeper["Id"]:
        raise RuntimeError("The different-engine refusal changed a keeper")
    _drill_status("failed", "cleanup_failed")

    docker("container", "rename", reservation, name + "-moved", env=env)
    foreign = None
    try:
        foreign = _collision_resource("container", name, "synthetic-foreign", env)
        _drill_command(replacement_cli, env, expected=1)
        if _inspect_owned(env, "container", foreign)["Id"] != foreign:
            raise RuntimeError("Recovery removed a foreign replacement")
        _drill_status("failed", "cleanup_failed")
    finally:
        if foreign:
            docker("container", "rm", foreign, env=env, capture=True)
        docker("container", "rename", reservation, name, env=env)
        _drill_command(replacement_cli, env, expected=1)
    if _drill_status("failed", "interrupted")["last_passed_at"] != previous_pass:
        raise RuntimeError("Cleanup conflict overwrote the last verified pass")
    _require_drill_removed(env, nonce, [volume])


def verify_drill_missing_and_invalid_inventory(env, dump, install, previous_pass):
    alternate = install / ("legacy" + (".dump.age" if dump.suffix == ".age" else ".dump.gpg"))
    os.link(dump, alternate)
    sidecar = inventory_path(alternate)
    cli = [*_drill_args(alternate, install), "--", str(alternate)]
    try:
        _drill_command(cli, env, expected=3)
        if (
            verify_drill_health(env, result="restored_unverified", reason="inventory_missing")[
                "last_passed_at"
            ]
            != previous_pass
        ):
            raise RuntimeError("A successful legacy restore advanced the verified pass")
        sidecar.write_bytes(b"synthetic unreadable ciphertext")
        _drill_command(cli, env, expected=1)
        if (
            verify_drill_health(env, result="failed", reason="inventory_invalid")["last_passed_at"]
            != previous_pass
        ):
            raise RuntimeError("An invalid inventory advanced the verified pass")
    finally:
        sidecar.unlink(missing_ok=True)
        alternate.unlink()


def verify_drill_ownership_and_interruption(env, dump, install, previous_pass):
    cli = [*_drill_args(dump, install), "--", str(dump)]
    for kind in ("container", "volume", "network"):
        _verify_collision(kind, cli, env)
    nonce = secrets.token_hex(16)
    identifier = _fault_drill("race", nonce, cli, env, 1).strip()
    try:
        obj = _inspect_owned(env, "container", identifier)
        # A Compose-built image carries Compose's own labels into every container made
        # from it; the competitor must carry exactly those and none of the drill's.
        image_labels = _inspect_owned(env, "image", obj["Image"])["Config"]["Labels"] or {}
        if obj["Id"] != identifier or (obj["Config"]["Labels"] or {}) != image_labels:
            raise RuntimeError("Recovery adopted the competing reservation")
        _drill_status("failed", "target_changed")
    finally:
        docker("container", "rm", identifier, env=env, capture=True)
    for fault in ("keeper", "load", "signal"):
        _verify_interrupted_drill(fault, cli, env, previous_pass)
    _verify_recovery_refuses_foreign_replacement(env, cli, previous_pass)
    nonce = secrets.token_hex(16)
    _fault_drill("guard", nonce, cli, env, 1)
    _drill_status("failed", "verify_failed")
    _require_drill_removed(env, nonce)
    print("Recovery ownership checked through collisions, the create/receipt window and signals.")


def verify_drill_health(env, *, result="passed", reason=None):
    kind = _drill_status(result, reason)
    reasons = {
        "failed": ["recovery_drill_failed"],
        "restored_unverified": ["recovery_drill_unverified"],
    }
    code = "\n".join(
        [
            "import json, os, time, urllib.request",
            "headers = {'Authorization': 'Bearer ' + os.environ['APP_UI_TOKEN']}",
            f"expected = json.loads({json.dumps(kind)!r})",
            "for path in ('/health', '/api/status'):",
            "    req = urllib.request.Request('http://127.0.0.1:8000' + path, headers=headers)",
            "    for _ in range(30):",
            "        data = json.load(urllib.request.urlopen(req, timeout=5))",
            "        kind = data['recovery_drill']['kinds'].get('backup_restore')",
            "        reasons = [r for r in data['reasons'] if r.startswith('recovery_drill_')]",
            f"        if kind == expected and reasons == {reasons.get(result, [])!r}:",
            "            break",
            "        time.sleep(1)",
            "    else:",
            "        raise RuntimeError('Unexpected recovery evidence in ' + path)",
        ]
    )
    compose("exec", "-T", "app", "python", "-c", code, env=env)
    return kind


# Observe the real CLI at the ownership boundary before it removes its own resources.
DRILL_AUDIT_CODE = """
import json
import os
import runpy
import sys
from scripts.recovery_resources import Attempt

cleanup = Attempt.cleanup
def observe(self, engine):
    print('Drill receipts: ' + json.dumps({
        'nonce': self.plan.nonce,
        'roles': list(self.receipts),
        'volumes': [receipt.volume for receipt in self.receipts.values()
                    if receipt is not None and receipt.volume is not None],
        'target': self.target_identity,
    }), flush=True)
    cleanup(self, engine)
Attempt.cleanup = observe
if 'HEALTHOS_SMOKE_DRILL_OPTIONS' in os.environ:
    assert sys.argv[1:4] == ['-m', 'scripts.restore_archive', 'drill']
    sys.argv[1:3] = []
    sys.argv[2:2] = json.loads(os.environ.pop('HEALTHOS_SMOKE_DRILL_OPTIONS'))
runpy.run_module('scripts.restore_archive', run_name='__main__')
"""


def _drill_receipts(output):
    (line,) = [line for line in output.splitlines() if line.startswith("Drill receipts: ")]
    return json.loads(line.removeprefix("Drill receipts: "))


def _encrypt_drill_fixture(data, output, env):
    if output.suffix == ".age":
        recipient = subprocess.check_output(
            ["age-keygen", "-y", str(SMOKE_KEY_FILE)], env=env, text=True, timeout=30
        ).strip()
        encrypt = ["age", "--recipient", recipient]
    else:
        encrypt = [
            "gpg",
            "--batch",
            "--quiet",
            "--pinentry-mode",
            "loopback",
            "--passphrase-file",
            str(SMOKE_KEY_FILE),
            "--symmetric",
        ]
    subprocess.run([*encrypt, "--output", str(output)], input=data, env=env, check=True, timeout=30)


def _dump_drill_variant(env, target, options):
    raw = subprocess.check_output(
        [
            DOCKER_COMMAND,
            "exec",
            target,
            "pg_dump",
            "-U",
            "health",
            "-d",
            "health",
            "--format=custom",
            *options,
        ],
        cwd=ROOT,
        env=env,
        timeout=30,
    )
    if not raw.startswith(b"PGDMP"):
        raise RuntimeError("The altered PostgreSQL archive is invalid")
    return raw


def _prepare_cli_mismatches(env, dump, install, target):
    evidence, _ = _read_encrypted_pair(dump, env)
    variants = {
        "missing-table": ("--exclude-table=public.manual_measurements",),
        "count-mismatch": ("--exclude-table-data=public.manual_measurements",),
        "wrong-migration-head": (),
    }
    for label, options in variants.items():
        if label == "wrong-migration-head":
            _snapshot_probe(
                target,
                "health",
                "UPDATE public.alembic_version SET version_num='synthetic_wrong_head'",
                env,
            )
        raw = _dump_drill_variant(env, target, options)
        digest = hashlib.sha256(raw).hexdigest()
        if digest == evidence["dump_sha256"]:
            raise RuntimeError("The altered PostgreSQL archive is identical to the original")
        alternate = install / (label + ".dump" + dump.suffix)
        paired = evidence | {"dump_sha256": digest, "dump_bytes": len(raw)}
        _encrypt_drill_fixture(raw, alternate, env)
        _encrypt_drill_fixture(json.dumps(paired).encode(), inventory_path(alternate), env)
    unpaired = install / ("other.dump" + dump.suffix)
    shutil.copyfile(install / ("missing-table.dump" + dump.suffix), unpaired)
    shutil.copyfile(inventory_path(dump), inventory_path(unpaired))


def _verify_cli_mismatch(env, alternate, cli, evidence, *, loaded):
    output = _drill_command([*cli, "--", str(alternate)], env, wrapper=DRILL_AUDIT_CODE, expected=1)
    receipt = _drill_receipts(output)
    if {"release", "migrate"}.intersection(receipt["roles"]) or bool(receipt["target"]) != loaded:
        raise RuntimeError(f"Recovery reached the wrong stage for {alternate.name}")
    if loaded and receipt["target"][0] == evidence["source_system_identifier"]:
        raise RuntimeError("Semantic negative reached the source database")
    _require_drill_removed(env, receipt["nonce"], receipt["volumes"])
    return verify_drill_health(env, result="failed", reason="inventory_invalid")["last_passed_at"]


def verify_cli_inventory_mismatches(env, dump, install, previous_pass):
    evidence, _ = _read_encrypted_pair(dump, env)
    cli = [
        *_drill_args(dump, install),
        "--expect-source-system-identifier",
        evidence["source_system_identifier"],
    ]
    for label in ("missing-table", "count-mismatch", "wrong-migration-head", "other"):
        alternate = install / (label + ".dump" + dump.suffix)
        passed = _verify_cli_mismatch(env, alternate, cli, evidence, loaded=label != "other")
        if passed != previous_pass:
            raise RuntimeError(f"The {label} case advanced the verified pass")


def verify_default_make_drill(env, dump, install):
    # Supply the smoke's disposable installation and image to the real Make CLI invocation.
    binary = install / "python3"
    binary.write_text(
        f"#!{sys.executable}\nimport os, sys\nsys.path.insert(0, os.getcwd())\n{DRILL_AUDIT_CODE}",
        encoding="utf-8",
    )
    binary.chmod(0o700)
    cli = _drill_args(dump, install)[1:-2]
    key_setting = "BACKUP_AGE_IDENTITY" if dump.suffix == ".age" else "BACKUP_KEY_FILE"
    env = {
        **env,
        "PATH": str(install) + os.pathsep + env["PATH"],
        "HEALTHOS_SMOKE_DRILL_OPTIONS": json.dumps(cli),
        "HEALTHOS_RESTORE_FILE": str(dump),
        "BACKUP_AGE_IDENTITY": "",
        "BACKUP_KEY_FILE": "",
        key_setting: str(SMOKE_KEY_FILE),
    }
    output = subprocess.check_output(
        ["make", "--no-print-directory", "restore-drill"], cwd=ROOT, env=env, text=True, timeout=900
    )
    receipt = _drill_receipts(output)
    volumes = receipt["volumes"]
    if len(set(volumes)) != 2 or f"Attempt / Girişim: {receipt['nonce']}" not in output:
        raise RuntimeError("Default drill did not identify its attempt and both keeper volumes")
    _require_drill_removed(env, receipt["nonce"], volumes)


# The smoke prepares a synthetic installer selection and tags its already-built release image.
# The recovery command itself runs without build, pull or a live project's settings.
class ColdSmoke:
    def __init__(self, install, env, source_image):
        self.install = install
        self.project = "healthos-cold-smoke-" + secrets.token_hex(8)
        self.image = self.project + "-app:latest"
        self.owner = secrets.token_hex(32)
        self.runtime = secrets.token_hex(32)
        self.token = secrets.token_hex(32)
        self.env = env
        self.source_image = source_image
        self.extra_volumes = {}
        self.baseline_volumes = set()
        self.owned_volumes = {}
        host = env.get("DOCKER_HOST", "")
        self.endpoint = (
            ["--docker-host", host]
            if host.startswith("unix://") and not env.get("DOCKER_CONTEXT")
            else [
                "--docker-context",
                docker("context", "show", env=env, capture=True).stdout.strip(),
            ]
        )

    @property
    def base(self):
        return self.install / "docker-compose.yml"

    @property
    def selection(self):
        return [
            "--install-dir",
            str(self.install),
            "--project",
            self.project,
            *self.endpoint,
        ]

    def write_env(self, files):
        values = {
            "COMPOSE_FILE": ":".join(map(str, files)),
            "COMPOSE_PROJECT_NAME": self.project,
            "COMPOSE_PATH_SEPARATOR": ":",
            "POSTGRES_PASSWORD": self.owner,
            "POSTGRES_APP_USER": APP_ROLE,
            "POSTGRES_APP_PASSWORD": self.runtime,
            "APP_UI_TOKEN": self.token,
            "APP_PORT": self.port,
            "HEALTHOS_SOURCES": "none",
        }
        (self.install / ".env").write_text(
            "".join(f"{key}={value}\n" for key, value in values.items())
        )
        (self.install / ".env").chmod(0o600)

    def prepare(self):
        self.port = free_port()
        self.baseline_volumes = set(
            docker("volume", "ls", "--quiet", env=self.env, capture=True).stdout.splitlines()
        )
        self.install.mkdir(mode=0o700)
        shutil.copyfile(ROOT / "docker-compose.yml", self.base)
        self.write_env([self.base])
        docker("image", "tag", self.source_image, self.image, env=self.env, capture=True)

    def argv(self, dump, key):
        return [
            "into-empty",
            *self.selection,
            "--identity-file" if dump.suffix == ".age" else "--passphrase-file",
            str(key),
            "--",
            str(dump),
        ]

    def compose(self, *args):
        env = self.deployment_env()
        try:
            return docker(
                "compose",
                "--project-directory",
                str(self.install),
                "--project-name",
                self.project,
                *args,
                env=env,
                capture=True,
            ).stdout
        finally:
            if args[0] in ("up", "run"):
                self.record_compose_volumes()

    def deployment_env(self):
        # Shell selectors and source credentials must not override the cold installer file.
        preserved = (
            "HOME",
            "PATH",
            "DOCKER_HOST",
            "DOCKER_CONTEXT",
            "DOCKER_CONFIG",
            "GNUPGHOME",
            "BACKUP_AGE_IDENTITY",
            "BACKUP_KEY_FILE",
        )
        return {key: self.env[key] for key in preserved if key in self.env} | {
            "COMPOSE_ENV_FILES": str(self.install / ".env")
        }

    def project_resources(self, kind):
        command = ("--all", "--no-trunc") if kind == "container" else ()
        return docker(
            kind,
            "ls",
            *command,
            "--filter",
            f"label=com.docker.compose.project={self.project}",
            "--quiet",
            env=self.env,
            capture=True,
        ).stdout.splitlines()

    def staged(self):
        for identifier in self.project_resources("container"):
            info = _inspect_owned(self.env, "container", identifier)
            if info["Config"]["Labels"].get("org.healthos.recovery.role") == "postgres":
                return info
        raise RuntimeError("The cold command did not start its staged database")

    def state(self):
        from scripts.recovery_resources import state_root

        return state_root(self.install.resolve()) / ("cold-" + self.project)

    def receipt(self):
        return json.loads((self.state() / "handoff.json").read_text())

    def handoff(self, *args, expected=0, **selectors):
        env = {
            key: value
            for key, value in self.env.items()
            if not key.startswith(("COMPOSE_", "DOCKER_", "BUILDX_"))
        }
        return _drill_command(
            ["check-handoff", *self.selection, *args], env | selectors, expected=expected
        )

    def open_postgres(self):
        receipt = self.receipt()
        self.write_env(receipt["files"])
        backup_config = self.install / "example-backup.conf"
        backup_config.write_text(
            f"COMPOSE_PROJECT_NAME={self.project}\nCOMPOSE_FILE={':'.join(receipt['files'])}\n"
        )
        backup_config.chmod(0o600)
        checks = ["--backup-config", str(backup_config)]
        self.handoff(*checks)
        self.handoff("--action", "start-postgres", expected=2, COMPOSE_ENV_FILES="/unused/stale")
        try:
            self.handoff("--action", "start-postgres")
        finally:
            self.record_compose_volumes()
        identifier = self.compose("ps", "--quiet", "postgres").strip()
        self.handoff(*checks, "--running")
        return identifier

    def record_volume(self, name, identity=None, *, compose_key=None):
        if name in self.baseline_volumes:
            return
        result = docker("volume", "inspect", name, env=self.env, capture=True, check=False)
        if result.returncode:
            return
        current = json.loads(result.stdout)[0]
        labels = current.get("Labels") or {}
        if compose_key and labels.get("com.docker.compose.volume") != compose_key:
            return
        if identity is None or all(current[key] == value for key, value in identity.items()):
            self.owned_volumes.setdefault(name, current)

    def record_compose_volumes(self):
        prefix = self.project + "_"
        for name in self.project_resources("volume"):
            key = name.removeprefix(prefix)
            if name.startswith(prefix) and key in (
                "plugin_code",
                "plugin_state",
                "plugin_secrets",
                "plugin_socket",
                "postgres_data",
                "plugin_credential",
                "caddy_data",
                "caddy_config",
            ):
                self.record_volume(name, compose_key=key)

    def record_volumes(self):
        if (self.state() / "handoff.json").is_file():
            for item in self.receipt()["storage"].values():
                self.record_volume(item["Name"], item)
        plugins = self.state() / "plugin-storage.json"
        if plugins.is_file():
            for item in json.loads(plugins.read_text())["storage"].values():
                self.record_volume(item["Name"], item)
        # A failed restore can retain both keepers before the handoff receipt is published.
        for path in (self.state() / "attempts").glob("*.json"):
            receipts = json.loads(path.read_text())["receipts"]
            for role in ("pgdata", "helper"):
                if (item := receipts.get(role)) and item["volume"]:
                    self.record_volume(item["volume"])

    def cleanup(self):
        self.record_volumes()
        for identifier in self.project_resources("container"):
            docker("container", "rm", "--force", identifier, env=self.env, capture=True)
        for identifier in self.project_resources("network"):
            docker("network", "rm", identifier, env=self.env, capture=True)
        for name, identity in self.owned_volumes.items():
            result = docker("volume", "inspect", name, env=self.env, capture=True, check=False)
            if not result.returncode and json.loads(result.stdout)[0] == identity:
                docker("volume", "rm", name, env=self.env, capture=True)
        docker("image", "rm", self.image, env=self.env, capture=True)
        if self.state().is_dir():
            shutil.rmtree(self.state())
        try:
            self.state().parent.rmdir()
        except (FileNotFoundError, OSError):
            pass


COLD_PAUSE = """
import sys
import time
from pathlib import Path
from scripts import restore_archive as cli

directory = Path(sys.argv.pop(1))
original_spool = cli.spool_dump
original_job = cli.Target.job

def hold(*args):
    (directory / "decrypt-paused").touch()
    deadline = time.monotonic() + 120
    while not (directory / "decrypt-resume").exists():
        if time.monotonic() > deadline:
            raise TimeoutError("cold smoke barrier")
        time.sleep(0.1)
    return original_spool(*args)

def observe(self, job, **kwargs):
    if job.role not in ("disk", "reservation"):
        identifier = self.check()
        identity = self.sql(cli.PHYSICAL_SQL).strip()
        with (directory / "job-identities").open("a") as out:
            print(job.role, identifier, identity, sep="|", file=out)
    return original_job(self, job, **kwargs)

cli.spool_dump = hold
cli.Target.job = observe
raise SystemExit(cli.main())
"""


def _verify_cold_exclusion(target, pg):
    import psycopg

    network, endpoint = next(iter(pg["NetworkSettings"]["Networks"].items()))
    if pg["HostConfig"]["PortBindings"]:
        raise RuntimeError("Cold PostgreSQL published a port")
    env = {**target.env, "PGPASSWORD": target.owner, "PGCONNECT_TIMEOUT": "3"}
    probe = docker(
        "run",
        "--rm",
        "--network",
        network,
        "--env",
        "PGPASSWORD",
        "--env",
        "PGCONNECT_TIMEOUT",
        pg["Image"],
        "psql",
        "-XAtw",
        "-h",
        endpoint["IPAddress"],
        "-U",
        "health",
        "-d",
        "health",
        "-c",
        "BEGIN; CREATE TABLE public.cold_cannot_write(value int); ROLLBACK;",
        env=env,
        capture=True,
        check=False,
    )
    if probe.returncode != 2 or "connection" not in probe.stderr.lower():
        raise RuntimeError("Recovery network admitted a second PostgreSQL client")
    try:
        with psycopg.connect(
            host=endpoint["IPAddress"],
            user="health",
            password=target.owner,
            dbname="health",
            port=5432,
            connect_timeout=3,
        ) as connection:
            connection.execute("SELECT 1")
    except psycopg.OperationalError as exc:
        if exc.sqlstate is not None:
            raise RuntimeError(
                "Cold server reached PostgreSQL authentication from the host"
            ) from exc
    else:
        raise RuntimeError("Cold PostgreSQL admitted the host client")


def _run_paused_cold(target, dump, source):
    argv = target.argv(dump, SMOKE_KEY_FILE)
    with subprocess.Popen(
        [sys.executable, "-c", COLD_PAUSE, str(target.install), *argv],
        cwd=ROOT,
        env=target.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            deadline = time.monotonic() + 120
            while not (target.install / "decrypt-paused").exists():
                if process.poll() is not None or time.monotonic() >= deadline:
                    _, errors = process.communicate(timeout=5)
                    raise RuntimeError(f"Cold smoke did not reach its decrypt barrier: {errors}")
                time.sleep(0.1)
            pg = target.staged()
            _verify_cold_exclusion(target, pg)
            _drill_command(argv, target.env, expected=2)
            _verify_competing_cold(target, argv)
            _snapshot_probe(
                source[0],
                "health",
                "BEGIN; CREATE TABLE public.cold_writer_probe(i int); ROLLBACK;",
                target.env,
            )
            if _drill_database(target.env, source[0]) != source:
                raise RuntimeError("Cold isolation changed the original database")
            (target.install / "decrypt-resume").touch()
            output, errors = process.communicate(timeout=300)
            if process.returncode:
                raise RuntimeError(f"Cold restore did not reach handoff: {errors}")
        finally:
            if process.poll() is None:
                process.terminate()
                process.communicate(timeout=90)
    receipt = target.receipt()
    if "Content evidence / İçerik kanıtı: verified" not in output or (
        receipt["content"] != "verified" or receipt["plugin"] != "pending"
    ):
        raise RuntimeError("Cold result omitted its verified or pending outcomes")
    jobs = (target.install / "job-identities").read_text().splitlines()
    expected = "|".join([pg["Id"], *receipt["target"], "127.0.0.1"])
    if [job.partition("|")[0] for job in jobs] != [
        "release",
        "role-check",
        "migrate",
        "role",
        "verify",
    ] or any(job.partition("|")[2] != expected for job in jobs):
        raise RuntimeError("A privileged stage did not stay bound to the staged database")


def _verify_competing_cold(target, argv):
    # A separate installation directory exercises daemon occupancy without the original lock.
    install = target.install / f"competing-{secrets.token_hex(4)}"
    install.mkdir(mode=0o700)
    shutil.copyfile(target.base, install / target.base.name)
    dotenv = (target.install / ".env").read_text().replace(str(target.base), target.base.name)
    (install / ".env").write_text(dotenv)
    (install / ".env").chmod(0o600)
    other = list(argv)
    other[other.index("--install-dir") + 1] = str(install)
    _drill_command(other, target.env, expected=2)


def _verify_cold_plugins(target, dump, fixture, identifier):
    expected, digests, secret = fixture
    env = target.deployment_env()
    args = (
        "--action",
        "restore-plugins",
        "--identity-file" if dump.suffix == ".age" else "--passphrase-file",
        str(SMOKE_KEY_FILE),
    )
    companion = dump.with_name(f"plugins-{dump.name}.tar{dump.suffix}")
    frozen = _drill_database(env, identifier)
    for path in (dump, companion):
        original = path.with_suffix(".original")
        path.rename(original)
        try:
            path.write_bytes(b"synthetic mismatched backup")
            target.handoff(*args, expected=2)
            if _drill_database(env, identifier) != frozen:
                raise RuntimeError("Rejected plugin input changed the reopened archive")
        finally:
            original.replace(path)
    target.handoff(*args)
    plugins = target.state() / "recovery.plugins.yml"
    target.extra_volumes = {
        key: item["name"] for key, item in json.loads(plugins.read_text())["volumes"].items()
    }
    compose_plugin_recovery_probe.verify_restored_files(
        env, target.project, target.extra_volumes, digests, secret
    )

    def query(db, sql):
        return _snapshot_probe(identifier, db, sql, env).strip()

    compose_plugin_recovery_probe.verify_restored_projection(query, expected, target="health")
    files = [Path(path) for path in target.receipt()["files"]]
    target.write_env([*files, plugins])
    target.handoff("--running")
    unsafe = target.install / "docker-compose.map.yml"
    unsafe.write_text("services:\n  provision-app-role:\n    command: [false]\n")
    target.write_env([*files, plugins, unsafe])
    target.handoff("--action", "start-writers", expected=2)
    target.write_env([*files, plugins])
    model = json.loads(target.compose("config", "--format", "json"))
    expected_storage = {
        key: value["Name"] for key, value in target.receipt()["storage"].items()
    } | target.extra_volumes
    if any(model["volumes"][key].get("name") != value for key, value in expected_storage.items()):
        raise RuntimeError("Plugin handoff changed the cold storage bindings")
    _cold_replacement_backup(target, dump, frozen)
    target.compose(
        "up", "--no-start", "--no-deps", "--no-build", "--pull", "never", "app", "plugin-migrations"
    )
    _check_cold_plugin_mounts(target, expected_storage)


def _cold_replacement_backup(target, dump, frozen):
    scripts = target.install / "scripts"
    scripts.mkdir()
    for name in (
        "backup.sh",
        "backup_env.sh",
        "backup_files.py",
        "write_backup_status.py",
        "plugin_volume_backup.py",
    ):
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)
    config = target.install / "example-backup.conf"
    files = [*target.receipt()["files"], str(target.state() / "recovery.plugins.yml")]
    config.write_text(
        f"COMPOSE_PROJECT_NAME={target.project}\nCOMPOSE_FILE={':'.join(files)}\n"
        f"BACKUP_KEY_FILE='{SMOKE_KEY_FILE}'\nBACKUP_MIN_FREE_MB=64\n"
    )
    try:
        output = target.handoff(
            "--action",
            "backup",
            "--backup-config",
            str(config),
            "--identity-file" if dump.suffix == ".age" else "--passphrase-file",
            str(SMOKE_KEY_FILE),
        )
    finally:
        target.record_compose_volumes()
    replacement = Path(output.strip())
    _check_encrypted_inventory(
        replacement,
        {"source_system_identifier": frozen[1][0]},
        target.env,
    )
    companion = replacement.with_name(f"plugins-{replacement.name}.tar{replacement.suffix}")
    if not companion.stat().st_size:
        raise RuntimeError("Quiescent replacement backup omitted the private plugin volumes")


def _check_cold_plugin_mounts(target, storage):
    for service, keys in (
        ("app", ("plugin_code", "plugin_state", "plugin_secrets")),
        ("plugin-migrations", ("plugin_code", "plugin_credential")),
    ):
        identifier = target.compose("ps", "--all", "--quiet", service).strip()
        inspected = _inspect_owned(target.env, "container", identifier)
        bindings = {mount["Destination"]: mount.get("Name") for mount in inspected["Mounts"]}
        if inspected["State"]["Status"] != "created":
            raise RuntimeError("A writer started before the cold plugin checks finished")
        for key in keys:
            path = (
                "/var/lib/healthos/plugin-helper"
                if key == "plugin_credential"
                else "/var/lib/healthos/plugins/" + key.removeprefix("plugin_")
            )
            if bindings.get(path) != storage[key]:
                raise RuntimeError("Cold plugin container has an unexpected mount")


def _cold_unsafe_override(target, dump, source):
    before = _inspect_owned(target.env, "container", source[0])
    argv = target.argv(dump, SMOKE_KEY_FILE)
    override = target.install / "unsafe.yml"
    address = next(iter(before["NetworkSettings"]["Networks"].values()))["IPAddress"]
    override.write_text(
        "services:\n  migrate:\n    environment:\n"
        f"      DATABASE_URL: postgresql+asyncpg://health@{address}:5432/health\n"
    )
    _drill_command(
        [
            *argv[:-2],
            "--compose-file",
            str(target.base),
            "--compose-file",
            str(override),
            *argv[-2:],
        ],
        target.env,
        expected=2,
    )
    if target.project_resources("container") or target.state().exists():
        raise RuntimeError("Unsafe explicit configuration mutated the cold target")
    after = _inspect_owned(target.env, "container", source[0])
    if (
        before["State"]["StartedAt"] != after["State"]["StartedAt"]
        or _drill_database(target.env, source[0]) != source
    ):
        raise RuntimeError("Unsafe explicit configuration changed the source")


def _cold_admission_conflicts(target, dump):
    argv = target.argv(dump, SMOKE_KEY_FILE)
    bundled = target.base.read_bytes()
    target.base.write_bytes(bundled + b"\n# synthetic local modification\n")
    try:
        _drill_command(argv, target.env, expected=2)
    finally:
        target.base.write_bytes(bundled)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", int(target.port)))
        listener.listen()
        _drill_command(argv, target.env, expected=2)
    foreign = docker(
        "container",
        "create",
        "--label",
        "com.docker.compose.project=foreign-cold-fixture",
        "--label",
        f"com.docker.compose.project.working_dir={target.install}",
        target.image,
        "/bin/false",
        env=target.env,
        capture=True,
    ).stdout.strip()
    try:
        before = _inspect_owned(target.env, "container", foreign)
        _drill_command(argv, target.env, expected=2)
        if _inspect_owned(target.env, "container", foreign) != before:
            raise RuntimeError("Cold admission changed the foreign deployment")
    finally:
        docker("container", "rm", foreign, env=target.env, capture=True)
    if target.project_resources("container") or target.state().exists():
        raise RuntimeError("Rejected admission left cold resources")


def verify_new_machine_restore(env, dump, fixture):
    identifier = compose("ps", "--quiet", "postgres", env=env, capture=True).stdout.strip()
    source = _drill_database(env, identifier)
    evidence_path = STATUS_DIR / "recovery-drill.json"
    drill_evidence = evidence_path.read_bytes()
    compose("--profile", "webhook", "pull", "caddy", env=env, capture=True)
    with tempfile.TemporaryDirectory(prefix="cold-", dir=SMOKE_DRILL_DIR) as directory:
        target = ColdSmoke(Path(directory) / "install", env, PROJECT_NAME + "-app:latest")
        target.prepare()
        try:
            selected = Path(directory) / dump.name
            companion = dump.with_name(f"plugins-{dump.name}.tar{dump.suffix}")
            for path in (dump, inventory_path(dump), companion):
                shutil.copyfile(path, selected.parent / path.name)
            dump = selected
            _cold_unsafe_override(target, dump, source)
            _cold_admission_conflicts(target, dump)
            _run_paused_cold(target, dump, source)
            _verify_competing_cold(target, target.argv(dump, SMOKE_KEY_FILE))
            reopened = target.open_postgres()
            _assert_drill_matches(source, _drill_database(env, reopened))
            if target.receipt()["source"] != source[1][:2]:
                raise RuntimeError("Cold receipt does not identify the selected source")
            if (
                evidence_path.read_bytes() != drill_evidence
                or (target.install / "backup-status" / "recovery-drill.json").exists()
            ):
                raise RuntimeError("Cold recovery wrote monthly drill evidence")
            # Verify the staged helper credential after the ordinary PostgreSQL server reopens.
            target.compose("run", "--rm", "--no-deps", "--pull", "never", "provision-app-role")
            _verify_cold_plugins(target, dump, fixture, reopened)
        finally:
            target.cleanup()
    print("New-machine recovery proved isolation, exact storage handoff and cold plugin replay.")


def verify_backup_restore(env, *, owned_drill=False):
    if (bash := BASH) is None:
        raise RuntimeError("Bash is required for backup and restore")
    tables = frozen_tables(env)
    source_id = compose("ps", "--quiet", "postgres", env=env, capture=True).stdout.strip()
    system_id, database = (
        _snapshot_probe(
            source_id,
            "health",
            "SELECT system_identifier::text, current_database() "
            "FROM pg_catalog.pg_control_system()",
            env,
        )
        .strip()
        .split("|")
    )
    frozen_source = _drill_database(env, source_id) if owned_drill else None
    expected_inventory = {
        "source_system_identifier": system_id,
        "source_database_name": database,
        "alembic_heads": _snapshot_probe(
            source_id,
            database,
            "SELECT version_num FROM public.alembic_version ORDER BY 1",
            env,
        ).splitlines(),
        "tables": frozen_source[2] if frozen_source else _snapshot_counts(source_id, database, env),
    }
    backup_env = {
        **env,
        **backup_key_env(),
        "BACKUP_AGE_RECIPIENT": "",
        "BACKUP_AGE_IDENTITY": str(SMOKE_KEY_FILE),
        "BACKUP_RETENTION_DAYS": "never",
    }
    backup_path = Path(
        subprocess.run(
            [bash, str(ROOT / "scripts" / "backup.sh")],
            cwd=ROOT,
            env=backup_env,
            check=True,
            text=True,
            capture_output=True,
        ).stdout.strip()
    )
    backup_files = sorted(BACKUP_DIR.glob("health-*.dump*"))
    if backup_files != [ROOT / backup_path] or backup_path.suffix not in {".age", ".gpg"}:
        raise RuntimeError(f"Expected one encrypted backup artifact; found {backup_files}")
    if (ROOT / backup_path).read_bytes()[:5] == b"PGDMP":
        raise RuntimeError("Backup artifact is an unencrypted pg_dump archive")
    _check_encrypted_inventory(ROOT / backup_path, expected_inventory, backup_env)
    backup_status = json.loads((BACKUP_DIR / "last-backup-status.json").read_text("utf-8"))
    if backup_status.get("result") != "success":
        raise RuntimeError(f"Backup status file does not report success: {backup_status}")
    restore_report = subprocess.run(
        [bash, str(ROOT / "scripts" / "restore.sh"), str(backup_path), "health_restore"],
        cwd=ROOT,
        env=backup_env,
        check=True,
        text=True,
        capture_output=True,
    ).stdout
    verify_restore_counts(restore_report, tables)
    if _snapshot_counts(source_id, "health_restore", env) != expected_inventory["tables"]:
        raise RuntimeError("Scratch restore differs from the backed-up qualified table inventory")
    restored = compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "health",
        "-d",
        "health_restore",
        "--tuples-only",
        "--no-align",
        "--command",
        ("SELECT count(*) FROM manual_measurements WHERE metric='muscle' AND value=42.5"),
        env=env,
        capture=True,
    ).stdout.strip()
    if restored != "1":
        raise RuntimeError(f"Backup restore verification returned {restored!r}")

    if frozen_source is not None:
        verify_cold_drill_against_frozen_source(backup_env, ROOT / backup_path, frozen_source)
        backup_env["HEALTHOS_SMOKE_DRILL_COMPLETE"] = "1"
    return backup_env


def restore_over_live_database(env, backup_env, backup_path):
    """docs/reference/data-safety.md, 'Destructive command': the steps a real restore runs."""
    compose("stop", "app", "plugin-migrations", env=env, capture=True)
    method = backup_path.suffix
    if method == ".age":
        decrypt = ["age", "--decrypt", "--identity", backup_env["BACKUP_KEY_FILE"]]
    elif method == ".gpg":
        decrypt = [
            "gpg",
            "--batch",
            "--quiet",
            "--pinentry-mode",
            "loopback",
            "--passphrase-file",
            backup_env["BACKUP_KEY_FILE"],
            "--decrypt",
        ]
    else:
        raise RuntimeError(f"unexpected backup type: {backup_path}")
    with subprocess.Popen([*decrypt, str(backup_path)], stdout=subprocess.PIPE, env=env) as source:
        subprocess.run(
            [
                DOCKER_COMMAND or "docker",
                "compose",
                "--project-name",
                PROJECT_NAME,
                "exec",
                "-T",
                "postgres",
                "pg_restore",
                "-U",
                "health",
                "-d",
                "health",
                "--clean",
                "--if-exists",
                *("--no-owner", "--no-privileges", "--single-transaction"),
                "--exit-on-error",
            ],
            cwd=ROOT,
            env=env,
            stdin=source.stdout,
            check=True,
            capture_output=True,
        )
    compose_plugin_recovery_probe.restore_plugin_projection(
        backup_env, PROJECT_NAME, backup_path, "health"
    )
    compose("run", "--rm", "--no-deps", "-T", "provision-app-role", env=env, capture=True)


def verify_live_restore(env, backup_env):
    """Replace the live database from the backup: `healthos verify` must pass afterwards, and
    must still fail for a real tamper of a guard, not only a reformatted definition."""
    backups = sorted(BACKUP_DIR.glob("health-*.dump.*"))
    if len(backups) != 1:
        raise RuntimeError(f"Expected one backup to restore; found {backups}")
    restore_over_live_database(env, backup_env, backups[0])
    compose("up", "--detach", "--wait", "app", env=env, capture=True)
    verified = compose(
        "exec", "-T", "app", "healthos", "verify", env=env, capture=True, check=False
    )
    if verified.returncode != 0:
        raise RuntimeError(f"healthos verify failed after a live restore: {verified.stderr}")
    tamper = (
        "DROP TRIGGER raw_health_data_frozen_identity ON raw_health_data; "
        "CREATE TRIGGER raw_health_data_frozen_identity BEFORE UPDATE ON raw_health_data "
        "FOR EACH ROW WHEN (false) EXECUTE FUNCTION healthos_refuse_change(); "
        "ALTER TABLE raw_health_data ENABLE ALWAYS TRIGGER raw_health_data_frozen_identity"
    )
    compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "health",
        "-d",
        "health",
        "--set",
        "ON_ERROR_STOP=1",
        "--command",
        tamper,
        env=env,
        capture=True,
    )
    tampered = compose(
        "exec", "-T", "app", "healthos", "verify", env=env, capture=True, check=False
    )
    if tampered.returncode == 0 or "redefined" not in (tampered.stdout or "") + (
        tampered.stderr or ""
    ):
        raise RuntimeError("healthos verify missed a tampered guard after a live restore")
    compose("stop", "app", env=env, capture=True)
    # Put the untampered guard back for the rest of the drill, the way an operator would.
    restore_over_live_database(env, backup_env, backups[0])


def verify_backup_failure(env, backup_env):
    if (bash := BASH) is None:
        raise RuntimeError("Bash is required for the backup failure drill")
    compose("up", "--detach", "--wait", "app", env=env, capture=True)
    metadata = json.loads((STATUS_DIR / "status.json").read_text("utf-8"))
    expected = {key: metadata[key] for key in ("last_attempt", "last_success_at")}
    expected["status"] = "available"
    check_backup_health(expected, env=env)
    failed = subprocess.run(
        [bash, str(ROOT / "scripts" / "backup.sh")],
        cwd=ROOT,
        env={**backup_env, "BACKUP_MIN_FREE_MB": "invalid"},
        text=True,
        capture_output=True,
        check=False,
    )
    if failed.returncode == 0:
        raise RuntimeError("Backup failure probe unexpectedly succeeded")
    latest = json.loads((STATUS_DIR / "status.json").read_text("utf-8"))
    if (
        latest["last_attempt"]["result"] != "failure"
        or latest["last_success_at"] != expected["last_success_at"]
    ):
        raise RuntimeError("Backup failure lost last success evidence")
    expected["last_attempt"] = latest["last_attempt"]
    # Atomic replacement must become visible without recreating the app; a bind mount
    # shows it at once, a virtualised file share (Colima, Docker Desktop) after its cache
    # timeout, so allow a few seconds, not a recreate.
    check_backup_health(expected, env=env, attempts=30)
    compose("up", "--detach", "--force-recreate", "--wait", "app", env=env, capture=True)
    check_backup_health(expected, env=env)
    if backup_env.get("HEALTHOS_SMOKE_DRILL_COMPLETE") == "1":
        (dump,) = BACKUP_DIR.glob("health-*.dump.*")
        install = SMOKE_DRILL_DIR / "recovery"
        report = json.loads((STATUS_DIR / "recovery-drill.json").read_text())
        previous_pass = report["kinds"]["backup_restore"]["last_passed_at"]
        verify_drill_missing_and_invalid_inventory(backup_env, dump, install, previous_pass)
        verify_cli_inventory_mismatches(backup_env, dump, install, previous_pass)
        verify_default_make_drill(backup_env, dump, install)
        verify_drill_health(env)


def remove_run_images(env):
    """Untag what this run built and nothing else: the prefix holds the run's random token."""
    prefix = f"{PROJECT_NAME}-"
    listing = docker(
        "image",
        "ls",
        "--filter",
        f"reference={prefix}*",
        "--format",
        "{{.Repository}}:{{.Tag}}",
        env=env,
        capture=True,
        check=False,
    )
    names = [name for name in (listing.stdout or "").splitlines() if name.startswith(prefix)]
    if names:
        docker("image", "rm", *names, env=env, capture=True, check=False)


def finish_smoke(env, cleanup_needed, *, publish_manifest=False):
    target = os.environ.get("HEALTHOS_SMOKE_MANIFEST") if publish_manifest else None
    staged = None
    with ExitStack() as stack:
        try:
            cleanup_smoke(env, cleanup_needed)
            if target:
                directory = stack.enter_context(
                    tempfile.TemporaryDirectory(dir=Path(target).parent)
                )
                staged = Path(directory) / "manifest.json"
            if publish_manifest:
                write_smoked_image_manifest(env, target=str(staged) if staged else None)
        finally:
            if cleanup_needed:
                remove_run_images(env)
        if staged is not None and target is not None:
            staged.replace(target)


def remove_drill_state(install: Path) -> None:
    """The drill keeps its journal in the operator's private state, keyed by installation."""
    if not install.is_dir():
        return
    state = Path(
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from pathlib import Path; "
                "from scripts.recovery_resources import state_root; "
                "print(state_root(Path(sys.argv[1]).resolve(strict=True)))",
                str(install),
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()
    )
    # Empty once every drill finished and cleaned up; anything left is reported, not removed.
    for directory in (state / "attempts", state):
        try:
            directory.rmdir()
        except FileNotFoundError:
            continue
        except OSError:
            print(
                f"Recovery drill state left in {state} / Kurtarma tatbikatı durumu kaldı: {state}",
                file=sys.stderr,
            )
            return


def cleanup_smoke(env, cleanup_needed):
    if cleanup_needed:
        compose(
            "down",
            "--volumes",
            "--remove-orphans",
            env=env,
            check=False,
        )
    SMOKE_ENV_FILE.unlink(missing_ok=True)
    SMOKE_NO_ENV_FILE.unlink(missing_ok=True)
    SMOKE_KEY_FILE.unlink(missing_ok=True)
    remove_drill_state(SMOKE_DRILL_DIR / "recovery")
    if SMOKE_DRILL_DIR.is_dir():
        if SMOKE_DRILL_DIR.resolve().parent != ROOT.resolve():
            raise RuntimeError("Refusing to remove a drill directory outside the workspace")
        # The Garmin key is root-owned after the drill; docker removes what the host cannot.
        docker(
            "run",
            "--rm",
            "--user",
            "0:0",
            "--entrypoint",
            "/bin/sh",
            "-v",
            f"{SMOKE_DRILL_DIR}:/d",
            f"{PROJECT_NAME}-app",
            "-c",
            "rm -rf /d/* /d/.[!.]*",
            env=env,
            check=False,
            capture=True,
        )
        shutil.rmtree(SMOKE_DRILL_DIR, ignore_errors=True)
    if BACKUP_DIR.is_dir():
        resolved_root = ROOT.resolve()
        resolved_backup = BACKUP_DIR.resolve()
        if resolved_backup.parent != resolved_root:
            raise RuntimeError("Refusing to remove a backup directory outside the workspace")
        for backup_file in resolved_backup.glob("health-*.dump*"):
            if backup_file.suffix in {".age", ".gpg"} and backup_file.stem.endswith(".dump"):
                inventory_path(backup_file).unlink(missing_ok=True)
            backup_file.unlink()
        (resolved_backup / "last-backup-status.json").unlink(missing_ok=True)
        # backup.sh status temporaries: .last-backup-status.json.tmp.XXXXXXXX
        # (and the older fixed .last-backup-status.json.tmp).
        for status_file in resolved_backup.glob(".last-backup-status.json.tmp*"):
            status_file.unlink()
        resolved_backup.rmdir()
    if STATUS_DIR.is_dir():
        if STATUS_DIR.resolve().parent != ROOT.resolve():
            raise RuntimeError("Refusing to remove status directory outside the workspace")
        for name in (
            "status.json",
            ".writer.lock",
            "recovery-drill.json",
            "recovery-drill-active.json",
            ".drill-writer.lock",
        ):
            (STATUS_DIR / name).unlink(missing_ok=True)
        for temporary in STATUS_DIR.glob(".drill-????????"):
            temporary.unlink()
        STATUS_DIR.rmdir()


if __name__ == "__main__":
    raise SystemExit(main())
