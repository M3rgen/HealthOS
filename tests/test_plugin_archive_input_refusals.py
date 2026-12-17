"""Value-free refusals of the plugin archive: inputs, admission files, readers and adoption."""

import json
import os
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.plugin_sdk import resolve_source_binding
from app.core.plugin_types import LegacySourceBinding, ReadWindow
from app.models.plugin_archive import PluginPayload, PluginPayloadChunk
from app.models.plugins import InstalledPlugin
from app.services.archive import plugin_adoption as adoption
from app.services.archive import plugin_payloads as payloads
from app.services.archive import plugin_records as records
from app.services.archive import plugin_streams as streams
from app.services.archive.plugin_payloads import Observation, PluginArchiveError
from app.services.archive.plugin_records import ArchiveContext, PluginArchive
from app.services.archive.plugin_streams import (
    ArchiveAdmission,
    ArchiveCapacityError,
    ArchiveReservation,
    StreamIdentity,
)

PLUGIN = "example.refusals"
BINDING = resolve_source_binding(PLUGIN)


def _admission(root, *, slots=2, quota=1 << 30):
    return ArchiveAdmission(root, lambda: quota, slots=slots, byte_quota=quota)


def _identity(stream_id=None, **changes):
    values = {
        "id": stream_id or str(uuid4()),
        "plugin_id": PLUGIN,
        "channel": "default",
        "source": "SYNTHETIC",
        "media_type": "application/octet-stream",
    }
    return StreamIdentity(**(values | changes))


def _private_root(tmp_path):
    root = tmp_path / "admission"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return root


# Admission files.


@pytest.mark.parametrize(("slots", "quota"), [(0, 1), (65, 1), (1, 0)])
def test_admission_needs_sane_slots_and_quota(tmp_path, slots, quota):
    with pytest.raises(ValueError, match="invalid_archive_capacity"):
        ArchiveAdmission(tmp_path, lambda: 1, slots=slots, byte_quota=quota)


@pytest.mark.parametrize("limit", [-1, True, 1.5, streams.MAX_RESERVATION + 1])
def test_reservation_limits_must_be_plain_non_negative_integers(tmp_path, limit):
    with pytest.raises(ValueError, match="invalid_archive_reservation"):
        with _admission(tmp_path / "admission").reserve(limit):
            pass


def test_reservation_larger_than_the_quota_is_refused_before_any_file(tmp_path):
    root = tmp_path / "admission"
    with pytest.raises(ArchiveCapacityError, match="archive_capacity"):
        with _admission(root, quota=streams.storage_bytes(10) - 1).reserve(10):
            pass
    assert not root.exists()


def test_shared_admission_root_is_refused(tmp_path):
    root = tmp_path / "admission"
    root.mkdir()
    root.chmod(0o755)
    with pytest.raises(ArchiveCapacityError, match="archive_capacity"):
        with _admission(root).reserve(0):
            pass


def test_admission_root_that_is_a_file_is_refused(tmp_path):
    root = tmp_path / "admission"
    root.write_bytes(b"")
    with pytest.raises(ArchiveCapacityError, match="archive_capacity"):
        with _admission(root).reserve(0):
            pass


def test_readable_lock_file_is_refused(tmp_path):
    root = _private_root(tmp_path)
    (root / "lock").write_bytes(b"")
    (root / "lock").chmod(0o644)
    with pytest.raises(ArchiveCapacityError, match="archive_capacity"):
        with _admission(root).reserve(0):
            pass


def test_hard_linked_slot_file_is_refused(tmp_path):
    root = _private_root(tmp_path)
    slot = root / "0"
    slot.write_bytes(b"")
    slot.chmod(0o600)
    os.link(slot, tmp_path / "second-name")
    with pytest.raises(ArchiveCapacityError, match="archive_capacity"):
        with _admission(root).reserve(0):
            pass


def test_stream_claim_belongs_to_its_first_owner(tmp_path):
    admission = _admission(_private_root(tmp_path))
    first = _identity()
    with admission.claim(first) as claim:
        claim.begin()
        with pytest.raises(PluginArchiveError, match="archive_stream_already_used"):
            claim.begin()
    # The retained claim file now names its owner.
    with pytest.raises(PluginArchiveError, match="archive_stream_owner"):
        with admission.claim(_identity(first.id, channel="other")):
            pass
    with admission.claim(first) as claim:
        assert claim.retain


