"""Google summary civil-day candidates through the PostgreSQL date projection."""

import pytest
from support.daily_validity_google import (
    DATE_PARTS,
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
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("hours", [1, 24])
@pytest.mark.parametrize("resighted", ["a", "b"])
async def test_pg_google_summary_civil_day(pg_sessions, monkeypatch, hours, resighted):
    await check_google_summary_civil_day(pg_sessions, monkeypatch, hours, resighted, packets=True)


@pytest.mark.parametrize("state", ["negative", "zero", "superseded", "quarantined", "deleted"])
async def test_pg_civil_rejected_rivals(pg_sessions, monkeypatch, state):
    await check_civil_rejected_rivals(pg_sessions, monkeypatch, state, packets=True)


async def test_pg_civil_rivals_span_65_batches(pg_sessions, monkeypatch):
    await check_civil_rivals(pg_sessions, monkeypatch, packets=True)


@pytest.mark.parametrize("date_spelling,expected", DATE_PARTS)
async def test_pg_civil_date_parts(pg_sessions, date_spelling, expected):
    await check_civil_date_parts(pg_sessions, date_spelling, expected)


@pytest.mark.parametrize("unit", ["rows", "bytes"])
@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("previous", [False, True])
async def test_pg_civil_summary_budget(pg_sessions, monkeypatch, unit, short, previous):
    await check_civil_summary_budget(pg_sessions, monkeypatch, unit, short, previous)


async def test_pg_selected_civil_charge(pg_sessions):
    await check_selected_civil_charge(pg_sessions)


@pytest.mark.timeout(300)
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
async def test_pg_refused_summary_payload(pg_sessions, monkeypatch, mode, batch, projected):
    await check_civil_payload_refusal(pg_sessions, monkeypatch, mode, batch, projected)


@pytest.mark.parametrize("mode", ["raw", "fallback", "pg-packet"])
@pytest.mark.parametrize("projected", [False, True])
async def test_pg_mixed_civil_refusal(pg_sessions, monkeypatch, mode, projected):
    await check_mixed_civil_refusal(pg_sessions, monkeypatch, mode, projected)


async def test_pg_lone_remote_bounds(pg_sessions):
    await check_lone_remote_bounds(pg_sessions)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("replacement", ["grow", "shrink", "same-size", "unchanged"])
@pytest.mark.parametrize("projected", [False, True])
@pytest.mark.parametrize("previous", [False, True])
async def test_pg_civil_summary_credit(pg_sessions, monkeypatch, replacement, projected, previous):
    await check_civil_summary_credit(pg_sessions, monkeypatch, replacement, projected, previous)


@pytest.mark.parametrize("replacement", ["shrink", "grow", "same-size"])
@pytest.mark.parametrize("projected", [False, True])
async def test_pg_overlapping_summary_credit(pg_sessions, monkeypatch, replacement, projected):
    await check_overlapping_summary_credit(pg_sessions, monkeypatch, replacement, projected)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("projected", [False, True])
async def test_pg_fresh_replacement_refusal(pg_sessions, monkeypatch, projected):
    await check_fresh_replacement_refusal(pg_sessions, monkeypatch, projected)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("hours,interleaved", [(1, False), (24, False), (1, True)])
async def test_pg_selected_credit_replacement(pg_sessions, monkeypatch, hours, interleaved):
    await check_selected_credit_replacement(pg_sessions, monkeypatch, hours, interleaved)
