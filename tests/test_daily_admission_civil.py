"""Civil-day handoffs across canonical, signature and coverage reads."""

import pytest
from support.daily_admission import (
    F1_SIGNATURE_READS,
    check_civil_coverage_record_ceiling,
    check_civil_key_agrees_for_current_alias_and_version,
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
    check_selected_remote_zero_is_diagnostic_only,
    check_selected_summary_atomic_credit,
    check_selected_summary_correction_boundary,
    check_selected_summary_refusal_boundary,
    check_selected_summary_single_delivery,
)
from test_daily_validity_civil_day import civil_sessions as civil_sessions


@pytest.mark.parametrize("hours", [0, 24, 72, 240, None])
@pytest.mark.parametrize("timezone", ["UTC", "Europe/Brussels"])
async def test_f1_preflight_build_and_replay_use_one_day(sessions, monkeypatch, hours, timezone):
    await check_f1_preflight_build_and_replay_use_one_day(sessions, monkeypatch, hours, timezone)


@pytest.mark.parametrize("hours", [240, None])
async def test_f1_distant_id_reaches_both_fingerprints_and_device(sessions, hours):
    await check_f1_distant_id_reaches_both_fingerprints_and_device(sessions, hours)


async def test_f1_coverage_union_and_guard(sessions, monkeypatch):
    await check_f1_coverage_union_and_guard(sessions, monkeypatch)


@pytest.mark.parametrize("scenario", ["same", "crossed", "missing"])
async def test_f1_history_follows_version_edges(sessions, scenario):
    await check_f1_history_follows_version_edges(sessions, scenario)


@pytest.mark.parametrize("hours", [24, None])
async def test_f1_package_range_contains_only_represented_civil_edges(sessions, hours):
    await check_f1_package_range_contains_only_represented_civil_edges(sessions, hours)


async def test_f1_supersession_quarantine_and_history_bytes(sessions):
    await check_f1_quarantine_dates_and_bytes(sessions)
    await check_f1_supersession_dates(sessions)


@pytest.mark.parametrize(
    "hours,timezone",
    [(0, "UTC"), (24, "Europe/Brussels"), (72, "UTC"), (240, "Europe/Brussels"), (None, "UTC")],
)
async def test_f1_civil_consumer_crossing(sessions, monkeypatch, hours, timezone):
    await check_f1_civil_consumer_crossing(sessions, monkeypatch, hours, timezone)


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
async def test_civil_key_agrees_for_current_alias_and_version(sessions, spelling, expected):
    await check_civil_key_agrees_for_current_alias_and_version(sessions, spelling, expected)


@pytest.mark.parametrize("read", F1_SIGNATURE_READS)
async def test_f1_both_signature_reads_use_same_ids(sessions, monkeypatch, read):
    await check_f1_both_signature_reads_use_same_ids(sessions, monkeypatch, read)


@pytest.mark.timeout(300)
async def test_civil_coverage_record_ceiling(sessions, monkeypatch):
    await check_civil_coverage_record_ceiling(sessions, monkeypatch)


async def test_f1_two_day_credit_uses_one_identity(sessions, monkeypatch):
    await check_f1_two_day_credit_uses_one_identity(sessions, monkeypatch)


@pytest.mark.parametrize(
    "scenario",
    ["physical", "physical-parent", "civil", "civil-parent", "civil-byte", "civil-byte-parent"],
)
async def test_selected_summary_refusal_boundary(sessions, monkeypatch, scenario):
    await check_selected_summary_refusal_boundary(sessions, monkeypatch, scenario)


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
async def test_selected_summary_single_delivery(
    sessions, monkeypatch, scenario, timezone, prepared
):
    await check_selected_summary_single_delivery(
        sessions, monkeypatch, scenario, timezone, prepared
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
async def test_selected_summary_correction_boundary(civil_sessions, monkeypatch, when, change):
    _, sessions = civil_sessions
    await check_selected_summary_correction_boundary(sessions, monkeypatch, when, change)


@pytest.mark.parametrize(
    "scenario", ["exact", "short", "conflict", "parse", "fetch", "cancel", "later-archive-read"]
)
async def test_selected_summary_atomic_credit(sessions, monkeypatch, scenario):
    await check_selected_summary_atomic_credit(sessions, monkeypatch, scenario)


async def test_selected_remote_zero_is_diagnostic_only(sessions):
    await check_selected_remote_zero_is_diagnostic_only(sessions)
