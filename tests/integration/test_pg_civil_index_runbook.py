"""The runbook's civil-day index repair, run as written, on a damaged synthetic archive.

The extractor command and the SQL block are read from docs/RUNBOOK.md itself, never restated
here: a change to the published text is what this file runs. The archive is damaged the way the
closing review of unit F did (the extractor returns NULL while summaries are written), plus one
obsolete key (moved to another date) and one extra key (on a concordant summary). The 0063
upgrade note's NOWAIT sentences are checked against the migration on the same server.
"""

import asyncio
import os
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import psycopg
import pytest
import sqlalchemy as sa
from alembic import command
from derived_records import DAY, store, summary
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.exc import DBAPIError
from support.civil_day_invalidation import _build
from support.daily_validity_google import REST, _raw, discordant_rest
from support.google_civil_days import archive_errors, membership_error
from support.migration_chain import DAILY_VALIDITY, PLUGIN_NO_REPLACE
from support.pg_client import DOCKER
from support.pg_client import client_tools as client_tools

from app.models.google_civil_days import GoogleSummaryDiscordantDay
from app.services.dashboard_views import selected_build_context
from app.services.identities import Policy
from app.services.interpretation.derived import build_day

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
EXTRACTOR = "public.healthos_google_summary_day"


def runbook_section() -> str:
    text_ = (ROOT / "docs/RUNBOOK.md").read_text(encoding="utf-8")
    heading = "## Civil-day index of Google daily summaries\n"
    assert text_.count(heading) == 1
    return text_.split(heading, 1)[1].split("\n## ", 1)[0]


def documented_block() -> str:
    (block,) = re.findall(r"```sql\n(BEGIN;\n.+?)\n```", runbook_section(), re.S)
    return block


def documented_extractor_code() -> str:
    (code,) = re.findall(r"python -c '(.+?)' > civil-extractor\.sql", runbook_section())
    return code


def documented_psql(script: str) -> list[str]:
    """The documented psql invocation for a saved script: its environment and options."""
    (line,) = re.findall(
        rf"docker compose exec (.+?) postgres psql (.+?) < {script}", runbook_section()
    )
    assert line[0] == "-T -e PGCLIENTENCODING=UTF8", line
    options = line[1].split()
    assert options[:4] == ["-U", "health", "-d", "health"], options
    return options[4:]


def _plain(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


def _run(url: str, sql: str) -> None:
    with psycopg.connect(_plain(url), autocommit=True) as connection:
        connection.execute(sql)


def _psql(client, path: Path) -> None:
    """``psql … < path`` with the documented options and client encoding, run by the server's
    own client tools (the PostgreSQL container under test, as in Compose)."""
    env = {**client.env, "PGCLIENTENCODING": "UTF8"}
    if client.container:
        argv = [DOCKER, "exec", "-i", "-e", "PGUSER", "-e", "PGPASSWORD"]
        argv += ["-e", "PGCLIENTENCODING", client.container, "psql"]
    else:
        argv = [str(Path(client.bin_dir) / "psql")]
    options = documented_psql(path.name)
    with path.open("rb") as script:
        done = subprocess.run(
            [*argv, *client.address, "-d", client.database, *options],
            stdin=script,
            capture_output=True,
            env=env,
            check=False,
        )
    assert done.returncode == 0, done.stderr.decode(errors="replace")


def _reinstall_extractor(client, folder: Path) -> None:
    """Step 1 as written: the documented Python prints 0063's own definition into
    civil-extractor.sql (bytes, as a shell redirection writes them); psql runs that file."""
    target = folder / "civil-extractor.sql"
    with target.open("wb") as out:
        subprocess.run(
            [sys.executable, "-c", documented_extractor_code()],
            cwd=ROOT,
            stdout=out,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "LC_ALL": "C"},
            check=True,
        )
    _psql(client, target)


def _repair_block(client, folder: Path) -> None:
    """Step 2 as written: the SQL block saved as civil-index.sql, run by psql."""
    target = folder / "civil-index.sql"
    target.write_bytes(documented_block().encode())
    _psql(client, target)


