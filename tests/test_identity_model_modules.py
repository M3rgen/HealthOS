"""Identity model imports share one ORM registry and one set of archive guards."""

import subprocess
import sys
import textwrap

import pytest

COLD_IMPORT_SCRIPT = textwrap.dedent(
    """
    import importlib
    import sys
    from collections import Counter
    from sqlalchemy import create_engine, create_mock_engine, text

    importlib.import_module(sys.argv[1])
    sys.path.insert(0, "tests")
    from app.db.base import Base
    from app.db.guards import REGISTRY
    from app.models import identity, identity_constants, identity_guards, identity_tables
    from app.models import derived_invalidation, manual_flags, raw_versions, retrieval
    from app.models import apple, garmin, oauth_credentials, raw_rejections, webhook_status
    from app.models import heart_invalidation, garmin_files, plugins, plugin_archive
    from app.models import plugin_metric_history, step_invalidation, coverage_invalidation
    from app.models import apple_packages, context_journal, package_imports, sleep_choices
    from app.models import archive_redactions

    assert not any(name.startswith('support.') for name in sys.modules)
    from support import sqlite_guards
    from support.migration_chain import NO_REPLACE_MIGRATION, PLUGIN_NO_REPLACE_MIGRATION
    from support.sqlite_database import install
    install()
    installed = tuple(Base.metadata.dispatch.after_create)
    install()
    assert tuple(Base.metadata.dispatch.after_create) == installed
    assert 'app.services.identities.identity' not in sys.modules
    assert 'app.services.archive.raw_history' not in sys.modules
    listeners = tuple(Base.metadata.dispatch.after_create)
    mappers = set(Base.registry.mappers)
    tables = dict(Base.metadata.tables)
    for name in ('identity_queries', 'identity_tables', 'identity_constants',
                 'identity_guards', 'raw_versions', 'raw_rejections', 'manual_flags',
                 'retrieval', 'webhook_status', 'garmin', 'oauth_credentials', 'identity'):
        importlib.import_module('app.models.' + name)
    importlib.reload(identity)
    assert tuple(Base.metadata.dispatch.after_create) == listeners
    assert set(Base.registry.mappers) == mappers
    assert dict(Base.metadata.tables) == tables

    names = (*identity_constants.GUARDED_TABLES, identity_constants.RECONCILE_TABLE,
             identity_constants.DEFERRAL_TABLE)
    assert len(names) == 11
    for name in names:
        mapped = [mapper for mapper in mappers if mapper.local_table.name == name]
        assert len(mapped) == 1, name
        cls = mapped[0].class_
        assert cls is getattr(identity_tables, cls.__name__)
        assert cls.__table__ is Base.metadata.tables[name]
    for declarations in (list(REGISTRY), list(reversed(REGISTRY))):
        REGISTRY[:] = declarations
        for dialect, ddl in (('postgresql', 'POSTGRESQL_DDL'), ('sqlite', 'SQLITE_DDL')):
            statements = []
            def capture(sql, *args, **kwargs):
                statements.append(str(sql.compile(dialect=engine.dialect)))
            engine = create_mock_engine(dialect + '://', capture)
            Base.metadata.create_all(engine, checkfirst=False)
            models = (raw_versions, identity_guards, manual_flags, raw_rejections,
                      retrieval, webhook_status, derived_invalidation, garmin,
                      oauth_credentials, heart_invalidation, garmin_files, plugins, plugin_archive,
                      apple, plugin_metric_history, step_invalidation,
                      coverage_invalidation, sleep_choices, apple_packages, context_journal,
                      package_imports, archive_redactions)
            expected = tuple(sql for model in models for sql in (
                sqlite_guards.ddl(model) if dialect == 'sqlite' else model.GUARDS.postgresql_ddl))
            assert set(expected) <= set(statements)
            functions = [i for i, sql in enumerate(statements)
                         if sql.startswith('CREATE FUNCTION')]
            triggers = [i for i, sql in enumerate(statements)
                        if sql.startswith(('CREATE TRIGGER', 'CREATE CONSTRAINT TRIGGER'))]
            if dialect == 'postgresql':
                assert len(triggers) == (109 + len(heart_invalidation.GUARDS.pg) + 18 + 4 + 2
                                         + len(step_invalidation.GUARDS.pg)
                                         + len(coverage_invalidation.GUARDS.pg)
                                         + len(sleep_choices.GUARDS.pg)
                                         + len(apple_packages.GUARDS.pg)
                                         + len(context_journal.GUARDS.pg) + 7 + 1
                                         + len(package_imports.GUARDS.pg)
                                         + len(archive_redactions.GUARDS.pg))
                assert len(functions) == (29 + len(heart_invalidation.GUARDS.functions) + 1
                                          + len(step_invalidation.GUARDS.functions)
                                          + len(coverage_invalidation.GUARDS.functions)
                                          + len(context_journal.GUARDS.functions) + 7 + 1)
                assert max(functions) < min(triggers)
            else:
                added = {
                    **NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL,
                    **PLUGIN_NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL,
                }
                receipt_count = len(sqlite_guards.definitions(package_imports.GUARDS))
                ledger_count = len(sqlite_guards.definitions(archive_redactions.GUARDS))
                assert len(triggers) == (
                    104 + 21 + 4 + 3 + 2 + 4 + 7 + 7 + 1 + len(added) + receipt_count
                    + ledger_count
                )
                assert {sql for _, sql in added.values()} <= set(statements)
            views = [i for i, sql in enumerate(statements) if sql.startswith('CREATE VIEW')]
            assert max(triggers) < min(views)
            counts = Counter(statements)
            for sql in expected:
                assert counts[sql] == 1, sql

    # Execute SQLite DDL too: duplicate trigger registration must fail create_all.
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with engine.connect() as connection:
        triggers = dict(connection.execute(text(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
        )).all())
    expected = sqlite_guards.definitions()
    assert triggers.keys() == expected.keys()
    for name, (_, sql) in expected.items():
        assert triggers[name] == sql
    engine.dispose()
    """
)


@pytest.mark.parametrize(
    "first",
    [
        "identity",
        "identity_constants",
        "identity_tables",
        "identity_queries",
        "identity_guards",
        "raw_versions",
        "raw_rejections",
        "manual_flags",
        "sleep_choices",
        "retrieval",
        "webhook_status",
        "garmin",
        "oauth_credentials",
        "heart_invalidation",
        "heart_projection",
        "step_invalidation",
        "step_projection",
        "coverage_invalidation",
        "coverage_projection",
        "garmin_files",
        "plugins",
        "plugin_archive",
        "plugin_metric_history",
        "apple",
        "apple_packages",
        "context_journal",
    ],
)
def test_cold_imports_register_models_and_guards_once(first):
    # Use a fresh interpreter: conftest already imports app.models in the test process.
    result = subprocess.run(
        [sys.executable, "-c", COLD_IMPORT_SCRIPT, f"app.models.{first}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
