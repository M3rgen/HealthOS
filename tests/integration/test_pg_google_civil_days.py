"""The sparse civil-day index of Google summaries on PostgreSQL (migration 0063).

The shared ``pg_sessions`` run in America/Los_Angeles, so every check here also proves that
the index takes UTC days explicitly. The migration cycle runs its connections in
Europe/Brussels.
"""

import asyncio
import hashlib
import io
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from derived_records import store
from sqlalchemy import create_engine, event, make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.daily_validity_google import DATE_PARTS, REST, discordant_rest
from support.google_civil_days import (
    SPARSE_INDEX,
    check_corrections,
    check_discordant_rows,
    check_retained_date_parts,
    check_sparse_arm_matches_scan_arm,
    relation_plan,
    scan,
    seed_vectors,
    stored,
)
from support.migration_chain import DAILY_VALIDITY, HEAD, PLUGIN_NO_REPLACE

from app.db.engine import ASYNCPG_SERVER_SETTINGS
from app.models import google_civil_days
from app.services.archive.package import load
from migrations import google_civil_day_sql

pytestmark = pytest.mark.integration

_OBJECTS = """
SELECT 'table', c.relname::text FROM pg_class c
  WHERE c.relnamespace = 'public'::regnamespace AND c.relname = 'google_summary_discordant_days'
UNION ALL SELECT 'function', p.proname::text FROM pg_proc p
  WHERE p.pronamespace = 'public'::regnamespace AND p.proname LIKE 'healthos_google_summary%'
UNION ALL SELECT 'trigger', t.tgname::text FROM pg_trigger t
  WHERE NOT t.tgisinternal AND t.tgname LIKE 'google_summary_discordant%'
ORDER BY 1, 2
"""
_INSTALLED = [
    ("function", "healthos_google_summary_day"),
    ("function", "healthos_google_summary_discordant_insert"),
    ("function", "healthos_google_summary_discordant_update"),
    ("table", "google_summary_discordant_days"),
    ("trigger", "google_summary_discordant_insert"),
    ("trigger", "google_summary_discordant_update"),
]


def _sync(url):
    return url.replace("+asyncpg", "+psycopg")


async def test_pg_discordant_rows_match_literals_and_scan(pg_sessions):
    await check_discordant_rows(pg_sessions)


async def test_pg_discordant_row_follows_corrections(pg_sessions):
    await check_corrections(pg_sessions)


@pytest.mark.parametrize("date_spelling,expected", DATE_PARTS)
async def test_pg_discordant_row_follows_retained_date_parts(pg_sessions, date_spelling, expected):
    await check_retained_date_parts(pg_sessions, date_spelling, expected)


async def test_pg_frozen_function_is_the_installed_body(pg_sessions):
    async with pg_sessions() as session:
        body = await session.scalar(
            text("SELECT prosrc FROM pg_proc WHERE proname = 'healthos_google_summary_day'")
        )
    assert body == f"SELECT {google_civil_day_sql.PG_CIVIL_SELECT}"


async def test_pg_civil_index_upgrade_downgrade_reupgrade(
    database_url, alembic_config, monkeypatch
):
    monkeypatch.setenv("PGTZ", "Europe/Brussels")
    engine = create_engine(_sync(database_url))
    writer = create_async_engine(
        database_url,
        connect_args={
            "server_settings": {"TimeZone": "Europe/Brussels", **ASYNCPG_SERVER_SETTINGS}
        },
    )
    sessions = async_sessionmaker(writer, expire_on_commit=False)

    def objects():
        with engine.connect() as connection:
            return [tuple(row) for row in connection.execute(text(_OBJECTS))]

    try:
        command.upgrade(alembic_config, PLUGIN_NO_REPLACE)
        expected = await seed_vectors(sessions)
        assert objects() == []
        command.upgrade(alembic_config, DAILY_VALIDITY)
        assert objects() == _INSTALLED
        assert await stored(sessions) == expected == await scan(sessions)
        command.downgrade(alembic_config, PLUGIN_NO_REPLACE)
        assert objects() == []
        command.upgrade(alembic_config, DAILY_VALIDITY)
        assert await stored(sessions) == expected == await scan(sessions)
    finally:
        await writer.dispose()
        engine.dispose()