async def _side(sessions):
    async with sessions() as session:
        rows = await session.execute(
            select(
                GoogleSummaryDiscordantDay.raw_id,
                GoogleSummaryDiscordantDay.data_type,
                GoogleSummaryDiscordantDay.civil_day,
            ).order_by(GoogleSummaryDiscordantDay.raw_id)
        )
        return [tuple(row) for row in rows]


async def _verification(sessions):
    """The civil-day lines of the owner's integrity verification (``healthos verify``)."""
    return [line for line in await archive_errors(sessions) if "civil-day" in line]


def _value(item):
    cell = item.cell
    return None if cell is None else cell["value"]


DAYS = {
    "review": DAY,  # extractor NULL while an aligned 59 and a newer remote 61 are written
    "control": DAY + timedelta(days=3),  # right all along, with an extra (right-typed) key
    "moved": DAY + timedelta(days=6),  # a remote 57 whose key was moved to another date
    "mistyped": DAY + timedelta(days=9),  # a remote 61 whose side row says ``steps``
    "latent": DAY + timedelta(days=12),  # an aligned 60 with a ``steps`` extra key
}


async def _days(sessions, context):
    return {name: await _build(sessions, context, day) for name, day in DAYS.items()}


async def _current_revisions(sessions):
    from sqlalchemy import or_

    from app.models.derived import DerivedDay

    async with sessions() as session:
        rows = await session.execute(
            select(
                DerivedDay.day, DerivedDay.timezone, DerivedDay.method, DerivedDay.revision
            ).where(
                or_(
                    DerivedDay.method == "source-daily/14",
                    DerivedDay.method.like("source-daily/15:%"),
                )
            )
        )
        return {tuple(row[:3]): row[3] for row in rows}


async def _side_row(sessions, record):
    async with sessions.begin() as session:
        return (await _raw(session, record)).id


async def _retype(sessions, raw_id, data_type, civil_day=None):
    async with sessions.begin() as session:
        row = await session.get(GoogleSummaryDiscordantDay, raw_id)
        if row is None:
            session.add(
                GoogleSummaryDiscordantDay(raw_id=raw_id, data_type=data_type, civil_day=civil_day)
            )
        else:
            row.data_type = data_type


def _break_extractor(url):
    _run(
        url,
        f"CREATE OR REPLACE FUNCTION {EXTRACTOR}(payload jsonb) RETURNS text "
        "LANGUAGE sql STABLE PARALLEL SAFE AS $civil$SELECT NULL::text$civil$",
    )


