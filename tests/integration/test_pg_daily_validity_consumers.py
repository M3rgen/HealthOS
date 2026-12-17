"""Run the E1 consumer fixtures on the migrated PostgreSQL archive."""

import logging
from itertools import permutations

import pytest
from support import daily_publication as publication
from support.daily_admission import (
    APPLE_EDGE_CASES,
    COLLISION_CASES,
    COMPACT_CASES,
    COMPACT_COUNT_CASES,
    DIRECT_DRIFTS,
    DIRECT_WITHOUT_CELL,
    F1_SIGNATURE_READS,
    MIDNIGHT_FOLD_CASES,
    MVCC_CHANGES,
    NO_FALLBACK_CONSUMERS,
    REPLAY_SCANS,
    REPLAY_SCENARIOS,
    SELECTED_PROOF_CASES,
    SLEEP_RECOVERY_CASES,
    SNAPSHOT_DRIFTS,
    SUPPORT_CASES,
    WAKE_CHOICE_CASES,
    KnownMidnightRollback,
    check_admission_is_storage_and_proof_neutral,
    check_apple_projection_carries_exact_aggregate_and_sessions,
    check_bare_and_quoted_identity_do_not_merge,
    check_civil_coverage_record_ceiling,
    check_civil_key_agrees_for_current_alias_and_version,
    check_compact_counts_members_not_diagnostics_or_links,
    check_compact_window_spends_once_and_streams,
    check_default_obeys_window_union_with_stale_projection_keys,
    check_default_reads_scopes_before_payload,
    check_default_reads_scopes_before_payload_public,
    check_device_collision_and_span_votes_require_members,
    check_diagnostic_method_cannot_veto_interval,
    check_direct_replay_reads_only_paid_inputs,
    check_direct_stream_without_sealed_cell,
    check_f1_both_signature_reads_use_same_ids,
    check_f1_civil_consumer_crossing,
    check_f1_coverage_union_and_guard,
    check_f1_distant_id_reaches_both_fingerprints_and_device,
    check_f1_history_follows_version_edges,
    check_f1_package_range_contains_only_represented_civil_edges,
    check_f1_preflight_build_and_replay_use_one_day,
    check_f1_quarantine_dates_and_bytes,
    check_f1_supersession_dates,
    check_f1_two_day_credit_uses_one_identity,
    check_fourteen_day_replay_decodes_once,
    check_garmin_branch_owns_term_and_validator_links,
    check_interval_shares_follow_the_local_date,
    check_intraday_members_gate_stats_and_support,
    check_midnight_rollback_day_window_misses_its_repeated_hour,
    check_missing_method_keeps_only_its_own_evidence,
    check_no_driver_json_or_extra_attachment_query,
    check_no_unbounded_replay_or_failed_scope_leak,
    check_no_wire_fallback_downstream,
    check_no_wire_fallback_for_any_basis,
    check_paid_replay_matches_native_build,
    check_paid_summary_rank_shares_selected_order,
    check_pg_snapshot_fence_mvcc,
    check_replay_replaces_attachment_and_bridge,
    check_scalar_votes_and_display_field_are_independent,
    check_selected_remote_zero_is_diagnostic_only,
    check_selected_sleep_recovers_projected_subset_at_65,
    check_selected_steps_prove_all_links_and_own_overlap,
    check_selected_summary_atomic_credit,
    check_selected_summary_correction_boundary,
    check_selected_summary_refusal_boundary,
    check_selected_summary_single_delivery,
    check_selected_support_ignores_only_unprojected_overlap,
    check_sleep_measure_precedes_accumulator_and_timeline,
    check_sleep_source_token_cannot_equal_text_object_or_null,
    check_sleep_timeline_operand,
    check_snapshot_fence_and_both_fingerprints,
    check_staged_apple_sleep_widens_as_the_build,
    check_step_packet_sweep_and_hours_share_day_gate,
    check_tiny_day_share_has_one_witness_on_every_basis,
    check_typed_metadata_never_leaks_into_public_json,
    check_umay_civil_record_delivery,
    check_wake_projection_event_spends_same_window_budget,
    check_window_exact_credit_and_one_short,
)
from support.daily_neutrality import CASES as NEUTRALITY_CASES
from test_daily_validity_consumers import (
    check_adjacent_steps_keep_exact_support_in_every_rank,
    check_bounds_and_status_match_admitted_days,
    check_consumer_missingness,
    check_consumer_order,
    check_exact_method_conflict,
    check_exact_operands,
    check_explanation_metadata_charge,
    check_five_day_parity,
    check_five_day_trend_comparison_and_coverage,
    check_linked_device_collision,
    check_oversized_numeric_neighbor,
    check_retrieval_regime_order,
    check_selected_step_members,
    check_sleep_member_recovery,
    check_sleep_recovers_after_real_awake_correction,
    check_sleep_session_boundary,
    check_step_daily_total_overflow,
    check_step_diagnostic_overlap,
    check_step_evidence_zero,
    check_support_threshold,
)
from test_umay_readiness_reads import RESTING_LABELS, ROWS, H

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("timezone", list(MIDNIGHT_FOLD_CASES))
async def test_pg_interval_shares_follow_the_local_date(pg_sessions, timezone):
    await check_interval_shares_follow_the_local_date(pg_sessions, timezone)