async def _store_alone(url, record):
    """A plain 0062 writer on its own engine, committed before it returns."""
    writer = create_async_engine(url, connect_args={"server_settings": ASYNCPG_SERVER_SETTINGS})
    try:
        await store(async_sessionmaker(writer, expire_on_commit=False), REST, record)
    finally:
        await writer.dispose()


@pytest.mark.parametrize(
    "level", ["repeatable read", "serializable", "read committed", "read uncommitted"]
)
async def test_pg_0063_refuses_a_fixed_migration_snapshot(
    database_url, alembic_config, monkeypatch, level
):
    """The review's schedule: the migration login defaults to ``level``; the migration's
    transaction has read its stamp when an ordinary 0062 writer commits a remote summary, and
    only then does 0063 run. A fixed snapshot would index nothing and stamp 0063; the upgrade
    refuses instead, before any change, naming the setting. Under read committed (and read
    uncommitted, which PostgreSQL runs as read committed) the summary is indexed."""
    command.upgrade(alembic_config, PLUGIN_NO_REPLACE)
    engine = create_engine(_sync(database_url))
    sessions = async_sessionmaker(create_async_engine(database_url), expire_on_commit=False)
    engine_from_config = sa.engine_from_config
    armed = {"level": level, "pending": True}

    def migration_engine(*args, connect_args, **kwargs):
        if armed["level"]:
            escaped = armed["level"].replace(" ", "\\ ")
            connect_args["options"] += f" -cdefault_transaction_isolation={escaped}"
        migrating = engine_from_config(*args, connect_args=connect_args, **kwargs)

        @event.listens_for(migrating, "before_cursor_execute")
        def commit_between(connection, cursor, statement, *_):
            # 0063's first statement: its isolation check, or (without one) its stamp lock.
            first = "transaction_isolation" in statement or statement.startswith(
                "LOCK TABLE public.alembic_version"
            )
            if armed["pending"] and first:
                armed["pending"] = False
                record = discordant_rest("between", hours=24)
                with ThreadPoolExecutor(1) as pool:
                    pool.submit(asyncio.run, _store_alone(database_url, record)).result()

        return migrating

    monkeypatch.setattr(sa, "engine_from_config", migration_engine)

    def stamp():
        with engine.connect() as connection:
            return connection.scalar(text("SELECT version_num FROM alembic_version"))

    try:
        if level in ("read committed", "read uncommitted"):
            command.upgrade(alembic_config, DAILY_VALIDITY)
            assert not armed["pending"]
            assert len(await scan(sessions)) == 1
            assert await stored(sessions) == await scan(sessions)
            return
        try:
            command.upgrade(alembic_config, DAILY_VALIDITY)
        except RuntimeError as refused:
            message = str(refused)
        else:
            pytest.fail(
                f"upgraded under {level}: indexed {await stored(sessions)}, "
                f"discordant {await scan(sessions)}"
            )
        assert not armed["pending"]
        assert message == (
            f"20261213_0063_daily_validity runs under read committed only (this transaction: "
            f"{level}): set default_transaction_isolation to read committed for the migrating "
            "login (server, database or role) and run it again"
        )
        assert stamp() == PLUGIN_NO_REPLACE
        with engine.connect() as connection:
            side = "public.google_summary_discordant_days"
            assert connection.scalar(text(f"SELECT to_regclass('{side}')")) is None
        # The same upgrade at the default isolation indexes the summary committed in between.
        armed["level"] = None
        command.upgrade(alembic_config, DAILY_VALIDITY)
        assert stamp() == DAILY_VALIDITY
        assert len(await scan(sessions)) == 1
        assert await stored(sessions) == await scan(sessions)
    finally:
        await sessions.kw["bind"].dispose()
        engine.dispose()


