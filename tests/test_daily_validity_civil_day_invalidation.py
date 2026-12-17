"""Warm-versus-fresh selected-day vectors for the civil summary invalidation handoff.

Invalidation applies to every registered selection and timezone. The two
selection keys used here are a sample. The checks live in support.civil_day_invalidation
and run on both engines (tests/integration/test_pg_daily_validity_civil_day_invalidation.py).
"""

import pytest
from support.civil_day_invalidation import (
    CivilOracle,
    check_canonical_civil_expiry,
    check_correction_expires_old_and_new_civil_days,
    check_cross_midnight_eligibility_and_sighting_withdrawal,
    check_cross_midnight_identity_eligibility,
    check_equal_fingerprint_links_ignore_device_decisions,
    check_identity_endpoints_on_distinct_civil_days,
    check_late_cross_midnight_insert,
    check_normalized_quarantine_membership,
    check_physical_day_move_keeps_civil_day,
    check_reactivated_holder_hides_point_on_another_civil_day,
    check_rejected_remote_zero_expires_input_accounting,
    check_remote_same_key_replacement,
    check_resighting_same_civil_day_rival,
    check_sighting_withdrawal_and_byte_tie,
    check_unchanged_sightings_expire_nothing,
)


@pytest.fixture
def oracle(sessions):
    return CivilOracle(sessions)


@pytest.mark.parametrize("hours", [1, 24])
@pytest.mark.parametrize("write", ["insert-sighting", "raw-last-seen", "update-sighting"])
async def test_resighting_same_civil_day_rival(sessions, oracle, hours, write):
    await check_resighting_same_civil_day_rival(sessions, oracle, hours, write)


@pytest.mark.parametrize(
    "write",
    [
        "quarantine",
        "release",
        "normalized-quarantine",
        "normalized-release",
        "source-delete",
        "source-revive",
        "remove-sighting",
    ],
)
async def test_cross_midnight_eligibility_and_sighting_withdrawal(sessions, oracle, write):
    await check_cross_midnight_eligibility_and_sighting_withdrawal(sessions, oracle, write)


async def test_late_cross_midnight_insert(sessions, oracle, clock):
    await check_late_cross_midnight_insert(sessions, oracle, clock)


@pytest.mark.parametrize("write", ["supersession", "join-devices", "split-devices"])
async def test_cross_midnight_identity_eligibility(sessions, oracle, write):
    await check_cross_midnight_identity_eligibility(sessions, oracle, write)


async def test_correction_expires_old_and_new_civil_days(sessions, oracle):
    await check_correction_expires_old_and_new_civil_days(sessions, oracle)


async def test_rejected_remote_zero_expires_input_accounting(sessions, oracle):
    await check_rejected_remote_zero_expires_input_accounting(sessions, oracle)


@pytest.mark.parametrize(
    "change,before,after",
    [
        ("rejected-correction", 61, None),
        ("payload-only", 61, 62),
        ("platform", 61, 59),
        ("valid-to-invalid", 61, None),
        ("invalid-to-valid", None, 61),
    ],
)
async def test_remote_same_key_replacement(sessions, oracle, change, before, after):
    await check_remote_same_key_replacement(sessions, oracle, change, before, after)


async def test_physical_day_move_keeps_civil_day(sessions, oracle, monkeypatch):
    await check_physical_day_move_keeps_civil_day(sessions, oracle, monkeypatch)


@pytest.mark.parametrize("change", ["backwards", "reassign"])
async def test_sighting_withdrawal_and_byte_tie(sessions, oracle, change):
    await check_sighting_withdrawal_and_byte_tie(sessions, oracle, change)


@pytest.mark.parametrize("change", ["insert", "delete", "key-move"])
async def test_normalized_quarantine_membership(sessions, oracle, change):
    await check_normalized_quarantine_membership(sessions, oracle, change)


@pytest.mark.parametrize(
    "change",
    ["link", "join-left", "join-right", "split-left", "split-right", "delete", "quarantine"],
)
async def test_identity_endpoints_on_distinct_civil_days(sessions, oracle, change):
    await check_identity_endpoints_on_distinct_civil_days(sessions, oracle, change)


@pytest.mark.parametrize("change", ["source-revive", "raw-release"])
async def test_reactivated_holder_hides_point_on_another_civil_day(sessions, oracle, change):
    await check_reactivated_holder_hides_point_on_another_civil_day(sessions, oracle, change)


@pytest.mark.parametrize("write", ["late-insert", "civil-move", "holder-quarantine"])
async def test_canonical_civil_expiry(sessions, write):
    await check_canonical_civil_expiry(sessions, write)


async def test_equal_fingerprint_links_ignore_device_decisions(sessions, oracle):
    await check_equal_fingerprint_links_ignore_device_decisions(sessions, oracle)


async def test_unchanged_sightings_expire_nothing(sessions, oracle):
    await check_unchanged_sightings_expire_nothing(sessions, oracle)
