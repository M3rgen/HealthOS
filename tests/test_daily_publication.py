"""Closing round of unit E1: nothing reaches the wire except through the seal."""

import pytest
from support.daily_publication import (
    ACCOUNTING_CASES,
    ACCOUNTING_OPEN,
    COHERENT_CASES,
    CURSOR_CASES,
    DEMO_CASES,
    EDGE_CASES,
    HANDOFF_CASES,
    INTRADAY_CASES,
    ISOLATION_SURFACES,
    MALFORMED_CASES,
    MASK_CASES,
    OCCURRENCE_CASES,
    PLANNING_CASES,
    REFUSED_SURFACE_CASES,
    RIVAL_CASES,
    ROLLBACK_CASES,
    SEAL_CASES,
    SECOND_BATCH_CASES,
    STORED_CARD_CASES,
    TRANSFER_CASES,
    check_baseline_without_timeline,
    check_batch_edge,
    check_batch_release,
    check_card_order_is_a_claim,
    check_choice_on_over_limit_night,
    check_coherent_stored_card,
    check_daily_publication_routes,
    check_daily_transfer_handoffs,
    check_daily_transfer_is_bijective,
    check_demo_sealed_night,
    check_display_requires_row_links,
    check_incomplete_handoff_reaches_no_route,
    check_interval_method_support,
    check_intraday_slice_required,
    check_malformed_card_shape,
    check_narrowed_relationship_cursor_expires_on_an_unselected_input,
    check_null_winner_is_an_issue,
    check_one_sleep_transfer,
    check_over_budget_day,
    check_paid_rival_projection,
    check_planning_on_damaged_accounting,
    check_public_snapshot_order,
    check_refused_metric_without_winner_keeps_parent_bytes,
    check_refused_surface_says_budget,
    check_requested_occurrences,
    check_rollback_day_agrees_with_live,
    check_scoped_sleep_spend,
    check_seal_is_complete_both_ways,
    check_second_batch_occurrence_is_proven,
    check_staged_mask_carries_described_facts,
    check_stored_accounting_certifies_nothing,
    check_stored_card_is_not_authority,
    check_transfer_mask_carries_described_facts,
)


@pytest.mark.parametrize("case", ["intact", "dummy-route", "bypass-sink", "bypass-daily"])
async def test_daily_publication_routes(sessions, monkeypatch, case):
    await check_daily_publication_routes(sessions, monkeypatch, case)


async def test_incomplete_handoff_reaches_no_route(sessions, monkeypatch):
    await check_incomplete_handoff_reaches_no_route(sessions, monkeypatch)


@pytest.mark.parametrize("case", OCCURRENCE_CASES)
async def test_requested_occurrences(sessions, case):
    await check_requested_occurrences(sessions, case)


@pytest.mark.parametrize("case", ["night", "below-night"])
async def test_scoped_sleep_spend(sessions, monkeypatch, case):
    await check_scoped_sleep_spend(sessions, monkeypatch, case)


@pytest.mark.parametrize("case", SEAL_CASES)
async def test_seal_is_complete_both_ways(sessions, monkeypatch, case):
    await check_seal_is_complete_both_ways(sessions, monkeypatch, case)


@pytest.mark.parametrize("case", DEMO_CASES)
async def test_demo_sealed_night(sessions, case):
    await check_demo_sealed_night(sessions, case)


@pytest.mark.parametrize("case", RIVAL_CASES)
async def test_paid_rival_projection(sessions, monkeypatch, case):
    await check_paid_rival_projection(sessions, monkeypatch, case)


@pytest.mark.parametrize("case", ["empty", "nulled"])
async def test_null_winner_is_an_issue(sessions, case):
    await check_null_winner_is_an_issue(sessions, case)


@pytest.mark.parametrize("case", ["intact", "cleared"])
async def test_display_requires_row_links(sessions, monkeypatch, case):
    await check_display_requires_row_links(sessions, monkeypatch, case)


@pytest.mark.parametrize("case", ["veto", "support"])
async def test_interval_method_support(sessions, case):
    await check_interval_method_support(sessions, case)


async def test_one_sleep_transfer(sessions, monkeypatch):
    await check_one_sleep_transfer(sessions, monkeypatch)


