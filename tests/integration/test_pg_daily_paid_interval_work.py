"""A paid replay's interval and summary reads do work in proportion to their paid rows,
whatever the statistics are.

Joined with the window's candidates, the read was planned, without statistics (before
autoanalyze, after a restore or a large import), as if one row were paid: the candidates'
de-duplicated union sat inside a nested loop and every paid row was compared with every
candidate. On a dense window (57 days of minute steps) that was one statement of 157 s
and a 504 under the 25 s read limit. Nothing here is timed: the executed plan's own count
(rows times loops, summed over its nodes) is bounded by a constant per paid row. Tables
keep autovacuum off, so the statistics are none, or those of a nearly empty table. Every
row is generated. The summary reads had the same shape (paid rows joined with the window's
civil candidates; 171 paid summaries rescanned them 171 times each).
"""

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select, text
from support.paid_interval import joined_paid_interval_statement

from app.db.dialect import database
from app.models.eligibility import raw_counted
from app.models.health import SleepSession, Steps
from app.models.state import RawHealthData
from app.services.interpretation.canonical_daily import interval_statement
from app.services.interpretation.google_daily_readers import paid_summary_statement
from app.services.interpretation.google_summary_values import SUMMARY_FIELDS, paid_summary_day
from app.services.readers import DashboardSources

pytestmark = pytest.mark.integration
FIRST = datetime(2042, 9, 19, tzinfo=UTC)
TABLES = (
    "raw_health_data",
    "steps",
    "sleep_sessions",
    "raw_health_data_supersessions",
    "raw_source_devices",
)
# One raw row per minute and, for steps, its normalized row; payloads are not read.
ROWS = """
WITH generated AS (
    SELECT t, CAST(:kind AS text) || '/' || CAST(:prefix AS text) || n AS key
    FROM generate_series(1, CAST(:count AS integer)) n,
         LATERAL (SELECT CAST(:first AS timestamptz) + n * interval '1 minute' AS t) s
), raw AS (
    INSERT INTO raw_health_data (id, google_data_point_id, data_type, raw_json, payload_hash,
                                 first_seen_at, last_seen_at, source_start_time, source_end_time)
    SELECT gen_random_uuid(), key, CAST(:kind AS text), jsonb_build_object('name', key), 'x',
           t, t, t, t + interval '1 minute'
    FROM generated
)
INSERT INTO steps (id, google_data_point_id, start_time, end_time, count)
SELECT gen_random_uuid(), key, t, t + interval '1 minute', 10 FROM generated
WHERE CAST(:kind AS text) = 'steps'
"""
# Executed plan nodes may count at most this many rows per paid row: the joined form
# counted one candidate per paid row and candidate (thousands here).
PER_PAID_ROW = 12


def nodes(plan: dict):
    yield plan
    for child in plan.get("Plans", ()):
        yield from nodes(child)


async def work(session, statement) -> tuple[int, int]:
    """The rows the statement returns and the executed plan's rows times loops."""
    compiled = statement.compile(
        dialect=session.get_bind().dialect, compile_kwargs={"render_postcompile": True}
    )
    parameters = tuple(compiled.params[name] for name in compiled.positiontup)
    connection = await session.connection()
    found = (
        await connection.exec_driver_sql(
            f"EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) {compiled}", parameters
        )
    ).scalar_one()
    plan = (json.loads(found) if isinstance(found, str) else found)[0]["Plan"]
    counted = sum(node.get("Actual Rows", 0) * node.get("Actual Loops", 0) for node in nodes(plan))
    return round(plan["Actual Rows"]), round(counted)


async def add(sessions, kind: str, prefix: str, count: int) -> None:
    async with sessions.begin() as session:
        await session.execute(
            text(ROWS), {"kind": kind, "prefix": prefix, "count": count, "first": FIRST}
        )


async def statistics(sessions) -> dict:
    """Each table's planner statistics: the row count it was last analyzed at (-1: never;
    migration 0041 analyzes the empty raw table) and its number of column statistics."""
    async with sessions() as session:
        rows = await session.execute(
            text(
                "SELECT c.relname, c.reltuples, "
                "(SELECT count(*) FROM pg_stats s WHERE s.schemaname = current_schema() "
                "AND s.tablename = c.relname) "
                "FROM pg_class c WHERE c.relnamespace = CAST(current_schema() AS regnamespace) "
                "AND c.relname = ANY(:tables)"
            ),
            {"tables": list(TABLES)},
        )
        return {name: (tuples, columns) for name, tuples, columns in rows}


@pytest.mark.parametrize("kind", ["steps", "sleep"])
@pytest.mark.parametrize("state", ["none", "nearly_empty"])
async def test_paid_interval_work_is_linear_in_paid_rows(pg_sessions, kind, state):
    async with pg_sessions.begin() as session:
        for table in TABLES:
            await session.execute(
                text(
                    f"ALTER TABLE {table} SET "
                    "(autovacuum_enabled = false, toast.autovacuum_enabled = false)"
                )
            )
    if state == "nearly_empty":
        # Statistics as an installation gathers them on its first rows.
        await add(pg_sessions, kind, "seed", 5)
        async with pg_sessions.kw["bind"].connect() as connection:
            connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
            for table in TABLES:
                await connection.execute(text(f"ANALYZE {table}"))
    model = Steps if kind == "steps" else SleepSession
    found, total = {}, 0
    for count in (1500, 4500):
        await add(pg_sessions, kind, f"n{count}-", count - total)
        total = count
        stop = FIRST + timedelta(days=4)
        async with pg_sessions() as session:
            every = list(
                await session.scalars(
                    text("SELECT id FROM raw_health_data WHERE data_type = :kind ORDER BY id"),
                    {"kind": kind},
                )
            )
            # Two thirds of the window's rows are paid, as a replay pays most of its window.
            paid = tuple(identifier for n, identifier in enumerate(every) if n % 3)
            per_row = await work(
                session, interval_statement(session, model, kind, FIRST, stop, paid_ids=paid)
            )
            found[count] = len(paid), *per_row
    analyzed = await statistics(pg_sessions)
    print({"kind": kind, "state": state, "paid, returned, work": found, "analyzed": analyzed})
    # The state measured is the one named: no statistics at all, or a nearly empty table's.
    if state == "none":
        assert all(tuples <= 0 and not columns for tuples, columns in analyzed.values()), analyzed
    else:
        assert 0 < analyzed["raw_health_data"][0] <= 5 and analyzed["raw_health_data"][1]
    for paid, returned, counted in found.values():
        assert returned == paid
        assert counted <= PER_PAID_ROW * paid, found


