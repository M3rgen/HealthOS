"""``scripts/backup.sh`` then ``scripts/restore.sh`` against a real PostgreSQL server.

The Compose CLI is the one thing replaced: a small ``docker`` shim runs the real ``pg_dump``,
``pg_restore``, ``psql``, ``dropdb`` and ``createdb`` client tools, connecting to the test
server as the scripts' containers would. Encryption, restore and every table's content are
real. Client tools: ``HEALTHOS_PG_DOCKER`` names a container on the same server (its own
binaries run through the real Docker CLI); otherwise ``HEALTHOS_PG_BIN``, otherwise
``pg_dump`` on ``PATH``, and they must be able to dump this server's major version.
``restore.sh`` needs a server built with libxml. ``HEALTHOS_REQUIRE_PG_CLIENT=1`` turns
any of these missing into a failure instead of a skip.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

import pytest
from fit_factory import track_activity
from identity_records import HEART, STEPS, heart, steps, store
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.garmin_files import NOW, seed_activities
from support.metric_history import METRIC, OWNER, prepared
from support.pg_client import DOCKER, _Client, _skip_or_fail
from support.pg_client import client_tools as client_tools
from support.plans import sample

from app.models.garmin import GarminRawRecord
from app.schemas.plan import PlanStateBody
from app.services.archive.raw_history_verification import verify_guards
from app.services.operations.metric_history_store import MetricHistoryStore
from app.services.operations.plans import import_document, put_state
from app.services.providers.garmin_file_archive import FileOutcome, store_file_result

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
BASH = shutil.which("bash")
GPG = shutil.which("gpg")
PROCESS_GUARD = 180
# gpg-agent's socket path must be short; pytest's macOS tmp_path is too long.
SHORT_TMP = "/tmp" if Path("/tmp").is_dir() else None
DOCKER_SHIM = r"""#!/usr/bin/env bash
set -euo pipefail
client() {
  tool="$1"
  shift
  if [ -n "${PG_DOCKER:-}" ]; then
    exec "$REAL_DOCKER" exec -i -e PGUSER -e PGPASSWORD "$PG_DOCKER" "$tool" "$@"
  fi
  exec "$PG_BIN/$tool" "$@"
}
if [ "$1" = compose ] && [ "$2" = --profile ]; then
  # compose --profile backup run --rm -T backup: the dump the backup service streams.
  client pg_dump --format=custom --compress=9 --dbname="$SOURCE_DB"
fi
# compose exec -T postgres TOOL ARGS...
[ "$1 $2 $3 $4" = "compose exec -T postgres" ]
shift 4
tool="$1"
shift
# The synthetic server has a different database name and data directory.
if [ "$tool" = df ]; then
  exec df -Pk "$HOME"
fi
args=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    -U) shift 2 ;;  # compose user `health`; the test server's PGUSER is used instead
    -d)
      # The scripts name the live database `health`; here it is this test's database.
      if [ "$2" = health ]; then args+=(-d "$SOURCE_DB"); else args+=(-d "$2"); fi
      shift 2 ;;
    "SELECT pg_database_size('health')")
      args+=("SELECT pg_database_size(current_database())"); shift ;;
    *) args+=("$1"); shift ;;
  esac
