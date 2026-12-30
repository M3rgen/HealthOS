"""Guard declarations register themselves and preserve the frozen archive coverage."""

from importlib import import_module
from pkgutil import iter_modules

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, create_mock_engine, event
from sqlalchemy.exc import IntegrityError
from support import sqlite_guards
from support.migration_chain import (
    DAILY_VALIDITY_MIGRATION,
    NO_REPLACE_MIGRATION,
    PACKAGE_IMPORT_MIGRATION,
    PLUGIN_NO_REPLACE_MIGRATION,
    SELECTED_MIGRATION,
    TOKEN_PLACEHOLDER_MIGRATION,
)

import app.models
from app.db import guards
from app.db.base import Base
from app.models import (
    apple,
    apple_packages,
    archive_redactions,
    context_journal,
    coverage_invalidation,
    heart_invalidation,
    package_imports,
    plugin_archive,
    plugin_metric_history,
    plugins,
    sleep_choices,
    step_invalidation,
)
from app.models import guards as archive


def test_archive_guard_counts_and_registered_functions_are_unchanged():
    pg, functions, triggers = guards.definitions()
    sqlite = sqlite_guards.definitions()
    new_pg, new_functions, new_triggers = guards.definitions(heart_invalidation.GUARDS)
    assert len(new_pg) == len(new_triggers) == 26
    assert len(new_functions) == 17
    # Preserve the frozen 0042 inventory separately from the plugin guards added in 0043.
    plugin_pg, plugin_functions, plugin_triggers = {}, {}, set()
    plugin_sqlite = {}
    for declaration in (plugins.GUARDS, plugin_archive.GUARDS):
        declared_pg, declared_functions, declared_triggers = guards.definitions(declaration)
        plugin_pg.update(declared_pg)
        plugin_functions.update(declared_functions)
        plugin_triggers.update(declared_triggers)
        plugin_sqlite.update(sqlite_guards.definitions(declaration))
    assert len(plugin_pg) == len(plugin_triggers) == 18
    assert len(plugin_sqlite) == 21
    assert set(plugin_functions) == {"healthos_plugin_stream_owner"}
    apple_pg, apple_functions, apple_triggers = guards.definitions(apple.GUARDS)
    apple_sqlite = sqlite_guards.definitions(apple.GUARDS)
    assert len(apple_pg) == len(apple_triggers) == len(apple_sqlite) == 4
    assert not apple_functions
    assert apple_pg.items() <= pg.items() and set(apple_triggers) <= set(triggers)
    assert apple_sqlite.items() <= sqlite.items()
    metric_pg, metric_functions, metric_triggers = guards.definitions(plugin_metric_history.GUARDS)
    metric_sqlite = sqlite_guards.definitions(plugin_metric_history.GUARDS)
    assert len(metric_pg) == len(metric_triggers) == 2 and len(metric_sqlite) == 3
    assert not metric_functions
    assert metric_pg.items() <= pg.items() and set(metric_triggers) <= set(triggers)
    assert metric_sqlite.items() <= sqlite.items()
    step_pg, step_functions, step_triggers = guards.definitions(step_invalidation.GUARDS)
    # As heart's: 12 bumps and their 12 before-row fences, TRUNCATE, the drain, plus the reset
    # of a removed fill; the fence shares one function except the two value-change fences.
    assert len(step_pg) == len(step_triggers) == 27
    assert len(step_functions) == 18
    assert not sqlite_guards.definitions(step_invalidation.GUARDS)
    assert step_pg.items() <= pg.items() and set(step_triggers) <= set(triggers)
    cell_pg, cell_functions, cell_triggers = guards.definitions(coverage_invalidation.GUARDS)
    # Insert, update, delete and truncate on the raw table, links, devices and ten normalized
    # tables, plus the resets of removed cells or sources; one function per row trigger.
    assert len(cell_pg) == len(cell_triggers) == 4 * 13 + 2
    assert len(cell_functions) == 3 * 13 + 1
    assert not sqlite_guards.definitions(coverage_invalidation.GUARDS)
    assert cell_pg.items() <= pg.items() and set(cell_triggers) <= set(triggers)
    choice_pg, _, choice_triggers = guards.definitions(sleep_choices.GUARDS)
    choice_sqlite = sqlite_guards.definitions(sleep_choices.GUARDS)
    assert len(choice_pg) == len(choice_triggers) == len(choice_sqlite) == 2
    assert choice_pg.items() <= pg.items() and set(choice_triggers) <= set(triggers)
    assert choice_sqlite.items() <= sqlite.items()
    package_pg, _, package_triggers = guards.definitions(apple_packages.GUARDS)
    package_sqlite = sqlite_guards.definitions(apple_packages.GUARDS)
    assert len(package_pg) == len(package_triggers) == len(package_sqlite) == 4
    assert package_pg.items() <= pg.items() and set(package_triggers) <= set(triggers)
    assert package_sqlite.items() <= sqlite.items()
    journal_pg, journal_functions, journal_triggers = guards.definitions(context_journal.GUARDS)
    journal_sqlite = sqlite_guards.definitions(context_journal.GUARDS)
    assert len(journal_pg) == len(journal_triggers) == 5
    assert len(journal_sqlite) == 7
    assert set(journal_functions) == {"healthos_check_context_journal_references"}
    assert journal_pg.items() <= pg.items() and set(journal_triggers) <= set(triggers)
    assert journal_sqlite.items() <= sqlite.items()
    receipt_pg, receipt_functions, receipt_triggers = guards.definitions(package_imports.GUARDS)
    receipt_sqlite = sqlite_guards.definitions(package_imports.GUARDS)
    assert receipt_pg == PACKAGE_IMPORT_MIGRATION.PG_TRIGGER_SQL
    assert receipt_triggers == PACKAGE_IMPORT_MIGRATION.PROTECTIVE_TRIGGERS
    assert not receipt_functions
    assert receipt_sqlite == PACKAGE_IMPORT_MIGRATION._SQLITE_TRIGGERS
    assert len(receipt_pg) == len(receipt_triggers) == 2 and len(receipt_sqlite) == 3
    assert receipt_pg.items() <= pg.items() and set(receipt_triggers) <= set(triggers)
    assert receipt_sqlite.items() <= sqlite.items()
    ledger_pg, ledger_functions, ledger_triggers = guards.definitions(archive_redactions.GUARDS)
    ledger_sqlite = sqlite_guards.definitions(archive_redactions.GUARDS)
    assert ledger_pg == TOKEN_PLACEHOLDER_MIGRATION.PG_TRIGGER_SQL and not ledger_functions
    assert ledger_sqlite == TOKEN_PLACEHOLDER_MIGRATION.SQLITE_TRIGGER_SQL
    assert len(ledger_pg) == len(ledger_triggers) == 2 and len(ledger_sqlite) == 3
    assert ledger_pg.items() <= pg.items() and set(ledger_triggers) <= set(triggers)
    assert ledger_sqlite.items() <= sqlite.items()
    selected_names = {
        "derived_apple_raw_records_insert",
        "derived_garmin_daily_projections_insert",
        "derived_garmin_raw_records_insert",
        "derived_garmin_record_observations_insert",
        "derived_raw_health_data_seen_delete",
        "derived_raw_health_data_seen_insert",
        "derived_raw_health_data_seen_update",
        "derived_sleep_main_choice_events_insert",
    }
    assert selected_names == {
        name
        for name, (table, _) in DAILY_VALIDITY_MIGRATION.PG_TRIGGERS.items()
        if table in SELECTED_MIGRATION.EXTRA_OPERATIONS
    }
    selected_functions = {f"healthos_{name}" for name in selected_names}
    assert selected_names <= pg.keys() and selected_names <= sqlite.keys()
    original = {
        name: value
        for name, value in pg.items()
        if name
        not in (
            new_pg
            | plugin_pg
            | apple_pg
            | metric_pg
            | step_pg
            | cell_pg
            | choice_pg
            | package_pg
            | journal_pg
            | receipt_pg
            | ledger_pg
        )
        and name not in selected_names
    }
    old_triggers = (
        set(triggers)
        - set(new_triggers)
        - plugin_triggers
        - set(apple_triggers)
        - set(metric_triggers)
        - set(step_triggers)
        - set(cell_triggers)
        - set(choice_triggers)
        - set(package_triggers)
        - set(journal_triggers)
        - set(receipt_triggers)
        - set(ledger_triggers)
        - {trigger for trigger in triggers if trigger[1] in selected_names}
    )
    assert len(original) == len(old_triggers) == 109
    replacement_guards = NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL
    assert len(replacement_guards) == 28
    assert replacement_guards.items() <= sqlite.items()
    assert replacement_guards.keys().isdisjoint(pg)
    plugin_replacement_guards = PLUGIN_NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL
    assert len(plugin_replacement_guards) == 5
    assert plugin_replacement_guards.items() <= sqlite.items()
    assert plugin_replacement_guards.keys().isdisjoint(pg)
    assert plugin_replacement_guards.keys().isdisjoint(replacement_guards)
    original_sqlite = (
        sqlite.keys()
        - plugin_sqlite.keys()
        - apple_sqlite.keys()
        - metric_sqlite.keys()
        - choice_sqlite.keys()
        - package_sqlite.keys()
        - journal_sqlite.keys()
        - receipt_sqlite.keys()
        - ledger_sqlite.keys()
        - selected_names
        - replacement_guards.keys()
        - plugin_replacement_guards.keys()
    )
    assert len(original_sqlite) == 104
    assert (
        len(
            functions.keys()
            - new_functions.keys()
            - plugin_functions.keys()
            - step_functions.keys()
            - cell_functions.keys()
            - journal_functions.keys()
            - selected_functions
        )
        == 29
    )
    assert len({table for table, _ in original.values()}) == 45
    assert len({sqlite[name][0] for name in original_sqlite}) == 44
    assert plugin_pg.items() <= pg.items()
    assert plugin_triggers <= set(triggers)
    assert plugin_sqlite.items() <= sqlite.items()
    assert (pg, functions, triggers) == archive.definitions()
    assert sqlite == sqlite_guards.SQLITE_TRIGGER_SQL
    assert {function for _, _, function in triggers} == functions.keys()