def test_stream_identity_fields_are_bounded():
    with pytest.raises(PluginArchiveError, match="archive_text_invalid"):
        _identity(channel="c" * 65)


async def test_non_byte_chunks_are_refused():
    async def chunks():
        yield b"ok"
        yield "text"

    operation = SimpleNamespace(check_cancelled=lambda: None)
    seen = []
    with pytest.raises(PluginArchiveError, match="archive_chunk_invalid"):
        async for chunk in streams.checked_chunks(chunks(), operation):
            seen.append(chunk)
    assert seen == [b"ok"]


def test_stream_receipt_must_match_owner_source_and_media_type():
    identity = _identity()
    owned = PluginPayload(
        plugin_id=PLUGIN,
        channel="default",
        source="SYNTHETIC",
        media_type="application/octet-stream",
    )
    streams.verify_stream_owner(identity, owned)
    for changes in ({"plugin_id": "example.other"}, {"source": "OTHER"}, {"media_type": "x/y"}):
        row = PluginPayload(
            **{
                "plugin_id": PLUGIN,
                "channel": "default",
                "source": "SYNTHETIC",
                "media_type": "application/octet-stream",
            }
            | changes
        )
        with pytest.raises(PluginArchiveError, match="archive_stream_owner"):
            streams.verify_stream_owner(identity, row)


async def test_recovery_refuses_committed_chunks_that_lost_integrity(sessions):
    identity = _identity()
    async with sessions.begin() as session:
        session.add(
            InstalledPlugin(id=PLUGIN, state="active", enabled=True, registry_identity="off")
        )
        await session.flush()
        session.add(
            PluginPayloadChunk(
                stream_id=identity.id,
                ordinal=0,
                plugin_id=PLUGIN,
                channel="default",
                body=b"abc",
                sha256=sha256(b"abd").hexdigest(),
                size_bytes=3,
            )
        )
    with pytest.raises(PluginArchiveError, match="archive_chunk_integrity"):
        await streams.finalize_incomplete(
            sessions, identity, "archive_stream_incomplete", claimed=True
        )
    # Without a claim and without chunks there is nothing to recover.
    with pytest.raises(PluginArchiveError, match="archive_stream_unknown"):
        await streams.finalize_incomplete(
            sessions, _identity(), "archive_stream_incomplete", claimed=False
        )


# Text, payload and observation inputs.


def test_archive_text_refuses_unencodable_and_empty_values():
    assert payloads.archive_text("ok", 2) == "ok"
    for value in ("", "\ud800", "a\x00b", "abc", 7):
        with pytest.raises(PluginArchiveError, match="archive_text_invalid"):
            payloads.archive_text(value, 2)


def test_legacy_receipt_ids_may_be_longer_than_native_ones():
    assert payloads.archive_receipt_id(None) is None
    legacy = "legacy:" + "x" * 100
    assert payloads.archive_receipt_id(legacy) == legacy
    with pytest.raises(PluginArchiveError):
        payloads.archive_receipt_id("x" * 37)


async def test_payload_must_be_bytes():
    metadata = payloads.PayloadMetadata("text/plain", "default", None)
    with pytest.raises(PluginArchiveError, match="archive_body_limit"):
        await payloads.store_payload(None, PLUGIN, "SYNTHETIC", "text", metadata)


@pytest.mark.parametrize(
    ("event", "observation", "code"),
    [
        ("source_deleted", Observation(), "archive_deletion_timestamp"),
        (
            "delivery",
            Observation(source_deleted_at=datetime(2097, 1, 1, tzinfo=UTC)),
            "archive_deletion_timestamp",
        ),
        (
            "source_deleted",
            Observation(source_deleted_at=datetime(2097, 1, 1)),
            "archive_deletion_timestamp",
        ),
        ("rejection", Observation(reason_code="bad code"), "archive_reason_code"),
        ("rejection", Observation(reason_code="kötü"), "archive_reason_code"),
    ],
    ids=["missing-time", "time-without-deletion", "naive-time", "space", "non-ascii"],
)
async def test_observations_refuse_inconsistent_deletions_and_reason_codes(
    event, observation, code
):
    with pytest.raises(PluginArchiveError, match=code):
        await payloads.append_observation(None, PLUGIN, event, observation)


