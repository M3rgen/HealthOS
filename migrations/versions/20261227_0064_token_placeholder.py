"""Replace the Garmin token bodies stored before 8 November 2026 with today's placeholder.

A token exchange (``garmin_api_responses.kind = 'token'``) has kept ``[redacted: garmin bearer
token]`` instead of its body since then; rows written earlier hold the token itself. This
revision gives exactly those rows the placeholder, and only while a row still proves that its
body is what was received (its length is ``body_size`` and its SHA-256 is ``body_sha256``). No
other column and no other row changes: a token row without that proof stays as it is, and
``healthos verify`` keeps reporting it.

Each changed row leaves one row in the new append-only table ``archive_redactions``: which row,
when, by which revision, the digest and size that stay valid, and why. No other stored
body was ever replaced; this one is a maintainer decision of 27 December 2026.

The append-only trigger is off only inside this transaction, under a lock that excludes every
other writer until the commit, and only when there is a row to change. It is back to ENABLE
ALWAYS, and checked, before the revision ends; a failure rolls all of it back. No guard
definition changes. Frozen SQL, independent of application modules.

downgrade() cannot bring a body back and changes no archive row; it refuses while the ledger
holds a row.
"""

import hashlib

import sqlalchemy as sa
from alembic import op

revision = "20261227_0064_token_placeholder"
down_revision = "20261213_0063_daily_validity"
branch_labels = None
depends_on = None

TABLE = "archive_redactions"
RESPONSES = "garmin_api_responses"
PLACEHOLDER = b"[redacted: garmin bearer token]"
REASON = "Garmin bearer token stored before 8 November 2026"
_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")

PG_TRIGGER_SQL = {
    f"{TABLE}_append_only": (
        TABLE,
        f"CREATE TRIGGER {TABLE}_append_only\n"
        f"BEFORE UPDATE OR DELETE ON {TABLE} FOR EACH ROW\n"
        "EXECUTE FUNCTION healthos_refuse_change()",
    ),
    f"{TABLE}_no_truncate": (
        TABLE,
        f"CREATE TRIGGER {TABLE}_no_truncate\n"
        f"BEFORE TRUNCATE ON {TABLE} FOR EACH STATEMENT\n"
        "EXECUTE FUNCTION healthos_refuse_change()",
    ),
}
SQLITE_TRIGGER_SQL = {
    f"{TABLE}_no_{operation.lower()}": (
        TABLE,
        f"CREATE TRIGGER {TABLE}_no_{operation.lower()} BEFORE {operation} ON {TABLE} "
        f"BEGIN SELECT RAISE(ABORT, '{TABLE} keeps every record: {operation} refused'); END",
    )
    for operation in ("UPDATE", "DELETE")
}
SQLITE_TRIGGER_SQL[f"{TABLE}_no_replace"] = (
    TABLE,
    f"CREATE TRIGGER {TABLE}_no_replace BEFORE INSERT ON {TABLE}\n"
    f"WHEN EXISTS (SELECT 1 FROM {TABLE} WHERE id = NEW.id)\n"
    f"  OR EXISTS (SELECT 1 FROM {TABLE} "
    "WHERE table_name = NEW.table_name AND row_id = NEW.row_id)\n"
    f"BEGIN SELECT RAISE(ABORT, '{TABLE} keeps every record: conflicting insert refused'); END",
)

_PG_PLACEHOLDER = f"convert_to('{PLACEHOLDER.decode()}', 'UTF8')"
# One block, so that the offline script (--sql) decides on the rows it finds as well.
PG_REDACT = f"""
DO $$
DECLARE
    recorded bigint;
    changed bigint;
BEGIN
    INSERT INTO public.{TABLE} (table_name, row_id, revision, body_sha256, body_size, reason)
    SELECT '{RESPONSES}', id, '{revision}', body_sha256, body_size, '{REASON}'
    FROM public.{RESPONSES}
    WHERE kind = 'token' AND body <> {_PG_PLACEHOLDER}
      AND length(body) = body_size AND encode(sha256(body), 'hex') = body_sha256
    ORDER BY id;
    GET DIAGNOSTICS recorded = ROW_COUNT;
    IF recorded = 0 THEN
        RETURN;
    END IF;
    ALTER TABLE public.{RESPONSES} DISABLE TRIGGER {RESPONSES}_append_only;
    UPDATE public.{RESPONSES} AS r SET body = {_PG_PLACEHOLDER}
    FROM public.{TABLE} AS l
    WHERE l.table_name = '{RESPONSES}' AND l.revision = '{revision}' AND l.row_id = r.id
      AND r.body <> {_PG_PLACEHOLDER};
    GET DIAGNOSTICS changed = ROW_COUNT;
    ALTER TABLE public.{RESPONSES} ENABLE ALWAYS TRIGGER {RESPONSES}_append_only;
    IF changed <> recorded THEN
        RAISE EXCEPTION USING MESSAGE = '{revision}: ' || recorded || ' rows recorded, '
            || changed || ' changed; nothing was kept';
    END IF;
END $$
"""
# Runs whether or not a row changed: the revision never ends with the guard off.
PG_CHECK = f"""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_trigger
        WHERE tgrelid = 'public.{RESPONSES}'::regclass
          AND tgname = '{RESPONSES}_append_only' AND tgenabled = 'A'
    ) THEN
        RAISE EXCEPTION USING MESSAGE =
            '{revision}: {RESPONSES}_append_only is not ENABLE ALWAYS; nothing was kept';
    END IF;
END $$
"""