def test_append_only_registration_needs_no_module_list_and_refuses_sqlite_changes(monkeypatch):
    monkeypatch.setattr(guards, "REGISTRY", [])
    declarations = guards.GuardSet()
    declarations.append_only("synthetic_archive")
    pg, _, triggers = guards.definitions()
    sqlite = sqlite_guards.definitions()
    assert guards.definitions(declarations) == (pg, {}, triggers)
    assert set(pg) == {"synthetic_archive_append_only", "synthetic_archive_no_truncate"}
    assert set(sqlite) == {"synthetic_archive_no_update", "synthetic_archive_no_delete"}
    assert {function for _, _, function in triggers} == {"healthos_refuse_change"}
    assert all("ENABLE ALWAYS" in sql for sql in declarations.postgresql_ddl[2:])

    metadata = MetaData()
    table = Table("synthetic_archive", metadata, Column("id", Integer, primary_key=True))
    event.listen(metadata, "after_create", guards.create_guards)
    event.listen(metadata, "after_create", sqlite_guards.create_guards)
    engine = create_engine("sqlite://")
    try:
        metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(table.insert().values(id=1))
        for statement in (table.update().values(id=2), table.delete()):
            with engine.begin() as connection:
                with pytest.raises(IntegrityError, match="synthetic_archive keeps every record"):
                    connection.execute(statement)
        with engine.connect() as connection:
            assert connection.execute(table.select()).all() == [(1,)]
    finally:
        engine.dispose()