@pytest.mark.xfail(
    strict=True,
    raises=KnownMidnightRollback,
    reason="known limitation: a single-day civil window misses its own repeated hour "
    "after a midnight rollback (daily read 2, range read 61); remove when fixed",
)
async def test_pg_known_limitation_midnight_rollback_day_window(pg_sessions):
    await check_midnight_rollback_day_window_misses_its_repeated_hour(pg_sessions)


@pytest.mark.parametrize("scan", REPLAY_SCANS)
@pytest.mark.parametrize("scenario", list(REPLAY_SCENARIOS))
async def test_pg_paid_replay_matches_native_build(pg_sessions, scenario, scan):
    await check_paid_replay_matches_native_build(pg_sessions, scenario, scan)


@pytest.mark.parametrize("seam", ["internal", "public"])
async def test_pg_default_reads_scopes_before_payload(pg_sessions, monkeypatch, seam):
    if seam == "public":
        await check_default_reads_scopes_before_payload_public(pg_sessions, monkeypatch)
    else:
        await check_default_reads_scopes_before_payload(pg_sessions)


@pytest.mark.parametrize("seam", ["internal", "public"])
async def test_pg_default_obeys_window_union_with_stale_projection_keys(
    pg_sessions, monkeypatch, seam
):
    await check_default_obeys_window_union_with_stale_projection_keys(
        pg_sessions, monkeypatch, public=seam == "public"
    )


async def test_pg_window_exact_credit_and_one_short(pg_sessions, monkeypatch):
    await check_window_exact_credit_and_one_short(pg_sessions, monkeypatch)


async def test_pg_no_driver_json_or_extra_attachment_query(pg_sessions, monkeypatch):
    await check_no_driver_json_or_extra_attachment_query(pg_sessions, monkeypatch)


async def test_pg_fourteen_day_replay_decodes_once(pg_sessions, monkeypatch):
    await check_fourteen_day_replay_decodes_once(pg_sessions, monkeypatch)


@pytest.mark.parametrize("batch_size", [1, 256])
async def test_pg_paid_summary_rank_shares_selected_order(pg_sessions, monkeypatch, batch_size):
    await check_paid_summary_rank_shares_selected_order(pg_sessions, monkeypatch, batch_size)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("ranks", list(permutations((1, 2, 3))))
async def test_pg_adjacent_steps_keep_exact_support_in_every_rank(pg_sessions, ranks):
    await check_adjacent_steps_keep_exact_support_in_every_rank(pg_sessions, ranks)


@pytest.mark.timeout(300)
async def test_pg_bounds_and_status_match_admitted_days(pg_sessions):
    await check_bounds_and_status_match_admitted_days(pg_sessions)


