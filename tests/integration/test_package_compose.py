"""Opt-in Compose gate against a locally built HealthOS image and disposable PostgreSQL."""

import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DIGEST = re.compile(rb"^MANIFEST\.json SHA-256 ([0-9a-f]{64})$", re.MULTILINE)
pytestmark = pytest.mark.integration


@pytest.fixture
def package_stack(tmp_path):
    app_image = os.environ.get("HEALTHOS_PACKAGE_APP_IMAGE")
    if not app_image:
        pytest.skip("Set HEALTHOS_PACKAGE_APP_IMAGE to the locally built image under test")
    postgres = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["postgres"]
    password, reader_password = uuid4().hex, uuid4().hex
    (tmp_path / "compose.json").write_text(
        json.dumps(
            {
                "services": {
                    "postgres": {
                        "image": postgres["image"],
                        "environment": {
                            "POSTGRES_USER": "fixture",
                            "POSTGRES_PASSWORD": password,
                        },
                        "healthcheck": {
                            "test": ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "fixture"],
                            "interval": "1s",
                            "timeout": "1s",
                            "retries": 30,
                        },
                    },
                    "app": {
                        "image": app_image,
                        "entrypoint": ["sleep", "infinity"],
                        "healthcheck": {"disable": True},
                        "read_only": True,
                        "tmpfs": ["/tmp"],
                        "environment": {
                            "DATABASE_URL": f"postgresql+asyncpg://reader:{reader_password}@postgres/fixture",
                        },
                    },
                },
                "networks": {"default": {"internal": True}},
            }
        )
    )
    env = {
        **{name: value for name, value in os.environ.items() if not name.startswith("COMPOSE_")},
        "COMPOSE_PROJECT_NAME": f"healthos-package-test-{uuid4().hex}",
        "COMPOSE_FILE": str(tmp_path / "compose.json"),
        "COMPOSE_DISABLE_ENV_FILE": "1",
        "PACKAGE_OPERATOR_URL": f"postgresql://fixture:{password}@postgres/fixture",
    }

    def run(*argv, popen=False, **kwargs):
        if popen:
            return subprocess.Popen(argv, cwd=tmp_path, env=env, **kwargs)
        return subprocess.run(argv, cwd=tmp_path, env=env, check=True, timeout=120, **kwargs)

    def compose(*args, **kwargs):
        return run("docker", "compose", *args, **kwargs)

    try:
        compose("up", "--pull", "never", "--detach", "--wait")
        compose(
            "exec",
            "-T",
            "-e",
            f"DATABASE_URL=postgresql+asyncpg://fixture:{password}@postgres/fixture",
            "app",
            "alembic",
            "upgrade",
            "head",
        )
        compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "fixture",
            input=f"""
CREATE ROLE reader LOGIN PASSWORD '{reader_password}';
GRANT SELECT ON ALL TABLES IN SCHEMA public TO reader;
INSERT INTO manual_measurements (id, metric, value, measured_at, created_at, updated_at)
VALUES ('00000000-0000-4000-8000-000000000001', 'weight', 61.25,
        '2025-01-03T08:00:00Z', '2025-01-03T08:00:00Z', '2025-01-03T08:00:00Z');
""",
            text=True,
        )
        yield run
    finally:
        compose("down", "--volumes")