def test_late_shared_function_registration_precedes_postgresql_triggers(monkeypatch):
    monkeypatch.setattr(guards, "REGISTRY", [])
    declarations = guards.GuardSet()
    declarations.append_only("synthetic_archive")
    guards.GuardSet(functions={"healthos_refuse_change": "BEGIN RAISE EXCEPTION 'refused'; END"})
    statements = []
    engine = create_mock_engine(
        "postgresql://",
        lambda sql, *args, **kw: statements.append(str(sql.compile(dialect=engine.dialect))),
    )
    # Use the real metadata listener; the function is declared after its first caller.
    Base.metadata.create_all(engine, checkfirst=False)
    ddl = [sql for sql in statements if "synthetic_archive" in sql or "CREATE FUNCTION" in sql]
    assert ddl[0].startswith("CREATE FUNCTION healthos_refuse_change()")
    assert sum(sql.startswith("CREATE TRIGGER") for sql in ddl) == 2
    assert sum("ENABLE ALWAYS TRIGGER" in sql for sql in ddl) == 2


@pytest.mark.parametrize("attribute", ["pg", "functions"])
def test_duplicate_registration_is_rejected_before_any_ddl(monkeypatch, attribute):
    monkeypatch.setattr(guards, "REGISTRY", [])
    first, second = guards.GuardSet(), guards.GuardSet()
    getattr(first, attribute)["duplicate"] = "synthetic"
    getattr(second, attribute)["duplicate"] = "synthetic"
    statements = []
    engine = create_mock_engine(
        "postgresql://", lambda sql, *args, **kw: statements.append(str(sql))
    )
    with pytest.raises(ValueError, match="Duplicate archive guard definitions.*duplicate"):
        guards.create_guards(None, engine)
    assert not statements


def test_duplicate_test_guard_registration_is_rejected_before_any_ddl(monkeypatch):
    monkeypatch.setattr(guards, "REGISTRY", [])
    for _ in range(2):
        guards.GuardSet().append_only("synthetic_archive")
    statements = []
    engine = create_mock_engine("sqlite://", lambda sql, *args, **kw: statements.append(str(sql)))
    with pytest.raises(ValueError, match="Duplicate archive guard definitions.*synthetic_archive"):
        sqlite_guards.create_guards(None, engine)
    assert not statements


@pytest.mark.parametrize("name", ["PG_TRIGGER_SQL", "PROTECTIVE_TRIGGERS", "SQLITE_TRIGGER_SQL"])
def test_model_modules_do_not_export_trigger_tables(name):
    for module in iter_modules(app.models.__path__, prefix="app.models."):
        assert not hasattr(import_module(module.name), name), module.name
