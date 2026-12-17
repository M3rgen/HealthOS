"""Private daily decisions and their producer boundaries."""

from datetime import timedelta
from decimal import Decimal
from json import dumps, loads
from uuid import UUID

import pytest
from derived_records import DAY, T0
from support.daily_admission import (
    COLLISION_CASES,
    COMPACT_COUNT_CASES,
    DIRECT_WITHOUT_CELL,
    MIDNIGHT_FOLD_CASES,
    SELECTED_PROOF_CASES,
    SLEEP_RECOVERY_CASES,
    SUPPORT_CASES,
    KnownMidnightRollback,
    check_apple_projection_carries_exact_aggregate_and_sessions,
    check_compact_counts_members_not_diagnostics_or_links,
    check_device_collision_and_span_votes_require_members,
    check_diagnostic_method_cannot_veto_interval,
    check_direct_stream_without_sealed_cell,
    check_garmin_branch_owns_term_and_validator_links,
    check_interval_shares_follow_the_local_date,
    check_intraday_members_gate_stats_and_support,
    check_midnight_rollback_day_window_misses_its_repeated_hour,
    check_scalar_votes_and_display_field_are_independent,
    check_selected_sleep_recovers_projected_subset_at_65,
    check_selected_steps_prove_all_links_and_own_overlap,
    check_selected_support_ignores_only_unprojected_overlap,
    check_sleep_measure_precedes_accumulator_and_timeline,
    check_step_packet_sweep_and_hours_share_day_gate,
    check_tiny_day_share_has_one_witness_on_every_basis,
)

from app.services import readers
from app.services.readers import ArchiveTrace, DailyInputBudget, DailyInputLimit


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("family", ["steps", "sleep"])
async def test_diagnostic_method_cannot_veto_interval(sessions, family, mixed):
    await check_diagnostic_method_cannot_veto_interval(sessions, family, mixed)


def test_book_keeps_versions_and_rolls_back_trial():
    boundary = getattr(readers, "daily_admission", None)
    assert boundary is not None, "a traced trial has no private admission boundary"
    key = boundary.StreamKey(
        DAY,
        "UTC",
        "GOOGLE",
        "steps",
        "FITBIT",
        "daily_step_total",
        "interval_allocation",
        "count",
        "google/steps/interval_prorated/1",
    )
    identifier = UUID(int=7)
    span = T0, T0 + timedelta(hours=1)

    def term(version):
        witness = readers.raw_reference("google", identifier, version)
        origin = boundary.Origin("raw_health_data", str(identifier), version, "point7", witness)
        term_key = boundary.TermKey(origin, "count", "google/steps/interval_prorated/1", 0)
        return boundary.Member(
            term_key,
            "steps",
            Decimal(0),
            Decimal(0),
            span,
            span,
            (origin,),
            True,
            None,
            None,
            False,
            (),
            {},
            {"value": 0.0},
        )

    trace = ArchiveTrace(budget=DailyInputBudget(1, 10), builder=boundary.AdmissionBuilder())
    with pytest.raises(DailyInputLimit), trace.atomic() as trial:
        trial.builder.offer(key, term("a" * 64))
        trial.budget.add("raw_health_data", identifier, 11)
    assert not trace.builder.seal().streams and not trace.budget.inputs
    with trace.atomic() as trial:
        trial.budget.add("raw_health_data", identifier, 10)
        trial.builder.offer(key, term("a" * 64))
    with pytest.raises(ValueError, match="inconsistent_admission_origin"), trace.atomic() as trial:
        trial.builder.offer(key, term("b" * 64))
    book = trace.builder.seal()
    result = boundary.admission_for(book, key, "scientific")
    assert len(result.members) == 1 and result.value == 0
    assert result.members[0].key.origin.version == "a" * 64
    wire = loads(dumps({"value": result.value}))
    assert wire == {"value": 0}
    with pytest.raises(AttributeError):
        boundary.admission_for(wire, key, "scientific")


@pytest.mark.parametrize("scenario", ["tiny", "full", "zero", "fold"])
async def test_step_packet_sweep_and_hours_share_day_gate(sessions, monkeypatch, scenario):
    await check_step_packet_sweep_and_hours_share_day_gate(sessions, monkeypatch, scenario)


@pytest.mark.parametrize("scenario", ["tiny", "rate", "beside-zero"])
async def test_intraday_members_gate_stats_and_support(sessions, scenario):
    await check_intraday_members_gate_stats_and_support(sessions, scenario)


async def test_sleep_measure_precedes_accumulator_and_timeline(sessions):
    await check_sleep_measure_precedes_accumulator_and_timeline(sessions)


