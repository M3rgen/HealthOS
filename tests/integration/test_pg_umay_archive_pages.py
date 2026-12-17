"""PostgreSQL release gates for the bounded archive tool against migrated storage."""

import hashlib
from datetime import timedelta

import pytest
import test_umay_archive_pages as bounded
from sqlalchemy import event, text
from sqlalchemy.util.concurrency import await_only
from test_umay_archive_pages import (
    EXTRA,
    add_rows,
    archive_row,
    assert_refusal,
    canonical,
    check_ambiguous_energy_quarantine,
    check_cross_channel_exercise_quarantine,
    check_direct_garmin_quarantine,
    check_fit_extraction_quarantine,
    check_fit_projection_ownership,
    check_fit_scalar_ownership,
    check_scalar_interval_quarantine,
    check_supersession_availability,
    check_vo2_projection_ownership,
    dated,
    read,
    read_chunks,
    witness,
)

from app.core.providers import FIT, GARMIN
from app.models.state import RawHealthData

# The gate's PostgreSQL has JIT on (production turns it off, app/db/engine.py); the membership
# subqueries then take about a minute per case, so these tests get room.
pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def test_pg_archive_fit_extraction_quarantine(pg_sessions):
    await check_fit_extraction_quarantine(pg_sessions, manufacturer=1)


async def test_pg_archive_exact_type_keeps_scalar_quarantine(pg_sessions):
    await check_scalar_interval_quarantine(pg_sessions)


async def test_pg_archive_last_available_supersession_holder(pg_sessions):
    await check_supersession_availability(pg_sessions)


async def test_pg_archive_quarantine_keeps_same_key_siblings(pg_sessions):
    await check_vo2_projection_ownership(pg_sessions)
    await check_fit_projection_ownership(pg_sessions)


async def test_pg_archive_ambiguous_energy_quarantine_withholds_both_native_types(pg_sessions):
    await check_ambiguous_energy_quarantine(pg_sessions)


@pytest.mark.parametrize("scalar", [False, True], ids=["dedicated", "scalar"])
@pytest.mark.parametrize("fit_first", [True, False], ids=["fit-first", "google-first"])
async def test_pg_archive_quarantined_cross_channel_exercise_withholds_both(
    pg_sessions, scalar, fit_first
):
    await check_cross_channel_exercise_quarantine(pg_sessions, scalar, fit_first)


@pytest.mark.parametrize("kind", ["activities", "spo2"])
@pytest.mark.parametrize("shared_first", [False, True])
async def test_pg_archive_direct_garmin_quarantine_keeps_bounded_record(
    pg_sessions, kind, shared_first
):
    await check_direct_garmin_quarantine(pg_sessions, kind, shared_first=shared_first)


async def test_pg_archive_fit_scalar_quarantine_expires_cursors(pg_sessions):
    await check_fit_scalar_ownership(pg_sessions, FIT, large=True)


async def test_pg_archive_garmin_fit_scalar_quarantine_expires_cursors(pg_sessions):
    await check_fit_scalar_ownership(pg_sessions, GARMIN, large=True)


async def test_pg_archive_chunks_match_canonical_bytes(pg_sessions):
    payload = {
        "long": '€𐐷"\\\n\t' * 14_000,
        "zero": 0,
        "mixed": [None, False, -42, 0.125, 1.25e-23, 1024.5, {"é": "value", "aa": "first"}],
    }
    giant_string = "€𐐷\x1f" * 11_000
    rows = (archive_row(1, payload), archive_row(2, giant_string))
    await add_rows(pg_sessions, *rows)
    request = dated(data_type=EXTRA)
    page = await read(pg_sessions, request)
    for descriptor, row, original in zip(
        page["records"], rows, (payload, giant_string), strict=True
    ):
        assert descriptor["representation"] == "json_descriptor"
        assert descriptor["evidence_id"] == witness(row)
        assert await read_chunks(pg_sessions, request, descriptor) == canonical(original)

    raw = bounded.direct_garmin(90, "steps", str(bounded.DAY), payload)
    orchard = bounded.direct_apple(90, payload, type="synthetic-large-passthrough")
    await add_rows(pg_sessions, raw, orchard)
    for provider, stored in (("garmin", raw), ("apple", orchard)):
        request = dated(provider=provider)
        (descriptor,) = (await read(pg_sessions, request))["records"]
        assert descriptor["evidence_id"] == bounded.direct_witness(provider, stored)
        assert await read_chunks(pg_sessions, request, descriptor) == canonical(payload)


