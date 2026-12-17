"""The configuration-only migration preserves populated audit history and guards."""

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError
from support.migration_chain import CONTEXT_JOURNAL, PLUGIN_NO_REPLACE_MIGRATION, READ_SOURCE

from app.core.config import get_settings


@pytest.fixture
def migration(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'read-source.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    engine = create_engine(url)
    try:
        yield Config("alembic.ini"), engine
    finally:
        engine.dispose()
        get_settings.cache_clear()


def seed_audit(connection):
    connection.execute(
        text(
            "INSERT INTO installed_plugins(id,enabled,state,registry_identity)"
            " VALUES ('example.daily',false,'disabled','fixture')"
        )
    )
    connection.execute(
        text(
            "INSERT INTO plugin_audit(id,plugin_id,actor_category,action,result,changed_keys)"
            " VALUES ('event-one','example.daily','operator','settings','succeeded','[]')"
        )
    )


def audit_rows(connection):
    return connection.execute(text("SELECT id, action, result FROM plugin_audit")).all()


def test_sqlite_read_source_upgrade_and_empty_downgrade_preserve_guards(migration):
    config, engine = migration
    command.upgrade(config, CONTEXT_JOURNAL)
    triggers = "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name='plugin_audit'"
    with engine.begin() as connection:
        seed_audit(connection)
        before = audit_rows(connection)
        guards = connection.exec_driver_sql(triggers).all()
        assert guards
    command.upgrade(config, "head")
    # 0062 adds only the replacement guard; 0057 keeps every earlier one unchanged.
    replacement = "plugin_audit_no_replace"
    table, added = PLUGIN_NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL[replacement]
    assert table == "plugin_audit"
    with engine.begin() as connection:
        assert audit_rows(connection) == before
        assert connection.exec_driver_sql(triggers).all() == [*guards, (replacement, added)]
        assert connection.scalar(text("SELECT read_source_host FROM plugin_audit")) is None
    command.check(config)
    command.downgrade(config, READ_SOURCE)
    command.downgrade(config, CONTEXT_JOURNAL)
    with engine.begin() as connection:
        assert audit_rows(connection) == before
        assert connection.exec_driver_sql(triggers).all() == guards
        assert "plugin_read_source_grants" not in inspect(connection).get_table_names()
        with pytest.raises(DBAPIError, match="UPDATE refused"):
            connection.execute(text("UPDATE plugin_audit SET result='failed'"))


@pytest.mark.parametrize("occupied", ["grant", "audit"])
def test_sqlite_read_source_nonempty_refuses_before_any_drop(migration, occupied):
    config, engine = migration
    command.upgrade(config, "head")
    command.downgrade(config, READ_SOURCE)
    with engine.begin() as connection:
        seed_audit(connection)
        add_read_evidence(connection, occupied)
    with pytest.raises(RuntimeError, match="downgrade refused"):
        command.downgrade(config, CONTEXT_JOURNAL)
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == READ_SOURCE
        assert "plugin_read_source_grants" in inspect(connection).get_table_names()
        assert "read_source_host" in {
            column["name"] for column in inspect(connection).get_columns("plugin_audit")
        }


def add_read_evidence(connection, occupied):
    if occupied == "grant":
        connection.execute(
            text(
                "INSERT INTO plugin_read_source_grants"
                "(plugin_id,endpoint,generation,approved_addresses)"
                " VALUES ('example.daily','https://source.example/intervals',1,'[]')"
            )
        )
    else:
        connection.execute(
            text(
                "INSERT INTO plugin_audit"
                "(id,plugin_id,actor_category,action,result,changed_keys,read_source_host)"
                " VALUES ('event-two','example.daily','operator','read_source_revoke',"
                "'succeeded','[]','source.example')"
            )
        )
