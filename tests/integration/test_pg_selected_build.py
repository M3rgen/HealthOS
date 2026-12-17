"""Verify selected-day budgeting against PostgreSQL's native row representations."""

from datetime import timedelta

import pytest
from derived_records import manual
from sqlalchemy import text
from test_host_health_read import DAY, at, settings
from test_selected_build import check_direct_budget_refusal, check_google_steps_refusal

from app.services.archive import record_flag
from app.services.dashboard_views.selected_build import selected_build_context
from app.services.interpretation.interpretation_inputs import BudgetError
from app.services.readers import DailyInputBudget

pytestmark = pytest.mark.integration


async def test_pg_direct_budget_refusal_preserves_legacy_routes(pg_sessions, time_machine):
    await check_direct_budget_refusal(pg_sessions, time_machine)


async def test_pg_google_steps_refusal_leaves_apple_hrv_evidence(pg_sessions, time_machine):
    await check_google_steps_refusal(pg_sessions, time_machine)


async def test_excluded_manual_rows_charge_exact_bytes_in_a_read_only_snapshot(pg_sessions):
    eligible = await manual(pg_sessions, 70, at(8))
    excluded = await manual(pg_sessions, 80, at(9))
    await manual(pg_sessions, 90, at(0) + timedelta(days=1))
    async with pg_sessions.begin() as writer:
        await record_flag(writer, excluded, "test", True)

    context = selected_build_context(settings())
    async with pg_sessions.begin() as reader:
        await reader.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        row_size = await reader.scalar(
            text(
                "SELECT sum(octet_length(id::text) + octet_length(value::text) "
                "+ octet_length(measured_at::text)) "
                "FROM manual_measurements WHERE id IN (:eligible, :excluded)"
            ),
            {"eligible": eligible, "excluded": excluded},
        )
        exact = DailyInputBudget(2, row_size)
        day = await context.build(reader, DAY, "UTC", budget=exact)
        rejected = DailyInputBudget(2, row_size - 1)
        with pytest.raises(BudgetError, match="input_budget_exceeded"):
            await context.build(reader, DAY, "UTC", budget=rejected)

    assert day.input_rows == 2 and day.input_bytes == exact.size == row_size
    (profile,) = day.manual_profile
    assert [item.record for item in profile.observations] == [str(eligible)]
    assert not rejected.inputs and rejected.size == 0
