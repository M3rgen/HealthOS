"""PostgreSQL receipt guards, downgrade exclusion and package round trip."""

import asyncio
import json
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZipFile

import pytest
from alembic import command
from asyncpg import CheckViolationError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from support.migration_chain import HEAD as CODE_HEAD
from test_package_import_schema import SOURCE_VERSION_CASES, SOURCE_VERSION_CHECK
from test_package_verify import sha
from test_package_verify_export import snapshot, verified

from app.services.archive.raw_history_verification import verify_guards
from scripts import verify_package as verifier

pytestmark = pytest.mark.integration
PARENT = "20261208_0060_no_replace"
HEAD = "20261208_0061_package_imports"
WHEN = datetime(2092, 1, 2, 12, 3, 4, 567890, tzinfo=UTC)
INSERT = (
    "INSERT INTO package_imports (manifest_sha256, format_version, source_app_version, "
    "source_alembic_heads, table_counts, result) VALUES (:digest, :format, :version, "
    "CAST(:heads AS json), CAST(:counts AS json), :result)"
)
VALUES = {
    "digest": sha(b"synthetic historical manifest"),
    "format": 1,
    "version": "0+unknown",
    "heads": json.dumps([PARENT]),
    "counts": '{"raw_api_responses":0}',
    "result": "passed",
}
DOWNGRADE_REFUSAL = (
    r"\Apackage_imports holds rows; downgrade refused / Makbuzlar varken göç geri alınamaz\Z"
)
GUARD_DEFINITIONS = {
    # PostgreSQL prints the events of a trigger in its own order: DELETE before UPDATE.
    "package_imports_append_only": "BEFORE DELETE OR UPDATE ON package_imports FOR EACH ROW",
    "package_imports_no_truncate": "BEFORE TRUNCATE ON package_imports FOR EACH STATEMENT",
}
TRIGGERS = text("""
    SELECT t.tgname, t.tgenabled::text, pg_get_triggerdef(t.oid), c.relname, t.oid
    FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND NOT t.tgisinternal ORDER BY t.oid
""")


async def _catalogue(sessions):
    async with sessions() as session:
        return (await session.execute(TRIGGERS)).all()


async def _assert_check_catalogue(sessions):
    async with sessions() as session:
        checks = await session.scalars(
            text(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'public.package_imports'::regclass AND contype = 'c'"
            )
        )
        assert set(checks) == {
            "ck_package_imports_id",
            "ck_package_imports_manifest_sha256",
            "ck_package_imports_format_version",
            "ck_package_imports_source_app_version",
            SOURCE_VERSION_CHECK,
            "ck_package_imports_source_alembic_heads",
            "ck_package_imports_table_counts",
            "ck_package_imports_result",
        }


async def test_pg_receipt_source_version_characters(pg_sessions):
    for version, stored in SOURCE_VERSION_CASES:
        values = {**VALUES, "version": version}
        async with pg_sessions() as session:
            if stored:
                result = await session.scalar(
                    text(INSERT + " RETURNING source_app_version"), values
                )
                assert result == version
            else:
                with pytest.raises(IntegrityError) as error:
                    await session.execute(text(INSERT), values)
                violation = error.value.orig.__cause__
                assert isinstance(violation, CheckViolationError)
                assert violation.constraint_name == SOURCE_VERSION_CHECK


async def _receipt_snapshot(sessions):
    async with sessions() as session:
        stamp = await session.scalar(text("SELECT version_num FROM alembic_version"))
        rows = (await session.execute(text("SELECT * FROM package_imports ORDER BY id"))).all()
        guards = (await session.execute(TRIGGERS)).all()
        sequence = await session.scalar(
            text("SELECT pg_get_serial_sequence('package_imports', 'id')")
        )
        return stamp, rows, guards, sequence


async def _test_refusals(sessions):
    for replica in (False, True):
        for sql in (
            "UPDATE package_imports SET id = id",
            "DELETE FROM package_imports",
            "TRUNCATE package_imports",
            "INSERT INTO package_imports SELECT * FROM package_imports "
            "ON CONFLICT(id) DO UPDATE SET result=excluded.result",
        ):
            async with sessions() as session:
                if replica:
                    await session.execute(text("SET LOCAL session_replication_role = replica"))
                with pytest.raises(DBAPIError, match="package_imports keeps every record"):
                    await session.execute(text(sql))
                await session.rollback()
    async with sessions() as session:
        with pytest.raises(DBAPIError, match="pk_package_imports"):
            await session.execute(text("INSERT INTO package_imports SELECT * FROM package_imports"))
        await session.rollback()
    for field, value in (
        ("digest", "A" * 64),
        ("digest", "a" * 63 + "é"),
        ("digest", "a" * 63),
        ("format", 0),
        ("version", ""),
        ("version", "v" * 129),
        ("result", "pending"),
        ("heads", "{}"),
        ("heads", "null"),
        ("counts", "[]"),
        ("counts", "null"),
    ):
        async with sessions() as session:
            with pytest.raises(DBAPIError):
                await session.execute(text(INSERT), {**VALUES, field: value})
            await session.rollback()


