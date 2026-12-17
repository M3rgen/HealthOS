"""Occurrence authority and bounded replay over prepared daily windows."""

import pytest
from support.daily_admission import (
    APPLE_EDGE_CASES,
    COMPACT_CASES,
    DIRECT_DRIFTS,
    REPLAY_SCANS,
    REPLAY_SCENARIOS,
    SNAPSHOT_DRIFTS,
    WAKE_CHOICE_CASES,
    check_compact_window_spends_once_and_streams,
    check_default_obeys_window_union_with_stale_projection_keys,
    check_default_reads_scopes_before_payload,
    check_default_reads_scopes_before_payload_public,
    check_direct_replay_reads_only_paid_inputs,
    check_fourteen_day_replay_decodes_once,
    check_no_driver_json_or_extra_attachment_query,
    check_no_unbounded_replay_or_failed_scope_leak,
    check_paid_replay_matches_native_build,
    check_paid_summary_rank_shares_selected_order,
    check_snapshot_fence_and_both_fingerprints,
    check_staged_apple_sleep_widens_as_the_build,
    check_wake_projection_event_spends_same_window_budget,
    check_window_exact_credit_and_one_short,
)


@pytest.mark.parametrize("batch_size", [1, 256])
async def test_paid_summary_rank_shares_selected_order(sessions, monkeypatch, batch_size):
    await check_paid_summary_rank_shares_selected_order(sessions, monkeypatch, batch_size)


async def test_fourteen_day_replay_decodes_once(sessions, monkeypatch):
    await check_fourteen_day_replay_decodes_once(sessions, monkeypatch)


@pytest.mark.parametrize("scan", REPLAY_SCANS)
@pytest.mark.parametrize("scenario", list(REPLAY_SCENARIOS))
async def test_paid_replay_matches_native_build(sessions, scenario, scan):
    await check_paid_replay_matches_native_build(sessions, scenario, scan)


@pytest.mark.parametrize("seam", ["internal", "public"])
async def test_default_reads_scopes_before_payload(sessions, monkeypatch, seam):
    if seam == "public":
        await check_default_reads_scopes_before_payload_public(sessions, monkeypatch)
    else:
        await check_default_reads_scopes_before_payload(sessions)


@pytest.mark.parametrize("seam", ["internal", "public"])
async def test_default_obeys_window_union_with_stale_projection_keys(sessions, monkeypatch, seam):
    await check_default_obeys_window_union_with_stale_projection_keys(
        sessions, monkeypatch, public=seam == "public"
    )


async def test_window_exact_credit_and_one_short(sessions, monkeypatch):
    await check_window_exact_credit_and_one_short(sessions, monkeypatch)


async def test_no_driver_json_or_extra_attachment_query(sessions, monkeypatch):
    await check_no_driver_json_or_extra_attachment_query(sessions, monkeypatch)


@pytest.mark.parametrize("drift", list(DIRECT_DRIFTS))
async def test_direct_replay_reads_only_paid_inputs(sessions, monkeypatch, drift):
    await check_direct_replay_reads_only_paid_inputs(sessions, monkeypatch, drift)


@pytest.mark.parametrize("case", WAKE_CHOICE_CASES)
async def test_wake_projection_event_spends_same_window_budget(sessions, monkeypatch, case):
    await check_wake_projection_event_spends_same_window_budget(sessions, monkeypatch, case)


@pytest.mark.parametrize("drift", SNAPSHOT_DRIFTS)
async def test_snapshot_fence_and_both_fingerprints(sessions, drift):
    await check_snapshot_fence_and_both_fingerprints(sessions, drift)


async def test_no_unbounded_replay_or_failed_scope_leak(sessions, monkeypatch):
    await check_no_unbounded_replay_or_failed_scope_leak(sessions, monkeypatch)


@pytest.mark.parametrize("case", COMPACT_CASES)
async def test_compact_window_spends_once_and_streams(sessions, monkeypatch, case):
    await check_compact_window_spends_once_and_streams(sessions, monkeypatch, case)


@pytest.mark.parametrize("case", APPLE_EDGE_CASES)
async def test_staged_apple_sleep_widens_as_the_build(sessions, case):
    await check_staged_apple_sleep_widens_as_the_build(sessions, case)