@pytest.mark.parametrize("level", ["repeatable read", "serializable"])
def test_pg_0063_offline_sql_refuses_a_fixed_snapshot(database_url, alembic_config, level):
    """The offline form (``alembic upgrade --sql`` run by psql) refuses the same way, as its
    first statement, and runs once the session is read committed."""
    command.upgrade(alembic_config, PLUGIN_NO_REPLACE)
    buffer = io.StringIO()
    span = f"{PLUGIN_NO_REPLACE}:{DAILY_VALIDITY}"
    command.upgrade(Config("alembic.ini", output_buffer=buffer), span, sql=True)
    script = buffer.getvalue()
    plain = database_url.replace("postgresql+asyncpg://", "postgresql://")
    side = "SELECT to_regclass('public.google_summary_discordant_days')"
    stamp = "SELECT version_num FROM alembic_version"
    escaped = level.replace(" ", "\\ ")
    with psycopg.connect(
        plain, autocommit=True, options=f"-c default_transaction_isolation={escaped}"
    ) as connection:
        with pytest.raises(psycopg.errors.InvalidTransactionState) as refused:
            connection.execute(script)
    assert refused.value.diag.message_primary == (
        f"20261213_0063_daily_validity runs under read committed only (this transaction: "
        f"{level}): set default_transaction_isolation to read committed for the migrating "
        "login (server, database or role) and run it again"
    )
    with psycopg.connect(plain, autocommit=True) as connection:
        assert connection.execute(stamp).fetchone() == (PLUGIN_NO_REPLACE,)
        assert connection.execute(side).fetchone() == (None,)
        connection.execute(script)
        assert connection.execute(stamp).fetchone() == (DAILY_VALIDITY,)
        assert connection.execute(side).fetchone() != (None,)


def test_pg_downgrade_refuses_open_side_reader(database_url, alembic_config):
    command.upgrade(alembic_config, DAILY_VALIDITY)
    engine = create_engine(_sync(database_url))
    try:
        with engine.connect() as reader:
            reader.execute(text("SELECT count(*) FROM google_summary_discordant_days"))
            with pytest.raises(DBAPIError) as refused:
                command.downgrade(alembic_config, PLUGIN_NO_REPLACE)
            assert refused.value.orig.sqlstate == "55P03"
            reader.rollback()
        with engine.connect() as connection:
            assert (
                connection.scalar(text("SELECT version_num FROM alembic_version")) == DAILY_VALIDITY
            )
            assert [tuple(row) for row in connection.execute(text(_OBJECTS))] == _INSTALLED
    finally:
        engine.dispose()


def _guards(database_url):
    """The trigger inventory exactly as the package loader's guard check computes it."""
    url = make_url(database_url).set(drivername="postgresql")
    with psycopg.connect(url.render_as_string(hide_password=False)) as connection:
        rows = connection.execute(load._TRIGGERS).fetchall()
    lines = sorted("|".join(row[:4]) for row in rows)
    digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()
    return (len(lines), digest), all(row[4] == "A" for row in rows)


def test_pg_guard_inventory_0063_clean_and_upgraded(database_url, alembic_config):
    command.upgrade(alembic_config, DAILY_VALIDITY)
    clean, clean_always = _guards(database_url)
    command.downgrade(alembic_config, PLUGIN_NO_REPLACE)
    previous, _ = _guards(database_url)
    command.upgrade(alembic_config, DAILY_VALIDITY)
    upgraded, upgraded_always = _guards(database_url)
    assert clean == upgraded and clean_always and upgraded_always
    assert clean[0] == previous[0] + 2  # the two triggers keeping the civil-day index
    assert clean == load.GUARD_INVENTORY["20261213_0063_daily_validity"]