@pytest.mark.timeout(300)
def test_host_script_publishes_verified_plaintext_and_age_packages(package_stack, tmp_path):
    identity = tmp_path / "identity"
    package_stack("age-keygen", "-o", identity)
    recipient = package_stack("age-keygen", "-y", identity, capture_output=True, text=True)
    for derived, location in ((True, True), (False, True), (True, False), (False, False)):
        encrypted = not (derived and location)
        path = tmp_path / ("history.zip.age" if encrypted else "history.zip")
        flags = ([] if derived else ["--no-derived"]) + ([] if location else ["--no-location"])
        if encrypted:
            flags += ["--age-recipient", recipient.stdout.strip()]
        result = package_stack(
            ROOT / "scripts/export_package.sh", path, *flags, capture_output=True
        )
        assert result.stdout.decode().strip() == str(path)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        [digest] = DIGEST.findall(result.stderr)
        plaintext = path
        if encrypted:
            plaintext = tmp_path / "decrypted.zip"
            with open(plaintext, "xb", opener=_private_file) as sink:
                package_stack("age", "--decrypt", "-i", identity, path, stdout=sink)
        verified = package_stack(
            sys.executable,
            "-I",
            ROOT / "scripts/verify_package.py",
            plaintext,
            "--manifest-sha256",
            digest.decode(),
            capture_output=True,
        )
        assert b"Verified against the supplied manifest digest" in verified.stdout
        with ZipFile(plaintext) as archive:
            manifest = json.loads(archive.read("MANIFEST.json"))
            assert manifest["options"] == {
                "derived": derived,
                "omit_gps_files_and_tracks": not location,
            }
            [measurements] = [
                row for row in manifest["tables"] if row["name"] == "manual_measurements"
            ]
            assert measurements["rows"] == 1
            [receipts] = [row for row in manifest["tables"] if row["name"] == "package_imports"]
            assert receipts["rows"] == 0 and receipts["members"] == []
            assert receipts["content_digest"] == "0" * 64
        plaintext.unlink()
        if encrypted:
            path.unlink()
        assert not list(tmp_path.glob(".healthos-export.partial.*"))


