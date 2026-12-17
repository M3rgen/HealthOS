"""Verify location closure and daily metadata on a real export snapshot."""

import pytest
from test_package_daily import assert_apple_and_policy, assert_midnight_rollback
from test_package_export import CONFIGURED_DB, set_export_bind_password
from test_package_export import export_settings as export_settings
from test_package_options import (
    assert_location_option,
    assert_projection_and_switch_accounting,
    assert_retained_garmin_positions,
    assert_webhook_location_accounting,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def fixed_export_bind_password(pg_sessions, monkeypatch):
    set_export_bind_password(pg_sessions, monkeypatch, CONFIGURED_DB)


async def test_location_omissions_keep_postgresql_receipts_and_observations(pg_sessions):
    await assert_location_option(pg_sessions)


async def test_daily_checks_use_postgresql_snapshot_and_selected_apple(pg_sessions, monkeypatch):
    await assert_apple_and_policy(pg_sessions, monkeypatch)


async def test_midnight_rollback_matches_postgresql_csv(pg_sessions):
    await assert_midnight_rollback(pg_sessions)


async def test_postgresql_counts_positions_in_both_garmin_copies(pg_sessions):
    await assert_retained_garmin_positions(pg_sessions)


async def test_postgresql_closes_plugin_references_and_accounts_for_switches(pg_sessions):
    await assert_projection_and_switch_accounting(pg_sessions)


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("omit", [True, False])
async def test_postgresql_webhook_rows_stay_linked(pg_sessions, derived, omit):
    await assert_webhook_location_accounting(pg_sessions, derived=derived, omit=omit)