async def _test_guard_verification(sessions):
    async with sessions() as session:
        assert await verify_guards(session) == []
        await session.execute(
            text("ALTER TABLE package_imports ENABLE TRIGGER package_imports_append_only")
        )
        await session.execute(text("DROP TRIGGER package_imports_no_truncate ON package_imports"))
        errors = await verify_guards(session)
        assert any("package_imports.package_imports_append_only" in error for error in errors)
        assert "protective trigger missing: package_imports.package_imports_no_truncate" in errors
        await session.rollback()
    async with sessions() as session:
        assert await verify_guards(session) == []


def _race_insert_downgrade(database_url, config):
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        with ThreadPoolExecutor(max_workers=1) as pool, engine.connect() as writer:
            writer.execute(text(INSERT), VALUES)
            attempt = pool.submit(command.downgrade, config, PARENT)
            try:
                deadline = time.monotonic() + 1.8
                while not writer.scalar(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE database = "
                        "(SELECT oid FROM pg_database WHERE datname = current_database()) "
                        "AND relation = 'package_imports'::regclass AND NOT granted "
                        "AND mode = 'AccessExclusiveLock')"
                    )
                ):
                    assert not attempt.done() and time.monotonic() < deadline
                    time.sleep(0.01)
                writer.commit()
            finally:
                writer.rollback()
            with pytest.raises(RuntimeError, match=DOWNGRADE_REFUSAL):
                attempt.result(timeout=5)
    finally:
        engine.dispose()


@pytest.mark.timeout(300)
async def test_pg_guard_modes_and_roundtrip(database_url, pg_sessions, migrated, tmp_path):
    await asyncio.to_thread(command.downgrade, migrated, PARENT)
    siblings = await _catalogue(pg_sessions)
    await asyncio.to_thread(command.upgrade, migrated, HEAD)
    await _assert_check_catalogue(pg_sessions)
    stamp, rows, guards, sequence = await _receipt_snapshot(pg_sessions)
    assert stamp == HEAD and rows == [] and sequence == "public.package_imports_id_seq"
    assert [row for row in guards if row.relname != "package_imports"] == siblings
    added = {row.tgname: row for row in guards if row.relname == "package_imports"}
    assert set(added) == set(GUARD_DEFINITIONS)
    for name, definition in GUARD_DEFINITIONS.items():
        row = added[name]
        assert row[1] == "A"
        assert definition in row[2].replace("public.", "")
        assert row[2].endswith("EXECUTE FUNCTION healthos_refuse_change()")

    await asyncio.to_thread(command.downgrade, migrated, PARENT)
    assert await _catalogue(pg_sessions) == siblings
    await asyncio.to_thread(command.upgrade, migrated, HEAD)
    await asyncio.to_thread(_race_insert_downgrade, database_url, migrated)
    async with pg_sessions.begin() as session:
        historical = INSERT.replace(
            "(manifest_sha256", "(id, imported_at, manifest_sha256"
        ).replace("VALUES (", "VALUES (701, :imported_at, ")
        await session.execute(text(historical), {**VALUES, "imported_at": WHEN})
    before = await _receipt_snapshot(pg_sessions)
    first, historical = before[1]
    assert first.id == 1 and historical.id == 701
    assert historical.imported_at == WHEN
    assert first.manifest_sha256 == historical.manifest_sha256 == VALUES["digest"]
    assert historical.table_counts == {"raw_api_responses": 0}
    assert historical.source_alembic_heads == [PARENT]
    await _test_refusals(pg_sessions)
    with pytest.raises(RuntimeError, match=DOWNGRADE_REFUSAL):
        await asyncio.to_thread(command.downgrade, migrated, PARENT)
    assert await _receipt_snapshot(pg_sessions) == before

    # The guard verification and the package export compare the database with the code's
    # guards and catalogue, so they run at the code's head: since 0063 (new guard functions,
    # the civil-day index table) a database left at 0061 is reported as behind, truthfully.
    # The receipts, their guards and sequence come through unchanged; later migrations change
    # other tables' triggers (0063: the civil-day index sync and the daily invalidation).
    await asyncio.to_thread(command.upgrade, migrated, "head")
    at_head = await _receipt_snapshot(pg_sessions)
    assert at_head[0] == CODE_HEAD and (at_head[1], at_head[3]) == (before[1], before[3])
    own = [row for row in before[2] if row.relname == "package_imports"]
    assert [row for row in at_head[2] if row.relname == "package_imports"] == own
    before = at_head
    await _test_guard_verification(pg_sessions)
    path = tmp_path / "receipt.zip"
    script = tmp_path / "verify_package.py"
    shutil.copyfile(Path(verifier.__file__), script)
    digest = await snapshot(pg_sessions, path)
    assert "Verified against the supplied manifest digest" in await verified(script, path, digest)
    with ZipFile(path) as archive:
        rows = archive.read("tables/provenance/package_imports/part-0001.jsonl").splitlines()
        assert len(rows) == 2
        row = json.loads(rows[-1])
        assert row["id"] == 701 and row["imported_at"] == "2092-01-02T12:03:04.567890+00:00"
        assert row["table_counts"] == {"raw_api_responses": 0}
        assert row["manifest_sha256"] == VALUES["digest"]
    assert await _receipt_snapshot(pg_sessions) == before
