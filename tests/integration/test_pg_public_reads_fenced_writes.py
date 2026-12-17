"""The public daily reads write no fenced daily input under their snapshot (E1 meets F).

Unit F refuses, with SQLSTATE 25000, every write that fires the shared build fence in a
transaction that is not READ COMMITTED (``derived_invalidation.FRESH_SNAPSHOT_FENCE``):
such a writer could miss a key a builder registered after its snapshot. Unit E1's public
reads own a REPEATABLE READ snapshot. This file runs those reads over seeded archives,
cold and then warm, and records on the engine itself every statement that writes a table
carrying a fenced trigger, with its transaction's isolation, and every refusal the
server raised on the way (whether or not the reader handled it). Umay's daily forms read a
fresh archive on an engine of their own: each is recorded there, after its seeding. Writes
planted inside a read's snapshot, on the shared engine and on a daily form's own, show the
recorder sees one. All values are invented.
"""

import re
from contextlib import contextmanager

import pytest
import time_machine
from sqlalchemy import event, text
from support import daily_neutrality as neutrality
from support import daily_publication
from support.daily_admission import _displayed_claim, _mvcc_write
from support.daily_publication import (
    _isolated_answer,
    _route_answer,
    daily_forms,
    deployed_routes,
)

from app.core.sqlstate import sqlstate
from app.db.postgres import BUILD_LOCK
from app.models import derived_invalidation

pytestmark = pytest.mark.integration

REFUSAL = "derived day inputs are written under read committed only"
# A statement's written tables: INSERT, UPDATE, DELETE, MERGE, COPY and TRUNCATE targets,
# schema-qualified or not ("FOR UPDATE" / "DO UPDATE SET" yield no table of the set).
WRITE = re.compile(
    r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO|COPY|TRUNCATE(?:\s+TABLE)?)\s+"
    r"(?:ONLY\s+)?(?:\"?public\"?\.)?\"?(\w+)\"?",
    re.IGNORECASE,
)
FRESH = ("read committed", "read uncommitted")
SNAPSHOT = re.compile(r"ISOLATION\s+LEVEL\s+(REPEATABLE\s+READ|SERIALIZABLE)", re.IGNORECASE)


def inventory_tables() -> set[str]:
    """The tables of F's fenced triggers, from the live definitions."""
    fence = f"pg_advisory_xact_lock_shared({BUILD_LOCK})"
    return {
        table
        for name, (table, _) in derived_invalidation.GUARDS.pg.items()
        if fence in derived_invalidation.GUARDS.functions.get(f"healthos_{name}", "")
    }


async def fenced_tables(sessions) -> set[str]:
    """The tables whose installed triggers refuse a fixed snapshot (the server's catalog)."""
    async with sessions() as session:
        rows = await session.scalars(
            text(
                "SELECT DISTINCT c.relname FROM pg_catalog.pg_trigger t"
                " JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid"
                " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
                " JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid"
                " WHERE n.nspname = 'public' AND NOT t.tgisinternal"
                " AND position(:refusal IN p.prosrc) > 0"
            ),
            {"refusal": REFUSAL},
        )
        return set(rows)


@contextmanager
def recorded(sessions, fenced: set[str]):
    """Every fenced write with its transaction's isolation, every snapshot a statement
    opened, and every 25000/25006 refusal the server raised, on this engine."""
    engine = sessions.kw["bind"].sync_engine
    found: dict[str, list] = {"writes": [], "snapshots": [], "refusals": []}

    def before(_conn, cursor, statement, _parameters, _context, _executemany):
        if SNAPSHOT.search(statement):
            found["snapshots"].append(statement[:80])
        tables = {match.group(1).lower() for match in WRITE.finditer(statement)} & fenced
        if tables:
            cursor.execute("SHOW transaction_isolation")
            [level] = cursor.fetchone()
            found["writes"].append((level, sorted(tables), " ".join(statement.split())[:160]))

    def failed(context):
        for error in (context.sqlalchemy_exception, context.original_exception):
            code = sqlstate(error)
            if code in ("25000", "25006"):
                found["refusals"].append((code, str(context.original_exception)[:200]))
                return

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "handle_error", failed)
    try:
        yield found
    finally:
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "handle_error", failed)


def under_snapshot(found) -> list:
    return [write for write in found["writes"] if write[0] not in FRESH]


async def _neutrality_reads(sessions, name: str) -> None:
    """The neutrality matrix's public reads of one fixed archive, cold then warm: every
    daily-derived action on each basis, the compact daily read, a paged read, the
    dashboard view and its baseline plain and with displayed sources."""
    seed, first, last, sources = neutrality.CASES[name]
    settings = neutrality.google_settings(sources)
    with time_machine.travel(neutrality.FROZEN, tick=False):
        async for _version in seed(sessions):
            for _ in ("cold", "warm"):
                await neutrality.reads(sessions, settings, first, last)


