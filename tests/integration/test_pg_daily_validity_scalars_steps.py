"""Daily scalar and step regressions against JSONB and exact Numeric columns."""

from json import dumps

import pytest
from support.daily_determinism import check_apple_adjacent_steps, check_google_adjacent_steps
from test_daily_validity_scalars_steps import (
    APPLE_UNIT_CONTEXTS,
    EXPORT_REJECTIONS,
    EXPORT_STEP_FITS,
    EXPORT_STEPS,
    EXPORT_ZERO_PROJECTIONS,
    GARMIN_LEAVES,
    GARMIN_NEGATIVES,
    check_apple_exact_units,
    check_export_oxygen_projection_zero,
    check_export_rejection,
    check_export_step_decision_workspace,
    check_export_step_zero,
    check_export_zero_projection,
    check_garmin_hrv_overflow_metadata,
    check_garmin_negative_leaf,
    check_garmin_step_correction,
    check_garmin_unresolved_pending,
    check_hae_step_correction,
    check_stale_export_oxygen,
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(("spelling", "expected"), EXPORT_STEPS, ids=range(len(EXPORT_STEPS)))
async def test_pg_export_step_zero(pg_sessions, spelling, expected):
    await check_export_step_zero(pg_sessions, spelling, expected)


@pytest.mark.parametrize("digits", [32_768, 262_144])
@pytest.mark.parametrize("arabic", [False, True])
async def test_pg_export_step_decision_workspace(pg_sessions, digits, arabic):
    await check_export_step_decision_workspace(pg_sessions, digits, arabic)


@pytest.mark.parametrize(("spelling", "stored", "day"), EXPORT_STEP_FITS)
async def test_pg_export_step_fit(pg_sessions, spelling, stored, day):
    await check_export_step_zero(pg_sessions, spelling, day, stored)


@pytest.mark.parametrize("case", APPLE_UNIT_CONTEXTS)
async def test_pg_apple_exact_units(pg_sessions, case):
    await check_apple_exact_units(pg_sessions, case)


@pytest.mark.parametrize("trap", [False, True])
async def test_pg_hae_step_correction(pg_sessions, trap):
    await check_hae_step_correction(pg_sessions, trap)


@pytest.mark.parametrize("trap", [False, True])
async def test_pg_garmin_step_correction(pg_sessions, trap):
    await check_garmin_step_correction(pg_sessions, trap)


@pytest.mark.parametrize("trap", [False, True])
@pytest.mark.parametrize("rebuild", [False, True])
async def test_pg_stale_export_oxygen(pg_sessions, trap, rebuild):
    await check_stale_export_oxygen(pg_sessions, trap, rebuild)


@pytest.mark.parametrize(("kind", "spelling", "unit", "seeded"), EXPORT_REJECTIONS)
async def test_pg_export_rejection(pg_sessions, kind, spelling, unit, seeded):
    await check_export_rejection(pg_sessions, kind, spelling, unit, seeded)


@pytest.mark.parametrize("sign", ["", "-"], ids=["positive", "negative"])
@pytest.mark.parametrize(("kind", "unit", "exponent", "expected"), EXPORT_ZERO_PROJECTIONS)
async def test_pg_export_zero_projection(pg_sessions, kind, unit, exponent, expected, sign):
    await check_export_zero_projection(pg_sessions, kind, f"{sign}0e{exponent}", unit, expected)


async def test_pg_export_oxygen_projection_zero(pg_sessions):
    await check_export_oxygen_projection_zero(pg_sessions)


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("spelling", GARMIN_NEGATIVES)
async def test_pg_garmin_quoted_negative_steps(pg_sessions, spelling, published):
    await check_garmin_negative_leaf(pg_sessions, "steps", dumps(spelling), published, True)


@pytest.mark.parametrize("metric", tuple(GARMIN_LEAVES)[1:])
@pytest.mark.parametrize("published", [False, True])
async def test_pg_garmin_quoted_negative_scalar(pg_sessions, metric, published):
    await check_garmin_negative_leaf(
        pg_sessions, metric, dumps(GARMIN_NEGATIVES[1]), published, True
    )


async def test_pg_garmin_hrv_overflow_metadata(pg_sessions):
    await check_garmin_hrv_overflow_metadata(pg_sessions)


@pytest.mark.parametrize(("extra", "identifier"), [("extra", 17), ("daily-summaries", 777)])
async def test_pg_garmin_unresolved_pending(pg_sessions, extra, identifier):
    await check_garmin_unresolved_pending(pg_sessions, extra, identifier)


@pytest.mark.parametrize("reverse", [False, True])
async def test_pg_exact_google_adjacent_steps(pg_sessions, monkeypatch, reverse):
    await check_google_adjacent_steps(pg_sessions, monkeypatch, reverse)


@pytest.mark.parametrize("reverse", [False, True])
async def test_pg_exact_apple_adjacent_steps(pg_sessions, monkeypatch, reverse):
    await check_apple_adjacent_steps(pg_sessions, monkeypatch, reverse)
