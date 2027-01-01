"""PostgreSQL: migration 0064 replaces old Garmin token bodies and keeps the guard on."""

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from support.migration_chain import DAILY_VALIDITY, TOKEN_PLACEHOLDER_MIGRATION
from support.token_placeholder import (
    EXCHANGES,
    REPLACED,
    UNPROVEN,
    assert_guarded,
    assert_ledger,
    assert_replaced,
    execute,
    garmin_checks,
    revision,
    rows,
    seed,
    sync_engine,
    trigger_rows,
)

pytestmark = pytest.mark.integration
LEDGER = TOKEN_PLACEHOLDER_MIGRATION.TABLE
HEAD = TOKEN_PLACEHOLDER_MIGRATION.revision
RESPONSES = "garmin_api_responses"


@pytest.fixture
def archive(database_url, alembic_config):
    """(engine, alembic config) of a database at 0063."""
    command.upgrade(alembic_config, DAILY_VALIDITY)
    engine = sync_engine(database_url)
    try:
        yield engine, alembic_config
    finally:
        engine.dispose()


def _assert_untouched(engine, before, triggers):
    assert revision(engine) == DAILY_VALIDITY
    assert rows(engine) == before and trigger_rows(engine) == triggers
    with engine.connect() as connection:
        assert connection.scalar(text(f"SELECT to_regclass('{LEDGER}')")) is None


def test_pg_replaces_only_proven_token_bodies(archive, database_url, capsys):
    engine, config = archive
    seed(engine)
    before, triggers = rows(engine), trigger_rows(engine)
    assert garmin_checks(database_url).mismatches == len(REPLACED) + len(UNPROVEN) + 1

    command.upgrade(config, HEAD)

    assert_replaced(before, rows(engine))
    assert_ledger(engine, TOKEN_PLACEHOLDER_MIGRATION)
    # Every earlier trigger, its state and its function's text are as they were.
    assert [row for row in trigger_rows(engine) if row[0] != LEDGER] == triggers
    assert {row[1]: row[2] for row in trigger_rows(engine) if row[0] in (RESPONSES, LEDGER)} == {
        f"{table}_{suffix}": "A"
        for table in (RESPONSES, LEDGER)
        for suffix in ("append_only", "no_truncate")
    }
    for table in (RESPONSES, LEDGER):
        assert_guarded(engine, table)
    printed = capsys.readouterr().out
    assert f"{HEAD}: {len(REPLACED)} token bodies replaced with the placeholder\n" in printed
    assert "invented" not in printed and EXCHANGES[1][3] not in printed
    checks = garmin_checks(database_url)
    assert checks.mismatches == len(UNPROVEN) + 1
    assert sum("exchange-placeholder" in line for line in checks.diagnostics) == len(UNPROVEN)
    assert checks.unavailable == len(REPLACED) + 1

    # The same step once more finds nothing to do.
    after, ledger = rows(engine), rows(engine, LEDGER)
    execute(engine, TOKEN_PLACEHOLDER_MIGRATION.PG_REDACT, TOKEN_PLACEHOLDER_MIGRATION.PG_CHECK)
    assert rows(engine) == after and rows(engine, LEDGER) == ledger

    with pytest.raises(RuntimeError, match=f"{LEDGER} holds rows; downgrade refused"):
        command.downgrade(config, DAILY_VALIDITY)
    assert revision(engine) == HEAD
    assert rows(engine) == after and rows(engine, LEDGER) == ledger


def test_pg_verify_reports_no_placeholder_mismatch_afterwards(archive, database_url):
    engine, config = archive
    seed(engine, {key: EXCHANGES[key] for key in (1, 2, 3, 6)})
    command.upgrade(config, HEAD)
    checks = garmin_checks(database_url)
    assert (checks.checked, checks.mismatches, checks.unavailable) == (1, 0, 3)


def test_pg_without_such_rows_changes_nothing_and_runs_again(archive, capsys):
    engine, config = archive
    seed(engine, {key: EXCHANGES[key] for key in (2, 3, 4)})
    before, triggers = rows(engine), trigger_rows(engine)
    for _ in range(2):
        command.upgrade(config, HEAD)
        assert rows(engine) == before and rows(engine, LEDGER) == []
        assert f"{HEAD}: 0 token bodies replaced" in capsys.readouterr().out
        command.downgrade(config, DAILY_VALIDITY)
        _assert_untouched(engine, before, triggers)


# The second function drops the update of one row without an error.
@pytest.mark.parametrize(
    ("timing", "body", "message"),
    [
        ("AFTER", "RAISE EXCEPTION 'injected failure'", "injected failure"),
        ("BEFORE", "RETURN NULL", "2 rows recorded, 1 changed; nothing was kept"),
    ],
)
def test_pg_failure_keeps_every_row_and_the_guard(archive, timing, body, message):
    engine, config = archive
    seed(engine)
    execute(
        engine,
        f"CREATE FUNCTION injected() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {body}; END $$",
        f"CREATE TRIGGER injected {timing} UPDATE ON {RESPONSES} FOR EACH ROW "
        "WHEN (NEW.id = 6) EXECUTE FUNCTION injected()",
    )
    before, triggers = rows(engine), trigger_rows(engine)
    with pytest.raises(DBAPIError, match=message) as failure:
        command.upgrade(config, HEAD)
    assert "invented" not in str(failure.value)
    _assert_untouched(engine, before, triggers)
    execute(engine, f"DROP TRIGGER injected ON {RESPONSES}", "DROP FUNCTION injected()")
    assert_guarded(engine, RESPONSES)

    command.upgrade(config, HEAD)
    assert_replaced(before, rows(engine))
    assert_ledger(engine, TOKEN_PLACEHOLDER_MIGRATION)


def test_pg_refuses_to_end_while_the_guard_is_not_always_on(archive):
    engine, config = archive
    execute(engine, f"ALTER TABLE {RESPONSES} ENABLE TRIGGER {RESPONSES}_append_only")
    before, triggers = rows(engine), trigger_rows(engine)
    with pytest.raises(DBAPIError, match="is not ENABLE ALWAYS; nothing was kept"):
        command.upgrade(config, HEAD)
    _assert_untouched(engine, before, triggers)


def test_pg_waits_for_no_writer_and_admits_readers(archive):
    engine, config = archive
    seed(engine)
    before, triggers = rows(engine), trigger_rows(engine)
    with engine.connect() as writer:
        writer.exec_driver_sql(f"LOCK TABLE {RESPONSES} IN ROW EXCLUSIVE MODE")
        with pytest.raises(DBAPIError, match="lock timeout"):
            command.upgrade(config, HEAD)
    _assert_untouched(engine, before, triggers)
    with engine.connect() as reader:
        reader.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        reader.execute(text(f"SELECT id FROM {RESPONSES}")).all()
        command.upgrade(config, HEAD)
        # The reader's snapshot, like a running pg_dump's, still holds the earlier bodies.
        found = reader.execute(text(f"SELECT * FROM {RESPONSES} ORDER BY id")).mappings()
        assert [dict(row) for row in found] == before
    assert_replaced(before, rows(engine))


def test_pg_offline_script_does_the_same(archive, capsys):
    engine, config = archive
    seed(engine)
    before = rows(engine)
    config.output_buffer = None
    capsys.readouterr()
    command.upgrade(config, f"{DAILY_VALIDITY}:{HEAD}", sql=True)
    script = capsys.readouterr().out
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.connection.driver_connection.execute(script)
    assert_replaced(before, rows(engine))
    assert_ledger(engine, TOKEN_PLACEHOLDER_MIGRATION)
    assert_guarded(engine, RESPONSES)