async def test_scalar_votes_and_display_field_are_independent(sessions):
    await check_scalar_votes_and_display_field_are_independent(sessions)


async def test_apple_projection_carries_exact_aggregate_and_sessions(sessions):
    await check_apple_projection_carries_exact_aggregate_and_sessions(sessions)


async def test_tiny_day_share_has_one_witness_on_every_basis(sessions):
    await check_tiny_day_share_has_one_witness_on_every_basis(sessions)


async def test_garmin_branch_owns_term_and_validator_links(sessions):
    await check_garmin_branch_owns_term_and_validator_links(sessions)


def test_trace_cannot_resurrect_rejected_cell():
    from app.services.dashboard_views.dashboard_daily import CollectedDays
    from app.services.dashboard_views.selected_build import _additional_streams
    from app.services.dashboard_views.selected_read import SelectedDays, SelectedScope
    from app.services.identities import Policy
    from app.services.readers import DailyRead, DailyValue, InputEvidence

    apple = DailyRead(
        {
            DAY: {
                "resting_bpm": DailyValue(0, "HEALTH_KIT", "APPLE"),
                "steps": DailyValue(-4, "HEALTH_KIT", "APPLE"),
            }
        }
    )
    google = DailyRead({DAY: {"steps": DailyValue(0, "FITBIT", "GOOGLE")}})
    trace = ArchiveTrace(
        scalars={
            (DAY, metric, "HEALTH_KIT"): InputEvidence(
                "example", (f"raw.apple.{UUID(int=1)}.{'a' * 64}",)
            )
            for metric in ("resting_bpm", "steps")
        }
    )
    collected = CollectedDays(Policy(), [(apple, trace), (google, None)])
    assert collected.resolve(DAY, "resting_bpm", include_alternatives=True).measurement is None
    steps = collected.resolve(DAY, "steps", include_alternatives=True)
    assert steps.measurement == google.days[DAY]["steps"] and not steps.alternatives
    assert _additional_streams(SelectedDays(collected, (), SelectedScope((), ())), DAY) == []


@pytest.mark.parametrize("timezone", list(MIDNIGHT_FOLD_CASES))
async def test_interval_shares_follow_the_local_date(sessions, timezone):
    await check_interval_shares_follow_the_local_date(sessions, timezone)


@pytest.mark.xfail(
    strict=True,
    raises=KnownMidnightRollback,
    reason="known limitation: a single-day civil window misses its own repeated hour "
    "after a midnight rollback (daily read 2, range read 61); remove when fixed",
)
async def test_known_limitation_midnight_rollback_day_window(sessions):
    await check_midnight_rollback_day_window_misses_its_repeated_hour(sessions)


@pytest.mark.parametrize("fixture", list(DIRECT_WITHOUT_CELL))
async def test_direct_stream_without_sealed_cell(sessions, fixture):
    await check_direct_stream_without_sealed_cell(sessions, fixture)


@pytest.mark.parametrize("scenario", COLLISION_CASES)
async def test_device_collision_and_span_votes_require_members(sessions, scenario):
    await check_device_collision_and_span_votes_require_members(sessions, scenario)


@pytest.mark.parametrize("case", COMPACT_COUNT_CASES)
async def test_compact_counts_members_not_diagnostics_or_links(sessions, case):
    await check_compact_counts_members_not_diagnostics_or_links(sessions, case)


@pytest.mark.parametrize("case", SELECTED_PROOF_CASES)
async def test_selected_steps_prove_all_links_and_own_overlap(sessions, case):
    await check_selected_steps_prove_all_links_and_own_overlap(sessions, case)


@pytest.mark.parametrize("case", SLEEP_RECOVERY_CASES)
async def test_selected_sleep_recovers_projected_subset_at_65(sessions, case):
    await check_selected_sleep_recovers_projected_subset_at_65(sessions, case)


@pytest.mark.parametrize("case", SUPPORT_CASES)
async def test_selected_support_ignores_only_unprojected_overlap(sessions, case):
    await check_selected_support_ignores_only_unprojected_overlap(sessions, case)


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("family", ["steps", "sleep"])
async def test_third_diagnostic_method_is_never_mixed(sessions, family, mixed):
    await check_diagnostic_method_cannot_veto_interval(sessions, family, mixed, third=True)


async def test_method_conflict_uses_exact_operands(sessions):
    """S1.09: 60.00000000000000001 and 60.00000000000000002 under one method conflict on
    their exact operands (two displayed 60s, null); the other method's 57 stands alone."""
    from test_daily_validity_consumers import check_exact_method_conflict

    await check_exact_method_conflict(sessions)