def daily_recorder(fenced: set[str], daily: dict):
    """``around`` for a daily form's own archive: its recording lands in ``daily[form]``."""

    def around(form):
        @contextmanager
        def recording(fresh):
            with recorded(fresh, fenced) as found:
                daily[form] = found
                yield

        return recording

    return around


async def _route_reads(sessions, fenced: set[str]) -> dict:
    """Every deployed daily-derived route (E1's matrix) and Umay's compact daily read; the
    daily forms' own recordings, by form."""
    assert await _mvcc_write(sessions, "same-size", 61)
    claim = await _displayed_claim(sessions, "resting_bpm")
    daily: dict = {}
    around = daily_recorder(fenced, daily)
    for route in sorted(deployed_routes(), key=repr):
        surface, form, _ = route
        await _route_answer(sessions, route, claim, around(form) if surface == "daily" else None)
    await _isolated_answer(sessions, "daily", claim)
    return daily


def assert_clean(found) -> None:
    assert found["snapshots"], "no public read took a fixed snapshot"
    assert not under_snapshot(found) and not found["refusals"], (
        under_snapshot(found),
        found["refusals"],
    )


CASES = [*neutrality.CASES, "routes"]


@pytest.mark.parametrize("case", CASES)
async def test_pg_public_reads_write_no_fenced_input_under_their_snapshot(pg_sessions, case):
    fenced = await fenced_tables(pg_sessions)
    # The server's fenced tables are exactly F's trigger inventory: the recorder watches
    # every table a fixed-snapshot write would be refused on.
    assert fenced == inventory_tables() and "raw_health_data" in fenced, fenced
    daily: dict = {}
    with recorded(pg_sessions, fenced) as found:
        if case == "routes":
            daily = await _route_reads(pg_sessions, fenced)
        else:
            await _neutrality_reads(pg_sessions, case)
    assert_clean(found)
    if case == "routes":
        # Each daily form, recorded on its own engine: a snapshot there, and nothing written.
        assert set(daily) == daily_forms(), sorted(daily)
        for form, own in sorted(daily.items()):
            assert own["snapshots"], f"daily {form}: no fixed snapshot on its own engine"
            assert_clean(own)


async def test_pg_fenced_write_inside_a_daily_form_is_recorded(pg_sessions, monkeypatch):
    """Control (the closing review's probe): a daily form whose read writes a fenced input
    under a fixed snapshot on its own engine. The shared engine's recorder sees nothing;
    the recorder on the form's own engine sees the write, so the check above fails."""
    fenced = await fenced_tables(pg_sessions)
    original = daily_publication.read

    async def probe(sessions, settings=None, **query):
        async with sessions() as session, session.begin():
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            await session.execute(
                text("UPDATE raw_health_data SET last_seen_at = last_seen_at WHERE 1 = 0")
            )
        return await original(sessions, settings, **query)

    monkeypatch.setattr(daily_publication, "read", probe)
    for form in sorted(daily_forms()):
        daily: dict = {}
        with recorded(pg_sessions, fenced) as shared:
            await _route_answer(
                pg_sessions, ("daily", form, None), None, daily_recorder(fenced, daily)(form)
            )
        assert shared == {"writes": [], "snapshots": [], "refusals": []}, (form, shared)
        assert [write[:2] for write in under_snapshot(daily[form])] == [
            ("repeatable read", ["raw_health_data"])
        ], (form, daily[form]["writes"])
        with pytest.raises(AssertionError):
            assert_clean(daily[form])


async def test_pg_fenced_write_inside_a_read_snapshot_is_recorded(pg_sessions, monkeypatch):
    """Control: a read whose snapshot writes one fenced input (a raw row's sighting moved
    inside Umay's REPEATABLE READ interpretation) is seen by the recorder, both as a
    fixed-snapshot write and as the server's 25000 refusal."""
    from app.services.umay import codex_health

    fenced = await fenced_tables(pg_sessions)
    assert await _mvcc_write(pg_sessions, "same-size", 61)
    interpret = codex_health.interpret

    async def writing(session, *args, **kwargs):
        await session.execute(
            text(
                "UPDATE raw_health_data SET last_seen_at = last_seen_at + interval '1 second'"
                " WHERE id = (SELECT id FROM raw_health_data ORDER BY id LIMIT 1)"
            )
        )
        return await interpret(session, *args, **kwargs)

    monkeypatch.setattr(codex_health, "interpret", writing)
    with recorded(pg_sessions, fenced) as found:
        try:
            await _isolated_answer(pg_sessions, "interpret", None)
        except Exception as error:  # the refusal may surface or be handled
            assert sqlstate(error) == "25000", error
    assert [write[:2] for write in under_snapshot(found)] == [
        ("repeatable read", ["raw_health_data"])
    ], found["writes"]
    assert [code for code, _ in found["refusals"]] == ["25000"], found["refusals"]