def _create_ledger(postgres: bool) -> None:
    op.create_table(
        TABLE,
        sa.Column("id", _ID, autoincrement=True, nullable=False),
        sa.Column(
            "redacted_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("table_name", sa.String(63), nullable=False),
        sa.Column("row_id", sa.BigInteger(), nullable=False),
        sa.Column("revision", sa.String(32), nullable=False),
        sa.Column("body_sha256", sa.String(64), nullable=False),
        sa.Column("body_size", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(200), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{TABLE}")),
        sa.UniqueConstraint("table_name", "row_id", name=op.f(f"uq_{TABLE}_row")),
    )
    for _, sql in (PG_TRIGGER_SQL if postgres else SQLITE_TRIGGER_SQL).values():
        op.execute(sql)
    if postgres:
        for name in PG_TRIGGER_SQL:
            op.execute(f"ALTER TABLE {TABLE} ENABLE ALWAYS TRIGGER {name}")


def _redact_sqlite(bind: sa.Connection) -> None:
    rows = bind.exec_driver_sql(
        f"SELECT id, body, body_sha256, body_size FROM {RESPONSES} "
        "WHERE kind = 'token' AND body <> ? ORDER BY id",
        (PLACEHOLDER,),
    ).all()
    proven = [
        (row.id, row.body_sha256, row.body_size)
        for row in rows
        if isinstance(row.body, bytes)
        and len(row.body) == row.body_size
        and hashlib.sha256(row.body).hexdigest() == row.body_sha256
    ]
    if not proven:
        return
    guard = (
        f"SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = '{RESPONSES}_no_update'"
    )
    definition = bind.exec_driver_sql(guard).scalar_one()
    for row_id, digest, size in proven:
        bind.exec_driver_sql(
            f"INSERT INTO {TABLE} (table_name, row_id, revision, body_sha256, body_size, reason) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (RESPONSES, row_id, revision, digest, size, REASON),
        )
    bind.exec_driver_sql(f"DROP TRIGGER {RESPONSES}_no_update")
    for row_id, _, _ in proven:
        bind.exec_driver_sql(f"UPDATE {RESPONSES} SET body = ? WHERE id = ?", (PLACEHOLDER, row_id))
    bind.exec_driver_sql(definition)
    if bind.exec_driver_sql(guard).scalar() != definition:
        raise RuntimeError(f"{revision}: {RESPONSES}_no_update was not restored")


def upgrade() -> None:
    context = op.get_context()
    if context.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '2s'")
        # Excludes every writer, not readers or pg_dump, until the commit: no other session
        # can write while the trigger is off.
        op.execute(f"LOCK TABLE public.{RESPONSES} IN SHARE ROW EXCLUSIVE MODE")
        _create_ledger(True)
        op.execute(PG_REDACT)
        op.execute(PG_CHECK)
    else:
        if context.as_sql:
            raise RuntimeError(f"{revision} must read the rows it changes: run it online")
        bind = op.get_bind()
        if not bind.connection.driver_connection.in_transaction:
            bind.exec_driver_sql("BEGIN IMMEDIATE")
        _create_ledger(False)
        _redact_sqlite(bind)
    if not context.as_sql:
        changed = op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}"))
        print(f"{revision}: {changed} token bodies replaced with the placeholder")


def downgrade() -> None:
    # The replaced bodies are gone (only older backups hold them): the rows keep the
    # placeholder, and a ledger that names them is never dropped.
    context = op.get_context()
    if context.as_sql:
        raise RuntimeError(f"{TABLE} must be checked before an online downgrade")
    bind = op.get_bind()
    if context.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '2s'")
        op.execute(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE")
    elif not bind.connection.driver_connection.in_transaction:
        bind.exec_driver_sql("BEGIN IMMEDIATE")
    if bind.scalar(sa.text(f"SELECT count(*) FROM {TABLE}")):
        raise RuntimeError(f"{TABLE} holds rows; downgrade refused")
    op.drop_table(TABLE)
