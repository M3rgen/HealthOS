"""Verify the Apple package downgrade against a migrated database."""

import pytest
from alembic import command
from sqlalchemy import bindparam, inspect, text

from app.models import AppleImportPackage, AppleImportPackageMember
from app.services.archive.raw_history_verification import verify_guards
from support.apple_import import chunks, count, run, xml, zipped
from support.migration_chain import APPLE_PACKAGE_TABLES, APPLE_PACKAGES, SLEEP_CHOICES


async def package_guards(session):
    connection = await session.connection()
    if connection.dialect.name == "postgresql":
        sql = """
            SELECT c.relname, t.tgname, t.tgenabled, pg_get_triggerdef(t.oid), p.prosrc
            FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_proc p ON p.oid = t.tgfoid
            WHERE NOT t.tgisinternal AND n.nspname = current_schema() AND c.relname IN :tables
            ORDER BY c.relname, t.tgname
        """
    else:
        sql = """
            SELECT tbl_name, name, sql FROM sqlite_master
            WHERE type = 'trigger' AND tbl_name IN :tables ORDER BY tbl_name, name
        """
    statement = text(sql).bindparams(bindparam("tables", expanding=True))
    return (await session.execute(statement, {"tables": sorted(APPLE_PACKAGE_TABLES)})).all()


async def check_package_downgrade(sessions, config, contents):
    command.downgrade(config, APPLE_PACKAGES)
    if contents == "empty":
        command.downgrade(config, SLEEP_CHOICES)
        async with sessions() as session:
            connection = await session.connection()
            tables = await connection.run_sync(lambda conn: inspect(conn).get_table_names())
            assert not APPLE_PACKAGE_TABLES.intersection(tables)
            assert await session.scalar(text("SELECT version_num FROM alembic_version")) == (
                SLEEP_CHOICES
            )
        return

    body = xml()
    members = int(contents == "package-and-member")
    receipt = await run(sessions, chunks(zipped(body) if members else body))
    assert receipt["package"]["members_listed"] == members
    async with sessions() as session:
        guards = await package_guards(session)
    assert len(guards) == 4
    with pytest.raises(RuntimeError, match="apple_import_packages holds rows; downgrade refused"):
        command.downgrade(config, SLEEP_CHOICES)
    async with sessions() as session:
        assert await session.scalar(text("SELECT version_num FROM alembic_version")) == (
            APPLE_PACKAGES
        )
        connection = await session.connection()
        tables = await connection.run_sync(lambda conn: inspect(conn).get_table_names())
        assert APPLE_PACKAGE_TABLES <= set(tables)
        assert await package_guards(session) == guards
    assert await count(sessions, AppleImportPackage) == 1
    assert await count(sessions, AppleImportPackageMember) == members

    command.upgrade(config, "head")
    async with sessions() as session:
        assert await verify_guards(session) == []

    next_receipt = await run(sessions, chunks(zipped(xml(2))))
    assert next_receipt["status"] == "done"
    assert next_receipt["package"]["members_listed"] == 1
    assert await count(sessions, AppleImportPackage) == 2
    assert await count(sessions, AppleImportPackageMember) == members + 1
