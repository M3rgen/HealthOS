"""Real dump/restore evidence on disposable databases.

The separate Compose smoke owns distinct-cluster, isolation and real CLI checks.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from support.pg_client import DOCKER, _skip_or_fail
from support.pg_client import client_tools as client_tools

import app.models  # noqa: F401
from app.db.base import Base
from scripts import restore_archive as drill
from scripts.backup_files import inventory_path
from scripts.recovery_limits import step_limit
from scripts.recovery_resources import RecoveryError

pytestmark = pytest.mark.integration
STAMP = "2031-01-02T03:04:05Z"
SEED = """
CREATE TABLE public.alembic_version(version_num varchar(32) PRIMARY KEY);
INSERT INTO public.alembic_version VALUES ('20261203_0057_plugin_read_src');
CREATE TABLE public.manual_measurements(id int PRIMARY KEY, payload jsonb);
INSERT INTO public.manual_measurements VALUES (1, '{"series":[1,2],"unit":"synthetic"}');
CREATE SCHEMA "fixture lab";
CREATE TABLE "fixture lab".versions(id int PRIMARY KEY, payload jsonb);
INSERT INTO "fixture lab".versions VALUES (7, '{"revision":1}'), (8, '{"revision":2}');
CREATE TABLE public.versions(id int PRIMARY KEY);
CREATE TABLE "fixture lab".parts(id int) PARTITION BY RANGE (id);
CREATE TABLE "fixture lab".parts_a PARTITION OF "fixture lab".parts FOR VALUES FROM (0) TO (10);
INSERT INTO "fixture lab".parts VALUES (1);
"""


EXPECTED_COUNTS = [
    {"schema": "fixture lab", "name": "parts", "kind": "p", "rows": 0},
    {"schema": "fixture lab", "name": "parts_a", "kind": "r", "rows": 1},
    {"schema": "fixture lab", "name": "versions", "kind": "r", "rows": 2},
    {"schema": "public", "name": "alembic_version", "kind": "r", "rows": 1},
    {"schema": "public", "name": "manual_measurements", "kind": "r", "rows": 1},
    {"schema": "public", "name": "versions", "kind": "r", "rows": 0},
]


def _observer_certificate(openssl, directory, ip):
    directory.mkdir()
    config = directory / "openssl.cnf"
    config.write_text(
        "[req]\nprompt=no\ndistinguished_name=server\nx509_extensions=extensions\n"
        "[server]\nCN=synthetic-observer\n[extensions]\nbasicConstraints=critical,CA:TRUE\n"
        f"subjectAltName=IP:{ip}\n"
    )
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-config",
            str(config),
            "-out",
            str(cert),
            "-keyout",
            str(key),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return cert, key


def _observer_authentication(listener, context):
    with listener.accept()[0] as raw:
        raw.settimeout(10)
        assert raw.recv(8, socket.MSG_WAITALL) == struct.pack("!II", 8, 80877103)
        raw.sendall(b"S")
        try:
            with context.wrap_socket(raw, server_side=True) as peer, peer.makefile("rb") as wire:
                header = wire.read(4)
                if not header:
                    return None
                size = struct.unpack("!I", header)[0]
                assert 8 <= size <= 4096
                startup = wire.read(size - 4)
                assert b"user\0observer\0" in startup
                peer.sendall(b"R" + struct.pack("!II", 8, 3))
                assert wire.read(1) == b"p"
                size = struct.unpack("!I", wire.read(4))[0]
                assert 4 < size <= 4096
                return wire.read(size - 4)
        except ssl.SSLError:
            return None


def _observer_host_address(container):
    # Resolve these inside Docker. Native Linux also works through the bridge gateway.
    aliases = ("host.docker.internal", "host.lima.internal")
    resolved = subprocess.run(
        [DOCKER, "exec", container, "getent", "ahostsv4", *aliases],
        capture_output=True,
        text=True,
        timeout=5,
    ).stdout.split()
    if resolved:
        return resolved[0]
    gateways = subprocess.check_output(
        [
            DOCKER,
            "inspect",
            "--format",
            "{{range .NetworkSettings.Networks}}{{println .Gateway}}{{end}}",
            container,
        ],
        text=True,
        timeout=5,
    ).split()
    assert gateways, "the PostgreSQL container needs a route to the observer TLS test peer"
    return gateways[0]


def _bind_peer(listener, address):
    """Listen only where the PostgreSQL container connects, never on every interface."""
    try:
        listener.bind((address or "127.0.0.1", 0))
    except OSError as error:
        if error.errno != errno.EADDRNOTAVAIL:
            raise
        # The address belongs to a Docker VM (macOS), which forwards it to the host's loopback.
        listener.bind(("127.0.0.1", 0))


def _observer_psql(container, psql, env, trusted, address):
    flags = ["-XqAtw", "-c", "SELECT 1"]
    if not container:
        return subprocess.run([psql, *flags], env=env, capture_output=True, timeout=15)
    # PGHOST still supplies the identity for verify-full. PGHOSTADDR only routes TCP.
    pg_env = {name: value for name, value in env.items() if name.startswith("PG")}
    del pg_env["PGSSLROOTCERT"]
    pg_env["PGHOSTADDR"] = address
    variables = [item for name in pg_env for item in ("-e", name)]
    script = """ca=$(mktemp) || exit 1
