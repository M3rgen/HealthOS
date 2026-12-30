"""Migration 0064 on the test engine: old Garmin token bodies become the placeholder."""

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DatabaseError
from support.migration_chain import DAILY_VALIDITY, TOKEN_PLACEHOLDER_MIGRATION
from support.token_placeholder import (
    EXCHANGES,
    REPLACED,
    UNPROVEN,
    assert_ledger,
    assert_replaced,
    garmin_checks,
    revision,
    rows,
    seed,
    sync_engine,
)

from app.core.config import get_settings
from app.garmin.exchange import REDACTED_BODY, TOKEN_KIND

LEDGER = TOKEN_PLACEHOLDER_MIGRATION.TABLE
HEAD = TOKEN_PLACEHOLDER_MIGRATION.revision


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """(engine, alembic config, async URL) of a database at 0063."""
    path = tmp_path / "archive.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    get_settings.cache_clear()
    engine = sync_engine(f"sqlite:///{path}")
    config = Config("alembic.ini")
    try:
        command.upgrade(config, DAILY_VALIDITY)
        yield engine, config, f"sqlite+aiosqlite:///{path}"
    finally:
        engine.dispose()
        get_settings.cache_clear()


def _schema(engine):
    with engine.connect() as connection:
        return set(
            connection.execute(text("SELECT type, name, tbl_name, sql FROM sqlite_master")).all()
        )


def _assert_guarded(engine, table):
    for statement in (f"UPDATE {table} SET id = id", f"DELETE FROM {table}"):
        with (
            engine.connect() as connection,
            pytest.raises(DatabaseError, match=f"{table} keeps every record"),
        ):
            connection.execute(text(statement))


def test_the_frozen_placeholder_is_the_one_written_today():
    assert TOKEN_PLACEHOLDER_MIGRATION.PLACEHOLDER == REDACTED_BODY
    assert TOKEN_KIND == "token"


def test_sqlite_replaces_only_proven_token_bodies(archive, capsys):
    engine, config, url = archive
    seed(engine)
    before, schema = rows(engine), _schema(engine)
    assert garmin_checks(url).mismatches == len(REPLACED) + len(UNPROVEN) + 1

    command.upgrade(config, HEAD)

    assert_replaced(before, rows(engine))
    assert_ledger(engine, TOKEN_PLACEHOLDER_MIGRATION)
    assert schema <= _schema(engine)
    assert {row.tbl_name for row in _schema(engine) - schema} == {LEDGER}
    for table in ("garmin_api_responses", LEDGER):
        _assert_guarded(engine, table)
    # REPLACE deletes without the DELETE trigger on a connection like this one.
    with (
        engine.connect() as connection,
        pytest.raises(DatabaseError, match=f"{LEDGER} keeps every record: conflicting insert"),
    ):
        connection.exec_driver_sql(
            f"INSERT OR REPLACE INTO {LEDGER} "
            "(table_name, row_id, revision, body_sha256, body_size, reason) "
            f"SELECT table_name, row_id, revision, body_sha256, body_size, 'other' FROM {LEDGER}"
        )
    printed = capsys.readouterr().out
    assert f"{HEAD}: {len(REPLACED)} token bodies replaced with the placeholder\n" in printed
    assert "invented" not in printed and EXCHANGES[1][3] not in printed
    checks = garmin_checks(url)
    # The unproven token rows are still reported, and so is the damaged data row.
    assert checks.mismatches == len(UNPROVEN) + 1
    assert sum("exchange-placeholder" in line for line in checks.diagnostics) == len(UNPROVEN)
    assert checks.unavailable == len(REPLACED) + 1

    with pytest.raises(RuntimeError, match=f"{LEDGER} holds rows; downgrade refused"):
        command.downgrade(config, DAILY_VALIDITY)
    assert revision(engine) == HEAD
    assert_replaced(before, rows(engine))


def test_sqlite_verify_reports_no_placeholder_mismatch_afterwards(archive):
    engine, config, url = archive
    seed(engine, {key: EXCHANGES[key] for key in (1, 2, 3, 6)})
    command.upgrade(config, HEAD)
    checks = garmin_checks(url)
    assert (checks.checked, checks.mismatches, checks.unavailable) == (1, 0, 3)


def test_sqlite_without_such_rows_changes_nothing_and_runs_again(archive, capsys):
    engine, config, _ = archive
    seed(engine, {key: EXCHANGES[key] for key in (2, 3, 4)})
    before, schema = rows(engine), _schema(engine)
    for _ in range(2):
        command.upgrade(config, HEAD)
        assert rows(engine) == before and rows(engine, LEDGER) == []
        assert f"{HEAD}: 0 token bodies replaced" in capsys.readouterr().out
        command.downgrade(config, DAILY_VALIDITY)
        assert rows(engine) == before and _schema(engine) == schema


def test_sqlite_failure_keeps_every_row_and_the_guard(archive):
    engine, config, _ = archive
    seed(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER injected AFTER UPDATE ON garmin_api_responses WHEN NEW.id = 6 "
            "BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
        )
    before, schema = rows(engine), _schema(engine)
    with pytest.raises(DatabaseError, match="injected failure"):
        command.upgrade(config, HEAD)
    assert revision(engine) == DAILY_VALIDITY
    assert rows(engine) == before and _schema(engine) == schema
    _assert_guarded(engine, "garmin_api_responses")

    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TRIGGER injected")
    command.upgrade(config, HEAD)
    assert_replaced(before, rows(engine))