async def test_pg_archive_page_is_one_snapshot_and_next_cursor_is_stale(pg_sessions):
    original = [archive_row(i, {"sample": i}) for i in (1, 2, 3)]
    await add_rows(pg_sessions, *original)
    replacement = archive_row(1, {"sample": 10})

    async def correct_first_row():
        async with pg_sessions.begin() as writer:
            row = await writer.get(RawHealthData, original[0].id)
            row.raw_json = replacement.raw_json
            row.payload_hash = replacement.payload_hash

    engine = pg_sessions.kw["bind"].sync_engine
    intervened = False

    @event.listens_for(engine, "after_cursor_execute")
    def correct_after_candidate_metadata(_conn, cursor, _sql, _params, _ctx, _many):
        nonlocal intervened
        if intervened or cursor.description is None:
            return
        names = {column[0] for column in cursor.description}
        if {"payload_hash", "data_type", "source_start_time"} <= names and "raw_json" not in names:
            intervened = True
            await_only(correct_first_row())

    request = dated(data_type=EXTRA, limit=2)
    try:
        page = await read(pg_sessions, request)
    finally:
        event.remove(engine, "after_cursor_execute", correct_after_candidate_metadata)
    assert intervened and page["next_offset"] == 2
    assert [entry["evidence_id"] for entry in page["records"]] == [
        witness(row) for row in original[:2]
    ]
    await assert_refusal(pg_sessions, dict(request, cursor=page["next_cursor"]), "stale_cursor")

    stored = [
        bounded.direct_apple(
            i,
            {"value": i},
            type="synthetic-snapshot",
            start_time=bounded.T0 + timedelta(hours=i),
        )
        for i in (1, 2, 3)
    ]
    await add_rows(pg_sessions, *stored)
    corrected = bounded.direct_apple(
        4,
        {"value": 4},
        type="synthetic-snapshot",
        key=stored[1].key,
        start_time=bounded.T0 + timedelta(days=2),
    )
    intervened = False

    @event.listens_for(engine, "after_cursor_execute")
    def move_apple_after_metadata(_conn, cursor, _sql, _params, _ctx, _many):
        nonlocal intervened
        if not intervened and cursor.description:
            names = {column[0] for column in cursor.description}
            if {"payload_hash", "source_start_time", "apple_channel"} <= names:
                intervened = True
                await_only(add_rows(pg_sessions, corrected))

    request = dated(provider="apple", data_type="synthetic-snapshot", limit=2)
    try:
        page = await read(pg_sessions, request)
    finally:
        event.remove(engine, "after_cursor_execute", move_apple_after_metadata)
    assert intervened and page["next_cursor"]
    assert [entry["evidence_id"] for entry in page["records"]] == [
        bounded.direct_witness("apple", row) for row in stored[:2]
    ]
    await assert_refusal(pg_sessions, dict(request, cursor=page["next_cursor"]), "stale_cursor")


async def test_pg_archive_keyset_crosses_legacy_offset_limit(pg_sessions):
    payload = {"synthetic": True}
    digest = hashlib.sha256(canonical(payload)).hexdigest()
    async with pg_sessions.begin() as session:
        await session.execute(
            text("""
            INSERT INTO raw_health_data (id, google_data_point_id, data_type, raw_json,
                payload_hash, source_start_time, first_seen_at, last_seen_at)
            SELECT lpad(to_hex(n), 32, '0')::uuid, 'synthetic/deep/' || n, :kind,
                CAST(:payload AS jsonb), :digest, TIMESTAMPTZ '2026-09-29 00:00:00+00',
                transaction_timestamp(), transaction_timestamp()
            FROM generate_series(1, 1000003) AS n
            """),
            {"kind": EXTRA, "payload": canonical(payload).decode(), "digest": digest},
        )
    request = dated(data_type=EXTRA, limit=1)
    first = await read(pg_sessions, dict(request, offset=1_000_000))
    assert first["next_offset"] is None and first["next_cursor"]
    assert first["records"][0]["evidence_id"] == witness(archive_row(1_000_001, payload))
    last = await read(pg_sessions, dict(request, cursor=first["next_cursor"], limit=2))
    assert last["next_cursor"] is last["next_offset"] is None
    assert [r["evidence_id"] for r in last["records"]] == [
        witness(archive_row(n, payload)) for n in (1_000_002, 1_000_003)
    ]

    orchard = bounded.direct_apple(
        2, payload, type=EXTRA, start_time=bounded.T0 + timedelta(hours=1)
    )
    connect = bounded.direct_garmin(2, EXTRA, str(bounded.DAY), payload)
    await add_rows(pg_sessions, orchard, connect)
    first = await read(pg_sessions, dict(request, offset=1_000_000, limit=3))
    assert first["next_offset"] is None and first["next_cursor"]
    last = await read(pg_sessions, dict(request, cursor=first["next_cursor"], limit=2))
    assert last["next_cursor"] is last["next_offset"] is None
    assert [r["evidence_id"] for r in last["records"]] == [
        bounded.direct_witness("apple", orchard),
        bounded.direct_witness("garmin", connect),
    ]


async def test_pg_archive_mixed_direct_native_population(pg_sessions):
    await bounded.test_omitted_provider_reads_connect_apple_and_relay(pg_sessions)


async def test_pg_archive_direct_activity_version_and_source_bounds(pg_sessions):
    await bounded.test_activity_uses_source_time_and_observed_version(pg_sessions)


async def test_pg_archive_direct_chunks_match_permitted_canonical_bytes(pg_sessions):
    await bounded.check_direct_bodies(pg_sessions)


@pytest.mark.parametrize("google_first", [False, True])
async def test_pg_archive_google_connect_collision_and_holder(pg_sessions, google_first):
    await bounded.check_google_overwrites_connect_steps(pg_sessions, google_first=google_first)


@pytest.mark.parametrize("with_fit", [False, True])
async def test_pg_archive_direct_apple_collision_with_shared_keys(pg_sessions, with_fit):
    await bounded.check_apple_projection_collision(pg_sessions, with_fit=with_fit)


async def test_pg_archive_local_population(pg_sessions):
    await bounded.test_default_all_seven_provider_inventory_matches_records(pg_sessions)


async def test_pg_archive_local_keyset_crosses_offset_limit(pg_sessions):
    # Its own database: the population test above seeds manual rows whose ids these would repeat.
    async with pg_sessions.begin() as session:
        await session.execute(
            text("""
            INSERT INTO manual_measurements (id, metric, value, measured_at, created_at, updated_at)
            SELECT lpad(to_hex(n), 32, '0')::uuid, 'height', 0,
                CAST(:stamp AS timestamptz), transaction_timestamp(), transaction_timestamp()
            FROM generate_series(1, 1000003) AS n
        """),
            {"stamp": bounded.T0},
        )
    request = dated(provider="manual", data_type="height", limit=1)
    first = await read(pg_sessions, dict(request, offset=1_000_000))
    assert first["next_offset"] is None and first["next_cursor"]
    last = await read(pg_sessions, dict(request, cursor=first["next_cursor"], limit=2))
    assert last["next_cursor"] is None
    ids = [r["evidence_id"].split(".")[2] for r in last["records"]]
    assert ids == [str(bounded.UUID(int=n)) for n in (1_000_002, 1_000_003)]


