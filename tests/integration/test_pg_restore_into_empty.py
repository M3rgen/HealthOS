"""PostgreSQL and cold Compose checks with disposable, invented archives."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from alembic import command
from identity_records import HEART, STEPS, heart, steps, store
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.metric_history import prepared
from support.migration_chain import HEAD
from support.pg_client import DOCKER
from support.pg_client import client_tools as client_tools
from support.plans import sample
from test_pg_backup_restore_roundtrip import (
    PROCESS_GUARD,
    _alembic_version,
    _assert_restored_guards,
    _seed_activity_files,
    _table_digests,
)

from app.core.config import get_settings
from app.schemas.plan import PlanStateBody
from app.services.archive.raw_history_verification import verify_guards
from app.services.operations.metric_history_store import MetricHistoryStore
from app.services.operations.plans import import_document, put_state
from scripts import verify_compose as smoke
from scripts.backup_files import inventory_path
from scripts.restore_archive import MESSAGES, RESTORE_FLAGS

pytestmark = pytest.mark.integration
OLD_REVISION = "20261122_0047"

SENTINELS = {
    "empty": "SELECT 1",
    "ordinary": "CREATE TABLE public.saved(value int); INSERT INTO public.saved VALUES (91)",
    "other_schema": "CREATE SCHEMA saved; CREATE TABLE saved.items(id int PRIMARY KEY)",
    "stamp_only": "CREATE TABLE alembic_version(version_num text); "
    "INSERT INTO alembic_version VALUES ('invented_stamp')",
    "materialized_view": "CREATE MATERIALIZED VIEW public.saved AS SELECT 17 AS value",
    "sequence": "CREATE SEQUENCE saved; SELECT setval('saved', 12)",
    "large_object": "SELECT lo_from_bytea(0, convert_to('fixture', 'UTF8'))",
    "extension": "CREATE EXTENSION hstore",
}


@asynccontextmanager
async def _sessions(url: str) -> AsyncIterator[async_sessionmaker]:
    engine = create_async_engine(url)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


def _restore_custom_dump(client, target_url: str, tmp_path: Path) -> None:
    target = make_url(target_url).database
    assert target and target != client.database
    dump = Path("/tmp" if client.container else tmp_path) / f"{target}.dump"
    try:
        client.run(
            "pg_dump",
            *client.address,
            "-d",
            client.database,
            "--format=custom",
            "--file",
            str(dump),
            timeout=PROCESS_GUARD,
        )
        client.run(
            "pg_restore",
            *client.address,
            "-d",
            target,
            *RESTORE_FLAGS,
            str(dump),
            timeout=PROCESS_GUARD,
        )
    finally:
        if client.container:
            client.run("rm", "-f", str(dump))
        else:
            dump.unlink(missing_ok=True)


async def test_custom_dump_restores_every_public_table_into_empty_pg(
    pg_sessions, client_tools, other_database_url, tmp_path
):
    await store(pg_sessions, HEART, heart(60))
    await store(pg_sessions, HEART, heart(61))
    await store(pg_sessions, STEPS, steps(120))
    await _seed_activity_files(pg_sessions)
    history = MetricHistoryStore(pg_sessions)
    await history.append(prepared())
    await history.append(prepared(2, value=float.fromhex("0x0.0000000000001p-1022")))
    async with pg_sessions.begin() as session:
        await import_document(session, {"schema": 1})
        await import_document(session, sample())
        await put_state(
            session, PlanStateBody(start_date="2026-01-01", checked_item_ids=["example-grain"])
        )

    before = await _table_digests(pg_sessions)
    assert before["plugin_metric_results"][0] == 2
    assert before["plan_versions"][0] == 2 and before["plan_state"][0] == 1
    assert before["garmin_activity_file_results"][0] == 3
    _restore_custom_dump(client_tools, other_database_url, tmp_path)
    async with _sessions(other_database_url) as restored:
        assert await _table_digests(restored) == before
        async with restored() as session:
            assert await verify_guards(session) == []
        await _assert_restored_guards(restored)


@pytest.fixture
def old_archive(alembic_config, client_tools):
    command.upgrade(alembic_config, OLD_REVISION)
    client_tools.psql(
        "INSERT INTO manual_measurements (id, metric, value, measured_at) "
        "VALUES (gen_random_uuid(), 'muscle', 41.5, '2026-01-01T10:00:00Z')"
    )
    return client_tools


@pytest.fixture
def upgraded_restore(old_archive, other_database_url, alembic_config, monkeypatch, tmp_path):
    _restore_custom_dump(old_archive, other_database_url, tmp_path)
    target = make_url(other_database_url).database
    revision = old_archive.run(
        "psql",
        *old_archive.address,
        "-d",
        target,
        "-XAtc",
        "SELECT version_num FROM alembic_version",
    )
    assert revision.stdout.strip() == OLD_REVISION
    with monkeypatch.context() as settings:
        settings.setenv("DATABASE_URL", other_database_url)
        get_settings.cache_clear()
        try:
            command.upgrade(alembic_config, "head")
        finally:
            get_settings.cache_clear()
    return other_database_url


async def test_old_dump_upgrades_to_head_after_restore_into_empty_pg(upgraded_restore):
    async with _sessions(upgraded_restore) as restored:
        assert await _alembic_version(restored) == HEAD
        async with restored() as session:
            rows = await session.execute(text("SELECT metric, value FROM manual_measurements"))
            assert rows.all() == [("muscle", 41.5)]
            assert await verify_guards(session) == []
        with pytest.raises(DBAPIError, match="keeps every record: DELETE refused"):
            async with restored.begin() as session:
                await session.execute(text("DELETE FROM manual_measurements"))


@pytest.fixture
def cold_release():
    image = os.environ.get("HEALTHOS_PG_COLD_IMAGE")
    if not image:
        if os.environ.get("HEALTHOS_REQUIRE_COLD_COMPOSE") == "1":
            pytest.fail("set HEALTHOS_PG_COLD_IMAGE to the locally prepared app release")
        pytest.skip("cold Compose gate needs HEALTHOS_PG_COLD_IMAGE and prepared release images")
    assert shutil.which("docker") is not None
    return image


@pytest.fixture
def machine(tmp_path, cold_release):
    target = smoke.ColdSmoke(tmp_path / "install", dict(os.environ), cold_release)
    target.prepare()
    try:
        yield target
    finally:
        target.cleanup()


def _custom_bytes(client):
    docker = [DOCKER, "exec", "-e", "PGUSER", "-e", "PGPASSWORD", client.container]
    command = [*docker, "pg_dump"] if client.container else [str(Path(client.bin_dir) / "pg_dump")]
    return subprocess.check_output(
        [*command, *client.address, "-d", client.database, "--format=custom"],
        env=client.env,
        timeout=PROCESS_GUARD,
    )


@pytest.mark.parametrize("inventory", ["absent", "damaged"])
def test_old_encrypted_archive_upgrades(machine, old_archive, tmp_path, inventory):
    assert shutil.which("age") and shutil.which("age-keygen")
    key = tmp_path / "synthetic-identity"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True, timeout=15)
    recipient = subprocess.check_output(
        ["age-keygen", "-y", str(key)], text=True, timeout=15
    ).strip()
    key.chmod(0o600)
    dump = tmp_path / '- archive $ " old.dump.age'
    subprocess.run(
        ["age", "--recipient", recipient, "--output", str(dump)],
        input=_custom_bytes(old_archive),
        check=True,
        timeout=PROCESS_GUARD,
    )
    argv = machine.argv(dump, key)
    if inventory == "damaged":
        inventory_path(dump).write_bytes(b"damaged encrypted inventory")
        smoke._drill_command(argv, machine.env, expected=1)
        assert not (machine.state() / "ready.json").exists()
        assert not (machine.install / "backup-status").exists()
        smoke._drill_command(argv, machine.env, expected=2)
        return
    smoke._drill_command(argv, machine.env)
    receipt = machine.receipt()
    assert receipt["before_migration"] == [OLD_REVISION]
    assert receipt["content"] == "restored_unverified"
    assert receipt["source"] is None
    assert not (machine.install / "backup-status").exists()
    identifier = machine.open_postgres()
    counts_before = smoke._snapshot_counts(identifier, "health", machine.env)
    machine.handoff("--action", "restore-plugins", "--identity-file", str(key), expected=2)
    assert smoke._snapshot_counts(identifier, "health", machine.env) == counts_before

    def query(sql):
        return smoke._snapshot_probe(identifier, "health", sql, machine.env).strip()

    assert query("SELECT version_num FROM public.alembic_version") == HEAD
    assert query("SHOW autovacuum") == "on"
    # psql renders the Numeric(12, 4) column at its declared scale.
    assert query("SELECT metric, value FROM public.manual_measurements") == "muscle|41.5000"
    assert query("SELECT system_identifier FROM pg_control_system()") == receipt["target"][0]
    with pytest.raises(subprocess.CalledProcessError, match="psql") as refused:
        query("DELETE FROM public.manual_measurements")
    assert "keeps every record: DELETE refused" in refused.value.stderr


# Prints automatic vacuum around the core jobs; "locked" adds a lock no migration gets past.
WATCHED = """
import sys
from scripts import restore_archive as cli