done
client "$tool" "${args[@]}"
"""


@pytest.fixture
def restore_client_tools(client_tools) -> _Client:
    if client_tools.psql("SELECT xml_is_well_formed('<a/>')", check=False).returncode != 0:
        _skip_or_fail("restore.sh needs a server built with libxml (query_to_xml)")
    return client_tools


def _run(script: str, env: dict[str, str], *args: str) -> str:
    result = subprocess.run(
        [BASH, str(ROOT / "scripts" / script), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=PROCESS_GUARD,
    )
    assert result.returncode == 0, f"{script} failed:\n{result.stderr}\n{result.stdout}"
    return result.stdout


async def _table_digests(sessions) -> dict[str, tuple[int, str]]:
    """Every table in public: row count and a digest of its rows."""
    async with sessions() as session:
        await session.execute(text("SET TIME ZONE 'UTC'"))  # one rendering of timestamptz
        names = list(
            await session.scalars(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
                    "ORDER BY table_name"
                )
            )
        )
        digests: dict[str, tuple[int, str]] = {}
        for name in names:
            row = (
                await session.execute(
                    text(
                        f"SELECT count(*), md5(coalesce(string_agg(t::text, $$,$$ "
                        f'ORDER BY t::text), $$$$)) FROM public."{name}" t'
                    )
                )
            ).one()
            digests[name] = (row[0], row[1])
    return digests


@pytest.mark.skipif(BASH is None or GPG is None, reason="bash and gpg are required")
async def test_encrypted_backup_restores_every_table_identically(
    pg_sessions, database_url, restore_client_tools, tmp_path
):
    await store(pg_sessions, HEART, heart(60))
    await store(pg_sessions, HEART, heart(61))  # a second version: raw_health_data_versions
    await store(pg_sessions, STEPS, steps(120))
    await _seed_activity_files(pg_sessions)
    history = MetricHistoryStore(pg_sessions)
    first = await history.append(prepared())
    second = await history.append(prepared(2, value=float.fromhex("0x0.0000000000001p-1022")))
    original_history = await _metric_snapshot(pg_sessions)
    assert (first.result_version, second.result_version) == (1, 2)
    async with pg_sessions.begin() as session:
        await import_document(session, {"schema": 1})
        await import_document(session, sample())
        await put_state(
            session, PlanStateBody(start_date="2026-01-01", checked_item_ids=["example-grain"])
        )

    url = make_url(database_url)
    target = f"healthos_restore_{uuid.uuid4().hex[:10]}"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(DOCKER_SHIM, encoding="utf-8")
    docker.chmod(0o755)
    key_file = tmp_path / "backup.key"
    key_file.write_text("synthetic-passphrase-for-a-throwaway-archive\n", encoding="utf-8")
    key_file.chmod(0o600)
    gnupg = Path(tempfile.mkdtemp(prefix="hos-gpg-", dir=SHORT_TMP))
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GNUPGHOME": str(gnupg),
        "BACKUP_HOST_DIR": str(tmp_path / "backups"),
        "BACKUP_STATUS_HOST_DIR": str(tmp_path / "status"),
        "BACKUP_KEY_FILE": str(key_file),
        "BACKUP_MIN_FREE_MB": "0",
        "PG_BIN": restore_client_tools.bin_dir,
        "PG_DOCKER": restore_client_tools.container,
        "REAL_DOCKER": DOCKER,
        "PGUSER": url.username or "postgres",
        "PGPASSWORD": url.password or "",
        "SOURCE_DB": url.database or "",
    }
    if restore_client_tools.container:
        # Reach the real daemon: HOME is the sandbox here, the CLI's config is the user's.
        env["DOCKER_CONFIG"] = os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))
        env |= {k: os.environ[k] for k in ("DOCKER_HOST", "DOCKER_CONTEXT") if k in os.environ}
    else:
        env |= {"PGHOST": url.host or "", "PGPORT": str(url.port or 5432)}
    try:
        before = await _table_digests(pg_sessions)
        assert before["plugin_metric_results"][0] == 2
        assert before["plan_versions"][0] == 2 and before["plan_state"][0] == 1
        assert before["garmin_activity_files"][0] == 1
        assert before["garmin_tracks"][0] == 1
        assert before["garmin_activity_file_results"][0] == 3
        written = (await asyncio.to_thread(_run, "backup.sh", env)).strip().splitlines()[-1]
        backup = Path(written) if Path(written).is_absolute() else ROOT / written
        assert backup.suffix == ".gpg" and backup.read_bytes()[:5] != b"PGDMP"

        output = await asyncio.to_thread(_run, "restore.sh", env, str(backup), target)
        report = [line.split("\t") for line in output.splitlines() if line.count("\t") == 3]
        assert report[0] == ["table", "restored", "live", "comparison"]
        assert {row[3] for row in report[1:]} == {"equal"}
        assert {row[0] for row in report[1:]} == set(before)
        assert f"Alembic revision: {await _alembic_version(pg_sessions)}" in output

        restored_url = url.set(database=target)
        engine = create_async_engine(restored_url.render_as_string(hide_password=False))
        try:
            restored = async_sessionmaker(engine, expire_on_commit=False)
            assert await _table_digests(restored) == before
            async with restored() as session:
                assert await verify_guards(session) == []
            await _assert_restored_guards(restored)
            assert await _metric_snapshot(restored) == original_history
            restored_history = MetricHistoryStore(restored)
            replay = await restored_history.page(OWNER, METRIC, first.window_key, None, "full", 4)
            assert replay.items == (second, first) and replay.next_cursor is None
            assert await restored_history.append(prepared()) == first
            continuation = prepared(3, value=7.875)
            assert (
                (await restored_history.append(continuation)).id
                == (await history.append(continuation)).id
                == second.id + 1
            )
            latest = await restored_history.page(OWNER, METRIC, first.window_key, None, "full", 1)
            assert latest.items[0].result_version == 3
        finally:
            await engine.dispose()
    finally:
        await asyncio.to_thread(
            restore_client_tools.run, "dropdb", *restore_client_tools.address, "--if-exists", target
        )
        shutil.rmtree(gnupg, ignore_errors=True)


async def _alembic_version(sessions) -> str:
    async with sessions() as session:
        return await session.scalar(text("SELECT version_num FROM alembic_version"))


async def _seed_activity_files(pg_sessions):
    await seed_activities(pg_sessions, 3)
    outcomes = {
        "1": FileOutcome("downloaded", track_activity(5)),
        "2": FileOutcome("not_found"),
        "3": FileOutcome("invalid", None, "not_fit", "b" * 64, 20),
    }
    async with pg_sessions.begin() as session:
        for row in await session.scalars(
            select(GarminRawRecord).where(GarminRawRecord.kind == "activities")
        ):
            await store_file_result(session, row.id, row.key, outcomes[row.key], NOW)


async def _assert_restored_guards(restored):
    # The immutable guards must survive the dump for both old and new archives.
    for table in (
        "raw_health_data",
        "plugin_metric_results",
        "plan_versions",
        "garmin_activity_files",
        "garmin_activity_file_results",
    ):
        with pytest.raises(DBAPIError):
            async with restored.begin() as session:
                await session.execute(text(f"DELETE FROM {table}"))


async def _metric_snapshot(sessions):
    async with sessions() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, result_version, encode(float8send(value), 'hex'), "
                    "parameters, inputs, evidence, coverage, selection "
                    "FROM public.plugin_metric_results ORDER BY id"
                )
            )
        ).all()
        indexes = (
            await session.execute(
                text(
                    "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' "
                    "AND tablename = 'plugin_metric_results' ORDER BY indexname"
                )
            )
        ).all()
        assert {name for name, _ in indexes} == {
            "pk_plugin_metric_results",
            "uq_plugin_metric_version",
            "uq_plugin_metric_input",
            "ix_plugin_metric_history",
        }
        return rows, indexes