@pytest.mark.parametrize("local_first", [False, True])
async def test_pg_archive_local_claims_and_last_holder(pg_sessions, local_first):
    await bounded.check_archive_local_claims(pg_sessions, local_first)


async def test_pg_archive_plugin_replay_delete_and_return(pg_sessions, monkeypatch):
    await bounded.test_plugin_native_and_adopted_record_count_once(pg_sessions, monkeypatch)


@pytest.mark.parametrize("mutation", ["mark", "remove", "delete"])
async def test_pg_archive_local_pages_one_snapshot(pg_sessions, mutation):
    from app.models.manual_flags import ManualMeasurementFlagEvent
    from app.models.plugin_archive import PluginObservation
    from app.models.plugins import InstalledPlugin
    from app.services.providers.demo_archive import remove_sample

    if mutation == "mark":
        identifier = await bounded.seed_local_manual(pg_sessions)
        request = dated(provider="manual", data_type="weight", limit=1)
    elif mutation == "remove":
        await add_rows(pg_sessions, *(bounded.sample_weight(n, f"demo:sample-{n}") for n in (1, 2)))
        request = dated(provider="demo", data_type="weight", limit=1)
    else:
        owner = "example.archive"
        await add_rows(pg_sessions, InstalledPlugin(id=owner, registry_identity="test"))
        first = bounded.plugin_record(1, owner, {"value": 0})
        second = bounded.plugin_record(2, owner, {"value": 1}, source_key="alternate")
        await add_rows(pg_sessions, first, second)
        request = dated(provider="plugin", data_type="quantity", limit=1)
    before = await read(pg_sessions, request)
    assert before["next_cursor"]
    engine = pg_sessions.kw["bind"].sync_engine
    intervened = False

    async def change_membership():
        async with pg_sessions.begin() as writer:
            if mutation == "mark":
                writer.add(
                    ManualMeasurementFlagEvent(
                        measurement_id=identifier,
                        flag="test",
                        action="mark",
                    )
                )
            elif mutation == "remove":
                await remove_sample(writer)
            else:
                writer.add(
                    PluginObservation(
                        id=str(bounded.UUID(int=3)),
                        plugin_id=owner,
                        record_id=first.id,
                        event="source_deleted",
                    )
                )

    def change_after_revision(_conn, cursor, _sql, _params, _ctx, _many):
        nonlocal intervened
        if not intervened and cursor.description:
            names = {column[0] for column in cursor.description}
            if {"source_start_time", "uuid_id", "payload_hash"} <= names:
                intervened = True
                await_only(change_membership())

    event.listen(engine, "after_cursor_execute", change_after_revision)
    try:
        page = await read(pg_sessions, request)
    finally:
        event.remove(engine, "after_cursor_execute", change_after_revision)
    assert intervened and page["next_cursor"]
    assert page["records"] == before["records"]
    await assert_refusal(pg_sessions, dict(request, cursor=page["next_cursor"]), "stale_cursor")


async def test_pg_archive_local_wire_and_pruning(pg_sessions, caplog, monkeypatch):
    await bounded.test_archive_plugin_pruning_and_peer_counts(pg_sessions, monkeypatch)
    await bounded.test_archive_local_narrow_statements_prune_other_populations(pg_sessions)
    await bounded.test_archive_local_receipts_count_delivered_fields_and_separate_sample_dates(
        pg_sessions, caplog
    )


async def test_pg_garmin_account_members_filtered_before_transfer(pg_sessions):
    await bounded.test_garmin_account_members_filtered_before_transfer(pg_sessions)


async def test_pg_garmin_filtered_relay_and_chunk_bytes(pg_sessions, caplog):
    await bounded.test_garmin_filtered_relay_and_chunk_bytes(pg_sessions, caplog)


async def test_pg_archive_ownership_preserves_activity_partition_across_window(pg_sessions):
    await bounded.test_archive_ownership_preserves_activity_partition_across_window(pg_sessions)


async def test_pg_archive_apple_filtered_bytes_parity(pg_sessions):
    await bounded.test_archive_apple_filtered_bytes_parity(pg_sessions)


@pytest.mark.parametrize("duplicates", [False, True])
async def test_pg_archive_apple_reference_limit(pg_sessions, duplicates):
    await bounded.test_archive_apple_reference_limit(pg_sessions, duplicates)


# Steps 6 and 7 of the P11 fix round: Apple reference bytes and sample receipts on PostgreSQL.
async def test_pg_archive_apple_reference_utf8_limit(pg_sessions):
    await bounded.test_archive_apple_reference_utf8_limit(pg_sessions)


async def test_pg_archive_apple_reference_bytes_refuse_later_inventory_group(pg_sessions):
    await bounded.test_archive_apple_reference_bytes_refuse_later_inventory_group(pg_sessions)


async def test_pg_archive_receipt_attributes_sample_zones_and_metadata(pg_sessions, caplog):
    await bounded.test_archive_receipt_attributes_sample_zones_and_metadata(pg_sessions, caplog)


async def test_pg_archive_apple_filter_work_is_bounded(pg_sessions):
    await bounded.test_archive_apple_filter_work_is_bounded(pg_sessions)


async def test_pg_archive_plugin_ranking_work_is_linear(pg_sessions, monkeypatch):
    await bounded.test_archive_plugin_ranking_work_is_linear(pg_sessions, monkeypatch)


async def test_pg_archive_garmin_times_parse_only_activities(pg_sessions):
    await bounded.test_archive_garmin_times_parse_only_activities(pg_sessions)


async def test_pg_archive_fact_parameter_values_are_per_statement(pg_sessions):
    await bounded.test_archive_fact_parameter_values_are_per_statement(pg_sessions)


async def test_pg_archive_apple_filter_is_linear_in_the_longest_string(pg_sessions):
    await bounded.test_archive_apple_filter_is_linear_in_the_longest_string(pg_sessions)


