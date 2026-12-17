import pytest
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect
from support.migration_chain import HEAD
from support.package_columns import PINNED_COLUMNS

from app.services.archive.package import catalog

pytestmark = pytest.mark.integration


def test_migrated_inventory_is_exact(database_url, migrated):
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        with engine.connect() as connection:
            assert MigrationContext.configure(connection).get_current_heads() == (HEAD,)
            schema = inspect(connection)
            table_names = set(schema.get_table_names(schema="public"))
            assert {"context_journal_entries", "context_journal_labels"} <= table_names
            assert table_names == set(catalog.TABLE_CATALOG)
            assert "raw_health_data_history" in schema.get_view_names(schema="public")
            catalog.preflight(connection)
            for name, columns in PINNED_COLUMNS.items():
                assert {column["name"] for column in schema.get_columns(name, schema="public")} == (
                    set(columns.split())
                ), name

            connection.exec_driver_sql("CREATE TABLE public.plugin_catalog_test_unknown (id int)")
            with pytest.raises(ValueError, match="unclassified.*plugin_catalog_test_unknown"):
                catalog.preflight(connection)
    finally:
        engine.dispose()