async def test_pg_runbook_civil_index_repair_as_written(
    pg_sessions, database_url, client_tools, tmp_path
):
    context = selected_build_context(policy=Policy())
    day = DAYS
    # Healthy extractor.
    control = summary(REST, "control", day["control"], beatsPerMinute=58)
    moved = discordant_rest("moved", hours=24 * 7, value=57, day=day["moved"])
    mistyped = discordant_rest("mistyped", hours=24 * 10, value=61, day=day["mistyped"])
    latent = summary(REST, "latent", day["latent"], beatsPerMinute=60)
    await store(pg_sessions, REST, control, moved, latent)
    await store(
        pg_sessions, REST, summary(REST, "mistyped-aligned", day["mistyped"], beatsPerMinute=59)
    )
    await store(pg_sessions, REST, mistyped)
    async with pg_sessions.begin() as session:
        moved_id = (await _raw(session, moved)).id
        await session.execute(
            update(GoogleSummaryDiscordantDay)
            .where(GoogleSummaryDiscordantDay.raw_id == moved_id)
            .values(civil_day="2026-01-01")
        )
    control_id = await _side_row(pg_sessions, control)
    await _retype(pg_sessions, control_id, REST, day["control"].isoformat())
    # The second review's cases: a remote resting row indexed as ``steps``, and a ``steps``
    # extra key on an aligned resting row.
    await _retype(pg_sessions, await _side_row(pg_sessions, mistyped), "steps")
    latent_id = await _side_row(pg_sessions, latent)
    await _retype(pg_sessions, latent_id, "steps", day["latent"].isoformat())
    # The first review's damage: the extractor returns NULL while summaries are written.
    _break_extractor(database_url)
    await store(pg_sessions, REST, summary(REST, "aligned", beatsPerMinute=59))
    await store(pg_sessions, REST, discordant_rest("remote", hours=24, value=61))
    # A day cached in another zone too: every zone's current days are expired by the block.
    for selected in (None, context):
        built = await build_day(pg_sessions, day["control"], "Europe/Brussels", context=selected)
        assert built["state"] == "current"

    warm = await _days(pg_sessions, context)
    assert {name: _value(item) for name, item in warm.items()} == {
        "review": 59,  # wrong: the newer remote 61 has no key
        "control": 58,
        "moved": None,  # wrong: its key was moved away
        "mistyped": 59,  # wrong: its key has the wrong type
        "latent": 60,
    }
    assert await _verification(pg_sessions) == [
        f"damaged schema: civil-day extractor {EXTRACTOR}(jsonb) changed: body",
        membership_error(3, 4),
    ]

    # The documented steps, as written: extractor first (its line was shown), then the block.
    await asyncio.to_thread(_reinstall_extractor, client_tools, tmp_path)
    before = await _current_revisions(pg_sessions)
    await asyncio.to_thread(_repair_block, client_tools, tmp_path)
    expired = await _current_revisions(pg_sessions)
    assert expired == {key: revision + 1 for key, revision in before.items()}
    assert {method[:15] for _, zone, method in expired if zone == "Europe/Brussels"} == {
        "source-daily/14",
        "source-daily/15",
    }
    assert await _verification(pg_sessions) == []
    repaired = await _days(pg_sessions, context)
    assert {name: _value(item) for name, item in repaired.items()} == {
        "review": 61,
        "control": 58,
        "moved": 57,
        "mistyped": 61,
        "latent": 60,
    }
    assert repaired["control"].result == warm["control"].result
    keys = await _side(pg_sessions)
    # Tombstones keep their rows, with the raw record's own type.
    assert (control_id, REST, None) in keys and (latent_id, REST, None) in keys

    # The latent case: a normal correction moves the aligned summary's start by 24 hours. With
    # the old clearing (type left as ``steps``) the day lost its value here.
    corrected = discordant_rest("latent", hours=24 * 13, value=60, day=day["latent"])
    await store(pg_sessions, REST, corrected)
    assert _value(await _build(pg_sessions, context, day["latent"])) == 60
    assert await _verification(pg_sessions) == []

    # A second run: the keys converge and stay; every current day in every zone is expired
    # again, the right ones included, and rebuilt with the same results on its next read.
    keys = await _side(pg_sessions)
    before = await _current_revisions(pg_sessions)
    settled = await _days(pg_sessions, context)
    await asyncio.to_thread(_repair_block, client_tools, tmp_path)
    assert await _side(pg_sessions) == keys
    assert await _current_revisions(pg_sessions) == {
        key: revision + 1 for key, revision in before.items()
    }
    assert await _verification(pg_sessions) == []
    again = await _days(pg_sessions, context)
    assert {name: item.result for name, item in again.items()} == {
        name: item.result for name, item in settled.items()
    }


async def test_pg_runbook_expiry_after_a_resighting_during_damage(
    pg_sessions, database_url, client_tools, tmp_path
):
    """The second review's 61/59 case: a summary seen again while the extractor was damaged
    leaves no trace in the keys, so verification is clean and the cached day stays wrong until
    the block's expiry (the runbook says to run the repair after any known damage)."""
    context = selected_build_context(policy=Policy())
    remote = discordant_rest("remote", hours=24, value=61)
    await store(pg_sessions, REST, remote)
    await store(pg_sessions, REST, summary(REST, "aligned", beatsPerMinute=59))
    assert _value(await _build(pg_sessions, context, DAY)) == 59
    _break_extractor(database_url)
    await store(pg_sessions, REST, remote)  # seen again, unchanged, by the normal writer
    await asyncio.to_thread(_reinstall_extractor, client_tools, tmp_path)
    assert await _verification(pg_sessions) == []
    assert _value(await _build(pg_sessions, context, DAY)) == 59  # still the wrong cached day
    await asyncio.to_thread(_repair_block, client_tools, tmp_path)
    assert await _verification(pg_sessions) == []
    assert _value(await _build(pg_sessions, context, DAY)) == 61


