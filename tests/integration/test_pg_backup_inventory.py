"""Use real PostgreSQL and crypto with a barrier in the Docker client shim."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from support.backup_scripts import ROOT, snapshot_topology
from support.pg_client import DOCKER, _skip_or_fail
from test_pg_backup_restore_roundtrip import BASH, DOCKER_SHIM, _run
from test_pg_backup_restore_roundtrip import client_tools as client_tools
from test_pg_backup_restore_roundtrip import restore_client_tools as restore_client_tools

from scripts.backup_files import inventory_path, read_inventory

pytestmark = pytest.mark.integration

SNAPSHOT_SHIM = r"""
case "$1" in
  compose)
    case " $* " in
      *" config --format json "*) printf '%s\n' "$MODEL"; exit 0 ;;
      *" ps -q --no-trunc postgres "*) printf '%s\n' "$PINNED_ID"; exit 0 ;;
      *" --profile backup run "*) exit 42 ;; # The same-snapshot test must not use fallback.
    esac ;;
  inspect)
    [ "$4" = "$PINNED_ID" ]
    printf '%s\n' "$INSPECT"
    exit 0 ;;
  exec)
    [ "$2 $3 $4 $5" = "-i --user postgres $PINNED_ID" ]
    shift 5
    [ "$1 $2" = "env -i" ]
    shift 2
    while [[ "$1" = *=* ]]; do export "$1"; shift; done
    tool="$1"
    shift
    [ "$1 $2 $3 $4 $5 $6 $7" = "-w -h /var/run/postgresql -U $PGUSER -d $SOURCE_DB" ]
    shift 7
    if [ "$tool" = pg_dump ]; then
      [[ " $* " == *" --snapshot "* ]]
      : > "$BARRIER.ready"
      for ((attempt=0; attempt<500; attempt++)); do
        [ ! -e "$BARRIER.release" ] || break
        sleep 0.02
      done
      [ -e "$BARRIER.release" ]
    fi
    if [ -n "$PG_DOCKER" ]; then
      client=("$REAL_DOCKER" exec -i -e PGUSER -e PGPASSWORD -e PGOPTIONS -e PGCLIENTENCODING
        "$PG_DOCKER" "$tool")
    else
      client=("$PG_BIN/$tool")
    fi
    if [ "$tool" = psql ] && [ -f "$BARRIER.pause-inventory" ]; then
      "$FILTER_PYTHON" -u "$BARRIER.filter" | "${client[@]}" -d "$SOURCE_DB" "$@"
      exit
    else
      exec "${client[@]}" -d "$SOURCE_DB" "$@"
    fi
    ;;
