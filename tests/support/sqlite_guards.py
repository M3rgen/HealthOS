"""SQLite model DDL and registration; production imports never reach this module."""

from importlib import import_module

from sqlalchemy import DDL, REAL, BigInteger, CheckConstraint, Engine, Integer, Table, event, text

from app.db import guards
from app.db.base import Base
from app.models import archive_redactions, context_journal, package_imports
from app.models import derived_invalidation as derived_model
from app.models import identity_guards as identity_model
from app.models import plugin_metric_history as metric_model
from app.models import raw_versions as raw_model
from migrations.metric_history_schema import SQLITE_TRIGGERS as METRIC_TRIGGERS
from migrations.versions import plugin_v1_tables
from support.migration_chain import (
    DAILY_VALIDITY_MIGRATION,
    NO_REPLACE_MIGRATION,
    PACKAGE_IMPORT_MIGRATION,
    PLUGIN_NO_REPLACE_MIGRATION,
    TOKEN_PLACEHOLDER_MIGRATION,
)
from support.sqlite_guard_helpers import append_only

# The unit schema uses the migrations' frozen test DDL, rather than maintaining a second
# implementation. These revisions have no runtime dependencies on app.models.
SPECIAL = (
    (archive_redactions.GUARDS, TOKEN_PLACEHOLDER_MIGRATION.SQLITE_TRIGGER_SQL),
    (package_imports.GUARDS, PACKAGE_IMPORT_MIGRATION._SQLITE_TRIGGERS),
    (
        context_journal.GUARDS,
        import_module("migrations.versions.20261203_0056_context_journal")._SQLITE_TRIGGERS,
    ),
    (metric_model.GUARDS, METRIC_TRIGGERS),
    (
        raw_model.GUARDS,
        import_module("migrations.versions.20261020_0011_raw_versions")._SQLITE_TRIGGERS,
    ),
    (
        identity_model.GUARDS,
        import_module("migrations.versions.20261021_0012_record_identity")._SQLITE_TRIGGERS,
    ),
    (
        derived_model.GUARDS,
        DAILY_VALIDITY_MIGRATION.SQLITE_TRIGGER_SQL,
    ),
)


def definitions(declaration=None):
    triggers = {}
    for owner in guards.REGISTRY if declaration is None else (declaration,):
        sql = next((sql for special, sql in SPECIAL if special is owner), None)
        if set(owner.immutable_tables) & set(plugin_v1_tables.IMMUTABLE):
            sql = plugin_v1_tables.sqlite_guards(owner.immutable_tables)
        elif sql is None:
            sql = append_only(owner)
        if duplicate := triggers.keys() & sql.keys():
            raise ValueError(f"Duplicate archive guard definitions: {sorted(duplicate)}")
        triggers.update(sql)
    # Per-model inventories compare against their original migrations. Install the later
    # replacement guards once in the full inventory used for creating and verifying schemas.
    if declaration is None:
        tables = {table for table, _ in triggers.values()}
        for migration in (NO_REPLACE_MIGRATION, PLUGIN_NO_REPLACE_MIGRATION):
            triggers.update(
                {
                    name: (table, sql)
                    for name, (table, sql) in migration.SQLITE_TRIGGER_SQL.items()
                    if table in tables
                }
            )
    return triggers


def ddl(model):
    return (*(sql for _, sql in definitions(model.GUARDS).values()), *model.GUARDS.extra)


SQLITE_TRIGGER_SQL = definitions()


def create_guards(target, connection, **kwargs):
    triggers = definitions()
    tables = {table.name for table in kwargs.get("tables", ())}
    statements = (
        *(
            sql
            for table, sql in triggers.values()
            if (table not in plugin_v1_tables.IMMUTABLE and table != metric_model.TABLE)
            or table in tables
        ),
        *(sql for declaration in guards.REGISTRY for sql in declaration.extra),
    )
    for statement in statements:
        DDL(statement).execute_if(dialect="sqlite")(target, connection, **kwargs)


# Index predicates SQLite cannot parse, as migration 20261116_0041 builds them there.
SQLITE_PREDICATES = {"ix_raw_health_data_long_steps": text("data_type = 'steps'")}


def adapt_index_predicates(table: Table) -> None:
    for index in table.indexes:
        if (where := index.dialect_options["postgresql"].get("where")) is not None:
            index.dialect_options["sqlite"]["where"] = SQLITE_PREDICATES.get(
                index.name or "", where
            )


def adapt_created_tables(target, connection, **kwargs):
    if connection.dialect.name == "sqlite":
        # Leaf suites can register models after install() has run.
        for table in kwargs.get("tables", ()):
            adapt_index_predicates(table)


def install():
    """Adapt only the test schema; PostgreSQL DDL stays identical before and after this call."""
    if not event.contains(Engine, "engine_connect", plugin_v1_tables.configure_sqlite):
        event.listen(Engine, "engine_connect", plugin_v1_tables.configure_sqlite)
    if not event.contains(Engine, "engine_connect", DAILY_VALIDITY_MIGRATION.configure_sqlite):
        event.listen(Engine, "engine_connect", DAILY_VALIDITY_MIGRATION.configure_sqlite)
    receipts = package_imports.PackageImport.__table__
    existing_sql = {
        str(item.sqltext) for item in receipts.constraints if isinstance(item, CheckConstraint)
    }
    for name, sql in PACKAGE_IMPORT_MIGRATION._SQLITE_CHECKS.items():
        if sql not in existing_sql:
            receipts.append_constraint(CheckConstraint(sql, name=name).ddl_if(dialect="sqlite"))
    metric_table = Base.metadata.tables[metric_model.TABLE]
    metric_table.dialect_options["sqlite"]["autoincrement"] = True
    value = metric_table.c.value
    if "sqlite" not in value.type._variant_mapping:
        value.type = value.type.with_variant(REAL(), "sqlite")
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if (
                isinstance(column.type, BigInteger)
                and "sqlite" not in column.type._variant_mapping
                and (
                    (column.primary_key and column.autoincrement is True)
                    or column.foreign_keys
                    or (table.name, column.name)
                    in {
                        ("raw_health_data_rejections", "response_id"),
                        ("raw_rejection_acks", "through_id"),
                        ("retrieval_event_rejections", "event_id"),
                    }
                )
            ):
                column.type = column.type.with_variant(Integer(), "sqlite")
        adapt_index_predicates(table)
    if not event.contains(Base.metadata, "before_create", adapt_created_tables):
        event.listen(Base.metadata, "before_create", adapt_created_tables)
    if not event.contains(Base.metadata, "after_create", create_guards):
        event.listen(Base.metadata, "after_create", create_guards)