async def test_pg_archive_activity_interval_writer_parity(pg_sessions):
    await bounded.test_archive_activity_interval_writer_parity(pg_sessions)


async def test_pg_archive_json_member_is_object_key(pg_sessions):
    await bounded.test_archive_json_member_is_object_key(pg_sessions)


@pytest.mark.parametrize("tag,unsafe", [(["FileReference"], False), ("FileReference", True)])
async def test_pg_archive_inventory_exact_file_reference_tag(pg_sessions, tag, unsafe):
    await bounded.test_archive_inventory_exact_file_reference_tag(pg_sessions, tag, unsafe)


@pytest.mark.parametrize("provider", ["apple", "garmin"])
async def test_pg_direct_admission_rechecks_withheld_target(pg_sessions, provider):
    await bounded.test_direct_admission_rechecks_withheld_target(pg_sessions, provider)


@pytest.mark.parametrize("provider", ["apple", "garmin"])
async def test_pg_direct_target_requires_native_type(pg_sessions, provider):
    await bounded.test_direct_target_requires_native_type(pg_sessions, provider)


async def test_pg_archive_apple_miscased_healthkit_prefix_is_no_dedicated_writer(pg_sessions):
    await bounded.test_archive_apple_miscased_healthkit_prefix_is_no_dedicated_writer(pg_sessions)


async def test_pg_direct_only_flag_flip_stales_list_and_bytes(pg_sessions):
    await bounded.test_direct_only_flag_flip_stales_list_and_bytes(pg_sessions)


async def test_pg_archive_apple_reference_disclosure_boundaries(pg_sessions, caplog):
    await bounded.test_archive_apple_reference_disclosure_boundaries(pg_sessions, caplog)


async def test_pg_archive_apple_conflict_refuses_inventory_before_pagination(pg_sessions):
    await bounded.test_archive_apple_conflict_refuses_inventory_before_pagination(pg_sessions)


async def test_pg_archive_resting_heart_rate_withholds_both_inputs(pg_sessions):
    await bounded.test_archive_resting_heart_rate_withholds_both_inputs(pg_sessions)


@pytest.mark.parametrize("form", ["full", "prefix", "digest"])
@pytest.mark.parametrize("version", ["", ":v2"])
@pytest.mark.parametrize("shared_first", [False, True])
async def test_pg_archive_legacy_activity_quarantine_without_result(
    pg_sessions, form, version, shared_first
):
    await bounded.test_archive_legacy_activity_quarantine_without_result(
        pg_sessions, form, version, shared_first
    )


async def test_pg_archive_refuses_pre_filter_garmin_byte_cursor(pg_sessions):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def open_archive():
        yield pg_sessions

    await bounded.test_archive_refuses_pre_filter_garmin_byte_cursor(open_archive, postgres=True)


async def test_pg_archive_protected_version_vectors(pg_sessions):
    await bounded.test_archive_protected_version_vectors(pg_sessions)


async def test_pg_archive_plugin_public_codes_round_trip(pg_sessions, monkeypatch, caplog):
    await bounded.test_archive_plugin_public_codes_round_trip(pg_sessions, monkeypatch, caplog)


async def test_pg_archive_evidence_key_epoch_and_unavailable(pg_sessions, monkeypatch):
    await bounded.test_archive_evidence_key_epoch_and_unavailable(pg_sessions, monkeypatch)


async def test_pg_archive_protected_reference_on_every_delivery(pg_sessions):
    await bounded.test_archive_protected_reference_on_every_delivery(pg_sessions)


async def test_pg_archive_owner_verifier_is_strict(pg_sessions):
    # jsonb keeps -0.0 and 1e+16 as values, so the stored body really is respelled here.
    assert await bounded.check_owner_verifier_strict_body(pg_sessions)


async def test_pg_archive_apple_large_dictionary_matches_long_prefixes(pg_sessions):
    await bounded.test_archive_apple_large_dictionary_matches_long_prefixes(pg_sessions)


async def test_pg_archive_ownership_prepared_once(pg_sessions):
    await bounded.test_archive_ownership_prepared_once(pg_sessions)


async def test_pg_archive_ownership_branch_shape(pg_sessions):
    await bounded.test_archive_ownership_branch_shape(pg_sessions)


async def test_pg_archive_ownership_carrier_limits(pg_sessions):
    await bounded.test_archive_ownership_carrier_limits(pg_sessions)


@pytest.mark.timeout(300)
@pytest.mark.parametrize(("size", "count_cap"), [(8, 8), (9, 8), (1024, 1024), (1025, 1024)])
async def test_pg_archive_cell_overflow_preserves_last_claim(
    pg_sessions, monkeypatch, size, count_cap
):
    await bounded.test_archive_cell_overflow_preserves_last_claim(
        pg_sessions, monkeypatch, size, count_cap
    )


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("size", "count_cap", "mixed"),
    [
        (8, 8, False),
        (9, 8, False),
        (1023, 1024, False),
        (1024, 1024, False),
        (1023, 1024, True),
        (1024, 1024, True),
    ],
)
async def test_pg_archive_disposition_overflow_preserves_last_owner(
    pg_sessions, monkeypatch, size, count_cap, mixed
):
    await bounded.test_archive_disposition_overflow_preserves_last_owner(
        pg_sessions, monkeypatch, size, count_cap, mixed
    )


@pytest.mark.timeout(300)
@pytest.mark.parametrize("target_bytes", [65_535, 65_536, 65_537, 128])
async def test_pg_archive_carrier_uuid_bytes_match_oracle(pg_sessions, monkeypatch, target_bytes):
    await bounded.test_archive_carrier_uuid_bytes_match_oracle(
        pg_sessions, monkeypatch, target_bytes
    )


@pytest.mark.timeout(300)
@pytest.mark.parametrize("fixture", [300, 600, "history", "marked", "deleted"])
async def test_pg_archive_quarantine_base_served_cases(pg_sessions, monkeypatch, fixture):
    await bounded.test_archive_quarantine_base_served_cases(pg_sessions, monkeypatch, fixture)


