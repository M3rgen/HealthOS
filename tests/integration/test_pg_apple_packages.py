"""Apple file packages and their downgrade in the migrated PostgreSQL schema."""

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from support.apple_import import chunks, count, run, xml, zipped
from support.apple_package_downgrade import check_package_downgrade

from app.models import AppleImportPackage, AppleImportPackageMember

pytestmark = pytest.mark.integration


async def test_apple_package_tables_refuse_update_delete_truncate(pg_sessions):
    member = "é" * (1024 - len("/export.xml")) + "/export.xml"
    receipt = await run(pg_sessions, chunks(zipped(xml(), member)))
    assert receipt["package"]["member_count"] == 1
    async with pg_sessions() as session:
        assert await session.scalar(select(AppleImportPackageMember.name)) == member
    for model in (AppleImportPackage, AppleImportPackageMember):
        table = model.__tablename__
        for statement in (
            f"UPDATE {table} SET id = id",
            f"DELETE FROM {table}",
            f"TRUNCATE {table} CASCADE",
        ):
            with pytest.raises(DBAPIError, match=f"{table} keeps every record"):
                async with pg_sessions.begin() as session:
                    await session.execute(text("SET LOCAL session_replication_role = replica"))
                    await session.execute(text(statement))
        assert await count(pg_sessions, model) == 1


@pytest.mark.parametrize("contents", ["empty", "package-only", "package-and-member"])
async def test_pg_apple_package_downgrade(pg_sessions, migrated, contents):
    await check_package_downgrade(pg_sessions, migrated, contents)