def test_evidence_link_refuses_unknown_or_foreign_channel_receipts():
    references = {"native-id": ("native-id", "default"), "legacy:1": ("map-1", "default")}
    assert payloads.evidence_link("payload_id", None, references, None) == {
        "payload_id": None,
        "legacy_payload_id": None,
    }
    assert payloads.evidence_link("payload_id", "legacy:1", references, "default") == {
        "payload_id": None,
        "legacy_payload_id": "map-1",
    }
    with pytest.raises(PluginArchiveError, match="^archive_reference$"):
        payloads.evidence_link("payload_id", "native-id", references, "other")
    with pytest.raises(PluginArchiveError, match="archive_legacy_reference"):
        payloads.evidence_link("payload_id", "legacy:2", references, None)


async def test_adopted_references_need_a_bound_legacy_table():
    with pytest.raises(PluginArchiveError, match="archive_legacy_reference"):
        await payloads.evidence_references(None, PLUGIN, "payload_id", {"legacy:1"}, None)


# Records and the archive adapter.


@pytest.mark.parametrize(
    "value", ["2097-01-01T00:00:00", "not a time", "9999-12-31T23:59:59-23:59", "x" * 65]
)
def test_record_times_need_an_offset_and_a_valid_instant(value):
    with pytest.raises(PluginArchiveError, match="archive_timestamp_invalid"):
        records.record_time(value)


def test_record_times_are_normalized_to_utc():
    assert records.record_time(None) is None
    assert records.record_time("2097-01-01T02:00:00+02:00") == datetime(2097, 1, 1, tzinfo=UTC)
    # Python 3.12's reading of an empty fraction, kept on 3.13.
    assert records.record_time("2097-01-01T02:00:00.+02:00") == datetime(2097, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("record", "code"),
    [
        ({"key": "a", "kind": "steps"}, "archive_record_fields"),
        ({"key": "a", "kind": "steps", "body": 1, "device": "watch"}, "archive_device_invalid"),
        ({"key": "a", "kind": "steps", "body": 1, "payload_id": "x" * 37}, "archive_text_invalid"),
    ],
)
def test_records_need_fields_an_object_device_and_a_valid_payload_id(record, code):
    with pytest.raises(PluginArchiveError, match=code):
        records.prepare_record(record, PLUGIN, None, records.ValueBudget())


def test_archive_refuses_a_legacy_archive_of_another_source():
    other = adoption.LegacyArchive(resolve_source_binding("example.other"), {})
    with pytest.raises(PluginArchiveError, match="archive_legacy_binding"):
        PluginArchive(None, BINDING, None, legacy=other)


async def test_archive_readers_and_transactions_must_be_supplied():
    archive = PluginArchive(None, BINDING, None)
    window = ReadWindow(datetime(2097, 1, 1, tzinfo=UTC), datetime(2097, 1, 2, tzinfo=UTC))
    with pytest.raises(PluginArchiveError, match="archive_reader_unavailable"):
        await archive.daily("steps", window=window)
    with pytest.raises(PluginArchiveError, match="archive_reader_unavailable"):
        await archive.query("steps", window=window)
    with pytest.raises(PluginArchiveError, match="archive_query_limit"):
        await archive.query("steps", window=window, limit=0)
    with pytest.raises(PluginArchiveError, match="archive_transaction_unavailable"):
        archive.supplied_session(object())
    batch = records.PluginArchiveBatch(archive, None)
    with pytest.raises(PluginArchiveError, match="archive_projection_unavailable"):
        await batch.project("steps", {}, record_id="r", key="k")


async def test_archive_readers_receive_their_arguments():
    calls = []

    async def daily(kind, window):
        calls.append(("daily", kind))
        return ["day"]

    async def query(kind, window, limit):
        calls.append(("query", kind, limit))
        return [{"row": 1}]

    archive = PluginArchive(
        None, BINDING, None, context=ArchiveContext(daily_reader=daily, record_reader=query)
    )
    window = ReadWindow(datetime(2097, 1, 1, tzinfo=UTC), datetime(2097, 1, 2, tzinfo=UTC))
    assert await archive.daily("steps", window=window) == ["day"]
    assert await archive.query("steps", window=window, limit=3) == [{"row": 1}]
    assert calls == [("daily", "steps"), ("query", "steps", 3)]