@pytest.mark.timeout(300)
async def test_pg_archive_ownership_paths_have_identical_wire(pg_sessions):
    await bounded.test_archive_ownership_paths_have_identical_wire(pg_sessions)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("fixture", sorted(bounded._STRATEGY_FIXTURES))
async def test_pg_archive_ownership_strategies_agree_on_fixtures(pg_sessions, monkeypatch, fixture):
    await bounded.test_archive_ownership_strategies_agree_on_fixtures(
        pg_sessions, monkeypatch, fixture
    )


@pytest.mark.parametrize("family", ["empty", "shared", "apple", "garmin", "plugin"])
async def test_pg_archive_discovery_prepares_only_present_families(pg_sessions, family):
    await bounded.test_archive_discovery_prepares_only_present_families(pg_sessions, family)


async def test_pg_archive_plugin_cells_join_once(pg_sessions):
    await bounded.test_archive_plugin_cells_join_once(pg_sessions)


async def test_pg_archive_plugin_members_require_ownership(pg_sessions):
    await bounded.test_archive_plugin_members_require_ownership(pg_sessions)


async def test_pg_archive_mask_includes_out_of_scope_holder(pg_sessions):
    await bounded.test_archive_mask_includes_out_of_scope_holder(pg_sessions)


@pytest.mark.timeout(300)
async def test_pg_archive_carrier_ignores_unrelated_quarantine(pg_sessions):
    await bounded.test_archive_carrier_ignores_unrelated_quarantine(pg_sessions)


async def test_pg_archive_database_never_receives_key_material(pg_sessions, monkeypatch):
    await bounded.test_archive_database_never_receives_key_material(pg_sessions, monkeypatch)


@pytest.mark.parametrize(
    ("physical", "source", "withheld"),
    [
        ("GARMIN:historical", "steps:old", True),
        ("garmin:steps:2026-12-08", "FIT:old", False),
        ("garmin:steps:2026-12-07", "fit:old", True),
    ],
)
async def test_pg_archive_direct_writer_namespaces_are_case_sensitive(
    pg_sessions, physical, source, withheld
):
    await bounded.test_archive_direct_writer_namespaces_are_case_sensitive(
        pg_sessions, physical, source, withheld
    )


@pytest.mark.parametrize("count_cap", [None, 1])
async def test_pg_archive_recorded_heart_member_claims_unprefixed_cell(
    pg_sessions, monkeypatch, count_cap
):
    await bounded.test_archive_recorded_heart_member_claims_unprefixed_cell(
        pg_sessions, monkeypatch, count_cap
    )


async def test_pg_archive_byte_cursor_witness_marker(pg_sessions, monkeypatch):
    await bounded.test_archive_byte_cursor_witness_marker(pg_sessions, monkeypatch)


async def test_pg_archive_recorded_heart_key_shared_with_other_type(pg_sessions):
    await bounded.test_archive_recorded_heart_key_shared_with_other_type(pg_sessions)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("fixture", sorted(bounded._STRATEGY_FIXTURES))
async def test_pg_archive_narrow_and_wide_scopes_admit_the_same_records(
    pg_sessions, monkeypatch, fixture
):
    await bounded.test_archive_narrow_and_wide_scopes_admit_the_same_records(
        pg_sessions, monkeypatch, fixture
    )


async def test_pg_archive_private_code_hit_and_miss_do_the_same_work(pg_sessions):
    await bounded.test_archive_private_code_hit_and_miss_do_the_same_work(pg_sessions)


@pytest.mark.timeout(300)
async def test_pg_archive_label_vocabulary_cannot_break_a_read(pg_sessions, monkeypatch):
    await bounded.test_archive_label_vocabulary_cannot_break_a_read(pg_sessions, monkeypatch)


async def test_pg_archive_plugin_admissions_reuse_compiled_statements(pg_sessions, monkeypatch):
    await bounded.test_archive_plugin_admissions_reuse_compiled_statements(pg_sessions, monkeypatch)


async def test_pg_archive_owner_verifier_judges_the_stored_text(pg_sessions):
    await bounded.test_archive_owner_verifier_judges_the_stored_text(pg_sessions)


async def test_pg_archive_verifier_tries_every_store_past_a_malformed_digest(
    pg_sessions, monkeypatch
):
    await bounded.test_archive_verifier_tries_every_store_past_a_malformed_digest(
        pg_sessions, monkeypatch
    )


async def test_pg_archive_plugin_selector_with_nul_is_a_plain_miss(pg_sessions):
    await bounded.test_archive_plugin_selector_with_nul_is_a_plain_miss(pg_sessions)


@pytest.mark.parametrize("path", bounded._SELECTOR_PATHS)
@pytest.mark.parametrize("history", bounded._SELECTOR_HISTORIES)
async def test_pg_archive_private_selector_work_ignores_concealed_history(
    pg_sessions, monkeypatch, history, path
):
    await bounded.test_archive_private_selector_work_ignores_concealed_history(
        pg_sessions, monkeypatch, history, path
    )


@pytest.mark.parametrize("fault", ["wrong_target_digest", "duplicated_narrow_row"])
async def test_pg_archive_consistency_guard_sees_its_faults(pg_sessions, monkeypatch, fault):
    await bounded.test_archive_consistency_guard_sees_its_faults(pg_sessions, monkeypatch, fault)


@pytest.mark.parametrize(
    ("stored", "body"),
    [
        ('{"value": 0.1}', "matched"),
        ('{"value": 0.10000000000000001}', "mismatched"),
        ('{"value": 0.1000000000000000055511151231257827021181583404541015625}', "mismatched"),
        ('{"value": 7, "value": 0.1}', "mismatched"),
    ],
)
async def test_pg_archive_retained_read_and_verifier_judge_differently(
    pg_sessions, monkeypatch, stored, body
):
    await bounded.test_archive_retained_read_and_verifier_judge_differently(
        pg_sessions, monkeypatch, stored, body
    )


