"""Rewrite ``garmin_api_responses`` once 0064 has replaced token bodies in it.

PostgreSQL keeps the previous version of an updated row in the table's files until the space is
used again, and a plain ``VACUUM`` only marks it free. ``VACUUM FULL`` writes the table, its
TOAST table and its indexes to new files without the old versions, so the tokens 0064 replaced
are gone from the live database files. Backups, WAL segments not yet recycled and freed disk
blocks are out of its reach (docs/MIGRATIONS.md).

A revision of its own, because ``VACUUM FULL`` cannot run in a transaction: the autocommit step
first commits 0064 with its stamp. An upgrade that stops here stays at 0064 with every body
replaced and recorded, and the next ``alembic upgrade head`` runs only this step again. Without
a row 0064 changed nothing is rewritten and the upgrade stays one transaction.

``VACUUM FULL`` copies a replaced version while a transaction older than the replacement is open
somewhere on the server, a writing one in another database included. The step therefore waits
until none is, holding no lock: up to ten seconds for a session, a prepared transaction or a
replication slot, which may never end, and up to thirty minutes while only autovacuum workers
are left, which end by themselves (after a restore they analyze every new table). It then takes
the table's lock within two seconds. If a limit passes it fails with nothing lost. The
append-only triggers stay on throughout; the step checks that both are the same and ENABLE
ALWAYS afterwards.

Nothing to do in the SQLite test engine: its upgrade is one transaction, in which ``VACUUM``
cannot run, and it holds no installation's data. downgrade() has nothing to undo.
"""

import time

import sqlalchemy as sa
from alembic import op

revision = "20261227_0065_token_rewrite"
down_revision = "20261227_0064_token_placeholder"
branch_labels = None
depends_on = None

TABLE = "garmin_api_responses"
SESSION_WAIT = 10.0
AUTOVACUUM_WAIT = 30 * 60.0
TELL_AFTER = 30.0
REWRITE = f"VACUUM (FULL) public.{TABLE}"
# A package import carries the ledger but no token exchange: such an archive has no old body.
CHANGED_SQL = (
    f"SELECT EXISTS (SELECT 1 FROM public.archive_redactions l JOIN public.{TABLE} r "
    f"ON r.id = l.row_id WHERE l.table_name = '{TABLE}' AND l.revision = '{down_revision}')"
)
NOW_SQL = "SELECT pg_snapshot_xmax(pg_current_snapshot())::text"
# Whether a session and whether an autovacuum worker still holds the versions from before :start.
# While a transaction that wrote before :start runs anywhere on the server, every new snapshot
# reaches back past it: an autovacuum ANALYZE is one from its first row in pg_statistic until it
# commits. After that only snapshots taken earlier in this database count. A plain autovacuum
# (VACUUM without ANALYZE) holds no row version, PostgreSQL ignores it for both. A writer that
# is not found among the backends counts as a session: only the short limit may apply to it.
HOLDERS_SQL = """
WITH start AS (
    SELECT CAST(CAST(:start AS xid8) AS xid) AS xid,
           pg_snapshot_xmin(pg_current_snapshot()) < CAST(:start AS xid8) AS writing
), backends AS (
    SELECT backend_xid, backend_xmin, datid IS NULL OR datname = current_database() AS here,
           COALESCE(backend_type = 'autovacuum worker', false) AS worker,
           COALESCE(query LIKE 'autovacuum: VACUUM %'
                    AND query NOT LIKE 'autovacuum: VACUUM ANALYZE %', false) AS plain
    FROM pg_stat_activity WHERE pid <> pg_backend_pid()
), writers AS (
    SELECT worker FROM backends, start
    WHERE writing AND age(backend_xid) > age(xid) AND NOT (worker AND plain)
    UNION ALL
    SELECT false FROM pg_prepared_xacts, start WHERE writing AND age(transaction) > age(xid)
), holders AS (
    SELECT worker FROM writers
    UNION ALL
    SELECT worker FROM backends, start
    WHERE here AND age(backend_xmin) > age(xid) AND NOT (worker AND plain)
    UNION ALL
    SELECT false FROM pg_replication_slots, start WHERE age(xmin) > age(start.xid)
)
SELECT EXISTS (SELECT 1 FROM holders WHERE NOT worker)
           OR (writing AND NOT EXISTS (SELECT 1 FROM writers)) AS session,
       EXISTS (SELECT 1 FROM holders WHERE worker) AS autovacuum
FROM start
"""
STATE_SQL = f"""
SELECT pg_relation_filenode('public.{TABLE}'), ARRAY(
    SELECT tgname || ' ' || tgenabled::text || ' ' || pg_get_triggerdef(oid) FROM pg_trigger
    WHERE tgrelid = 'public.{TABLE}'::regclass AND tgenabled = 'A'
      AND tgname IN ('{TABLE}_append_only', '{TABLE}_no_truncate') ORDER BY tgname
)
"""
UNFINISHED = (
    "Every token body is already replaced and recorded, and the database stays at "
    f"{down_revision}; run the upgrade again"
)