async def test_baseline_without_timeline(sessions, monkeypatch):
    await check_baseline_without_timeline(sessions, monkeypatch)


@pytest.mark.parametrize("case", INTRADAY_CASES)
async def test_intraday_slice_required(sessions, case):
    await check_intraday_slice_required(sessions, case)


@pytest.mark.parametrize("surface", ISOLATION_SURFACES)
async def test_public_snapshot_order(sessions, surface):
    await check_public_snapshot_order(sessions, surface)


@pytest.mark.parametrize("case", MASK_CASES)
async def test_transfer_mask_carries_described_facts(sessions, monkeypatch, case):
    await check_transfer_mask_carries_described_facts(sessions, monkeypatch, case)


async def test_refused_metric_without_winner_keeps_parent_bytes(sessions):
    await check_refused_metric_without_winner_keeps_parent_bytes(sessions)


@pytest.mark.parametrize("case", CURSOR_CASES)
async def test_narrowed_relationship_cursor_expires_on_an_unselected_input(sessions, case):
    await check_narrowed_relationship_cursor_expires_on_an_unselected_input(sessions, case)


@pytest.mark.parametrize("case", ["intact", "reversed"])
async def test_card_order_is_a_claim(sessions, case):
    await check_card_order_is_a_claim(sessions, case)


@pytest.mark.parametrize("case", TRANSFER_CASES)
async def test_daily_transfer_is_bijective(sessions, case):
    await check_daily_transfer_is_bijective(sessions, case)


@pytest.mark.parametrize("case", HANDOFF_CASES)
async def test_daily_transfer_handoffs(sessions, case):
    await check_daily_transfer_handoffs(sessions, case)


@pytest.mark.parametrize("case", MASK_CASES)
async def test_staged_mask_carries_described_facts(sessions, monkeypatch, case):
    await check_staged_mask_carries_described_facts(sessions, monkeypatch, case)


@pytest.mark.parametrize("case", EDGE_CASES)
async def test_batch_edge(sessions, case):
    await check_batch_edge(sessions, case)


async def test_over_budget_day(sessions):
    await check_over_budget_day(sessions)


async def test_batch_release(sessions):
    await check_batch_release(sessions)


@pytest.mark.parametrize("case", REFUSED_SURFACE_CASES)
async def test_refused_surface_says_budget(sessions, monkeypatch, case):
    await check_refused_surface_says_budget(sessions, monkeypatch, case)


@pytest.mark.parametrize("case", STORED_CARD_CASES)
async def test_stored_card_is_not_authority(sessions, case):
    await check_stored_card_is_not_authority(sessions, case)


@pytest.mark.parametrize("case", ROLLBACK_CASES)
async def test_rollback_day_agrees_with_live(sessions, case):
    await check_rollback_day_agrees_with_live(sessions, case)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(case, marks=pytest.mark.xfail(strict=True, reason="B1, open"))
        if case in ACCOUNTING_OPEN
        else case
        for case in ACCOUNTING_CASES
    ],
)
async def test_stored_accounting_certifies_nothing(sessions, case):
    await check_stored_accounting_certifies_nothing(sessions, case)


@pytest.mark.parametrize("case", SECOND_BATCH_CASES)
async def test_second_batch_occurrence_is_proven(sessions, monkeypatch, case):
    await check_second_batch_occurrence_is_proven(sessions, monkeypatch, case)


@pytest.mark.parametrize("case", PLANNING_CASES)
async def test_planning_on_damaged_accounting(sessions, case):
    await check_planning_on_damaged_accounting(sessions, case)


async def test_choice_on_over_limit_night(sessions):
    await check_choice_on_over_limit_night(sessions)


@pytest.mark.parametrize("case", COHERENT_CASES)
@pytest.mark.xfail(strict=True, reason="C1: a self-consistent stored card; known limit, no seal")
async def test_coherent_stored_card(sessions, monkeypatch, case):
    await check_coherent_stored_card(sessions, monkeypatch, case)


@pytest.mark.parametrize("case", MALFORMED_CASES)
async def test_malformed_card_shape(sessions, case):
    await check_malformed_card_shape(sessions, case)
