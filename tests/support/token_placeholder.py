"""Invented Garmin exchanges from before migration 0064, and what it must leave of them."""

import asyncio
from datetime import UTC, datetime
from hashlib import sha256

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.garmin.exchange import REDACTED_BODY
from app.services.archive.provider_verification import verify_providers

STAMP = datetime(2092, 11, 7, 12, 0, tzinfo=UTC)
# Invented bytes, no credential and not shaped like one.
KEPT = b"invented token answer kept as received " * 30
REFUSED = b"\x00\xff invented refused answer \\ 'quoted'"
LATER = b"invented token answer nobody kept"
DATA = b'{"invented": "steps"}'

# id -> (kind, status, body, digest, size)
EXCHANGES = {
    1: ("token", 200, KEPT, sha256(KEPT).hexdigest(), len(KEPT)),
    2: ("steps", 200, DATA, sha256(DATA).hexdigest(), len(DATA)),
    3: ("token", 200, REDACTED_BODY, sha256(LATER).hexdigest(), len(LATER)),
    # Bodies that are not what the row says was received: another digest, another size.
    4: ("token", 200, b"invented, altered", sha256(b"invented, differs").hexdigest(), 17),
    5: ("token", 200, KEPT, sha256(KEPT).hexdigest(), len(KEPT) + 1),
    6: ("token", 401, REFUSED, sha256(REFUSED).hexdigest(), len(REFUSED)),
    # Another kind that carries a token's bytes, and one with a digest that does not match.
    7: ("sleep", 200, KEPT, sha256(KEPT).hexdigest(), len(KEPT)),
    8: ("sleep", 200, DATA, sha256(b"other").hexdigest(), len(DATA)),
}
REPLACED = (1, 6)
UNPROVEN = (4, 5)
_INSERT = text(
    "INSERT INTO garmin_api_responses (id, fetched_at, kind, context_id, method, path, query, "
    "request_sha256, attempt, status_code, headers, body, body_sha256, body_size, complete, "
    "error) VALUES (:id, :stamp, :kind, 'invented-run', 'GET', '/invented', NULL, :request, 0, "
    """:status, '{"content-type": "text/plain"}', :body, :digest, :size, :complete, NULL)"""
)


def sync_engine(url: str):
    return create_engine(url.replace("+asyncpg", "+psycopg").replace("+aiosqlite", ""))


def seed(engine, exchanges=EXCHANGES) -> None:
    with engine.begin() as connection:
        for identifier, (kind, status, body, digest, size) in exchanges.items():
            connection.execute(
                _INSERT,
                {
                    "id": identifier,
                    "stamp": STAMP,
                    "kind": kind,
                    "request": sha256(b"GET /invented").hexdigest(),
                    "status": status,
                    "body": body,
                    "digest": digest,
                    "size": size,
                    "complete": status == 200,
                },
            )


def rows(engine, table: str = "garmin_api_responses") -> list[dict]:
    with engine.connect() as connection:
        found = connection.execute(text(f"SELECT * FROM {table} ORDER BY id")).mappings()
        return [dict(row) for row in found]


def revision(engine) -> str:
    with engine.connect() as connection:
        return connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def assert_replaced(before: list[dict], after: list[dict]) -> None:
    """Exactly the proven token rows changed, and nothing of them but the body."""
    assert after == [
        {**row, "body": REDACTED_BODY} if row["id"] in REPLACED else row for row in before
    ]


def assert_ledger(engine, migration) -> None:
    ledger = rows(engine, migration.TABLE)
    assert [
        (row["table_name"], row["row_id"], row["revision"], row["body_sha256"], row["body_size"])
        for row in ledger
    ] == [
        ("garmin_api_responses", identifier, migration.revision, *EXCHANGES[identifier][3:])
        for identifier in REPLACED
    ]
    assert all(row["redacted_at"] and row["reason"] == migration.REASON for row in ledger)


def garmin_checks(url: str):
    """What ``healthos verify`` counts for Garmin on this database."""

    async def run():
        engine = create_async_engine(url)
        try:
            async with async_sessionmaker(engine)() as session:
                return (await verify_providers(session))["Garmin"]
        finally:
            await engine.dispose()

    return asyncio.run(run())


# --- PostgreSQL only ---

TRIGGERS = text(
    "SELECT c.relname, t.tgname, t.tgenabled::text, pg_get_triggerdef(t.oid), p.prosrc "
    "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_proc p ON p.oid = t.tgfoid "
    "WHERE NOT t.tgisinternal ORDER BY c.relname, t.tgname"
)


def trigger_rows(engine):
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(TRIGGERS)]


def execute(engine, *statements):
    with engine.begin() as connection:
        for statement in statements:
            connection.exec_driver_sql(statement)


def assert_guarded(engine, table):
    for replica in (False, True):
        for statement in (
            f"UPDATE {table} SET id = id",
            f"DELETE FROM {table}",
            f"TRUNCATE {table} CASCADE",
        ):
            with engine.connect() as connection:
                if replica:
                    connection.exec_driver_sql("SET LOCAL session_replication_role = replica")
                with pytest.raises(DBAPIError, match=f"{table} keeps every record"):
                    connection.exec_driver_sql(statement)
