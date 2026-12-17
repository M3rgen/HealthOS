"""Run the retained sleep operand matrix against JSONB and exact Numeric columns."""

import pytest
from test_daily_validity_sleep_paths import (
    GARMIN_KINDS,
    check_apple_replay_revision_barrier,
    check_garmin_empty_completion,
    check_garmin_selected_body,
    check_garmin_unused_stage,
    check_google_bounded_documents,
    check_google_oversized_source_identity,
    check_google_source_identities,
    check_google_timeline_rejected_correction,
    check_sleep_path_matrix,
    matrix_cases,
)

pytestmark = pytest.mark.integration


@pytest.mark.timeout(300)
@pytest.mark.parametrize("case", list(matrix_cases(postgres=True)))
@pytest.mark.parametrize("trap", [False, True])
async def test_pg_sleep_exact_operand_path_matrix(pg_sessions, case, trap):
    await check_sleep_path_matrix(pg_sessions, case, trap)


@pytest.mark.parametrize("case", ["duration", "unused", "date", "underflow"])
async def test_pg_google_sleep_bounded_documents(pg_sessions, case):
    await check_google_bounded_documents(pg_sessions, case)


@pytest.mark.parametrize("vary_display_name", [True, False])
async def test_pg_google_sleep_coverage_preserves_source_identities(pg_sessions, vary_display_name):
    await check_google_source_identities(pg_sessions, vary_display_name)


async def test_pg_google_sleep_coverage_preserves_oversized_source_identity(pg_sessions):
    await check_google_oversized_source_identity(pg_sessions)


@pytest.mark.parametrize("primary", ["{  }", "false", "0", '""'])
async def test_pg_garmin_sleep_resolves_the_used_whole_body(pg_sessions, primary):
    await check_garmin_selected_body(pg_sessions, primary)


@pytest.mark.parametrize("kind", GARMIN_KINDS)
async def test_pg_garmin_sleep_completed_empty_body_cannot_use_projection(pg_sessions, kind):
    await check_garmin_empty_completion(pg_sessions, kind)


async def test_pg_google_sleep_timeline_rejects_corrected_period(pg_sessions):
    await check_google_timeline_rejected_correction(pg_sessions)


@pytest.mark.parametrize("kind", GARMIN_KINDS)
async def test_pg_garmin_unused_oversized_stage_is_local(pg_sessions, kind):
    await check_garmin_unused_stage(pg_sessions, kind)


async def test_pg_apple_sleep_replay_keeps_newest_null_barrier(pg_sessions):
    await check_apple_replay_revision_barrier(pg_sessions)
