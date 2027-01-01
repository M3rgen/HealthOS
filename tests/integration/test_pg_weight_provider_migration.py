"""Migration 0066 never queues the weight writers behind a transaction that stays open."""

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

pytestmark = pytest.mark.integration

BEFORE = "20261227_0065_token_rewrite"
REVISION = "20261227_0066_weight_provider"
INDEX = "SELECT pg_get_indexdef(to_regclass('ix_weight_provider_timestamp'))"


def test_0066_gives_up_on_a_held_writer_lock_and_changes_nothing(
    database_url, alembic_config
) -> None:
    command.upgrade(alembic_config, BEFORE)
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    # Safety net for the test only: without the migration's own lock_timeout it would wait as
    # long as the writer stays open; this turns that into another failure.
    with engine.begin() as connection:
        name = connection.scalar(text("SELECT current_database()"))
        connection.execute(text(f"ALTER DATABASE \"{name}\" SET statement_timeout = '15s'"))

    def state():
        with engine.connect() as connection:
            version = connection.scalar(text("SELECT version_num FROM alembic_version"))
            return version, connection.scalar(text(INDEX))

    blocker = engine.connect()
    try:
        # What an uncommitted sync page holds on the table; an index build must wait for it.
        blocker.execute(text("LOCK TABLE weight IN ROW EXCLUSIVE MODE"))
        with pytest.raises(OperationalError, match="lock timeout"):
            command.upgrade(alembic_config, REVISION)
        assert state() == (BEFORE, None)
        blocker.rollback()
        command.upgrade(alembic_config, REVISION)  # once the writer ends, it just works
        index = (
            "CREATE INDEX ix_weight_provider_timestamp ON public.weight "
            'USING btree (provider, "timestamp")'
        )
        assert state() == (REVISION, index)
        # Dropping the index excludes even readers, so the downgrade has the same limit.
        blocker.execute(text("LOCK TABLE weight IN ACCESS SHARE MODE"))
        with pytest.raises(OperationalError, match="lock timeout"):
            command.downgrade(alembic_config, BEFORE)
        assert state() == (REVISION, index)
        blocker.rollback()
        command.downgrade(alembic_config, BEFORE)
        assert state() == (BEFORE, None)
    finally:
        blocker.close()
        engine.dispose()