@pytest.mark.parametrize(
    "offset, breaks", [(-15, False), (-14, True), (-1, True), (0, False), (1, False)]
)
async def test_pg_missing_method_keeps_only_its_own_evidence(pg_sessions, offset, breaks):
    await check_missing_method_keeps_only_its_own_evidence(pg_sessions, offset, breaks)


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("family", ["steps", "sleep"])
async def test_pg_diagnostic_method_cannot_veto_interval(pg_sessions, family, mixed):
    await check_diagnostic_method_cannot_veto_interval(pg_sessions, family, mixed)


@pytest.mark.timeout(300)
async def test_pg_selected_sleep_recovers_after_real_awake_correction(pg_sessions):
    await check_sleep_recovers_after_real_awake_correction(pg_sessions)


async def test_pg_sleep_source_token_cannot_equal_text_object_or_null(pg_sessions):
    await check_sleep_source_token_cannot_equal_text_object_or_null(pg_sessions)


@pytest.mark.parametrize(
    "location",
    ["extra", "measurementMethod", "recordingMethod", "device", "dailyRestingHeartRateMetadata"],
)
async def test_pg_bare_and_quoted_identity_do_not_merge(pg_sessions, location):
    await check_bare_and_quoted_identity_do_not_merge(pg_sessions, location)


async def test_pg_typed_metadata_never_leaks_into_public_json(pg_sessions):
    await check_typed_metadata_never_leaks_into_public_json(pg_sessions)


async def test_pg_bare_long_period_stays_null_on_canonical_timeline(pg_sessions):
    await check_sleep_timeline_operand(
        pg_sessions, "duration", "1." + "1" * 4096, "unsupported_or_missing_value:period_seconds"
    )


async def test_pg_bare_underflow_minutes_stay_absent_on_timeline(pg_sessions):
    await check_sleep_timeline_operand(
        pg_sessions, "minutesAsleep", "1e-325", "unsupported_or_missing_value:asleep_seconds"
    )


