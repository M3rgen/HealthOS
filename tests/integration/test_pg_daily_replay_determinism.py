"""Run the same archive and byte assertions in independent migrated PostgreSQL schemas."""

import pytest
from support.pg_backend import postgres_sessions, template_database
from test_daily_replay_determinism import (
    CASES,
    check_demo_distinct_order,
    check_resighted_summary_expires_a_narrowed_cursor_once,
    replay_reference,
    run_replay,
    same,
    sealed_owner_image,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("pg_server")]


@pytest.fixture(scope="session")
def pg_replay_reference(pg_server, tmp_path_factory):
    # The production guards qualify public explicitly. Each child clones the migrated
    # template into its own disposable database and uses that database's public schema.
    template = template_database()
    return template, replay_reference(tmp_path_factory.mktemp("pg-replay-reference"), template)


@pytest.mark.timeout(300)
@pytest.mark.parametrize(("options", "seed"), CASES)
def test_pg_daily_replay_bytes_by_rank_scan_seed(
    options, seed, tmp_path, pg_replay_reference, record_property
):
    template, reference = pg_replay_reference
    receipt = run_replay(options, seed, tmp_path, reference(options.fixture), template=template)
    # The controller requires one receipt per passed item, with the heap pair where due.
    record_property("e3_pg", receipt)


@pytest.mark.parametrize("reverse", (False, True))
async def test_pg_demo_distinct_sessions_keep_logical_order(pg_sessions, reverse):
    await check_demo_distinct_order(pg_sessions, reverse)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("fixture", ("ties", "primaries", "mixture"))
async def test_pg_sealed_owners_follow_logical_provenance(fixture):
    """The same raw data in three migrated clones, forward, reverse UUID rank and reverse load:
    the resolved sealed owners are identical."""
    images = {}
    for reverse_rank, reverse_load in ((False, False), (True, False), (False, True)):
        async with postgres_sessions() as sessions:
            images[reverse_rank, reverse_load] = await sealed_owner_image(
                sessions, fixture, reverse_rank, reverse_load
            )
    assert images[False, False], "no sealed book observed"
    same(images[False, False], images[True, False], f"{fixture} sealed owners, reverse rank")
    same(images[False, False], images[False, True], f"{fixture} sealed owners, reverse load")


async def test_pg_resighted_summary_expires_a_narrowed_cursor_once(pg_sessions):
    await check_resighted_summary_expires_a_narrowed_cursor_once(pg_sessions)