async def test_the_measure_sees_the_joined_form(pg_sessions):
    """The control: on the same rows without statistics, the joined form's work is many
    times the paid rows, so the bound above is not met by any plan whatever."""
    async with pg_sessions.begin() as session:
        for table in TABLES:
            await session.execute(text(f"ALTER TABLE {table} SET (autovacuum_enabled = false)"))
    await add(pg_sessions, "steps", "n", 4500)
    stop = FIRST + timedelta(days=4)
    async with pg_sessions() as session:
        every = list(await session.scalars(text("SELECT id FROM raw_health_data ORDER BY id")))
        paid = tuple(identifier for n, identifier in enumerate(every) if n % 3)
        joined = await work(
            session, joined_paid_interval_statement(session, Steps, "steps", FIRST, stop, paid)
        )
        per_row = await work(
            session, interval_statement(session, Steps, "steps", FIRST, stop, paid_ids=paid)
        )
    print({"paid": len(paid), "joined": joined, "per_row": per_row})
    assert joined[0] == per_row[0] == len(paid)
    assert per_row[1] <= PER_PAID_ROW * len(paid)
    assert joined[1] > 100 * len(paid), joined


# One summary per kind and day, its payload's date the start's own UTC date.
SUMMARIES = """
INSERT INTO raw_health_data (id, google_data_point_id, data_type, raw_json, payload_hash,
                             first_seen_at, last_seen_at, source_start_time, source_end_time)
SELECT gen_random_uuid(), kind || '/' || CAST(:prefix AS text) || n, kind,
       jsonb_build_object(key, jsonb_build_object('date', jsonb_build_object(
           'year', extract(year FROM d)::int, 'month', extract(month FROM d)::int,
           'day', extract(day FROM d)::int), 'beatsPerMinute', 60)),
       'x', d, d, d + interval '12 hours', d + interval '12 hours'
FROM generate_series(0, CAST(:days AS integer) - 1) n,
     LATERAL (SELECT CAST(:first AS date) + n AS d) s,
     (VALUES ('daily-resting-heart-rate', 'dailyRestingHeartRate'),
             ('daily-heart-rate-variability', 'dailyHeartRateVariability'),
             ('daily-oxygen-saturation', 'dailyOxygenSaturation')) k(kind, key)
"""
# The civil day is computed per row (three lateral steps): a few more nodes per paid row.
PER_PAID_SUMMARY = 40


@pytest.mark.parametrize("state", ["none", "nearly_empty"])
async def test_paid_summary_work_is_linear_in_paid_rows(pg_sessions, state):
    first = date(2042, 9, 19)
    async with pg_sessions.begin() as session:
        for table in (*TABLES, "google_summary_discordant_days"):
            await session.execute(text(f"ALTER TABLE {table} SET (autovacuum_enabled = false)"))
    if state == "nearly_empty":
        async with pg_sessions.begin() as session:
            await session.execute(
                text(SUMMARIES), {"prefix": "seed", "days": 1, "first": first - timedelta(days=900)}
            )
        async with pg_sessions.kw["bind"].connect() as connection:
            connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
            await connection.execute(text("ANALYZE"))
    kinds = tuple(SUMMARY_FIELDS)
    found = {}
    for days in (57, 171):
        following = first + timedelta(days=days)
        async with pg_sessions.begin() as session:
            await session.execute(
                text(SUMMARIES), {"prefix": f"d{days}-", "days": days, "first": first}
            )
        async with pg_sessions() as session:
            paid = list(
                await session.scalars(
                    text(
                        "SELECT id FROM raw_health_data WHERE google_data_point_id LIKE :prefix "
                        "ORDER BY id"
                    ),
                    {"prefix": f"%/d{days}-%"},
                )
            )
            raw = RawHealthData
            day, candidate = paid_summary_day(session, raw, first, following, kinds)
            # The current capture's statement (daily_replay._current_capture).
            capture = (
                select(raw.id, raw.data_type, day.label("civil_day"))
                .where(
                    database(session).among(raw.id, paid), candidate, raw_counted(data_types=kinds)
                )
                .order_by(raw.data_type, raw.google_data_point_id, raw.id)
            )
            facts = paid_summary_statement(
                session, (first, following), DashboardSources(), kinds, paid
            )
            found[days] = len(paid), await work(session, capture), await work(session, facts)
    print({"state": state, "paid, capture, facts": found})
    for paid, *reads in found.values():
        for returned, counted in reads:
            assert returned == paid
            assert counted <= PER_PAID_SUMMARY * paid, found
