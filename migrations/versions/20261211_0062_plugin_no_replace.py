"""Refuse conflicting inserts into five plugin evidence tables in the test engine.

0060 left these tables out only because a unit test pinned the DELETE guard's message.
Their writers do plain inserts with no conflict tolerance, so the same BEFORE INSERT
guard as 0060 now stops REPLACE before it can delete a row with recursive triggers off.
Both directions leave the archive rows intact, and PostgreSQL only advances or rewinds
the Alembic stamp: it already refuses the update and delete that a replacement needs.
"""

from importlib import import_module

from alembic import op

revision = "20261211_0062_plugin_no_replace"
down_revision = "20261208_0061_package_imports"
branch_labels = None
depends_on = None

# The guard text and shape stay identical to 0060's; only the table list is new.
_NO_REPLACE = import_module("migrations.versions.20261208_0060_no_replace")
_KEYS = {
    "plugin_applied_revisions": (("plugin_id", "revision"),),
    "plugin_audit": (("id",),),
    "plugin_event_outbox": (("id",),),
    "plugin_payload_chunks": (("stream_id", "ordinal"),),
    "plugin_versions": (("plugin_id", "version"),),
}

SQLITE_TRIGGER_SQL = {
    f"{table}_no_replace": (table, _NO_REPLACE._trigger_sql(table, keys))
    for table, keys in _KEYS.items()
}


def upgrade() -> None:
    if op.get_context().dialect.name == "sqlite":
        for _, sql in SQLITE_TRIGGER_SQL.values():
            op.execute(sql)


def downgrade() -> None:
    # Dropping a guard removes no row, so there is nothing to count before it.
    if op.get_context().dialect.name == "sqlite":
        for name in SQLITE_TRIGGER_SQL:
            op.execute(f"DROP TRIGGER {name}")