@pytest.mark.parametrize("unreadable", ["deep", "long_integer", "extreme_exponent"])
async def test_pg_archive_verifier_reports_an_unreadable_body_as_mismatched(
    pg_sessions, unreadable
):
    await bounded.test_archive_verifier_reports_an_unreadable_body_as_mismatched(
        pg_sessions, unreadable
    )


async def test_pg_archive_retained_null_document_and_missing_body_differ(pg_sessions, monkeypatch):
    await bounded.test_archive_retained_null_document_and_missing_body_differ(
        pg_sessions, monkeypatch
    )


@pytest.mark.parametrize(
    ("stored", "value"),
    [
        ("1.5", 1.5),
        ("7", 7),
        ("9007199254740993", 9007199254740993),
        ('{"value": 9007199254740993}', {"value": 9007199254740993}),
    ],
)
async def test_pg_archive_retained_number_body_is_listed_with_its_exact_value(
    pg_sessions, monkeypatch, stored, value
):
    await bounded.test_archive_retained_number_body_is_listed_with_its_exact_value(
        pg_sessions, monkeypatch, stored, value
    )


@pytest.mark.parametrize(("stored", "listed"), [("1", True), ("1.0", False)])
async def test_pg_archive_retained_float_spelling_does_not_match_an_integer_digest(
    pg_sessions, monkeypatch, stored, listed
):
    """Review C: the version digest names the integer 1. PostgreSQL keeps a stored `1.0` as a
    float token and the projection spells it `1.0` (app/db/archive_projection.py), so that body
    does not verify, is not listed, and its witness reports a mismatched body. The SQLite test
    engine cannot show this: its JSON column turns `1.0` into the INTEGER 1 before the cast
    (tests/support/sqlite_database.py), and there the same body matches."""
    from uuid import UUID

    from sqlalchemy import text as sa_text
    from support.archive_evidence import protected_witness
    from support.plugin_adoption import BINDING, RECORD, STAMP, insert_old_record, receipt

    from app.models.plugin_archive import PluginLegacyArchive
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records
    from app.services.umay.archive_evidence_verification import (
        BodyCheck,
        EvidenceCheck,
        check_archive_evidence,
    )

    settings = bounded.evidence_settings()
    digest = hashlib.sha256(canonical(1)).hexdigest()
    await add_rows(pg_sessions, InstalledPlugin(id=BINDING.plugin_id, registry_identity="test"))
    async with pg_sessions.begin() as writer:
        connection = await writer.connection()
        assert connection.dialect.name == "postgresql"
        await connection.run_sync(RECORD.create)
        await connection.run_sync(lambda c: insert_old_record(c, row_id=13, body=1))
        await connection.execute(
            sa_text("UPDATE old_samples SET body = CAST(:t AS json) WHERE id = 13"), {"t": stored}
        )
        kept = await connection.scalar(sa_text("SELECT body::text FROM old_samples WHERE id = 13"))
    assert kept == stored
    identifier = UUID(int=595)
    await add_rows(
        pg_sessions,
        PluginLegacyArchive(
            id=str(identifier),
            plugin_id=BINDING.plugin_id,
            evidence_type="record",
            legacy_table=RECORD.name,
            legacy_pk="13",
            channel="delivery",
            kind="quantity",
            source_key="same",
            content_hash=digest,
            canonical_record_id=receipt(RECORD, 13),
            verified_count=1,
            verified_sha256=digest,
        ),
    )
    spec = umay_plugin_records.RetainedRecords(
        BINDING, RECORD, "id", lambda pk: "legacy:old_samples:" + pk
    )
    monkeypatch.setattr(
        umay_plugin_records,
        "HOST_BINDINGS",
        umay_plugin_records.ArchiveBindings(
            retained=(spec,), quantities=frozenset({(BINDING.plugin_id, "delivery", "quantity")})
        ),
    )
    rows = (await read(pg_sessions, dated(STAMP.date(), provider="plugin")))["records"]
    assert len(rows) == (1 if listed else 0)
    reference = protected_witness("plugin", "legacy", identifier, digest, settings=settings)
    async with pg_sessions() as reader:
        check = await check_archive_evidence(
            reader, settings, reference, policy="plugin_health_fields_only"
        )
    body = BodyCheck.MATCHED if listed else BodyCheck.MISMATCHED
    assert check == EvidenceCheck(tag=True, body=body)


@pytest.mark.parametrize("shared_uuid", [False, True])
@pytest.mark.parametrize("newest", ["native", "legacy"])
async def test_pg_archive_admission_ranks_an_identity_across_its_stores(
    pg_sessions, monkeypatch, newest, shared_uuid
):
    await bounded.test_archive_admission_ranks_an_identity_across_its_stores(
        pg_sessions, monkeypatch, newest, shared_uuid
    )


@pytest.mark.parametrize(("body", "on_sqlite"), bounded.WRITER_BODIES)
async def test_pg_archive_plugin_writer_body_round_trips_to_the_verifier(
    pg_sessions, body, on_sqlite
):
    await bounded.test_archive_plugin_writer_body_round_trips_to_the_verifier(
        pg_sessions, body, on_sqlite
    )


# P12a: FIT track sections ------------------------------------------------------------------
async def pg_track_file(pg_sessions, data):
    await bounded.import_activity(pg_sessions, data)
    stored = await bounded.fit_file_rows(pg_sessions)
    row = stored[hashlib.sha256(data).hexdigest()]
    return bounded.fit_descriptor(row)["payload"]["file_id"]