async def test_supplied_transaction_must_be_active():
    idle = SimpleNamespace(in_transaction=lambda: False)
    archive = PluginArchive(
        None, BINDING, None, context=ArchiveContext(transaction_session=lambda _tx: idle)
    )
    with pytest.raises(PluginArchiveError, match="archive_transaction_inactive"):
        archive.supplied_session(object())


async def test_stream_from_another_import_is_refused():
    import_id = str(uuid4())
    archive = PluginArchive(
        None,
        BINDING,
        None,
        context=ArchiveContext(import_id=import_id, reservation=ArchiveReservation(0)),
    )

    async def chunks():
        yield b""

    with pytest.raises(PluginArchiveError, match="archive_stream_owner"):
        await archive.append_stream(chunks(), operation=SimpleNamespace(id=str(uuid4())))


@pytest.mark.parametrize(
    ("options", "code"),
    [
        ({"since": "2097-01-01", "page_size": 0}, "archive_replay_page_limit"),
        ({"since": "2097-01-01", "page_size": True}, "archive_replay_page_limit"),
        ({"since": "2097-1-1"}, "archive_replay_date"),
        ({"since": "2097-02-30"}, "archive_replay_date"),
        ({"since": None}, "archive_replay_date"),
    ],
)
async def test_replay_needs_a_page_size_and_a_calendar_date(options, code):
    archive = PluginArchive(None, BINDING, None)
    with pytest.raises(PluginArchiveError, match=code):
        async for _page in archive.replay("steps", transaction=object(), **options):
            pass


def _row(**changes):
    row = {
        "id": "record-1",
        "source_key": "k",
        "content_hash": "h",
        "body": json.dumps({"steps": 1}),
        "channel": "default",
        "source_name": None,
        "source_timezone": None,
        "device": None,
        "legacy": False,
        "start_time": None,
        "end_time": None,
        "payload_id": None,
    }
    return row | changes


def test_archived_records_carry_optional_metadata():
    stamp = datetime(2097, 1, 1, 2)
    result = records.archive_record(
        _row(
            source_name="Synthetic Watch",
            source_timezone="Europe/Brussels",
            device=json.dumps({"model": "w1"}),
            start_time=stamp,
            end_time=stamp,
            payload_id="payload-1",
        ),
        BINDING,
        "steps",
    )
    assert result["device"] == {"model": "w1"}
    assert result["payload_id"] == "payload-1"
    assert result["start_time"] == "2097-01-01T02:00:00+00:00"
    assert result["source_timezone"] == "Europe/Brussels"
    legacy = records.archive_record(_row(device="w2", legacy=True), BINDING, "steps")
    assert legacy["device"] == {"name": "w2"}
    assert records.archive_record(_row(device="null"), BINDING, "steps").get("device") is None


