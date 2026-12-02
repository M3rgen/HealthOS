"""Restore spellings: bind-safe literals and the bounded deparse/parse chain.

The deparsers themselves (pg_get_triggerdef, pg_get_viewdef, pg_get_constraintdef) are
PostgreSQL's and covered in tests/integration; here the chain runs on SQLite savepoints with
scripted re-spellings, so its stopping rules are observable.
"""

import pytest
from sqlalchemy import text

from app.services.shared import pg_round_trip


def test_literal_sql_escapes_colons_but_keeps_casts():
    assert pg_round_trip.literal_sql("x = 'a:b'::text") == "x = 'a\\:b'::text"
    statement = text(pg_round_trip.literal_sql("SELECT 'at:12' AS v"))
    assert statement.compile().params == {}


async def test_the_chain_stops_at_a_fixed_point(sessions):
    spellings = {"a": "b", "b": "c", "c": "b"}
    seen = []

    async def reparse(form):
        seen.append(form)
        return spellings[form]

    async with sessions() as session, session.begin():
        assert await pg_round_trip.round_trip_forms(session, "a", reparse) == {"a", "b", "c"}
    assert seen == ["a", "b", "c"]


async def test_the_chain_is_bounded(sessions):
    async def reparse(form):
        return form + "+"

    async with sessions() as session, session.begin():
        forms = await pg_round_trip.round_trip_forms(session, "x", reparse)
    assert forms == {"x", "x+", "x++", "x+++", "x++++"}


async def test_a_spelling_the_server_refuses_ends_the_chain_and_rolls_back(sessions):
    async def reparse(form):
        await session.execute(text("CREATE TEMP TABLE spelled (value INTEGER)"))
        await session.execute(text(f"INSERT INTO spelled VALUES ({form})"))
        return "not a number"

    async with sessions() as session, session.begin():
        assert await pg_round_trip.round_trip_forms(session, "1", reparse) == {
            "1",
            "not a number",
        }
        # The refused spelling's savepoint was rolled back; the earlier one stays.
        assert (await session.execute(text("SELECT value FROM spelled"))).all() == [(1,)]


@pytest.mark.parametrize("expected", ["PRIMARY KEY (id)", "UNIQUE (a, b)"])
async def test_only_check_constraints_have_restore_spellings(expected):
    # No server round trip at all: keys have one spelling.
    assert not await pg_round_trip.restored_check_matches(None, "t", "k", expected, expected)