async def test_pg_upgrade_refuses_a_held_discordant_parent(
    database_url, alembic_config, monkeypatch
):
    """A writer holding a raw summary FOR UPDATE must make 0063 refuse at once (55P03), not
    let the backfill's foreign-key check wait on that row behind granted table locks."""
    import sqlalchemy as sa
    from derived_records import store
    from support.daily_validity_google import REST, discordant_rest

    command.upgrade(alembic_config, PLUGIN_NO_REPLACE)
    writer = create_async_engine(database_url)
    try:
        await store(async_sessionmaker(writer), REST, discordant_rest("held", hours=24))
    finally:
        await writer.dispose()
    engine = create_engine(_sync(database_url))
    engine_from_config = sa.engine_from_config

    def bounded_engine(*args, connect_args, **kwargs):
        connect_args["options"] += " -cstatement_timeout=2000"
        return engine_from_config(*args, connect_args=connect_args, **kwargs)

    monkeypatch.setattr(sa, "engine_from_config", bounded_engine)
    try:
        with engine.begin() as holder:
            holder.execute(
                text(
                    "SELECT id FROM raw_health_data "
                    "WHERE data_type = 'daily-resting-heart-rate' FOR UPDATE"
                )
            ).one()
            with pytest.raises(DBAPIError) as refused:
                command.upgrade(alembic_config, DAILY_VALIDITY)
            assert refused.value.orig.sqlstate == "55P03"
        with engine.connect() as connection:
            stamp = connection.scalar(text("SELECT version_num FROM alembic_version"))
            assert stamp == PLUGIN_NO_REPLACE
            assert [tuple(row) for row in connection.execute(text(_OBJECTS))] == []
    finally:
        engine.dispose()


async def test_pg_sparse_arm_matches_scan_arm(pg_sessions):
    await check_sparse_arm_matches_scan_arm(pg_sessions)


async def test_pg_remote_arm_plan_uses_sparse_index(pg_sessions):
    await seed_vectors(pg_sessions)
    async with pg_sessions() as session, session.begin():
        assert SPARSE_INDEX in await relation_plan(session)


@pytest.mark.parametrize("schema", ["fresh", "upgraded", "0062"])
async def test_pg_verify_guards_on_0063_and_on_an_older_schema(
    database_url, alembic_config, schema
):
    """The archive guard verification passes at head, fresh and upgraded from 0062, and on a
    database still at 0062 reports what is missing instead of failing on 0063's new
    functions when it builds its reference triggers."""
    from app.services.archive.raw_history_verification import verify_guards

    command.upgrade(alembic_config, HEAD if schema == "fresh" else PLUGIN_NO_REPLACE)
    if schema == "upgraded":
        command.upgrade(alembic_config, HEAD)
    engine = create_async_engine(database_url)
    try:
        async with async_sessionmaker(engine)() as session:
            errors = await verify_guards(session)
    finally:
        await engine.dispose()
    if schema != "0062":
        assert errors == []
        return
    for trigger in google_civil_days.SYNC_TRIGGERS:
        assert f"protective trigger missing: raw_health_data.{trigger}" in errors
    # A guarded table a later revision adds is reported the same way (0064).
    for suffix in ("append_only", "no_truncate"):
        name = f"archive_redactions.archive_redactions_{suffix}"
        assert f"protective trigger missing: {name}" in errors


_EXTRACTOR = "public.healthos_google_summary_day"


async def _guard_errors(pg_sessions):
    from app.services.archive.raw_history_verification import verify_guards

    async with pg_sessions() as session:
        return await verify_guards(session)


async def _execute(pg_sessions, *statements):
    async with pg_sessions.begin() as session:
        for statement in statements:
            await session.execute(text(statement))


async def _restore_extractor(pg_sessions):
    await _execute(
        pg_sessions,
        google_civil_days.civil_function_ddl(google_civil_days.pg_civil_select()),
    )


@pytest.mark.parametrize("case", ["remote-alone", "aligned-and-remote"])
async def test_pg_a_damaged_extractor_and_the_keys_it_missed_are_reported(pg_sessions, case):
    """GF closing review: the extractor returns NULL while the summaries are written. Both
    sync triggers stay intact, so only the extractor's identity and the index membership can
    show the damage; once the extractor is restored, the missed keys still show."""
    from support.google_civil_days import archive_errors, membership_error, store_reviewer_case

    await _execute(
        pg_sessions,
        f"CREATE OR REPLACE FUNCTION {_EXTRACTOR}(payload jsonb) RETURNS text "
        "LANGUAGE sql STABLE PARALLEL SAFE AS $civil$SELECT NULL::text$civil$",
    )
    await store_reviewer_case(pg_sessions, case)
    damaged = await _guard_errors(pg_sessions)
    assert f"damaged schema: civil-day extractor {_EXTRACTOR}(jsonb) changed: body" in damaged
    await _restore_extractor(pg_sessions)
    assert await _guard_errors(pg_sessions) == []
    assert membership_error(1, 0) in await archive_errors(pg_sessions)