trap 'rm -f "$ca"' EXIT
cat > "$ca" || exit 1
PGSSLROOTCERT="$ca" psql "$@"
"""
    return subprocess.run(
        [DOCKER, "exec", "-i", *variables, container, "sh", "-c", script, "sh", *flags],
        env={**os.environ, **pg_env},
        input=trusted.read_bytes(),
        capture_output=True,
        timeout=15,
    )


@pytest.mark.parametrize("peer", ["matching", "wrong-host", "untrusted-issuer"])
def test_live_observer_verifies_tls_before_password(tmp_path, monkeypatch, peer):
    container = os.environ.get("HEALTHOS_PG_DOCKER")
    openssl = shutil.which("openssl")
    psql = None
    if not container:
        psql = shutil.which("psql", path=os.environ.get("HEALTHOS_PG_BIN") or None)
    if not openssl or not (container or psql):
        _skip_or_fail("the observer TLS test needs host openssl and a PostgreSQL client")
    address = _observer_host_address(container) if container else None
    cert, key = _observer_certificate(
        openssl, tmp_path / "server", "127.0.0.2" if peer == "wrong-host" else "127.0.0.1"
    )
    trusted = (
        _observer_certificate(openssl, tmp_path / "unrelated", "127.0.0.1")[0]
        if peer == "untrusted-issuer"
        else cert
    )
    trust_dir = tmp_path / ".postgresql"
    trust_dir.mkdir()
    shutil.copyfile(trusted, trust_dir / "root.crt")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
        _bind_peer(listener, address)
        listener.listen(1)
        listener.settimeout(10)
        connection = tmp_path / "observer.json"
        connection.write_text(
            json.dumps(
                {
                    "host": "127.0.0.1",
                    "port": listener.getsockname()[1],
                    "database": "health",
                    "user": "observer",
                    "password": "synthetic-password",
                }
            )
        )
        connection.chmod(0o600)
        with monkeypatch.context() as comparison:
            comparison.setenv("HOME", str(tmp_path))
            comparison.setattr(
                drill, "child_env", lambda: {"PATH": os.environ["PATH"], "LC_ALL": "C"}
            )
            env = drill._comparison_env(connection, step_limit("compare"))
        observed = pool.submit(_observer_authentication, listener, context)
        result = _observer_psql(container, psql, env, trusted, address)
        assert result.returncode != 0  # The test peer stops at authentication.
        expected = b"synthetic-password\0" if peer == "matching" else None
        assert observed.result(timeout=15) == expected


def _command(client, tool, *args):
    if client.container:
        return [
            DOCKER,
            "exec",
            "-i",
            "-e",
            "PGUSER",
            "-e",
            "PGPASSWORD",
            client.container,
            tool,
            *args,
        ]
    return [str(Path(client.bin_dir) / tool), *args]


def _schema(url):
    return create_engine(make_url(url).set(drivername="postgresql+psycopg"))


def _query(connection, statement):
    value = connection.execute(text(statement)).scalar_one()
    return json.dumps(value, ensure_ascii=False) if isinstance(value, list) else str(value)


def _encrypt(gpg, home, key, payload, output):
    subprocess.run(
        [
            gpg,
            "--no-options",
            "--homedir",
            home,
            "--batch",
            "--quiet",
            "--yes",
            "--pinentry-mode",
            "loopback",
            "--passphrase-file",
            str(key),
            "--output",
            str(output),
            "--symmetric",
        ],
        input=payload,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=30,
        check=True,
    )


def _archive(client, *, schema_only):
    flags = ["--schema-only"] if schema_only else []
    return subprocess.check_output(
        _command(client, "pg_dump", *client.address, "-d", client.database, "-Fc", *flags),
        env=client.env,
        stderr=subprocess.PIPE,
        timeout=60,
    )


def _restore(client, database, spool):
    return subprocess.run(
        _command(
            client,
            "pg_restore",
            *client.address,
            "--dbname",
            database,
            *drill.RESTORE_FLAGS,
        ),
        stdin=spool,
        env=client.env,
        capture_output=True,
        timeout=60,
        check=True,
    )


@pytest.mark.parametrize(
    "change",
    ["matching", "missing-table", "extra-table", "third-count", "schema-only", "stamp"],
)
def test_restored_snapshot_must_match_before_migration(
    database_url,
    other_database_url,
    client_tools,
    tmp_path,
    monkeypatch,
    change,
):
    if (gpg := shutil.which("gpg")) is None:
        _skip_or_fail("GPG is required for encrypted drill evidence")
    source = _schema(database_url)
    target = _schema(other_database_url)
    try:
        _verify_pair(source, target, client_tools, tmp_path, monkeypatch, (change, gpg))
    finally:
        source.dispose()
        target.dispose()


def _verify_pair(source, target, client, tmp_path, monkeypatch, case):
    change, gpg = case
    with source.begin() as conn:
        conn.exec_driver_sql(SEED)
        heads = ["20261203_0057_plugin_read_src"]
        assert drill.read_snapshot(lambda statement: _query(conn, statement)) == (
            EXPECTED_COUNTS,
            heads,
        )
        source_identifier = str(
            conn.execute(text("SELECT system_identifier FROM pg_control_system()")).scalar_one()
        )
        changes = {
            "missing-table": 'DROP TABLE "fixture lab".versions',
            "extra-table": 'CREATE TABLE "fixture lab".unexpected(id int)',
            "third-count": "INSERT INTO \"fixture lab\".versions VALUES (10, '{}')",
            "stamp": "UPDATE public.alembic_version SET version_num='an_incompatible_stamp'",
        }
        if change in changes:
            conn.exec_driver_sql(changes[change])
    raw = _archive(client, schema_only=change == "schema-only")
    # Bind the actual changed dump. These cases must reach the SQL comparison.
    inventory = {
        "schema_version": 1,
        "backup_created_at": STAMP,
        "source_system_identifier": source_identifier,
        "source_database_name": client.database,
        "source_database_bytes": 1000,
        "alembic_heads": heads,
        "tables": EXPECTED_COUNTS,
        "dump_bytes": len(raw),
        "dump_sha256": hashlib.sha256(raw).hexdigest(),
    }
    dump = tmp_path / "synthetic.dump.gpg"
    key = tmp_path / "test-passphrase"
    key.write_text("test-only-symmetric-key\n", encoding="utf-8")
    key.chmod(0o600)
    with tempfile.TemporaryDirectory(prefix="b2-gpg-", dir="/tmp") as home:
        monkeypatch.setenv("GNUPGHOME", home)
        _encrypt(gpg, home, key, raw, dump)
        _encrypt(gpg, home, key, json.dumps(inventory).encode(), inventory_path(dump))
        _load_and_check(target, client, dump, key, (change, inventory))


def _load_and_check(target, client, dump, key, case):
    change, inventory = case
    with ExitStack() as stack, tempfile.TemporaryFile() as spool:
        directory = stack.enter_context(drill._directory(dump.parent))
        archive = stack.enter_context(drill._regular(directory, dump.name))
        password = stack.enter_context(drill._regular(directory, key.name, private=True))
        backup = drill.Backup(directory, dump.name, archive, password)
        companion = stack.enter_context(backup.open_inventory())
        with drill._plaintext(backup, companion) as decrypted, tempfile.TemporaryFile() as doc:
            for chunk in decrypted:
                doc.write(chunk)
            doc.seek(0)
            assert drill.read_inventory(doc) == inventory
        drill.spool_dump(backup, spool, drill.capacity_for(backup, inventory, 0), inventory)
        listing = subprocess.check_output(
            _command(client, "pg_restore", "--list"),
            stdin=spool,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        drill.validate_archive_database(listing, inventory["source_database_name"])
        spool.seek(0)
        _restore(client, target.url.database, spool)
    with target.begin() as conn:

        def query(statement):
            return _query(conn, statement)

        if change == "matching":
            assert drill.check_snapshot(query, inventory) == (
                inventory["tables"],
                inventory["alembic_heads"],
            )
            assert conn.execute(
                text('SELECT payload FROM "fixture lab".versions WHERE id=8')
            ).scalar_one() == {"revision": 2}
            assert conn.execute(text("SELECT current_database()")).scalar_one() != client.database
        else:
            with pytest.raises(RecoveryError, match="inventory_invalid"):
                drill.check_snapshot(query, inventory)
            if change == "schema-only":
                assert (
                    conn.execute(text("SELECT count(*) FROM public.alembic_version")).scalar_one()
                    == 0
                )


def test_clean_head_release_schema_and_legacy_empty_business_tables(database_url, migrated):
    engine = _schema(database_url)
    try:
        with engine.begin() as conn:
            tables, revisions = drill.check_snapshot(
                lambda statement: _query(conn, statement), None
            )
            assert {row["name"] for row in tables if row["schema"] == "public"} == {
                table.name for table in Base.metadata.tables.values()
            } | {"alembic_version"}
            # The repository's own head, not a literal that goes stale with the next migration.
            heads = ScriptDirectory.from_config(migrated).get_heads()
            assert len(heads) == 1
            assert revisions == heads
            assert all(row["rows"] == 0 for row in tables if row["name"] == "manual_measurements")
    finally:
        engine.dispose()