def test_replayed_records_are_bounded_before_and_after_decoding():
    with pytest.raises(PluginArchiveError, match="archive_replay_record_limit"):
        records.replay_record(_row(body="1" * (records.BATCH_BYTES + 1)), BINDING, "steps")
    expanded = json.dumps("a" * (records.BATCH_BYTES // 4 + 1))
    with pytest.raises(PluginArchiveError, match="archive_replay_record_limit"):
        records.replay_record(_row(body=expanded), BINDING, "steps")


def test_replayed_legacy_record_is_checked_against_its_stored_text():
    written = {"steps": [1.0000000000000002]}
    honest = _row(
        body=json.dumps(written), legacy=True, content_hash=adoption.content_hash(written)
    )
    assert records.replay_record(honest, BINDING, "steps")[0]["body"] == written
    # The same double from another decimal: decoded, it would hash as the retained body.
    changed = honest | {"body": '{"steps": [1.0000000000000003]}'}
    with pytest.raises(PluginArchiveError, match="archive_legacy_record_integrity"):
        records.replay_record(changed, BINDING, "steps")


@pytest.mark.parametrize(
    "stored",
    [
        '{"steps": [01]}',
        '{"steps": [1]} true',
        '{"steps": [1], "steps": [1]}',
        '{"steps": ["\\ud800"]}',
        '{"steps": [NaN]}',
    ],
    ids=["leading-zero", "trailing-content", "repeated-member", "unpaired-surrogate", "nan"],
)
def test_replayed_legacy_text_no_writer_stored_is_an_integrity_refusal(stored):
    # Checked once, before the record is built: never a decoder error in its place.
    row = _row(body=stored, legacy=True, content_hash=adoption.content_hash({"steps": [1]}))
    with pytest.raises(PluginArchiveError, match="archive_legacy_record_integrity"):
        records.replay_record(row, BINDING, "steps")


# Adoption inputs.


def test_legacy_record_digest_must_match_canonical_json():
    body = {"b": 1, "a": [1, 2]}
    adoption.verify_record_digest(body, adoption.content_hash(body))
    with pytest.raises(PluginArchiveError, match="archive_legacy_record_integrity"):
        adoption.verify_record_digest(body, "0" * 64)
    with pytest.raises(PluginArchiveError, match="archive_legacy_record_integrity"):
        adoption.verify_record_digest(float("nan"), "0" * 64)


async def test_legacy_archive_without_a_relation_has_no_evidence():
    archive = adoption.LegacyArchive(BINDING, {})
    assert archive.evidence_table(PLUGIN, "record") is None
    assert archive.evidence_table("example.other", "record") is None
    assert await archive.entry(None, "record", "legacy:1") is None
    assert await archive.record_versions(None, [("default", "steps", "k", "h")]) == {}
    assert await archive.matching_payload(None, "0" * 64, "default") is None


def _mapping(**changes):
    values = {
        "table_name": "old_samples",
        "legacy_pk": "1",
        "channel": "default",
        "kind": "steps",
        "source_key": "k",
        "content_hash": "a" * 64,
        "canonical_record_id": "legacy:record:1",
        "verified_count": 1,
        "verified_sha256": "b" * 64,
    }
    return adoption.VerifiedMapping(**(values | changes))


def test_mapping_values_are_tagged_with_owner_and_evidence_type():
    values = adoption.mapping_values(_mapping(), PLUGIN, "record")
    assert values["legacy_table"] == "old_samples"
    assert (values["plugin_id"], values["evidence_type"]) == (PLUGIN, "record")
    assert "table_name" not in values


@pytest.mark.parametrize(
    "changes",
    [
        {"canonical_record_id": "record:1"},
        {"verified_count": -1},
        {"verified_count": True},
        {"content_hash": "A" * 64},
        {"verified_sha256": "b" * 63},
    ],
)
def test_invalid_verified_mappings_are_refused(changes):
    with pytest.raises(PluginArchiveError, match="archive_legacy_mapping_invalid"):
        adoption.mapping_values(_mapping(**changes), PLUGIN, "record")


def _relation(name):
    return adoption.LegacyRelation(name, rows=None)


async def _mappings(*entries):
    async def produce(_session):
        for entry in entries:
            yield entry

    return produce


async def test_adoption_refuses_mismatched_bindings_and_relations():
    assert await adoption.adopt_legacy_archive(None, BINDING, None) is None
    other = LegacySourceBinding("example.other", "OTHER", "o:", "OTHER")
    cases = [
        (other, {"record": _relation("old_samples")}, ()),
        (BINDING, {"history": _relation("old_samples")}, ()),
        (BINDING, {"record": _relation("same"), "payload": _relation("same")}, ()),
        (BINDING, {"record": _relation("old_samples")}, (_mapping(table_name="elsewhere"),)),
    ]
    for binding, relations, entries in cases:
        adapter = adoption.LegacyAdapter(binding, relations, await _mappings(*entries))
        with pytest.raises(PluginArchiveError, match="archive_legacy_binding"):
            await adoption.adopt_legacy_archive(None, BINDING, adapter)


async def test_adoption_without_mappings_returns_the_bound_archive():
    relations = {"record": _relation("old_samples")}
    adapter = adoption.LegacyAdapter(BINDING, relations, await _mappings())
    archive = await adoption.adopt_legacy_archive(None, BINDING, adapter)
    assert archive == adoption.LegacyArchive(BINDING, relations)
    assert archive.evidence_table(PLUGIN, "record") == "old_samples"


# Reservation accounting.


def test_writes_need_a_started_reservation_and_stay_within_it(tmp_path):
    admission = _admission(_private_root(tmp_path))
    with admission.reserve(10) as lease:
        with pytest.raises(ArchiveCapacityError, match="archive_reservation_required"):
            admission.charge(lease, 1)
        admission.begin_write(lease)
        with pytest.raises(ArchiveCapacityError, match="archive_reservation_required"):
            admission.begin_write(lease)
        admission.charge(lease, 6)
        with pytest.raises(PluginArchiveError, match="archive_body_limit"):
            admission.charge(lease, 5)
        with pytest.raises(PluginArchiveError, match="archive_body_limit"):
            admission.charge(lease, -1)
        admission.charge(lease, 4)
    with pytest.raises(ArchiveCapacityError, match="archive_reservation_required"):
        admission.begin_write(lease)


async def test_payload_hold_is_charged_once_with_its_exact_size(tmp_path):
    admission = _admission(_private_root(tmp_path))
    with admission.reserve(10) as lease:
        with admission.hold_payload(lease, 6):
            # Only the holding task may start the write while the hold is open.
            admission.begin_write(lease)
            with pytest.raises(PluginArchiveError, match="archive_body_limit"):
                admission.charge(lease, 5)
            admission.charge(lease, 6)
            with pytest.raises(PluginArchiveError, match="archive_body_limit"):
                admission.charge(lease, 6)
        # The charged hold keeps its bytes: four remain.
        with pytest.raises(PluginArchiveError, match="archive_body_limit"):
            admission.charge(lease, 5)
        admission.charge(lease, 4)


async def test_uncharged_payload_hold_returns_its_bytes(tmp_path):
    admission = _admission(_private_root(tmp_path))
    with admission.reserve(10) as lease:
        with admission.hold_payload(lease, 8):
            with pytest.raises(ArchiveCapacityError, match="archive_reservation_required"):
                with admission.hold_payload(lease, 1):
                    pass
        with pytest.raises(PluginArchiveError, match="archive_body_limit"):
            with admission.hold_payload(lease, 11):
                pass
        with pytest.raises(ArchiveCapacityError, match="archive_reservation_required"):
            with admission.hold_payload(lease, 1, started=True):
                pass
        admission.begin_write(lease)
        admission.charge(lease, 10)


def test_full_queue_and_quota_refuse_new_reservations(tmp_path):
    admission = _admission(_private_root(tmp_path), slots=1)
    with admission.reserve(0):
        with pytest.raises(ArchiveCapacityError, match="archive_capacity"):
            with admission.reserve(0):
                pass
    with admission.reserve(0):
        pass


def test_replay_refuses_an_absent_body_and_translates_reader_limits():
    # A legacy relation without a body: no record, not a TypeError.
    absent = _row(body=None, legacy=True, content_hash=adoption.content_hash({"steps": [1]}))
    with pytest.raises(PluginArchiveError, match="archive_legacy_record_integrity"):
        records.replay_record(absent, BINDING, "steps")
    # Nesting past what the reader decodes: a replay limit, not a damaged record.
    deep = "[" * 20_000 + "0" + "]" * 20_000
    past = _row(body='{"steps": ' + deep + "}", legacy=True, content_hash="0" * 64)
    with pytest.raises(PluginArchiveError, match="archive_replay_record_limit"):
        records.replay_record(past, BINDING, "steps")


def test_replay_translates_an_envelope_too_deep_to_encode():
    # The deepest body that decodes and digests on its own; the record envelope around it nests
    # two levels more, which the encoder refuses on this interpreter's stack.
    depth = _deepest_encodable()
    body = json.loads("[" * depth + "0" + "]" * depth)
    row = _row(body="[" * depth + "0" + "]" * depth, legacy=True, content_hash="")
    row["content_hash"] = adoption.content_hash(body)
    with pytest.raises(PluginArchiveError, match="archive_replay_record_limit"):
        records.replay_record(row, BINDING, "steps")


def _deepest_encodable() -> int:
    low, high = 1, 200_000
    while low < high:
        middle = (low + high + 1) // 2
        try:
            json.dumps(json.loads("[" * middle + "0" + "]" * middle))
        except RecursionError:
            high = middle - 1
        else:
            low = middle
    return low