def _holders(bind: sa.Connection, start: str) -> tuple[bool, bool]:
    session, autovacuum = bind.execute(sa.text(HOLDERS_SQL), {"start": start}).one()
    return session, autovacuum


def _wait_for_older_transactions(bind: sa.Connection) -> None:
    start = bind.scalar(sa.text(NOW_SQL))
    began = time.monotonic()
    session_since = None
    told = False
    while True:
        session, autovacuum = _holders(bind, start)
        if not (session or autovacuum):
            return
        now = time.monotonic()
        # From when a session was first seen: one that came during a long wait for autovacuum
        # has its own ten seconds.
        session_since = (now if session_since is None else session_since) if session else None
        if session_since is not None and now - session_since >= SESSION_WAIT:
            raise RuntimeError(
                f"{revision}: another transaction has been open since before this step, and "
                f"{TABLE} would be rewritten with the old bodies in it. {UNFINISHED} once it "
                "has ended (a backup, an open psql, a long read)."
            )
        if now - began >= AUTOVACUUM_WAIT:
            raise RuntimeError(
                f"{revision}: autovacuum has been working since before this step for "
                f"{AUTOVACUUM_WAIT / 60:.0f} minutes, and {TABLE} would be rewritten with the "
                f"old bodies in it. {UNFINISHED} once it has finished."
            )
        if not told and now - began >= TELL_AFTER:
            print(
                f"{revision}: waiting for autovacuum to finish before {TABLE} is rewritten, "
                f"{now - began:.0f}s so far, at most {AUTOVACUUM_WAIT / 60:.0f} minutes"
            )
            told = True
        time.sleep(0.25)


def _rewrite(bind: sa.Connection) -> None:
    _wait_for_older_transactions(bind)
    filenode, triggers = bind.execute(sa.text(STATE_SQL)).one()
    started = time.monotonic()
    try:
        bind.execute(sa.text(REWRITE))
    except sa.exc.DBAPIError as exc:
        raise RuntimeError(
            f"{revision}: {TABLE} could not be rewritten ({type(exc.orig).__name__}). "
            f"{UNFINISHED} once nothing else uses the table."
        ) from exc
    seconds = time.monotonic() - started
    rewritten, kept = bind.execute(sa.text(STATE_SQL)).one()
    if rewritten == filenode:
        # Without the right to it PostgreSQL only warns and skips the table.
        raise RuntimeError(
            f"{revision}: PostgreSQL skipped the rewrite of {TABLE}. {UNFINISHED} as its owner."
        )
    if len(triggers) != 2 or kept != triggers:
        raise RuntimeError(
            f"{revision}: the append-only triggers of {TABLE} are not both ENABLE ALWAYS and "
            f"unchanged. {UNFINISHED} once `healthos verify` names no trigger."
        )
    print(f"{revision}: {TABLE} rewritten without the replaced bodies, {seconds:.1f}s")


def upgrade() -> None:
    context = op.get_context()
    if context.dialect.name != "postgresql":
        return
    if context.as_sql:
        # A script cannot decide on what it finds; rewriting without need loses nothing.
        with context.autocommit_block():
            op.execute(REWRITE)
        return
    if not op.get_bind().scalar(sa.text(CHANGED_SQL)):
        return
    with context.autocommit_block():
        bind = op.get_bind()
        bind.execute(sa.text("SET lock_timeout = '2s'"))
        # Only the wait for the lock is bounded, whatever the role's or database's default.
        bind.execute(sa.text("SET statement_timeout = 0"))
        try:
            _rewrite(bind)
        finally:
            bind.execute(sa.text("RESET statement_timeout"))
            bind.execute(sa.text("RESET lock_timeout"))


def downgrade() -> None:
    pass
