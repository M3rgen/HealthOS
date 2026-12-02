"""Translate retired Apple revisions before Alembic plans an online upgrade."""

from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError
from sqlalchemy import Column, MetaData, String, Table

from migrations.apple_core_catalog import existing_tables, lock_tables, validate
from migrations.apple_core_schema import NAMES
from migrations.command_scope import alembic_command_name

# The core parent of each old revision. The merge revisions added no SQL.
PLACEHOLDER_STAMP = "20261107_a001"
CORE_PARENTS = {
    PLACEHOLDER_STAMP: "20261107_0025",
    "20261111_a002": "20261109_0029",
    "20261112_a003": "20261111_0033",
    "20261112_a004": "20261112_0034",
    "20261114_a005": "20261114_0036",
    "20261115_a006": "20261115_0039",
    "20261115_a007": "20261115_0040",
    "20261116_a008": "20261116_0041",
    "20261120_a009": "20261120_0042",
}


def translate_legacy_apple_stamp(context: MigrationContext) -> tuple[str, str] | None:
    """Validate the archive and replace the sole retired Apple version row."""
    if alembic_command_name(context.opts.get("fn")) != "upgrade":
        return None
    bind, script = context.connection, context.script
    if context.as_sql or bind is None or script is None:
        return None
    heads = context.get_current_heads()
    candidates = CORE_PARENTS.keys() & set(heads)
    if not candidates:
        return None
    missing = candidates - {revision.revision for revision in script.walk_revisions()}
    if not missing:
        return None
    if len(heads) != 1:
        raise CommandError("Legacy Apple stamp requires exactly one row in the version table")
    legacy = heads[0]

    if bind.dialect.name == "sqlite":
        lock_tables(bind)
    present = existing_tables(bind)
    if absent := set(NAMES) - present:
        if present or legacy != PLACEHOLDER_STAMP:
            raise RuntimeError(
                f"Apple archive is incomplete for {legacy}. Missing tables: "
                + ", ".join(sorted(absent))
            )
    else:
        if bind.dialect.name == "postgresql":
            lock_tables(bind)
        validate(bind)
    if context.get_current_heads() != heads:
        raise CommandError("Version table changed during Apple stamp translation")

    version = Table(
        context.version_table,
        MetaData(),
        Column("version_num", String(32)),
        schema=context.version_table_schema,
    )
    core = CORE_PARENTS[legacy]
    result = bind.execute(
        version.update().where(version.c.version_num == legacy).values(version_num=core)
    )
    if result.rowcount != 1:
        raise CommandError("Version table changed during Apple stamp translation")
    return legacy, core
