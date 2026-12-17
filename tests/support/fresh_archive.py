"""A second independent archive using the active test backend."""

from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from support import pg_backend


@asynccontextmanager
async def fresh_archive(*, postgres: bool | None = None):
    """``postgres``: the engine kind to build; by default the active test backend's."""
    if postgres is None:
        postgres = pg_backend.BACKEND == "postgres"
    if postgres:
        async with pg_backend.postgres_sessions() as sessions:
            yield sessions
        return
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