@pytest.mark.parametrize("gap", [1, 2])
async def test_pg_runbook_expiry_survives_impossible_counters(
    pg_sessions, client_tools, tmp_path, gap
):
    """A cached day whose stored built_revision was pushed ``gap`` ahead of its revision stays
    expired after ``gap`` runs of the block: the stale 61 is never served as current."""
    from app.models.derived import DerivedDay

    context = selected_build_context(policy=Policy())
    await store(pg_sessions, REST, discordant_rest("r", hours=24, value=61))
    for selected in (None, context):
        built = await build_day(pg_sessions, DAY, "UTC", context=selected)
        assert built["state"] == "current"
    assert _value(await _build(pg_sessions, context, DAY)) == 61
    await store(pg_sessions, REST, discordant_rest("r", hours=24, value=62))
    async with pg_sessions.begin() as session:
        await session.execute(update(DerivedDay).values(built_revision=DerivedDay.revision + gap))
        damaged = {
            tuple(row[:2]): row[2]
            for row in await session.execute(
                select(DerivedDay.method, DerivedDay.timezone, DerivedDay.built_revision)
            )
        }
    for _ in range(gap):
        await asyncio.to_thread(_repair_block, client_tools, tmp_path)
        async with pg_sessions() as session:
            rows = (
                await session.execute(
                    select(
                        DerivedDay.method,
                        DerivedDay.timezone,
                        DerivedDay.revision,
                        DerivedDay.built_revision,
                    )
                )
            ).all()
        assert {method[:15] for method, *_ in rows} == {"source-daily/14", "source-daily/15"}
        for method, zone, revision, built_revision in rows:
            assert built_revision == damaged[(method, zone)]
            assert revision > built_revision, (method, revision, built_revision)
    assert _value(await _build(pg_sessions, context, DAY)) == 62


@pytest.mark.parametrize(
    "damage",
    [
        "VOLATILE",
        "PARALLEL UNSAFE",
        "SECURITY DEFINER",
        "STRICT",
        "SET search_path = public",
        "DROP",
    ],
)
async def test_pg_documented_extractor_reinstall_clears_each_changed_line(
    pg_sessions, database_url, client_tools, tmp_path, damage
):
    statement = (
        f"DROP FUNCTION {EXTRACTOR}(jsonb)"
        if damage == "DROP"
        else f"ALTER FUNCTION {EXTRACTOR}(jsonb) {damage}"
    )
    _run(database_url, statement)
    (line,) = await _verification(pg_sessions)
    assert line.startswith(f"damaged schema: civil-day extractor {EXTRACTOR}(jsonb) ")
    await asyncio.to_thread(_reinstall_extractor, client_tools, tmp_path)
    assert await _verification(pg_sessions) == []


def documented_drop() -> str:
    (statement,) = re.findall(r"```sql\n\s*(DROP FUNCTION [^\n]+)\n\s*```", runbook_section())
    return statement


async def test_pg_changed_result_needs_the_documented_drop_first(
    pg_sessions, database_url, client_tools, tmp_path
):
    _run(
        database_url,
        f"DROP FUNCTION {EXTRACTOR}(jsonb); CREATE FUNCTION {EXTRACTOR}(payload jsonb) "
        "RETURNS varchar LANGUAGE sql STABLE PARALLEL SAFE AS $x$SELECT NULL::varchar$x$",
    )
    (line,) = await _verification(pg_sessions)
    assert "changed: result" in line
    # CREATE OR REPLACE alone cannot change the result type: the documented step fails.
    with pytest.raises(AssertionError, match="cannot change return type"):
        await asyncio.to_thread(_reinstall_extractor, client_tools, tmp_path)
    target = tmp_path / "drop.sql"
    target.write_text(documented_drop() + "\n")
    _run(database_url, target.read_text())
    await asyncio.to_thread(_reinstall_extractor, client_tools, tmp_path)
    assert await _verification(pg_sessions) == []


