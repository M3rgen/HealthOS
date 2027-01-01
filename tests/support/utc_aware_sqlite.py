"""An in-memory SQLite archive whose timestamp columns read back as UTC-aware datetimes.

SQLite stores ``DateTime(timezone=True)`` as text and returns naive values, which the
projection builders (written for PostgreSQL's ``timestamptz``) cannot compare with their
own aware cursors. Every value these tests write is UTC, so attaching UTC on read restores
exactly what was written. The fixture always opens SQLite, also under
``HEALTHOS_TEST_BACKEND=postgres``: the PostgreSQL behaviour of the same builders is in
tests/integration.
"""

from datetime import UTC

import pytest_asyncio
from sqlalchemy import URL
from sqlalchemy.dialects.sqlite import DATETIME
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.types import DateTime

from support.sqlite_schema import schema_image


class _AwareDateTime(DATETIME):
    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)

        def aware(value):
            value = process(value) if process is not None else value
            if value is not None and value.tzinfo is None:
                return value.replace(tzinfo=UTC)
            return value

        return aware


@pytest_asyncio.fixture
async def aware_sessions():
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=":memory:"))
    dialect = engine.sync_engine.dialect
    dialect.colspecs = {**dialect.colspecs, DateTime: _AwareDateTime}
    try:
        async with engine.connect() as connection:
            raw = (await connection.get_raw_connection()).driver_connection
            await raw._execute(raw._conn.deserialize, schema_image())
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
