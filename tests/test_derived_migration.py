"""0018 adds a disposable read model without altering any protected archive object."""

import importlib.util
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support import sqlite_guards
from support.migration_chain import (
    APPLE_PACKAGE_TABLES,
    APPLE_TABLES,
    CONTEXT_JOURNAL_TABLES,
    DAILY_VALIDITY_MIGRATION,
    DAILY_VALIDITY_TABLES,
    METRIC_HISTORY_TABLES,
    NO_REPLACE_MIGRATION,
    PACKAGE_IMPORT_TABLES,
    PENDING_MISS_TABLES,
    PLUGIN_NO_REPLACE_MIGRATION,
    PLUGIN_TABLES,
    RAW_SEEN_TABLES,
    READ_SOURCE,
    READ_SOURCE_TABLES,
    REDACTION_TABLES,
    SELECTED_DIRTY,
    SLEEP_CHOICE_TABLES,
    assert_schema_preserved,
)

from app.core.config import get_settings
from app.db.guards import definitions
from app.models import (
    apple,
    apple_packages,
    archive_redactions,
    context_journal,
    derived_invalidation,
    garmin,
    garmin_files,
    garmin_tracks,
    oauth_credentials,
    package_imports,
    plan,
    plugin_archive,
    plugin_metric_history,
    plugins,
    raw_rejections,
    sleep_choices,
)


