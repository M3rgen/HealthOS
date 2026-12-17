"""Host-only encrypted Compose plugin volume backup paired with an encrypted database dump."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import BinaryIO

ROOT = Path(__file__).resolve().parents[1]
VOLUMES = ("plugin_code", "plugin_state", "plugin_secrets")


def output(*command: str) -> str:
    return subprocess.check_output(command, cwd=ROOT, text=True).strip()


def setting(name: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    return output(
        "bash",
        "-c",
        '. "$1"; file_value "$2" "$3"',
        "_",
        str(ROOT / "scripts/backup_env.sh"),
        os.environ.get("BACKUP_ENV_FILE", "/etc/healthos/backup.env"),
        name,
    )


def crypto(dump: Path, *, decrypt: bool) -> list[str]:
    method = dump.suffix
    if method not in {".age", ".gpg"} or not dump.name.endswith(".dump" + method):
        raise ValueError("use the encrypted PostgreSQL dump from scripts/backup.sh")
    if method == ".age" and not decrypt and (recipient := setting("BACKUP_AGE_RECIPIENT")):
        return ["age", "-r", recipient]
    key = setting("BACKUP_AGE_IDENTITY") if method == ".age" and decrypt else ""
    key = key or setting("BACKUP_KEY_FILE") or "/etc/healthos/backup.key"
    info = Path(key).stat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise ValueError("a private regular encryption key file is required")
    if method == ".age":
        if decrypt:
            return ["age", "--decrypt", "--identity", key]
        return ["age", "-r", output("age-keygen", "-y", key)]
    gpg = ["gpg", "--batch", "--no-tty", "--pinentry-mode", "loopback", "--passphrase-file", key]
    return [*gpg, "--decrypt"] if decrypt else [*gpg, "--symmetric", "--cipher-algo", "AES256"]


def pipe(
    source: list[str],
    target: list[str],
    *,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | int | None = None,
) -> None:
    # Stream on the host; neither keys nor plaintext archives are written into a container.
    with subprocess.Popen(source, stdin=stdin, stdout=subprocess.PIPE) as first:
        assert first.stdout is not None
        try:
            with subprocess.Popen(target, stdin=first.stdout, stdout=stdout) as second:
                first.stdout.close()
                status = second.wait()
        finally:
            first.stdout.close()
        if first.wait() or status:
            raise ValueError("archive stream did not complete")


def archive_command(
    image: str, volumes: dict[str, str], digest: str, *, restore: bool
) -> list[str]:
    args = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--network",
        "none",
        "--read-only",
        "--user",
        "0:0",
        "--security-opt",
        "no-new-privileges",
        "--cap-drop",
        "ALL",
        "--cap-add",
        "DAC_OVERRIDE",
    ]
    if restore:
        args.extend(["--cap-add", "CHOWN", "--cap-add", "FOWNER"])
    for part, volume in volumes.items():
        mount = f"type=volume,source={volume},destination=/snapshot/{digest}/{part},volume-nocopy"
        args.extend(["--mount", mount if restore else mount + ",readonly"])
    # No socket, credentials or backup directories belong in this one-shot process.
    args.extend(["--entrypoint", "tar", image, "--numeric-owner", "-C", "/snapshot"])
    members = [f"{digest}/{part}" for part in volumes]
    if restore:
        return [*args, "--same-owner", "--same-permissions", "-xf", "-", "--", *members]
    return [*args, "--one-file-system", "-cf", "-", "--", *members]


def require_stopped_volumes(volumes: dict[str, str]) -> None:
    for volume in volumes.values():
        if output("docker", "ps", "-q", "--filter", f"volume={volume}"):
            raise ValueError("stop all plugin writers and readers before recovery")


def paired_volumes(dump: Path, *, restore: bool) -> dict[str, str] | Path:
    encryption = crypto(dump, decrypt=restore)
    with dump.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    sidecar = dump.with_name("plugins-" + dump.name + ".tar" + dump.suffix)
    config = json.loads(output("docker", "compose", "config", "--format", "json"))
    image = config["services"]["app"]["image"]
    # Resolve a trusted locally built image before creating any output volumes.
    image = output("docker", "image", "inspect", "--format", "{{.Id}}", image)
    if not restore:
        volumes = {part: config["volumes"][part]["name"] for part in VOLUMES}
        for volume in volumes.values():
            output("docker", "volume", "inspect", "--format", "{{.Name}}", volume)
        require_stopped_volumes(volumes)
        with tempfile.NamedTemporaryFile(dir=dump.parent, prefix=".plugin-volume-") as temp:
            pipe(archive_command(image, volumes, digest, restore=False), encryption, stdout=temp)
            temp.flush()
            os.fsync(temp.fileno())
            os.link(temp.name, sidecar)
        return sidecar

    restored: dict[str, str] = {}
    with sidecar.open("rb") as encrypted:
        try:
            for part in VOLUMES:
                restored[part] = output("docker", "volume", "create")
            pipe(
                encryption, archive_command(image, restored, digest, restore=True), stdin=encrypted
            )
        except BaseException:
            for volume in restored.values():
                subprocess.run(
                    ["docker", "volume", "rm", volume], check=False, stdout=subprocess.DEVNULL
                )
            raise
    return restored


def restore_projection(dump: Path, target: str) -> None:
    """Replay only the trusted projection archive entries with their original roles and ACLs."""
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", target) or target in {
        "template0",
        "template1",
        "postgres",
    }:
        raise ValueError("expected the HealthOS archive or its scratch restore")
    cfg = json.loads(output("docker", "compose", "config", "--format", "json"))
    runtime = cfg["services"]["provision-app-role"]["environment"].get("POSTGRES_APP_USER") or ""
    if (
        not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", runtime)
        or runtime in {"postgres", "health", "healthos_plugin_ddl", "public"}
        or runtime.startswith("pg_")
    ):
        raise ValueError("expected a dedicated application login")
    live = target in {"health", cfg["services"]["postgres"]["environment"]["POSTGRES_DB"]}
    if live:
        running = output("docker", "compose", "ps", "--all", "-q", "app", "plugin-migrations")
        for container in running.splitlines():
            if output("docker", "inspect", "--format", "{{.State.Status}}", container) not in {
                "created",
                "exited",
            }:
                raise ValueError("stop app and plugin-migrations before restoring the live archive")
        require_stopped_volumes({part: cfg["volumes"][part]["name"] for part in VOLUMES})
    psql = [
        "docker",
        "compose",
        "exec",
        "-T",
        "postgres",
        "psql",
        "-XAtq",
        "-U",
        "health",
        "-d",
        target,
        "--set=ON_ERROR_STOP=1",
    ]
    if output(*psql, "-c", projection_preflight(runtime, live=live)) != "t":
        raise ValueError("database, role or quiescence preflight failed")
    with dump.open("rb") as encrypted:
        pipe(
            crypto(dump, decrypt=True),
            ["docker", "compose", "exec", "-T", "postgres", *projection_restore(target)],
            stdin=encrypted,
        )
    subprocess.run(
        [*psql, "--set", f"runtime={runtime}", "--file=-"],
        input=PROJECTION_GRANTS,
        text=True,
        check=True,
    )


def projection_preflight(runtime: str, *, live: bool) -> str:
    # Confirm this database and both roles before pg_restore can clean any object.
    # runtime is a validated PostgreSQL identifier.
    preflight = f"""
        SELECT count(*)=2 AND bool_and(rolcanlogin AND NOT
          (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls))
          AND (SELECT NOT datistemplate FROM pg_database WHERE datname=current_database())
          AND to_regclass('public.raw_health_data') IS NOT NULL
          AND to_regclass('public.plugin_applied_revisions') IS NOT NULL
          AND to_regclass('public.alembic_version') IS NOT NULL
          AND to_regnamespace('healthos_plugins') IS NOT NULL
        FROM pg_roles WHERE rolname IN ('{runtime}','healthos_plugin_ddl')
    """
    if live:
        preflight = f"""SELECT ({preflight}) AND NOT EXISTS (SELECT FROM pg_stat_activity
          WHERE datname=current_database() AND usename IN ('{runtime}','healthos_plugin_ddl'))"""
    return preflight


def projection_restore(target: str) -> list[str]:
    return [
        "pg_restore",
        "-U",
        "health",
        "--dbname",
        target,
        "--schema=healthos_plugins",
        "--clean",
        "--if-exists",
        "--single-transaction",
        "--exit-on-error",
    ]


# pg_restore -n restores object ACLs, but skips the schema's separate ACL
# entry. Reapply the two bootstrap grants, leaving per-object rights intact.
PROJECTION_GRANTS = (
    'BEGIN; GRANT USAGE ON SCHEMA healthos_plugins TO :"runtime"; '
    "GRANT USAGE, CREATE ON SCHEMA healthos_plugins TO healthos_plugin_ddl; COMMIT;"
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["save", "restore", "restore-projection"])
    parser.add_argument("dump", type=Path)
    parser.add_argument("--database", help="target of restore-projection")
    args = parser.parse_args()
    try:
        dump = args.dump.resolve(strict=True)
        if args.operation == "restore-projection":
            if not args.database:
                parser.error("restore-projection requires --database")
            restore_projection(dump, args.database)
            return 0
        if args.database:
            parser.error("--database applies only to restore-projection")
        result = paired_volumes(dump, restore=args.operation == "restore")
    except (OSError, ValueError, subprocess.SubprocessError):
        print(
            f"Plugin recovery {args.operation} failed. Check the restore inputs and service state.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result) if isinstance(result, dict) else result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
