"""Google summary candidates belong to their payload's civil day."""

from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from derived_records import DAY, PHONE, store, summary
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support import sqlite_database
from support.daily_validity_google import (
    DATE_PARTS,
    REST,
    WINDOW,
    check_civil_date_parts,
    check_civil_payload_refusal,
    check_civil_rejected_rivals,
    check_civil_rivals,
    check_civil_summary_budget,
    check_civil_summary_credit,
    check_fresh_replacement_refusal,
    check_google_summary_civil_day,
    check_lone_remote_bounds,
    check_mixed_civil_refusal,
    check_overlapping_summary_credit,
    check_selected_civil_charge,
    check_selected_credit_replacement,
    discordant_rest,
)

from app.db.base import Base
from app.services.interpretation import google_daily_readers
from app.services.interpretation.google_summary_values import civil_summary_candidates
from app.services.readers import ArchiveTrace, DailyInputBudget, DailyInputLimit, DashboardSources


@pytest.fixture
async def civil_sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'civil.db'}")
    try:
        async with engine.begin() as writer:
            await writer.run_sync(Base.metadata.create_all)
        yield engine, async_sessionmaker(engine)
    finally:
        await engine.dispose()


async def test_civil_relation_is_first_statement_on_new_connection(civil_sessions):
    engine, sessions = civil_sessions
    await store(sessions, REST, discordant_rest())
    await engine.dispose()
    async with sessions() as session:
        relation = civil_summary_candidates(session, DAY, DAY + timedelta(days=1), (REST,))
        assert (await session.scalars(select(relation.c.civil_day))).all() == [DAY.isoformat()]


async def test_full_range_evaluates_each_civil_date_once(civil_sessions, monkeypatch):
    _, sessions = civil_sessions
    await store(
        sessions,
        REST,
        *(summary(REST, str(i), DAY - timedelta(days=i), beatsPerMinute=60) for i in range(40)),
        summary(REST, "phone", source=PHONE, beatsPerMinute=80),
    )
    calls = []
    extract = sqlite_database._google_summary_day

    def counted(value):
        calls.append(value)
        return extract(value)

    monkeypatch.setattr(sqlite_database, "_google_summary_day", counted)
    async with sessions() as session:
        bounds = await google_daily_readers.archive_bounds(session, "heart", DAY, ZoneInfo("UTC"))
    assert bounds.earliest == DAY - timedelta(days=39)
    assert bounds.latest == DAY
    assert len(calls) == 41


async def test_credited_summary_read_work_grows_linearly(civil_sessions):
    _, sessions = civil_sessions
    sources = DashboardSources(metrics=("resting_bpm",))
    work = []
    for previous, count in ((0, 64), (64, 128), (128, 256)):
        await store(
            sessions,
            REST,
            *(summary(REST, str(i), beatsPerMinute=61) for i in range(previous, count)),
        )
        budget = DailyInputBudget(count, count * 300)
        async with sessions() as session:
            await google_daily_readers.read_summaries(
                session, WINDOW, sources, {}, ArchiveTrace(budget=budget)
            )
            assert len(budget.inputs) == count
            driver = (await (await session.connection()).get_raw_connection()).driver_connection
            ticks = []
            await driver.set_progress_handler(lambda ticks=ticks: ticks.append(100) or 0, 100)
            try:
                await google_daily_readers.read_summaries(
                    session, WINDOW, sources, {}, ArchiveTrace(budget=budget)
                )
            finally:
                await driver.set_progress_handler(None, 0)
        work.append(sum(ticks))
    assert 0 < work[0] < work[1] < work[2], work
    assert work[1] * 4 <= work[0] * 9 and work[2] * 4 <= work[1] * 9, work


async def test_civil_summary_with_successful_packet(sessions, monkeypatch):
    await check_google_summary_civil_day(sessions, monkeypatch, 24, "b", packets="fixture")


async def test_lone_remote_bounds(sessions):
    await check_lone_remote_bounds(sessions)


@pytest.mark.parametrize("hours", [1, 24])
@pytest.mark.parametrize("resighted", ["a", "b"])
async def test_google_summary_civil_day(sessions, monkeypatch, hours, resighted):
    await check_google_summary_civil_day(sessions, monkeypatch, hours, resighted)


@pytest.mark.parametrize("state", ["negative", "zero", "superseded", "quarantined", "deleted"])
async def test_civil_rejected_rivals(sessions, monkeypatch, state):
    await check_civil_rejected_rivals(sessions, monkeypatch, state)


