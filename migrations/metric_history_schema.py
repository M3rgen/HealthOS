"""Frozen schema of core revision 0049."""

import sqlalchemy as sa

TABLE = "plugin_metric_results"
WINDOW_COLUMNS = ("plugin_id", "owner_key", "local_id", "window_key")


def metric_history_table(postgresql: bool) -> sa.Table:
    return sa.Table(
        TABLE,
        sa.MetaData(schema="public" if postgresql else None),
        sa.Column(
            "id",
            sa.BigInteger() if postgresql else sa.Integer(),
            *([sa.Identity()] if postgresql else []),
            autoincrement=True,
        ),
        sa.Column("plugin_id", sa.String(33), nullable=False),
        sa.Column("local_id", sa.String(48), nullable=False),
        sa.Column("owner_key", sa.CHAR(64), nullable=False),
        sa.Column("owner_kind", sa.String(12), nullable=False),
        sa.Column("result_version", sa.BigInteger(), nullable=False),
        sa.Column("format_version", sa.SmallInteger(), nullable=False),
        sa.Column("read_contract", sa.SmallInteger()),
        sa.Column("plugin_version", sa.String(127), nullable=False),
        sa.Column("release_kind", sa.String(16), nullable=False),
        sa.Column("release_digest", sa.CHAR(64), nullable=False),
        sa.Column("method_version", sa.Text(), nullable=False),
        sa.Column("unit", sa.Text(), nullable=False),
        sa.Column("parameters", sa.Text()),
        sa.Column("window_start_us", sa.BigInteger(), nullable=False),
        sa.Column("window_stop_us", sa.BigInteger(), nullable=False),
        sa.Column("timezone", sa.String(255), nullable=False),
        sa.Column("window_key", sa.CHAR(64), nullable=False),
        sa.Column("provenance", sa.String(12), nullable=False),
        sa.Column("cutoff_basis", sa.String(20), nullable=False),
        sa.Column("cutoff_us", sa.BigInteger(), nullable=False),
        sa.Column("produced_us", sa.BigInteger(), nullable=False),
        sa.Column("inputs", sa.Text(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("coverage", sa.Text(), nullable=False),
        sa.Column("selection", sa.Text()),
        sa.Column("input_digest", sa.CHAR(64), nullable=False),
        sa.Column("result_digest", sa.CHAR(64), nullable=False),
        sa.Column("value", sa.Double() if postgresql else sa.REAL()),
        sa.Column("missing_reason", sa.Text()),
        sa.Column("uncertainty", sa.Text()),
        sa.Column("entry_bytes", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_plugin_metric_results"),
        sa.UniqueConstraint(*WINDOW_COLUMNS, "result_version", name="uq_plugin_metric_version"),
        sa.UniqueConstraint(*WINDOW_COLUMNS, "input_digest", name="uq_plugin_metric_input"),
        sa.Index("ix_plugin_metric_history", "plugin_id", "owner_key", "local_id", "id"),
        sa.CheckConstraint(
            "result_version > 0 AND format_version > 0 AND "
            "(read_contract IS NULL OR read_contract > 0)",
            name="ck_plugin_metric_results_positive_versions",
        ),
        sa.CheckConstraint(
            "window_stop_us > window_start_us", name="ck_plugin_metric_results_window_order"
        ),
        sa.CheckConstraint(
            "entry_bytes BETWEEN 1 AND 131072", name="ck_plugin_metric_results_entry_size"
        ),
        sa.CheckConstraint(
            "provenance IN ('host_read', 'declared')", name="ck_plugin_metric_results_provenance"
        ),
        sa.CheckConstraint(
            "cutoff_basis IN ('read_snapshot', 'invocation_start')",
            name="ck_plugin_metric_results_cutoff_basis",
        ),
        sa.CheckConstraint(
            "value IS NOT NULL OR (missing_reason IS NOT NULL AND length(missing_reason) > 0)",
            name="ck_plugin_metric_results_missing_reason",
        ),
        sa.CheckConstraint(
            " AND ".join(
                f"length({column}) = 64"
                for column in (
                    "owner_key",
                    "window_key",
                    "release_digest",
                    "input_digest",
                    "result_digest",
                )
            ),
            name="ck_plugin_metric_results_digest_lengths",
        ),
        sa.CheckConstraint(
            " AND ".join(
                f"length({column}) > 0"
                for column in (
                    "plugin_id",
                    "local_id",
                    "owner_kind",
                    "plugin_version",
                    "release_kind",
                    "method_version",
                    "unit",
                    "timezone",
                    "inputs",
                    "evidence",
                    "coverage",
                )
            ),
            name="ck_plugin_metric_results_required_text",
        ),
        sqlite_autoincrement=not postgresql,
    )


POSTGRESQL_DDL = tuple(
    statement
    for suffix, operation, level in (
        ("append_only", "UPDATE OR DELETE", "ROW"),
        ("no_truncate", "TRUNCATE", "STATEMENT"),
    )
    for statement in (
        f"CREATE TRIGGER {TABLE}_{suffix} BEFORE {operation} ON public.{TABLE} "
        f"FOR EACH {level} EXECUTE FUNCTION public.healthos_refuse_change()",
        f"ALTER TABLE public.{TABLE} ENABLE ALWAYS TRIGGER {TABLE}_{suffix}",
    )
)

SQLITE_TRIGGERS = {
    f"{TABLE}_no_{operation.lower()}": (
        TABLE,
        f"CREATE TRIGGER {TABLE}_no_{operation.lower()} BEFORE {operation} ON {TABLE} "
        f"BEGIN SELECT RAISE(ABORT, '{TABLE} keeps every record: {operation} refused'); END",
    )
    for operation in ("UPDATE", "DELETE")
}

# A conflicting INSERT OR REPLACE can implicitly delete a row even when another
# connection has recursive_triggers disabled. Cover each possible conflict target.
_WINDOW_MATCH = " AND ".join(f"{column} = NEW.{column}" for column in WINDOW_COLUMNS)
SQLITE_TRIGGERS[f"{TABLE}_no_replace"] = (
    TABLE,
    f"""CREATE TRIGGER {TABLE}_no_replace BEFORE INSERT ON {TABLE}
WHEN EXISTS (SELECT 1 FROM {TABLE} WHERE id = NEW.id)
  OR EXISTS (SELECT 1 FROM {TABLE} WHERE {_WINDOW_MATCH}
             AND result_version = NEW.result_version)
  OR EXISTS (SELECT 1 FROM {TABLE} WHERE {_WINDOW_MATCH}
             AND input_digest = NEW.input_digest)
BEGIN SELECT RAISE(ABORT, '{TABLE} keeps every record: conflicting insert refused'); END""",
)