@pytest.mark.parametrize(
    ("damage", "expected"),
    [
        (
            [
                f"CREATE OR REPLACE FUNCTION {_EXTRACTOR}(payload jsonb) RETURNS text "
                "LANGUAGE sql STABLE PARALLEL SAFE AS $x$SELECT payload ->> 'date'$x$"
            ],
            "changed: body",
        ),
        ([f"ALTER FUNCTION {_EXTRACTOR}(jsonb) VOLATILE"], "changed: volatility"),
        ([f"ALTER FUNCTION {_EXTRACTOR}(jsonb) PARALLEL UNSAFE"], "changed: parallel"),
        ([f"ALTER FUNCTION {_EXTRACTOR}(jsonb) SECURITY DEFINER"], "changed: security"),
        ([f"ALTER FUNCTION {_EXTRACTOR}(jsonb) SET search_path = public"], "changed: settings"),
        (
            [
                f"CREATE FUNCTION {_EXTRACTOR}(payload text) RETURNS text "
                "LANGUAGE sql STABLE AS $x$SELECT payload$x$"
            ],
            "not unique",
        ),
        (
            [
                "CREATE SCHEMA healthos_shadow",
                "CREATE FUNCTION healthos_shadow.healthos_google_summary_day(payload jsonb) "
                "RETURNS text LANGUAGE sql STABLE AS $x$SELECT NULL::text$x$",
            ],
            "not unique",
        ),
        ([f"DROP FUNCTION {_EXTRACTOR}(jsonb)"], "missing"),
        ([f"ALTER FUNCTION {_EXTRACTOR}(jsonb) STRICT"], "changed: strict"),
    ],
    ids=[
        "body",
        "volatility",
        "parallel",
        "security",
        "settings",
        "overload",
        "schema",
        "drop",
        "strict",
    ],
)
async def test_pg_guard_verification_requires_the_exact_extractor(pg_sessions, damage, expected):
    assert await _guard_errors(pg_sessions) == []
    await _execute(pg_sessions, *damage)
    errors = await _guard_errors(pg_sessions)
    reported = [error for error in errors if "civil-day extractor" in error]
    assert len(reported) == 1, errors
    assert reported[0].startswith(f"damaged schema: civil-day extractor {_EXTRACTOR}(jsonb) ")
    assert (
        reported[0]
        .removeprefix(f"damaged schema: civil-day extractor {_EXTRACTOR}(jsonb) ")
        .startswith(expected)
    ), reported


async def test_pg_obsolete_and_extra_keys_are_reported(pg_sessions):
    from support.google_civil_days import check_obsolete_and_extra_keys

    await check_obsolete_and_extra_keys(pg_sessions)


async def test_pg_full_verification_at_0062_keeps_the_upgrade_diagnostics(
    database_url, alembic_config
):
    """At 0062 the index table does not exist yet: the integrity verification reports the
    missing sync triggers and the missing table instead of failing on the table."""
    from app.services.archive.archive_verification import verify_archive

    command.upgrade(alembic_config, PLUGIN_NO_REPLACE)
    engine = create_async_engine(database_url)
    try:
        async with async_sessionmaker(engine)() as session:
            *_, errors, _notes, _failed = await verify_archive(session)
    finally:
        await engine.dispose()
    for trigger in google_civil_days.SYNC_TRIGGERS:
        assert f"protective trigger missing: raw_health_data.{trigger}" in errors
    assert (
        "civil-day index google_summary_discordant_days missing: "
        "run `alembic upgrade head` before verifying"
    ) in errors