def documented_owners() -> str:
    (query,) = re.findall(
        r'psql -U health -d health -c "(SELECT p\.oid::regprocedure[^"]+)"', runbook_section()
    )
    return query


async def test_pg_renamed_argument_needs_the_documented_drop_first(
    pg_sessions, database_url, client_tools, tmp_path
):
    """The extractor reinstalled under another argument name: verification names
    ``arguments``; CREATE OR REPLACE refuses to rename it; the documented owner list shows the
    one function and its owner; the documented drop, then the reinstall, clear the line."""
    _run(
        database_url,
        f"DROP FUNCTION {EXTRACTOR}(jsonb); CREATE FUNCTION {EXTRACTOR}(other_name jsonb) "
        "RETURNS text LANGUAGE sql STABLE PARALLEL SAFE AS $x$SELECT NULL::text$x$",
    )
    (line,) = await _verification(pg_sessions)
    assert line.startswith(f"damaged schema: civil-day extractor {EXTRACTOR}(jsonb) changed: ")
    assert "arguments" in line.rsplit("changed: ", 1)[1].split(", ")
    with pytest.raises(AssertionError, match="cannot change name of input parameter"):
        await asyncio.to_thread(_reinstall_extractor, client_tools, tmp_path)
    with psycopg.connect(database_url.replace("+asyncpg", ""), autocommit=True) as owner:
        (me,) = owner.execute("SELECT current_user").fetchone()
        listed = [tuple(map(str, row)) for row in owner.execute(documented_owners()).fetchall()]
    assert listed == [("healthos_google_summary_day(jsonb)", me)]
    _run(database_url, documented_drop())
    await asyncio.to_thread(_reinstall_extractor, client_tools, tmp_path)
    assert await _verification(pg_sessions) == []


async def test_pg_runbook_limits_an_edited_counter_and_a_moved_key(
    pg_sessions, client_tools, tmp_path
):
    """The runbook's limits, each on an invented archive, and the block curing both: a
    revision counter edited by hand keeps an old result current and verification says
    nothing; a key moved to another date makes the day show another record's value and
    verification reports it."""
    from app.models.derived import DerivedDay

    context = selected_build_context(policy=Policy())
    # An edited counter: 61 corrected to 62, then revision set back to built_revision.
    other = DAY + timedelta(days=3)
    await store(pg_sessions, REST, discordant_rest("c", hours=24 * 4, value=61, day=other))
    assert _value(await _build(pg_sessions, context, other)) == 61
    await store(pg_sessions, REST, discordant_rest("c", hours=24 * 4, value=62, day=other))
    async with pg_sessions.begin() as session:
        edited = await session.execute(
            update(DerivedDay)
            .where(DerivedDay.day == other, DerivedDay.revision != DerivedDay.built_revision)
            .values(revision=DerivedDay.built_revision)
        )
        assert edited.rowcount >= 1
    assert _value(await _build(pg_sessions, context, other)) == 61  # the old result, current
    assert await _verification(pg_sessions) == []  # not reported
    # A moved key: an aligned 59 and a remote 61 for DAY; the remote key moved a week back.
    await store(pg_sessions, REST, summary(REST, "a", beatsPerMinute=59), discordant_rest("z"))
    async with pg_sessions.begin() as session:
        remote = (await _raw(session, discordant_rest("z"))).id
        await session.execute(
            update(GoogleSummaryDiscordantDay)
            .where(GoogleSummaryDiscordantDay.raw_id == remote)
            .values(civil_day=(DAY - timedelta(days=7)).isoformat())
        )
    assert _value(await _build(pg_sessions, context, DAY)) == 59  # the other record's value
    assert await _verification(pg_sessions) == [membership_error(1, 1)]
    # The block cures both.
    await asyncio.to_thread(_repair_block, client_tools, tmp_path)
    assert await _verification(pg_sessions) == []
    assert _value(await _build(pg_sessions, context, other)) == 62
    assert _value(await _build(pg_sessions, context, DAY)) == 61