@pytest.mark.timeout(300)
async def test_pg_daily_consumers_share_winner_and_missingness(pg_sessions):
    await check_consumer_missingness(pg_sessions)
    await check_support_threshold(pg_sessions)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("reverse_insert", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_pg_daily_order_consumer_parity(pg_sessions, reverse, reverse_insert):
    await check_consumer_order(pg_sessions, reverse, reverse_insert)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("count,corrected", [(64, True), (65, True), (65, False)])
async def test_pg_daily_consumer_parity_and_evidence_expansion(pg_sessions, count, corrected):
    await check_sleep_member_recovery(pg_sessions, count, corrected)


@pytest.mark.parametrize(
    "operand,steps_expected,spo2_expected", [("-1e-1000", 9, 97), ("1e-1000", None, None)]
)
async def test_pg_exact_operands_reach_raw_consumers(
    pg_sessions, operand, steps_expected, spo2_expected
):
    await check_exact_operands(pg_sessions, operand, steps_expected, spo2_expected)


@pytest.mark.parametrize("linked_value", [0, 62])
async def test_pg_linked_device_collision_requires_two_contributing_streams(
    pg_sessions, linked_value
):
    await check_linked_device_collision(pg_sessions, linked_value)


async def test_pg_step_diagnostic_does_not_overlap_a_valid_interval(pg_sessions):
    await check_step_diagnostic_overlap(pg_sessions)


async def test_pg_step_daily_total_overflow_remains_distinct(pg_sessions):
    await check_step_daily_total_overflow(pg_sessions)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("count,extra", [(64, 1e100), (65, 1e100), (65, -1)])
async def test_pg_selected_steps_expand_only_projected_members(pg_sessions, count, extra):
    await check_selected_step_members(pg_sessions, count, extra)


async def test_pg_exact_summary_conflict_survives_method_partitioning(pg_sessions):
    await check_exact_method_conflict(pg_sessions)


@pytest.mark.parametrize("kind", ["daily-oxygen-saturation", "steps"])
async def test_pg_oversized_numeric_token_preserves_valid_neighbor(pg_sessions, kind):
    await check_oversized_numeric_neighbor(pg_sessions, kind)


@pytest.mark.parametrize("reverse_rank", [False, True])
async def test_pg_retrieval_regimes_are_in_total_source_order(
    pg_sessions, monkeypatch, reverse_rank
):
    await check_retrieval_regime_order(pg_sessions, monkeypatch, reverse_rank)


async def test_pg_explanation_charges_witness_and_real_version_metadata(pg_sessions):
    await check_explanation_metadata_charge(pg_sessions)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("count,state,listed", [(256, "listed", 256), (257, "over_limit", 0)])
async def test_pg_selected_sleep_preserves_session_output_boundary(
    pg_sessions, count, state, listed
):
    await check_sleep_session_boundary(pg_sessions, count, state, listed)


@pytest.mark.timeout(300)
async def test_pg_five_day_three_provider_parity(pg_sessions):
    await check_five_day_parity(pg_sessions)


@pytest.mark.parametrize("spelling", ['"-0"', "-0", "alias"])
async def test_pg_intraday_step_evidence_normalizes_signed_zero(pg_sessions, spelling):
    await check_step_evidence_zero(pg_sessions, spelling)


@pytest.mark.parametrize("hours", [0, 24, 72, 240, None])
@pytest.mark.parametrize("timezone", ["UTC", "Europe/Brussels"])
async def test_pg_f1_preflight_build_and_replay_use_one_day(
    pg_sessions, monkeypatch, hours, timezone
):
    await check_f1_preflight_build_and_replay_use_one_day(pg_sessions, monkeypatch, hours, timezone)


@pytest.mark.parametrize("hours", [240, None])
async def test_pg_f1_distant_id_reaches_both_fingerprints_and_device(pg_sessions, hours):
    await check_f1_distant_id_reaches_both_fingerprints_and_device(pg_sessions, hours)


async def test_pg_f1_coverage_union_and_guard(pg_sessions, monkeypatch):
    await check_f1_coverage_union_and_guard(pg_sessions, monkeypatch)


@pytest.mark.parametrize("scenario", ["same", "crossed", "missing"])
async def test_pg_f1_history_follows_version_edges(pg_sessions, scenario):
    await check_f1_history_follows_version_edges(pg_sessions, scenario)


@pytest.mark.parametrize("hours", [24, None])
async def test_pg_f1_package_range_contains_only_represented_civil_edges(pg_sessions, hours):
    await check_f1_package_range_contains_only_represented_civil_edges(pg_sessions, hours)


async def test_pg_f1_supersession_quarantine_and_history_bytes(pg_sessions):
    await check_f1_quarantine_dates_and_bytes(pg_sessions)
    await check_f1_supersession_dates(pg_sessions)


@pytest.mark.parametrize(
    "hours,timezone",
    [(0, "UTC"), (24, "Europe/Brussels"), (72, "UTC"), (240, "Europe/Brussels"), (None, "UTC")],
)
async def test_pg_f1_civil_consumer_crossing(pg_sessions, monkeypatch, hours, timezone):
    await check_f1_civil_consumer_crossing(pg_sessions, monkeypatch, hours, timezone)


@pytest.mark.parametrize(
    "spelling,expected",
    [
        ("29.0", "2026-09-29"),
        ("29.00000000000000000000000000001", None),
        ("29e" + "0" * 19997, "2026-09-29"),
        ("29e" + "0" * 19998, "2026-09-29"),
    ],
    ids=("integral-decimal", "fractional", "exponent-19997", "exponent-19998"),
)
async def test_pg_civil_key_agrees_for_current_alias_and_version(pg_sessions, spelling, expected):
    await check_civil_key_agrees_for_current_alias_and_version(pg_sessions, spelling, expected)


@pytest.mark.parametrize("read", F1_SIGNATURE_READS)
async def test_pg_f1_both_signature_reads_use_same_ids(pg_sessions, monkeypatch, read):
    await check_f1_both_signature_reads_use_same_ids(pg_sessions, monkeypatch, read)


@pytest.mark.timeout(300)
async def test_pg_civil_coverage_record_ceiling(pg_sessions, monkeypatch):
    await check_civil_coverage_record_ceiling(pg_sessions, monkeypatch)


async def test_pg_f1_two_day_credit_uses_one_identity(pg_sessions, monkeypatch):
    await check_f1_two_day_credit_uses_one_identity(pg_sessions, monkeypatch)


@pytest.mark.parametrize("scenario", ["tiny", "full", "zero", "fold"])
async def test_pg_step_packet_sweep_and_hours_share_day_gate(pg_sessions, monkeypatch, scenario):
    await check_step_packet_sweep_and_hours_share_day_gate(pg_sessions, monkeypatch, scenario)


@pytest.mark.parametrize("scenario", ["tiny", "rate", "beside-zero"])
async def test_pg_intraday_members_gate_stats_and_support(pg_sessions, scenario):
    await check_intraday_members_gate_stats_and_support(pg_sessions, scenario)


async def test_pg_sleep_measure_precedes_accumulator_and_timeline(pg_sessions):
    await check_sleep_measure_precedes_accumulator_and_timeline(pg_sessions)


async def test_pg_scalar_votes_and_display_field_are_independent(pg_sessions):
    await check_scalar_votes_and_display_field_are_independent(pg_sessions)


async def test_pg_apple_projection_carries_exact_aggregate_and_sessions(pg_sessions):
    await check_apple_projection_carries_exact_aggregate_and_sessions(pg_sessions)


async def test_pg_garmin_branch_owns_term_and_validator_links(pg_sessions):
    await check_garmin_branch_owns_term_and_validator_links(pg_sessions)


async def test_pg_tiny_day_share_has_one_witness_on_every_basis(pg_sessions):
    await check_tiny_day_share_has_one_witness_on_every_basis(pg_sessions)


@pytest.mark.parametrize(
    "scenario",
    ["physical", "physical-parent", "civil", "civil-parent", "civil-byte", "civil-byte-parent"],
)
async def test_pg_selected_summary_refusal_boundary(pg_sessions, monkeypatch, scenario):
    await check_selected_summary_refusal_boundary(pg_sessions, monkeypatch, scenario)


@pytest.mark.parametrize(
    "scenario,timezone,prepared",
    [
        ("mixed", "UTC", False),
        ("mixed", "Europe/Brussels", True),
        ("empty", "UTC", False),
        ("missing-handoff", "UTC", False),
        ("all-refused", "UTC", False),
        ("charge-only", "Europe/Brussels", True),
        ("fractional-day", "UTC", False),
        ("raw-quarantined", "Europe/Brussels", True),
        ("normalized-quarantined", "UTC", False),
        ("deleted", "Europe/Brussels", True),
        ("superseded", "UTC", False),
    ],
)
async def test_pg_selected_summary_single_delivery(
    pg_sessions, monkeypatch, scenario, timezone, prepared
):
    await check_selected_summary_single_delivery(
        pg_sessions, monkeypatch, scenario, timezone, prepared
    )


@pytest.mark.parametrize(
    "when,change",
    [
        ("before", "unchanged"),
        ("before", "grow"),
        ("before", "shrink"),
        ("before", "equal"),
        ("before", "disappear"),
        ("after", "grow"),
        ("after", "shrink"),
        ("after", "equal"),
    ],
)
async def test_pg_selected_summary_correction_boundary(pg_sessions, monkeypatch, when, change):
    await check_selected_summary_correction_boundary(pg_sessions, monkeypatch, when, change)


@pytest.mark.parametrize(
    "scenario", ["exact", "short", "conflict", "parse", "fetch", "cancel", "later-archive-read"]
)
async def test_pg_selected_summary_atomic_credit(pg_sessions, monkeypatch, scenario):
    await check_selected_summary_atomic_credit(pg_sessions, monkeypatch, scenario)


async def test_pg_selected_remote_zero_is_diagnostic_only(pg_sessions):
    await check_selected_remote_zero_is_diagnostic_only(pg_sessions)


@pytest.mark.parametrize("label", RESTING_LABELS)
async def test_pg_umay_civil_record_delivery(pg_sessions, label, caplog):
    # The migration's fileConfig() disabled the application's loggers for this test
    # (tests/conftest.py restores them afterwards); the check reads the refusal warnings.
    logging.getLogger("app.services.umay.codex_health").disabled = False
    await check_umay_civil_record_delivery(pg_sessions, ROWS[label], H, caplog)


@pytest.mark.parametrize("drift", list(DIRECT_DRIFTS))
async def test_pg_direct_replay_reads_only_paid_inputs(pg_sessions, monkeypatch, drift):
    await check_direct_replay_reads_only_paid_inputs(pg_sessions, monkeypatch, drift)


@pytest.mark.parametrize("case", WAKE_CHOICE_CASES)
async def test_pg_wake_projection_event_spends_same_window_budget(pg_sessions, monkeypatch, case):
    await check_wake_projection_event_spends_same_window_budget(pg_sessions, monkeypatch, case)


@pytest.mark.parametrize("drift", SNAPSHOT_DRIFTS)
async def test_pg_snapshot_fence_and_both_fingerprints(pg_sessions, drift):
    await check_snapshot_fence_and_both_fingerprints(pg_sessions, drift)


async def test_pg_no_unbounded_replay_or_failed_scope_leak(pg_sessions, monkeypatch):
    await check_no_unbounded_replay_or_failed_scope_leak(pg_sessions, monkeypatch)


@pytest.mark.parametrize("change", MVCC_CHANGES)
async def test_pg_snapshot_fence_mvcc_two_connections(pg_sessions, change):
    """S2.06 on real PostgreSQL MVCC: two connections and committed barriers."""
    await check_pg_snapshot_fence_mvcc(pg_sessions, change)


@pytest.mark.parametrize("case", COMPACT_CASES)
async def test_pg_compact_window_spends_once_and_streams(pg_sessions, monkeypatch, case):
    """Server cursors, JSONB bodies, typed NULL arms and native UUIDs."""
    await check_compact_window_spends_once_and_streams(pg_sessions, monkeypatch, case)


async def test_pg_replay_replaces_attachment_and_bridge(pg_sessions, monkeypatch):
    """Actual server statements: one returned body, one decode, both signature reads."""
    await check_replay_replaces_attachment_and_bridge(pg_sessions, monkeypatch)


async def test_pg_no_wire_fallback_for_any_basis(pg_sessions, monkeypatch):
    await check_no_wire_fallback_for_any_basis(pg_sessions, monkeypatch)


@pytest.mark.parametrize("consumer", NO_FALLBACK_CONSUMERS)
async def test_pg_no_wire_fallback_downstream(pg_sessions, monkeypatch, consumer):
    await check_no_wire_fallback_downstream(pg_sessions, monkeypatch, consumer)


@pytest.mark.parametrize("case", list(NEUTRALITY_CASES))
async def test_pg_admission_is_storage_and_proof_neutral(pg_sessions, case):
    """The same fixed archives against the separate native PostgreSQL parent baseline."""
    await check_admission_is_storage_and_proof_neutral(pg_sessions, case)


@pytest.mark.parametrize("fixture", list(DIRECT_WITHOUT_CELL))
async def test_pg_direct_stream_without_sealed_cell(pg_sessions, fixture):
    await check_direct_stream_without_sealed_cell(pg_sessions, fixture)


@pytest.mark.parametrize("case", APPLE_EDGE_CASES)
async def test_pg_staged_apple_sleep_widens_as_the_build(pg_sessions, case):
    await check_staged_apple_sleep_widens_as_the_build(pg_sessions, case)


@pytest.mark.parametrize("scenario", COLLISION_CASES)
async def test_pg_device_collision_and_span_votes_require_members(pg_sessions, scenario):
    await check_device_collision_and_span_votes_require_members(pg_sessions, scenario)


@pytest.mark.parametrize("case", COMPACT_COUNT_CASES)
async def test_pg_compact_counts_members_not_diagnostics_or_links(pg_sessions, case):
    await check_compact_counts_members_not_diagnostics_or_links(pg_sessions, case)


@pytest.mark.parametrize("case", SELECTED_PROOF_CASES)
async def test_pg_selected_steps_prove_all_links_and_own_overlap(pg_sessions, case):
    await check_selected_steps_prove_all_links_and_own_overlap(pg_sessions, case)


@pytest.mark.parametrize("case", SLEEP_RECOVERY_CASES)
async def test_pg_selected_sleep_recovers_projected_subset_at_65(pg_sessions, case):
    await check_selected_sleep_recovers_projected_subset_at_65(pg_sessions, case)


@pytest.mark.parametrize("case", SUPPORT_CASES)
async def test_pg_selected_support_ignores_only_unprojected_overlap(pg_sessions, case):
    await check_selected_support_ignores_only_unprojected_overlap(pg_sessions, case)


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("family", ["steps", "sleep"])
async def test_pg_third_diagnostic_method_is_never_mixed(pg_sessions, family, mixed):
    await check_diagnostic_method_cannot_veto_interval(pg_sessions, family, mixed, third=True)


async def test_pg_method_conflict_uses_exact_operands(pg_sessions):
    """S1.09: 60.00000000000000001 and 60.00000000000000002 under one method conflict on
    their exact operands (two displayed 60s, null); the other method's 57 stands alone."""
    from test_daily_validity_consumers import check_exact_method_conflict

    await check_exact_method_conflict(pg_sessions)


async def test_pg_five_day_trend_comparison_and_coverage(pg_sessions):
    await check_five_day_trend_comparison_and_coverage(pg_sessions)


# E1 closing round: one publication gate (twins of tests/test_daily_publication.py).


@pytest.mark.parametrize("case", ["intact", "dummy-route", "bypass-sink", "bypass-daily"])
async def test_pg_daily_publication_routes(pg_sessions, monkeypatch, case):
    await publication.check_daily_publication_routes(pg_sessions, monkeypatch, case)


async def test_pg_incomplete_handoff_reaches_no_route(pg_sessions, monkeypatch):
    await publication.check_incomplete_handoff_reaches_no_route(pg_sessions, monkeypatch)


@pytest.mark.parametrize("case", publication.OCCURRENCE_CASES)
async def test_pg_requested_occurrences(pg_sessions, case):
    await publication.check_requested_occurrences(pg_sessions, case)


@pytest.mark.parametrize("case", ["night", "below-night"])
async def test_pg_scoped_sleep_spend(pg_sessions, monkeypatch, case):
    await publication.check_scoped_sleep_spend(pg_sessions, monkeypatch, case)


@pytest.mark.parametrize("case", publication.SEAL_CASES)
async def test_pg_seal_is_complete_both_ways(pg_sessions, monkeypatch, case):
    await publication.check_seal_is_complete_both_ways(pg_sessions, monkeypatch, case)


@pytest.mark.parametrize("case", publication.DEMO_CASES)
async def test_pg_demo_sealed_night(pg_sessions, case):
    await publication.check_demo_sealed_night(pg_sessions, case)


@pytest.mark.parametrize("case", publication.RIVAL_CASES)
async def test_pg_paid_rival_projection(pg_sessions, monkeypatch, case):
    await publication.check_paid_rival_projection(pg_sessions, monkeypatch, case)


@pytest.mark.parametrize("case", ["empty", "nulled"])
async def test_pg_null_winner_is_an_issue(pg_sessions, case):
    await publication.check_null_winner_is_an_issue(pg_sessions, case)


@pytest.mark.parametrize("case", ["intact", "cleared"])
async def test_pg_display_requires_row_links(pg_sessions, monkeypatch, case):
    await publication.check_display_requires_row_links(pg_sessions, monkeypatch, case)


@pytest.mark.parametrize("case", ["veto", "support"])
async def test_pg_interval_method_support(pg_sessions, case):
    await publication.check_interval_method_support(pg_sessions, case)


async def test_pg_one_sleep_transfer(pg_sessions, monkeypatch):
    await publication.check_one_sleep_transfer(pg_sessions, monkeypatch)


async def test_pg_baseline_without_timeline(pg_sessions, monkeypatch):
    await publication.check_baseline_without_timeline(pg_sessions, monkeypatch)


@pytest.mark.parametrize("case", publication.INTRADAY_CASES)
async def test_pg_intraday_slice_required(pg_sessions, case):
    await publication.check_intraday_slice_required(pg_sessions, case)


@pytest.mark.parametrize("surface", publication.ISOLATION_SURFACES)
async def test_pg_public_snapshot_isolation(pg_sessions, surface):
    await publication.check_pg_public_snapshot_isolation(pg_sessions, surface)


@pytest.mark.parametrize("case", publication.MASK_CASES)
async def test_pg_transfer_mask_carries_described_facts(pg_sessions, monkeypatch, case):
    await publication.check_transfer_mask_carries_described_facts(pg_sessions, monkeypatch, case)


@pytest.mark.parametrize("case", publication.CURSOR_CASES)
async def test_pg_narrowed_relationship_cursor_expires_on_an_unselected_input(pg_sessions, case):
    await publication.check_narrowed_relationship_cursor_expires_on_an_unselected_input(
        pg_sessions, case
    )


@pytest.mark.parametrize("case", ["intact", "reversed"])
async def test_pg_card_order_is_a_claim(pg_sessions, case):
    await publication.check_card_order_is_a_claim(pg_sessions, case)


@pytest.mark.parametrize("case", publication.TRANSFER_CASES)
async def test_pg_daily_transfer_is_bijective(pg_sessions, case):
    await publication.check_daily_transfer_is_bijective(pg_sessions, case)


@pytest.mark.parametrize("case", publication.HANDOFF_CASES)
async def test_pg_daily_transfer_handoffs(pg_sessions, case):
    await publication.check_daily_transfer_handoffs(pg_sessions, case)


@pytest.mark.parametrize("case", publication.MASK_CASES)
async def test_pg_staged_mask_carries_described_facts(pg_sessions, monkeypatch, case):
    await publication.check_staged_mask_carries_described_facts(pg_sessions, monkeypatch, case)


@pytest.mark.parametrize("case", publication.EDGE_CASES)
async def test_pg_batch_edge(pg_sessions, case):
    await publication.check_batch_edge(pg_sessions, case)


async def test_pg_over_budget_day(pg_sessions):
    await publication.check_over_budget_day(pg_sessions)


async def test_pg_batch_release(pg_sessions):
    await publication.check_batch_release(pg_sessions)


@pytest.mark.parametrize("case", publication.REFUSED_SURFACE_CASES)
async def test_pg_refused_surface_says_budget(pg_sessions, monkeypatch, case):
    await publication.check_refused_surface_says_budget(pg_sessions, monkeypatch, case)


@pytest.mark.parametrize("case", publication.STORED_CARD_CASES)
async def test_pg_stored_card_is_not_authority(pg_sessions, case):
    await publication.check_stored_card_is_not_authority(pg_sessions, case)


@pytest.mark.parametrize("case", publication.ROLLBACK_CASES)
async def test_pg_rollback_day_agrees_with_live(pg_sessions, case):
    await publication.check_rollback_day_agrees_with_live(pg_sessions, case)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(case, marks=pytest.mark.xfail(strict=True, reason="B1, open"))
        if case in publication.ACCOUNTING_OPEN
        else case
        for case in publication.ACCOUNTING_CASES
    ],
)
async def test_pg_stored_accounting_certifies_nothing(pg_sessions, case):
    await publication.check_stored_accounting_certifies_nothing(pg_sessions, case)


@pytest.mark.parametrize("case", publication.SECOND_BATCH_CASES)
async def test_pg_second_batch_occurrence_is_proven(pg_sessions, monkeypatch, case):
    await publication.check_second_batch_occurrence_is_proven(pg_sessions, monkeypatch, case)


@pytest.mark.parametrize("case", publication.PLANNING_CASES)
async def test_pg_planning_on_damaged_accounting(pg_sessions, case):
    await publication.check_planning_on_damaged_accounting(pg_sessions, case)


async def test_pg_choice_on_over_limit_night(pg_sessions):
    await publication.check_choice_on_over_limit_night(pg_sessions)


@pytest.mark.parametrize("case", publication.COHERENT_CASES)
@pytest.mark.xfail(strict=True, reason="C1: a self-consistent stored card; known limit, no seal")
async def test_pg_coherent_stored_card(pg_sessions, monkeypatch, case):
    await publication.check_coherent_stored_card(pg_sessions, monkeypatch, case)


@pytest.mark.parametrize("case", publication.MALFORMED_CASES)
async def test_pg_malformed_card_shape(pg_sessions, case):
    await publication.check_malformed_card_shape(pg_sessions, case)