async def test_pg_archive_track_sections_one_snapshot(pg_sessions):
    """A second connection changes the track's inputs between this read's statements: the
    page in flight stays the snapshot's, and its continuation is stale."""
    import fit_factory
    from sqlalchemy import select, update

    from app.models.garmin_tracks import GarminTrack
    from app.models.health import HeartRate

    data = fit_factory.track_activity(7_000)
    file_id = await pg_track_file(pg_sessions, data)
    request = bounded.track_section(file_id, "samples")
    expected = await bounded.section_reply(pg_sessions, request)
    async with pg_sessions() as reader:
        cell = (await reader.scalars(select(HeartRate.id).limit(1))).one()
    engine = pg_sessions.kw["bind"].sync_engine

    async def quarantine(enabled=True):
        async with pg_sessions.begin() as writer:
            await writer.execute(
                update(HeartRate).where(HeartRate.id == cell).values(is_quarantined=enabled)
            )

    async def invalidate():
        async with pg_sessions.begin() as writer:
            await writer.execute(update(GarminTrack).values(status="invalid", sample_count=0))

    for change, reason in (
        (quarantine, "withheld_quarantine_overlap"),
        (invalidate, "track_not_ready"),
    ):
        intervened = False

        @event.listens_for(engine, "after_cursor_execute")
        def change_after_members(_conn, cursor, _sql, _params, _ctx, _many, act=change):
            nonlocal intervened
            if intervened or cursor.description is None:
                return
            names = {column[0] for column in cursor.description}
            if {"payload_hash", "google_data_point_id", "data_type"} <= names:
                intervened = True
                await_only(act())

        try:
            page = await bounded.section_reply(pg_sessions, request)
        finally:
            event.remove(engine, "after_cursor_execute", change_after_members)
        assert intervened and page["available"] is True
        assert page["records"] == expected["records"]
        await assert_refusal(pg_sessions, dict(request, cursor=page["next_cursor"]), "stale_cursor")
        after = await bounded.section_reply(pg_sessions, request)
        assert after["available"] is False and after["reason"] == reason
        if change is quarantine:
            await quarantine(False)
            restored = await bounded.section_reply(pg_sessions, request)
            assert restored["records"] == expected["records"]


async def test_pg_archive_track_anchor_membership(pg_sessions):
    """Membership, newest member file, cursor binding and identity on migrated storage."""
    await bounded.test_workout_witness_resolves_newest_member_file(pg_sessions)


async def test_pg_archive_track_selector_identity(pg_sessions):
    await bounded.test_track_selector_identity(pg_sessions)


async def test_pg_archive_track_pages_reassemble(pg_sessions):
    await bounded.test_track_pages_reassemble_without_thinning_or_duplicate_indices(
        pg_sessions, 7_000
    )


async def test_pg_archive_fit_body_and_size_sql(pg_sessions):
    """The base64 length and padding arithmetic on PostgreSQL's jsonb text, for all three
    paddings."""
    import fit_factory

    sizes = {}
    # Each timer event adds seven bytes, so zero to two pauses cover the three paddings.
    for pauses in ((), ((600, 900),), ((600, 900), (2_000, 2_300))):
        data = fit_factory.track_activity(700, pauses=pauses)
        sizes.setdefault(len(data) % 3, data)
    assert sorted(sizes) == [0, 1, 2]
    for data in sizes.values():
        file_id = await pg_track_file(pg_sessions, data)
        reply = await bounded.section_reply(
            pg_sessions, bounded.track_section(file_id, "track_summary")
        )
        assert reply["records"][0]["payload"]["file"] == {
            "file_id": file_id,
            "byte_size": len(data),
            "parser_version": 1,
        }


async def test_pg_archive_fit_device_label_and_keyed_identity(pg_sessions):
    """The jsonb_set device-label substitution, its chunks and the owner verifier."""
    await bounded.test_fit_raw_items_key_the_device_name(pg_sessions)


async def test_pg_archive_fit_file_identity_is_keyed(pg_sessions):
    await bounded.test_fit_file_identity_is_keyed(pg_sessions)


async def test_pg_legacy_fit_records_and_devices_send_only_the_device_label(pg_sessions):
    """The 19:50 decision on migrated storage: jsonb-read FIT bodies in unmarked records and the
    device list carry only the label, or nothing without key material."""
    await bounded.test_legacy_fit_records_and_devices_send_only_the_device_label(pg_sessions)


@pytest.mark.parametrize("quarantined", ["raw", "normalized"])
async def test_pg_quarantined_linked_workout_withholds_its_file(pg_sessions, quarantined):
    await bounded.test_quarantined_linked_workout_withholds_its_file_whatever_its_time(
        pg_sessions, quarantined
    )


async def test_pg_workout_uses_newest_ready_upload(pg_sessions):
    await bounded.test_workout_uses_newest_ready_upload(pg_sessions)


async def test_pg_too_many_links_never_tell_a_forged_or_hidden_selector_apart(pg_sessions):
    await bounded.test_too_many_links_never_tell_a_forged_or_hidden_selector_apart(pg_sessions)


async def test_pg_umay_fit_device_identity_is_keyed(pg_sessions):
    await bounded.test_umay_fit_device_identity_is_keyed_and_the_dashboard_keeps_its_own(
        pg_sessions
    )


@pytest.mark.parametrize("quarantine", [True, False])
async def test_pg_displaced_workout_projection_fails_closed(pg_sessions, quarantine):
    await bounded.test_displaced_workout_projection_fails_closed(pg_sessions, quarantine)


async def test_pg_unnamed_fit_workout_needs_the_current_keyed_witness(pg_sessions):
    await bounded.test_unnamed_fit_workout_needs_the_current_keyed_witness(pg_sessions)


async def test_pg_unmarked_records_never_send_a_fit_file(pg_sessions):
    await bounded.test_unmarked_records_never_send_a_fit_file_even_with_a_source_start(pg_sessions)


@pytest.mark.parametrize("damage", ["extra_column", "bounds_object"])
async def test_pg_section_boundary_refuses_an_inconsistent_package(pg_sessions, damage):
    await bounded.test_section_boundary_refuses_an_inconsistent_package(pg_sessions, damage)