async def test_pg_an_overload_survives_a_reinstall(
    pg_sessions, database_url, client_tools, tmp_path
):
    _run(
        database_url,
        f"CREATE FUNCTION {EXTRACTOR}(payload text) RETURNS text LANGUAGE sql STABLE "
        "AS $x$SELECT payload$x$",
    )
    await asyncio.to_thread(_reinstall_extractor, client_tools, tmp_path)
    (line,) = await _verification(pg_sessions)
    assert "not unique: 2 functions named healthos_google_summary_day" in line
    _run(database_url, f"DROP FUNCTION {EXTRACTOR}(text)")  # the operator's explicit removal
    assert await _verification(pg_sessions) == []


def _no_background_maintenance(engine):
    """The chain updates alembic_version once per revision, enough for the server's own
    autovacuum, whose lock is the one these tests take on purpose: only theirs may refuse."""
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE public.alembic_version SET (autovacuum_enabled = false)")
        )


def _bounded(monkeypatch):
    engine_from_config = sa.engine_from_config

    def bounded_engine(*args, connect_args, **kwargs):
        connect_args["options"] += " -cstatement_timeout=2000"
        return engine_from_config(*args, connect_args=connect_args, **kwargs)

    monkeypatch.setattr(sa, "engine_from_config", bounded_engine)


@pytest.mark.parametrize("table", ["raw_health_data", "steps", "alembic_version"])
def test_pg_0063_refuses_a_maintenance_lock_and_runs_again(
    database_url, alembic_config, monkeypatch, table
):
    """The upgrade note: a session holding a maintenance lock (SHARE UPDATE EXCLUSIVE, as
    VACUUM and ANALYZE take) refuses the NOWAIT upgrade with 55P03, nothing changes, and the
    same upgrade runs once the lock is gone."""
    command.upgrade(alembic_config, PLUGIN_NO_REPLACE)
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    _no_background_maintenance(engine)
    _bounded(monkeypatch)
    try:
        with engine.begin() as holder:
            holder.execute(text(f"LOCK TABLE public.{table} IN SHARE UPDATE EXCLUSIVE MODE"))
            with pytest.raises(DBAPIError) as refused:
                command.upgrade(alembic_config, DAILY_VALIDITY)
            assert refused.value.orig.sqlstate == "55P03"
        with engine.connect() as reader:
            assert reader.scalar(text("SELECT version_num FROM alembic_version")) == (
                PLUGIN_NO_REPLACE
            )
            assert (
                reader.scalar(text("SELECT to_regclass('public.google_summary_discordant_days')"))
                is None
            )
        command.upgrade(alembic_config, DAILY_VALIDITY)
        with engine.connect() as reader:
            assert reader.scalar(text("SELECT version_num FROM alembic_version")) == DAILY_VALIDITY
    finally:
        engine.dispose()


def test_pg_0063_upgrade_admits_plain_readers(database_url, alembic_config, monkeypatch):
    """Plain reads (ACCESS SHARE) do not conflict with the upgrade's locks."""
    command.upgrade(alembic_config, PLUGIN_NO_REPLACE)
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    _no_background_maintenance(engine)
    _bounded(monkeypatch)
    try:
        with engine.begin() as reader:
            reader.execute(text("SELECT count(*) FROM public.raw_health_data"))
            reader.execute(text("SELECT count(*) FROM public.derived_days"))
            command.upgrade(alembic_config, DAILY_VALIDITY)
        with engine.connect() as check:
            assert check.scalar(text("SELECT version_num FROM alembic_version")) == DAILY_VALIDITY
    finally:
        engine.dispose()