async def test_civil_rivals_span_65_batches(sessions, monkeypatch):
    await check_civil_rivals(sessions, monkeypatch)


@pytest.mark.parametrize("date_spelling,expected", DATE_PARTS)
async def test_civil_date_parts(sessions, date_spelling, expected):
    await check_civil_date_parts(sessions, date_spelling, expected)


@pytest.mark.parametrize("unit", ["rows", "bytes"])
@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("previous", [False, True])
async def test_civil_summary_budget(sessions, monkeypatch, unit, short, previous):
    await check_civil_summary_budget(sessions, monkeypatch, unit, short, previous)


async def test_selected_civil_charge(sessions):
    await check_selected_civil_charge(sessions)


@pytest.mark.parametrize("batch", [1, 1000])
@pytest.mark.parametrize(
    "mode,projected",
    [
        ("direct", False),
        ("direct", True),
        ("direct-large", False),
        ("direct-large", True),
        ("selected", False),
        ("selected-parent", False),
    ],
)
async def test_refused_summary_payload(sessions, monkeypatch, mode, batch, projected):
    await check_civil_payload_refusal(sessions, monkeypatch, mode, batch, projected)


@pytest.mark.parametrize("mode", ["raw", "fallback", "packet"])
@pytest.mark.parametrize("projected", [False, True])
async def test_mixed_civil_refusal(sessions, monkeypatch, mode, projected):
    await check_mixed_civil_refusal(sessions, monkeypatch, mode, projected)


@pytest.mark.parametrize("replacement", ["grow", "shrink", "same-size", "unchanged"])
@pytest.mark.parametrize("projected", [False, True])
@pytest.mark.parametrize("previous", [False, True])
async def test_civil_summary_credit(sessions, monkeypatch, replacement, projected, previous):
    await check_civil_summary_credit(sessions, monkeypatch, replacement, projected, previous)


@pytest.mark.parametrize("replacement", ["shrink", "grow", "same-size"])
@pytest.mark.parametrize("projected", [False, True])
async def test_overlapping_summary_credit(sessions, monkeypatch, replacement, projected):
    await check_overlapping_summary_credit(sessions, monkeypatch, replacement, projected)


@pytest.mark.parametrize("projected", [False, True])
async def test_fresh_replacement_refusal(sessions, monkeypatch, projected):
    await check_fresh_replacement_refusal(sessions, monkeypatch, projected)


@pytest.mark.parametrize("hours,interleaved", [(1, False), (24, False), (1, True)])
async def test_selected_credit_replacement(civil_sessions, monkeypatch, hours, interleaved):
    _, sessions = civil_sessions
    await check_selected_credit_replacement(sessions, monkeypatch, hours, interleaved)


@pytest.mark.parametrize("size", [294, 295, 296])
@pytest.mark.parametrize("previous", [False, True])
def test_python_credit_charge(size, previous):
    member = "raw_health_data", "synthetic"
    charged = DailyInputBudget(1, 295)
    charged.add(*member, 295, scope="google.resting_bpm")
    budget = DailyInputBudget(1, 295, charged) if previous else charged
    if size != 295:
        with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
            budget.add(*member, size, scope="google.spo2")
        assert budget.memberships == ({} if previous else {member: {"google.resting_bpm"}})
    else:
        budget.add(*member, size, scope="google.resting_bpm")
        assert budget.inputs == {member: 295} and budget.size == 295
    assert charged.inputs == {member: 295} and charged.size == 295


def test_admission_credit_counts_the_whole_chain():
    table = "raw_health_data"
    root = DailyInputBudget(3, 900)
    root.add(table, "kept", 295)
    trial = DailyInputBudget(3, 900, root)
    daily = DailyInputBudget(3, 900, trial)
    # The SQL gate gets the same credit and room as add: every ancestor, once each.
    assert daily.admission_credit(table) == ({"kept": (False, 295)}, 2, 605)
    daily.add(table, "kept", 295)
    daily.add(table, "new", 300)
    assert daily.admission_credit(table) == ({"kept": (True, 295), "new": (True, 300)}, 1, 305)
    probe = DailyInputBudget(3, 900, daily)
    probe.add(table, "last", 305)
    with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
        DailyInputBudget(3, 900, daily).add(table, "over", 306)