def _migration(suffix, day="20261025"):
    path = next(Path("migrations/versions").glob(f"{day}_{suffix}_*.py"))
    spec = importlib.util.spec_from_file_location(f"migration{suffix}", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_historical_0018_contract_and_new_head_match_metadata():
    old, new = _migration("0018"), _migration("0020")
    assert new.revision == "20261025_0020" and new.down_revision == "20261025_0019"
    replacements = dict(zip(new.PREVIOUS_POSTGRESQL_DDL, new.POSTGRESQL_DDL, strict=True))
    # The historical SQL must still match 0018, including the former WHEN clauses.
    # Only the four explicitly replaced triggers differ at the current head.
    historical = tuple(
        sql.replace("CREATE TRIGGER", "CREATE OR REPLACE TRIGGER") for sql in old.POSTGRESQL_DDL
    )
    assert set(new.PREVIOUS_POSTGRESQL_DDL) <= set(historical)
    upgraded = tuple(
        replacements.get(sql, sql).replace("CREATE OR REPLACE TRIGGER", "CREATE TRIGGER")
        for sql in historical
    )
    # 0028 replaces every invalidation body: what it restores is exactly the chain above,
    # what it installs is exactly the metadata.
    latest = _migration("0028", "20261108")
    assert {
        *(
            f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $${body}$$"
            for name, body in latest.PREVIOUS_FUNCTION_BODIES.items()
        ),
        *(sql for _, sql in latest.PREVIOUS_TRIGGER_SQL.values()),
    } == {sql for sql in upgraded if not sql.startswith("ALTER TABLE")}
    pg, functions, _ = definitions(derived_invalidation.GUARDS)
    assert latest.FUNCTION_BODIES | DAILY_VALIDITY_MIGRATION.PG_FUNCTIONS == functions
    assert {
        **latest.TRIGGER_SQL,
        **DAILY_VALIDITY_MIGRATION.PG_TRIGGERS,
        latest.DRAIN_TRIGGER: (latest.PENDING_TABLE, latest.DRAIN_SQL),
    } == pg
    apple_evidence = functions["healthos_derived_apple_raw_records_insert"]
    assert "FROM public.sleep_sessions piece" in apple_evidence
    assert "PARTITION BY channel, device" in apple_evidence
    assert (
        "REFERENCING NEW TABLE AS incoming FOR EACH STATEMENT"
        in (pg["derived_apple_raw_records_insert"][1])
    )
    assert len(new.POSTGRESQL_DDL) == 8
    assert all(
        sql.startswith(("CREATE OR REPLACE TRIGGER ", "ALTER TABLE ")) for sql in new.POSTGRESQL_DDL
    )
    source = Path(new.__file__).read_text()
    assert "from app" not in source and "import app" not in source and "DROP" not in source
    for name, (_, sql) in pg.items():
        if name.endswith("_insert"):
            assert "OLD." not in sql
    update_sql = pg["derived_raw_health_data_update"][1]
    assert "OLD.data_type IN" in update_sql and "OR NEW.data_type IN" in update_sql


async def assert_selected_upgrade_round_trip(config, sessions):
    from derived_records import DAY, T0

    from app.core.config import Settings
    from app.models.derived import DerivedDay
    from app.models.health import RestingHeartRate
    from app.services.dashboard_views.selected_read import traced_dashboard_cell
    from app.services.interpretation.canonical_daily import METHOD
    from app.services.readers import DashboardQuery
    from tests.test_derived_invalidation import register_selected

    previous_methods = ("source-daily/13:0123456789abcdef", "source-daily/13:fedcba9876543210")

    keys = [(DAY, "UTC", method) for method in (METHOD, *previous_methods)]
    command.upgrade(config, "head")
    command.downgrade(config, SELECTED_DIRTY)
    await register_selected(sessions, DAY, DAY, methods=previous_methods)
    async with sessions.begin() as session:
        session.add(
            RestingHeartRate(
                provider="APPLE",
                google_data_point_id="apple:export:quantity:synthetic",
                source_record_id="export:synthetic",
                timestamp=T0,
                bpm=55,
            )
        )
        await session.flush()
        for key in keys:
            row = await session.get(DerivedDay, key)
            row.revision = row.built_revision = 3
            row.result = {"resting_bpm": 55}
    command.downgrade(config, READ_SOURCE)
    sqlite = sessions.kw["bind"].dialect.name == "sqlite"
    downgraded = {}
    async with sessions.begin() as session:
        await session.execute(text("UPDATE resting_heart_rate SET bpm = 63"))
        for key in keys:
            row = await session.get(DerivedDay, key)
            # SQLite keeps its 0018 triggers and misses this change on 0057; PostgreSQL's
            # deferred triggers there already dirty the selected keys. The upgrade must expire
            # them either way, so only the starting revision differs between the backends.
            assert row.built_revision == 3 and row.revision >= 3
            assert (row.revision == 3) == (key[2] == METHOD or sqlite)
            assert row.result == {"resting_bpm": 55}
            downgraded[key] = row.revision
    command.upgrade(config, SELECTED_DIRTY)
    async with sessions() as session:
        for key in keys:
            row = await session.get(DerivedDay, key)
            assert row.revision == downgraded[key] + (0 if key[2] == METHOD else 1)
            assert (row.revision == row.built_revision) == (key[2] == METHOD)
            assert row.built_revision == 3
            assert row.result == {"resting_bpm": 55}

    # The live reader is the head's code and reads the head schema (0063's civil-day index
    # of Google summaries), so the changed input is read back once the chain is at head.
    command.upgrade(config, "head")
    async with sessions() as session:
        live = await traced_dashboard_cell(
            session,
            DashboardQuery(DAY, 1, "UTC"),
            DAY,
            "resting_bpm",
            settings=Settings(healthos_sources=["apple"]),
        )
        assert live.value == 63


async def test_sqlite_selected_keys_expire_after_downgrade_and_changed_input(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'selected-dirty.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    engine = create_async_engine(url.replace("sqlite:", "sqlite+aiosqlite:"))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await assert_selected_upgrade_round_trip(Config("alembic.ini"), sessions)
    finally:
        await engine.dispose()
        get_settings.cache_clear()


@pytest.mark.parametrize("at_head", [False, True])
def test_sqlite_schema_preservation_rejects_missing_selected_trigger(
    tmp_path, monkeypatch, at_head
):
    url = f"sqlite:///{tmp_path / 'missing-trigger.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    engine = create_engine(url)
    config = Config("alembic.ini")
    schema = text("SELECT name, sql FROM sqlite_master")
    try:
        command.upgrade(config, READ_SOURCE if at_head else "20261109_0029")
        with engine.connect() as connection:
            before = connection.execute(schema).all()
        command.upgrade(config, "head" if at_head else "20261111_0030")
        with engine.begin() as connection:
            assert_schema_preserved(before, connection.execute(schema).all(), at_head=at_head)
            connection.exec_driver_sql("DROP TRIGGER derived_steps_insert")
            with pytest.raises(AssertionError):
                assert_schema_preserved(before, connection.execute(schema).all(), at_head=at_head)
    finally:
        engine.dispose()
        get_settings.cache_clear()


async def test_upgrade_and_downgrade_preserve_all_existing_triggers(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'derived.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    engine = create_engine(url)
    async_engine = create_async_engine(url.replace("sqlite:", "sqlite+aiosqlite:"))
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)
    try:
        config = Config("alembic.ini")
        command.upgrade(config, "20261025_0017")
        with engine.connect() as connection:
            before = dict(
                connection.execute(
                    text("SELECT name, sql FROM sqlite_master WHERE type='trigger'")
                ).all()
            )
        old_trigger_names = set(_migration("0018").SQLITE_TRIGGER_SQL)
        command.upgrade(config, "20261025_0018")
        with engine.connect() as connection:
            after = dict(
                connection.execute(
                    text("SELECT name, sql FROM sqlite_master WHERE type='trigger'")
                ).all()
            )
        assert all(after[name] == sql for name, sql in before.items())
        assert set(after) - set(before) == set(old_trigger_names)
        # The models carry the columns of head (0025: provider), so the rows are stored at
        # head and the schema is then brought back to 0019, where the comparison starts.
        command.upgrade(config, "head")
        from derived_records import T0, manual, raw_mutation, snapshot, steps, store

        from app.models.state import WebhookEvent
        from app.models.webhook_status import WebhookStatusEvent
        from app.services.archive.manual_flags import record_flag
        from app.services.archive.raw_history_verification import verify_guards

        await store(sessions, "steps", steps(count=100))
        await store(sessions, "steps", steps(count=120))
        mutation = await raw_mutation(sessions, "heart-rate", "device")
        identifier = await manual(sessions, 80)
        async with sessions.begin() as session:
            await session.execute(mutation)
            await record_flag(session, identifier, "test", True)
            session.add(
                WebhookEvent(
                    payload_hash="c" * 64,
                    raw_json={"synthetic": True},
                    raw_body=b"{}\n",
                    signature_verified_at=T0,
                )
            )
            session.add(WebhookStatusEvent(reason="signature_valid", occurred_at=T0))
        command.downgrade(config, "20261025_0019")
        # These later tables do not exist at 0019.
        newer = {
            "derived_day_pending",
            "display_preferences",
            "user_profile",
            *PLUGIN_TABLES,
            *APPLE_TABLES,
            *METRIC_HISTORY_TABLES,
            *RAW_SEEN_TABLES,
            *PENDING_MISS_TABLES,
            *SLEEP_CHOICE_TABLES,
            *APPLE_PACKAGE_TABLES,
            *CONTEXT_JOURNAL_TABLES,
            *READ_SOURCE_TABLES,
            *PACKAGE_IMPORT_TABLES,
            *DAILY_VALIDITY_TABLES,
            *REDACTION_TABLES,
            *plan.TABLES,
            *garmin_files.TABLES,
            *garmin_tracks.TABLES,
            garmin.STATE,
            garmin.NORMALIZATION_STATE,
            *oauth_credentials.TABLES,
            *raw_rejections.TABLES,
            *garmin.TABLES,
        }
        # Later tables' guards are expected at head only; verify names them missing at 0019.
        later = {
            name: (table, sql)
            for module in (
                raw_rejections,
                garmin,
                oauth_credentials,
                plan,
                garmin_files,
                plugins,
                plugin_archive,
                plugin_metric_history,
                apple,
                sleep_choices,
                apple_packages,
                context_journal,
                package_imports,
                archive_redactions,
            )
            for name, (table, sql) in sqlite_guards.definitions(module.GUARDS).items()
        }
        later.update(NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL)
        later.update(PLUGIN_NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL)
        at_0019 = (
            [
                f"protective trigger {table}.{name} was redefined"
                for name, (table, _) in DAILY_VALIDITY_MIGRATION.IMMEDIATE_TRIGGERS.items()
                if name in old_trigger_names
            ]
            + [
                f"protective trigger missing: {table}.{name}"
                for name, (table, _) in DAILY_VALIDITY_MIGRATION.IMMEDIATE_TRIGGERS.items()
                if name not in old_trigger_names
            ]
            + [f"protective trigger missing: {table}.{name}" for name, (table, _) in later.items()]
        )
        async with sessions() as session:
            archive = await snapshot(session, newer)
        # Sorted: 0021 rebuilds both webhook tables on SQLite, moving their triggers last.
        triggers = text("SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name")
        with engine.connect() as connection:
            legacy = connection.execute(triggers).all()
        for revision in ("head", "20261025_0019", "head"):
            if revision == "20261025_0019":
                command.downgrade(config, revision)
            else:
                command.upgrade(config, revision)
            async with sessions() as session:
                assert await snapshot(session, newer) == archive
                assert sorted(await verify_guards(session)) == sorted(
                    at_0019 if revision == "20261025_0019" else []
                )
            with engine.connect() as connection:
                stored = connection.execute(triggers).all()
            if revision == "head":
                updated = {**later, **DAILY_VALIDITY_MIGRATION.IMMEDIATE_TRIGGERS}
                unchanged = [row for row in legacy if row[0] not in updated]
                assert sorted(stored) == sorted(
                    [*unchanged, *((name, sql) for name, (_, sql) in updated.items())]
                )
                assert [row for row in stored if row[0] not in updated] == unchanged
            else:
                assert stored == legacy
        command.check(config)
        command.downgrade(config, "20261025_0017")
        with engine.connect() as connection:
            assert (
                dict(
                    connection.execute(
                        text("SELECT name, sql FROM sqlite_master WHERE type='trigger'")
                    ).all()
                )
                == before
            )
    finally:
        await async_engine.dispose()
        engine.dispose()
        get_settings.cache_clear()