def _psql(run, sql):
    return run(
        "docker",
        "compose",
        "exec",
        "-T",
        "postgres",
        "psql",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "fixture",
        "-At",
        "-c",
        sql,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.mark.timeout(300)
def test_cancel_midstream_releases_export_process_and_transaction(package_stack, tmp_path):
    _psql(
        package_stack,
        """
INSERT INTO raw_api_responses
    (fetched_at, source, method, path, attempt, status_code, headers, body,
     body_size, body_sha256, complete)
SELECT now(), 'probe', 'GET', '/synthetic', 0, 200, '{}', body,
       octet_length(body), encode(sha256(body), 'hex'), true
FROM (SELECT convert_to(repeat('synthetic', 1024 * 1024), 'UTF8') AS body) AS fixture;
""",
    )
    age = tmp_path / "age"
    age.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys, time\n"
        "if sys.stdin.buffer.read(1):\n"
        "    pathlib.Path('age-reading').touch()\n"
        "    time.sleep(45)\n"
    )
    age.chmod(0o700)
    target = tmp_path / "cancelled.zip.age"
    transactions = (
        "SELECT count(*) FROM pg_stat_activity WHERE usename = 'reader' AND xact_start IS NOT NULL"
    )
    with package_stack(
        "env",
        f"PATH={tmp_path}{os.pathsep}{os.environ['PATH']}",
        ROOT / "scripts/export_package.sh",
        target,
        "--age-recipient",
        "fixture-recipient",
        popen=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        try:
            deadline = time.monotonic() + 15
            while not (tmp_path / "age-reading").exists():
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
            assert _psql(package_stack, transactions) == "1"
        finally:
            if process.poll() is None:
                process.terminate()
            stdout, stderr = process.communicate(timeout=8)
    assert process.returncode == 143 and not stdout, stderr
    deadline = time.monotonic() + 5
    while True:
        top = package_stack("docker", "compose", "top", "app", capture_output=True, text=True)
        if (
            "healthos export-package" not in top.stdout
            and _psql(package_stack, transactions) == "0"
        ):
            break
        assert time.monotonic() < deadline, top.stdout
        time.sleep(0.1)
    assert not target.exists() and not list(tmp_path.glob(".healthos-export.partial.*"))
    assert _psql(package_stack, "SELECT count(*) FROM package_imports") == "0"


def _private_file(name, flags):
    return os.open(name, flags, 0o600)


@pytest.mark.timeout(300)
def test_one_shot_target_reservation_fences_sync_and_plugin_logins(package_stack, tmp_path):
    # This project has an internal, unpublished database network. The host fixture
    # creates separate operator/worker identities and removes PUBLIC target admission.
    _psql(
        package_stack,
        """
CREATE DATABASE package_virgin TEMPLATE template0;
""",
    )
    _psql(package_stack, "CREATE DATABASE package_reference TEMPLATE template0")
    password = uuid4().hex
    _psql(
        package_stack,
        "CREATE ROLE package_sync LOGIN PASSWORD '" + password + "'; "
        "CREATE ROLE package_plugin LOGIN PASSWORD '" + password + "'; "
        "REVOKE CONNECT ON DATABASE package_virgin FROM PUBLIC",
    )
    probe = """
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import os
import psycopg
from sqlalchemy.engine import make_url

from scripts import package_target as target

admin = make_url(os.environ["PACKAGE_OPERATOR_URL"])
target_url = admin.set(database="package_virgin")
reference_url = admin.set(database="package_reference")
state = "SELECT system_identifier, oid, pg_get_userbyid(datdba), datacl::text, datallowconn " \
        "FROM pg_control_system(), pg_database WHERE datname=current_database()"

def dsn(url):
    return url.set(drivername="postgresql").render_as_string(hide_password=False)

def fence():
    for role in ("package_sync", "package_plugin"):
        worker = admin.set(username=role, password=os.environ["PACKAGE_WORKER_PASSWORD"])
        with psycopg.connect(dsn(worker)) as connection:
            assert connection.execute("SELECT current_user").fetchone() == (role,)
        try:
            with psycopg.connect(dsn(worker.set(database="package_virgin"))):
                return False
        except psycopg.OperationalError as error:
            assert "permission denied for database" in str(error)
    return True

with target.inspection_connection(reference_url) as connection:
    reference = target.capture_virgin_schema(connection, None)
with psycopg.connect(dsn(target_url)) as connection:
    original = connection.execute(state).fetchone()
cluster, oid, owner, _, _ = original
# The installation's persistent journal is a host directory, not invocation scratch.
journal = Path("/work/journal")
journal.mkdir(mode=0o700)
install = target.OfflineInstallation(
    target_url, uuid4(), cluster, oid, owner, {None: reference}, journal, uuid4(),
    fence_check=fence,
)
target.provision_journal_store(install)
with TemporaryDirectory(dir="/work") as scratch:
    with target.private_run(Path(scratch)) as run:
        with target.reserve_target(install, run, "1" * 64) as reservation:
            assert fence()
            reservation.recheck()
            with target.private_run(Path(scratch)) as other:
                try:
                    with target.reserve_target(install, other, "1" * 64):
                        raise AssertionError("parallel importer accepted")
                except target.TargetRefusal as error:
                    assert error.code == "target_busy"
with psycopg.connect(dsn(target_url)) as connection:
    assert connection.execute(state).fetchone() == original
# Exactly the store marker and the target's lock file remain: no record, no debris.
lock = "package-target-" + sha256(f"{cluster}/package_virgin".encode()).hexdigest() + ".lock"
assert sorted(path.name for path in journal.iterdir()) == ["journal-store.json", lock]
assert fence()
print("fenced reservation passed")
"""
    run = package_stack(
        "docker",
        "compose",
        "run",
        "--rm",
        "--no-deps",
        "--entrypoint",
        "python",
        "--user",
        "0:0",
        "--volume",
        f"{tmp_path}:/work",
        "-e",
        f"PACKAGE_WORKER_PASSWORD={password}",
        "-e",
        "PACKAGE_OPERATOR_URL",
        "app",
        "-c",
        probe,
        capture_output=True,
        text=True,
    )
    assert run.stdout.strip() == "fenced reservation passed"