fault = sys.argv.pop(1)
job, resume = cli.Target.job, cli.Target.resume_autovacuum

def show(self, when):
    print("autovacuum", when, self.sql("SHOW autovacuum;"), flush=True)

def watched(self, task, **kwargs):
    if task.role in ("migrate", "verify"):
        show(self, "before " + task.role)
    if task.role == "migrate" and fault == "locked":
        lock = "BEGIN; LOCK TABLE public.raw_health_data IN SHARE UPDATE EXCLUSIVE MODE; "
        options = ("-d", self.check(), "psql", *cli.SOCKET_OPTIONS)
        self.engine.run("exec", *options, "-c", lock + "SELECT pg_sleep(600)")
    try:
        return job(self, task, **kwargs)
    finally:
        if task.role == "migrate":
            show(self, "after migrate")

def resumed(self):
    resume(self)
    show(self, "resumed")

cli.Target.job, cli.Target.resume_autovacuum = watched, resumed
sys.exit(cli.main(sys.argv[1:]))
"""


@pytest.mark.parametrize("fault", ["none", "locked"])
def test_automatic_vacuum_is_off_only_until_the_migrations_end(
    machine, old_archive, tmp_path, fault
):
    dump, key = tmp_path / "old.dump", tmp_path / "unused"
    dump.write_bytes(_custom_bytes(old_archive))
    argv = [fault, *machine.argv(dump, key)]
    del argv[argv.index("--passphrase-file") : argv.index("--")]
    output = smoke._drill_command(argv, machine.env, wrapper=WATCHED, expected=int(fault != "none"))
    seen = [line for line in output.splitlines() if line.startswith("autovacuum ")]
    during = ["autovacuum before migrate off", "autovacuum after migrate off"]
    if fault == "none":
        assert seen == [*during, "autovacuum resumed on", "autovacuum before verify on"]
        identifier = machine.open_postgres()
        shown = smoke._snapshot_probe(identifier, "health", "SHOW autovacuum", machine.env)
        assert shown.strip() == "on"
        return
    # The migration was refused: the staged server is stopped and its volume is kept.
    assert seen == during
    staged = machine.staged()
    assert not staged["State"]["Running"]
    (volume,) = (mount["Name"] for mount in staged["Mounts"] if mount["Type"] == "volume")
    # Any server started on that volume has automatic vacuum: the volume never said off.
    identifier = smoke.docker(
        *("run", "--detach", "--rm", "--network", "none", "--memory", "2g"),
        *("--volume", volume + ":/var/lib/postgresql/data", staged["Image"]),
        env=machine.env,
        capture=True,
    ).stdout.strip()
    try:
        smoke.docker(
            *("exec", identifier, "sh", "-ec"),
            "for i in $(seq 1 50); do pg_isready -h 127.0.0.1 -U health -d health && exit; "
            "sleep 1; done; exit 1",
            env=machine.env,
            capture=True,
        )
        shown = smoke._snapshot_probe(identifier, "health", "SHOW autovacuum", machine.env)
        assert shown.strip() == "on"
    finally:
        smoke.docker("rm", "--force", identifier, env=machine.env, capture=True)


def _sentinel_database(target, case):
    env = {**target.env, "POSTGRES_PASSWORD": target.owner}
    identifier = smoke.docker(
        "run",
        "--detach",
        "--name",
        target.project + "-sentinel",
        "--label",
        "com.docker.compose.project=" + target.project,
        "--env",
        "POSTGRES_PASSWORD",
        "--env",
        "POSTGRES_USER=health",
        "--env",
        "POSTGRES_DB=health",
        smoke.compose_image("postgres"),
        env=env,
        capture=True,
    ).stdout.strip()
    # The postgres image declares PGDATA a VOLUME: this container obtained that anonymous
    # volume from the daemon, so it is the fixture's own to remove after its container.
    for mount in smoke._inspect_owned(target.env, "container", identifier)["Mounts"]:
        if mount["Type"] == "volume":
            target.record_volume(mount["Name"])
    # Readiness over TCP, so the entrypoint's socket-only initializer cannot pass.
    smoke.docker(
        "exec",
        identifier,
        "sh",
        "-ec",
        "for i in $(seq 1 50); do pg_isready -h 127.0.0.1 -U health -d health && exit; "
        "sleep 1; done; exit 1",
        env=env,
        capture=True,
    )
    smoke._snapshot_probe(identifier, "health", SENTINELS[case], env)
    return identifier


def _sentinel_proof(target, identifier):
    obj = smoke._inspect_owned(target.env, "container", identifier)
    snapshot = smoke.docker(
        "exec",
        identifier,
        "pg_dump",
        "-U",
        "health",
        "-d",
        "health",
        env=target.env,
        capture=True,
    ).stdout
    dump = [
        row for row in snapshot.splitlines() if not row.startswith(("\\restrict ", "\\unrestrict "))
    ]
    roles = smoke._snapshot_probe(
        identifier,
        "health",
        "SELECT row_to_json(r) FROM pg_catalog.pg_authid r ORDER BY rolname",
        target.env,
    )
    return obj["Id"], obj["Image"], obj["Mounts"], obj["State"]["StartedAt"], dump, roles


@pytest.mark.parametrize("case", list(SENTINELS))
def test_public_command_refuses_running_installation(machine, tmp_path, case):
    identifier = _sentinel_database(machine, case)
    before = _sentinel_proof(machine, identifier)
    dump = tmp_path / "fixture.dump"
    dump.write_bytes(b"PGDMP")
    refused = subprocess.run(
        [sys.executable, "-m", "scripts.restore_archive", *machine.argv(dump, tmp_path / "unused")],
        cwd=smoke.ROOT,
        env=machine.env,
        timeout=60,
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused.returncode == 2 and MESSAGES["target_changed"] in refused.stderr
    assert _sentinel_proof(machine, identifier) == before
    assert not machine.state().exists()
    assert set(machine.project_resources("container")) == {identifier}