@pytest.mark.parametrize("body", ["!!!!", "base64-of-other-bytes"])
async def test_pg_section_refuses_a_file_whose_body_fails_its_digest(pg_sessions, body):
    """The strict-base64 test and sha256(decode(...)) run inside PostgreSQL."""
    await bounded.test_section_refuses_a_file_whose_body_fails_its_digest(pg_sessions, body)


async def test_pg_google_chain_device_ids_are_keyed(pg_sessions):
    await bounded.test_google_chain_device_ids_are_keyed_at_the_umay_boundary(pg_sessions)


@pytest.mark.parametrize("damage", ["only_nested", "word_far_outside_window", "number_too_large"])
async def test_pg_section_parses_only_the_top_level_columns(pg_sessions, damage):
    await bounded.test_section_parses_only_the_top_level_columns_and_checks_every_token(
        pg_sessions, damage
    )


@pytest.mark.parametrize(
    "body", ["json_true", "over_limit", "under_limit", "unpaired_surrogate", "non_ascii"]
)
async def test_pg_section_body_must_be_a_string_of_at_most_the_fit_limit(pg_sessions, body):
    """PostgreSQL reads a JSON boolean as the text "true": the type is checked first."""
    await bounded.test_section_body_must_be_a_string_of_at_most_the_fit_limit(pg_sessions, body)


@pytest.mark.parametrize("anchor", ["workout", "file"])
async def test_pg_malformed_stored_digest_is_an_unlisted_anchor(pg_sessions, anchor):
    await bounded.test_malformed_stored_digest_is_an_unlisted_anchor(pg_sessions, anchor)


async def test_pg_tied_chain_devices_are_ordered_by_what_the_reply_shows(pg_sessions):
    await bounded.test_tied_chain_devices_are_ordered_by_what_the_reply_shows(pg_sessions)


@pytest.mark.parametrize("damage", sorted(bounded.LAP_SAMPLE_DAMAGE))
async def test_pg_lap_indices_come_from_the_validated_top_level_sample_times(pg_sessions, damage):
    await bounded.test_lap_indices_come_from_the_validated_top_level_sample_times(
        pg_sessions, damage
    )


@pytest.mark.parametrize(
    "body, package, expected",
    [
        ("invalid", "none", "archive_record_unavailable"),
        ("mismatch", "none", "archive_record_unavailable"),
        ("invalid", "invalid", "archive_record_unavailable"),
        ("valid", "none", "track_not_ready"),
    ],
)
async def test_pg_selected_file_integrity_precedes_track_readiness(
    pg_sessions, body, package, expected
):
    await bounded.test_selected_file_integrity_precedes_track_readiness(
        pg_sessions, body, package, expected
    )


@pytest.mark.parametrize("damage", sorted(bounded.TIME_DAMAGE))
async def test_pg_section_times_must_be_present_where_written_and_representable(
    pg_sessions, damage
):
    await bounded.test_section_times_must_be_present_where_written_and_representable(
        pg_sessions, damage
    )


async def test_pg_summary_span_must_be_representable(pg_sessions):
    await bounded.test_summary_span_must_be_representable(pg_sessions, "elapsed_seconds")


async def test_pg_lap_times_stay_nullable(pg_sessions):
    await bounded.test_lap_times_stay_nullable(pg_sessions)


@pytest.mark.parametrize(
    "start, elapsed",
    [("9999-12-31T22:00:00-01:00", 3_600), ("0001-01-01T00:30:00+01:00", 60)],
)
async def test_pg_track_start_and_end_must_be_representable_in_utc(pg_sessions, start, elapsed):
    await bounded.test_track_start_and_end_must_be_representable_in_utc(pg_sessions, start, elapsed)


@pytest.mark.parametrize("damage", sorted(bounded.STREAM_DAMAGE))
@pytest.mark.parametrize("stored, read", [("samples", "laps"), ("events", "events")])
async def test_pg_section_package_must_be_one_complete_compressed_stream(
    pg_sessions, stored, read, damage
):
    await bounded.test_section_package_must_be_one_complete_compressed_stream(
        pg_sessions, stored, read, damage
    )


async def test_pg_devices_read_is_one_snapshot(pg_sessions):
    """Round 8, A: the whole Umay devices read (sightings of every data type, links, Apple and
    Garmin rows) runs in one repeatable snapshot taken before any of them. A FIT import that a
    second connection commits after the read's first sighting statement is not seen at all:
    neither as a device nor, above all, as a raw serial-derived package name."""
    import fit_factory

    from app.services.umay.codex_health import read_health

    settings = bounded.evidence_settings()
    await bounded.import_activity(pg_sessions, fit_factory.activity(manufacturer=255, serial=4243))
    before = await read_health(pg_sessions, {"action": "devices"}, settings=settings)
    late = fit_factory.activity(manufacturer=1, serial=5151)
    engine = pg_sessions.kw["bind"].sync_engine
    fired = []

    def commit_between(_conn, _cursor, statement, *_args):
        if fired or "raw_source_sightings" not in statement:
            return
        fired.append(statement)
        # Another connection commits a new FIT device while the read is under way.
        await_only(bounded.import_activity(pg_sessions, late))

    event.listen(engine, "after_cursor_execute", commit_between)
    try:
        during = await read_health(pg_sessions, {"action": "devices"}, settings=settings)
    finally:
        event.remove(engine, "after_cursor_execute", commit_between)
    assert fired
    text_reply = str(during)
    for value in bounded.unkeyed_fit_device_candidates(1, 5151):
        assert value not in text_reply
    drop = {"checked_at"}
    assert {k: v for k, v in during.items() if k not in drop} == {
        k: v for k, v in before.items() if k not in drop
    }
    after = await read_health(pg_sessions, {"action": "devices"}, settings=settings)
    assert len(after["devices"]) == len(before["devices"]) + 1  # Committed, seen next time.
    for value in bounded.unkeyed_fit_device_candidates(1, 5151):
        assert value not in str(after)