esac
"""

QUOTED_SCHEMA = 'plug\\\\probe"\npart'
QUOTED_TABLE = 'ölçüm"özel\\\\\nparça'
PEER_SCHEMA = "plug_peer"


def _identifier(name):
    return '"' + name.replace('"', '""') + '"'


SEED = (
    "CREATE TABLE public.alembic_version (version_num varchar(32) PRIMARY KEY)",
    "INSERT INTO public.alembic_version VALUES ('synthetic_revision')",
    "CREATE TABLE public.manual_measurements (id integer PRIMARY KEY)",
    "INSERT INTO public.manual_measurements VALUES (1)",
    f"CREATE SCHEMA {_identifier(QUOTED_SCHEMA)}",
    f"CREATE TABLE {_identifier(QUOTED_SCHEMA)}.{_identifier(QUOTED_TABLE)} (id integer)",
    f"INSERT INTO {_identifier(QUOTED_SCHEMA)}.{_identifier(QUOTED_TABLE)} VALUES (7), (8)",
    # The legacy scratch report frames public table names as TSV. Keep both
    # newline-containing names in its restored archive and verify them via SQL.
    f"CREATE SCHEMA {PEER_SCHEMA}",
    f"CREATE TABLE {PEER_SCHEMA}.{_identifier(QUOTED_TABLE)} (id integer)",
    "CREATE TABLE public.partitioned (id integer) PARTITION BY RANGE (id)",
    f"CREATE TABLE {_identifier(QUOTED_SCHEMA)}.leaf PARTITION OF public.partitioned "
    "FOR VALUES FROM (0) TO (20)",
    "INSERT INTO public.partitioned VALUES (14)",
)

EXPECTED = [
    (QUOTED_SCHEMA, "leaf", "r", 1),
    (QUOTED_SCHEMA, QUOTED_TABLE, "r", 2),
    (PEER_SCHEMA, QUOTED_TABLE, "r", 0),
    ("public", "alembic_version", "r", 1),
    ("public", "manual_measurements", "r", 1),
    ("public", "partitioned", "p", 0),
]


def _measure(engine):
    with engine.connect() as connection:
        names = connection.execute(
            text(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_schema IN ('public', :plugin, :peer)"
            ),
            {"plugin": QUOTED_SCHEMA, "peer": PEER_SCHEMA},
        ).all()
        counts = {}
        for schema, name in names:
            quote = engine.dialect.identifier_preparer.quote_identifier
            relation = f"{quote(schema)}.{quote(name)}"
            counts[schema, name] = connection.scalar(text(f"SELECT count(*) FROM ONLY {relation}"))
        heads = connection.scalars(text("SELECT version_num FROM public.alembic_version")).all()
        return counts, heads


def _environment(tmp_path, client, gnupg):
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    shim = shim_dir / "docker"
    model, inspected = snapshot_topology(client.database, client.user)
    env = {
        "PATH": f"{shim_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GNUPGHOME": gnupg,
        "BACKUP_HOST_DIR": str(tmp_path / "backups"),
        "BACKUP_STATUS_HOST_DIR": str(tmp_path / "status"),
        "BACKUP_ENV_FILE": str(tmp_path / "unused-backup.env"),
        "BACKUP_KEY_FILE": str(tmp_path / "key"),
        "BACKUP_MIN_FREE_MB": "0",
        "PG_BIN": client.bin_dir,
        "PG_DOCKER": client.container,
        "REAL_DOCKER": DOCKER,
        "PGUSER": client.user,
        "PGPASSWORD": client.env["PGPASSWORD"],
        "SOURCE_DB": client.database,
        "MODEL": json.dumps(model),
        "INSPECT": json.dumps(inspected),
        "PINNED_ID": inspected[0]["Id"],
        "BARRIER": str(tmp_path / "barrier"),
        "FILTER_PYTHON": sys.executable,
    }
    if client.container:
        env["DOCKER_CONFIG"] = os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))
        env.update(
            {key: os.environ[key] for key in ("DOCKER_HOST", "DOCKER_CONTEXT") if key in os.environ}
        )
    else:
        env.update(PGHOST=client.address[1], PGPORT=client.address[3])
    # The synthetic Docker shim owns the test client connection. The real
    # producer need not pass the pytest database password to Docker exec.
    shim_inputs = {
        name: env[name]
        for name in (
            "MODEL",
            "INSPECT",
            "PINNED_ID",
            "PG_BIN",
            "PG_DOCKER",
            "REAL_DOCKER",
            "PGUSER",
            "PGPASSWORD",
            "SOURCE_DB",
            "BARRIER",
            "FILTER_PYTHON",
            "PGHOST",
            "PGPORT",
        )
        if name in env
    }
    setup = "\n".join(f"export {name}={shlex.quote(value)}" for name, value in shim_inputs.items())
    shim.touch(mode=0o700)
    shim.write_text(
        DOCKER_SHIM.replace(
            'if [ "$1" = compose ]', setup + "\n" + SNAPSHOT_SHIM + '\nif [ "$1" = compose ]', 1
        )
    )
    return env


def _require_crypto(message):
    if os.environ.get("HEALTHOS_REQUIRE_POSTGRES") == "1":
        pytest.fail(message)
    _skip_or_fail(message)


def _crypto(method, env, tmp_path):
    if method == "age":
        if not (shutil.which("age") and shutil.which("age-keygen")):
            _require_crypto("age and age-keygen are required for recipient-only coverage")
        identity = tmp_path / "test-identity.age"
        subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
        recipient = subprocess.check_output(["age-keygen", "-y", str(identity)], text=True).strip()
        env["BACKUP_AGE_RECIPIENT"] = recipient
        return ["age", "--decrypt", "--identity", str(identity)], {
            "BACKUP_AGE_IDENTITY": str(identity)
        }
    if not shutil.which("gpg"):
        _require_crypto("GPG is required for symmetric backup coverage")
    key = Path(env["BACKUP_KEY_FILE"])
    key.write_text("synthetic-inventory-passphrase\n")
    key.chmod(0o600)
    return [
        "gpg",
        "--batch",
        "--quiet",
        "--pinentry-mode",
        "loopback",
        "--passphrase-file",
        str(key),
        "--decrypt",
    ], {}


def _backup_after_write(env, source):
    barrier = Path(env["BARRIER"])
    ready, release = barrier.with_suffix(".ready"), barrier.with_suffix(".release")
    with subprocess.Popen(
        [BASH, str(ROOT / "scripts" / "backup.sh")],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists(), "pg_dump did not reach the snapshot-import barrier"
            with source.begin() as writer:
                writer.execute(text("INSERT INTO public.manual_measurements VALUES (2)"))
            release.touch()
            stdout, stderr = process.communicate(timeout=30)
            assert process.returncode == 0, stderr
            assert "inventory unavailable" not in stderr
            return Path(stdout.strip())
        finally:
            release.touch(exist_ok=True)
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                process.communicate(timeout=8)


@pytest.mark.parametrize("method", ["age", "gpg"])
def test_dump_and_inventory_share_exported_snapshot(
    method,
    database_url,
    other_database_url,
    restore_client_tools,
    tmp_path,
):
    if BASH is None:
        _skip_or_fail("Bash is required")
    source = create_engine(make_url(database_url).set(drivername="postgresql+psycopg"))
    restored_url = make_url(other_database_url).set(drivername="postgresql+psycopg")
    restored = create_engine(restored_url)
    try:
        # Keep the agent's socket path short on hosts whose pytest paths are long.
        with tempfile.TemporaryDirectory(prefix="hos-inv-gpg-", dir="/tmp") as gnupg:
            env = _environment(tmp_path, restore_client_tools, gnupg)
            try:
                decrypt, restore_key = _crypto(method, env, tmp_path)
                _verify_backup(source, restored, env, decrypt, restore_key)
            finally:
                if method == "gpg" and shutil.which("gpgconf"):
                    subprocess.run(["gpgconf", "--kill", "gpg-agent"], env=env, check=False)
    finally:
        source.dispose()
        restored.dispose()


def _verify_backup(source, restored, env, decrypt, restore_key):
    with source.begin() as connection:
        for query in SEED:
            connection.execute(text(query))
        system_id, database_name = connection.execute(
            text(
                "SELECT system_identifier::text, current_database() "
                "FROM pg_catalog.pg_control_system()"
            )
        ).one()
    before = _measure(source)
    assert before[0] == {(schema, name): rows for schema, name, _, rows in EXPECTED}
    dump = _backup_after_write(env, source)
    assert _measure(source)[0]["public", "manual_measurements"] == 2

    def plaintext(path):
        return subprocess.check_output([*decrypt, str(path)], env=env, timeout=15)

    raw = plaintext(dump)
    assert raw.startswith(b"PGDMP")
    inventory = read_inventory(io.BytesIO(plaintext(inventory_path(dump))))
    assert inventory["source_system_identifier"] == system_id
    assert inventory["source_database_name"] == database_name
    assert inventory["dump_bytes"] == len(raw)
    assert inventory["dump_sha256"] == hashlib.sha256(raw).hexdigest()
    assert inventory["alembic_heads"] == before[1]
    assert [(t["schema"], t["name"], t["kind"], t["rows"]) for t in inventory["tables"]] == EXPECTED
    _run("restore.sh", {**env, **restore_key}, str(dump), restored.url.database)
    assert _measure(restored) == before


def test_stop_during_inventory_query_preserves_restorable_dump(
    database_url, other_database_url, restore_client_tools, tmp_path
):
    if BASH is None:
        _skip_or_fail("Bash is required")
    source = create_engine(make_url(database_url).set(drivername="postgresql+psycopg"))
    restored = create_engine(make_url(other_database_url).set(drivername="postgresql+psycopg"))
    try:
        with source.begin() as connection:
            for query in SEED:
                connection.execute(text(query))
        env = _environment(tmp_path, restore_client_tools, str(tmp_path))
        _, restore_key = _crypto("age", env, tmp_path)
        dump = _stop_during_query(source, env)
        _run("restore.sh", {**env, **restore_key}, str(dump), restored.url.database)
        assert _measure(restored) == _measure(source)
    finally:
        source.dispose()
        restored.dispose()


def _producer_with_limits(tmp_path, base, per_gib):
    """A copy of the producer whose inventory limit is short enough to run out in a test."""
    scripts = tmp_path / "checkout" / "scripts"
    shutil.copytree(ROOT / "scripts", scripts, ignore=shutil.ignore_patterns("__pycache__"))
    helper = scripts / "backup_files.py"
    code = helper.read_text()
    for shipped, short in (
        ("\nINVENTORY_BASE = 910\n", f"\nINVENTORY_BASE = {base}\n"),
        ("\nINVENTORY_PER_GIB = 60\n", f"\nINVENTORY_PER_GIB = {per_gib}\n"),
    ):
        assert code.count(shipped) == 1
        code = code.replace(shipped, short)
    helper.write_text(code)
    return scripts / "backup.sh"


@pytest.mark.parametrize(("per_gib", "completes"), [(0, False), (60, True)])
def test_inventory_limit_grows_with_the_database_and_names_itself(
    database_url, restore_client_tools, tmp_path, per_gib, completes
):
    if BASH is None:
        _skip_or_fail("Bash is required")
    source = create_engine(make_url(database_url).set(drivername="postgresql+psycopg"))
    try:
        with source.begin() as connection:
            for query in SEED:
                connection.execute(text(query))
    finally:
        source.dispose()
    env = _environment(tmp_path, restore_client_tools, str(tmp_path))
    _crypto("age", env, tmp_path)
    barrier = Path(env["BARRIER"])
    barrier.with_suffix(".release").touch()
    barrier.with_suffix(".pause-inventory").touch()
    # One count takes 6 s, longer than the base limit and shorter than the grown one.
    barrier.with_suffix(".filter").write_text(
        "import sys\n"
        "for line in sys.stdin:\n"
        "    slow = 'count(*) FROM pg_sleep(6), ONLY'\n"
        "    if 'manual_measurements' in line:\n"
        "        line = line.replace('count(*) FROM ONLY', slow)\n"
        "    print(line, end='')\n"
    )
    script = _producer_with_limits(tmp_path, 4, per_gib)
    result = subprocess.run(
        [BASH, str(script)], env=env, text=True, capture_output=True, timeout=90
    )
    assert result.returncode == 0, result.stderr
    dump = Path(result.stdout.strip())
    assert dump.is_file()
    assert inventory_path(dump).exists() is completes, result.stderr
    named = (
        "backup: time limit reached: the inventory counts did not finish in 4 s / "
        "Süre sınırı aşıldı: envanter sayımı 4 saniyede bitmedi\n"
        "backup: inventory unavailable / yedek envanteri oluşturulamadı\n"
    )
    assert (named in result.stderr) is not completes
    assert ("inventory unavailable" in result.stderr) is not completes


def _stop_during_query(source, env):
    barrier = Path(env["BARRIER"])
    barrier.with_suffix(".release").touch()
    barrier.with_suffix(".pause-inventory").touch()
    barrier.with_suffix(".filter").write_text(
        "import sys\n"
        "for line in sys.stdin:\n"
        "    if 'FROM pg_catalog.pg_control_system()' in line:\n"
        "        line = line.replace(';', ', LATERAL pg_sleep(60);')\n"
        "    print(line, end='')\n"
    )
    with subprocess.Popen(
        [BASH, str(ROOT / "scripts" / "backup.sh")],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        try:
            return _await_inventory_and_stop(source, env, process)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate(timeout=10)


def _await_inventory_and_stop(source, env, process):
    query = text(
        "SELECT pid FROM pg_stat_activity WHERE datname=current_database() AND state='active' "
        "AND wait_event='PgSleep' AND query LIKE '%pg_control_system()%pg_sleep(60)%'"
    )
    deadline = time.monotonic() + 30
    pid = None
    with source.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
        while process.poll() is None and time.monotonic() < deadline:
            pid = observer.scalar(query)
            if pid is not None:
                break
            time.sleep(0.02)
        assert pid is not None, "producer did not reach the active post-dump query"
        try:
            status = Path(env["BACKUP_HOST_DIR"]) / "last-backup-status.json"
            report = json.loads(status.read_text())
            dump = Path(report["file"])
            assert report["result"] == "success" and dump.is_file()
            os.killpg(process.pid, signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode == 143 and not stdout, stderr
            assert json.loads(status.read_text()) == report
            assert dump.is_file() and not inventory_path(dump).exists()
            assert not list(dump.parent.glob("*.partial"))
        finally:
            # The shim can stand in for remote Docker exec, whose server query
            # may reach EOF only after its current statement finishes.
            observer.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
    return dump
