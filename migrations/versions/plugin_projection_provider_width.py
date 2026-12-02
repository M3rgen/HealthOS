"""Widen normalized source identities without rebuilding tables or their readers."""

from alembic import op

from migrations.plugin_projection_table import create_table, drop_empty_table

revision = "20261121_0045"
down_revision = "20261121_0044"
branch_labels = None
depends_on = None

NORMALIZED_TABLES = (
    "active_zone_minutes",
    "distance",
    "energy_expenditure",
    "exercise_sessions",
    "heart_rate",
    "heart_rate_variability",
    "oxygen_saturation",
    "respiratory_rate",
    "resting_heart_rate",
    "scalar_metrics",
    "sleep_sessions",
    "steps",
    "temperature",
    "vo2_max",
    "weight",
)


def lock_tables() -> None:
    tables = ", ".join(f"public.{name}" for name in NORMALIZED_TABLES)
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE")


def resize_provider_columns(length: int) -> None:
    """Keep dependent WHEN guards byte-equivalent and locked throughout resizing.

    PostgreSQL disallows even varchar widening while a trigger's WHEN expression
    depends on the column. Replace just that expression under the table lock,
    then restore the original definition and enabled state in the same transaction.
    The block also executes correctly in a generated offline migration script.
    """
    if op.get_context().dialect.name != "postgresql":
        # SQLite varchar lengths are advisory; rebuilding would damage core views.
        return
    for table in NORMALIZED_TABLES:
        op.execute(
            f"""DO $provider$
DECLARE saved jsonb; guard record;
BEGIN
    SELECT jsonb_agg(jsonb_build_object(
        'name', t.tgname, 'definition', pg_get_triggerdef(t.oid),
        'enabled', t.tgenabled::text)) INTO saved
    FROM pg_trigger t
    WHERE t.tgrelid = 'public.{table}'::regclass
        AND NOT t.tgisinternal AND t.tgqual IS NOT NULL;
    FOR guard IN SELECT * FROM jsonb_to_recordset(coalesce(saved, '[]'::jsonb))
        AS g(name text, definition text, enabled text)
    LOOP
        EXECUTE regexp_replace(
            replace(guard.definition, 'CREATE TRIGGER ', 'CREATE OR REPLACE TRIGGER '),
            ' WHEN \\(.*\\) EXECUTE FUNCTION ', ' EXECUTE FUNCTION ');
    END LOOP;
    ALTER TABLE public.{table} ALTER COLUMN provider TYPE varchar({length});
    FOR guard IN SELECT * FROM jsonb_to_recordset(coalesce(saved, '[]'::jsonb))
        AS g(name text, definition text, enabled text)
    LOOP
        EXECUTE replace(guard.definition, 'CREATE TRIGGER ', 'CREATE OR REPLACE TRIGGER ');
        EXECUTE format('ALTER TABLE public.{table} %s TRIGGER %I',
            CASE guard.enabled WHEN 'A' THEN 'ENABLE ALWAYS' WHEN 'R' THEN 'ENABLE REPLICA'
                WHEN 'D' THEN 'DISABLE' ELSE 'ENABLE' END, guard.name);
    END LOOP;
END
$provider$"""
        )


def upgrade() -> None:
    if op.get_context().dialect.name == "sqlite":
        # sqlite3 needs a write before DDL to include both schema and version stamp in rollback.
        op.execute("UPDATE steps SET provider = provider WHERE 0")
    else:
        lock_tables()
    resize_provider_columns(40)
    create_table()


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("provider width requires an online downgrade check")
    connection = op.get_bind()
    postgres = connection.dialect.name == "postgresql"
    if postgres:
        if (
            connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
            != "read committed"
        ):
            raise RuntimeError("provider width downgrade requires READ COMMITTED")
        lock_tables()
    else:
        # Acquire the SQLite writer lock before checking all tables and changing the stamp.
        op.execute("UPDATE steps SET provider = provider WHERE 0")
    for table in NORMALIZED_TABLES:
        name = f"public.{table}" if postgres else table
        if connection.exec_driver_sql(
            f"SELECT 1 FROM {name} WHERE length(provider) > 16 LIMIT 1"
        ).first():
            raise RuntimeError(f"{table} holds a long provider; downgrade refused")
    drop_empty_table()
    resize_provider_columns(16)
