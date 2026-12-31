"""Synthetic acceptance tests for the explicit bounded archive protocol."""

import base64
import hashlib
import json
import logging
import secrets
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID
from zoneinfo import ZoneInfo

import fit_factory
import pytest
from derived_records import DAY, T0, point, steps, store
from garmin_records import activity, store_page
from sqlalchemy import cast, event, literal, select
from sqlalchemy import update as sql_update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from support.archive_evidence import fit_witness, opaque_label, protected_witness
from support.health_transfer import receipts, started, tool

from app.core.config import Settings, get_settings
from app.core.fit import FIT_EXERCISE, FIT_FILE, FIT_HEART_RATE
from app.core.providers import FIT, GARMIN, GOOGLE
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminRawRecord
from app.models.health import (
    EnergyExpenditure,
    ExerciseSession,
    HeartRate,
    OxygenSaturation,
    ScalarMetric,
    Steps,
    Vo2Max,
)
from app.models.identity_tables import (
    RawHealthDataSupersession,
    RawSourceDevice,
    RawSourceSighting,
)
from app.models.state import RawHealthData
from app.services.archive import SleepChoice, record_choice, store_records
from app.services.interpretation import ArchiveQuery, refusal
from app.services.providers.fit_import import import_fit_bytes
from app.services.providers.fit_records import parse_fit
from app.services.providers.garmin_normalize import normalize_window
from app.services.umay.archive_cursor import (
    ArchiveCipher,
    ArchiveRefusal,
    BytesPosition,
    RecordOrder,
    RecordsPosition,
)
from app.services.umay.archive_rows import ArchivePlan, target_row
from app.services.umay.codex_bridge_filter import MAX_CLIENT_FRAME_BYTES
from app.services.umay.codex_health import read_health

PROTOCOL = {"archive_protocol": "bounded/1"}
INVENTORY = {"action": "inventory", **PROTOCOL}
UNDATED = {"action": "records", **PROTOCOL, "date_basis": "undated"}
EXTRA = "synthetic-extra"
PAGE = 65_536
CHUNK = 24_576
ENVELOPE = set(PROTOCOL) | {
    "action",
    "timezone",
    "provider",
    "data_type",
    "provider_scope",
    "next_offset",
    "next_cursor",
}
RECORD = {
    "provider",
    "data_type",
    "start",
    "end",
    "source_timezone",
    "payload",
    "evidence_id",
    "representation",
}
PROVIDERS = ["google", "garmin", "fit", "apple", "demo", "manual", "plugin"]


def dated(first=DAY, **filters):
    return {
        "action": "records",
        **PROTOCOL,
        "start_date": str(first),
        "end_date": str(first),
        **filters,
    }


def utc(value):
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def wire(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode()


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode()


def plain_witness(row):
    """A raw row's unkeyed version witness (what Google and unkeyed FIT records carry)."""
    return f"raw.google.{row.id}.{row.payload_hash}"


def listed_witness(row, *, settings=None):
    """The witness a listing sends: keyed for a FIT workout (round 4) and for a FIT record
    that names its device (D3), plain otherwise."""
    source = row.raw_json.get("dataSource") if isinstance(row.raw_json, dict) else None
    application = source.get("application") if isinstance(source, dict) else None
    named = isinstance(application, dict) and isinstance(application.get("packageName"), str)
    if row.data_type == FIT_EXERCISE.name or (row.data_type == FIT_HEART_RATE.name and named):
        return fit_witness("raw", row.id, row.payload_hash, settings=settings)
    return plain_witness(row)


def witness(row):
    return listed_witness(row)


def archive_row(number, payload, **fields):
    return RawHealthData(
        **(
            {
                "id": UUID(int=number),
                "data_type": EXTRA,
                "google_data_point_id": f"synthetic/{number}",
                "source_start_time": T0,
                "first_seen_at": T0,
                "last_seen_at": T0,
                "raw_json": payload,
                "payload_hash": hashlib.sha256(canonical(payload)).hexdigest(),
            }
            | fields
        )
    )


async def add_rows(sessions, *rows):
    async with sessions.begin() as session:
        session.add_all(rows)


async def import_activity(sessions, data):
    async with sessions.begin() as session:
        return await import_fit_bytes(session, data)


async def read(sessions, request):
    result = await read_health(sessions, request)
    assert len(wire(result)) <= PAGE
    return result


def assert_scope(page, surface, included):
    scope = page["provider_scope"]
    assert len(wire(scope)) <= 2_048
    assert set(scope) == {"version", "parts"}
    assert scope["version"] == "provider_scope/1"
    (part,) = scope["parts"]
    assert set(part) == {"surface", "included", "excluded"}
    assert part["surface"] == surface and part["included"] == included
    assert [row["provider"] for row in part["excluded"]] == [
        p for p in PROVIDERS if p not in included
    ]
    return {row["provider"]: row["reason"] for row in part["excluded"]}


async def pages(sessions, request, field):
    expected = ENVELOPE | (
        {"today", "streams"}
        if field == "streams"
        else {"date_basis", "start_date", "end_date", "records"}
    )
    if "type_match" in request:
        expected = expected | {"type_match"}
    cursor = None
    emitted = 0
    for _ in range(32):
        reply = await read(
            sessions, request if cursor is None else dict(request, cursor=cursor, limit=2)
        )
        assert set(reply) == expected
        cursor = reply["next_cursor"]
        emitted += len(reply[field])
        yield from_page(reply, field)
        if cursor is None:
            assert reply["next_offset"] is None
            return
        assert reply[field] and reply["next_offset"] == emitted
        assert cursor.startswith("ap1.") and len(cursor) <= 2_048
    pytest.fail("listing did not reach EOF")


def from_page(reply, field, *, policies=None):
    items = reply[field]
    fields = (
        RECORD
        if field == "records"
        else {"provider", "data_type", "first", "last", "count", "undated_count"}
    )
    for item in items:
        expected = fields
        if field == "streams":
            if reply["provider"] not in ("google", "fit"):
                expected = expected | {"metric_aliases"}
            if item["provider"] in ("garmin", "apple"):
                expected = expected | {"first_source_day", "last_source_day"}
        else:
            if item["provider"] in ("garmin", "apple"):
                expected = expected | {"source_day", "projection_quarantined"}
            if item["provider"] == "apple":
                expected = expected | {"apple_channel", "apple_kind"}
            policy = (policies or {}).get(item["evidence_id"])
            if policy:
                expected = expected | {"payload_policy"}
                assert item["payload_policy"] == policy
            elif item["provider"] == "fit" and "payload_policy" in item:
                # A parsed FIT record's device name leaves only as its keyed label (D3).
                assert item["data_type"] in (FIT_EXERCISE.name, FIT_HEART_RATE.name)
                assert item["payload_policy"] == "fit_device_names_keyed"
                assert item["representation"] != "raw"
                expected = expected | {"payload_policy"}
        if item["provider"] == "demo":
            expected = expected | {"synthetic"}
            assert item["synthetic"] is True
        if field == "records" and item["provider"] == "plugin":
            expected = expected | {"plugin_id", "plugin_channel", "payload_policy"}
            assert item["payload_policy"] == "plugin_health_fields_only"
        assert set(item) == expected
    return items


async def listing(sessions, request, field="records"):
    return [item async for page in pages(sessions, request, field) for item in page]


async def assert_refusal(sessions, request, code):
    assert await read(sessions, request) == PROTOCOL | {
        "error": "archive_page_refused",
        "code": code,
    }


async def hold_steps(sessions):
    await store(sessions, "steps", *(steps(name) for name in ("old", "holder", "quarantined")))
    async with sessions.begin() as session:
        rows = {
            r.google_data_point_id.rsplit("/", 1)[-1]: r
            for r in await session.scalars(select(RawHealthData))
        }
        hidden = await session.scalar(
            select(Steps).where(
                Steps.google_data_point_id == rows["quarantined"].google_data_point_id
            )
        )
        assert hidden is not None
        hidden.is_quarantined = True
        old, holder = rows["old"], rows["holder"]
        signature = "a" * 64
        session.add(
            RawHealthDataSupersession(
                old_raw_id=old.id,
                new_raw_id=holder.id,
                data_type="steps",
                old_google_data_point_id=old.google_data_point_id,
                new_google_data_point_id=holder.google_data_point_id,
                reason="duplicate",
                same_reading=True,
                old_fingerprint=signature,
                new_fingerprint=signature,
                new_payload_hash=holder.payload_hash,
            )
        )
    return old, holder


async def test_inventory_and_records_share_typed_current_set(sessions):
    old, holder = await hold_steps(sessions)
    await add_rows(
        sessions,
        archive_row(1, {"value": 0}),
        archive_row(2, {"present": False}, source_start_time=None, source_end_time=T0),
        archive_row(3, {"excluded": "raw"}, is_quarantined=True),
        archive_row(4, {"excluded": "deleted"}, source_deleted_at=T0),
    )
    data = fit_factory.activity()
    imported = await import_activity(sessions, data)
    repeated = await import_activity(sessions, data)
    assert imported.sha256 == repeated.sha256 and repeated.unchanged == 3
    stream_list = await listing(sessions, dict(INVENTORY, limit=1), "streams")
    by_type = {(s["provider"], s["data_type"]): s for s in stream_list}
    expected = {
        ("fit", FIT_FILE.name): (1, 1, None, None),
        ("fit", FIT_EXERCISE.name): (1, 0, utc(fit_factory.START), utc(fit_factory.START)),
        ("fit", FIT_HEART_RATE.name): (
            2,
            0,
            utc(fit_factory.START),
            utc(fit_factory.START + timedelta(seconds=1)),
        ),
        ("google", EXTRA): (2, 1, utc(T0), utc(T0)),
        ("google", "steps"): (1, 0, utc(T0), utc(T0)),
    }
    assert list(by_type) == sorted(expected)
    assert {
        key: tuple(s[name] for name in ("count", "undated_count", "first", "last"))
        for key, s in by_type.items()
    } == expected
    assert await listing(sessions, dict(INVENTORY, data_type=EXTRA.upper()), "streams") == []
    all_records = (
        await listing(sessions, dated())
        + await listing(sessions, dated(fit_factory.START.date()))
        + await listing(sessions, UNDATED)
    )
    assert len({r["evidence_id"] for r in all_records}) == sum(s[0] for s in expected.values())
    request = dated(data_type="steps")
    assert [r["evidence_id"] for r in await listing(sessions, request)] == [witness(holder)]
    for deleted_at, expected_row in [(T0, old), (None, holder)]:
        async with sessions.begin() as session:
            current = await session.get(RawHealthData, holder.id)
            current.source_deleted_at = deleted_at
        assert [r["evidence_id"] for r in await listing(sessions, request)] == [
            witness(expected_row)
        ]
    excluded = assert_scope(
        await read(sessions, dict(INVENTORY, provider="garmin")), "archive_inventory", ["garmin"]
    )
    assert excluded["google"] == excluded["fit"] == "outside_requested_provider"
    assert excluded["apple"] == "outside_requested_provider"
    assert (await read(sessions, dict(INVENTORY, provider="garmin")))["streams"] == []
    empty = await read(sessions, dated(data_type="not-present"))
    assert empty["records"] == []
    assert (
        assert_scope(empty, "archive_records", ["google", "garmin", "apple", "plugin"])["fit"]
        == "outside_requested_data_type"
    )

    seed = direct_garmin(1, "steps", str(DAY), {"totalSteps": 0})
    await add_rows(sessions, seed)
    (entry,) = (await read(sessions, dated(provider="garmin", data_type="steps")))["records"]
    assert entry["evidence_id"] == direct_witness("garmin", seed)


async def check_fit_extraction_quarantine(sessions, manufacturer):
    imported = await import_activity(sessions, fit_factory.activity(manufacturer=manufacturer))
    window = fit_factory.START.date()
    requests = [dated(window, limit=1, **filters) for filters in ({}, {"provider": "fit"})]
    cursors = [(await read(sessions, request))["next_cursor"] for request in requests]
    assert all(cursors)
    async with sessions.begin() as writer:
        for model, native, count in (
            (ExerciseSession, FIT_EXERCISE.name, 1),
            (HeartRate, FIT_HEART_RATE.name, 2),
        ):
            matched = (
                await writer.scalars(
                    select(model)
                    .join(
                        RawHealthData,
                        RawHealthData.google_data_point_id == model.google_data_point_id,
                    )
                    .where(RawHealthData.data_type == native)
                )
            ).all()
            assert len(matched) == count
            for row in matched:
                row.is_quarantined = True

    for request, cursor in zip(requests, cursors, strict=True):
        assert await listing(sessions, request) == []
        await assert_refusal(sessions, dict(request, cursor=cursor), "stale_cursor")
        chat, socket, bridge = await started(sessions)
        reply, success = await tool(chat, bridge, request)
        assert success and reply["records"] == []
        assert receipts(socket)[-1]["calls"][-1]["counts"]["raw_records"] == 0
    for filters in ({}, {"provider": "fit"}):
        streams = await listing(sessions, INVENTORY | filters, "streams")
        assert [(row["data_type"], row["count"]) for row in streams] == [(FIT_FILE.name, 1)]
        (file,) = await listing(sessions, UNDATED | filters)
        (stored,) = (await fit_file_rows(sessions)).values()
        assert stored.raw_json[FIT_FILE.json_key]["sha256"] == imported.sha256
        assert file["representation"] == "fit_file"
        assert {key: file[key] for key in ("evidence_id", "payload")} == fit_descriptor(stored)
    for kind in (FIT_EXERCISE.name, FIT_HEART_RATE.name):
        assert await listing(sessions, dated(window, data_type=kind)) == []
        assert await listing(sessions, dict(INVENTORY, data_type=kind), "streams") == []


@pytest.mark.parametrize("manufacturer", [1, 255], ids=["garmin", "fit"])
async def test_fit_extraction_quarantine_keeps_only_file(sessions, manufacturer):
    await check_fit_extraction_quarantine(sessions, manufacturer)


async def check_scalar_interval_quarantine(sessions):
    item = steps("open-interval")
    del item["steps"]["interval"]["endTime"]
    item["padding"] = "x" * PAGE
    await store(sessions, "steps", item, steps("closed", start=T0 + timedelta(hours=1)))
    requests = [dated(limit=1), dated(limit=1, data_type="steps")]
    continuations = []
    for request in requests:
        page = await read(sessions, request)
        (descriptor,) = page["records"]
        assert descriptor["representation"] == "json_descriptor"
        byte_cursor = descriptor["payload"]["chunk_cursor"]
        chunk = await read(sessions, dict(request, cursor=byte_cursor))
        assert chunk["records"][0]["evidence_id"] == descriptor["evidence_id"]
        continuations.append((page["next_cursor"], byte_cursor))
    async with sessions.begin() as writer:
        scalar = (await writer.scalars(select(ScalarMetric))).one()
        raw = (
            await writer.scalars(
                select(RawHealthData).where(
                    RawHealthData.data_type == scalar.data_type,
                    RawHealthData.google_data_point_id == scalar.google_data_point_id,
                )
            )
        ).one()
        assert raw.raw_json == item and not raw.is_quarantined
        scalar.is_quarantined = True
    for filters in ({}, {"data_type": "steps"}):
        (stream,) = await listing(sessions, INVENTORY | filters, "streams")
        (record,) = await listing(sessions, dated(**filters))
        assert stream["count"] == 1
        assert record["evidence_id"] != witness(raw)
    for request, cursors in zip(requests, continuations, strict=True):
        for cursor in cursors:
            assert cursor
            await assert_refusal(sessions, dict(request, cursor=cursor), "stale_cursor")


async def test_exact_type_filter_keeps_scalar_quarantine(sessions):
    await check_scalar_interval_quarantine(sessions)


async def check_projection_collision(sessions, model, sibling, quarantined, *, withhold_both=False):
    async with sessions.begin() as writer:
        normalized = (await writer.scalars(select(model))).one()
        raws = {
            row.data_type: row
            for row in await writer.scalars(
                select(RawHealthData).where(
                    RawHealthData.google_data_point_id == normalized.google_data_point_id
                )
            )
        }
        assert raws.keys() == {sibling, quarantined}
        normalized.is_quarantined = True
    expected = raws[sibling]
    request = dated(expected.source_start_time.date())
    all_records = await listing(sessions, request)
    all_streams = await listing(sessions, INVENTORY, "streams")
    for kind in (sibling, quarantined):
        records = await listing(sessions, dict(request, data_type=kind))
        streams = await listing(sessions, dict(INVENTORY, data_type=kind), "streams")
        assert records == [row for row in all_records if row["data_type"] == kind]
        assert streams == [row for row in all_streams if row["data_type"] == kind]
        visible = kind == sibling and not withhold_both
        assert [row["count"] for row in streams] == ([1] if visible else [])
        assert [(row["evidence_id"], row["payload"]) for row in records] == (
            [(witness(expected), expected.raw_json)] if visible else []
        )


async def check_vo2_projection_ownership(sessions):
    for kind, body in (
        ("run-vo2-max", {"comment": "unmeasured sample"}),
        ("daily-vo2-max", {"vo2Max": 45}),
    ):
        await store(
            sessions,
            kind,
            point(kind, "one", {"date": str(DAY), **body}) | {"name": "synthetic/shared-vo2"},
        )
    await check_projection_collision(sessions, Vo2Max, "run-vo2-max", "daily-vo2-max")


async def test_quarantined_vo2_projection_keeps_other_native_type(sessions):
    await check_vo2_projection_ownership(sessions)


async def check_fit_projection_ownership(sessions):
    await import_activity(sessions, fit_factory.activity())
    async with sessions() as reader:
        extraction = (await reader.scalars(select(ExerciseSession.google_data_point_id))).one()
    body = {"interval": {"startTime": fit_factory.START.isoformat()}, "value": 7}
    await store(sessions, "exercise", point("exercise", "one", body) | {"name": extraction})
    await check_projection_collision(
        sessions, ExerciseSession, "exercise", FIT_EXERCISE.name, withhold_both=True
    )


async def test_quarantined_fit_projection_withholds_same_key_google_exercise(sessions):
    await check_fit_projection_ownership(sessions)


async def energy_collision(sessions):
    source = "synthetic/shared-energy"
    for kind, complete in (("active-energy-burned", False), ("total-calories", True)):
        interval = {"startTime": utc(T0)}
        if complete:
            interval["endTime"] = utc(T0 + timedelta(hours=1))
        item = point(kind, "one", {"interval": interval, "kcal": 7})
        await store(sessions, kind, item | {"name": source, "padding": "x" * PAGE})
    async with sessions() as reader:
        scalar = (await reader.scalars(select(ScalarMetric))).one()
        energy = (await reader.scalars(select(EnergyExpenditure))).one()
        rows = (await reader.scalars(select(RawHealthData))).all()
    assert scalar.google_data_point_id == energy.google_data_point_id == source
    assert scalar.data_type == "active-energy-burned" and not scalar.is_quarantined
    assert {row.data_type: row.source_end_time is not None for row in rows} == {
        "active-energy-burned": False,
        "total-calories": True,
    }
    assert all(row.google_data_point_id == source and not row.is_quarantined for row in rows)
    return rows


async def assert_energy_lookup(sessions, request, rows, withheld):
    plan = ArchivePlan.from_query(ArchiveQuery.model_validate(request))
    async with sessions() as reader:
        plan = await plan.with_ownership(reader)
        for raw in rows:
            target = RecordOrder(provider="google", data_type=raw.data_type, start=T0, id=raw.id)
            body = (
                await reader.execute(plan.admitted(reader, target, raw.payload_hash))
            ).one_or_none()
            if withheld:
                assert body is None
                with pytest.raises(ArchiveRefusal, match="^invalid_cursor$"):
                    await target_row(reader, plan, target)
            else:
                assert body == (raw.raw_json,)
                record = await target_row(reader, plan, target)
                assert record.order == target and record.payload_hash == raw.payload_hash


def without_chunk_cursor(record):
    if record["representation"] != "json_descriptor":
        return record
    payload = {name: value for name, value in record["payload"].items() if name != "chunk_cursor"}
    return record | {"payload": payload}


async def assert_energy_membership(sessions, collided, anchors, *, withheld):
    visible = anchors if withheld else [*anchors, *collided]
    all_records = await listing(sessions, dated())
    all_streams = await listing(sessions, INVENTORY, "streams")
    assert {row["evidence_id"] for row in all_records} == {witness(row) for row in visible}
    assert {row["data_type"]: row["count"] for row in all_streams} == Counter(
        row.data_type for row in visible
    )
    await assert_energy_lookup(sessions, dated(), collided, withheld)
    for raw in collided:
        kind = raw.data_type
        request = dated(data_type=kind)
        # A descriptor's byte cursor is bound to the filters of its own query.
        assert [without_chunk_cursor(row) for row in await listing(sessions, request)] == [
            without_chunk_cursor(row) for row in all_records if row["data_type"] == kind
        ]
        assert await listing(sessions, dict(INVENTORY, data_type=kind), "streams") == [
            row for row in all_streams if row["data_type"] == kind
        ]
        await assert_energy_lookup(sessions, request, [raw], withheld)


async def check_ambiguous_energy_quarantine(sessions):
    collided = await energy_collision(sessions)
    anchors = [
        archive_row(
            i, {"sample": i}, data_type=raw.data_type, source_start_time=T0 + timedelta(hours=2)
        )
        for i, raw in enumerate(collided, start=1)
    ]
    await add_rows(sessions, *anchors)
    await assert_energy_membership(sessions, collided, anchors, withheld=False)
    inventory = dict(INVENTORY, limit=1)
    inventory_cursor = (await read(sessions, inventory))["next_cursor"]
    assert inventory_cursor
    pending = [dict(inventory, cursor=inventory_cursor)]
    for filters in ({}, *({"data_type": raw.data_type} for raw in collided)):
        request = dated(limit=1, **filters)
        list_cursor = (await read(sessions, request))["next_cursor"]
        assert list_cursor
        pending.append(dict(request, cursor=list_cursor))
        descriptors = [
            row
            for row in await listing(sessions, request)
            if row["representation"] == "json_descriptor"
        ]
        assert len(descriptors) == (1 if filters else 2)
        for record in descriptors:
            resume = dict(request, cursor=record["payload"]["chunk_cursor"])
            (chunk,) = (await read(sessions, resume))["records"]
            assert chunk["evidence_id"] == record["evidence_id"]
            pending.append(resume)
    async with sessions.begin() as writer:
        (await writer.scalars(select(EnergyExpenditure))).one().is_quarantined = True
    await assert_energy_membership(sessions, collided, anchors, withheld=True)
    for resume in pending:
        await assert_refusal(sessions, resume, "stale_cursor")
    async with sessions.begin() as writer:
        (await writer.scalars(select(EnergyExpenditure))).one().is_quarantined = False
    await assert_energy_membership(sessions, collided, anchors, withheld=False)


async def test_ambiguous_energy_quarantine_withholds_both_native_types(sessions):
    await check_ambiguous_energy_quarantine(sessions)


async def write_fit_exercise(sessions, name, interval, platform, padding=""):
    item = {
        "name": name,
        "dataSource": {"platform": platform},
        FIT_EXERCISE.json_key: {"interval": interval, "value": 7},
        "padding": padding,
    }
    async with sessions.begin() as writer:
        assert (await store_records(writer, FIT_EXERCISE, [item])).normalized == 1
        return (
            await writer.scalars(
                select(RawHealthData).where(
                    RawHealthData.data_type == FIT_EXERCISE.name,
                    RawHealthData.google_data_point_id == name,
                )
            )
        ).one()


async def assert_collision_lookup(sessions, request, targets, withheld):
    plan = ArchivePlan.from_query(ArchiveQuery.model_validate(request))
    async with sessions() as reader:
        plan = await plan.with_ownership(reader)
        for raw in targets:
            target = RecordOrder(
                provider="fit" if raw.data_type == FIT_EXERCISE.name else "google",
                data_type=raw.data_type,
                start=raw.source_start_time.replace(tzinfo=UTC),
                id=raw.id,
            )
            body = (
                await reader.execute(plan.admitted(reader, target, raw.payload_hash))
            ).one_or_none()
            if withheld:
                assert body is None
                with pytest.raises(ArchiveRefusal, match="^invalid_cursor$"):
                    await target_row(reader, plan, target)
            else:
                assert body == (raw.raw_json,)
                record = await target_row(reader, plan, target)
                assert record.order == target and record.payload_hash == raw.payload_hash


async def assert_collision_population(sessions, targets, anchors=(), *, withheld=False):
    request = dated(targets[0].source_start_time.date())
    records = await listing(sessions, request)
    streams = await listing(sessions, INVENTORY, "streams")
    visible = anchors if withheld else [*anchors, *targets]
    assert {row["evidence_id"] for row in records} == {listed_witness(row) for row in visible}
    assert {(row["provider"], row["data_type"]): row["count"] for row in streams} == Counter(
        (
            "fit"
            if row.data_type in (FIT_FILE.name, FIT_EXERCISE.name, FIT_HEART_RATE.name)
            else "google",
            row.data_type,
        )
        for row in visible
    )
    await assert_collision_lookup(sessions, request, targets, withheld)
    for raw in targets:
        kind = raw.data_type
        typed = dict(request, data_type=kind)
        assert [without_chunk_cursor(row) for row in await listing(sessions, typed)] == [
            without_chunk_cursor(row) for row in records if row["data_type"] == kind
        ]
        assert await listing(sessions, dict(INVENTORY, data_type=kind), "streams") == [
            row for row in streams if row["data_type"] == kind
        ]
        await assert_collision_lookup(sessions, typed, [raw], withheld)


async def collision_cursors(sessions, targets):
    inventory = dict(INVENTORY, limit=1)
    cursor = (await read(sessions, inventory))["next_cursor"]
    assert cursor
    pending = [dict(inventory, cursor=cursor)]
    for filters in ({}, *({"data_type": raw.data_type} for raw in targets)):
        request = dated(targets[0].source_start_time.date(), limit=1, **filters)
        page = await read(sessions, request)
        assert page["next_cursor"]
        pending.append(dict(request, cursor=page["next_cursor"]))
        descriptors = [
            row
            for row in await listing(sessions, request)
            if row["representation"] == "json_descriptor"
        ]
        assert len(descriptors) == (1 if filters else 2)
        for descriptor in descriptors:
            resume = dict(request, cursor=descriptor["payload"]["chunk_cursor"])
            (chunk,) = (await read(sessions, resume))["records"]
            assert chunk["evidence_id"] == descriptor["evidence_id"]
            pending.append(resume)
    return pending


async def write_cross_channel_exercises(sessions, scalar, fit_first):
    source = "synthetic/shared-exercise"
    if scalar:
        model = ScalarMetric
        start = T0
        interval = {"startTime": utc(start)}
        fit_item = {
            "dataSource": {"platform": FIT},
            FIT_EXERCISE.json_key: {"interval": interval, "value": 7},
        }
    else:
        model = ExerciseSession
        start = fit_factory.START
        interval = {"startTime": utc(start), "endTime": utc(start + timedelta(hours=2))}
        (fit_item,) = parse_fit(fit_factory.activity()).records[FIT_EXERCISE]
    google_item = point(
        "exercise", "one", {"interval": interval, "value": 91, "exerciseType": "INVENTED"}
    ) | {"name": source}
    order = [(FIT_EXERCISE, fit_item | {"name": source}), (None, google_item)]
    if not fit_first:
        order.reverse()
    projections = []
    for spec, item in order:
        payload = item | {"padding": "x" * PAGE}
        if spec is None:
            assert (await store(sessions, "exercise", payload)).normalized == 1
        else:
            async with sessions.begin() as writer:
                assert (await store_records(writer, spec, [payload])).normalized == 1
        async with sessions() as reader:
            projections.append((await reader.scalars(select(model))).one())
    original, replaced = projections
    assert original.id == replaced.id
    if scalar:
        assert (original.value, replaced.value) == ((7, 91) if fit_first else (91, 7))
    else:
        assert (original.exercise_type, replaced.exercise_type) == (
            ("RUNNING", "INVENTED") if fit_first else ("INVENTED", "RUNNING")
        )
    async with sessions() as reader:
        raws = (await reader.scalars(select(RawHealthData))).all()
    assert {raw.data_type for raw in raws} == {"exercise", FIT_EXERCISE.name}
    assert all(raw.google_data_point_id == source for raw in raws)
    return replaced, raws


async def set_projection_quarantine(sessions, row, enabled):
    async with sessions.begin() as writer:
        (await writer.get(type(row), row.id)).is_quarantined = enabled


async def check_cross_channel_exercise_quarantine(sessions, scalar, fit_first):
    projection, targets = await write_cross_channel_exercises(sessions, scalar, fit_first)
    anchors = [
        archive_row(
            i,
            {"sample": i},
            data_type=raw.data_type,
            source_start_time=raw.source_start_time + timedelta(hours=3),
        )
        for i, raw in enumerate(targets, start=1)
    ]
    await add_rows(sessions, *anchors)
    await assert_collision_population(sessions, targets, anchors)
    pending = await collision_cursors(sessions, targets)
    await set_projection_quarantine(sessions, projection, True)
    await assert_collision_population(sessions, targets, anchors, withheld=True)
    for resume in pending:
        await assert_refusal(sessions, resume, "stale_cursor")
    await set_projection_quarantine(sessions, projection, False)
    await assert_collision_population(sessions, targets, anchors)


@pytest.mark.parametrize("scalar", [False, True], ids=["dedicated", "scalar"])
@pytest.mark.parametrize("fit_first", [True, False], ids=["fit-first", "google-first"])
async def test_quarantined_cross_channel_exercise_withholds_both(sessions, scalar, fit_first):
    await check_cross_channel_exercise_quarantine(sessions, scalar, fit_first)


async def _write_garmin_shared_claim(sessions, kind, source):
    if kind == "activities":
        await write_fit_exercise(sessions, source, {"startTime": utc(T0)}, FIT)
    else:
        item = point("oxygen-saturation", "one", {"date": str(DAY), "note": "sample unavailable"})
        result = await store(sessions, "oxygen-saturation", item | {"name": source})
        assert result.normalization_skipped == 1


async def _assert_sole_garmin_flag(sessions, direct, kind):
    unaffected = dated(provider="google", data_type=EXTRA)
    before_flag = await read(sessions, unaffected)
    await set_projection_quarantine(sessions, direct, True)
    (labelled,) = (await read(sessions, dated(provider="garmin", data_type=kind)))["records"]
    assert labelled["projection_quarantined"] is True
    assert wire(await read(sessions, unaffected)) == wire(before_flag)
    await set_projection_quarantine(sessions, direct, False)


async def check_direct_garmin_quarantine(sessions, kind, *, shared_first=False):
    if kind == "activities":
        await store_page(sessions, kind, [activity(37, DAY)], T0)
        model, origin = ExerciseSession, "activities:37"
    else:
        await store_page(sessions, kind, [{"calendarDate": str(DAY), "averageSpO2": 97}], T0)
        model, origin = OxygenSaturation, f"spo2:{DAY}"
    source = f"garmin:{origin}:v2"
    if shared_first:
        await _write_garmin_shared_claim(sessions, kind, source)
    async with sessions.begin() as writer:
        await normalize_window(writer, DAY, DAY)
        direct = (await writer.scalars(select(model))).one()
    assert (direct.provider, direct.source_record_id) == (GARMIN, origin)
    assert source == direct.google_data_point_id
    anchor = archive_row(212, {"anchor": True})
    await add_rows(sessions, anchor)
    if not shared_first:
        await _assert_sole_garmin_flag(sessions, direct, kind)
        await _write_garmin_shared_claim(sessions, kind, source)
    async with sessions() as reader:
        targets = (
            await reader.scalars(
                select(RawHealthData).where(RawHealthData.google_data_point_id == source)
            )
        ).all()
    assert len(targets) == 1 and targets[0].google_data_point_id == source
    async with sessions() as reader:
        raw = (await reader.scalars(select(GarminRawRecord))).one()
    shared = targets[0]
    shared_channel = "fit" if kind == "activities" else "google"
    direct_request = dated(provider="garmin", data_type=kind)
    shared_request = dated(provider=shared_channel, data_type=shared.data_type)
    for enabled in (False, True, False):
        await set_projection_quarantine(sessions, direct, enabled)
        expected = set() if enabled else {witness(shared), direct_witness("garmin", raw)}
        all_rows = await listing(sessions, dated())
        assert {entry["evidence_id"] for entry in all_rows} == expected | {witness(anchor)}
        assert {entry["evidence_id"] for entry in await listing(sessions, direct_request)} == (
            set() if enabled else {direct_witness("garmin", raw)}
        )
        assert {entry["evidence_id"] for entry in await listing(sessions, shared_request)} == (
            set() if enabled else {witness(shared)}
        )
        await assert_collision_lookup(sessions, shared_request, [shared], enabled)
        streams = await listing(sessions, INVENTORY, "streams")
        assert {(r["provider"], r["data_type"]): r["count"] for r in streams} == (
            {("google", EXTRA): 1}
            if enabled
            else {
                ("google", EXTRA): 1,
                (shared_channel, shared.data_type): 1,
                ("garmin", kind): 1,
            }
        )
        for provider, native in (("garmin", kind), (shared_channel, shared.data_type)):
            expected_rows = [
                r["evidence_id"]
                for r in all_rows
                if r["provider"] == provider and r["data_type"] == native
            ]
            exact = {"type_match": "native"} if provider == "garmin" else {}
            typed = dated(provider=provider, data_type=native, **exact)
            assert [r["evidence_id"] for r in await listing(sessions, typed)] == expected_rows
            typed_inventory = dict(INVENTORY, provider=provider, data_type=native)
            groups = await listing(sessions, typed_inventory, "streams")
            assert [(r["provider"], r["data_type"], r["count"]) for r in groups] == [
                (r["provider"], r["data_type"], r["count"])
                for r in streams
                if r["provider"] == provider and r["data_type"] == native
            ]


@pytest.mark.parametrize("kind", ["activities", "spo2"])
@pytest.mark.parametrize("shared_first", [False, True])
async def test_direct_garmin_quarantine_keeps_bounded_record(sessions, kind, shared_first):
    await check_direct_garmin_quarantine(sessions, kind, shared_first=shared_first)


async def check_fit_scalar_ownership(sessions, platform, large):
    start = {"startTime": T0.isoformat()}
    raw = await write_fit_exercise(
        sessions, "synthetic/open", start, platform, "x" * PAGE if large else ""
    )
    anchor = await write_fit_exercise(
        sessions,
        "synthetic/complete",
        {
            "startTime": (T0 + timedelta(hours=1)).isoformat(),
            "endTime": (T0 + timedelta(hours=2)).isoformat(),
        },
        platform,
    )
    requests = [dated(limit=1), dated(limit=1, provider="fit", data_type=FIT_EXERCISE.name)]
    pending = []
    for request in requests:
        before = await read(sessions, request)
        (record,) = before["records"]
        assert record["evidence_id"] == witness(raw)
        cursors = [before["next_cursor"]]
        if large:
            assert record["representation"] == "json_descriptor"
            cursors.append(record["payload"]["chunk_cursor"])
        pending.append(cursors)
    async with sessions.begin() as writer:
        scalar = (await writer.scalars(select(ScalarMetric))).one()
        assert (scalar.data_type, scalar.provider, scalar.google_data_point_id) == (
            "exercise",
            platform,
            raw.google_data_point_id,
        )
        scalar.is_quarantined = True
    for request, cursors in zip(requests, pending, strict=True):
        filters = {name: request[name] for name in ("provider", "data_type") if name in request}
        (stream,) = await listing(sessions, INVENTORY | filters, "streams")
        (record,) = await listing(sessions, request)
        assert stream["count"] == 1
        assert record["evidence_id"] == witness(anchor)
        for cursor in cursors:
            assert cursor
            await assert_refusal(sessions, dict(request, cursor=cursor), "stale_cursor")


@pytest.mark.parametrize(("platform", "large"), [(FIT, False), (FIT, True), (GARMIN, True)])
async def test_quarantined_fit_scalar_expires_list_and_byte_cursors(sessions, platform, large):
    await check_fit_scalar_ownership(sessions, platform, large)


async def test_quarantined_fit_scalar_disqualifies_supersession_holder(sessions):
    holder = await write_fit_exercise(sessions, "synthetic/holder", {"startTime": utc(T0)}, FIT)
    original = archive_row(1, {"sample": 7}, data_type=FIT_EXERCISE.name)
    await add_rows(sessions, original)
    fingerprint = "a" * 64
    async with sessions.begin() as writer:
        writer.add(
            RawHealthDataSupersession(
                old_raw_id=original.id,
                new_raw_id=holder.id,
                data_type=FIT_EXERCISE.name,
                old_google_data_point_id=original.google_data_point_id,
                new_google_data_point_id=holder.google_data_point_id,
                reason="duplicate",
                same_reading=True,
                old_fingerprint=fingerprint,
                new_fingerprint=fingerprint,
                new_payload_hash=holder.payload_hash,
            )
        )
    request = dated(provider="fit", data_type=FIT_EXERCISE.name)
    assert [row["evidence_id"] for row in await listing(sessions, request)] == [witness(holder)]
    async with sessions.begin() as writer:
        scalar = (await writer.scalars(select(ScalarMetric))).one()
        scalar.is_quarantined = True
    assert [row["evidence_id"] for row in await listing(sessions, request)] == [witness(original)]


def steps_link(old, holder, old_fingerprint, new_fingerprint):
    return RawHealthDataSupersession(
        old_raw_id=old.id,
        new_raw_id=holder.id,
        data_type="steps",
        old_google_data_point_id=old.google_data_point_id,
        new_google_data_point_id=holder.google_data_point_id,
        reason="duplicate",
        same_reading=True,
        old_fingerprint=old_fingerprint,
        new_fingerprint=new_fingerprint,
        new_payload_hash=holder.payload_hash,
    )


async def check_supersession_availability(sessions):
    later = T0 + timedelta(days=1)
    await store(
        sessions,
        "steps",
        steps("original"),
        steps("first-holder", start=later),
        steps("second-holder", start=later),
        steps("anchor-a"),
        steps("anchor-b"),
    )
    await add_rows(sessions, archive_row(1, {}))
    one, two = "a" * 64, "b" * 64
    async with sessions.begin() as writer:
        rows = {
            row.google_data_point_id.rsplit("/", 1)[-1]: row
            for row in await writer.scalars(
                select(RawHealthData).where(RawHealthData.data_type == "steps")
            )
        }
        original, first, second = (
            rows[name] for name in ("original", "first-holder", "second-holder")
        )
        writer.add(steps_link(original, first, one, one))

    requests = [dated(limit=1), dated(data_type="steps", limit=1), dict(INVENTORY, limit=1)]

    async def cursors():
        return [(await read(sessions, request))["next_cursor"] for request in requests]

    async def check_page(visible, previous=()):
        for request, cursor in zip(requests[: len(previous)], previous, strict=True):
            assert cursor
            await assert_refusal(sessions, dict(request, cursor=cursor), "stale_cursor")
        for filters in ({}, {"data_type": "steps"}):
            short = await listing(sessions, dated(**filters))
            wide = await listing(sessions, dated(end_date=str(later.date()), **filters))
            streams = await listing(sessions, INVENTORY | filters, "streams")
            assert (witness(original) in {row["evidence_id"] for row in short}) is visible
            assert Counter((row["provider"], row["data_type"]) for row in wide) == {
                (row["provider"], row["data_type"]): row["count"] for row in streams
            }

    async def quarantine(flag):
        async with sessions.begin() as writer:
            row = (
                await writer.scalars(
                    select(Steps).where(Steps.google_data_point_id == first.google_data_point_id)
                )
            ).one()
            row.is_quarantined = flag

    async def mark_second_deleted(when):
        async with sessions.begin() as writer:
            row = await writer.get_one(RawHealthData, second.id)
            row.source_deleted_at = when

    def device(fingerprint, name):
        return RawSourceDevice(
            data_type="steps", fingerprint=fingerprint, device=name, decided_at=T0
        )

    await check_page(False)
    for flag in (True, False):
        previous = await cursors()
        await quarantine(flag)
        await check_page(flag, previous)
    async with sessions.begin() as writer:
        writer.add_all([steps_link(original, second, one, two), device(one, one), device(two, one)])
    await quarantine(True)
    await check_page(False)
    for when in (T0, None):
        previous = await cursors()
        await mark_second_deleted(when)
        await check_page(when is not None, previous)
    previous = await cursors()
    async with sessions.begin() as writer:
        writer.add(device(two, two))
    await check_page(True, previous)


async def test_last_available_supersession_holder_controls_membership(sessions):
    await check_supersession_availability(sessions)


async def test_exact_native_type_returns_same_witnesses_as_all_channels(sessions):
    item = steps("open-interval")
    del item["steps"]["interval"]["endTime"]
    await store(sessions, "steps", item, steps("closed"))
    await import_activity(sessions, fit_factory.activity())
    await add_rows(sessions, archive_row(1, {}))
    async with sessions.begin() as writer:
        scalar = (await writer.scalars(select(ScalarMetric))).one()
        scalar.is_quarantined = True
        native_types = (await writer.scalars(select(RawHealthData.data_type).distinct())).all()
    assert set(native_types) == {
        "steps",
        EXTRA,
        FIT_FILE.name,
        FIT_EXERCISE.name,
        FIT_HEART_RATE.name,
    }

    for request in (INVENTORY, dated(), dated(fit_factory.START.date()), UNDATED):
        field = "streams" if request["action"] == "inventory" else "records"
        unfiltered = await listing(sessions, request, field)
        for kind in native_types:
            options = (
                {"type_match": "native"}
                if kind
                in {
                    "steps",
                    "sleep",
                    "daily-resting-heart-rate",
                    "daily-heart-rate-variability",
                    "daily-oxygen-saturation",
                }
                else {}
            )
            typed = await listing(sessions, dict(request, data_type=kind, **options), field)
            assert typed == [item for item in unfiltered if item["data_type"] == kind], kind


async def test_default_page_keeps_alternatives_and_tied_times(sessions):
    await import_activity(sessions, fit_factory.activity())
    start = fit_factory.START
    local = ZoneInfo("Europe/Paris")
    dst_day = datetime(2026, 10, 25, tzinfo=local)
    left, right = dst_day.astimezone(UTC), (dst_day + timedelta(days=1)).astimezone(UTC)
    relay = {"dataSource": {"platform": "GARMIN"}, "value": 0}
    one = archive_row(1, relay, source_start_time=start)
    two = archive_row(2, relay, source_start_time=start)
    other = archive_row(7, {"dataSource": {"platform": "HEALTH_KIT"}}, source_start_time=start)
    overnight = archive_row(
        3, {"value": 2}, source_start_time=left - timedelta(hours=1), source_end_time=left
    )
    await add_rows(
        sessions,
        two,
        one,
        other,
        overnight,
        archive_row(4, {}, source_start_time=right),
        archive_row(5, {}, source_start_time=None),
        archive_row(6, {}, source_start_time=left - timedelta(seconds=1)),
    )
    request = dated(start.date(), limit=1)
    assert_scope(await read(sessions, request), "archive_records", PROVIDERS)
    result = await listing(sessions, request)
    assert [row["provider"] for row in result] == [
        "fit",
        "fit",
        "google",
        "google",
        "google",
        "fit",
    ]
    assert [row["evidence_id"] for row in result if row["provider"] == "google"] == [
        witness(one),
        witness(two),
        witness(other),
    ]
    assert all(row["evidence_id"].startswith("raw.google.") for row in result)
    for day in (dst_day.date(), dst_day.date() - timedelta(days=1)):
        matches = await listing(sessions, dated(day, timezone=local.key))
        row = next(r for r in matches if r["evidence_id"] == witness(overnight))
        assert row["start"] == utc(left - timedelta(hours=1)) and row["end"] == utc(left)
        assert all(r["start"] != utc(right) for r in matches)


async def read_chunks(sessions, request, descriptor, *, policy=None):
    info = descriptor["payload"]
    assert set(info) == {
        "record_id",
        "content_sha256",
        "total_bytes",
        "byte_offset",
        "chunk_cursor",
    }
    assert info["byte_offset"] == 0 and info["record_id"] == descriptor["evidence_id"]
    cursor = info["chunk_cursor"]
    chunks = bytearray()
    while cursor:
        reply = await read(sessions, dict(request, cursor=cursor, limit=3))
        assert reply["next_cursor"] is reply["next_offset"] is None
        (entry,) = from_page(
            reply, "records", policies={descriptor["evidence_id"]: policy} if policy else None
        )
        assert {k: entry[k] for k in RECORD - {"payload", "representation"}} == {
            k: descriptor[k] for k in RECORD - {"payload", "representation"}
        }
        assert entry["representation"] == "json_chunk"
        chunk = entry["payload"]
        assert set(chunk) == set(info) | {"chunk_base64"}
        for field in ("record_id", "content_sha256", "total_bytes"):
            assert chunk[field] == info[field]
        assert chunk["byte_offset"] == len(chunks)
        piece = base64.b64decode(chunk["chunk_base64"], validate=True)
        assert 0 < len(piece) <= CHUNK
        chunks.extend(piece)
        cursor = chunk["chunk_cursor"]
    assert len(chunks) == info["total_bytes"]
    assert hashlib.sha256(chunks).hexdigest() == info["content_sha256"]
    return bytes(chunks)


async def test_oversize_first_record_progresses_and_round_trips(sessions):
    huge = {"z": [None, 0, -0.75, False], "a": "€" * 30_000 + '"\\\n', "é": {"f": 0.125}}
    inline = {"a": '\\"' * 13_000, "z": None}
    bodies = [huge, inline, inline, huge, inline, huge]
    rows = [archive_row(i, value) for i, value in enumerate(bodies, 1)]
    await add_rows(sessions, *rows)
    request = dated(data_type=EXTRA)
    result = await listing(sessions, request)
    assert [r["evidence_id"] for r in result] == [witness(row) for row in rows]
    assert [r["representation"] for r in result] == [
        "json_descriptor",
        "raw",
        "raw",
        "json_descriptor",
        "raw",
        "json_descriptor",
    ]
    for entry, payload in zip(result, bodies, strict=True):
        if entry["representation"] == "json_descriptor":
            assert await read_chunks(sessions, request, entry) == canonical(payload)
        else:
            assert entry["payload"] == payload
    chat, _, bridge = await started(sessions)
    _, success = await tool(chat, bridge, request)
    assert success
    assert len(wire(bridge.sent[-1])) < MAX_CLIENT_FRAME_BYTES


@pytest.mark.parametrize(
    "extra",
    [
        {"limit": True},
        {"offset": False},
        {"provider": None},
        {"data_type": ""},
        {"limit": 0},
        {"limit": 201},
        {"offset": 1_000_001},
        {"timezone": "@invalid"},
        {"metric": "steps"},
        {"section": "body"},
        {"cursor": ""},
        {"cursor": "é"},
        {"cursor": "x" * 2_049},
        {"start_date": "2020-03-01"},
        {"date_basis": "undated"},
        {"cursor": "invalid", "offset": 0},
    ],
)
async def test_archive_shape_refusal_precedes_database_access(extra):
    def no_io():
        pytest.fail("invalid marked query opened a session")

    await assert_refusal(no_io, dict(INVENTORY, **extra), "invalid_query")


SECTION_UUID = "00000000-0000-4000-8000-0000000000a1"
SECTION_TAG = "a" * 64
FILE_SELECTOR = f"fit.{SECTION_UUID}.{SECTION_TAG}"
WORKOUT_SELECTOR = f"raw.google.{SECTION_UUID}.{SECTION_TAG}"
SECTION_READ = {"action": "records", **PROTOCOL, "file_id": FILE_SELECTOR, "section": "samples"}


def without(request, *names):
    return {key: value for key, value in request.items() if key not in names}


@pytest.mark.parametrize(
    "request_fields",
    [
        # Only bounded records take a selector and a section.
        SECTION_READ | {"action": "inventory"},
        SECTION_READ | {"action": "daily"},
        # Exactly one selector, and a section exactly when there is one.
        without(SECTION_READ, "section"),
        without(SECTION_READ, "file_id"),
        SECTION_READ | {"workout_id": WORKOUT_SELECTOR},
        without(SECTION_READ, "file_id") | {"section": "track_summary", "provider": "fit"},
        # Nothing that selects by date, type or position.
        SECTION_READ | {"start_date": "2026-11-01", "end_date": "2026-11-01"},
        SECTION_READ | {"date_basis": "undated"},
        SECTION_READ | {"date_basis": "source"},
        SECTION_READ | {"data_type": FIT_FILE.name},
        SECTION_READ | {"type_match": "native"},
        SECTION_READ | {"offset": 0},
        SECTION_READ | {"limit": 1},
        SECTION_READ | {"metric": "steps"},
        # The selector's provider only.
        *(SECTION_READ | {"provider": name} for name in PROVIDERS if name != "fit"),
        SECTION_READ | {"provider": None},
        # Sections of later parts, or none at all.
        SECTION_READ | {"section": "extracted"},
        SECTION_READ | {"section": "bytes"},
        SECTION_READ | {"section": "body"},
        SECTION_READ | {"section": None},
        # Never a path, URL, plain digest, dashboard ID, other witness or non-canonical form.
        *(
            SECTION_READ | {"file_id": value}
            for value in (
                f"fit.{SECTION_TAG}",
                SECTION_UUID,
                f"/archive/{SECTION_UUID}.fit",
                f"https://example.invalid/{FILE_SELECTOR}",
                WORKOUT_SELECTOR,
                FILE_SELECTOR.upper(),
                f"fit.{SECTION_UUID.upper()}.{SECTION_TAG}",
                f"fit.{SECTION_UUID.replace('-', '')}0000.{SECTION_TAG}",
                f"fit.{SECTION_UUID}.{SECTION_TAG[:-1]}",
                f"fit.{SECTION_UUID}.{SECTION_TAG}\n",
                FILE_SELECTOR.replace("a", "\u0430", 1),
                "",
                7,
            )
        ),
        *(
            without(SECTION_READ, "file_id") | {"workout_id": value}
            for value in (
                f"raw.garmin.42.{SECTION_TAG}",
                SECTION_UUID,
                FILE_SELECTOR,
                f"record.plugin.{SECTION_UUID}.{SECTION_TAG}",
                WORKOUT_SELECTOR.upper(),
                f"raw.google.{SECTION_UUID}",
            )
        ),
        SECTION_READ | {"cursor": ""},
        SECTION_READ | {"cursor": "é"},
        SECTION_READ | {"cursor": "x" * 2_049},
        SECTION_READ | {"timezone": "@invalid"},
    ],
)
async def test_section_shape_refusal_precedes_database_access(request_fields):
    def no_io():
        pytest.fail("invalid section query opened a session")

    await assert_refusal(no_io, request_fields, "invalid_query")


async def test_unmarked_section_fields_fail_validation_before_database_access():
    def no_io():
        pytest.fail("unmarked section query opened a session")

    for request in (
        without(SECTION_READ, "archive_protocol"),
        {"action": "daily", "section": "laps"},
    ):
        with pytest.raises(ValueError, match="bounded protocol"):
            await read_health(no_io, request)


def test_section_fields_add_exactly_three_schema_properties():
    """The parent's schema plus file_id, workout_id and section; nothing else moves."""
    schema = ArchiveQuery.model_json_schema()
    added = {name: schema["properties"].pop(name) for name in ("file_id", "workout_id", "section")}
    parent = "d0080091d01d3ecf4852a78765ae691176193bbd1f13d0b7a990bca5a7740703"
    assert hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest() == parent
    assert added["section"]["anyOf"][0]["enum"] == ["track_summary", "samples", "laps", "events"]
    for name in ("file_id", "workout_id"):
        assert added[name]["anyOf"][0] == {"maxLength": 128, "type": "string"}
    for request in (
        SECTION_READ,
        without(SECTION_READ, "file_id") | {"workout_id": WORKOUT_SELECTOR},
    ):
        query = ArchiveQuery.model_validate(request)
        assert query.model_dump(mode="json", exclude_defaults=True) == request
    # A list read's dump and fingerprint stay those of the parent: no new key appears.
    listed = ArchiveQuery.model_validate(dated())
    assert not {"file_id", "workout_id", "section"} & set(listed.model_dump(mode="json"))


async def test_cursor_binds_query_and_version(sessions):
    await add_rows(
        sessions,
        archive_row(1, {"value": 1}),
        archive_row(2, {"value": 2}),
        archive_row(3, {"value": 3}),
    )
    request = dated(data_type=EXTRA, provider="google", limit=1)
    first = await read(sessions, request)
    cursor = first["next_cursor"]
    assert cursor.startswith("ap1.")
    broken = cursor[:4] + ("A" if cursor[4] != "A" else "B") + cursor[5:]
    await assert_refusal(sessions, dict(request, cursor=broken, offset=0), "invalid_query")
    await assert_refusal(sessions, dict(INVENTORY, cursor=broken), "invalid_cursor")
    await assert_refusal(sessions, dict(INVENTORY, cursor=cursor), "cursor_query_mismatch")
    await import_activity(sessions, fit_factory.activity())
    async with sessions.begin() as session:
        await record_choice(
            session,
            choice=SleepChoice(
                GOOGLE, "FITBIT", "synthetic/sleep", T0, T0 + timedelta(hours=5), "main"
            ),
        )
    continued = await read(sessions, dict(request, cursor=cursor, limit=2))
    assert [entry["payload"]["value"] for entry in continued["records"]] == [2, 3]
    async with sessions.begin() as session:
        (await session.get(RawHealthData, UUID(int=2))).source_deleted_at = T0
        session.add(archive_row(4, {"value": 4}))
    await assert_refusal(sessions, dict(request, cursor=cursor), "stale_cursor")
    await assert_refusal(
        sessions, dict(request, cursor=cursor, timezone="Europe/Paris"), "cursor_query_mismatch"
    )
    mutable = await read(sessions, dict(request, offset=1))
    assert mutable["records"][0]["payload"]["value"] == 3
    restart = await read(sessions, request)
    original_id = mutable["records"][0]["evidence_id"]
    correction = {"value": 30}
    async with sessions.begin() as session:
        row = await session.get(RawHealthData, UUID(int=3))
        row.raw_json = correction
        row.payload_hash = hashlib.sha256(canonical(correction)).hexdigest()
    await assert_refusal(sessions, dict(request, cursor=restart["next_cursor"]), "stale_cursor")
    current = await read(sessions, dict(request, offset=1))
    assert current["records"][0]["evidence_id"] != original_id
    assert current["records"][0]["payload"] == correction


async def test_archive_cursor_survives_fresh_context_and_refuses_rotated_ui_token(sessions):
    await add_rows(sessions, archive_row(1, {"value": 1}), archive_row(2, {"value": 2}))
    material = secrets.token_urlsafe(32)
    original = Settings(_env_file=None, app_env="test", app_ui_token=material)
    replacement = Settings(_env_file=None, app_env="test", app_ui_token=secrets.token_urlsafe(32))
    request = dated(limit=1)
    page = await read_health(sessions, request, settings=original)
    resume = dict(request, cursor=page["next_cursor"])
    fresh_context = Settings(_env_file=None, app_env="test", app_ui_token=material)
    assert (await read_health(sessions, resume, settings=fresh_context))["records"][0][
        "payload"
    ] == {"value": 2}

    def no_io():
        pytest.fail("an unauthenticated cursor opened a session")

    for changed in (
        replacement,
        original.model_copy(update={"database_url": original.database_url + "_alternate"}),
    ):
        refusal = await read_health(no_io, resume, settings=changed)
        assert refusal == PROTOCOL | {"error": "archive_page_refused", "code": "invalid_cursor"}
    development = Settings(_env_file=None, app_env="test", app_ui_token=None)
    page = await read_health(sessions, request, settings=development)
    resume["cursor"] = page["next_cursor"]
    assert (await read_health(sessions, resume, settings=development))["records"][0]["payload"] == {
        "value": 2
    }


async def test_archive_inventory_keeps_first_today_and_expires_after_source_return(
    sessions, time_machine
):
    await add_rows(sessions, archive_row(1, {}), archive_row(2, {}, data_type="synthetic-other"))
    time_machine.move_to(T0 + timedelta(days=1), tick=False)
    request = dict(INVENTORY, limit=1)
    first = await read(sessions, request)
    resume = dict(request, cursor=first["next_cursor"])
    time_machine.move_to(T0 + timedelta(days=2), tick=False)
    assert (await read(sessions, resume))["today"] == first["today"]
    assert (await read(sessions, request))["today"] != first["today"]
    for deleted_at in (T0, None):
        async with sessions.begin() as writer:
            row = await writer.get(RawHealthData, UUID(int=2))
            row.source_deleted_at = deleted_at
    await assert_refusal(sessions, resume, "stale_cursor")


async def test_archive_authentic_positions_still_require_valid_keys_and_offsets(sessions):
    settings = Settings(_env_file=None, app_env="test", app_ui_token=secrets.token_urlsafe(32))
    payload = {"long": "€" * 25_000}
    await add_rows(sessions, archive_row(1, payload), archive_row(2, payload))
    request = dated(limit=1)
    page = await read_health(sessions, request, settings=settings)
    cipher = ArchiveCipher.from_settings(settings)
    listing = cipher.open(page["next_cursor"])
    bytes_position = cipher.open(page["records"][0]["payload"]["chunk_cursor"])
    assert isinstance(listing, RecordsPosition) and isinstance(bytes_position, BytesPosition)
    next_page = await read_health(
        sessions, dict(request, cursor=page["next_cursor"]), settings=settings
    )
    second_cursor = next_page["records"][0]["payload"]["chunk_cursor"]
    second_chunk = await read_health(
        sessions, dict(request, cursor=second_cursor), settings=settings
    )
    second_piece = second_chunk["records"][0]["payload"]
    assert second_piece["record_id"] != page["records"][0]["evidence_id"]
    assert second_piece["content_sha256"] == bytes_position.content_sha256
    list_fields = listing.model_dump(mode="json")
    byte_fields = bytes_position.model_dump(mode="json")
    for position in (
        list_fields | {"ordinal": True},
        list_fields | {"ordinal": -1},
        list_fields | {"ordinal": 2},
        list_fields | {"version": 2},
        byte_fields | {"byte_offset": 1},
        byte_fields | {"byte_offset": bytes_position.total_bytes},
        byte_fields | {"target": byte_fields["target"] | {"id": str(UUID(int=456))}},
    ):
        nonce = secrets.token_bytes(12)
        compact = json.dumps(position, ensure_ascii=False, separators=(",", ":")).encode()
        encrypted = cipher.cipher.encrypt(nonce, compact, cipher.aad)
        cursor = "ap1." + base64.urlsafe_b64encode(nonce + encrypted).rstrip(b"=").decode()
        reply = await read_health(sessions, dict(request, cursor=cursor), settings=settings)
        assert reply == PROTOCOL | {"error": "archive_page_refused", "code": "invalid_cursor"}


async def test_archive_admits_only_page_rows_and_bounds_the_database_projection(
    sessions, monkeypatch
):
    from app.db import dialect

    await add_rows(
        sessions,
        archive_row(1, ['"A\\\x1f💡' * 13_000, {"é": 9223372036854775809}]),
        archive_row(2, {"value": "lookahead"}),
    )
    projected = []
    length = dialect.database(sessions).archive_canonical_bytes

    async def observe(*args):
        result = await length(*args)
        assert result is not None
        projected.append((args[-2], args[-1], len(result.piece)))
        return result

    monkeypatch.setattr(dialect.database(sessions), "archive_canonical_bytes", observe)
    engine = sessions.kw["bind"].sync_engine
    queries = []

    def observe_sql(_conn, cursor, _sql, _params, _ctx, _many):
        if cursor.description:
            queries.append({column[0] for column in cursor.description})

    event.listen(engine, "after_cursor_execute", observe_sql)
    try:
        page = await read(sessions, dated(limit=1))
    finally:
        event.remove(engine, "after_cursor_execute", observe_sql)
    assert page["next_cursor"]
    assert page["records"][0]["representation"] == "json_descriptor"
    assert len(projected) == 1
    assert projected[0][0] == 0 and projected[0][2] <= projected[0][1] <= PAGE
    assert {"payload_hash", "source_start_time", "data_type"} <= next(
        columns for columns in queries if "payload_hash" in columns
    )
    assert all("raw_json" not in columns for columns in queries)


async def fit_file_rows(sessions):
    async with sessions() as session:
        return {
            row.raw_json[FIT_FILE.json_key]["sha256"]: row
            for row in await session.scalars(
                select(RawHealthData).where(RawHealthData.data_type == FIT_FILE.name)
            )
        }


def fit_descriptor(row, *, settings=None):
    """The keyed descriptor P12 sends for one archived FIT file row (D2)."""
    digest = row.raw_json[FIT_FILE.json_key]["sha256"]
    return {
        "evidence_id": fit_witness("raw", row.id, row.payload_hash, settings=settings),
        "payload": {
            "file_id": fit_witness("file", row.id, digest, settings=settings),
            "parser_version": row.raw_json[FIT_FILE.json_key]["parserVersion"],
        },
    }


async def test_undated_fit_descriptor_has_no_invented_start(sessions):
    binary = fit_factory.activity()
    other_binary = fit_factory.activity(endian=">", developer=True)
    for data in (binary, other_binary, binary):
        await import_activity(sessions, data)
    request = dict(UNDATED, provider="fit", data_type=FIT_FILE.name)
    rows = await listing(sessions, request)
    assert len(rows) == 2
    stored = await fit_file_rows(sessions)
    assert stored.keys() == {hashlib.sha256(data).hexdigest() for data in (binary, other_binary)}
    expected = {
        descriptor["evidence_id"]: descriptor for descriptor in map(fit_descriptor, stored.values())
    }
    for row in rows:
        assert row["start"] is row["end"] is None and row["representation"] == "fit_file"
        assert {key: row[key] for key in ("evidence_id", "payload")} == expected[row["evidence_id"]]
        assert set(row["payload"]) == {"file_id", "parser_version"}
        # Neither the content digest nor the unkeyed version digest leaves (D2).
        for digest, raw in stored.items():
            assert digest.encode() not in wire(row) and raw.payload_hash.encode() not in wire(row)
        assert base64.b64encode(binary) not in wire(row)
    window = fit_factory.START.date()
    assert not await listing(sessions, dated(window, provider="fit", data_type=FIT_FILE.name))
    extracted = await listing(sessions, dated(window, provider="fit"))
    assert [r["data_type"] for r in extracted] == [
        FIT_EXERCISE.name,
        FIT_HEART_RATE.name,
        FIT_HEART_RATE.name,
    ]
    assert len({r["evidence_id"] for r in rows + extracted}) == 5
    assert all(r["representation"] == "filtered_json" for r in extracted)
    assert {r["payload_policy"] for r in extracted} == {"fit_device_names_keyed"}
    await import_activity(sessions, fit_factory.activity(serial=4243))
    assert len(await listing(sessions, dated(window, provider="fit"))) == 6


async def test_fit_file_identity_is_keyed(sessions):
    """D2: the file_id and the descriptor witness are installation-keyed; the owner verifies
    them locally, and another installation's names verify nothing."""
    from app.services.umay.archive_evidence_verification import (
        BodyCheck,
        EvidenceCheck,
        check_archive_evidence,
    )

    await import_activity(sessions, fit_factory.activity())
    (row,) = (await fit_file_rows(sessions)).values()
    first = evidence_settings()
    installations = (
        first,
        evidence_settings(b"synthetic replacement"),
        first.model_copy(update={"database_url": first.database_url + "_alternate"}),
    )
    request = dict(UNDATED, provider="fit", data_type=FIT_FILE.name)
    delivered = []
    for settings in installations:
        (item,) = (await read_health(sessions, request, settings=settings))["records"]
        assert {key: item[key] for key in ("evidence_id", "payload")} == fit_descriptor(
            row, settings=settings
        )
        delivered.append(item)
    assert len({item["payload"]["file_id"] for item in delivered}) == 3
    assert len({item["evidence_id"] for item in delivered}) == 3
    matched = EvidenceCheck(tag=True, body=BodyCheck.MATCHED)
    async with sessions() as reader:
        for index, (item, settings) in enumerate(zip(delivered, installations, strict=True)):
            other = installations[(index + 1) % len(installations)]
            for name in (item["payload"]["file_id"], item["evidence_id"]):
                assert await check_archive_evidence(reader, settings, name, policy="fit_file") == (
                    matched
                )
                assert not (
                    await check_archive_evidence(reader, other, name, policy="fit_file")
                ).tag
            file_id = item["payload"]["file_id"]
            forged = file_id[:-1] + ("1" if file_id.endswith("0") else "0")
            for name, policy in (
                (forged, "fit_file"),
                (file_id, "fit_device_names_keyed"),
                (f"fit.{row.raw_json[FIT_FILE.json_key]['sha256']}", "fit_file"),
            ):
                assert not (await check_archive_evidence(reader, settings, name, policy=policy)).tag
    # A damaged stored body keeps an authentic tag but fails the content check.
    async with sessions.begin() as writer:
        stored = await writer.get(RawHealthData, row.id)
        content = stored.raw_json[FIT_FILE.json_key] | {
            "body": base64.b64encode(b"synthetic other bytes").decode()
        }
        stored.raw_json = stored.raw_json | {FIT_FILE.json_key: content}
    async with sessions() as reader:
        assert await check_archive_evidence(
            reader, first, delivered[0]["payload"]["file_id"], policy="fit_file"
        ) == EvidenceCheck(tag=True, body=BodyCheck.MISMATCHED)


async def test_fit_raw_items_key_the_device_name(sessions):
    """D3: a parsed FIT record's device name leaves only as its keyed label, inline, on the
    descriptor and on every chunk, under a protected witness. Bodies without one are unchanged."""
    from app.services.umay.archive_evidence_verification import (
        BodyCheck,
        EvidenceCheck,
        check_archive_evidence,
    )

    settings = evidence_settings()
    policy = "fit_device_names_keyed"
    await import_activity(sessions, fit_factory.activity(manufacturer=1))
    await import_activity(sessions, fit_factory.activity(manufacturer=255, serial=4243))
    async with sessions() as session:
        stored = {
            row.id: row
            for row in await session.scalars(
                select(RawHealthData).where(
                    RawHealthData.data_type.in_((FIT_EXERCISE.name, FIT_HEART_RATE.name))
                )
            )
        }
    names = {row.raw_json["dataSource"]["application"]["packageName"] for row in stored.values()}
    assert {name.split(".")[0] for name in names} == {"fit", "garmin"}
    window = fit_factory.START.date()
    for request in (dated(window, provider="fit"), dated(window)):
        page = await read_health(sessions, request, settings=settings)
        assert len(page["records"]) == len(stored)
        for item in page["records"]:
            row = stored[UUID(item["evidence_id"].split(".")[2])]
            expected = json.loads(json.dumps(row.raw_json))
            name = expected["dataSource"]["application"]["packageName"]
            label = opaque_label("device", name, settings=settings)
            expected["dataSource"]["application"]["packageName"] = label
            assert item["representation"] == "filtered_json" and item["payload_policy"] == policy
            assert item["payload"] == expected
            assert item["evidence_id"] == fit_witness(
                "raw", row.id, row.payload_hash, settings=settings
            )
        text = wire(page)
        for row in stored.values():
            assert row.payload_hash.encode() not in text
        for name in names:
            assert name.encode() not in text and name.rsplit(".", 1)[-1].encode() not in text

    padded = {
        "dataSource": {"application": {"packageName": "fit." + "a" * 64}},
        "notes": "€" * 22_000,
    }
    big = archive_row(90, padded, data_type=FIT_EXERCISE.name)
    clean = archive_row(91, {"value": 3}, data_type=FIT_EXERCISE.name)
    await add_rows(sessions, big, clean)
    request = dated(provider="fit", data_type=FIT_EXERCISE.name)
    items = {
        item["evidence_id"]: item
        for item in (await read_health(sessions, request, settings=settings))["records"]
    }
    ref = fit_witness("raw", big.id, big.payload_hash, settings=settings)
    descriptor = items[ref]
    assert descriptor["representation"] == "json_descriptor"
    assert descriptor["payload_policy"] == policy and descriptor["payload"]["record_id"] == ref
    clean_ref = listed_witness(clean, settings=settings)
    assert clean_ref != plain_witness(clean)  # A workout's witness is keyed even unlabelled.
    assert items[clean_ref]["representation"] == "raw"
    assert "payload_policy" not in items[clean_ref]
    labelled = padded | {
        "dataSource": {
            "application": {
                "packageName": opaque_label("device", "fit." + "a" * 64, settings=settings)
            }
        }
    }
    content = canonical(labelled)
    assert descriptor["payload"]["content_sha256"] == hashlib.sha256(content).hexdigest()
    cursor, received = descriptor["payload"]["chunk_cursor"], b""
    while cursor:
        page = await read_health(sessions, request | {"cursor": cursor}, settings=settings)
        (chunk,) = from_page(page, "records")
        assert chunk["evidence_id"] == chunk["payload"]["record_id"] == ref
        assert chunk["payload_policy"] == policy
        received += base64.b64decode(chunk["payload"]["chunk_base64"], validate=True)
        cursor = chunk["payload"]["chunk_cursor"]
    assert received == content
    # A byte position sealed without the protected witness gets a fresh start.
    cipher = ArchiveCipher.from_settings(settings)
    position = cipher.open(descriptor["payload"]["chunk_cursor"])
    parent = cipher.seal(position.model_copy(update={"witness": None}))
    stale = await read_health(sessions, request | {"cursor": parent}, settings=settings)
    assert stale["code"] == "stale_cursor"
    # The cursor the parent actually issued for this record: unlabelled bytes, digest, length.
    unlabelled = canonical(padded)
    issued = cipher.seal(
        position.model_copy(
            update={
                "witness": None,
                "content_sha256": hashlib.sha256(unlabelled).hexdigest(),
                "total_bytes": len(unlabelled),
            }
        )
    )
    refused = await read_health(sessions, request | {"cursor": issued}, settings=settings)
    assert refused == PROTOCOL | {"error": "archive_page_refused", "code": "invalid_cursor"}
    matched = EvidenceCheck(tag=True, body=BodyCheck.MATCHED)
    async with sessions() as reader:
        for row in (big, *stored.values()):
            name = fit_witness("raw", row.id, row.payload_hash, settings=settings)
            assert await check_archive_evidence(reader, settings, name, policy=policy) == matched
            other = evidence_settings(b"synthetic replacement")
            assert not (await check_archive_evidence(reader, other, name, policy=policy)).tag
            assert not (await check_archive_evidence(reader, settings, name, policy="fit_file")).tag
            assert not (
                await check_archive_evidence(reader, settings, plain_witness(row), policy=policy)
            ).tag


async def test_bounded_transfer_counts_only_delivered_representations(sessions, caplog):
    caplog.set_level(logging.INFO, logger="app.services.umay.health_transfer")
    hidden_field = "synthetic private property"
    private = "synthetic private value"
    await add_rows(
        sessions, archive_row(1, {hidden_field: private}), archive_row(2, {"v": "€" * 30_000})
    )
    chat, socket, bridge = await started(sessions)
    request = dated()
    result, ok = await tool(chat, bridge, request)
    assert ok
    descriptor = result["records"][1]["payload"]
    chunk_request = dict(request, cursor=descriptor["chunk_cursor"])
    chunk, ok = await tool(chat, bridge, chunk_request)
    assert ok
    await tool(chat, bridge, chunk_request)
    _, ok = await tool(chat, bridge, dict(request, offset=-1))
    assert not ok
    delivered = receipts(socket)[-1]["calls"]
    inline, piece, repeated, refused = delivered
    assert inline["by_provider"] == {"google": 2}
    assert inline["by_representation"] == {"raw": 1, "json_descriptor": 1}
    assert inline["response_bytes"] == len(wire(result))
    assert inline["counts"]["raw_records"] == inline["counts"]["metadata_items"] == 1
    assert "records[].payload.*" in inline["fields"]
    assert piece == repeated and piece["by_representation"] == {"json_chunk": 1}
    assert piece["chunk_bytes"] == CHUNK and piece["counts"]["raw_records"] == 0
    assert piece["response_bytes"] == len(wire(chunk))
    assert refused["fields"] == ["archive_protocol", "code", "error"]
    assert refused["by_provider"] == refused["by_representation"] == {}
    assert all(x["unique_source_records"] is None for x in delivered)
    serialized = wire(delivered)
    logs = [
        json.loads(r.message.removeprefix("Umay health transfer "))
        for r in caplog.records
        if r.message.startswith("Umay health transfer ")
    ]
    assert logs
    stack = list(logs)
    while stack:
        entry = stack.pop()
        if isinstance(entry, dict):
            stack.extend(entry.values())
        else:
            assert type(entry) is int
    for excluded in (
        hidden_field,
        private,
        descriptor["record_id"],
        descriptor["content_sha256"],
        descriptor["chunk_cursor"],
    ):
        assert excluded.encode() not in serialized
        assert excluded not in caplog.text


async def test_archive_records_inner_budget_includes_the_exact_wire_envelope(sessions):
    sample = {"s": ""}
    await add_rows(sessions, archive_row(1, sample))
    request = dated(data_type=EXTRA)
    envelope_bytes = len(wire(await read(sessions, request)))
    for delta in (-1, 0, 1):
        payload = {"s": "a" * (PAGE - envelope_bytes + delta)}
        async with sessions.begin() as session:
            row = await session.get(RawHealthData, UUID(int=1))
            row.raw_json = payload
            row.payload_hash = hashlib.sha256(canonical(payload)).hexdigest()
        page = await read(sessions, request)
        (entry,) = page["records"]
        if delta < 1:
            assert len(wire(page)) == PAGE + delta
            assert entry["representation"] == "raw" and entry["payload"] == payload
        else:
            assert entry["representation"] == "json_descriptor" and page["next_cursor"] is None
            assert await read_chunks(sessions, request, entry) == canonical(payload)


async def test_archive_chunk_send_failure_does_not_count_delivered_bytes(sessions):
    await add_rows(sessions, archive_row(1, {"giant": "ğ" * 45_000}))
    chat, socket, bridge = await started(sessions)
    result, ok = await tool(chat, bridge, dated())
    assert ok
    (descriptor,) = result["records"]
    previous = receipts(socket)[-1]
    bridge.fail = RuntimeError("synthetic bridge failure")
    with pytest.raises(RuntimeError, match="synthetic bridge failure"):
        await tool(chat, bridge, dict(dated(), cursor=descriptor["payload"]["chunk_cursor"]))
    receipt = receipts(socket)[-1]
    assert receipt["calls"] == previous["calls"] and receipt["counts"] == previous["counts"]
    assert receipt["failed_sends"] == 1


def direct_apple(number, body, **fields):
    return AppleRawRecord(
        **(
            dict(
                id=number,
                channel="export",
                kind="quantity",
                type="HKQuantityTypeIdentifierStepCount",
                key=str(number),
                body=body,
                body_sha256=hashlib.sha256(canonical(body)).hexdigest(),
                start_time=T0,
                end_time=T0,
                first_seen_at=T0,
            )
            | fields
        )
    )


def direct_garmin(number, kind, day, body):
    return GarminRawRecord(
        id=number,
        kind=kind,
        key=day,
        body=body,
        body_sha256=hashlib.sha256(canonical(body)).hexdigest(),
        first_seen_at=T0,
    )


def direct_witness(provider, row):
    return f"raw.{provider}.{row.id}.{row.body_sha256}"


def protected_direct(provider, row, *, settings=None):
    return protected_witness(provider, "direct", row.id, row.body_sha256, settings=settings)


async def test_omitted_provider_reads_connect_apple_and_relay(sessions):
    stamp = int((T0 - fit_factory.EPOCH).total_seconds())
    with patch.object(fit_factory, "STAMP", stamp):
        await import_activity(sessions, fit_factory.activity())
    relay = archive_row(1, {"dataSource": {"platform": "GARMIN"}}, data_type="steps")
    connected = direct_garmin(
        20,
        "activities",
        "42",
        {"activityId": 42, "startTimeGMT": T0.isoformat(), "duration": 900},
    )
    garmin = [
        direct_garmin(i, kind, str(DAY), {"value": 0})
        for i, kind in enumerate(
            (
                "steps",
                "sleep",
                "sleep-summaries",
                "daily-summaries",
                "heart-rate",
                "hrv-summaries",
                "hrv",
                "spo2",
                EXTRA,
            ),
            1,
        )
    ]
    apple = [
        direct_apple(i, {"value": 0}, type=kind, channel=channel)
        for i, (kind, channel) in enumerate(
            (
                ("HKQuantityTypeIdentifierStepCount", "export"),
                ("step_count", "hae"),
                ("SleepAnalysis", "export"),
                ("resting_heart_rate", "hae"),
                ("HeartRateVariabilitySDNN", "export"),
                ("blood_oxygen_saturation", "hae"),
                (EXTRA, "hae"),
            ),
            1,
        )
    ]
    await add_rows(sessions, relay, connected, *garmin, *apple)
    inv = await read(sessions, INVENTORY)
    assert_scope(inv, "archive_inventory", PROVIDERS)
    by_type = {(r["provider"], r["data_type"]): r for r in inv["streams"]}
    assert by_type["garmin", "steps"]["first_source_day"] == str(DAY)
    assert by_type["garmin", "steps"]["first"] is None
    assert by_type["apple", "step_count"]["metric_aliases"] == ["steps"]
    assert by_type["apple", EXTRA]["metric_aliases"] == []
    cases = (
        ("steps", garmin[:1], apple[:2]),
        ("sleep", garmin[1:3], apple[2:3]),
        ("daily-resting-heart-rate", garmin[3:5], apple[3:4]),
        ("daily-heart-rate-variability", garmin[5:7], apple[4:5]),
        ("daily-oxygen-saturation", garmin[7:8], apple[5:6]),
        (EXTRA, garmin[8:], apple[6:]),
    )
    for alias, connect, orchard in cases:
        page = await read(sessions, dated(data_type=alias, timezone="Pacific/Kiritimati"))
        expected = {direct_witness("garmin", row) for row in connect} | {
            direct_witness("apple", row) for row in orchard
        }
        if alias == "steps":
            expected.add(witness(relay))
        assert {r["evidence_id"] for r in page["records"]} == expected
    literal = await read(sessions, dated(data_type="steps", type_match="native"))
    assert literal["type_match"] == "native"
    assert {r["evidence_id"] for r in literal["records"]} == {
        witness(relay),
        direct_witness("garmin", garmin[0]),
    }
    empty = await read(sessions, dict(INVENTORY, data_type="invented/absent"))
    assert_scope(empty, "archive_inventory", ["google", "garmin", "apple", "plugin"])
    assert empty["streams"] == []
    await assert_refusal(sessions, dict(INVENTORY, type_match="native"), "invalid_query")
    await assert_refusal(
        sessions,
        dict(INVENTORY, provider="fit", data_type=EXTRA, type_match="native"),
        "invalid_query",
    )

    combined = []
    request = dated(limit=1)
    for _ in range(32):
        page = await read(sessions, request)
        assert len(page["records"]) == 1
        combined.extend(page["records"])
        if page["next_cursor"] is None:
            assert page["next_offset"] is None
            break
        request = dict(request, cursor=page["next_cursor"])
    else:
        pytest.fail("one-item listing did not reach EOF")
    singles = [
        item
        for provider in ("google", "garmin", "fit", "apple")
        for item in await listing(sessions, dated(provider=provider, limit=1))
    ]
    expected_order = sorted(
        singles,
        key=lambda row: (
            row["start"] is None,
            row["start"] or row.get("source_day"),
            row["provider"],
            row["data_type"],
            UUID(row["evidence_id"].split(".")[2]).int
            if row["provider"] in ("google", "fit")
            else int(row["evidence_id"].split(".")[2]),
        ),
    )
    assert combined == expected_order
    tied = [row for row in combined if row["start"] == utc(T0)]
    assert {row["provider"] for row in tied} == {"google", "garmin", "fit", "apple"}
    assert {row["provider"] for row in tied if row["evidence_id"].startswith("raw.google.")} == {
        "google",
        "fit",
    }
    chosen = next(row for row in tied if row["provider"] == "garmin")
    assert chosen["evidence_id"] == direct_witness("garmin", connected)
    full = combined + await listing(sessions, UNDATED)
    assert {(p, k): row["count"] for (p, k), row in by_type.items()} == Counter(
        (row["provider"], row["data_type"]) for row in full
    )


async def test_activity_uses_source_time_and_observed_version(sessions):
    before = activity(771, DAY) | {
        "startTimeGMT": f"{DAY} 04:00:00",
        "endTimeGMT": f"{DAY} 04:15:00",
        "duration": "1e300",
    }
    after = activity(771, DAY + timedelta(days=2))
    await store_page(sessions, "activities", [before], T0)
    await add_rows(
        sessions,
        direct_garmin(10, "activities", str(DAY), {"activityId": str(DAY)}),
        direct_garmin(
            11,
            "activities",
            "overflow",
            {"activityId": "overflow", "startTimeGMT": f"{DAY} 04:00:00", "duration": "1e300"},
        ),
    )
    request = dated(provider="garmin", data_type="activities")
    (one,) = (await read(sessions, request))["records"]
    assert one["payload"] == before
    assert one["end"] == f"{DAY}T04:15:00.000000Z"
    assert one["source_day"] is None
    await store_page(sessions, "activities", [after], T0 + timedelta(seconds=1))
    assert (await read(sessions, request))["records"] == []
    await store_page(sessions, "activities", [before], T0 + timedelta(seconds=2))
    assert (await read(sessions, request))["records"] == [one]
    undated = await read(sessions, dict(UNDATED, provider="garmin"))
    assert [r["payload"]["activityId"] for r in undated["records"]] == [str(DAY), "overflow"]

    long_prefix = "synthetic-activity-" + "x" * 46
    assert len(long_prefix) > 64
    first_long = before | {"activityId": long_prefix + "1", "duration": 900, "endTimeGMT": ""}
    second_long = before | {"activityId": long_prefix + "2"}
    moved_end = after | {"activityId": long_prefix + "1"}
    await add_rows(
        sessions,
        direct_garmin(20, "activities", long_prefix[:64], first_long),
        direct_garmin(21, "activities", long_prefix[:64], second_long),
        direct_garmin(22, "steps", str(DAY), {"totalSteps": 0}),
        direct_garmin(23, "steps", str(DAY), {"totalSteps": 14}),
        direct_garmin(24, "steps", "2026-09-31", {"totalSteps": 21}),
    )
    timed = await listing(sessions, request | {"limit": 1})
    assert {r["payload"]["activityId"] for r in timed} == {
        771,
        long_prefix + "1",
        long_prefix + "2",
    }
    assert {r["end"] for r in timed} == {one["end"]}
    middle = await read(sessions, request | {"limit": 1})
    await store_page(sessions, "activities", [moved_end], T0 + timedelta(seconds=3))
    await assert_refusal(sessions, request | {"cursor": middle["next_cursor"]}, "stale_cursor")
    assert {r["payload"]["activityId"] for r in await listing(sessions, request)} == {
        771,
        long_prefix + "2",
    }
    for index, value in enumerate((0, 7, 0), 4):
        await store_page(
            sessions,
            "steps",
            [{"calendarDate": str(DAY), "totalSteps": value}],
            T0 + timedelta(seconds=index // 2),
        )
    (day_row,) = await listing(sessions, dated(provider="garmin", data_type="steps"))
    assert day_row["payload"]["totalSteps"] == 0
    assert day_row["evidence_id"] != direct_witness(
        "garmin", direct_garmin(23, "steps", str(DAY), {"totalSteps": 14})
    )
    assert day_row["start"] is day_row["end"] is day_row["source_timezone"] is None
    assert day_row["source_day"] == str(DAY)
    (invalid_day,) = await listing(sessions, dict(UNDATED, provider="garmin", data_type="steps"))
    assert invalid_day["source_day"] is None and invalid_day["payload"]["totalSteps"] == 21

    retained = direct_apple(30, {"value": 4}, key="stable-identity")
    independent = direct_apple(31, {"value": 5}, key="stable-identity", channel="hae")
    await add_rows(sessions, retained, independent)
    apple_request = dated(provider="apple", data_type="steps", limit=1)
    apple_page = await read(sessions, apple_request)
    await add_rows(
        sessions,
        direct_apple(
            32,
            {"value": 9},
            key="stable-identity",
            type="HeartRate",
            start_time=T0 + timedelta(days=2),
            end_time=T0 + timedelta(days=2),
        ),
    )
    await assert_refusal(
        sessions, apple_request | {"cursor": apple_page["next_cursor"]}, "stale_cursor"
    )
    (remaining,) = await listing(sessions, apple_request)
    assert remaining["evidence_id"] == direct_witness("apple", independent)

    dst = datetime(2026, 10, 25, tzinfo=ZoneInfo("Europe/Paris"))
    midnight = dst.astimezone(UTC)
    crossing = direct_garmin(
        45,
        "activities",
        "non-date-id",
        {
            "activityId": "non-date-id",
            "startTimeGMT": (midnight - timedelta(minutes=45)).isoformat(),
            "endTimeGMT": midnight.isoformat(),
        },
    )
    invalid_duration = direct_garmin(
        46,
        "activities",
        "boolean-duration",
        {"activityId": "boolean-duration", "startTimeGMT": midnight.isoformat(), "duration": True},
    )
    await add_rows(sessions, crossing, invalid_duration)
    for day in (dst.date() - timedelta(days=1), dst.date()):
        (entry,) = await listing(
            sessions,
            dated(
                day,
                timezone="Europe/Paris",
                provider="garmin",
                data_type="activities",
            ),
        )
        assert entry["end"] == utc(midnight)
        assert entry["evidence_id"] == direct_witness("garmin", crossing)
    undated = await listing(sessions, dict(UNDATED, provider="garmin", data_type="activities"))
    assert direct_witness("garmin", invalid_duration) in {row["evidence_id"] for row in undated}


async def check_google_overwrites_connect_steps(sessions, *, google_first):
    kind = "steps"
    key = f"garmin:steps:{DAY}:v2"
    google_point = steps("replacement", 19, start=T0) | {"name": key}
    if google_first:
        await store(sessions, kind, google_point)
    await store_page(
        sessions, kind, [{"calendarDate": str(DAY), "totalSteps": 7, "pad": "€" * 24_000}], T0
    )
    async with sessions.begin() as writer:
        await normalize_window(writer, DAY, DAY)
    if not google_first:
        await store(sessions, kind, google_point)
    await store(sessions, kind, steps("held", 12))
    async with sessions.begin() as writer:
        connect = (await writer.scalars(select(GarminRawRecord))).one()
        rows = {r.google_data_point_id: r for r in await writer.scalars(select(RawHealthData))}
        shared, old = rows[key], rows["synthetic/steps/held"]
        projection = (
            await writer.scalars(select(Steps).where(Steps.google_data_point_id == key))
        ).one()
        assert projection.provider == (GOOGLE if google_first else GARMIN)
        assert projection.source_record_id == (None if google_first else f"steps:{DAY}")
        assert projection.count == 19
        writer.add(steps_link(old, shared, "a" * 64, "a" * 64))

    raw_id = direct_witness("garmin", connect)
    request = dated(data_type="steps", limit=1)
    scoped = dated(provider="google", data_type="steps")
    exact = dated(provider="garmin", data_type="steps", type_match="native")
    pending = await read(sessions, request)
    assert pending["records"][0]["evidence_id"] == witness(shared)
    assert pending["next_cursor"]
    (descriptor,) = (await read(sessions, exact))["records"]
    assert descriptor["evidence_id"] == raw_id
    await set_projection_quarantine(sessions, projection, True)
    for filters in (request, scoped):
        assert [row["evidence_id"] for row in (await read(sessions, filters))["records"]] == [
            witness(old),
        ]
    assert (await read(sessions, exact))["records"] == []
    await assert_collision_lookup(sessions, scoped, [shared], True)
    await assert_refusal(sessions, request | {"cursor": pending["next_cursor"]}, "stale_cursor")
    await assert_refusal(
        sessions, exact | {"cursor": descriptor["payload"]["chunk_cursor"]}, "stale_cursor"
    )
    await set_projection_quarantine(sessions, projection, False)
    assert {row["evidence_id"] for row in await listing(sessions, request)} == {
        witness(shared),
        raw_id,
    }


async def check_apple_projection_collision(sessions, *, with_fit):
    raw = direct_apple(
        40,
        {"value": 21},
        kind="workout",
        type="HKWorkoutActivityTypeWalking",
        end_time=T0 + timedelta(hours=1),
    )
    key = f"apple:{raw.channel}:{raw.kind}:{raw.key}"
    await add_rows(sessions, raw)
    base = ExerciseSession(
        google_data_point_id=key,
        source_record_id=f"{raw.channel}:{raw.type}:{raw.key}",
        provider="APPLE",
        start_time=T0,
        end_time=T0 + timedelta(hours=1),
        duration_seconds=3600,
    )
    async with sessions.begin() as writer:
        writer.add(base)
    await set_projection_quarantine(sessions, base, True)
    apple_request = dated(provider="apple")
    (sole,) = (await read(sessions, apple_request))["records"]
    assert sole["evidence_id"] == direct_witness("apple", raw) and sole["projection_quarantined"]
    await set_projection_quarantine(sessions, base, False)
    raw_types = (FIT_EXERCISE.name,) if with_fit else ("exercise",)
    shared = [
        archive_row(410 + index, {"value": 19}, data_type=kind, google_data_point_id=key)
        for index, kind in enumerate(raw_types)
    ]
    await add_rows(sessions, *shared)
    request = dated(limit=1)
    page = await read(sessions, request)
    assert page["next_cursor"]
    await set_projection_quarantine(sessions, base, True)
    await assert_refusal(sessions, request | {"cursor": page["next_cursor"]}, "stale_cursor")
    assert (await read(sessions, dated()))["records"] == []
    provider = "fit" if with_fit else "google"
    await assert_collision_lookup(sessions, dated(provider=provider), shared, True)
    await set_projection_quarantine(sessions, base, False)
    assert {row["evidence_id"] for row in await listing(sessions, request)} == {
        direct_witness("apple", raw),
        *(witness(row) for row in shared),
    }
    # With a FIT and a Google owner on the same physical cell, every adapter uses the same veto.
    if with_fit:
        google = archive_row(420, {"value": 16}, data_type="exercise", google_data_point_id=key)
        await add_rows(sessions, google)
        await set_projection_quarantine(sessions, base, True)
        for provider in ("apple", "fit", "google"):
            assert (await read(sessions, dated(provider=provider)))["records"] == []


async def check_direct_bodies(sessions):
    filename = "unpublished-orchard-example.gpx"
    path = f"workout-routes/{filename}"
    padding = "€𐐷" * 11_000
    body = {
        "routes": [path],
        "children": [{"tag": "FileReference", "path": path, "valid": True}],
        "copy": f"prefix {filename}",
        filename: 19,
        "samples": [None, filename, 0],
        "padding": padding,
    }
    expected = {
        "children": [{"tag": "FileReference", "valid": True}],
        "padding": padding,
        "samples": [None, 0],
    }
    apple = direct_apple(2, body, kind="workout", type=FIT_FILE.name)
    garmin = direct_garmin(2, "steps", str(DAY), body)
    await add_rows(sessions, apple, garmin)
    apple_request = dated(provider="apple")
    (entry,) = (await read(sessions, apple_request))["records"]
    assert entry["representation"] == "json_descriptor"
    assert entry["payload_policy"] == "apple_file_references_omitted"
    assert entry["evidence_id"] == protected_direct("apple", apple)
    assert entry["payload"]["content_sha256"] == hashlib.sha256(canonical(expected)).hexdigest()
    assert await read_chunks(
        sessions, apple_request, entry, policy="apple_file_references_omitted"
    ) == canonical(expected)
    garmin_request = dated(provider="garmin")
    (entry,) = (await read(sessions, garmin_request))["records"]
    assert entry["evidence_id"] == direct_witness("garmin", garmin)
    assert await read_chunks(sessions, garmin_request, entry) == canonical(body)

    small = direct_apple(
        9,
        {
            "routes": [path],
            "events": [{"tag": "FileReference", "path": path, "valid": True}],
            "value": 0,
        },
        kind="workout",
        type="SyntheticInlineWalk",
    )
    await add_rows(sessions, small)
    chat, browser, bridge = await started(sessions)
    reply, ok = await tool(chat, bridge, dated(provider="apple", data_type=small.type))
    assert ok
    (filtered,) = reply["records"]
    assert filtered["representation"] == "filtered_json"
    assert filtered["payload_policy"] == "apple_file_references_omitted"
    assert filtered["payload"] == {"events": [{"tag": "FileReference", "valid": True}], "value": 0}
    assert filtered["evidence_id"] == protected_direct("apple", small)
    (receipt,) = receipts(browser)[-1]["calls"]
    assert receipt["by_provider"] == {"apple": 1}
    assert receipt["by_representation"] == {"filtered_json": 1}
    assert receipt["counts"]["raw_records"] == receipt["counts"]["metadata_items"] == 0
    assert "records[].payload.*[].*" in receipt["fields"]
    assert receipt["response_bytes"] == len(wire(reply))
    outer = wire(bridge.sent[-1])
    assert len(outer) < MAX_CLIENT_FRAME_BYTES and filename.encode() not in outer
    assert filename.encode() not in wire(receipt)
    descriptor_page, ok = await tool(chat, bridge, apple_request | {"data_type": FIT_FILE.name})
    assert ok
    (descriptor,) = descriptor_page["records"]
    chunk_request = apple_request | {
        "data_type": FIT_FILE.name,
        "cursor": descriptor["payload"]["chunk_cursor"],
    }
    first_chunk, ok = await tool(chat, bridge, chunk_request)
    assert ok and len(wire(bridge.sent[-1])) < MAX_CLIENT_FRAME_BYTES
    repeated_chunk, ok = await tool(chat, bridge, chunk_request)
    assert ok
    for chunk in (first_chunk, repeated_chunk):
        (entry,) = chunk["records"]
        assert entry["payload_policy"] == "apple_file_references_omitted"
        assert (
            base64.b64decode(entry["payload"]["chunk_base64"], validate=True)
            == canonical(expected)[:CHUNK]
        )
    _, ok = await tool(chat, bridge, dict(chunk_request, offset=0))
    assert not ok
    calls = receipts(browser)[-1]["calls"]
    assert calls[-3] == calls[-2] and calls[-2]["by_representation"] == {"json_chunk": 1}
    assert calls[-2]["chunk_bytes"] == CHUNK and calls[-2]["by_provider"] == {"apple": 1}
    assert calls[-1]["by_provider"] == {}
    bridge.fail = RuntimeError("synthetic delivery failure")
    with pytest.raises(RuntimeError, match="synthetic delivery failure"):
        await tool(chat, bridge, chunk_request)
    assert receipts(browser)[-1]["calls"] == calls and receipts(browser)[-1]["failed_sends"] == 1
    assert filename.encode() not in wire(bridge.sent)
    assert filename.encode() not in wire(receipts(browser))

    no_filename = "orchard-withheld-type.fit"
    unsafe = direct_apple(
        7,
        {"routes": [f"private-dir/{no_filename}"], "data": {"distance": 1}},
        kind="workout",
        type=f"Synthetic-{no_filename}",
    )
    await add_rows(sessions, unsafe)
    await assert_refusal(sessions, dated(provider="apple"), "archive_record_unavailable")
    await assert_refusal(sessions, dict(INVENTORY, provider="apple"), "archive_record_unavailable")


async def test_raw_pages_resolve_exact_witness_or_preserve_projection(sessions):
    from support.fresh_archive import fresh_archive

    await check_direct_bodies(sessions)
    for google_first in (True, False):
        async with fresh_archive() as collision:
            await check_google_overwrites_connect_steps(collision, google_first=google_first)
    for with_fit in (True, False):
        async with fresh_archive() as collision:
            await check_apple_projection_collision(collision, with_fit=with_fit)


async def test_apple_off_only_changes_value_scope(sessions):
    from apple_norm_records import quantity
    from derived_records import PHONE
    from support.fresh_archive import fresh_archive
    from test_apple_readers import ingest

    apple = direct_apple(2, {"value": 0})
    connect = direct_garmin(2, "steps", str(DAY), {"totalSteps": 0})
    await add_rows(sessions, apple, connect)
    off = Settings(_env_file=None, app_env="test", healthos_sources="google")
    enabled = Settings(_env_file=None, app_env="test", healthos_sources="google,apple")
    request = dated(data_type="steps")
    before = await read_health(sessions, request, settings=off)
    after = await read_health(sessions, request, settings=enabled)
    assert before == after
    assert {row["evidence_id"] for row in before["records"]} == {
        direct_witness("apple", apple),
        direct_witness("garmin", connect),
    }
    chat, browser, bridge = await started(sessions)
    reply, ok = await tool(chat, bridge, request)
    assert ok and reply == before
    (entry,) = receipts(browser)[-1]["calls"]
    assert entry["by_provider"] == {"apple": 1, "garmin": 1}
    assert entry["by_representation"] == {"raw": 2}
    assert entry["response_bytes"] == len(wire(reply))
    async with fresh_archive() as selected:
        next_day = DAY + timedelta(days=1)
        next_start = T0 + timedelta(days=1)
        await ingest(
            selected,
            quantity("StepCount", 53, "count", T0, T0 + timedelta(hours=1)),
            quantity("StepCount", 29, "count", next_start, next_start + timedelta(hours=1)),
        )
        await store(selected, "steps", steps("equal-relay", 29, next_start, source=PHONE))
        raw_undated = direct_apple(
            20,
            {"value": 0},
            type=EXTRA,
            start_time=None,
            end_time=T0,
        )
        await add_rows(selected, raw_undated)
        bounds = {"start_date": str(DAY), "end_date": str(next_day)}
        day = {"action": "daily", **bounds}
        off_daily = await read_health(selected, day, settings=off)
        on_daily = await read_health(selected, day, settings=enabled)
        off_steps = {str(row["date"]): row["selection"]["steps"] for row in off_daily["days"]}
        on_steps = {str(row["date"]): row["selection"]["steps"] for row in on_daily["days"]}
        off_cell, off_tie = off_steps[str(DAY)], off_steps[str(next_day)]
        on_cell, on_tie = on_steps[str(DAY)], on_steps[str(next_day)]
        assert off_cell["value"] is None and on_cell["value"] == 53
        assert off_cell["selection_key"] != on_cell["selection_key"]
        assert off_tie["selected"] == on_tie["selected"]
        assert on_tie["selected"]["provider"] == "GOOGLE" and on_tie["value"] == 29

        inv = dict(INVENTORY, provider="apple")
        assert await read_health(selected, inv, settings=off) == await read_health(
            selected, inv, settings=enabled
        )
        request = dated(next_day, data_type="steps", limit=1)
        first = await read_health(selected, request, settings=off)
        assert first["next_cursor"]
        resume = dict(request, cursor=first["next_cursor"])
        second = await read_health(selected, resume, settings=enabled)
        assert second == await read_health(selected, resume, settings=off)
        assert {entry["provider"] for entry in first["records"] + second["records"]} == {
            "apple",
            "google",
        }
        undated = dict(UNDATED, provider="apple")
        absent = await read_health(selected, undated, settings=off)
        assert absent == await read_health(selected, undated, settings=enabled)
        (metadata,) = absent["records"]
        assert metadata["start"] is None and metadata["end"] == utc(T0)
        assert metadata["evidence_id"] == direct_witness("apple", raw_undated)


async def seed_local_manual(sessions):
    from app.models.manual import ManualMeasurement, ManualWorkout

    identifier = UUID(int=431)
    stamp = T0.astimezone(UTC)
    await add_rows(
        sessions,
        ManualMeasurement(id=identifier, metric="weight", value=-0.000001, measured_at=stamp),
        ManualMeasurement(id=UUID(int=432), metric="weight", value=12, measured_at=stamp),
        ManualWorkout(
            id=identifier,
            exercise_type="Synthetic activity",
            start_time=stamp,
            end_time=stamp + timedelta(minutes=5),
            calories_kcal=0,
        ),
    )
    return identifier


def sample_weight(number, key, *, provider="DEMO"):
    from app.models.health import Weight

    return Weight(
        id=UUID(int=number),
        google_data_point_id=key,
        provider=provider,
        timestamp=T0,
        kilograms=0,
        source_timezone="Europe/Paris",
    )


def plugin_record(number, owner, body, **fields):
    from app.models.plugin_archive import PluginRecord

    return PluginRecord(
        **(
            dict(
                id=str(UUID(int=number)),
                plugin_id=owner,
                channel="delivery",
                kind="quantity",
                source_key="same",
                body=body,
                content_hash=hashlib.sha256(canonical(body)).hexdigest(),
                source_start_time=T0,
                received_at=T0,
                source_name="Synthetic private label",
                device={"private": "device-canary"},
            )
            | fields
        )
    )


async def seed_sample_types(sessions):
    from app.models.health import (
        ExerciseSession,
        HeartRateVariability,
        RestingHeartRate,
        SleepSession,
    )

    timestamps = {"timestamp": T0}
    interval = {"start_time": T0, "end_time": T0 + timedelta(hours=5)}
    definitions = (
        (Steps, interval | {"count": 0}),
        (HeartRate, timestamps | {"bpm": 65, "motion_context": None}),
        (RestingHeartRate, timestamps | {"bpm": 49, "calculation_method": "synthetic"}),
        (
            HeartRateVariability,
            timestamps | {"rmssd": 0, "metrics": {"sample": True, "extra": "hidden"}},
        ),
        (OxygenSaturation, timestamps | {"spo2": 98}),
        (SleepSession, interval | {"duration_seconds": 18_000, "awake_seconds": 0}),
        (ExerciseSession, interval | {"exercise_type": "synthetic", "duration_seconds": 18_000}),
    )
    rows = []
    for key, (model, fields) in enumerate(definitions, start=470):
        rows.append(
            model(
                id=UUID(int=key),
                google_data_point_id=f"demo:sample-{key}",
                provider="DEMO",
                source_timezone="Europe/Paris",
                **fields,
            )
        )
    await add_rows(sessions, *rows)
    return rows


async def test_default_all_seven_provider_inventory_matches_records(sessions):
    from app.models.plugins import InstalledPlugin

    await seed_local_manual(sessions)
    await seed_sample_types(sessions)
    await add_rows(
        sessions,
        archive_row(434, {"value": 0}, data_type="weight", source_start_time=T0),
        direct_garmin(435, "steps", str(DAY), {"value": 0}),
        direct_apple(436, {"value": 0}),
        sample_weight(437, "demo:actual-weight"),
        InstalledPlugin(id="example.archive", registry_identity="test", state="disabled"),
        InstalledPlugin(id="example.second", registry_identity="test", state="removed"),
    )
    await add_rows(
        sessions,
        plugin_record(438, "example.archive", {"value": 0}),
        plugin_record(439, "example.second", {"value": 0}),
        plugin_record(440, "example.archive", {"value": 0}, channel="export"),
    )
    await store(sessions, "steps", steps("alternate"))
    await import_activity(sessions, fit_factory.activity())
    request = dated(limit=1)
    groups = await listing(sessions, INVENTORY, "streams")
    fit_request = dated(fit_factory.START.date(), provider="fit")
    dated_bodies = await listing(sessions, request) + await listing(sessions, fit_request)
    bodies = dated_bodies + await listing(sessions, UNDATED)
    assert {item["provider"] for item in groups} == set(PROVIDERS)
    assert {(g["provider"], g["data_type"]): g["count"] for g in groups} == Counter(
        (item["provider"], item["data_type"]) for item in bodies
    )
    for provider in PROVIDERS:
        scoped = await listing(
            sessions, fit_request if provider == "fit" else dict(request, provider=provider)
        )
        assert scoped == [item for item in dated_bodies if item["provider"] == provider]
    demo = {item["data_type"]: item for item in bodies if item["provider"] == "demo"}
    assert len(demo) == 8
    assert demo["hrv"]["payload"] == {"rmssd": "0.0000", "metrics": {"sample": True}}
    aliases = {
        "steps": "steps",
        "sleep": "sleep",
        "daily-resting-heart-rate": "resting-heart-rate",
        "daily-heart-rate-variability": "hrv",
        "daily-oxygen-saturation": "spo2",
    }
    for alias, kind in aliases.items():
        selector = dated(provider="demo", data_type=alias, timezone="Europe/Paris")
        assert await listing(sessions, selector) == [demo[kind]]
        literal = await listing(sessions, dict(selector, type_match="native"))
        assert literal == ([demo[kind]] if kind == alias else [])
    plugin = [item for item in bodies if item["provider"] == "plugin"]
    assert len({item["evidence_id"] for item in plugin}) == 3
    weight = [item for item in bodies if item["data_type"] == "weight"]
    assert {item["provider"] for item in weight} == {"google", "manual", "demo"}
    assert len({item["evidence_id"] for item in weight}) == 4
    assert [item["provider"] for item in weight if item.get("synthetic")] == ["demo"]


async def test_manual_flags_and_demo_evidence_keep_their_origin(sessions):
    from app.models.manual_flags import ManualMeasurementFlagEvent

    identifier = await seed_local_manual(sessions)
    request = dated(provider="manual", limit=1)
    original = await read(sessions, request)
    assert original["next_cursor"]
    rows = await listing(sessions, request)
    assert {item["representation"] for item in rows} == {"manual_entry"}
    assert next(item["payload"] for item in rows if item["data_type"] == "manual-workout") == {
        "exercise_type": "Synthetic activity",
        "calories_kcal": "0.0000",
        "distance_meters": None,
    }
    witness_id = next(
        item["evidence_id"] for item in rows if item["payload"].get("value") == "0.0000"
    )
    for event_id, action in enumerate(("mark", "unmark"), start=1):
        await add_rows(
            sessions,
            ManualMeasurementFlagEvent(
                id=event_id,
                measurement_id=identifier,
                flag="test",
                action=action,
                reason="local only",
                created_at=T0,
            ),
        )
        await assert_refusal(
            sessions, dict(request, cursor=original["next_cursor"]), "stale_cursor"
        )
        rows = await listing(sessions, request)
        assert any(item["data_type"] == "manual-workout" for item in rows)
        assert (witness_id in {item["evidence_id"] for item in rows}) == (action == "unmark")
    await add_rows(
        sessions,
        sample_weight(441, "demo:weight"),
        sample_weight(442, "demo:weight:v2"),
        sample_weight(443, "only-provider"),
        sample_weight(444, "demo:only-prefix", provider=GOOGLE),
        sample_weight(445, "Demo:wrong-case"),
    )
    (sample,) = await listing(sessions, dated(provider="demo", data_type="weight"))
    assert sample["synthetic"] is True
    assert sample["representation"] == "sample_projection"
    assert sample["payload"] == {"kilograms": "0.00000"}
    assert f".{UUID(int=442)}." in sample["evidence_id"]

    independent = hashlib.sha256(
        canonical(
            [
                "manual/1",
                "manual_measurements",
                "weight",
                utc(T0),
                None,
                {"metric": "weight", "value": "0.0000", "unit": "kg"},
            ]
        )
    ).hexdigest()
    assert witness_id == f"record.manual.{identifier}.{independent}"


async def test_plugin_native_and_adopted_record_count_once(sessions, monkeypatch):
    from support.plugin_adoption import BINDING, RECORD, STAMP, insert_old_record, receipt

    from app.models.plugin_archive import PluginLegacyArchive, PluginObservation
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records

    samples = [-0.0, 1.25e-23, 1e15, 1e16, *range(22_000)]
    body = {"samples": samples, "unit": "count", "private": {"nested": "canary"}}
    await add_rows(sessions, InstalledPlugin(id=BINDING.plugin_id, registry_identity="test"))
    native = plugin_record(450, BINDING.plugin_id, body, source_start_time=STAMP)
    mapping_id = str(UUID(int=451))
    digest = native.content_hash
    lower_version = {"value": 20}
    lower_digest = hashlib.sha256(canonical(lower_version)).hexdigest()
    async with sessions.begin() as session:
        conn = await session.connection()
        await conn.run_sync(RECORD.create)
        await conn.run_sync(lambda c: insert_old_record(c, row_id=10, body=body))
        await conn.run_sync(
            lambda c: insert_old_record(
                c, row_id=2, body=lower_version, received_at=STAMP + timedelta(days=1)
            )
        )
    await add_rows(
        sessions,
        native,
        PluginLegacyArchive(
            id=mapping_id,
            plugin_id=BINDING.plugin_id,
            evidence_type="record",
            legacy_table=RECORD.name,
            legacy_pk="10",
            channel="delivery",
            kind="quantity",
            source_key="same",
            content_hash=digest,
            canonical_record_id=receipt(RECORD, 10),
            verified_count=1,
            verified_sha256=digest,
        ),
        PluginLegacyArchive(
            id=str(UUID(int=456)),
            plugin_id=BINDING.plugin_id,
            evidence_type="record",
            legacy_table=RECORD.name,
            legacy_pk="2",
            channel="delivery",
            kind="quantity",
            source_key="same",
            content_hash=lower_digest,
            canonical_record_id=receipt(RECORD, 2),
            verified_count=1,
            verified_sha256=lower_digest,
        ),
    )
    monkeypatch.setattr(
        umay_plugin_records,
        "HOST_BINDINGS",
        umay_plugin_records.ArchiveBindings(
            retained=(
                umay_plugin_records.RetainedRecords(
                    BINDING, RECORD, "id", lambda pk: "legacy:old_samples:" + pk
                ),
            ),
            quantities=frozenset({(BINDING.plugin_id, "delivery", "quantity")}),
        ),
    )
    await add_rows(
        sessions,
        plugin_record(
            458,
            BINDING.plugin_id,
            {"value": 44},
            received_at=STAMP - timedelta(days=1),
            source_start_time=STAMP,
        ),
    )
    request = dated(STAMP.date(), provider="plugin")
    (descriptor,) = (await read(sessions, request))["records"]
    expected_witness = protected_witness("plugin", "legacy", mapping_id, digest)
    assert descriptor["evidence_id"] == expected_witness
    assert descriptor["representation"] == "json_descriptor"
    assert await read_chunks(sessions, request, descriptor) == canonical(
        {"samples": samples, "unit": "count"}
    )
    byte_request = dict(request, cursor=descriptor["payload"]["chunk_cursor"])
    for event_id, action in enumerate(("source_deleted", "source_returned"), start=452):
        await add_rows(
            sessions,
            PluginObservation(
                id=str(UUID(int=event_id)),
                plugin_id=BINDING.plugin_id,
                record_id=native.id,
                event=action,
                created_at=T0 + timedelta(seconds=event_id),
            ),
        )
        await assert_refusal(sessions, byte_request, "stale_cursor")
        rows = (await read(sessions, request))["records"]
        assert [item["evidence_id"] for item in rows] == (
            [expected_witness] if action == "source_returned" else []
        )
    async with sessions.begin() as session:
        await session.execute(RECORD.update().where(RECORD.c.id == 10).values(body={"value": 99}))
    assert (await read(sessions, request))["records"] == []
    await assert_refusal(sessions, byte_request, "stale_cursor")
    await add_rows(
        sessions,
        plugin_record(
            457,
            BINDING.plugin_id,
            {"value": 55},
            source_start_time=STAMP + timedelta(days=2),
            received_at=STAMP + timedelta(days=3),
        ),
    )
    assert (await read(sessions, request))["records"] == []
    later = await read(sessions, dated((STAMP + timedelta(days=2)).date(), provider="plugin"))
    assert [row["payload"] for row in later["records"]] == [{"value": 55}]


@pytest.mark.parametrize("state", ["disabled", "failed", "removed", "pending_restart", "active"])
async def test_disabled_plugin_still_has_archived_rows(sessions, state):
    from app.models.plugins import InstalledPlugin

    owner = "example.archive"
    label = "private label with a URL https://example.invalid"
    await add_rows(sessions, InstalledPlugin(id=owner, registry_identity=label, state=state))
    row = plugin_record(459, owner, {"value": 0, "private": {label: label}}, kind=label)
    await add_rows(sessions, row)
    (item,) = await listing(sessions, dated(provider="plugin"))
    code = opaque_label("kind", label)
    assert item["data_type"] == code
    assert item["plugin_id"] == owner
    assert item["plugin_channel"] == "delivery"
    assert item["payload_policy"] == "plugin_health_fields_only"
    assert item["representation"] == "plugin_metadata"
    assert item["payload"] is None
    assert label.encode() not in wire(item)
    assert item["evidence_id"] == protected_witness("plugin", "native", row.id, row.content_hash)
    assert await listing(sessions, dated(provider="plugin", data_type=code)) == [item]


def evidence_settings(marker=b"synthetic evidence"):
    return Settings(_env_file=None, app_env="test", app_ui_token=hashlib.sha256(marker).hexdigest())


async def test_archive_protected_version_vectors(sessions):
    """Python signer against an independent stdlib oracle; the database never computes a tag."""
    from app.services.umay.archive_cursor import archive_evidence

    first = evidence_settings()
    roots_and_namespaces = (
        first,
        evidence_settings(b"synthetic replacement"),
        first.model_copy(update={"database_url": first.database_url + "_alternate"}),
    )
    label = "Akış e\u0301 🧪"
    digest = hashlib.sha256(b"synthetic version").hexdigest()
    tags = set()
    for settings in roots_and_namespaces:
        signer = archive_evidence(settings)
        for provider, store_name, identifier in (
            ("garmin", "direct", 15),
            ("apple", "direct", 15),
            ("plugin", "native", UUID(int=15)),
            ("plugin", "legacy", UUID(int=15)),
        ):
            tag = signer.version(provider, store_name, identifier, digest)
            assert tag == protected_witness(
                provider, store_name, identifier, digest, settings=settings
            )
            tags.add(tag.rsplit(".", 1)[1])
        for domain in ("kind", "channel"):
            expected = opaque_label(domain, label, settings=settings)
            assert signer.label(domain, label) == expected
            tags.add(expected.split("-", 1)[1])
    assert len(tags) == 18
    signer = archive_evidence(first)
    with pytest.raises(ValueError, match="identifier"):
        signer.version("garmin", "direct", 0, digest)
    with pytest.raises(ValueError, match="digest"):
        signer.version("garmin", "direct", 1, digest.upper())


def _leaves(value):
    """Every bytes and text leaf of a bound value, including nested and JSON parameters."""
    if isinstance(value, bytes | bytearray | memoryview):
        data = bytes(value)
        yield data
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return
        yield text
        try:
            yield from _leaves(json.loads(text))
        except ValueError:
            return
    elif isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(key)
            yield from _leaves(item)
    elif isinstance(value, list | tuple | set | frozenset):
        for item in value:
            yield from _leaves(item)


def _relation_carrier(data):
    """The one binary bind archive reads send: a JSON relation, an array of flat objects."""
    try:
        rows = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return isinstance(rows, list) and all(
        isinstance(row, dict) and not any(isinstance(v, dict | list) for v in row.values())
        for row in rows
    )


def _assert_no_key_material(sent, secrets_, tags):
    binary = [*secrets_, *(bytes.fromhex(tag) for tag in tags)]
    text = [form for secret in binary for form in (secret.hex(), secret.hex().upper())]
    raw_text = [form.encode("ascii") for form in text]
    assert sent
    for sql, values in sent:
        assert not any(form in sql for form in text), "hex in statement text"
        for leaf in _leaves(list(values)):
            if isinstance(leaf, bytes):
                assert not any(secret in leaf for secret in binary), "binary key material"
                assert not any(form in leaf for form in raw_text), "hex in raw bytes"
            else:
                assert not any(form in leaf for form in text), "hex in decoded text"
        for value in values:
            if isinstance(value, bytes | bytearray | memoryview):
                assert _relation_carrier(bytes(value)), "unrecognised binary carrier"


async def test_archive_database_never_receives_key_material(sessions, monkeypatch):
    """No executed statement or bound value carries the evidence key, a pad or a version tag.

    Captured at the DBAPI cursor, as the database receives them, through nested and JSON
    parameters. Plugin label codes are opaque values the application computed and may be
    sent; key-equivalent material and the version tags of delivered witnesses may not. A
    canary bound on purpose proves the check can fail."""
    from sqlalchemy import LargeBinary, literal
    from support.plugin_adoption import BINDING, RECORD, STAMP, insert_old_record, receipt

    from app.core.config import get_settings
    from app.models.plugin_archive import PluginLegacyArchive
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records
    from app.services.umay.archive_cursor import archive_evidence

    owner = "example.boundary"
    monkeypatch.setattr(
        umay_plugin_records,
        "HOST_BINDINGS",
        umay_plugin_records.ArchiveBindings(
            retained=(
                umay_plugin_records.RetainedRecords(
                    BINDING, RECORD, "id", lambda pk: "legacy:old_samples:" + pk
                ),
            ),
            quantities=frozenset({(owner, "delivery", "quantity")}),
        ),
    )
    await add_rows(
        sessions,
        InstalledPlugin(id=owner, registry_identity="test"),
        InstalledPlugin(id=BINDING.plugin_id, registry_identity="test"),
    )
    retained_body = {"value": 31}
    retained_digest = hashlib.sha256(canonical(retained_body)).hexdigest()
    async with sessions.begin() as session:
        conn = await session.connection()
        await conn.run_sync(RECORD.create)
        await conn.run_sync(
            lambda c: insert_old_record(c, key="retained-only", row_id=31, body=retained_body)
        )
    references = ["private/route-31.gpx"]
    await add_rows(
        sessions,
        plugin_record(91, owner, {"samples": list(range(22_000))}),
        plugin_record(92, owner, {"mood": "invented"}, kind="mood", channel="diary"),
        archive_row(93, {"value": 1}, data_type="steps"),
        direct_garmin(94, "steps", str(DAY), {"steps": 1, "userProfilePK": 424242}),
        direct_apple(
            95,
            {"z": 1, "routes": references, "children": [_ref(references[0])]},
            channel="export",
            kind="workout",
            type="HKWorkoutActivityTypeRunning",
        ),
        PluginLegacyArchive(
            id=str(UUID(int=96)),
            plugin_id=BINDING.plugin_id,
            evidence_type="record",
            legacy_table=RECORD.name,
            legacy_pk="31",
            channel="delivery",
            kind="quantity",
            source_key="retained-only",
            content_hash=retained_digest,
            canonical_record_id=receipt(RECORD, 31),
            verified_count=1,
            verified_sha256=retained_digest,
        ),
    )
    key = archive_evidence(get_settings()).key
    padded = key.ljust(64, b"\0")
    secrets_ = [key, bytes(b ^ 0x36 for b in padded), bytes(b ^ 0x5C for b in padded)]
    engine = sessions.kw["bind"].sync_engine
    sent = []

    def observe(_conn, _cursor, sql, parameters, _context, _many):
        values = parameters.values() if isinstance(parameters, dict) else parameters
        sent.append((sql, list(values or ())))

    event.listen(engine, "before_cursor_execute", observe)
    try:
        inventory = await read(sessions, dict(INVENTORY, provider="plugin"))
        quantity = dated(provider="plugin", data_type="quantity", limit=1)
        page = await read(sessions, quantity)
        (descriptor,) = page["records"]
        assert descriptor["representation"] == "json_descriptor"
        chunk = await read(sessions, dict(quantity, cursor=descriptor["payload"]["chunk_cursor"]))
        listed = await read(sessions, dated(STAMP.date(), provider="plugin"))
        apple = await read(sessions, dated(provider="apple"))
        wide = await read(sessions, dated())
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert inventory["streams"] and chunk["records"][0]["representation"] == "json_chunk"
    tags = {}
    for reply in (page, chunk, listed, apple, wide):
        for row in reply["records"]:
            prefix, *_, tag = row["evidence_id"].split(".")
            store = row.get("plugin_id") == BINDING.plugin_id and "retained" or row["provider"]
            if prefix in ("record", "raw") and row["provider"] in ("plugin", "garmin", "apple"):
                if row["provider"] == "plugin" or "payload_policy" in row:
                    tags.setdefault(store, set()).add(tag)
    # Every exercised store delivered a protected tag: native plugin, retained plugin,
    # filtered Garmin and filtered Apple.
    assert {"plugin", "retained", "garmin", "apple"} <= set(tags), tags
    every_tag = {tag for found in tags.values() for tag in found}
    _assert_no_key_material(sent, secrets_, every_tag)
    # Canaries: the same check fails once key material, a tag or unknown binary is bound,
    # each through the rule named (the escaped one is visible only after JSON decoding).
    escaped = "".join(f"\\u{ord(c):04x}" for c in secrets_[2].hex()).encode()
    for canary, rule in (
        (secrets_[0], "binary key material"),
        (secrets_[1], "binary key material"),
        (b'[{"a":"' + secrets_[2].hex().encode() + b'"}]', "hex in raw bytes"),
        (b"prefix" + bytes.fromhex(next(iter(every_tag))) + b"suffix", "binary key material"),
        (b'[{"a":"' + escaped + b'"}]', "hex in decoded text"),
        (b"\xff\xfe" + secrets_[1].hex().upper().encode(), "hex in raw bytes"),
        (hashlib.sha256(b"invented opaque value").digest(), "unrecognised binary carrier"),
    ):
        probe = []

        def capture(_conn, _cursor, sql, parameters, _context, _many, probe=probe):
            values = parameters.values() if isinstance(parameters, dict) else parameters
            probe.append((sql, list(values or ())))

        event.listen(engine, "before_cursor_execute", capture)
        try:
            async with sessions() as session:
                await session.execute(select(literal(canary, LargeBinary)))
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert escaped.isascii() and secrets_[2].hex().encode() not in escaped
        with pytest.raises(AssertionError, match=rule):
            _assert_no_key_material(sent + probe, secrets_, every_tag)


async def test_archive_private_code_hit_and_miss_do_the_same_work(sessions):
    """A live code, a concealed code (its kind has no eligible record) and an unknown code
    run identical statements; the concealed and unknown codes also give identical replies."""
    from app.models.plugin_archive import PluginObservation
    from app.models.plugins import InstalledPlugin

    owner = "example.concealed"
    await add_rows(sessions, InstalledPlugin(id=owner, registry_identity="test"))
    live = plugin_record(321, owner, {"value": 1}, kind="mood", source_key="live")
    hidden = plugin_record(322, owner, {"value": 2}, kind="sleep-note", source_key="gone")
    await add_rows(sessions, live, hidden)
    await add_rows(
        sessions,
        PluginObservation(
            id=str(UUID(int=323)),
            plugin_id=owner,
            record_id=hidden.id,
            event="source_deleted",
            created_at=T0 + timedelta(seconds=5),
        ),
    )
    codes = {
        "live": opaque_label("kind", "mood"),
        "concealed": opaque_label("kind", "sleep-note"),
        "unknown": "kind-" + hashlib.sha256(b"invented miss").hexdigest(),
    }
    assert len({len(code) for code in codes.values()}) == 1
    engine = sessions.kw["bind"].sync_engine
    shapes, replies = {}, {}
    for name, code in codes.items():
        captured = []

        def observe(_conn, _cursor, sql, parameters, _context, _many, captured=captured):
            if sql.lstrip().upper().startswith(("SELECT", "WITH")):
                captured.append((sql, len(parameters)))

        event.listen(engine, "before_cursor_execute", observe)
        try:
            records = await read(sessions, dated(provider="plugin", data_type=code))
            streams = await read(sessions, dict(INVENTORY, provider="plugin", data_type=code))
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        shapes[name] = captured
        # The envelope echoes the caller's own selector; everything else is compared.
        replies[name] = (
            wire({k: v for k, v in records.items() if k != "data_type"}),
            wire({k: v for k, v in streams.items() if k != "data_type"}),
        )

    # Every statement that selects, groups or orders by the code is the same text with the same
    # binds; the live code additionally admits the one record it returns.
    def selecting(captured):
        return [item for item in captured if "p11_admitted_plugin" not in item[0]]

    assert selecting(shapes["live"]) == shapes["concealed"] == shapes["unknown"]
    assert len(shapes["live"]) - len(shapes["concealed"]) == 1
    assert replies["concealed"] == replies["unknown"]
    assert json.loads(replies["concealed"][0])["records"] == []
    (row,) = json.loads(replies["live"][0])["records"]
    assert row["data_type"] == codes["live"]


@pytest.mark.timeout(300)
async def test_archive_plugin_selector_with_nul_is_a_plain_miss(sessions):
    """A requested kind PostgreSQL text cannot hold is a valid miss, not a bind failure."""
    from app.models.plugins import InstalledPlugin

    owner = "example.nul"
    await add_rows(sessions, InstalledPlugin(id=owner, registry_identity="test"))
    await add_rows(sessions, plugin_record(931, owner, {"mood": 1}, kind="mood"))
    for selector in ("a\u0000b", "kind-\u0000" + "0" * 63):
        assert await listing(sessions, dated(provider="plugin", data_type=selector)) == []
        streams = dict(INVENTORY, provider="plugin", data_type=selector)
        assert await listing(sessions, streams, "streams") == []
    assert len(await listing(sessions, dated(provider="plugin"))) == 1


def _plan_work(plan):
    """Per node: what ran and how many rows it produced and discarded (no timings)."""
    keys = ("Node Type", "Relation Name", "Actual Rows", "Actual Loops")
    removed = (
        "Rows Removed by Filter",
        "Rows Removed by Join Filter",
        "Rows Removed by Index Recheck",
    )
    node = tuple(plan.get(key) for key in (*keys, *removed))
    return (node, tuple(_plan_work(child) for child in plan.get("Plans", ())))


_SELECTOR_HISTORIES = ("withheld", "visible", "deleted-1", "deleted-200", "shared-uuid")
_SELECTOR_PATHS = ("carrier", "cells", "owners", "shadow")


def _selector_path(monkeypatch, path):
    """Force one ownership path: the carrier, complete SQL C and D (``cells``), complete SQL D
    over bound C (``owners``), or the carrier with a test-only core-table retained binding,
    whose adoption check is the correlated shadow EXISTS (``shadow``)."""
    from support.plugin_adoption import BINDING, RECORD

    from app.services.providers import umay_plugin_records
    from app.services.umay import archive_rows

    switched = Counter()
    if path == "cells":
        discover = archive_rows.discover_archive_facts

        async def cells(*args, **kwargs):
            switched[path] += 1
            return replace_dataclass(await discover(*args, **kwargs), facts=None)

        monkeypatch.setattr(archive_rows, "discover_archive_facts", cells)
    elif path == "owners":
        finish = archive_rows.finish_archive_revision

        async def owners(*args, **kwargs):
            switched[path] += 1
            revision, _ = await finish(*args, **kwargs)
            return revision, None

        monkeypatch.setattr(archive_rows, "finish_archive_revision", owners)
    elif path == "shadow":
        core = umay_plugin_records.RetainedRecords(
            BINDING,
            RECORD,
            "id",
            lambda pk: "legacy:old_samples:" + pk,
            physical_table="raw_health_data",
        )
        assert core.table_name in umay_plugin_records._CORE_TABLES
        monkeypatch.setattr(
            umay_plugin_records, "HOST_BINDINGS", umay_plugin_records.ArchiveBindings((core,))
        )
        return RECORD, switched
    return None, switched


async def _seed_adopted_alpha(sessions, core, owner, common):
    """Three alpha records adopted into the core-bound retained table ``core``."""
    from app.models.plugin_archive import PluginLegacyArchive

    # Their native winners are shadowed (concealed), and only the shadow EXISTS can tell.
    adopted = [
        plugin_record(
            970 + n, owner, {"value": 100 + n}, kind="alpha", source_key=f"a{n}", **common
        )
        for n in range(3)
    ]
    await add_rows(sessions, *adopted)
    async with sessions.begin() as writer:
        for n, row in enumerate(adopted):
            await writer.execute(
                core.insert().values(
                    id=n + 1,
                    channel=row.channel,
                    kind=row.kind,
                    key=row.source_key,
                    body=row.body,
                    body_sha256=row.content_hash,
                    source_name="Synthetic",
                    device="Synthetic Watch",
                    start_time=T0,
                    first_seen_at=T0,
                )
            )
    await add_rows(
        sessions,
        *(
            PluginLegacyArchive(
                id=str(UUID(int=980 + n)),
                plugin_id=owner,
                evidence_type="record",
                legacy_table="raw_health_data",
                legacy_pk=str(n + 1),
                channel=row.channel,
                kind=row.kind,
                source_key=row.source_key,
                content_hash=row.content_hash,
                canonical_record_id="legacy:old_samples:" + str(n + 1),
                verified_count=1,
                verified_sha256=row.content_hash,
            )
            for n, row in enumerate(adopted)
        ),
    )


@asynccontextmanager
async def _steady_statistics(sessions):
    """Keep every table's planner statistics as they are while plans are compared.

    ANALYZE and VACUUM, autovacuum's included, need this lock too: one that finished between
    two measurements would replan the later one, whatever the records are. Reads go on."""
    if sessions.kw["bind"].sync_engine.dialect.name != "postgresql":
        yield
        return
    async with sessions() as holder:
        connection = await holder.connection()
        tables = await connection.exec_driver_sql(
            "SELECT string_agg(CAST(CAST(oid AS regclass) AS text), ', ' ORDER BY oid) "
            "FROM pg_class WHERE relkind = 'r' "
            "AND relnamespace = CAST(current_schema() AS regnamespace)"
        )
        await connection.exec_driver_sql(
            f"LOCK TABLE {tables.scalar_one()} IN SHARE UPDATE EXCLUSIVE MODE"
        )
        yield


async def _explained_work(sessions, statements, relation):
    """Per statement, the plan's per-node work and the rows its scans of ``relation`` read."""
    work, rows = [], []
    async with sessions() as session:
        connection = await session.connection()
        for sql, values in statements:
            explained = await connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, FORMAT JSON) " + sql, values
            )
            (plan,) = explained.scalar_one()
            work.append(_plan_work(plan["Plan"]))
            read = 0
            pending = [plan["Plan"]]
            while pending:
                node = pending.pop()
                pending.extend(node.get("Plans", ()))
                if node.get("Relation Name") == relation:
                    read += node["Actual Rows"] * node["Actual Loops"]
            rows.append(read)
    return work, rows


async def _seed_selector_history(sessions, monkeypatch, history, owner, common):
    """Alpha's concealed history for one case of the selector plan test."""
    from app.models.plugin_archive import PluginObservation

    if history in ("withheld", "visible"):
        superseded = [
            plugin_record(
                942 + n,
                owner,
                {"value": -n},
                kind="alpha",
                source_key="held" if history == "withheld" else "live",
                **dict(common, received_at=T0 - timedelta(seconds=n + 1)),
            )
            for n in range(3)
        ]
        await add_rows(sessions, *superseded)
    elif history == "shared-uuid":
        await _seed_shared_uuid_identity(sessions, monkeypatch, owner, UUID(int=941))
    else:
        gone = [
            plugin_record(
                20_000 + n, owner, {"value": n}, kind="alpha", source_key=f"g{n}", **common
            )
            for n in range(int(history.split("-")[1]))
        ]
        await add_rows(sessions, *gone)
        await add_rows(
            sessions,
            *(
                PluginObservation(
                    id=str(UUID(int=30_000 + n)),
                    plugin_id=owner,
                    record_id=row.id,
                    event="source_deleted",
                    created_at=T0 + timedelta(seconds=5),
                )
                for n, row in enumerate(gone)
            ),
        )


_SHARED_SAMPLES = None


def _shared_samples_table():
    """A second, non-core retained table (test-only), shaped like ``old_samples``."""
    global _SHARED_SAMPLES
    if _SHARED_SAMPLES is None:
        from sqlalchemy import MetaData
        from support.plugin_adoption import RECORD

        _SHARED_SAMPLES = RECORD.to_metadata(MetaData(), name="older_samples")
    return _SHARED_SAMPLES


async def _seed_shared_uuid_identity(sessions, monkeypatch, owner, shared):
    """A retained identity (gamma) of three versions, all deleted at the source, whose oldest
    version's mapping shares its UUID with alpha's visible native record; bound as a non-core
    retained store next to whatever bindings the path set."""
    from support.plugin_adoption import BINDING

    from app.models.plugin_archive import PluginLegacyArchive, PluginObservation
    from app.services.providers import umay_plugin_records

    assert owner == BINDING.plugin_id
    table = _shared_samples_table()
    async with sessions.begin() as writer:
        await (await writer.connection()).run_sync(table.create)
    versions = [{"value": 300 + n} for n in range(3)]
    digests = [hashlib.sha256(canonical(body)).hexdigest() for body in versions]
    async with sessions.begin() as writer:
        for n, (body, digest) in enumerate(zip(versions, digests, strict=True)):
            await writer.execute(
                table.insert().values(
                    id=n + 1,
                    channel="diary",
                    kind="gamma",
                    key="shared",
                    body=body,
                    body_sha256=digest,
                    source_name="Synthetic",
                    device="Synthetic Watch",
                    start_time=T0,
                    first_seen_at=T0 - timedelta(days=3 - n),
                )
            )
    ids = [str(shared), str(UUID(int=1982)), str(UUID(int=1983))]
    await add_rows(
        sessions,
        *(
            PluginLegacyArchive(
                id=identifier,
                plugin_id=owner,
                evidence_type="record",
                legacy_table=table.name,
                legacy_pk=str(n + 1),
                channel="diary",
                kind="gamma",
                source_key="shared",
                content_hash=digest,
                canonical_record_id=f"legacy:{table.name}:{n + 1}",
                verified_count=1,
                verified_sha256=digest,
            )
            for n, (identifier, digest) in enumerate(zip(ids, digests, strict=True))
        ),
    )
    await add_rows(
        sessions,
        *(
            PluginObservation(
                id=str(UUID(int=1990 + n)),
                plugin_id=owner,
                legacy_record_id=identifier,
                legacy_record_type="record",
                event="source_deleted",
                created_at=T0 + timedelta(seconds=5),
            )
            for n, identifier in enumerate(ids)
        ),
    )
    bound = umay_plugin_records.HOST_BINDINGS
    spec = umay_plugin_records.RetainedRecords(
        BINDING, table, "id", lambda pk: "legacy:older_samples:" + pk
    )
    monkeypatch.setattr(
        umay_plugin_records,
        "HOST_BINDINGS",
        umay_plugin_records.ArchiveBindings(
            retained=(*bound.retained, spec), quantities=bound.quantities
        ),
    )


@pytest.mark.parametrize("path", _SELECTOR_PATHS)
@pytest.mark.parametrize("history", _SELECTOR_HISTORIES)
async def test_archive_private_selector_work_ignores_concealed_history(
    sessions, monkeypatch, history, path
):
    """Two private kinds with equal visible records run the same statements, binds and, on
    PostgreSQL, the same per-node row work, whatever concealed history the first one has.

    ``withheld``: three superseded versions of a separate winner withheld by a quarantined
    output. ``deleted-N``: N more records of the first kind deleted at the source. ``visible``:
    the superseded versions belong to the returned record's own identity; then the one
    statement that admits that record may rank its own versions, the same per-record work an
    unselected read does for it, and only that statement's row work may differ.
    ``shared-uuid``: alpha's visible native record shares its UUID with a concealed retained
    identity of another store (all versions deleted at the source); admission must not rank it.
    Each history runs on every ownership path (see ``_selector_path``)."""
    from support.plugin_adoption import BINDING

    from app.models.plugin_projection import PluginProjectionOutput
    from app.models.plugins import InstalledPlugin

    core, switched = _selector_path(monkeypatch, path)
    if core is not None:
        async with sessions.begin() as writer:
            await (await writer.connection()).run_sync(core.create)
    # The plugin the retained binding is bound to, so the shadow path applies to these records.
    owner = BINDING.plugin_id
    await add_rows(sessions, InstalledPlugin(id=owner, registry_identity="test"))
    common = dict(channel="diary", source_start_time=T0, received_at=T0)
    visible = {
        kind: plugin_record(number, owner, {"value": 1}, kind=kind, source_key="live", **common)
        for kind, number in (("alpha", 941), ("beta", 951))
    }
    await add_rows(sessions, *visible.values())
    # A winner withheld by a quarantined output: of alpha in the first two histories, of a
    # third kind (gamma, never selected) otherwise, so every history has ownership facts.
    held_kind = "alpha" if history in ("withheld", "visible") else "gamma"
    held = plugin_record(946, owner, {"value": 5}, kind=held_kind, source_key="held", **common)
    sample = sample_weight(947, "demo:selector-held")
    sample.is_quarantined = True
    await add_rows(sessions, held, sample)
    await add_rows(
        sessions,
        PluginProjectionOutput(
            kind="weight",
            normalized_key=sample.google_data_point_id,
            row_id=sample.id,
            plugin_id=owner,
            provider="PLUGIN:" + owner,
            source_code=owner,
            output_key="sample",
            channel=held.channel,
            raw_kind=held.kind,
            source_key=held.source_key,
            record_id=held.id,
            source_record_id="synthetic",
            extra_fields={},
        ),
    )
    await _seed_selector_history(sessions, monkeypatch, history, owner, common)
    if core is not None:
        await _seed_adopted_alpha(sessions, core, owner, common)
    engine = sessions.kw["bind"].sync_engine
    captured, replies = {}, {}
    for kind in visible:
        code = opaque_label("kind", kind)
        statements = []

        def observe(_conn, _cursor, sql, parameters, _context, _many, statements=statements):
            if sql.lstrip().upper().startswith(("SELECT", "WITH")):
                statements.append((sql, tuple(parameters or ())))

        event.listen(engine, "before_cursor_execute", observe)
        try:
            records = await read(sessions, dated(provider="plugin", data_type=code))
            streams = await read(sessions, dict(INVENTORY, provider="plugin", data_type=code))
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        captured[kind] = statements
        (row,) = records["records"]
        assert row["data_type"] == code
        (stream,) = streams["streams"]
        replies[kind] = (
            [{k: v for k, v in row.items() if k not in ("data_type", "evidence_id", "id")}],
            {k: v for k, v in stream.items() if k != "data_type"},
        )
    assert replies["alpha"] == replies["beta"]
    shapes = {
        kind: [(sql, len(values)) for sql, values in found] for kind, found in captured.items()
    }
    assert shapes["alpha"] == shapes["beta"]
    # The forced path was taken: the strategy switched, or the shadow test ran.
    if path in ("cells", "owners"):
        assert switched[path] >= 4, switched
    if path == "shadow":
        assert any("old_samples" in sql for sql, _ in captured["alpha"])
    if path in ("carrier", "shadow"):
        # Both engines, every history (shared-uuid included): the returned record is admitted
        # by one targeted statement, so "admission must not rank it" is tested, not vacuous.
        assert all(
            sum("p11_plugin_target_identity" in sql for sql, _ in found) == 1
            for found in captured.values()
        ), path
    if engine.dialect.name != "postgresql":
        return
    work, retained_rows = {}, {}
    async with _steady_statistics(sessions):
        for kind, found in captured.items():
            work[kind], retained_rows[kind] = await _explained_work(sessions, found, "old_samples")
    if path == "shadow":
        # Every statement that builds plugin members (where the shadow check applies) really
        # reads rows of the retained table, for both kinds.
        for kind, found in captured.items():
            members = [i for i, (sql, _) in enumerate(found) if "p11_plugin_members" in sql]
            assert members and all(retained_rows[kind][i] > 0 for i in members), (
                kind,
                retained_rows[kind],
            )
    differing = [
        index
        for index, (a, b) in enumerate(zip(work["alpha"], work["beta"], strict=True))
        if a != b
    ]
    admissions = [
        i for i, (sql, _) in enumerate(captured["alpha"]) if "p11_plugin_target_identity" in sql
    ]
    if history == "visible" and path in ("carrier", "shadow"):
        # The documented residual, observable here on PostgreSQL (the test engine has no
        # EXPLAIN ANALYZE): the one statement that admits the returned record ranks that
        # record's own versions, so it, and only it, does more work for alpha, whose returned
        # record has superseded versions.
        assert len(admissions) == 1 and differing == admissions, (differing, admissions)
    else:
        # The complete-SQL paths admit through the statement's whole replay, with no per-record
        # ranking statement, so even the visible history does equal work there.
        assert differing == [], (differing, admissions)
        if path in ("cells", "owners"):
            assert admissions == [], admissions


async def test_archive_label_vocabulary_cannot_break_a_read(sessions, monkeypatch):
    """Twenty thousand private kinds: every map is one bind per domain, whatever its size."""
    from sqlalchemy import insert
    from sqlalchemy import text as sa_text

    from app.models.plugin_archive import PluginRecord
    from app.models.plugins import InstalledPlugin

    owner = "example.vocabulary"
    await add_rows(sessions, InstalledPlugin(id=owner, registry_identity="test"))

    def rows(start, stop):
        return [
            {
                "id": str(UUID(int=900_000 + i)),
                "plugin_id": owner,
                "channel": "delivery",
                "kind": f"invented-kind-{i:05d}",
                "source_key": f"v{i}",
                "body": {"value": i},
                "content_hash": hashlib.sha256(canonical({"value": i})).hexdigest(),
                "source_start_time": T0,
                "received_at": T0,
            }
            for i in range(start, stop)
        ]

    engine = sessions.kw["bind"].sync_engine
    binds = {}
    role = []

    selected = []

    def observe(_conn, _cursor, sql, parameters, _context, _many):
        if sql.lstrip().upper().startswith(("SELECT", "WITH")):
            # Each statement keeps its role: the read it serves, its place and its text.
            binds.setdefault(size, []).append((role[-1], sql, len(parameters)))
            if size == 20_000:
                selected.append((sql, tuple(parameters)))

    done = 0
    for size in (3, 20_000):
        async with sessions.begin() as writer:
            await writer.execute(insert(PluginRecord), rows(done, size))
        if engine.dialect.name == "postgresql":
            # Planned with current statistics, as autovacuum leaves a populated store.
            async with sessions.begin() as writer:
                await writer.execute(sa_text("ANALYZE"))
        done = size
        one = opaque_label("kind", "invented-kind-00001")
        event.listen(engine, "before_cursor_execute", observe)
        try:
            role.append("inventory")
            streams = await read(sessions, dict(INVENTORY, provider="plugin"))
            role.append("one kind")
            page = await read(sessions, dated(provider="plugin", data_type=one))
            role.append("plugin page")
            plugin_page = await read(sessions, dated(provider="plugin", limit=1))
            role.append("all providers")
            # Both sizes fill the same three-record page, so the per-record admissions match.
            wide = await read(sessions, dated(limit=3))
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        assert "code" not in streams and "code" not in page and "code" not in wide
        assert streams["streams"] and all(s["provider"] == "plugin" for s in streams["streams"])
        (record,) = page["records"]
        assert record["data_type"] == one
        assert len(plugin_page["records"]) == 1
        assert wide["records"]
    # The vocabulary grew by more than six thousand times; statement by statement, in the same
    # role and with the same text, no statement gained a bind.
    assert [item[0] for item in binds[3]] == [item[0] for item in binds[20_000]]
    for small, large in zip(binds[3], binds[20_000], strict=True):
        assert small == large, (small[0], small[2], large[2])
    assert max(count for *_, count in binds[20_000]) < 32_767
    if engine.dialect.name == "postgresql":
        # No plan reparses a bound label map once per winner: every map function scan runs
        # at most once (a nested loop over a joined map read 20,000 x 20,000 entries, 10 s
        # for one page). A statement may still build a map more than once; that is not checked.
        async with sessions() as session:
            connection = await session.connection()
            for sql, values in selected:
                explained = await connection.exec_driver_sql(
                    "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, FORMAT JSON) " + sql, values
                )
                (plan,) = explained.scalar_one()
                pending = [plan["Plan"]]
                while pending:
                    node = pending.pop()
                    pending.extend(node.get("Plans", ()))
                    if node["Node Type"] == "Function Scan":
                        assert node["Actual Loops"] <= 1, (node.get("Alias"), node["Actual Loops"])


async def test_archive_plugin_public_codes_round_trip(sessions, monkeypatch, caplog):
    from support.plugin_adoption import BINDING, RECORD, STAMP, insert_old_record, receipt

    from app.models.plugin_archive import PluginLegacyArchive
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records
    from app.services.umay import codex_health
    from app.services.umay.archive_evidence_verification import verify_archive_evidence

    settings = evidence_settings()
    monkeypatch.setattr(codex_health, "get_settings", lambda: settings)
    label = "ölçüm e\u0301 🧪"
    body = {"value": 7, "unit": "count", "private": "invented field"}
    retained = plugin_record(591, BINDING.plugin_id, body, source_start_time=STAMP)
    native = plugin_record(
        591, BINDING.plugin_id, body, kind=label, channel=label, source_start_time=STAMP
    )
    await add_rows(sessions, InstalledPlugin(id=BINDING.plugin_id, registry_identity="test"))
    async with sessions.begin() as writer:
        connection = await writer.connection()
        await connection.run_sync(RECORD.create)
        await connection.run_sync(lambda conn: insert_old_record(conn, body=body))
    await add_rows(
        sessions,
        native,
        PluginLegacyArchive(
            id=retained.id,
            plugin_id=BINDING.plugin_id,
            evidence_type="record",
            legacy_table=RECORD.name,
            legacy_pk="1",
            channel=retained.channel,
            kind=retained.kind,
            source_key=retained.source_key,
            content_hash=retained.content_hash,
            canonical_record_id=receipt(RECORD, 1),
            verified_count=1,
            verified_sha256=retained.content_hash,
        ),
    )
    spec = umay_plugin_records.RetainedRecords(
        BINDING, RECORD, "id", lambda pk: "legacy:old_samples:" + pk, kinds=frozenset({"quantity"})
    )
    monkeypatch.setattr(
        umay_plugin_records,
        "HOST_BINDINGS",
        umay_plugin_records.ArchiveBindings(
            retained=(spec,), quantities=frozenset({(BINDING.plugin_id, "delivery", "quantity")})
        ),
    )
    kind, channel = (
        opaque_label(domain, label, settings=settings) for domain in ("kind", "channel")
    )
    request = dated(STAMP.date(), provider="plugin")
    caplog.set_level(logging.INFO, logger="app.services.umay.health_transfer")
    chat, browser, bridge = await started(sessions)
    page, ok = await tool(chat, bridge, request | {"limit": 1})
    assert ok
    (metadata,) = from_page(page, "records")
    assert metadata["data_type"] == kind and metadata["plugin_channel"] == channel
    assert metadata["representation"] == "plugin_metadata" and metadata["payload"] is None
    (approved,) = (await read(sessions, request | {"cursor": page["next_cursor"]}))["records"]
    assert approved["data_type"] == "quantity" and approved["plugin_channel"] == "delivery"
    assert approved["payload"] == {"value": 7, "unit": "count"}
    assert [
        row["data_type"]
        for row in await listing(sessions, dict(INVENTORY, provider="plugin", limit=1), "streams")
    ] == [kind, "quantity"]
    assert await listing(sessions, request | {"data_type": kind}) == [metadata]
    assert await listing(sessions, request | {"data_type": "quantity"}) == [approved]
    old_code = "kind-" + hashlib.sha256(label.encode()).hexdigest()
    assert await listing(sessions, request | {"data_type": old_code}) == []
    async with sessions() as reader:
        for store, item in (("native", metadata), ("legacy", approved)):
            expected = protected_witness(
                "plugin", store, native.id, native.content_hash, settings=settings
            )
            assert item["evidence_id"] == expected
            assert await verify_archive_evidence(
                reader, settings, expected, policy="plugin_health_fields_only"
            )
    assert metadata["evidence_id"] != approved["evidence_id"]
    private = (label, old_code, native.content_hash, receipt(RECORD, 1), body["private"])
    assert all(value not in repr((metadata, approved, bridge.sent[-1])) for value in private)
    assert all(
        value not in repr(receipts(browser)) + caplog.text
        for value in (*private, kind, channel, metadata["evidence_id"])
    )


@pytest.mark.parametrize(
    ("stored", "body"),
    [
        ('{"value": 0.1}', "matched"),
        ('{"value": 0.10000000000000001}', "mismatched"),
        ('{"value": 0.1000000000000000055511151231257827021181583404541015625}', "mismatched"),
        ('{"value": 7, "value": 0.1}', "mismatched"),
    ],
)
async def test_archive_retained_read_and_verifier_judge_differently(
    sessions, monkeypatch, stored, body
):
    """Documented difference (docs/PRIVACY.md, Local verification and its limits): a read
    proves a retained body by its decoded value, the verifier judges its stored text. Each body
    decodes to {"value": 0.1}: the read delivers that value; the verifier authenticates the tag
    and reports the body as matched only for the writer's own spelling."""
    from sqlalchemy import text as sa_text
    from support.plugin_adoption import BINDING, RECORD, STAMP, insert_old_record, receipt

    from app.core.config import get_settings
    from app.models.plugin_archive import PluginLegacyArchive
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records
    from app.services.umay.archive_evidence_verification import (
        BodyCheck,
        EvidenceCheck,
        check_archive_evidence,
    )

    value = {"value": 0.1}
    digest = hashlib.sha256(canonical(value)).hexdigest()
    await add_rows(sessions, InstalledPlugin(id=BINDING.plugin_id, registry_identity="test"))
    async with sessions.begin() as writer:
        connection = await writer.connection()
        await connection.run_sync(RECORD.create)
        await connection.run_sync(lambda c: insert_old_record(c, row_id=10, body=value))
        cast_to = "CAST(:t AS json)" if connection.dialect.name == "postgresql" else ":t"
        await connection.execute(
            sa_text(f"UPDATE old_samples SET body = {cast_to} WHERE id = 10"), {"t": stored}
        )
    await add_rows(
        sessions,
        PluginLegacyArchive(
            id=str(UUID(int=451)),
            plugin_id=BINDING.plugin_id,
            evidence_type="record",
            legacy_table=RECORD.name,
            legacy_pk="10",
            channel="delivery",
            kind="quantity",
            source_key="same",
            content_hash=digest,
            canonical_record_id=receipt(RECORD, 10),
            verified_count=1,
            verified_sha256=digest,
        ),
    )
    monkeypatch.setattr(
        umay_plugin_records,
        "HOST_BINDINGS",
        umay_plugin_records.ArchiveBindings(
            retained=(
                umay_plugin_records.RetainedRecords(
                    BINDING, RECORD, "id", lambda pk: "legacy:old_samples:" + pk
                ),
            ),
            quantities=frozenset({(BINDING.plugin_id, "delivery", "quantity")}),
        ),
    )
    (row,) = (await read(sessions, dated(STAMP.date(), provider="plugin")))["records"]
    assert row["payload"] == {"value": 0.1}
    async with sessions() as reader:
        check = await check_archive_evidence(
            reader, get_settings(), row["evidence_id"], policy="plugin_health_fields_only"
        )
    assert check == EvidenceCheck(tag=True, body=BodyCheck(body))


async def test_archive_retained_null_document_and_missing_body_differ(sessions, monkeypatch):
    """One retained witness for the JSON document ``null``: the stored document verifies, a
    missing body (SQL NULL) does not."""
    from sqlalchemy import text as sa_text
    from support.plugin_adoption import BINDING, RECORD, insert_old_record, receipt

    from app.models.plugin_archive import PluginLegacyArchive
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records
    from app.services.umay.archive_evidence_verification import (
        BodyCheck,
        EvidenceCheck,
        check_archive_evidence,
    )

    settings = evidence_settings()
    digest = hashlib.sha256(canonical(None)).hexdigest()
    await add_rows(sessions, InstalledPlugin(id=BINDING.plugin_id, registry_identity="test"))
    async with sessions.begin() as writer:
        connection = await writer.connection()
        await connection.run_sync(RECORD.create)
        await connection.run_sync(lambda c: insert_old_record(c, row_id=12, digest=digest))
    identifier = UUID(int=593)
    await add_rows(
        sessions,
        PluginLegacyArchive(
            id=str(identifier),
            plugin_id=BINDING.plugin_id,
            evidence_type="record",
            legacy_table=RECORD.name,
            legacy_pk="12",
            channel="delivery",
            kind="quantity",
            source_key="same",
            content_hash=digest,
            canonical_record_id=receipt(RECORD, 12),
            verified_count=1,
            verified_sha256=digest,
        ),
    )
    spec = umay_plugin_records.RetainedRecords(
        BINDING, RECORD, "id", lambda pk: "legacy:old_samples:" + pk
    )
    monkeypatch.setattr(
        umay_plugin_records, "HOST_BINDINGS", umay_plugin_records.ArchiveBindings(retained=(spec,))
    )
    ref = protected_witness("plugin", "legacy", identifier, digest, settings=settings)
    found = {}
    for stored in ("null", None):
        async with sessions.begin() as writer:
            connection = await writer.connection()
            value = "CAST(:t AS json)" if connection.dialect.name == "postgresql" else ":t"
            await connection.execute(
                sa_text(f"UPDATE old_samples SET body = {value} WHERE id = 12"), {"t": stored}
            )
        async with sessions() as reader:
            found[stored] = await check_archive_evidence(
                reader, settings, ref, policy="plugin_health_fields_only"
            )
    assert found == {
        "null": EvidenceCheck(tag=True, body=BodyCheck.MATCHED),
        None: EvidenceCheck(tag=True, body=BodyCheck.MISMATCHED),
    }


@pytest.mark.parametrize(
    ("stored", "value"),
    [
        ("1.5", 1.5),
        ("7", 7),
        ("9007199254740993", 9007199254740993),
        ('{"value": 9007199254740993}', {"value": 9007199254740993}),
    ],
)
async def test_archive_retained_number_body_is_listed_with_its_exact_value(
    sessions, monkeypatch, stored, value
):
    """A retained body that is a top-level number is listed and verifies like any other body
    (the SQLite test engine hands such a JSON column to the digest helper as a number), and an
    integer token keeps its exact value on the read side: 2**53 + 1 is not rounded through a
    double (docs/PRIVACY.md, Local verification and its limits). The quantity policy delivers
    only an object's value, so a top-level number is listed with a null payload."""
    from sqlalchemy import text as sa_text
    from support.plugin_adoption import BINDING, RECORD, STAMP, insert_old_record, receipt

    from app.core.config import get_settings
    from app.models.plugin_archive import PluginLegacyArchive
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records
    from app.services.umay.archive_evidence_verification import (
        BodyCheck,
        EvidenceCheck,
        check_archive_evidence,
    )

    settings = evidence_settings()
    digest = hashlib.sha256(canonical(value)).hexdigest()
    await add_rows(sessions, InstalledPlugin(id=BINDING.plugin_id, registry_identity="test"))
    async with sessions.begin() as writer:
        connection = await writer.connection()
        await connection.run_sync(RECORD.create)
        await connection.run_sync(lambda c: insert_old_record(c, row_id=13, body=value))
        cast_to = "CAST(:t AS json)" if connection.dialect.name == "postgresql" else ":t"
        await connection.execute(
            sa_text(f"UPDATE old_samples SET body = {cast_to} WHERE id = 13"), {"t": stored}
        )
    identifier = UUID(int=594)
    await add_rows(
        sessions,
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
    rows = (await read(sessions, dated(STAMP.date(), provider="plugin")))["records"]
    assert [row["payload"] for row in rows] == [value if isinstance(value, dict) else None]
    refs = (
        protected_witness("plugin", "legacy", identifier, digest, settings=settings),
        rows[0]["evidence_id"],
    )
    async with sessions() as reader:
        checks = [
            await check_archive_evidence(reader, keys, ref, policy="plugin_health_fields_only")
            for keys, ref in zip((settings, get_settings()), refs, strict=True)
        ]
    assert checks == [EvidenceCheck(tag=True, body=BodyCheck.MATCHED)] * 2


@pytest.mark.parametrize("shared_uuid", [False, True])
@pytest.mark.parametrize("newest", ["native", "legacy"])
async def test_archive_admission_ranks_an_identity_across_its_stores(
    sessions, monkeypatch, newest, shared_uuid
):
    """One identity with a version in each store: admission reads the identity from the
    returned record's own store and still ranks both stores' versions, so the per-record
    statement returns the same winner as the complete-SQL path (full replay)."""
    from support.plugin_adoption import BINDING, RECORD, STAMP, insert_old_record, receipt

    from app.models.plugin_archive import PluginLegacyArchive
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records
    from app.services.umay import archive_rows

    later = STAMP + timedelta(days=1)
    native = plugin_record(
        601,
        BINDING.plugin_id,
        {"value": 1},
        source_start_time=STAMP,
        received_at=later if newest == "native" else STAMP,
    )
    body = {"value": 2}
    digest = hashlib.sha256(canonical(body)).hexdigest()
    await add_rows(sessions, InstalledPlugin(id=BINDING.plugin_id, registry_identity="test"))
    async with sessions.begin() as writer:
        connection = await writer.connection()
        await connection.run_sync(RECORD.create)
        await connection.run_sync(
            lambda c: insert_old_record(
                c, row_id=20, body=body, received_at=later if newest == "legacy" else STAMP
            )
        )
    await add_rows(
        sessions,
        native,
        PluginLegacyArchive(
            id=native.id if shared_uuid else str(UUID(int=602)),
            plugin_id=BINDING.plugin_id,
            evidence_type="record",
            legacy_table=RECORD.name,
            legacy_pk="20",
            channel="delivery",
            kind="quantity",
            source_key="same",
            content_hash=digest,
            canonical_record_id=receipt(RECORD, 20),
            verified_count=1,
            verified_sha256=digest,
        ),
    )
    monkeypatch.setattr(
        umay_plugin_records,
        "HOST_BINDINGS",
        umay_plugin_records.ArchiveBindings(
            retained=(
                umay_plugin_records.RetainedRecords(
                    BINDING, RECORD, "id", lambda pk: "legacy:old_samples:" + pk
                ),
            ),
            quantities=frozenset({(BINDING.plugin_id, "delivery", "quantity")}),
        ),
    )
    engine = sessions.kw["bind"].sync_engine
    statements = []

    def observe(_conn, _cursor, sql, _parameters, _context, _many):
        statements.append(sql)

    request = dated(STAMP.date(), provider="plugin")
    event.listen(engine, "before_cursor_execute", observe)
    try:
        carrier = await read(sessions, request)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert any("p11_plugin_target_identity" in sql for sql in statements)
    (record,) = carrier["records"]
    assert record["payload"] == ({"value": 1} if newest == "native" else body)
    # The page hands admission its own winner, which a ranking of the addressed store alone
    # would also pick. Start from the losing version instead: the targeted replay reads the
    # identity from the loser's store and must still return the other store's winner, also
    # when both versions carry the same ID (P11D5 cross-store guard).
    ids = {"native": native.id, "legacy": native.id if shared_uuid else str(UUID(int=602))}
    hashes = {"native": native.content_hash, "legacy": digest}
    loser = "legacy" if newest == "native" else "native"
    async with sessions() as session:
        query = ArchiveQuery.model_validate(request)
        plan = await ArchivePlan.from_query(query).with_ownership(session)
        (adapter,) = (a for a in plan.adapters if a.provider == "plugin")
        assert isinstance(adapter, archive_rows.LocalAdapter) and adapter.replay is None
        order = RecordOrder(
            provider="plugin",
            data_type=record["data_type"],
            id=UUID(ids[loser]),
            start=STAMP,
            plugin_store=loser,
        )
        (member,) = adapter.members(session, plan.query, order)
        ranked = (await session.execute(select(member.c.plugin_store, member.c.id))).all()
        assert [(store, str(identifier)) for store, identifier in ranked] == [(newest, ids[newest])]
        admitted = await session.execute(plan.admitted(session, order, hashes[loser]))
        assert admitted.one_or_none() is None
        with pytest.raises(ArchiveRefusal, match="^invalid_cursor$"):
            await target_row(session, plan, order)
    discover = archive_rows.discover_archive_facts

    async def cells(*args, **kwargs):
        return replace_dataclass(await discover(*args, **kwargs), facts=None)

    monkeypatch.setattr(archive_rows, "discover_archive_facts", cells)
    complete = await read(sessions, request)
    assert complete["records"] == carrier["records"]


# Each writer body beside its outcome on the SQLite test engine. Some top-level numbers are
# stored there with the JSON column's NUMERIC affinity and read back respelled; the others,
# including the integers 1 and 0 and both booleans that compare equal to 1.0 and -0.0, keep
# their text. PostgreSQL matches every body.
WRITER_BODIES = (
    (1.0, "mismatched"),
    (-0.0, "mismatched"),
    (1e16, "mismatched"),
    (18446744073709551617, "mismatched"),
    (1.5, "matched"),
    ("text", "matched"),
    (None, "matched"),
    ({"v": -0.0}, "matched"),
    (1, "matched"),
    (0, "matched"),
    (True, "matched"),
    (False, "matched"),
)


@pytest.mark.parametrize(("body", "on_sqlite"), WRITER_BODIES)
async def test_archive_plugin_writer_body_round_trips_to_the_verifier(sessions, body, on_sqlite):
    """A body written by the plugin record writer keeps its stored text, so its authentic
    witness verifies. On PostgreSQL (``json``) that holds for every body. On the SQLite test
    engine some top-level numbers are stored with the NUMERIC affinity the migrations give the
    JSON column and read back respelled: a known test-engine limitation (docs/ARCHITECTURE.md),
    pinned here so a change on either side is noticed."""
    from app.core.plugin_validation import ValueBudget
    from app.models.plugins import InstalledPlugin
    from app.services.archive.plugin_records import insert_versions, prepare_record
    from app.services.umay.archive_evidence_verification import (
        BodyCheck,
        EvidenceCheck,
        check_archive_evidence,
    )

    settings = evidence_settings()
    owner = "example.scalar"
    await add_rows(sessions, InstalledPlugin(id=owner, registry_identity="test"))
    key, row = prepare_record(
        {"key": "k", "kind": "quantity", "body": body}, owner, None, ValueBudget()
    )
    async with sessions.begin() as writer:
        found, _ = await insert_versions(writer, owner, {key: row})
    identifier = UUID(found[key])
    ref = protected_witness("plugin", "native", identifier, row["content_hash"], settings=settings)
    async with sessions() as reader:
        check = await check_archive_evidence(
            reader, settings, ref, policy="plugin_health_fields_only"
        )
        sqlite = reader.get_bind().dialect.name == "sqlite"
    expected = BodyCheck(on_sqlite) if sqlite else BodyCheck.MATCHED
    assert check == EvidenceCheck(tag=True, body=expected), (body, sqlite)


def test_archive_sqlite_scalar_limit_names_only_some_numbers():
    """The architecture note limits the SQLite respelling to the numbers that show it
    (WRITER_BODIES): a top-level 1.5 or 1 keeps its text."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    note = " ".join((root / "docs/ARCHITECTURE.md").read_text().split())
    assert (
        "so some plugin bodies that are a top-level number (`1.0`, `-0.0`, `1e16`, an integer "
        "past 64 bits) read back respelled there" in note
    )
    assert "others, such as `1.5` or `1`, keep their text" in note


async def test_archive_verifier_tries_every_store_past_a_malformed_digest(sessions, monkeypatch):
    """A malformed native digest is a miss for that store only: the intact retained witness
    with the same record identifier is still tried and verifies."""
    from support.plugin_adoption import BINDING, RECORD, insert_old_record, receipt

    from app.models.plugin_archive import PluginLegacyArchive
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records
    from app.services.umay.archive_evidence_verification import (
        BodyCheck,
        EvidenceCheck,
        check_archive_evidence,
    )

    settings = evidence_settings()
    body = {"value": 7}
    retained = plugin_record(592, BINDING.plugin_id, body)
    native = plugin_record(592, BINDING.plugin_id, body, source_key="other")
    native.content_hash = "broken"
    await add_rows(sessions, InstalledPlugin(id=BINDING.plugin_id, registry_identity="test"))
    async with sessions.begin() as writer:
        connection = await writer.connection()
        await connection.run_sync(RECORD.create)
        await connection.run_sync(lambda conn: insert_old_record(conn, body=body))
    await add_rows(
        sessions,
        native,
        PluginLegacyArchive(
            id=retained.id,
            plugin_id=BINDING.plugin_id,
            evidence_type="record",
            legacy_table=RECORD.name,
            legacy_pk="1",
            channel=retained.channel,
            kind=retained.kind,
            source_key=retained.source_key,
            content_hash=retained.content_hash,
            canonical_record_id=receipt(RECORD, 1),
            verified_count=1,
            verified_sha256=retained.content_hash,
        ),
    )
    spec = umay_plugin_records.RetainedRecords(
        BINDING, RECORD, "id", lambda pk: "legacy:old_samples:" + pk, kinds=frozenset({"quantity"})
    )
    monkeypatch.setattr(
        umay_plugin_records,
        "HOST_BINDINGS",
        umay_plugin_records.ArchiveBindings(retained=(spec,)),
    )
    ref = protected_witness(
        "plugin", "legacy", retained.id, retained.content_hash, settings=settings
    )
    async with sessions() as reader:
        check = await check_archive_evidence(
            reader, settings, ref, policy="plugin_health_fields_only"
        )
    assert check == EvidenceCheck(tag=True, body=BodyCheck.MATCHED)


async def test_archive_evidence_key_epoch_and_unavailable(sessions, monkeypatch):
    from app.models.plugins import InstalledPlugin
    from app.services.umay import archive_cursor

    await add_rows(sessions, InstalledPlugin(id="example.archive", registry_identity="test"))
    await add_rows(
        sessions,
        archive_row(1, {"value": 1}),
        direct_garmin(51, "steps", str(DAY), {"ownerId": 2, "value": 3}),
        direct_garmin(52, "stress", str(DAY), {"value": 4}),
        plugin_record(53, "example.archive", {"value": 5}, kind="synthetic kind"),
    )
    request = dated(provider="garmin", limit=1)
    settings = evidence_settings()
    first = await read_health(sessions, request, settings=settings)
    resume = request | {"cursor": first["next_cursor"]}
    fresh = evidence_settings()
    assert (await read_health(sessions, request, settings=fresh))["records"] == first["records"]
    assert (await read_health(sessions, resume, settings=fresh))["records"]
    rotated = evidence_settings(b"synthetic rotation")
    assert (await read_health(sessions, request, settings=rotated))["records"] != first["records"]
    assert (await read_health(sessions, resume, settings=rotated))["code"] == "invalid_cursor"
    development = settings.model_copy(update={"app_ui_token": None})
    assert (await read_health(sessions, request, settings=development))["records"] == (
        await read_health(sessions, request, settings=development)
    )["records"]
    missing = development.model_copy(update={"app_env": "production"})
    assert (await read_health(sessions, request, settings=missing))[
        "code"
    ] == "archive_record_unavailable"
    assert (await read_health(sessions, resume, settings=missing))["code"] == "invalid_cursor"

    hkdf = archive_cursor.HKDF

    def broken_evidence(*args, **kwargs):
        if kwargs["info"] == b"healthos/umay/archive-evidence/1":
            raise RuntimeError("synthetic key derivation failure")
        return hkdf(*args, **kwargs)

    monkeypatch.setattr(archive_cursor, "HKDF", broken_evidence)
    for query in (
        dict(INVENTORY, provider="plugin"),
        dated(
            provider="plugin", data_type=opaque_label("kind", "synthetic kind", settings=settings)
        ),
        request,
    ):
        assert await read_health(sessions, query, settings=settings) == PROTOCOL | {
            "error": "archive_page_refused",
            "code": "archive_record_unavailable",
        }
    # Round 13 (P12A10, B2): a Google page carries the whole source description, so it refuses
    # like the others when only the evidence key cannot be derived.
    assert await read_health(sessions, dated(provider="google"), settings=settings) == PROTOCOL | {
        "error": "archive_page_refused",
        "code": "archive_record_unavailable",
    }
    assert (
        await read_health(sessions, dated(provider="garmin", data_type="stress"), settings=settings)
    )["records"]


async def test_archive_protected_reference_on_every_delivery(sessions):
    from app.services.umay.archive_evidence_verification import verify_archive_evidence

    settings = evidence_settings()
    public = {"series": "€" * 22_000}
    original = direct_garmin(121, "steps", str(DAY), public | {"ownerId": 40})
    small = direct_garmin(122, "stress", str(DAY), {"value": 0, "ownerId": 41})
    clean = direct_garmin(123, "body-battery", str(DAY), {"value": 0})
    await add_rows(sessions, original, small, clean)
    request = dated(provider="garmin")
    page = await read_health(sessions, request, settings=settings)
    items = {item["data_type"]: item for item in page["records"]}
    descriptor, inline = items["steps"], items["stress"]
    ref = protected_direct("garmin", original, settings=settings)
    policy = "garmin_account_fields_omitted"
    assert inline["evidence_id"] == protected_direct("garmin", small, settings=settings)
    assert inline["payload"] == {"value": 0} and inline["payload_policy"] == policy
    assert items["body-battery"]["evidence_id"] == direct_witness("garmin", clean)
    assert descriptor["evidence_id"] == descriptor["payload"]["record_id"] == ref
    assert descriptor["payload_policy"] == policy
    content = canonical(public)
    digest = hashlib.sha256(content).hexdigest()
    cursor = descriptor["payload"]["chunk_cursor"]
    stored = ArchiveCipher.from_settings(settings).open(cursor)
    assert isinstance(stored, BytesPosition) and stored.payload_hash == original.body_sha256
    assert stored.content_sha256 == digest
    for offset in range(0, len(content), CHUNK):
        page = await read_health(sessions, request | {"cursor": cursor}, settings=settings)
        (chunk,) = from_page(page, "records", policies={ref: policy})
        payload = chunk["payload"]
        assert payload["record_id"] == chunk["evidence_id"] == ref
        assert (payload["byte_offset"], payload["total_bytes"], payload["content_sha256"]) == (
            offset,
            len(content),
            digest,
        )
        assert (
            base64.b64decode(payload["chunk_base64"], validate=True)
            == content[offset : offset + CHUNK]
        )
        assert original.body_sha256 not in repr(page)
        cursor = payload["chunk_cursor"]
    assert cursor is None
    async with sessions() as reader:
        assert await verify_archive_evidence(reader, settings, ref, policy=policy)
        assert not await verify_archive_evidence(
            reader, settings, direct_witness("garmin", original), policy=policy
        )
        assert not await verify_archive_evidence(
            reader, evidence_settings(b"replacement"), ref, policy=policy
        )
    successor = direct_garmin(124, "steps", str(DAY), public | {"ownerId": 99})
    successor.first_seen_at = T0 + timedelta(hours=1)
    await add_rows(sessions, successor)
    later = await read_health(sessions, dict(request, data_type="steps"), settings=settings)
    (changed,) = later["records"]
    assert changed["evidence_id"] == protected_direct("garmin", successor, settings=settings) != ref
    assert changed["payload"]["content_sha256"] == digest


async def check_owner_verifier_strict_body(sessions):
    """Only an authentic tag over a matching body verifies; returns whether jsonb respelled."""
    from app.models.plugin_archive import PluginRecord
    from app.models.plugins import InstalledPlugin
    from app.services.umay.archive_evidence_verification import (
        BodyCheck,
        EvidenceCheck,
        check_archive_evidence,
        verify_archive_evidence,
    )

    settings = evidence_settings()
    policy = "garmin_account_fields_omitted"
    lossy = {"calendarDate": str(DAY), "ownerId": 61, "value": -0.0, "peak": 1e16}
    normal = {"calendarDate": str(DAY), "ownerId": 62, "value": 12.5, "peak": 3}
    await store_page(sessions, "stress", [lossy], T0)
    await store_page(sessions, "body-battery", [normal], T0)
    page = await read_health(sessions, dated(provider="garmin"), settings=settings)
    items = {item["data_type"]: item for item in page["records"]}
    async with sessions() as reader:
        rows = {row.kind: row for row in await reader.scalars(select(GarminRawRecord))}
    assert rows["stress"].body_sha256 == hashlib.sha256(canonical(lossy)).hexdigest()
    for kind, row in rows.items():
        assert items[kind]["evidence_id"] == protected_direct("garmin", row, settings=settings)
        assert items[kind]["payload_policy"] == policy
    reread = rows["stress"].body
    respelled = hashlib.sha256(canonical(reread)).hexdigest() != rows["stress"].body_sha256
    assert respelled or reread == lossy
    # Stored versions whose digest column no longer describes the body. No respelling turns
    # 1.5 into 0.0 or 2e16 into 10**16: a zero or a large integer cannot mask an edit.
    edited = direct_garmin(901, "stress", str(DAY), {"ownerId": 63, "value": 4})
    edited.body = {"ownerId": 63, "value": 5}
    zeroed = direct_garmin(902, "stress", str(DAY), {"ownerId": 64, "value": 1.5})
    zeroed.body = {"ownerId": 64, "value": 0.0}
    inflated = direct_garmin(903, "stress", str(DAY), {"ownerId": 65, "peak": 2e16})
    inflated.body = {"ownerId": 65, "peak": 10**16}
    await add_rows(sessions, edited, zeroed, inflated)
    expected = (
        # jsonb may respell the writer's text: the tag holds, the body can be neither confirmed
        # nor refuted, and the boolean verifier does not accept it.
        (rows["stress"], BodyCheck.UNAVAILABLE if respelled else BodyCheck.MATCHED),
        (rows["body-battery"], BodyCheck.MATCHED),
        (edited, BodyCheck.MISMATCHED),
        (zeroed, BodyCheck.MISMATCHED),
        (inflated, BodyCheck.MISMATCHED),
    )
    async with sessions() as reader:
        for row, body in expected:
            ref = protected_direct("garmin", row, settings=settings)
            check = await check_archive_evidence(reader, settings, ref, policy=policy)
            assert check == EvidenceCheck(tag=True, body=body)
            assert check.verified is (body is BodyCheck.MATCHED)
            assert await verify_archive_evidence(reader, settings, ref, policy=policy) is (
                body is BodyCheck.MATCHED
            )
            replaced = await check_archive_evidence(
                reader, evidence_settings(b"replacement"), ref, policy=policy
            )
            assert replaced == EvidenceCheck(tag=False, body=body)
            assert not replaced.verified
            assert not await verify_archive_evidence(
                reader, settings, direct_witness("garmin", row), policy=policy
            )
        missing = protected_witness("garmin", "direct", 904, "0" * 64, settings=settings)
        assert await check_archive_evidence(reader, settings, missing, policy=policy) == (
            EvidenceCheck(tag=False, body=BodyCheck.UNAVAILABLE)
        )
    # A native plugin body edited under its intact stored digest: authentic, mismatched.
    intact = plugin_record(905, "example.archive", {"value": 1.5})
    changed = plugin_record(906, "example.archive", {"value": 1.5}, source_key="edited")
    changed.body = {"value": 0.0}
    await add_rows(sessions, InstalledPlugin(id="example.archive", registry_identity="test"))
    await add_rows(sessions, intact, changed)
    plugin = "plugin_health_fields_only"
    async with sessions() as reader:
        stored = {
            row.id: row.content_hash
            for row in await reader.scalars(select(PluginRecord).order_by(PluginRecord.id))
        }
        for row, body in ((intact, BodyCheck.MATCHED), (changed, BodyCheck.MISMATCHED)):
            ref = protected_witness("plugin", "native", row.id, stored[row.id], settings=settings)
            assert await check_archive_evidence(reader, settings, ref, policy=plugin) == (
                EvidenceCheck(tag=True, body=body)
            )
            assert await verify_archive_evidence(reader, settings, ref, policy=plugin) is (
                body is BodyCheck.MATCHED
            )
            assert await check_archive_evidence(
                reader, evidence_settings(b"replacement"), ref, policy=plugin
            ) == EvidenceCheck(tag=False, body=BodyCheck.UNAVAILABLE)
    return respelled


async def test_archive_owner_verifier_is_strict(sessions):
    from app.db.dialect import database

    respelled = await check_owner_verifier_strict_body(sessions)
    # A lossless store keeps -0.0 and 1e+16 as written; jsonb respells them.
    async with sessions() as reader:
        assert respelled is database(reader).raw_json_respells_numbers


async def _add_with_json_text(sessions, row, text):
    """Store ``row`` with its body as exact JSON text, as a write outside the writer would."""
    from sqlalchemy import String, cast, insert, inspect, literal
    from sqlalchemy.dialects.postgresql import JSON as TEXT_JSON
    from sqlalchemy.dialects.postgresql import JSONB

    mapper = inspect(type(row))
    values = {
        attr.columns[0].key: getattr(row, attr.key)
        for attr in mapper.column_attrs
        if getattr(row, attr.key) is not None
    }
    async with sessions.begin() as writer:
        stored = literal(text, String)
        if writer.get_bind().dialect.name == "postgresql":
            jsonb = isinstance(
                mapper.columns["body"].type.dialect_impl(writer.get_bind().dialect), JSONB
            )
            stored = cast(stored, JSONB if jsonb else TEXT_JSON)
        await writer.execute(insert(mapper.local_table).values({**values, "body": stored}))


def _respelled_text(value, edit):
    text = json.dumps(value, separators=(",", ":"))
    edited = {
        "digits": text.replace('{"v":1.5,', '{"v":1.50000000000000001,', 1),
        "duplicate": text.replace('{"v":1.5,', '{"v":2,"v":1.5,', 1),
    }[edit]
    assert edited != text and json.loads(edited) == value
    return edited


async def test_archive_owner_verifier_judges_the_stored_text(sessions):
    """The verifier judges each stored body as JSON text, not as decoded floats.

    A number that only rounds to the writer's float (1.5 -> 1.50000000000000001) or a
    duplicate member on a text store does not match; an untouched body still verifies."""
    from app.models.plugins import InstalledPlugin
    from app.services.umay.archive_evidence_verification import (
        BodyCheck,
        EvidenceCheck,
        check_archive_evidence,
        verify_archive_evidence,
    )

    settings = evidence_settings()
    body = {"v": 1.5, "small": 1e-07, "tenth": 0.1, "count": 12, "name": 'e\u0301 "q"'}
    garmin = [direct_garmin(911 + n, "stress", str(DAY), dict(body, n=n)) for n in range(3)]
    owner = "example.textual"
    plugin = [plugin_record(921 + n, owner, body, source_key=f"t{n}") for n in range(3)]
    await add_rows(sessions, InstalledPlugin(id=owner, registry_identity="test"))
    await add_rows(sessions, garmin[0], plugin[0])
    for rows in (garmin, plugin):
        for row, edit in zip(rows[1:], ("digits", "duplicate"), strict=True):
            await _add_with_json_text(sessions, row, _respelled_text(row.body, edit))
    async with sessions() as reader:
        jsonb = reader.get_bind().dialect.name == "postgresql"
    direct = "garmin_account_fields_omitted"
    native = "plugin_health_fields_only"
    expected = [
        (direct, protected_direct("garmin", garmin[0], settings=settings), BodyCheck.MATCHED),
        (direct, protected_direct("garmin", garmin[1], settings=settings), BodyCheck.MISMATCHED),
        # jsonb keeps only the last of two members, so the stored value is the writer's own.
        (
            direct,
            protected_direct("garmin", garmin[2], settings=settings),
            BodyCheck.MATCHED if jsonb else BodyCheck.MISMATCHED,
        ),
        *(
            (
                native,
                protected_witness("plugin", "native", row.id, row.content_hash, settings=settings),
                result,
            )
            for row, result in zip(
                plugin,
                (BodyCheck.MATCHED, BodyCheck.MISMATCHED, BodyCheck.MISMATCHED),
                strict=True,
            )
        ),
    ]
    async with sessions() as reader:
        found = [
            (
                await check_archive_evidence(reader, settings, ref, policy=policy),
                await verify_archive_evidence(reader, settings, ref, policy=policy),
            )
            for policy, ref, _ in expected
        ]
    assert found == [
        (EvidenceCheck(tag=True, body=result), result is BodyCheck.MATCHED)
        for _, _, result in expected
    ]


@pytest.mark.parametrize("unreadable", ["deep", "long_integer", "extreme_exponent"])
async def test_archive_verifier_reports_an_unreadable_body_as_mismatched(sessions, unreadable):
    """A stored body the text decoder cannot read keeps its authentic tag and reports a body
    mismatch (docs/PRIVACY.md, Local verification and its limits)."""
    from app.core.jsonb import stored_json
    from app.models.plugins import InstalledPlugin
    from app.services.umay.archive_evidence_verification import (
        BodyCheck,
        EvidenceCheck,
        check_archive_evidence,
        verify_archive_evidence,
    )

    settings = evidence_settings()
    owner = "example.unreadable"
    row = plugin_record(961, owner, {"value": 1})
    text = {
        "deep": '{"value":' + "[" * 12_000 + "]" * 12_000 + "}",
        "long_integer": '{"value":' + "1" * 4_301 + "}",
        # A finite double (zero) whose decimal exponent is past the decimal module's range.
        "extreme_exponent": '{"value":1e-9999999999999999999}',
    }[unreadable]
    # The text decoder refuses it (earlier this refused the whole witness: tag false).
    with pytest.raises((ValueError, RecursionError)):
        stored_json(text)
    await add_rows(sessions, InstalledPlugin(id=owner, registry_identity="test"))
    await _add_with_json_text(sessions, row, text)
    ref = protected_witness("plugin", "native", row.id, row.content_hash, settings=settings)
    policy = "plugin_health_fields_only"
    async with sessions() as reader:
        assert await check_archive_evidence(reader, settings, ref, policy=policy) == (
            EvidenceCheck(tag=True, body=BodyCheck.MISMATCHED)
        )
        assert not await verify_archive_evidence(reader, settings, ref, policy=policy)


async def test_archive_local_receipts_count_delivered_fields_and_separate_sample_dates(
    sessions, caplog
):
    await seed_local_manual(sessions)
    await add_rows(sessions, sample_weight(461, "demo:receipt"))
    chat, browser, bridge = await started(sessions)
    caplog.set_level(logging.INFO, logger="app.services.umay.health_transfer")
    mixed, ok = await tool(chat, bridge, dated(data_type="weight"))
    assert ok
    receipt = receipts(browser)[-1]["calls"][-1]
    assert receipt["by_provider"] == {"demo": 1, "manual": 2}
    assert receipt["by_representation"] == {"sample_projection": 1, "manual_entry": 2}
    assert receipt["counts"]["raw_records"] == receipt["counts"]["metadata_items"] == 0
    assert receipt["sample_data_dates"] == {"first": str(DAY), "last": str(DAY)}
    assert receipt["response_bytes"] == len(wire(mixed))
    assert "records[].payload.kilograms" in receipt["fields"]
    # The invented person's zone is no evidence about the owner.
    assert "Europe/Paris" not in receipt["source_timezones"]
    assert receipt["sample_source_timezones"] == ["Europe/Paris"]
    assert receipt["sample_metadata_items"] == 0
    _, ok = await tool(chat, bridge, dict(INVENTORY, provider="demo"))
    assert ok
    receipt = receipts(browser)[-1]["calls"][-1]
    assert receipt["data_dates"] is None and receipt["metadata_dates"] is None
    assert receipt["sample_metadata_dates"] == {"first": str(DAY), "last": str(DAY)}
    assert receipt["counts"]["metadata_items"] == 1
    assert receipt["sample_metadata_items"] == 1
    assert receipt["source_timezones"] == receipt["sample_source_timezones"] == []
    assert "demo:receipt" not in repr(receipt)
    assert str(DAY) not in caplog.text


async def test_archive_local_narrow_statements_prune_other_populations(sessions):
    from app.models.manual import ManualMeasurement

    engine = sessions.kw["bind"].sync_engine
    statements = []

    def observe(_conn, _cursor, sql, parameters, _context, _many):
        if sql.lstrip().upper().startswith(("SELECT", "WITH")):
            statements.append((sql, len(parameters)))

    async def probe():
        statements.clear()
        request = dated(provider="manual", data_type="height", limit=1)
        first = await read(sessions, request)
        assert first["next_cursor"]
        first_count = len(statements)
        statements.clear()
        await read(sessions, dict(request, cursor=first["next_cursor"]))
        return first_count, len(statements)

    event.listen(engine, "before_cursor_execute", observe)
    try:
        counts = []
        for start, stop in ((500, 508), (508, 564)):
            await add_rows(
                sessions,
                *(
                    ManualMeasurement(
                        id=UUID(int=i),
                        metric="height",
                        value=i - 500,
                        measured_at=T0,
                    )
                    for i in range(start, stop)
                ),
            )
            counts.append(await probe())
            assert all("p11_manual_measurement_members" in sql for sql, _ in statements)
            assert all(
                not any(
                    name in sql
                    for name in (
                        "manual_workouts",
                        "plugin_records",
                        "heart_rate",
                        "raw_health_data",
                        "apple_raw_records",
                        "garmin_raw_records",
                    )
                )
                for sql, _ in statements
            )
        assert counts == [(3, 4), (3, 4)]
        await add_rows(sessions, archive_row(565, {"value": 0}))
        statements.clear()
        await read(sessions, dated(provider="google", data_type=EXTRA))
        assert not any(
            "p11_plugin_winners" in sql or "apple_raw_records" in sql or "garmin_raw_records" in sql
            for sql, _ in statements
        )
    finally:
        event.remove(engine, "before_cursor_execute", observe)


@pytest.mark.parametrize("local_first", [False, True])
async def test_archive_local_claims_and_last_holder(sessions, local_first):
    await check_archive_local_claims(sessions, local_first)


async def check_archive_local_claims(sessions, local_first):
    from app.models.health import Weight
    from app.models.plugin_projection import PluginProjectionOutput
    from app.models.plugins import InstalledPlugin

    key = "demo:claimed-weight"
    sample = sample_weight(473, key)
    sample.is_quarantined = True
    raw = archive_row(474, {"count": 0}, data_type="weight", google_data_point_id=key)
    for row in (sample, raw) if local_first else (raw, sample):
        await add_rows(sessions, row)
    owner = "example.archive"
    await add_rows(sessions, InstalledPlugin(id=owner, state="removed", registry_identity="test"))
    previous = plugin_record(475, owner, {"value": 0})
    winner = plugin_record(476, owner, {"value": 1}, received_at=T0 + timedelta(seconds=1))
    independent = plugin_record(477, owner, {"value": 2}, channel="export")
    await add_rows(sessions, previous, winner, independent)
    await add_rows(
        sessions,
        PluginProjectionOutput(
            kind="weight",
            normalized_key=key,
            row_id=sample.id,
            plugin_id=owner,
            provider="PLUGIN:example.archive",
            source_code=owner,
            output_key="sample",
            channel=previous.channel,
            raw_kind=previous.kind,
            source_key=previous.source_key,
            record_id=previous.id,
            source_record_id="synthetic",
            extra_fields={},
        ),
    )
    for provider in (None, "demo", "google"):
        request = dated(data_type="weight", **({"provider": provider} if provider else {}))
        assert await listing(sessions, request) == []
    (still_available,) = await listing(sessions, dated(provider="plugin"))
    assert still_available["evidence_id"] == protected_witness(
        "plugin", "native", independent.id, independent.content_hash
    )
    old, holder = await hold_steps(sessions)
    async with sessions.begin() as session:
        normalized = await session.scalar(
            select(Steps).where(Steps.google_data_point_id == holder.google_data_point_id)
        )
        normalized.is_quarantined = True
        assert await session.get(Weight, sample.id) is not None
    request = dated(provider="google", data_type="steps")
    assert [row["evidence_id"] for row in await listing(sessions, request)] == [witness(old)]


async def test_archive_demo_sleep_revision_and_reload(sessions):
    from app.models.health import SleepSession
    from app.services.dashboard_views.dashboard import DashboardQuery
    from app.services.dashboard_views.selected_read import traced_dashboard_cell
    from app.services.providers.demo_archive import remove_sample

    await seed_local_manual(sessions)
    await seed_sample_types(sessions)
    options = Settings(_env_file=None, app_env="test", healthos_sources="google")
    sample_list = dated(provider="demo", data_type="sleep")
    first = await read(sessions, dated(provider="demo", limit=1))
    (sleep,) = await listing(sessions, sample_list)

    async def evidence():
        async with sessions() as session:
            return await traced_dashboard_cell(
                session,
                DashboardQuery(DAY, 1, "UTC"),
                DAY,
                "sleep_seconds",
                settings=options,
            )

    traced = await evidence()
    assert traced.evidence and tuple(traced.evidence.ids) == (sleep["evidence_id"],)
    async with sessions.begin() as session:
        stored = await session.scalar(select(SleepSession))
        stored.deep_sleep_seconds = 42
    await assert_refusal(
        sessions, dated(provider="demo", limit=1, cursor=first["next_cursor"]), "stale_cursor"
    )
    (changed,) = await listing(sessions, sample_list)
    assert changed["evidence_id"] == sleep["evidence_id"]
    assert changed["payload"]["deep_sleep_seconds"] == "42.000"
    assert (await evidence()).evidence.digest == traced.evidence.digest
    manual = await listing(sessions, dated(provider="manual"))
    async with sessions.begin() as session:
        await remove_sample(session)
    assert await listing(sessions, sample_list) == []
    await add_rows(sessions, sample_weight(490, "demo:reload"))
    (reloaded,) = await listing(sessions, dated(provider="demo"))
    assert f".{UUID(int=490)}." in reloaded["evidence_id"]
    assert await listing(sessions, dated(provider="manual")) == manual


async def test_archive_plugin_pruning_and_peer_counts(sessions, monkeypatch):
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records

    engine = sessions.kw["bind"].sync_engine
    statements = []

    def observe(_conn, _cursor, sql, _parameters, _context, _many):
        if sql.lstrip().upper().startswith(("SELECT", "WITH")):
            statements.append(sql)

    async def probe(request, count):
        statements.clear()
        page = await read(sessions, request)
        assert sum("archive_quarantine_discovery" in sql for sql in statements) == 1
        # The plugin labels are read once; codes are computed in the application.
        labels = [sql for sql in statements if "archive_plugin_labels" in sql]
        assert len(labels) == 1
        others = [sql for sql in statements if sql not in labels]
        assert sum("archive_quarantine_discovery" not in sql for sql in others) == count
        sql = " ".join(statements)
        assert "p11_plugin_winners" in sql
        assert not any(
            name in sql
            for name in (
                "old_samples",
                "manual_measurements",
                "p11_demo_",
                "raw_health_data",
                "apple_raw_records",
                "garmin_raw_records",
            )
        )
        return page

    owner = "example.archive"
    schema = umay_plugin_records.ArchiveBindings(
        quantities=frozenset({(owner, "delivery", "quantity")}),
    )
    monkeypatch.setattr(umay_plugin_records, "HOST_BINDINGS", schema)
    await add_rows(sessions, InstalledPlugin(id=owner, state="removed", registry_identity="test"))
    await add_rows(sessions, plugin_record(1, owner, {"samples": list(range(22_000))}))
    request = dated(provider="plugin", data_type="quantity", limit=1)
    event.listen(engine, "before_cursor_execute", observe)
    try:
        for first, last in ((2, 10), (10, 66)):
            owners = [f"example.source{i}" for i in range(first, last)]
            await add_rows(
                sessions, *(InstalledPlugin(id=i, registry_identity="test") for i in owners)
            )
            await add_rows(
                sessions,
                *(plugin_record(i, p, {"value": i}) for i, p in enumerate(owners, start=first)),
            )
            page = await probe(request, 3)
            (descriptor,) = page["records"]
            assert descriptor["representation"] == "json_descriptor"
            assert (await probe(dict(request, cursor=page["next_cursor"]), 4))["records"]
            chunk = await probe(dict(request, cursor=descriptor["payload"]["chunk_cursor"]), 3)
            assert chunk["records"][0]["representation"] == "json_chunk"
    finally:
        event.remove(engine, "before_cursor_execute", observe)


async def test_archive_ownership_prepared_once(sessions):
    import asyncio

    from app.services.umay import archive_rows

    await store_page(sessions, "activities", [activity(37, DAY)], T0)
    async with sessions.begin() as writer:
        await normalize_window(writer, DAY, DAY)
        (cell,) = (await writer.scalars(select(ExerciseSession))).all()
        cell.is_quarantined = True
    engine = sessions.kw["bind"].sync_engine
    resolutions = []

    def observe(_conn, _cursor, sql, parameters, _context, _many):
        if sql.lstrip().upper().startswith(("SELECT", "WITH")) and (
            "garmin_activity_results" in sql and "garmin_record_observations" in sql
        ):
            resolutions.append((len(sql.encode()), len(parameters)))

    event.listen(engine, "before_cursor_execute", observe)
    try:
        (entry,) = (await read(sessions, dated(provider="garmin")))["records"]
        assert entry["projection_quarantined"] is True
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert len(resolutions) == 1, resolutions

    reached = asyncio.Event()
    discover = archive_rows.discover_archive_facts

    async def pause(*args, **kwargs):
        await discover(*args, **kwargs)
        reached.set()
        await asyncio.Future()

    with patch.object(archive_rows, "discover_archive_facts", pause):
        pending = asyncio.create_task(read(sessions, dated(provider="garmin")))
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
    await set_projection_quarantine(sessions, cell, False)
    (fresh,) = (await read(sessions, dated(provider="garmin")))["records"]
    assert fresh["projection_quarantined"] is False


async def test_archive_ownership_preserves_activity_partition_across_window(sessions):
    historical = DAY - timedelta(days=40)
    await store_page(sessions, "activities", [activity(37, historical)], T0)
    async with sessions.begin() as writer:
        await normalize_window(writer, historical, historical)
        cell = (await writer.scalars(select(ExerciseSession))).one()
        assert cell.start_time.date() == historical
        cell.is_quarantined = True
    await store_page(sessions, "activities", [activity(37, DAY)], T0 + timedelta(seconds=1))

    request = dated(DAY - timedelta(days=30), end_date=str(DAY))
    (current,) = (await read(sessions, request))["records"]
    assert current["payload"]["startTimeGMT"].startswith(str(DAY))
    assert current["projection_quarantined"] is True


async def test_garmin_account_members_filtered_before_transfer(sessions):
    permitted = {
        "device": {"displayName": "Synthetic watch", "deviceId": 721},
        "activityName": "Free text remains",
        "locations": [{"id": 13, "coordinates": [1.5, 2.5]}],
        "series": [[0, 9], {"value": None}],
        "OwnerId": "case-sensitive",
    }
    incoming = permitted | {
        "userProfilePk": "invented-account-a",
        "userProfilePK": None,
        "ownerId": 10,
        "ownerDisplayName": ["invented-display-a"],
        "ownerFullName": {"invented": 1},
        "ownerProfileImageUrlSmall": False,
        "ownerProfileImageUrlMedium": "invented-image-a",
        "ownerProfileImageUrlLarge": "invented-image-b",
        "series": [[0, 9], {"value": None, "ownerId": ["invented-nested-a"]}],
    }
    bases = {
        kind: {"calendarDate": str(DAY)}
        for kind in (
            "daily-summaries",
            "steps",
            "stress",
            "body-battery",
            "sleep-summaries",
            "hrv-summaries",
            "heart-rate",
            "spo2",
            "sleep",
            "hrv",
        )
    }
    bases["activities"] = activity(721, DAY)
    for kind, body in bases.items():
        await store_page(sessions, kind, [body | incoming], T0)
    await add_rows(sessions, direct_garmin(100, "synthetic-future", str(DAY), incoming))
    bases["synthetic-future"] = {}
    async with sessions() as reader:
        rows = {r.kind: r for r in await reader.scalars(select(GarminRawRecord))}
    assert rows.keys() == bases.keys()
    for kind, body in bases.items():
        request = dated(provider="garmin", data_type=kind, type_match="native")
        (entry,) = (await read(sessions, request))["records"]
        expected = body | permitted
        assert entry["payload"] == expected
        assert entry["representation"] == "filtered_json"
        assert entry["payload_policy"] == "garmin_account_fields_omitted"
        assert entry["evidence_id"] == protected_direct("garmin", rows[kind])
        assert rows[kind].body == body | incoming


async def test_garmin_filtered_relay_and_chunk_bytes(sessions, caplog):
    caplog.set_level(logging.INFO, logger="app.services.umay.health_transfer")
    private = "invented-account-b"
    genuine = "€" * 24_000
    day = {"calendarDate": str(DAY)}
    permitted = day | {"z": genuine, "series": [{"value": 4}, None]}
    huge = permitted | {"series": [{"value": 4, "userProfilePK": private}, None]}
    inline = day | {"ownerDisplayName": private * 5_000, "value": 2}
    clean = day | {"value": 3, "device": {"displayName": "Synthetic watch"}}
    for kind, value in (("steps", huge), ("stress", inline), ("body-battery", clean)):
        await store_page(sessions, kind, [value], T0)
    async with sessions() as reader:
        stored = {r.kind: r for r in await reader.scalars(select(GarminRawRecord))}
    chat, browser, bridge = await started(sessions)
    request = dated(provider="garmin")
    page, ok = await tool(chat, bridge, request)
    assert ok
    label = "garmin_account_fields_omitted"
    policies = {protected_direct("garmin", stored[kind]): label for kind in ("steps", "stress")}
    entries = {entry["data_type"]: entry for entry in from_page(page, "records", policies=policies)}
    assert len(wire(bridge.sent[-1])) < MAX_CLIENT_FRAME_BYTES
    assert entries["stress"]["payload"] == day | {"value": 2}
    assert entries["stress"]["representation"] == "filtered_json"
    assert entries["stress"]["payload_policy"] == "garmin_account_fields_omitted"
    assert entries["body-battery"]["representation"] == "raw"
    assert "payload_policy" not in entries["body-battery"]
    assert entries["body-battery"]["payload"] == clean
    steps_entry = entries["steps"]
    info = steps_entry["payload"]
    expected = canonical(permitted)
    digest = hashlib.sha256(expected).hexdigest()
    assert steps_entry["representation"] == "json_descriptor"
    assert steps_entry["payload_policy"] == "garmin_account_fields_omitted"
    assert steps_entry["evidence_id"] == protected_direct("garmin", stored["steps"])
    assert hashlib.sha256(canonical(huge)).hexdigest() == stored["steps"].body_sha256
    assert (info["content_sha256"], info["total_bytes"]) == (digest, len(expected))
    cursor = info["chunk_cursor"]
    for offset in range(0, len(expected), CHUNK):
        chunk, ok = await tool(chat, bridge, dict(request, cursor=cursor))
        assert ok
        (entry,) = from_page(chunk, "records", policies=policies)
        assert len(wire(bridge.sent[-1])) < MAX_CLIENT_FRAME_BYTES
        assert entry["representation"] == "json_chunk"
        assert entry["payload_policy"] == "garmin_account_fields_omitted"
        assert entry["evidence_id"] == steps_entry["evidence_id"]
        payload = entry["payload"]
        assert (payload["content_sha256"], payload["total_bytes"]) == (digest, len(expected))
        assert payload["byte_offset"] == offset
        assert (
            base64.b64decode(payload["chunk_base64"], validate=True)
            == expected[offset : offset + CHUNK]
        )
        cursor = payload["chunk_cursor"]
    assert cursor is None
    calls = receipts(browser)[-1]["calls"]
    assert calls[0]["by_representation"] == {"raw": 1, "filtered_json": 1, "json_descriptor": 1}
    assert all(call["by_representation"] == {"json_chunk": 1} for call in calls[1:])
    for value in (private, digest, info["chunk_cursor"], steps_entry["evidence_id"]):
        assert value not in caplog.text
        assert value not in repr(calls)
    assert private not in repr(bridge.sent)
    previous = receipts(browser)[-1]
    bridge.fail = RuntimeError("synthetic filtered bridge failure")
    with pytest.raises(RuntimeError, match="synthetic filtered bridge failure"):
        await tool(chat, bridge, dict(request, cursor=info["chunk_cursor"]))
    failed = receipts(browser)[-1]
    assert failed["calls"] == previous["calls"] and failed["counts"] == previous["counts"]
    assert failed["failed_sends"] == 1


def test_archive_garmin_disclosures_agree():
    from pathlib import Path

    from app.services.umay.codex_chat_thread import HEALTH_TOOL

    root = Path(__file__).resolve().parents[1]
    sources = (
        (root / "docs/PRIVACY.md").read_text(),
        (root / "docs/PRIVACY.tr.md").read_text(),
        (root / "docs/UMAY_TRANSFER.md").read_text(),
        HEALTH_TOOL["description"],
    )
    for source, terms in zip(
        sources,
        (
            (
                "Garmin account and profile ID fields",
                "profile-image links",
                "delivered bytes",
                "identifies the stored version with a protected tag",
            ),
            (
                "Garmin hesap ve profil kimliği alanlarını",
                "profil resmi bağlantılarını",
                "gönderilen baytları",
                "saklanan sürümü korumalı bir etiketle belirtir",
            ),
            (
                "Garmin account/profile ID fields",
                "garmin_account_fields_omitted",
                "every chunk",
                "identifies the stored version with a protected tag",
            ),
            (
                "Garmin account/profile ID fields",
                "garmin_account_fields_omitted",
                "total_bytes",
                "identifies the stored version with a protected tag",
            ),
        ),
        strict=True,
    ):
        for term in terms:
            assert term in " ".join(source.split()), term


def _ref(path):
    return {"tag": "FileReference", "path": path}


def _deep_reference(leaf):
    for index in range(60):
        leaf = {"tag": "Level", "children": [leaf], "i": index}
    return leaf


def apple_reference_cases():
    route = "workout-routes/route_2026-01-01_1.gpx"
    basename = "route_2026-01-01_1.gpx"
    tag = {"tag": "FileReference"}
    return [
        (
            "workout",
            {
                "routes": [route],
                "children": [_ref("/" + route)],
                "metadata": {"note": "see " + basename, "other": 1},
            },
            {"children": [tag], "metadata": {"other": 1}},
        ),
        ("workout", {"routes": [], "events": [{"type": "pause"}]}, None),
        ("workout", {"routes": [1, {"a": "r9.gpx"}, None, "r9.gpx"], "x": "r9.gpx"}, {}),
        ("workout", {"routes": [{"path": "r9.gpx"}], "x": "r9.gpx"}, None),
        (
            "record",
            {
                "children": [_ref("1")],
                "beats": list(range(12)),
                "list": [{"a": 2}, {"a": 3}, "x", "y", "z", "w", "v", "u", "t", "s", "r", "q"],
            },
            {
                "children": [tag],
                "beats": list(range(12)),
                "list": [{"a": 2}, {"a": 3}, "x", "y", "z", "w", "v", "u", "t", "s", "r", "q"],
            },
        ),
        (
            "record",
            {"children": [_ref("dir/0")], "a": [0, 1, 2], "n": [[1, 2], [3, 4]]},
            {"children": [tag], "a": [0, 1, 2], "n": [[1, 2], [3, 4]]},
        ),
        ("workout", {"routes": ["C:\\routes\\r1.gpx"], "m": {"k": "r1.gpx here"}}, {"m": {}}),
        (
            "record",
            {"children": [_ref("a/r2.gpx")], "m": {"r2.gpx": 5, "keep": 6}},
            {"children": [tag], "m": {"keep": 6}},
        ),
        (
            "record",
            {"children": [_ref("a/r3.gpx")], "x": [["a", "r3.gpx", "b"], ["r3.gpx"]]},
            {"children": [tag], "x": [["a", "b"], []]},
        ),
        (
            "record",
            {"children": [_ref("123")], "n": 123, "s": "x123y", "a": [123, "123"]},
            {"children": [tag], "n": 123, "a": [123]},
        ),
        (
            "workout",
            {
                "routes": ['rutas/ruta_ñ"q\\é\u2028.gpx'],
                "m": 'x ruta_ñ"q\\é\u2028.gpx y',
                "e": "\u0001ok",
            },
            {"e": "\u0001ok"},
        ),
        (
            "workout",
            {
                "routes": [route, route],
                "children": [_ref(route), _ref("/" + route), _ref(basename)],
            },
            {"children": [tag, tag, tag]},
        ),
        (
            "record",
            {"children": [{"tag": ["FileReference"], "path": "z/r4.gpx"}], "m": "r4.gpx"},
            None,
        ),
        ("malformed-r4.gpx", {"children": [{"tag": ["FileReference"], "path": "z/r4.gpx"}]}, None),
        ("record", _ref("z/r5.gpx") | {"v": "r5.gpx"}, tag),
        ("record", {"children": [_ref(77)], "v": "77"}, {"children": [tag], "v": "77"}),
        (
            "record",
            {"children": [_deep_reference(_ref("deep/r6.gpx"))], "v": "r6.gpx"},
            {"children": [_deep_reference(tag)]},
        ),
        (
            "record",
            {"children": [_ref("dir/")], "v": "dir/x", "w": "x"},
            {"children": [tag], "w": "x"},
        ),
        (
            "record",
            {"children": [_ref("")], "v": "", "w": "x"},
            {"children": [tag], "v": "", "w": "x"},
        ),
        ("hae_workout", {"workout": {"route": [{"lat": 1}], "children": [_ref("r7.gpx")]}}, None),
        ("record", {"routes": ["r8.gpx"], "v": "r8.gpx"}, None),
        ("reveals-" + basename, {"children": [_ref(route)]}, False),
        ("workout", {"routes": ["work"]}, False),
        (
            "record",
            {"children": [_ref("p/r10.gpx")], "r10.gpx": {"r10.gpx": "r10.gpx", "k": 1}},
            {"children": [tag]},
        ),
        (
            "record",
            {
                "children": [_ref("p/r11.gpx")],
                "a": ["r11.gpx", "r11.gpx", {"x": "r11.gpx", "y": 1}, "r11.gpx", 4],
            },
            {"children": [tag], "a": [{"y": 1}, 4]},
        ),
        ("record", {"children": [_ref("tag")], "tags": "a", "x": 1}, {"children": [{}], "x": 1}),
        (
            "workout",
            {"routes": ["a.gpx"], "children": [{"routes": ["b.gpx"], "tag": "X"}], "b": "b.gpx"},
            {"children": [{"routes": ["b.gpx"], "tag": "X"}], "b": "b.gpx"},
        ),
        (
            "record",
            {"children": [_ref("10")], "a": list(range(12))},
            {"children": [tag], "a": list(range(12))},
        ),
    ]


async def test_archive_apple_filtered_bytes_parity(sessions):
    for index, (kind, body, expected) in enumerate(apple_reference_cases(), start=1):
        refused = expected is False
        expected = body if expected is None else expected
        native = (
            f"synthetic-{index}-{kind}"
            if kind.startswith(("reveals", "malformed"))
            else (f"synthetic-{index}")
        )
        channel = "hae" if kind == "hae_workout" else "export"
        kind = "record" if kind.startswith(("reveals", "malformed")) else kind
        row = direct_apple(index, body, type=native, channel=channel, kind=kind)
        await add_rows(sessions, row)
        request = dated(provider="apple", data_type=native, type_match="native")
        if refused:
            await assert_refusal(sessions, request, "archive_record_unavailable")
            continue
        (entry,) = (await read(sessions, request))["records"]
        assert canonical(entry["payload"]) == canonical(expected), index
        if expected != body:
            assert entry["evidence_id"] == protected_direct("apple", row)
            assert entry["representation"] == "filtered_json"
            assert entry["payload_policy"] == "apple_file_references_omitted"
        else:
            assert entry["evidence_id"] == direct_witness("apple", row)
            assert entry["representation"] == "raw"
            assert "payload_policy" not in entry


@pytest.mark.parametrize("duplicates", [False, True])
async def test_archive_apple_reference_limit(sessions, duplicates):
    for size in (511, 512, 513):
        routes = ["route.gpx" if duplicates else f"route/{i}.gpx" for i in range(size)]
        row = direct_apple(
            size,
            {"routes": routes, "distance": 1},
            type=f"workout-{size}",
            channel="export",
            kind="workout",
        )
        await add_rows(sessions, row)
        request = dated(provider="apple", data_type=row.type, type_match="native")
        if size == 513:
            await assert_refusal(sessions, request, "archive_record_unavailable")
            await assert_refusal(
                sessions,
                dict(INVENTORY, provider="apple", data_type=row.type),
                "archive_record_unavailable",
            )
        else:
            (entry,) = (await read(sessions, request))["records"]
            assert entry["payload"] == {"distance": 1}
            assert entry["payload_policy"] == "apple_file_references_omitted"


# Steps 6 and 7 of the P11 fix round: Apple reference bytes, sample receipts, disclosures.

APPLE_REFERENCE_BYTES = 640


def _apple_path(size, tail="", directory="workout-routes/"):
    """An export-shaped route path of exactly `size` UTF-8 bytes, ending in tail + '.gpx'."""
    stem = f"{directory}route_2026-12-01_08-30-00"
    fill = size - len(f"{stem}{tail}.gpx".encode())
    path = f"{stem}{'r' * fill}{tail}.gpx"
    assert fill >= 0 and len(path.encode()) == size
    return path


def _basename(path):
    return path.rsplit("/", 1)[-1]


def _apple_limit_cases():
    """(native type, kind, channel, body, expected permitted body or None when refused)."""
    tag = {"tag": "FileReference"}
    wide = "€" * 24_000  # 72,000 bytes: the row spills to a descriptor
    unrelated = "u" * 6_000  # long permitted value: the cap is for names, not for searched text
    cases = []
    for size in (APPLE_REFERENCE_BYTES - 1, APPLE_REFERENCE_BYTES, APPLE_REFERENCE_BYTES + 1):
        accepted, start = size <= APPLE_REFERENCE_BYTES, len(cases)
        for spill in (False, True):
            extra = {"z": wide} if spill else {}
            path = _apple_path(size)
            body = {
                "routes": [path],
                "distance": 1,
                "unrelated": unrelated,
                "mention": f"see {_basename(path)}",
            } | extra
            permitted = {"distance": 1, "unrelated": unrelated} | extra
            cases.append((f"route-{size}-{spill}", "workout", "export", body, permitted))
            nested = {"children": [_deep_reference(_ref(path))], "distance": 1} | extra
            permitted = {"children": [_deep_reference(tag)], "distance": 1} | extra
            cases.append((f"nested-{size}-{spill}", "record", "export", nested, permitted))
        # One distinct name (no directory) and a large dictionary (byte trie on PostgreSQL).
        single = "r" * (size - 4) + ".gpx"
        cases.append(
            (f"single-{size}", "workout", "export", {"routes": [single], "v": 1}, {"v": 1})
        )
        many = [_apple_path(APPLE_REFERENCE_BYTES, f"-{i:02d}") for i in range(13)]
        many.append(_apple_path(size, "-zz"))
        trie = {"routes": many, "v": 1, "mention": f"x{many[3]}y", "keep": "kept"}
        cases.append((f"trie-{size}", "workout", "export", trie, {"v": 1, "keep": "kept"}))
        if not accepted:
            cases[start:] = [(*case[:4], None) for case in cases[start:]]
    for size, tail in ((640, "é"), (641, "é"), (640, "€"), (641, "€")):
        # 641 bytes with "é" is exactly 640 characters: only the byte count refuses it.
        path = _apple_path(size, tail)
        body = {"routes": [path], "distance": 1, "mention": _basename(path)}
        expected = {"distance": 1} if size <= APPLE_REFERENCE_BYTES else None
        cases.append((f"multibyte-{size}-{tail}", "workout", "export", body, expected))
    long_directory = _apple_path(700, directory="workout-routes/" + "d" * 600 + "/")
    assert len(_basename(long_directory).encode()) < 100
    cases.append(
        ("long-directory", "workout", "export", {"routes": [long_directory], "v": 1}, None)
    )
    overlong = _apple_path(APPLE_REFERENCE_BYTES + 1)
    cases.append(("repeated", "workout", "export", {"routes": [overlong, overlong]}, None))
    edge = _apple_path(APPLE_REFERENCE_BYTES)
    empty = {"routes": ["", edge], "children": [_ref("")], "v": ""}
    cases.append(("empty", "workout", "export", empty, {"children": [tag], "v": ""}))
    hae = {"workout": {"children": [_ref(_apple_path(2_000))]}, "v": 1}
    cases.append(("hae", "hae_workout", "hae", hae, hae))
    return cases


async def test_archive_apple_reference_utf8_limit(sessions):
    """Every original reference occurrence is at most 640 UTF-8 bytes, or the record is unsafe."""
    rows = {}
    for number, (name, kind, channel, body, expected) in enumerate(_apple_limit_cases(), 1):
        row = direct_apple(3_000 + number, body, type=f"limit-{name}", kind=kind, channel=channel)
        rows[name] = (row, expected)
        await add_rows(sessions, row)
    for name, (row, expected) in rows.items():
        request = dated(provider="apple", data_type=row.type, type_match="native")
        inventory = dict(INVENTORY, provider="apple", data_type=row.type, type_match="native")
        if expected is None:
            await assert_refusal(sessions, request, "archive_record_unavailable")
            await assert_refusal(sessions, inventory, "archive_record_unavailable")
            continue
        (group,) = (await read(sessions, inventory))["streams"]
        assert group["count"] == 1, name
        (entry,) = (await read(sessions, request))["records"]
        if row.channel == "hae":
            assert entry["representation"] == "raw" and entry["payload"] == row.body
            assert entry["evidence_id"] == direct_witness("apple", row)
            continue
        assert entry["evidence_id"] == protected_direct("apple", row), name
        assert entry["payload_policy"] == "apple_file_references_omitted", name
        if entry["representation"] == "filtered_json":
            assert "z" not in expected, name
            assert canonical(entry["payload"]) == canonical(expected), name
        else:
            assert entry["representation"] == "json_descriptor" and "z" in expected, name
            data = await read_chunks(
                sessions, request, entry, policy="apple_file_references_omitted"
            )
            assert data == canonical(expected), name
    # An unsafe record refuses its whole page and every inventory that contains it.
    await assert_refusal(sessions, dated(provider="apple"), "archive_record_unavailable")
    await assert_refusal(sessions, dict(INVENTORY, provider="apple"), "archive_record_unavailable")


def _receipt_origin_rows():
    owner = [
        archive_row(601, {"value": 1}, source_timezone="Europe/Paris"),
        archive_row(602, {"value": 2}, source_timezone="America/Chicago"),
    ]
    sample = [sample_weight(611, "demo:zone-shared"), sample_weight(612, "demo:zone-own")]
    sample[1].source_timezone = "Asia/Tokyo"
    return owner, sample


async def test_archive_receipt_attributes_sample_zones_and_metadata(sessions, caplog):
    """Sample zones and metadata are attributed to the invented person, never to the owner."""
    from app.services.umay.health_transfer import describe_result

    owner, sample = _receipt_origin_rows()
    await add_rows(sessions, *owner, *sample)
    caplog.set_level(logging.INFO, logger="app.services.umay.health_transfer")
    chat, browser, bridge = await started(sessions)
    both = ["America/Chicago", "Europe/Paris"]
    invented = ["Asia/Tokyo", "Europe/Paris"]

    # Sample-only records: no owner zone, no owner dates, no metadata of either origin.
    _, ok = await tool(chat, bridge, dated(provider="demo"))
    assert ok
    call = receipts(browser)[-1]["calls"][-1]
    assert call["by_provider"] == {"demo": 2}
    assert call["source_timezones"] == [] and call["sample_source_timezones"] == invented
    assert call["counts"]["metadata_items"] == call["sample_metadata_items"] == 0
    assert call["data_dates"] is None
    assert call["sample_data_dates"] == {"first": str(DAY), "last": str(DAY)}

    # Owner-only records keep the ordinary non-demo receipt shape.
    _, ok = await tool(chat, bridge, dated(provider="google", data_type=EXTRA))
    assert ok
    call = receipts(browser)[-1]["calls"][-1]
    assert call["by_provider"] == {"google": 2} and call["source_timezones"] == both
    assert not [key for key in call if key.startswith("sample_")]

    # Mixed records: a coincident zone appears in both lists, a distinct one only in its own.
    mixed, ok = await tool(chat, bridge, dated())
    assert ok
    call = receipts(browser)[-1]["calls"][-1]
    assert call["by_provider"] == {"demo": 2, "google": 2}
    assert call["source_timezones"] == both and call["sample_source_timezones"] == invented
    assert call["data_dates"] == call["sample_data_dates"]

    # Inventory: one metadata item per emitted group, attributed by the group's provider.
    _, ok = await tool(chat, bridge, dict(INVENTORY, provider="demo"))
    assert ok
    call = receipts(browser)[-1]["calls"][-1]
    assert call["counts"]["metadata_items"] == call["sample_metadata_items"] == 1
    assert call["source_timezones"] == call["sample_source_timezones"] == []
    inventory, ok = await tool(chat, bridge, INVENTORY)
    assert ok
    call = receipts(browser)[-1]["calls"][-1]
    groups = Counter(group["provider"] for group in inventory["streams"])
    assert groups == {"google": 1, "demo": 1}
    assert call["counts"]["metadata_items"] == sum(groups.values()) == 2
    assert call["sample_metadata_items"] == groups["demo"] == 1
    assert call["by_provider"] == dict(groups)
    assert sum(call["by_representation"].values()) == sum(call["by_provider"].values())

    # A failed handoff adds nothing to either origin.
    before = receipts(browser)[-1]
    bridge.fail = RuntimeError("synthetic sample delivery failure")
    with pytest.raises(RuntimeError, match="synthetic sample delivery failure"):
        await tool(chat, bridge, dict(INVENTORY, provider="demo"))
    after = receipts(browser)[-1]
    assert after["calls"] == before["calls"] and after["counts"] == before["counts"]
    assert after["failed_sends"] == 1

    # Turn totals: the generic total stays across origins; owner = total - sample share.
    calls = after["calls"]
    total = after["counts"]["metadata_items"]
    sample_share = sum(call.get("sample_metadata_items", 0) for call in calls)
    assert total == sum(call["counts"]["metadata_items"] for call in calls) == 3
    assert (sample_share, total - sample_share) == (2, 1)

    # A new turn starts its own totals.
    chat, browser, bridge = await started(sessions)
    _, ok = await tool(chat, bridge, dict(INVENTORY, provider="demo"))
    assert ok
    turn = receipts(browser)[-1]
    assert turn["counts"]["metadata_items"] == 1 and len(turn["calls"]) == 1
    assert turn["calls"][0]["sample_metadata_items"] == 1

    # Unvalidated zones are dropped from both origins.
    altered = json.loads(json.dumps(mixed))
    for entry in altered["records"]:
        entry["source_timezone"] = "Mars/Olympus" if entry["provider"] == "demo" else "Not a zone"
    call = describe_result(dated(), altered, True)
    assert call["source_timezones"] == call["sample_source_timezones"] == []
    for zone in ("Asia/Tokyo", "America/Chicago"):
        assert zone not in caplog.text
    assert str(DAY) not in caplog.text


OWNERSHIP_EN = (
    "When many quarantined cells match a request, HealthOS checks ownership inside the database "
    "query. The read can take longer. The same records remain eligible. A uniquely attributable "
    "direct record may carry a quarantined-projection flag. Ambiguous owners are withheld. The "
    "number of quarantined cells alone never refuses a read."
)
OWNERSHIP_TR = (
    "İstekle eşleşen karantina hücresi çoksa HealthOS sahipliği veritabanı sorgusunda denetler. "
    "Okuma daha uzun sürebilir. Okunabilecek kayıtlar aynı kalır. Tek bir doğrudan kayda "
    "bağlanabilen izdüşümün karantina işareti gösterilebilir. Sahiplik belirsizse olası "
    "sahiplerin kayıtları verilmez. Yalnızca karantinadaki hücre sayısı yüzünden okuma "
    "reddedilmez."
)


def _disclosure_sources():
    from pathlib import Path

    from app.services.umay.codex_chat_thread import HEALTH_TOOL, chat_thread_params
    from app.services.umay.plugin_capabilities import EMPTY

    root = Path(__file__).resolve().parents[1]

    def flat(text):
        return " ".join(text.split())

    guide = (root / "docs/UMAY_TRANSFER.md").read_text()
    english, turkish = guide.split("#### Aktarım alanları (Türkçe)")
    turkish = turkish.split("\n#### ")[0]
    (assembled,) = chat_thread_params(EMPTY)["dynamicTools"]
    assert assembled == HEALTH_TOOL
    return {
        "guide": flat(english),
        "guide_tr": flat(turkish),
        "privacy": flat((root / "docs/PRIVACY.md").read_text()),
        "privacy_tr": flat((root / "docs/PRIVACY.tr.md").read_text()),
        "tool": flat(assembled["description"]),
        "labels": flat((root / "frontend/src/i18n/umay-archive.js").read_text()),
    }


def test_refusal_categories_in_the_guide_are_the_ones_the_code_sends():
    import re

    from app.services.umay.selection_witness import FORM_CATEGORIES

    guide = _disclosure_sources()["guide"]
    listed = re.search(r"fixed `form_category` \(one of ([^)]*)\)", guide)
    assert listed is not None
    assert tuple(re.findall(r"`([a-z_]+)`", listed.group(1))) == FORM_CATEGORIES


def test_daily_size_and_sleep_choice_disclosures_agree():
    sources = _disclosure_sources()
    for name in ("guide", "privacy"):
        assert (
            "`derived.days[].result.input_bytes` rounded up to a multiple of 65,536 bytes"
            in sources[name]
        )
        assert "when they cross a bucket boundary" in sources[name]
        assert "characters from an installation-keyed HMAC" in sources[name]
        assert "Without key material the read is refused." in sources[name]
    for name in ("guide_tr", "privacy_tr"):
        assert (
            "`derived.days[].result.input_bytes` değeri 65.536 baytın katına yukarı yuvarlanır."
            in sources[name]
        )
        assert (
            "kuruluma özgü anahtarla hesaplanan HMAC’in ilk 32 onaltılık basamağını"
            in sources[name]
        )
        assert "Anahtar yoksa okuma reddedilir." in sources[name]
    assert "This tool cannot change the main sleep." in sources["tool"]
    assert "Bu araç ana uykuyu değiştiremez." in sources["tool"]


def test_fit_identity_and_route_disclosures_agree():
    """P12a: the texts that described the plain FIT digest and local tracks say what is sent."""
    sources = _disclosure_sources()
    # P12a (D2, D3 and the 19:50 decision): every Umay action keys the FIT file and the device
    # name; without key material unmarked records withhold the name and devices refuses (round
    # 12b), and every text says so.
    for name, terms in {
        "privacy": (
            "send an imported FIT file only under a keyed `file_id`",
            "the unmarked `records` action and `devices` send it only as the keyed `device-` label",
            "without key material `records` leaves it out (`records` omits `packageName`) and "
            "`devices` refuses with `archive_record_unavailable`",
            "Without the installation's evidence key (in production: no UI token, or the key "
            "cannot be derived) Umay gets no device list",
            "so Umay receives them keyed too, from the keyed label of `fingerprint:` and the full "
            "source fingerprint (not of the name)",
            "longer where two devices' first 12 agree",
            "Keying hides a Google or Health Connect source fingerprint only within `devices` and "
            "`coverage`",
            "a full `daily` reply names the plain source digest (`kaynak-` and the whole "
            "fingerprint) in `streams[].source`",
        ),
        "privacy_tr": (
            "yalnız anahtarlı `file_id` ile gönderir",
            "işaretsiz `records` ve `devices` onu yalnız anahtarlı `device-` koduyla gönderir",
            "anahtar malzemesi yoksa `records` adı bırakır (`records` `packageName` üyesini "
            "göndermez), `devices` ise `archive_record_unavailable` ile reddedilir",
            "Kurulumun dayanak anahtarı yoksa (üretimde arayüz erişim anahtarı yoksa ya da anahtar "
            "türetilemezse) Umay cihaz listesi almaz",
            # Round 11 (review N1): keyed from the fingerprint, longer ids on a prefix collision.
            "Umay'a onlar da anahtarlı gider: adın değil, `fingerprint:` ile kaynak parmak izinin "
            "tamamının anahtarlı kodundan",
            "iki cihazın ilk 12 karakteri aynıysa daha uzun",
            "Anahtarlama bir Google ya da Health Connect kaynak parmak izini yalnız `devices` ve "
            "`coverage` okumalarında gizler",
        ),
        "guide": (
            "`fit.<raw uuid>.<tag>`",
            "the unmarked `records` action and `devices` send it only as the keyed "
            "`device-<tag>` label",
            "Without key material `records` withholds it instead of failing (`records` omits the "
            "`packageName` member) and `devices` refuses with `archive_record_unavailable`",
            "Without the installation's evidence key (in production: no UI token, or the key "
            "cannot be derived) Umay gets no device list",
            "so they are sent keyed, from the keyed label of `fingerprint:` and the full source "
            "fingerprint (not of the name)",
            "longer where two devices' first 12 agree",
            "Keying hides a Google or Health Connect source fingerprint only within `devices` and "
            "`coverage`",
            "A bounded Google page needs it too, although it carries no tag",
            "stable within one key epoch (a UI token change starts a new epoch and changes every "
            "label); an `id` is the device's smallest keyed fingerprint",
            "`devices` refuses with the fixed code `device_chains_inconsistent`",
        ),
        "guide_tr": (
            'payload_policy="fit_device_names_keyed"',
            "İşaretsiz `records` ve `devices` de FIT cihazından türetilen kaynak paket adını "
            "yalnız bu kodla",
            "anahtarlı gider: adın değil, `fingerprint:` ile kaynak parmak izinin tamamının "
            "anahtarlı kodundan",
            "iki cihazın ilk 12 karakteri aynıysa daha uzun",
            "`devices` ise `archive_record_unavailable` ile reddedilir ve hiçbir cihaz bilgisi "
            "göndermez",
            "Anahtarlama bir Google ya da Health Connect kaynak parmak izini yalnız `devices` ve "
            "`coverage` okumalarında gizler",
            "tam `daily` yanıtı da düz kaynak özetini (`kaynak-` ve parmak izinin tamamı)",
        ),
        "tool": (
            "keyed file_id",
            "payload_policy=fit_device_names_keyed",
            "Unmarked records and devices send a FIT device name only as that label",
            "the id and fingerprints of a FIT, Google or Health Connect device as keyed codes",
            "Without key material unmarked FIT records omit packageName, and devices and coverage "
            "refuse with archive_record_unavailable",
            # Round 14 (P12A11): ids by key epoch and membership; cycles; cursor resumption.
            "stable within one key epoch; an id is the smallest keyed fingerprint of the device's "
            "forms, so it can change when a form joins or leaves the device, and it is longer "
            "than 12 characters where two devices' first 12 agree",
            "or that a cycle of live links across data types renames",
            "resuming a cursor without it gives invalid_cursor",
            # Round 13 (B3): the fingerprint is hidden in devices and coverage only.
            "coverage names a Google source by kaynak- and 8 characters of that keyed code",
            "devices also refuses with device_chains_inconsistent",
            "A whole unmarked Google or Health Connect record and a full daily reply still carry "
            "the plain source, so its fingerprint can be read or computed there.",
        ),
    }.items():
        for term in terms:
            assert term in sources[name], (name, term)
    for name in ("privacy", "privacy_tr", "guide", "guide_tr", "tool"):
        for stale in (
            "FIT file bodies and tracks stay local",
            "dosyanın SHA-256 özetini gönderir",
            "still sends that record whole",
            "bu kaydı olduğu gibi gönderir",
            "or the FIT package hash",
            "description, which for a FIT device includes that name",
            "which for a FIT device includes the stored name",
            "hâlâ kaynak tanımının",
            "against a `devices` fingerprint",
            "tahmin edilen bir cihaz onlarla sınanabilir",
            # Round 11 (review N1): an id is not always 12 characters, nor the name's label.
            "12 hex characters of the same keyed label",
            "aynı anahtarlı kodun 12 onaltılık karakteri",
            # Round 12b: no keyless device list, so none of its descriptions may remain.
            "application: null",
            "application=null",
            "id=null and no fingerprints",
            "null and an empty list without key material",
            "anahtar malzemesi yoksa `null` ve boş liste",
            "without key material `id` is null",
            "rendered fields are equal count as one device",
            "gösterilen alanları aynı olan yerel kaynaklar tek cihaz sayılır",
            "the latest decision on that pair holds",
            "o çiftteki en son karar geçerlidir",
            # Round 13: Google pages need the key; the FIT-only packageName claim is qualified.
            "A Google read does not need it.",
            "without key material records omit packageName",
            "without key material unmarked FIT records omit packageName and devices refuses",
            "stable within one installation",
            "bir kurulumda hep aynı",
            "Missing key material refuses with archive_record_unavailable.",
            # Round 15 (P12A12): an id can stay the same when a larger member joins and leaves.
            "so it changes when a form joins or leaves the device",
        ):
            assert stale not in sources[name], (name, stale)
    # Finding 7 (owner default): source-chain device ids are keyed; the texts say so.
    for name, term in {
        "privacy": "so Umay receives them keyed the same way",
        "privacy_tr": "bu yüzden Umay'a onlar da aynı biçimde anahtarlı gider",
        "guide": "so Umay receives them keyed the same way",
        "guide_tr": "bu yüzden Umay'a onlar da aynı biçimde gider",
    }.items():
        assert term in sources[name], (name, term)
    for name in ("privacy", "privacy_tr", "guide", "guide_tr"):
        for stale in (
            "are still the first 12 hex characters of an unkeyed SHA-256 over its whole stored",
            "are the first 12 hex characters of an unkeyed SHA-256 over its stored",
            "anahtarsız SHA-256 özetinin ilk 12 onaltılık karakteridir; bilinen",
            "saklı kaynağın tamamını bilen ya da tahmin edebilen onu sınayabilir",
        ):
            assert stale not in sources[name], (name, stale)
    # D1: every text says plainly that a read track sends the route.
    for name, term in {
        "privacy": "Workout routes can reach OpenAI.",
        "privacy_tr": "Antrenman rotaların OpenAI'ye gidebilir.",
        "guide": "**latitude and longitude** (degrees, the workout route)",
        "guide_tr": "antrenman rotan bu okumalarla OpenAI'ye gidebilir",
        "tool": "Reading a track sends the workout route to OpenAI.",
    }.items():
        assert term in sources[name], (name, term)


def test_archive_ownership_and_evidence_disclosures_agree():
    """Guide, privacy notes, tool text and receipt labels state the same read in TR and EN."""
    sources = _disclosure_sources()
    english = ("guide", "privacy", "tool")
    turkish = ("guide_tr", "privacy_tr", "tool")
    for name in english:
        assert OWNERSHIP_EN in sources[name], name
    for name in turkish:
        assert OWNERSHIP_TR in sources[name], name
    # Keyed witness and opaque codes, with the delivered-content digest kept apart.
    for name, terms in {
        "guide": ("HMAC-SHA-256", "`kind-<tag>`", "key epoch", "`content_sha256` and"),
        "guide_tr": ("HMAC-SHA-256", "`kind-<etiket>`", "`invalid_cursor`"),
        "privacy": ("keyed tag (HMAC-SHA-256)", "keyed codes", "new key epoch"),
        "privacy_tr": ("anahtarlı bir etikettir (HMAC-SHA-256)", "anahtarlı kodlarla"),
        "tool": ("installation-keyed HMAC-SHA-256 tag", "keyed kind- and channel- codes"),
    }.items():
        for term in terms:
            assert term in sources[name], (name, term)
    # The P07-P09 surfaces stay qualified: a digest sent elsewhere is not protected.
    assert "cannot revoke a digest already sent elsewhere" in sources["guide"]
    assert "test that guess against the digest" not in sources["guide"]
    # Residual unkeyed preimages and the database trust boundary (P11D non-blocking 4).
    boundary_en = ("trust boundary", "not sent to the database")
    boundary_tr = ("güven sınırı içindedir", "veritabanına gönderilmez")
    # The exact preimages: domain, version and name; a serial-less device's creation or file.
    preimage_en = ('`["source",1,"<name>"]`', "also holds the file's FIT creation time")
    preimage_tr = ('`["source",1,"<ad>"]`', "FIT oluşturma zamanını, o da yoksa FIT dosyasının")
    for name, terms in {
        "guide": (
            "`OTHER.` followed by the first 16 hex",
            "unkeyed hash of the device's",
            *preimage_en,
            *boundary_en,
        ),
        "guide_tr": (
            "`OTHER.` kodu",
            "FIT cihazından türetilen kaynak paket adı",
            *preimage_tr,
            *boundary_tr,
        ),
        "privacy": (
            "`OTHER.` followed by the first 16 hex",
            "unkeyed hash of the device's",
            *preimage_en,
            *boundary_en,
        ),
        "privacy_tr": (
            "`OTHER.` ve adın anahtarsız",
            "seri numarasının",
            *preimage_tr,
            *boundary_tr,
        ),
    }.items():
        for term in terms:
            assert term in sources[name], (name, term)
    # Local verification: the read and the verifier judge a retained body differently.
    limits_en = (
        "reports a body mismatch in the verifier when its stored spelling is not the writer's: a "
        "different decimal value that rounds to the same double, or a repeated member.",
        "an integer token is compared exactly",
        "cannot read at all (nesting too deep, an integer longer than 4,300 digits) reports an "
        "authentic tag with a body mismatch",
        "grows with the superseded versions of a record you receive. The same holds for the "
        "first record a page attempts but does not return because its budget ran out, and for "
        "every chunk read, which ranks its record again. That ranking work does not depend on a "
        "requested kind or on versions of records the read neither returns nor attempts. "
        "Proving retained bodies is shared work outside that bound: every such statement also "
        "digests every retained record, not only that record's versions, so it grows with the "
        "retained archive.",
        "(a number with a fraction or exponent through double precision, an integer token "
        "exactly, the last of a repeated member)",
    )
    limits_tr = (
        "(aynı çift duyarlıklı değere yuvarlanan farklı bir ondalık değer ya da tekrarlanan bir "
        "üye) doğrulamada gövde uyuşmazlığı bildirir",
        "tamsayılar tam olarak karşılaştırılır",
        "basamaktan uzun bir tamsayı) doğru etiketle birlikte gövde uyuşmazlığı bildirir",
        "sana gelen bir kaydın eski sürümleriyle büyür. Aynısı, bütçesi dolduğu için bir sayfanın "
        "deneyip döndürmediği ilk kayıt ve kaydını yeniden sıralayan her parça okuması için de "
        "geçerlidir. Bu sıralama işi istenen türe ya da okumanın ne döndürdüğü ne de denediği "
        "kayıtların sürümlerine bağlı değildir. Devralınan gövdeleri kanıtlamak ise bu sınırın "
        "dışında kalan ortak bir iştir: her böyle sorgu yalnız o kaydın sürümlerini değil, "
        "devralınan bütün kayıtları da özetler; bu iş devralınan arşivle büyür.",
        "eski eklenti tablolarından devralınan (retained) bir gövdeyi",
        "(kesirli ya da üslü sayılar çift duyarlıklı değere çevrilir, tamsayılar tam olarak "
        "kalır, tekrarlanan üyenin sonuncusu geçerlidir)",
    )
    for name, terms in {
        "guide": limits_en,
        "guide_tr": limits_tr,
        "privacy": limits_en,
        "privacy_tr": limits_tr,
    }.items():
        for term in terms:
            assert term in sources[name], (name, term)
    # Apple limits, units and the exact refusal code.
    for name, terms in {
        "guide": ("more than 512 original reference", "longer than 640 UTF-8 bytes"),
        "guide_tr": ("512'den fazla", "640 UTF-8 baytından uzunsa"),
        "privacy": ("more than 512 reference occurrences", "longer than 640 UTF-8 bytes"),
        "privacy_tr": ("512'den fazla", "640 UTF-8 baytından uzunsa"),
        "tool": ("more than 512 reference occurrences", "longer than 640 UTF-8 bytes"),
    }.items():
        for term in (*terms, "`archive_record_unavailable`" if name != "tool" else "refuses"):
            assert term in sources[name], (name, term)
    assert "inventory containing it with archive_record_unavailable" in sources["tool"]
    # Sample attribution in the guide, both privacy notes, the tool and the receipt labels.
    for name, terms in {
        "guide": ("`sample_source_timezones`", "`sample_metadata_items`", "minus that share"),
        "guide_tr": ("`sample_source_timezones`", "`sample_metadata_items`"),
        "privacy": ("your share is that total minus the sample share",),
        "privacy_tr": ("örnek payının çıkarılmasıyla",),
        "tool": ("Sample time zones and metadata are counted apart",),
        "labels": (
            "Kurgusal kişinin kaynak saat dilimleri",
            "Invented person’s source time zones",
            "(aktarım toplamı)",
            "(handoff total)",
            "Sizin verinizden açıklayıcı bilgi satırı",
            "Descriptive rows about your data",
        ),
    }.items():
        for term in terms:
            assert term in sources[name], (name, term)


async def test_archive_apple_reference_bytes_refuse_later_inventory_group(sessions):
    safe = direct_apple(1, {"value": 7}, type="aaa-first-safe-type")
    overlong = _apple_path(APPLE_REFERENCE_BYTES + 1)
    unsafe = direct_apple(
        2, {"routes": [overlong], "v": 1}, type="zzz-later-overlong", kind="workout"
    )
    undated = direct_apple(
        3,
        {"routes": [overlong]},
        type="zzz-later-undated",
        kind="workout",
        start_time=None,
        end_time=None,
    )
    await add_rows(sessions, safe, unsafe, undated)
    for offset in (0, 1, 2):
        await assert_refusal(
            sessions,
            dict(INVENTORY, provider="apple", limit=1, offset=offset),
            "archive_record_unavailable",
        )
    await assert_refusal(
        sessions,
        dict(INVENTORY, provider="apple", data_type=undated.type),
        "archive_record_unavailable",
    )
    (group,) = (await read(sessions, dict(INVENTORY, provider="apple", data_type=safe.type)))[
        "streams"
    ]
    assert group["data_type"] == safe.type and group["count"] == 1
    # The first visible group is safe: nothing of it leaks before the later group refuses.
    chat, browser, bridge = await started(sessions)
    reply, ok = await tool(chat, bridge, dict(INVENTORY, provider="apple", limit=1))
    assert not ok and reply["code"] == "archive_record_unavailable"
    assert safe.type not in repr(bridge.sent) and safe.type not in repr(receipts(browser))


async def test_archive_apple_filter_work_is_bounded(sessions):
    for size in (100, 200, 1_000, 3_000):
        stem = "shared" * 7
        references = [f"private/{stem}-{i}.gpx" for i in range(size)]
        siblings = [f"public/{stem}-{i}.data" for i in range(size)]
        permitted = {"samples": siblings, "z": "€" * 24_000}
        body = permitted | {
            "routes": references,
            "children": [_ref(value) for value in references],
        }
        row = direct_apple(size, body, type=f"workout-{size}", channel="export", kind="workout")
        await add_rows(sessions, row)
        request = dated(provider="apple", data_type=row.type, type_match="native")
        if size > 200:
            await assert_refusal(sessions, request, "archive_record_unavailable")
            continue
        (entry,) = (await read(sessions, request))["records"]
        assert entry["representation"] == "json_descriptor"
        assert entry["payload_policy"] == "apple_file_references_omitted"
        expected = permitted | {"children": [{"tag": "FileReference"}] * size}
        assert await read_chunks(
            sessions, request, entry, policy="apple_file_references_omitted"
        ) == canonical(expected)


class _CacheProbe:
    """Records SQLAlchemy's compiled-cache outcome for executions carrying a binary bind.

    Test-only: the listener is removed on exit, including on failure, and it records the
    cache outcome and whether the binary values are present, never the values themselves.
    """

    def __init__(self, engine):
        self.engine = engine
        self.calls = []

    def _observe(self, _conn, _cursor, _sql, parameters, context, _many):
        values = parameters.values() if isinstance(parameters, dict) else parameters
        binary = tuple(bytes(v) for v in values if isinstance(v, bytes | bytearray | memoryview))
        if binary:
            self.calls.append((context.cache_hit, binary))

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._observe)
        return self

    def __exit__(self, *_):
        event.remove(self.engine, "before_cursor_execute", self._observe)


async def test_archive_plugin_admissions_reuse_compiled_statements(sessions, monkeypatch):
    """Twelve inline plugin admissions compile once and then hit the engine's cache."""
    from sqlalchemy.engine.interfaces import CacheStats
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records

    owner = "example.cached"
    monkeypatch.setattr(
        umay_plugin_records,
        "HOST_BINDINGS",
        umay_plugin_records.ArchiveBindings(
            quantities=frozenset({(owner, "delivery", "quantity")})
        ),
    )
    await add_rows(sessions, InstalledPlugin(id=owner, registry_identity="test"))
    await add_rows(
        sessions,
        *(plugin_record(80 + i, owner, {"value": i}, source_key=f"k{i}") for i in range(12)),
    )
    shared = {}  # a clean engine-wide cache for this test
    engine = sessions.kw["bind"]
    cached = async_sessionmaker(
        engine.execution_options(compiled_cache=shared), expire_on_commit=False
    )
    outcomes = []

    def observe(_conn, _cursor, sql, _parameters, context, _many):
        if "p11_admitted_plugin" in sql:
            outcomes.append(context.cache_hit)

    event.listen(engine.sync_engine, "before_cursor_execute", observe)
    try:
        first = await read(cached, dated(provider="plugin", limit=12))
        later = len(outcomes)
        second = await read(cached, dated(provider="plugin", limit=12))
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe)
    assert wire(first) == wire(second) and len(first["records"]) == 12
    assert later == 12 and len(outcomes) == 24
    assert outcomes[:later].count(CacheStats.CACHE_MISS) == 1, outcomes
    assert set(outcomes[1:]) == {CacheStats.CACHE_HIT}, outcomes


async def test_archive_fact_parameter_values_are_per_statement(sessions):
    """The carrier bind is cached by statement shape, never by its first value."""
    from sqlalchemy import Integer, String
    from sqlalchemy.engine.interfaces import CacheStats

    from app.db.dialect import database

    payloads = (
        b'[{"a":"one","b":1}]',
        b'[{"a":"two","b":2},{"a":"three","b":3}]',
        b"[]",
        b'[{"a":"one","b":1}]',
    )
    replies = []
    compiled = {}  # a clean, test-local compiled cache shared by the four executions
    engine = sessions.kw["bind"].sync_engine
    with _CacheProbe(engine) as probe:
        for payload in payloads:
            async with sessions() as session:
                facts = (
                    database(session)
                    .archive_fact_relation(payload, (("name", String), ("n", Integer)))
                    .cte("facts")
                )
                statement = select(facts.c.name, facts.c.n).select_from(facts)
                result = await session.execute(
                    statement, execution_options={"compiled_cache": compiled}
                )
                replies.append(sorted(result.all()))
    assert replies == [[("one", 1)], [("three", 3), ("two", 2)], [], [("one", 1)]]
    # One compiled form: the first execution misses, every later one (each with its own
    # value) hits and still sends exactly its own bytes.
    assert len(compiled) == 1
    assert [hit for hit, _ in probe.calls] == [
        CacheStats.CACHE_MISS,
        CacheStats.CACHE_HIT,
        CacheStats.CACHE_HIT,
        CacheStats.CACHE_HIT,
    ], [str(hit) for hit, _ in probe.calls]
    assert [values for _, values in probe.calls] == [(payload,) for payload in payloads]
    await _check_marked_reads_follow_the_flag(sessions)


async def _check_marked_reads_follow_the_flag(sessions):
    """Real reads move one quarantine flag A -> B -> A on cached ownership statements."""
    from sqlalchemy.engine.interfaces import CacheStats
    from sqlalchemy.ext.asyncio import async_sessionmaker

    first = DAY - timedelta(days=1)
    for i in (0, 1):
        day = {"calendarDate": str(first + timedelta(days=i)), "averageSpO2": 95 + i}
        await store_page(sessions, "spo2", [day], T0)
    async with sessions.begin() as writer:
        await normalize_window(writer, first, DAY)
        cells = (
            await writer.scalars(select(OxygenSaturation).order_by(OxygenSaturation.timestamp))
        ).all()
    assert [c.source_record_id for c in cells] == [f"spo2:{first}", f"spo2:{DAY}"]
    request = dated(first, end_date=str(DAY), provider="garmin", data_type="spo2")
    plain = await read(sessions, request)
    assert [r["projection_quarantined"] for r in plain["records"]] == [False, False]
    days = [r["source_day"] for r in plain["records"]]
    assert days == [str(first), str(DAY)]
    compiled = {}  # clean test-local cache on the same pool and database
    engine = sessions.kw["bind"]
    cached = async_sessionmaker(
        engine.execution_options(compiled_cache=compiled), expire_on_commit=False
    )
    carriers = []
    # Two reads warm the clean cache: one discovery statement's cache key settles only
    # after its first compilation, so the second identical read still misses there once.
    for flagged in (0, 0, 0, 1, 0):
        for index, cell in enumerate(cells):
            await set_projection_quarantine(sessions, cell, index == flagged)
        with _CacheProbe(engine.sync_engine) as probe:
            reply = await read(cached, request)
        assert [r["source_day"] for r in reply["records"]] == days
        assert [r["projection_quarantined"] for r in reply["records"]] == [
            index == flagged for index in range(2)
        ]
        # Apart from the flag the records are the unmarked ones.
        for marked, clean in zip(reply["records"], plain["records"], strict=True):
            assert {**marked, "projection_quarantined": False} == clean
        assert probe.calls, "no ownership carrier was bound"
        carriers.append(probe)
    *warm, first_read, moved, back = carriers
    assert CacheStats.CACHE_MISS in {hit for hit, _ in warm[0].calls}
    assert all([v for _, v in w.calls] == [v for _, v in first_read.calls] for w in warm)
    # The ownership values follow the flag: B differs from A, the return to A repeats A.
    assert [v for _, v in moved.calls] != [v for _, v in first_read.calls]
    assert [v for _, v in back.calls] == [v for _, v in first_read.calls]
    # Same shapes, fresh values: once warm every carrier statement is a hit.
    later = first_read.calls + moved.calls + back.calls
    assert {hit for hit, _ in later} == {CacheStats.CACHE_HIT}, [str(hit) for hit, _ in later]
    for cell in cells:
        await set_projection_quarantine(sessions, cell, False)
    assert wire(await read(sessions, request)) == wire(plain)


def _plan_nodes(node, inside=False):
    inside = inside or node.get("Subplan Name") == "CTE walk"
    yield node, inside
    for child in node.get("Plans", ()):
        yield from _plan_nodes(child, inside)


class _CountedText(str):
    """A candidate text that charges the matcher for what it actually reads (SQLite).

    Iteration charges each character and its UTF-8 width when consumed; a containment test,
    an encoding or an indexing copy charges the whole value each time it happens.
    """

    def __new__(cls, value, counts):
        text = super().__new__(cls, value)
        text.counts = counts
        return text

    def __iter__(self):
        for character in str.__iter__(self):
            self.counts["characters"] += 1
            self.counts["utf8_bytes"] += len(character.encode())
            yield character

    def _whole(self):
        self.counts["whole_passes"] += 1
        self.counts["whole_bytes"] += len(str.encode(self))

    def __contains__(self, other):
        self._whole()
        return str.__contains__(self, other)

    def encode(self, *arguments, **options):
        self._whole()
        return str.encode(self, *arguments, **options)

    def __getitem__(self, index):
        self._whole()
        return str.__getitem__(self, index)


async def _sqlite_apple_filter_work(sessions, request, long_value):
    from support import sqlite_database

    counts = Counter()
    original_next = sqlite_database._ReferenceMatcher._next
    original_matches = sqlite_database._ReferenceMatcher.matches

    def counted_next(self, state, character):
        counts["transitions"] += 1
        return original_next(self, state, character)

    def counted_matches(self, value):
        counts["passes"] += 1
        if value != long_value:
            return original_matches(self, _CountedText(value, counts))
        long = Counter()
        result = original_matches(self, _CountedText(value, long))
        counts["long_passes"] += 1
        counts.update(long)
        counts.update({f"long_{key}": number for key, number in long.items()})
        return result

    with (
        patch.object(sqlite_database._ReferenceMatcher, "_next", counted_next),
        patch.object(sqlite_database._ReferenceMatcher, "matches", counted_matches),
    ):
        reply = await read(sessions, request)
    return counts["transitions"], [], counts, reply


# Every primitive that extracts, converts or reads stored text in the candidate and walk
# CTEs is replaced by a counting wrapper of the same type and volatility class; a
# conversion moved into the walk under another of these spellings is still charged its
# whole input. The counters live in this transaction's settings (no table, no write).
_PG_APPLE_PROBES = (
    """
CREATE FUNCTION pg_temp.p11_add(counter text, amount bigint) RETURNS void
LANGUAGE plpgsql VOLATILE AS $$
BEGIN
    PERFORM set_config('p11.' || counter, (coalesce(nullif(
        current_setting('p11.' || counter, true), ''), '0')::bigint + amount)::text, false);
END $$""",
    """
CREATE FUNCTION pg_temp.p11_get_byte(value bytea, place int) RETURNS int
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN PERFORM pg_temp.p11_add('byte_reads', 1); RETURN get_byte(value, place); END $$""",
    """
CREATE FUNCTION pg_temp.p11_convert_to(value text, encoding name) RETURNS bytea
LANGUAGE plpgsql STABLE AS $$
BEGIN
    PERFORM pg_temp.p11_add('conversions', 1);
    PERFORM pg_temp.p11_add('converted_bytes', octet_length(value));
    RETURN convert_to(value, encoding);
END $$""",
    """
CREATE FUNCTION pg_temp.p11_textsend(value text) RETURNS bytea
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    PERFORM pg_temp.p11_add('conversions', 1);
    PERFORM pg_temp.p11_add('converted_bytes', octet_length(value));
    RETURN textsend(value);
END $$""",
    """
CREATE FUNCTION pg_temp.p11_path_text(node jsonb, path text[]) RETURNS text
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE result text := node #>> path;
BEGIN
    PERFORM pg_temp.p11_add('extractions', 1);
    PERFORM pg_temp.p11_add('extracted_bytes', coalesce(octet_length(result), 0));
    RETURN result;
END $$""",
)
_PG_APPLE_COUNTERS = (
    "byte_reads",
    "conversions",
    "converted_bytes",
    "extractions",
    "extracted_bytes",
)
_TRIE_REGION = ("candidate_text AS MATERIALIZED (", "), matched AS MATERIALIZED (")


def _instrument_trie(sql):
    """The captured statement with counting wrappers inside the candidate and walk CTEs."""
    import re

    head, rest = sql.split(_TRIE_REGION[0], 1)
    region, tail = rest.split(_TRIE_REGION[1], 1)
    replaced = Counter()
    for pattern, wrapper in (
        (r"\bconvert_to\(", "pg_temp.p11_convert_to("),
        (r"\btextsend\(", "pg_temp.p11_textsend("),
        (r"\bget_byte\(", "pg_temp.p11_get_byte("),
        (r"([\w.]+) #>> ('\{[^']*\}')", r"pg_temp.p11_path_text(\1, \2)"),
    ):
        region, number = re.subn(pattern, wrapper, region)
        replaced[wrapper.split("(")[0]] = number
    # An unwrapped spelling would go uncounted (the automaton's own `->>` lookups read
    # its small edge maps, never a candidate text).
    for operator in ("#>>", "::bytea", "convert(", "decode(", "encode("):
        assert operator not in region, operator
    return head + _TRIE_REGION[0] + region + _TRIE_REGION[1] + tail, replaced


def _plan_expressions(nodes):
    return [
        text
        for node in nodes
        for key in ("Output", "Filter", "Join Filter", "One-Time Filter")
        for text in (node.get(key) if isinstance(node.get(key), list) else [node.get(key) or ""])
    ]


def _cte_nodes(plan, name):
    def nodes(node, inside):
        inside = inside or node.get("Subplan Name") == f"CTE {name}"
        if inside:
            yield node
        for child in node.get("Plans", ()):
            yield from nodes(child, inside)

    return list(nodes(plan, False))


def _plan_shape(node):
    return [node["Node Type"], *(_plan_shape(child) for child in node.get("Plans", ()))]


async def _pg_apple_operations(sessions, statement, parameters):
    """Profiling replay of one captured trie statement in a scratch transaction."""
    instrumented, replaced = _instrument_trie(statement)
    assert replaced["pg_temp.p11_get_byte"] and replaced["pg_temp.p11_path_text"], replaced
    async with sessions() as session:
        connection = await session.connection()
        driver = (await connection.get_raw_connection()).driver_connection
        scratch = driver.transaction()
        await scratch.start()
        try:
            for definition in _PG_APPLE_PROBES:
                await driver.execute(definition)
            plain_rows = await driver.fetch(statement, *parameters)
            plans = []
            for sql in (statement, instrumented):
                (row,) = await driver.fetch("EXPLAIN (VERBOSE, FORMAT JSON) " + sql, *parameters)
                (plan,) = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                plans.append(plan["Plan"])
            counted_rows = await driver.fetch(instrumented, *parameters)
            counters = {}
            for name in _PG_APPLE_COUNTERS:
                value = await driver.fetchval(f"SELECT current_setting('p11.{name}', true)")
                counters[name] = int(value or 0)
        finally:
            await scratch.rollback()  # the probes and their counters leave with it
    assert [tuple(r) for r in counted_rows] == [tuple(r) for r in plain_rows]
    counters["plans"] = plans  # checked after the counts by _check_apple_plans
    counters["sites"] = replaced
    return counters


def _check_apple_plans(plans, replaced):
    """Same plan nodes; the full-value conversion stays in the materialized candidate CTE
    on both sides, exactly once, and never enters the walk."""
    assert replaced["pg_temp.p11_convert_to"] == 1, replaced
    assert _plan_shape(plans[0]) == _plan_shape(plans[1])
    for plan, conversion in ((plans[0], "convert_to("), (plans[1], "p11_convert_to(")):
        source = _plan_expressions(_cte_nodes(plan, "candidate_bytes"))
        assert [text for text in source if conversion in text]
        walk = _plan_expressions(_cte_nodes(plan, "walk"))
        assert walk
        assert not [
            text
            for text in walk
            for marker in ("convert_to(", "textsend(", "#>>", "p11_path_text(", "s.value")
            if marker in text
        ], walk


async def _apple_filter_work(sessions, request, long_value):
    """Work done by the reference filter for one read, counted without timing it."""
    engine = sessions.kw["bind"].sync_engine
    if engine.dialect.name == "sqlite":
        return await _sqlite_apple_filter_work(sessions, request, long_value)
    captured = []

    def observe(_conn, _cursor, sql, parameters, _context, _many):
        if "trie_matches" in sql:
            captured.append((sql, parameters))

    event.listen(engine, "before_cursor_execute", observe)
    try:
        reply = await read(sessions, request)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert reply["records"] and captured
    (statement, parameters), *_ = captured
    async with sessions() as session:
        connection = await session.connection()
        driver = (await connection.get_raw_connection()).driver_connection
        (row,) = await driver.fetch(
            "EXPLAIN (ANALYZE, VERBOSE, FORMAT JSON) " + statement, *parameters
        )
    (plan,) = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    walk = [node for node, inside in _plan_nodes(plan["Plan"]) if inside]
    assert walk, "the plan has no trie walk"
    expressions = [
        text
        for node in walk
        for key in ("Output", "Filter", "Join Filter", "One-Time Filter")
        for text in (node.get(key) or [])
        if isinstance(node.get(key), list)
    ] + [
        node[key]
        for node in walk
        for key in ("Filter", "Join Filter", "One-Time Filter")
        if isinstance(node.get(key), str)
    ]
    rows = sum(node["Actual Rows"] * node["Actual Loops"] for node in walk)
    counts, structure = Counter(), []
    async with _steady_statistics(sessions):
        for statement, parameters in captured:  # every projection of the read
            operations = await _pg_apple_operations(sessions, statement, parameters)
            structure.append((operations.pop("plans"), operations.pop("sites")))
            counts.update(operations)
    counts["projections"] = len(captured)
    counts["structure"] = structure
    return rows, expressions, counts, reply


def _apple_text_oracle(body):
    """Distinct candidate texts and every string node of the body's full tree."""
    texts, strings = set(), []

    def visit(node):
        if isinstance(node, dict):
            for key, value in node.items():
                texts.add(key)
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)
        elif isinstance(node, str):
            texts.add(node)
            strings.append(node)

    visit(body)
    return texts, strings


def _trie_steps(names, texts):
    """Steps of the PostgreSQL byte walk for each text: an independent Aho-Corasick oracle.

    A step reads the byte at the current position; it advances on an edge or at the root
    and otherwise follows the failure link; the walk stops at the first state that ends a
    name (directly or through its failure chain) or at the end of the text.
    """
    from collections import deque

    edges, failure, output = [{}], [0], [False]
    for name in names:
        state = 0
        for byte in name.encode():
            if byte not in edges[state]:
                edges[state][byte] = len(edges)
                edges.append({})
                failure.append(0)
                output.append(False)
            state = edges[state][byte]
        output[state] = True
    pending = deque(edges[0].values())
    while pending:
        state = pending.popleft()
        for byte, child in edges[state].items():
            fail = failure[state]
            while fail and byte not in edges[fail]:
                fail = failure[fail]
            failure[child] = edges[fail].get(byte, 0) if edges[fail].get(byte) != child else 0
            output[child] = output[child] or output[failure[child]]
            pending.append(child)
    steps = {}
    for text in texts:
        data, position, state, hit, count = text.encode(), 0, 0, False, 0
        while not hit and position < len(data):
            edge = edges[state].get(data[position])
            position += edge is not None or state == 0
            state = edge if edge is not None else failure[state]
            hit = output[state]
            count += 1
        steps[text] = count
    return steps


def _check_apple_operations(counts, body, long_value, *, postgres, names=()):
    texts, strings = _apple_text_oracle(body)
    long_bytes = len(long_value.encode())
    if postgres:
        projections = counts["projections"]
        # The trie is forced; each distinct candidate text is encoded exactly once per
        # projection and every string node is extracted exactly once.
        assert counts["conversions"] == projections * len(texts), counts
        assert counts["converted_bytes"] == projections * sum(len(t.encode()) for t in texts)
        assert counts["extractions"] == projections * len(strings), counts
        assert counts["extracted_bytes"] == projections * sum(len(t.encode()) for t in strings)
        # The walk reads single bytes, a linear number of them: each step of the oracle's
        # walk reads its one byte through at most three references (the planner
        # substitutes the lateral symbol into the edge lookup, the accept test and the
        # next state), and a step either advances or follows a failure link.
        steps = _trie_steps(names, texts)
        assert steps[long_value] == long_bytes  # nonmatching: one advance per byte
        total = projections * sum(steps.values())
        assert total <= counts["byte_reads"] <= 3 * total, (total, counts)
        assert sum(steps.values()) <= 2 * counts["converted_bytes"] // projections
        return
    # The long text is iterated once per matcher pass, one character at a time, and no
    # text is ever encoded, copied or searched whole.
    assert counts["long_passes"] >= 1
    assert counts["long_characters"] == counts["long_passes"] * len(long_value), counts
    assert counts["long_utf8_bytes"] == counts["long_passes"] * long_bytes, counts
    assert not counts["whole_passes"] and not counts["whole_bytes"], counts
    assert counts["characters"] <= counts["passes"] * max(map(len, texts)), counts


async def test_archive_apple_filter_is_linear_in_the_longest_string(sessions):
    """A doubled string doubles the filter's work; no walk step re-reads the whole text."""
    stem = "shared" * 7
    turkish = "ğüş" * 7
    references = [f"private/{stem}-{i}.gpx" for i in range(100)] + [
        f"özel/{turkish}-{i}.gpx" for i in range(4)
    ]
    # Multibyte near-misses: "Ş" shares its first UTF-8 byte with "ş"; a final "€".
    near = [f"{turkish[:-1]}Ş-1.gpx", f"{turkish}-1.gp€", f"x{turkish[:-1]}-9.gpx"]
    postgres = sessions.kw["bind"].sync_engine.dialect.name == "postgresql"
    work, operations = {}, {}
    for number, size in ((901, 12_000), (902, 24_000)):
        long_value = "€" * size
        body = {
            "z": long_value,
            "near": near,
            "note": f"see {turkish}-2.gpx",
            "routes": references,
            "children": [_ref(v) for v in references],
        }
        row = direct_apple(number, body, type=f"linear-{size}", channel="export", kind="workout")
        await add_rows(sessions, row)
        request = dated(provider="apple", data_type=row.type, type_match="native")
        work[size], expressions, counts, reply = await _apple_filter_work(
            sessions, request, long_value
        )
        operations[size] = counts
        # Each step reads one stored byte: nothing in the walk encodes or extracts a text.
        assert not [text for text in expressions if "convert_to" in text or "#>>" in text]
        # The delivered bytes against an independent oracle: paths, routes, note omitted.
        (entry,) = reply["records"]
        expected = {
            "z": long_value,
            "near": near,
            "children": [{"tag": "FileReference"}] * len(references),
        }
        assert entry["payload_policy"] == "apple_file_references_omitted"
        if entry["representation"] == "json_descriptor":
            assert await read_chunks(
                sessions, request, entry, policy="apple_file_references_omitted"
            ) == canonical(expected)
        else:
            assert entry["payload"] == expected
        names = {n for path in references for n in (path, path.rsplit("/", 1)[-1])}
        structure = counts.pop("structure", [])
        _check_apple_operations(counts, body, long_value, postgres=postgres, names=names)
        for plans, replaced in structure:
            _check_apple_plans(plans, replaced)
    assert work[12_000] > 3 * 12_000
    assert work[24_000] <= 2.1 * work[12_000], work
    if postgres:
        assert operations[24_000]["projections"] == operations[12_000]["projections"] >= 1
        measured = ("byte_reads", "converted_bytes", "extracted_bytes")
    else:
        assert operations[24_000]["long_passes"] == operations[12_000]["long_passes"]
        measured = ("characters", "utf8_bytes", "transitions")
    for name in measured:
        assert operations[24_000][name] <= 2.1 * operations[12_000][name], (name, operations)


async def _explained_nodes(sessions, request, marker):
    """Every plan node of the statements containing marker, executed on PostgreSQL."""
    engine = sessions.kw["bind"].sync_engine
    captured = []

    def observe(_conn, _cursor, sql, parameters, _context, _many):
        if marker in sql:
            captured.append((sql, parameters))

    event.listen(engine, "before_cursor_execute", observe)
    try:
        reply = await read(sessions, request)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    plans = []
    if engine.dialect.name == "postgresql":
        async with sessions() as session:
            connection = await session.connection()
            driver = (await connection.get_raw_connection()).driver_connection
            for statement, parameters in captured:
                (row,) = await driver.fetch(
                    "EXPLAIN (ANALYZE, VERBOSE, FORMAT JSON) " + statement, *parameters
                )
                (plan,) = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                plans.append([node for node, _ in _plan_nodes(plan["Plan"])])
    return reply, plans


def _node_text(node):
    return json.dumps({key: node.get(key) for key in ("Output", "Filter", "One-Time Filter")})


async def test_archive_plugin_ranking_work_is_linear(sessions, monkeypatch):
    """Doubling the plugin records doubles the ranking work: no per-winner rescans."""
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records

    owner = "example.linear"
    monkeypatch.setattr(
        umay_plugin_records,
        "HOST_BINDINGS",
        umay_plugin_records.ArchiveBindings(
            quantities=frozenset({(owner, "delivery", "quantity")})
        ),
    )
    await add_rows(sessions, InstalledPlugin(id=owner, state="removed", registry_identity="test"))
    work = {}
    count = 0
    for size in (60, 120):
        await add_rows(
            sessions,
            *(
                plugin_record(1000 + i, owner, {"value": i}, source_key=f"key-{i}")
                for i in range(count, size)
            ),
        )
        count = size
        request = {**INVENTORY, "provider": "plugin"}
        reply, plans = await _explained_nodes(sessions, request, "p11_plugin_winners")
        assert reply["streams"][0]["count"] == size
        work[size] = sum(n["Actual Rows"] * n["Actual Loops"] for plan in plans for n in plan)
        postgres = sessions.kw["bind"].sync_engine.dialect.name == "postgresql"
        assert bool(plans) == postgres
        # No node runs once per winner over the version set.
        assert not [
            n
            for plan in plans
            for n in plan
            if n.get("Actual Loops", 0) >= size and "p11_plugin_versions" in json.dumps(n)
        ]
    if plans:
        assert work[120] <= 2.3 * work[60], work
    await _check_populated_plugin_ranking(sessions, monkeypatch)


_LEDGER_OWNERS = ("example.retained", "example.ledger")
_OLD_OUTPUT_META = None


def _old_outputs():
    """A retained plugin's own output ledger (test-local table in the scratch database)."""
    global _OLD_OUTPUT_META
    import sqlalchemy as sa

    if _OLD_OUTPUT_META is None:
        _OLD_OUTPUT_META = sa.MetaData()
        sa.Table(
            "old_outputs",
            _OLD_OUTPUT_META,
            sa.Column("kind", sa.String(32), primary_key=True),
            sa.Column("normalized_key", sa.String(512), primary_key=True),
            sa.Column("row_id", sa.Uuid),
            sa.Column("record_id", sa.String(512)),
        )
    return _OLD_OUTPUT_META.tables["old_outputs"]


@asynccontextmanager
async def _fresh_sessions(sessions):
    """An independently built empty database of the caller's engine kind (test-only)."""
    from support.fresh_archive import fresh_archive

    dialect = sessions.kw["bind"].dialect.name
    async with fresh_archive(postgres=dialect == "postgresql") as fresh:
        # Measured on the caller's engine, never silently on another.
        assert fresh.kw["bind"].dialect.name == dialect, (fresh.kw["bind"].dialect.name, dialect)
        yield fresh


async def _seed_plugin_ledger(sessions, size):
    """`size` identities with three versions, two observations and three ledger outputs each.

    Owners alternate. Every fourth identity of the retained owner has its oldest version in
    the retained store (verified mapping, retained ledger). Observations rotate through an
    older-content deletion and return, a same-instant deletion winning its tie, a
    same-instant return winning its tie, and a deletion followed by a later return. Outputs:
    the winner's clean cell, the oldest version's cell (quarantined for every fifth
    identity, which withholds the clean winner) and a stale row naming no version whose
    cell is quarantined for every third identity (no effect). Returns the expected members.
    """
    from support.plugin_adoption import RECORD, receipt

    from app.models.health import Weight
    from app.models.plugin_archive import PluginLegacyArchive, PluginObservation
    from app.models.plugin_projection import PluginProjectionOutput
    from app.models.plugins import InstalledPlugin
    from app.services.archive.plugin_adoption import content_hash

    old_outputs = _old_outputs()
    async with sessions.begin() as session:
        connection = await session.connection()
        await connection.run_sync(RECORD.create)
        await connection.run_sync(old_outputs.create)
    await add_rows(
        sessions,
        *(InstalledPlugin(id=o, state="removed", registry_identity="test") for o in _LEDGER_OWNERS),
    )
    rows, later, legacy_rows, outputs, expected = [], [], [], [], {}
    for i in range(size):
        owner = _LEDGER_OWNERS[i % 2]
        key = f"ledger-{i}"
        retained = owner == _LEDGER_OWNERS[0] and i % 4 == 0
        versions = []
        for k in range(3):
            body = {"value": i * 10 + k}
            received = T0 + timedelta(hours=k, seconds=i)
            if k == 0 and retained:
                pk = 10_000 + i
                legacy_rows.append(
                    {
                        "id": pk,
                        "channel": "delivery",
                        "kind": "quantity",
                        "key": key,
                        "body": body,
                        "body_sha256": content_hash(body),
                        "source_name": "Synthetic",
                        "device": "Synthetic Watch",
                        "start_time": T0,
                        "first_seen_at": received,
                    }
                )
                mapping = str(UUID(int=0x5000_0000 + i))
                rows.append(
                    PluginLegacyArchive(
                        id=mapping,
                        plugin_id=owner,
                        evidence_type="record",
                        legacy_table=RECORD.name,
                        legacy_pk=str(pk),
                        channel="delivery",
                        kind="quantity",
                        source_key=key,
                        content_hash=content_hash(body),
                        canonical_record_id=receipt(RECORD, pk),
                        verified_count=1,
                        verified_sha256=content_hash(body),
                    )
                )
                versions.append(("legacy", mapping, receipt(RECORD, pk), content_hash(body)))
                continue
            record = plugin_record(
                0x6000_0000 + i * 4 + k,
                owner,
                body,
                source_key=key,
                received_at=received,
                source_start_time=T0,
            )
            rows.append(record)
            versions.append(("native", record.id, record.id, record.content_hash))
        store, winner, _, digest = versions[2]
        pattern = i % 4
        instant = T0 + timedelta(days=1, seconds=i)
        if pattern == 0:  # deletion and return of an older content: no effect
            target_store, target, _, _ = versions[0]
            events = [("source_deleted", "a", instant), ("source_returned", "b", instant)]
        else:
            target_store, target = store, winner
            events = {
                1: [("source_deleted", "z", instant), ("source_returned", "a", instant)],
                2: [("source_deleted", "a", instant), ("source_returned", "z", instant)],
                3: [
                    ("source_deleted", "a", instant),
                    ("source_returned", "b", instant + timedelta(seconds=1)),
                ],
            }[pattern]
        for action, suffix, created in events:
            link = (
                {"legacy_record_id": target, "legacy_record_type": "record"}
                if target_store == "legacy"
                else {"record_id": target}
            )
            later.append(
                PluginObservation(
                    id=f"ledger-{i:05d}-{suffix}",
                    plugin_id=owner,
                    event=action,
                    created_at=created,
                    **link,
                )
            )
        for slot, (reference, flagged) in enumerate(
            (
                (versions[2], False),
                (versions[0], i % 5 == 0),
                (("native", None, str(UUID(int=0x7000_0000 + i)), None), i % 3 == 0),
            )
        ):
            cell = Weight(
                id=UUID(int=0x8000_0000 + i * 4 + slot),
                google_data_point_id=f"plugin:ledger:{i}:{slot}",
                provider=f"PLUGIN:{owner}",
                timestamp=T0,
                kilograms=70,
                is_quarantined=flagged,
            )
            rows.append(cell)
            if reference[0] == "legacy":
                outputs.append(
                    {
                        "kind": "weight",
                        "normalized_key": cell.google_data_point_id,
                        "row_id": cell.id,
                        "record_id": reference[2],
                    }
                )
                continue
            later.append(
                PluginProjectionOutput(
                    kind="weight",
                    normalized_key=cell.google_data_point_id,
                    row_id=cell.id,
                    plugin_id=owner,
                    provider=f"PLUGIN:{owner}",
                    source_code=owner,
                    output_key=f"slot-{slot}",
                    channel="delivery",
                    raw_kind="quantity",
                    source_key=key,
                    record_id=reference[2],
                    source_record_id="synthetic",
                    extra_fields={},
                )
            )
        if i % 5 != 0 and pattern != 1:
            expected[winner] = protected_witness("plugin", store, winner, digest)
    async with sessions.begin() as session:
        connection = await session.connection()
        if legacy_rows:
            await connection.execute(RECORD.insert(), legacy_rows)
        await connection.execute(old_outputs.insert(), outputs)
    await add_rows(sessions, *rows)
    await add_rows(sessions, *later)  # observations and ledger rows name the versions
    if sessions.kw["bind"].sync_engine.dialect.name == "postgresql":
        # Measured with statistics, as an installation runs after autovacuum: without them
        # the planner also nests the ledger and event links over the version CTE.
        async with sessions() as session:
            driver = (await (await session.connection()).get_raw_connection()).driver_connection
            await driver.execute("ANALYZE")
    return expected


def _node_work(node):
    """Rows a plan node handled, rejected ones included (per-loop averages x loops)."""
    handled = sum(
        node.get(key, 0)
        for key in (
            "Actual Rows",
            "Rows Removed by Filter",
            "Rows Removed by Join Filter",
            "Rows Removed by Index Recheck",
        )
    )
    return node.get("Actual Loops", 0) * handled


async def _plugin_read_work(sessions, request):
    """One read and its work per statement role: PostgreSQL plan rows or SQLite VM steps."""
    engine = sessions.kw["bind"].sync_engine
    postgres = engine.dialect.name == "postgresql"
    captured, vm = [], Counter()
    interval = 1_000  # SQLite progress callback every 1,000 VM instructions, both sizes

    def observe(_conn, _cursor, sql, parameters, _context, _many):
        captured.append((sql, parameters))

    def progress():
        vm[len(captured) - 1] += 1
        return 0

    raw = None
    if not postgres:
        async with sessions() as session:
            raw = (await (await session.connection()).get_raw_connection()).driver_connection
        await raw._execute(raw._conn.set_progress_handler, progress, interval)
    event.listen(engine, "before_cursor_execute", observe)
    try:
        reply = await read(sessions, request)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
        if raw is not None:
            await raw._execute(raw._conn.set_progress_handler, None, interval)
    work = Counter()
    if postgres:
        async with sessions() as session:
            connection = await session.connection()
            driver = (await connection.get_raw_connection()).driver_connection
            for index, (sql, parameters) in enumerate(captured):
                if "plugin_records" not in sql:
                    continue
                (row,) = await driver.fetch(
                    "EXPLAIN (ANALYZE, VERBOSE, FORMAT JSON) " + sql, *parameters
                )
                (plan,) = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                nodes = [node for node, _ in _plan_nodes(plan["Plan"])]
                work[index, _statement_role(sql)] = sum(map(_node_work, nodes))
                work["nodes", index] = nodes
    else:
        for index, (sql, _) in enumerate(captured):
            if "plugin_records" in sql:
                work[index, _statement_role(sql)] = vm[index]
    return reply, work


def _role_totals(work):
    totals = Counter()
    for key, value in work.items():
        if key[0] != "nodes":
            totals[key[1]] += value
            totals["all"] += value
    return totals


async def _check_populated_plugin_ranking(sessions, monkeypatch):
    """Two independently built populated ledgers: the work at least doubles, never squares."""
    from support.plugin_adoption import BINDING, RECORD

    from app.services.providers import umay_plugin_records

    assert BINDING.plugin_id == _LEDGER_OWNERS[0]
    monkeypatch.setattr(
        umay_plugin_records,
        "HOST_BINDINGS",
        umay_plugin_records.ArchiveBindings(
            retained=(
                umay_plugin_records.RetainedRecords(
                    BINDING,
                    RECORD,
                    "id",
                    lambda pk: "legacy:old_samples:" + pk,
                    outputs=_old_outputs(),
                ),
            ),
            quantities=frozenset({(owner, "delivery", "quantity") for owner in _LEDGER_OWNERS}),
        ),
    )
    totals = {}
    for size in (60, 120):
        async with _fresh_sessions(sessions) as fresh:
            expected = await _seed_plugin_ledger(fresh, size)
            inventory, inventory_work = await _plugin_read_work(
                fresh, {**INVENTORY, "provider": "plugin"}
            )
            ((group, count),) = [
                ((r["provider"], r["data_type"]), r["count"]) for r in inventory["streams"]
            ]
            assert count == len(expected) and group[0] == "plugin"
            listed = await listing(fresh, dated(T0.date(), provider="plugin"))
            assert sorted(r["evidence_id"] for r in listed) == sorted(expected.values())
            target, target_work = await _plugin_read_work(
                fresh, dated(T0.date(), provider="plugin", limit=1)
            )
            (item,) = target["records"]
            assert item["evidence_id"] in expected.values()
            for role in ("discovery", "revision"):
                assert any(key[1] == role for key in inventory_work if key[0] != "nodes"), role
            assert any(key[1] == "admission" for key in target_work if key[0] != "nodes")
            totals[size] = _role_totals(inventory_work) + _role_totals(target_work)
            assert all(value > 0 for value in totals[size].values()), totals[size]
    # Like-for-like: the same statements at both sizes; the populated discovery/ledger
    # path is bounded separately from the whole read.
    assert set(totals[120]) == set(totals[60]), totals
    for role in ("all", "discovery"):
        assert totals[120][role] <= 2.3 * totals[60][role], (role, totals)


_GARMIN_PARSES = {"startTimeGMT": "start", "endTimeGMT": "explicit", "duration": "duration"}
_PG_PROBES = """
CREATE FUNCTION pg_temp.p11_probe(operation text, branch int, raw bigint, value text)
RETURNS text LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    RAISE NOTICE 'p11:%:%:%:%', operation, branch, raw, md5(current_query());
    RETURN value;
END $$;
"""


def _statement_role(sql):
    """The role of an executed archive statement, from the names its builders give it."""
    if "_discovery" in sql:
        return "discovery"
    if "archive_admitted" in sql or "p11_plugin_target_identity" in sql:
        return "admission"
    if "population" in sql:
        return "revision"
    return "list"


class _ProbedBody:
    """Garmin.body as the parse builders see it, with each parse input passed through a probe.

    Only `.as_string()` of a parsed member is wrapped, so the probe fires exactly once per
    evaluation of the production parse input (start and explicit end: the extracted text;
    duration: the extracted text the numeric parser reads). Every other use of the body,
    such as its JSON type checks, is the unmodified column.
    """

    def __init__(self, column, probe, branch):
        self.column, self.class_, self.probe, self.branch = column, column.class_, probe, branch

    def __clause_element__(self):
        return self.column.__clause_element__()

    def __getitem__(self, name):
        element = self.column[name]
        operation = _GARMIN_PARSES.get(name)
        if operation is not None:
            value = element.as_string()
            probe, branch, raw = self.probe, self.branch, self.class_.id
            element.as_string = lambda: probe(operation, branch, raw, value)
        return element


class _GarminParses:
    """Test-only profiling replay counting the Garmin time parses of one read.

    The production builder runs as written with an identity-returning probe at each parse
    input; each builder call (one metadata branch) gets its own literal tag. PostgreSQL
    probes are `pg_temp` functions created only on this test's scratch connections (pool
    disposed before and after) and report by NOTICE, so the read stays read-only. SQLite
    also wraps the registered parse functions and the internal end/number parsers. Records
    operation, branch, raw ID and statement only; listeners and probes are removed on exit.
    """

    def __init__(self, sessions):
        self.sessions = sessions
        self.engine = sessions.kw["bind"]
        self.postgres = self.engine.sync_engine.dialect.name == "postgresql"
        self.statements = []
        self.parameters = []
        self.shapes = []
        self.calls = Counter()  # (statement, branch, operation, raw id)
        self.functions = Counter()  # (statement, registered or internal parser)
        self.branches = 0
        self.counting = False
        self._digests = {}

    def _observe(self, _conn, _cursor, sql, parameters, *_):
        self._digests[hashlib.md5(sql.encode()).hexdigest()] = len(self.statements)
        self.statements.append(sql)
        self.parameters.append(parameters)

    def _notice(self, _connection, message):
        if message.message.startswith("p11:"):
            _, operation, branch, raw, digest = message.message.split(":")
            self.calls[self._digests[digest], int(branch), operation, int(raw)] += 1

    def _connect(self, dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute(_PG_PROBES)
        cursor.close()
        dbapi_connection.commit()
        dbapi_connection.driver_connection.add_log_listener(self._notice)

    def _probe(self, operation, branch, raw, value):
        from sqlalchemy import Text, func, literal_column

        name = func.pg_temp.p11_probe if self.postgres else func.p11_probe
        return name(
            literal_column(f"'{operation}'"), literal_column(str(branch)), raw, value, type_=Text
        )

    def _sqlite_probe(self, operation, branch, raw, value):
        self.calls[len(self.statements) - 1, branch, operation, raw] += 1
        return value

    def _count(self, name, function):
        def counted(*arguments):
            self.functions[len(self.statements) - 1, name] += 1
            return function(*arguments)

        return counted

    async def _register(self, connection):
        from support import sqlite_database

        driver = (await connection.get_raw_connection()).driver_connection
        await driver.create_function("p11_probe", 4, self._sqlite_probe, deterministic=True)
        for name, count, function in (
            ("archive_gmt_instant", 1, sqlite_database._archive_gmt_instant),
            ("archive_activity_end", 3, sqlite_database._archive_activity_end),
        ):
            wrapped = self._count(name, function) if self.counting else function
            await driver.create_function(name, count, wrapped, deterministic=True)

    async def read(self, request):
        from sqlalchemy.ext.asyncio import AsyncSession

        from app.db.dialect import database
        from app.services.providers import garmin_normalize

        def build(db, body, activity):
            self.branches += 1
            probed = _ProbedBody(body, self._probe, self.branches)
            return original(db, probed, activity)

        async with self.sessions() as session:
            db = type(database(session))
            original = db.archive_activity_interval
            if not self.postgres:
                await database(session).initialize_archive_revision(session)
                self.counting = True
                await self._register(await session.connection())
        sync = self.engine.sync_engine
        if self.postgres:
            await self.engine.dispose()
            event.listen(sync.pool, "connect", self._connect)
        event.listen(sync, "before_cursor_execute", self._observe)
        patches = [patch.object(db, "archive_activity_interval", build)]
        if not self.postgres:
            for name in ("_activity_end", "_number"):
                patches.append(
                    patch.object(
                        garmin_normalize,
                        name,
                        self._count(name, getattr(garmin_normalize, name)),
                    )
                )
        try:
            for item in patches:
                item.start()
            reply = await read(self.sessions, request)
            if self.postgres:
                import asyncio

                await asyncio.sleep(0)  # deliver queued notices
                event.remove(sync, "before_cursor_execute", self._observe)
                self.shapes = await _plan_shapes(self.sessions, self.statements, self.parameters)
        finally:
            for item in reversed(patches):
                item.stop()
            if event.contains(sync, "before_cursor_execute", self._observe):
                event.remove(sync, "before_cursor_execute", self._observe)
            if self.postgres:
                event.remove(sync.pool, "connect", self._connect)
                await self.engine.dispose()
            else:
                self.counting = False
                async with AsyncSession(self.engine) as session:
                    await self._register(await session.connection())
        return reply

    def per_raw(self, operation=None):
        totals = Counter()
        for (_, _, name, raw), number in self.calls.items():
            if operation in (None, name):
                totals[raw] += number
        return totals


async def _plan_shapes(sessions, statements, parameters):
    """Node types of each captured SELECT, planned (not executed) on PostgreSQL."""

    def nodes(node):
        return [node["Node Type"], *(nodes(child) for child in node.get("Plans", ()))]

    shapes = []
    async with sessions() as session:
        driver = (await (await session.connection()).get_raw_connection()).driver_connection
        for sql, values in zip(statements, parameters, strict=True):
            if sql.lstrip().startswith(("SELECT", "WITH")):
                (row,) = await driver.fetch("EXPLAIN (FORMAT JSON) " + sql, *values)
                (plan,) = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                shapes.append(nodes(plan["Plan"]))
    return shapes


async def _garmin_parse_counts(sessions, request):
    """One ordinary read and its instrumented replay: identical replies and plan shapes."""
    engine = sessions.kw["bind"].sync_engine
    statements, parameters = [], []
    if engine.dialect.name == "postgresql":
        from sqlalchemy import text

        # Settle statistics first: an automatic analyze between the two plannings would
        # change a plan for reasons unrelated to the probes being compared.
        async with sessions() as session:
            await session.execute(text("ANALYZE"))
            await session.commit()

    def observe(_conn, _cursor, sql, values, *_):
        statements.append(sql)
        parameters.append(values)

    event.listen(engine, "before_cursor_execute", observe)
    try:
        plain = await read(sessions, request)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    probe = _GarminParses(sessions)
    async with _steady_statistics(sessions):
        assert wire(await probe.read(request)) == wire(plain)
        if probe.postgres:
            # The probes change no plan: same nodes for every statement of the read.
            assert probe.shapes == await _plan_shapes(sessions, statements, parameters)
            assert probe.shapes
    return plain, probe


async def test_archive_garmin_times_parse_only_activities(sessions):
    """Day records never reach the activity time parser; each activity parses once."""
    first = DAY - timedelta(days=29)
    await store_page(
        sessions,
        "steps",
        [{"calendarDate": str(first + timedelta(days=i)), "totalSteps": i} for i in range(30)],
        T0,
    )
    await store_page(sessions, "activities", [activity(70 + i, DAY) for i in range(3)], T0)
    request = dated(DAY - timedelta(days=6), end_date=str(DAY), provider="garmin")
    reply, plans = await _explained_nodes(sessions, request, "garmin_raw_records")
    assert len(reply["records"]) == 10
    # Operation counts: the same read, then many more day versions, then doubled activities.
    first_counts = await _check_garmin_parses(sessions, request, records=10)
    assert bool(plans) == (sessions.kw["bind"].sync_engine.dialect.name == "postgresql")
    parsers = [n for plan in plans for n in plan if "startTimeGMT" in _node_text(n)]
    assert bool(parsers) == bool(plans)
    # Three activities: no parser node runs for a day record.
    assert all(n.get("Actual Loops", 0) <= 3 for n in parsers), [
        n.get("Actual Loops") for n in parsers
    ]
    tempting = {"startTimeGMT": f"{DAY} 05:00:00", "endTimeGMT": f"{DAY} 06:00:00"}
    days = [
        {"calendarDate": str(DAY - timedelta(days=i)), "totalSteps": i, "duration": 60, **tempting}
        for i in range(60)
    ]
    await store_page(sessions, "steps", days, T0 + timedelta(hours=1))
    more_days = await _check_garmin_parses(sessions, request, records=10)
    assert more_days == first_counts  # 30 -> 90 day versions: no parse anywhere moves
    variants = [
        activity(80, DAY) | {"startTimeGMT": f"{DAY} 06:00:00", "endTimeGMT": f"{DAY} 07:00:00"},
        activity(81, DAY) | {"startTimeGMT": f"{DAY} 08:00:00", "endTimeGMT": "not a time"},
        activity(82, DAY)
        | {
            "startTimeGMT": f"{DAY - timedelta(days=1)} 23:30:00",
            "duration": 7_200,
        },  # absent end, crosses midnight UTC
    ]
    await store_page(sessions, "activities", variants, T0 + timedelta(hours=2))
    doubled = await _check_garmin_parses(sessions, request, records=13)
    assert doubled == {role: 2 * number for role, number in first_counts.items()}, (
        first_counts,
        doubled,
    )


# SQLite flattens the metadata subquery into each outer reference, and a deterministic
# function is evaluated at every reference: these are the twin's measured multiplicities
# per activity and branch (PostgreSQL, the production engine, parses each input once).
_SQLITE_PARSES_PER_ACTIVITY = {"start": 12, "explicit": 6, "duration": 6}


async def _check_garmin_parses(sessions, request, *, records):
    """Count every Garmin time parse of one read by statement role, row and operation."""
    from app.models.garmin import GarminRawRecord

    reply, probe = await _garmin_parse_counts(sessions, request)
    assert len(reply["records"]) == records
    async with sessions() as reader:
        kinds = dict((await reader.execute(select(GarminRawRecord.id, GarminRawRecord.kind))).all())
    activities = {raw for raw, kind in kinds.items() if kind == "activities"}
    returned = [r for r in reply["records"] if r["data_type"] == "activities"]
    limit = 1 if probe.postgres else None
    # Day records never reach a parser, in any statement, branch or operation.
    assert not [key for key in probe.calls if kinds[key[3]] != "activities"], probe.calls
    roles = Counter()
    for index, sql in enumerate(probe.statements):
        role = _statement_role(sql)
        calls = {key: n for key, n in probe.calls.items() if key[0] == index}
        if role == "discovery":
            assert not calls  # discovery decides ownership without any time
            continue
        if not calls:
            continue
        parsed = {raw for _, _, _, raw in calls}
        if role == "admission":
            assert len(parsed) == 1  # one entitled target: only its own body is parsed
        else:
            assert parsed == activities  # every current activity, wherever its window lies
        for (_, branch, operation, _raw), number in calls.items():
            expected = limit or _SQLITE_PARSES_PER_ACTIVITY[operation]
            assert number <= expected, (role, branch, operation, number)
        for operation in _GARMIN_PARSES.values():
            assert {raw for _, _, name, raw in calls if name == operation} == parsed, operation
        roles[role] += 1
        for operation in _GARMIN_PARSES.values():
            roles[role, operation] += sum(n for k, n in calls.items() if k[2] == operation)
    # One revision and one list scan parse; then one admission per returned activity.
    assert (roles["revision"], roles["list"], roles["admission"]) == (1, 1, len(returned)), roles
    if not probe.postgres:
        # The registered functions run exactly as often as the probes at their inputs.
        functions = Counter()
        for (_, name), number in probe.functions.items():
            functions[name] += number
        totals = Counter()
        for (_, _, operation, _), number in probe.calls.items():
            totals[operation] += number
        assert functions["archive_gmt_instant"] == totals["start"] + totals["explicit"]
        assert functions["archive_activity_end"] == totals["duration"] > 0
        assert functions["_number"] == functions["_activity_end"] == totals["duration"]
    return {key: number for key, number in roles.items() if isinstance(key, tuple)}


MISSING = object()

STARTS = [
    "2026-03-29 01:30:00",
    "2026-03-29T01:30:00",
    "2026-03-29T01:30:00Z",
    "2026-03-29T01:30:00z",
    "2026-03-29T01:30:00.1234567",
    "2026-03-29T01:30:00.123456789012",
    "2026-03-29T01:30:00,5",
    "2026-03-29T01:30",
    "2026-03-29T0130",
    "2026-03-29T013000",
    "2026-03-29T01",
    "2026-03-29",
    "20260329",
    "20260329T013000",
    "2026-W13-7T01:30:00",
    "2026W137",
    "2026-W13",
    "2026W13",
    "2026-W53-1",
    "2020-W53-5",
    "2020-W53-5T10:00:00",
    "2026-02-30T00:00:00",
    "2026-03-29T24:00:00",
    "2026-03-29T23:59:60",
    "2026-03-29T01:30:00+02:00",
    "2026-03-29T01:30:00+0530",
    "2026-03-29T01:30:00-00:00",
    "2026-03-29T01:30:00+24:00",
    "2026-03-29T01:30:00+23:59:59.5",
    "2026-03-29T01:30:00+23:59:59.999999",
    "2026-03-29T01:30:00+2",
    "2026-03-29T01:30:00+02",
    "2026-03-29T01:30:00+02:30:15",
    "2026-03-29T01:30:00+0230.5",
    "2026-03-29T01:30:00Z+01:00",
    "2026-03-29T01:30Z",
    " 2026-03-29T01:30:00",
    "2026-03-29T01:30:00 ",
    "2026-03-29x01:30:00",
    "2026-03-29é01:30:00",
    "0001-01-01T00:00:00+01:00",
    "0001-01-01T00:00:00-01:00",
    "9999-12-31T23:59:59-01:00",
    "9999-12-31T23:59:59+01:00",
    "10000-01-01T00:00:00",
    "0000-01-01T00:00:00",
    "２０２６-03-29T01:30:00",
    "٢٠٢٦-03-29T01:30:00",
    "2026-03-29T０1:30:00",
    1711675800000,
    None,
    MISSING,
    {"a": 1},
    ["2026-03-29T01:30:00"],
    "",
    "Z",
    "T",
    "2026-03-29T01:30:00.",
    "2026-03-29T01:30:00.+01:00",
    "2026-03-29T1:30:00",
    "2026-3-29T01:30:00",
    "2026-03-29T01:30:00+01:00:00",
    "2026-03-29T01:30:00.5Z",
    "2026-03-29T01:30:00 +01:00",
    "2026-03-29T01:30:00GMT",
    "2026-03-29T01:30:00UTC",
    "2026-12-31T23:59:59.9999995",
    "2026-03-29T01:30:00+01:00.5",
]

DURATIONS = [
    MISSING,
    1800,
    1800.5,
    "1800",
    "1_800",
    "_1800",
    "1__800",
    "1e3",
    "inf",
    "NaN",
    "-5",
    "0",
    "1e400",
    "  12  ",
    "\t12\n",
    True,
    False,
    315537897599,
    315537897600,
    "１８００",
    "1800s",
    "0.0000005",
    "0.0000015",
    1e-7,
    "+12",
    ".5",
    "5.",
    None,
    "1E3",
    "1800.0000005",
    100000000000,
]

ENDS = [
    MISSING,
    "2026-03-29T01:00:00Z",
    "2026-03-29T01:30:00Z",
    "2026-03-29T03:00:00Z",
    "garbage",
    "2026-03-29T03:00:00+01:00",
]

DAYS = [
    "2026-12-08",
    "2026-12-8",
    "2026-02-29",
    "2024-02-29",
    "0000-01-01",
    "0001-01-01",
    "2026-12-08 ",
    " 2026-12-08",
    "２０２６-12-08",
    "20261208",
    "2026-W50-1",
    "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "9999-12-31",
    "2026-13-01",
    "2026-12-32",
    "2026-12-08\n",
    "+2026-12-08",
    "2026-12-08T00:00",
]


def body_of(start=MISSING, end=MISSING, duration=MISSING):
    body = {"activityId": 42}
    for name, value in (("startTimeGMT", start), ("endTimeGMT", end), ("duration", duration)):
        if value is not MISSING:
            body[name] = value
    return body


def cases():
    out = []
    for s in STARTS:
        out.append(("activities", body_of(s, MISSING, 1800)))
    for d in DURATIONS:
        out.append(("activities", body_of("2026-03-29T01:30:00Z", MISSING, d)))
    for e in ENDS:
        out.append(("activities", body_of("2026-03-29T01:30:00Z", e, MISSING)))
        out.append(("activities", body_of("2026-03-29T01:30:00Z", e, 60)))
    out.append(("activities", body_of("9999-12-31T23:00:00Z", MISSING, 3599.999999)))
    out.append(("activities", body_of("9999-12-31T23:00:00Z", MISSING, 3600)))
    for extra in [
        "2026-03-29T01:30:00." + "1" * 1000,
        "2026-03-29T01:30:00+00:00:00.0000009",
        "2026-03-29T01:30:00+00:00:00.123456",
        "2026-03-29T01:30:00-23:59:59.999999",
        "2026-03-29T01:30:00" + "+01:00" * 500,
        "2026-03-29T01:30:00.123456+05:30",
        "2026-03-29T01:30:00\n",
        "2026-03-29\u00a001:30:00",
        "2026-03-29T01:30:00\u2212" + "01:00",
    ]:
        out.append(
            (
                "activities",
                body_of(
                    extra.encode().decode("unicode_escape") if "\\" in extra else extra,
                    MISSING,
                    1800,
                ),
            )
        )
    for d in [10**30, 10**70, -(10**30), 2**63, 1e300, 315537897599.999999]:
        out.append(("activities", body_of("2026-03-29T01:30:00Z", MISSING, d)))
    for ident in [
        0,
        -0,
        7,
        "7",
        " 7",
        "",
        True,
        1.0,
        10**70,
        -(10**20),
        "x" * 70,
        None,
        [1],
        {"a": 1},
    ]:
        body = body_of("2026-03-29T01:30:00Z", MISSING, 60)
        body["activityId"] = ident
        out.append(("activities", body))
    out.append(("activities", body_of("9999-12-31T23:00:00Z", MISSING, 3599.9999995)))
    return out


BODIES = [
    {"point": {"a.b": 1, 'q"x': 2, "$": 3, "ñ": 4, "": 5, "x": None, "Avg": 0}},
    {"point": ["a.b", "ñ", "x", ""]},
    {"point": "x"},
    {"point": 7},
    {"point": None},
    {},
    {"point": {"nested": {"x": 1}}},
]

KEYS = ["a.b", 'q"x', "$", "ñ", "", "x", "Avg", "nested", "missing", "$.x", "*"]


async def test_archive_activity_interval_writer_parity(sessions):
    from sqlalchemy import literal, true

    from app.db.dialect import database
    from app.services.providers.garmin_normalize import activity_row
    from app.services.providers.umay_archive_records import _garmin_times

    start = "2026-03-29T01:30:00Z"
    bounds = "9999-12-31T23:00:00Z"
    literal_cases = [
        (
            body_of("2026-03-29T01:30:00 +01:00", duration=1800),
            "2026-03-29T00:30:00Z",
            "2026-03-29T01:00:00Z",
        ),
        (
            body_of("2026-03-29T01:30:00.+01:00", duration=1800),
            "2026-03-29T00:30:00Z",
            "2026-03-29T01:00:00Z",
        ),
        (body_of(start, duration="１٨०0"), start, "2026-03-29T02:00:00Z"),
        (body_of(start, duration="¹800"), None, None),
        (body_of(start, "invalid", "１８００"), start, "2026-03-29T02:00:00Z"),
        (body_of(start, duration=0.0000005), start, start),
        (body_of(start, duration=0.0000015), start, "2026-03-29T01:30:00.000002Z"),
        (body_of(bounds, duration=3599.9999995), bounds, "9999-12-31T23:59:59.999999Z"),
        (body_of(bounds, duration=3600), None, None),
        (body_of(bounds, "9999-12-31T23:59:59Z", 3600), bounds, "9999-12-31T23:59:59Z"),
    ]
    expected = []
    items = cases()
    for _, body in items:
        normalized = activity_row(body, "invented-device")
        expected.append(
            (normalized["start_time"], normalized["end_time"], None)
            if normalized is not None
            else (None, None, None)
        )
    for body, begin, end in literal_cases:
        items.append(("activities", body))
        expected.append(
            tuple(datetime.fromisoformat(x) if x else None for x in (begin, end)) + (None,)
        )
    valid_days = {"2026-12-08", "2024-02-29", "0001-01-01", "9999-12-31"}
    await add_rows(
        sessions,
        *(
            direct_garmin(i, kind, f"activity-{i}", body)
            for i, (kind, body) in enumerate(items, start=1)
        ),
        *(
            direct_garmin(i, "steps", day, {"synthetic": True})
            for i, day in enumerate(DAYS, start=len(items) + 1)
        ),
    )
    expected.extend((None, None, day if day in valid_days else None) for day in DAYS)
    async with sessions() as reader:
        db = database(reader)
        await db.archive_revision(
            reader, select(literal("test").label("data_type"), literal(1).label("id"))
        )
        begin, end, civil, relation = _garmin_times(reader)
        statement = (
            select(begin, end, civil).select_from(GarminRawRecord).order_by(GarminRawRecord.id)
        )
        if relation is not None:
            statement = statement.outerjoin(relation, true())
        results = (await reader.execute(statement)).all()
    for index, ((begin, end, day), desired) in enumerate(zip(results, expected, strict=True)):
        times = tuple(
            value.replace(tzinfo=UTC) if value is not None else None for value in (begin, end)
        )
        assert (*times, day) == desired, index


async def test_archive_json_member_is_object_key(sessions):
    from sqlalchemy import literal

    from app.db.dialect import database

    await add_rows(sessions, *(direct_apple(i, body) for i, body in enumerate(BODIES, 1)))
    async with sessions() as reader:
        db = database(reader)
        for key in KEYS:
            member = db.archive_json_member(AppleRawRecord.body["point"], literal(key))
            statement = select(member).select_from(AppleRawRecord).order_by(AppleRawRecord.id)
            values = (await reader.scalars(statement)).all()
            assert values == [
                isinstance(body.get("point"), dict) and key in body["point"] for body in BODIES
            ], key


@pytest.mark.parametrize("tag,unsafe", [(["FileReference"], False), ("FileReference", True)])
async def test_archive_inventory_exact_file_reference_tag(sessions, tag, unsafe):
    body = {"children": [{"tag": tag, "path": "example/r4.gpx"}]}
    row = direct_apple(1, body, type="synthetic-r4.gpx", channel="export", kind="record")
    await add_rows(sessions, row)
    request = dict(INVENTORY, provider="apple", data_type=row.type)
    if unsafe:
        await assert_refusal(sessions, request, "archive_record_unavailable")
    else:
        (group,) = (await read(sessions, request))["streams"]
        assert group["count"] == 1
        (entry,) = (await read(sessions, dated(provider="apple")))["records"]
        assert entry["payload"] == body and "payload_policy" not in entry


async def _direct_admission_fixture(sessions, provider):
    body = {"steps": 2, "large": "€" * 24_000}
    if provider == "apple":
        raw = direct_apple(1, body)
        physical = f"apple:{raw.channel}:{raw.kind}:{raw.key}"
        source = f"{raw.channel}:{raw.type}:{raw.key}"
        target = RecordOrder(provider=provider, data_type=raw.type, start=T0, id=raw.id)
    else:
        raw = direct_garmin(1, "steps", str(DAY), body)
        physical = f"garmin:steps:{DAY}:v2"
        source = f"steps:{DAY}"
        target = RecordOrder(
            provider=provider, data_type="steps", start=None, source_day=DAY, id=raw.id
        )
    cell = Steps(
        google_data_point_id=physical,
        source_record_id=source,
        provider=provider.upper(),
        start_time=T0,
        end_time=T0,
        count=2,
    )
    await add_rows(sessions, raw, cell)
    return raw, cell, target


async def _assert_direct_target(sessions, request, target, raw, *, available):
    query = ArchiveQuery.model_validate(request)
    async with sessions() as reader:
        plan = await ArchivePlan.from_query(query).with_ownership(reader)
        adapter = next(adapter for adapter in plan.adapters if adapter.provider == target.provider)
        metadata = (await reader.execute(adapter.metadata(reader, query, target))).one_or_none()
        admitted = (
            await reader.execute(plan.admitted(reader, target, raw.body_sha256))
        ).one_or_none()
        if available:
            assert metadata is not None
            assert admitted is not None
            stored = admitted[0]
            assert (json.loads(stored) if isinstance(stored, str) else stored) == raw.body
            row = await target_row(reader, plan, target)
            assert row.order == target and row.payload_hash == raw.body_sha256
        else:
            assert metadata is None
            assert admitted is None
            with pytest.raises(ArchiveRefusal, match="^invalid_cursor$"):
                await target_row(reader, plan, target)


@pytest.mark.parametrize("provider", ["apple", "garmin"])
async def test_direct_admission_rechecks_withheld_target(sessions, provider):
    raw, cell, target = await _direct_admission_fixture(sessions, provider)
    shared = archive_row(
        9, {"value": 4}, data_type="steps", google_data_point_id=cell.google_data_point_id
    )
    await add_rows(sessions, shared)
    request = dated(provider=provider)
    await read(sessions, request)
    await _assert_direct_target(sessions, request, target, raw, available=True)
    await set_projection_quarantine(sessions, cell, True)
    await _assert_direct_target(sessions, request, target, raw, available=False)
    await set_projection_quarantine(sessions, cell, False)
    await _assert_direct_target(sessions, request, target, raw, available=True)
    await _assert_direct_target(
        sessions, dated(DAY - timedelta(days=1), provider=provider), target, raw, available=False
    )
    replacement = (
        direct_apple(2, raw.body | {"steps": 3}, key=raw.key)
        if provider == "apple"
        else direct_garmin(2, raw.kind, raw.key, raw.body | {"steps": 3})
    )
    await add_rows(sessions, replacement)
    await _assert_direct_target(sessions, request, target, raw, available=False)


@pytest.mark.parametrize("provider", ["apple", "garmin"])
async def test_direct_target_requires_native_type(sessions, provider):
    raw, _, target = await _direct_admission_fixture(sessions, provider)
    request = dated(provider=provider)
    await read(sessions, request)
    await _assert_direct_target(sessions, request, target, raw, available=True)
    wrong = target.model_copy(update={"data_type": "synthetic-other"})
    await _assert_direct_target(sessions, request, wrong, raw, available=False)


async def test_archive_apple_miscased_healthkit_prefix_is_no_dedicated_writer(sessions):
    """The HealthKit prefix is matched by case on every engine: ``hk…`` names no target.

    A mis-cased step record is not the dedicated writer of the steps cell at its own physical
    key, so a quarantined cell it shares with a Google record has one owner and withholds
    neither. The well-cased pair has two owners of a quarantined cell: both are withheld.
    """
    pairs = []
    for number, native in (
        (1, "HKQuantityTypeIdentifierStepCount"),
        (2, "hkQuantityTypeIdentifierStepCount"),
    ):
        raw = direct_apple(number, {"steps": 2}, type=native)
        physical = f"apple:{raw.channel}:{raw.kind}:{raw.key}"
        cell = Steps(
            google_data_point_id=physical,
            source_record_id=f"{raw.channel}:{raw.type}:{raw.key}",
            provider="APPLE",
            start_time=T0,
            end_time=T0,
            count=2,
        )
        shared = archive_row(
            30 + number, {"value": number}, data_type="steps", google_data_point_id=physical
        )
        await add_rows(sessions, raw, cell, shared)
        pairs.append((raw, cell, shared))
    ids = [(direct_witness("apple", raw), witness(shared)) for raw, _, shared in pairs]
    assert {row["evidence_id"] for row in await listing(sessions, dated())} == {
        *ids[0],
        *ids[1],
    }
    for _, cell, _ in pairs:
        await set_projection_quarantine(sessions, cell, True)
    (apple, google) = ids[1]
    rows = {row["evidence_id"]: row for row in await listing(sessions, dated())}
    assert set(rows) == {apple, google}
    assert rows[apple]["data_type"] == "hkQuantityTypeIdentifierStepCount"
    assert rows[apple]["projection_quarantined"] is False
    for provider, expected in (("apple", apple), ("google", google)):
        assert [
            row["evidence_id"] for row in await listing(sessions, dated(provider=provider))
        ] == [expected]


async def test_direct_only_flag_flip_stales_list_and_bytes(sessions):
    raw, cell, _ = await _direct_admission_fixture(sessions, "apple")
    await add_rows(
        sessions,
        direct_apple(2, {"steps": 60}, key="another", start_time=T0 + timedelta(hours=1)),
        archive_row(53, {"value": 3}),
        archive_row(54, {"value": 4}),
    )
    request = dated(provider="apple", limit=1)
    google = dated(provider="google", limit=1)
    pending = await read(sessions, request)
    other = await read(sessions, google)
    (descriptor,) = pending["records"]
    assert descriptor["evidence_id"] == direct_witness("apple", raw)
    assert descriptor["representation"] == "json_descriptor"
    assert descriptor["projection_quarantined"] is False
    await set_projection_quarantine(sessions, cell, True)
    (marked,) = (await read(sessions, request))["records"]
    assert marked["projection_quarantined"] is True
    assert marked["evidence_id"] == descriptor["evidence_id"]
    for cursor in (pending["next_cursor"], descriptor["payload"]["chunk_cursor"]):
        await assert_refusal(sessions, dict(request, cursor=cursor), "stale_cursor")
    resumed = await read(sessions, dict(google, cursor=other["next_cursor"]))
    assert len(resumed["records"]) == 1


def _v2_bodies(generate, old_bodies, **extra):
    """Version 2 is exactly the method identifiers: in each changed body the new token occurs as
    often as predicted, and putting the old one back gives the old digest."""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "bodies.json"
        actual = generate(**extra, HEALTHOS_GOLDEN_BODIES=str(path))
        bodies = json.loads(path.read_text())
    for key, old_body in old_bodies.items():
        old, new, count = V2_METHODS[key]
        text = bodies[key]
        assert hashlib.sha256(text.encode()).hexdigest() == actual["unmarked"][key]["body"]
        assert text.count(f'"{new}"') == count and f'"{old}"' not in text, (key, extra)
        reverted = text.replace(f'"{new}"', f'"{old}"')
        assert hashlib.sha256(reverted.encode()).hexdigest() == old_body, (key, extra)
    return actual


def test_archive_frozen_parent_wire():
    import os
    import subprocess
    import sys
    from pathlib import Path

    tests = Path(__file__).resolve().parent
    fixture = tests / "fixtures" / "archive_parent_wire.json"
    frozen = json.loads(fixture.read_text())
    env = os.environ | {
        "PYTHONHASHSEED": "0",
        "PYTHONPATH": os.pathsep.join(map(str, (tests.parent, tests))),
        "HEALTHOS_TEST_BACKEND": "sqlite",
    }
    script = [sys.executable, tests / "support" / "archive_wire_goldens.py", "-", fixture]

    # E1 site 23, delta version 1. The archived fixture keeps the raw-ID order.
    previous_intraday = frozen["unmarked"]["intraday"]
    chronological_intraday = previous_intraday | {
        "body": "8a9866b2a9bdfdd70a1868c94390f7d67d3f077c1546b677c0b68bea70515953",
        "frame": "55f1f316a66f95435e5896b8feaf1f79e0619264eadfe97b9686641dfd87bc13",
    }

    def generate(**extra):
        actual = json.loads(subprocess.check_output(script, env=env | extra))
        assert actual.keys() == frozen.keys()
        plain = extra.get("HEALTHOS_GOLDEN_SELECTION") == "plain"
        for family, historical in frozen.items():
            assert actual[family].keys() == historical.keys(), family
            changed = {key for key, frame in historical.items() if actual[family][key] != frame}
            expected_changes = (
                {"intraday"}
                | NARROWED_CURSORS.keys()
                | V2_METHODS.keys()
                | (set() if plain else KEYED_GOLDENS)
                if family == "unmarked"
                else set()
            )
            assert changed == expected_changes, (family, extra)
        assert actual["unmarked"]["intraday"] == chronological_intraday, extra
        return actual

    # E1 closing round: a default read narrowed to its own metric (spo2) no longer pays the
    # unrelated inputs, so only its opaque cursor snapshot component moves (query hash,
    # offset, page contents and receipt unchanged; body and frame follow the cursor).
    for key, (old, _) in NARROWED_CURSORS.items():
        assert {name: frozen["unmarked"][key][name] for name in old} == old, key
    expected_unmarked = (
        frozen["unmarked"]
        | {"intraday": chronological_intraday}
        | {key: frozen["unmarked"][key] | new for key, (_, new) in NARROWED_CURSORS.items()}
        | {key: frozen["unmarked"][key] | new for key, new in V2_FRAMES["plain"].items()}
    )
    expected_by_family = frozen | {"unmarked": expected_unmarked}

    # P07/P08 switched back (plain selection evidence and cursor snapshot): every frozen hash.
    actual = _v2_bodies(
        generate,
        {key: frozen["unmarked"][key]["body"] for key in V2_METHODS},
        HEALTHOS_GOLDEN_SELECTION="plain",
    )
    for family, expected in expected_by_family.items():
        assert actual[family].keys() == expected.keys(), family
        for key, frame in expected.items():
            assert actual[family][key] == frame, f"{family}/{key}"
    # As shipped, exactly the unmarked replies carrying selection evidence differ (keyed under
    # the generator's development key, so not pinnable as bytes); everything else is identical.
    keyed = generate()
    for family, expected in expected_by_family.items():
        assert keyed[family].keys() == expected.keys(), family
        changed = {key for key, frame in expected.items() if keyed[family][key] != frame}
        assert changed == (KEYED_GOLDENS if family == "unmarked" else set()), family
    # Round 14 (P12A11): the shipped coverage frame, keyed with a fixed invented test key, is
    # pinned as bytes; everything else in that run is as shipped.
    covered = generate(HEALTHOS_GOLDEN_COVERAGE_KEY="fixed")
    assert covered["unmarked"]["coverage"] == KEYED_COVERAGE_FRAME
    assert covered["unmarked"]["coverage"] != frozen["unmarked"]["coverage"]
    # Round 3: under a fixed invented test token the keyed selection frames are pinned exactly, byte
    # for byte (frame, body and receipt digests, cursors); every other frame stays the frozen one,
    # except coverage, whose source labels are keyed too (its bytes are pinned just above under
    # its own fixed key).
    pinned = json.loads((tests / "fixtures" / "archive_selection_keyed_wire.json").read_text())
    assert pinned.keys() == SELECTION_GOLDENS
    keyed_bodies = {key: pinned[key]["body"] for key in V2_METHODS}
    for key, (old, new) in KEYED_NARROWED_CURSORS.items():
        assert {name: pinned[key][name] for name in old} == old, key
        pinned[key] = pinned[key] | new
    for key, new in V2_FRAMES["fixed-token"].items():
        pinned[key] = pinned[key] | new
    fixed = _v2_bodies(generate, keyed_bodies, HEALTHOS_GOLDEN_SELECTION="fixed-token")
    # Before P: the daily frame had other digests; version 2 as above.
    previous = _v2_bodies(
        generate,
        {"daily": "f1746304d84cbba2188970ec411a99d6cc3bb43a9c1df657a2716abda0c09f8c"},
        HEALTHOS_GOLDEN_PRE_P="1",
        HEALTHOS_GOLDEN_SELECTION="fixed-token",
    )
    previous_digests = {
        "daily": (V2_FRAMES["pre-p"]["daily"]["body"], V2_FRAMES["pre-p"]["daily"]["frame"]),
        "sleep_selected": (
            "9e48deeca68997fd6b61cf1cac835d28fc9b4d641499dd37124303c97dd7fbea",
            "ba41404d8ce5e57f5f055e3b07dec44b51c146eecdd0a87a28be162597470837",
        ),
    }
    for case in SELECTION_GOLDENS:
        old, shipped = previous["unmarked"][case], fixed["unmarked"][case]
        assert old.keys() == shipped.keys()
        if case in previous_digests:
            assert (old["body"], old["frame"]) == previous_digests[case]
        assert {field for field in old if old[field] != shipped[field]} == (
            {"body", "frame"} if case in previous_digests else set()
        ), case
    for family, expected in expected_by_family.items():
        assert fixed[family].keys() == expected.keys(), family
        for key, frame in expected.items():
            if family == "unmarked" and key in KEYED_GOLDENS - SELECTION_GOLDENS:
                assert fixed[family][key] != frame, f"{family}/{key}"
                continue
            want = pinned[key] if family == "unmarked" and key in SELECTION_GOLDENS else frame
            assert fixed[family][key] == want, f"{family}/{key}"
        for key in SELECTION_GOLDENS if family == "unmarked" else ():
            assert pinned[key] != expected[key] and pinned[key] != keyed[family][key], key


# The four narrowed frames under the fixed invented token: only the keyed cursor
# snapshot component moves (E1 closing round and its bounded fix round, as NARROWED_CURSORS).
KEYED_NARROWED_CURSORS = {
    "analyze": (
        {
            "body": "8ca92656db4af1a7f793bb11294d12192f022e0f9ac54ba0261de68470ddbd1a",
            "frame": "4e4e2cd3bea7c583c7d4f773981d5cae8ac841eecccc939d8c02bddd86e67ce1",
        },
        {
            "body": "80de50a04248099ec4fe73af376fbbae457cc78b8d05eb335185f77c12a5edf9",
            "frame": "514cf57bce451278ec560f6231c77c66d4cee0cec8360a3a23972fcb6632f3e4",
            "cursor": "WyJpbnRlcnByZXRhdGlvbi8yIiwgIjNjNGY1MThhODI0ODMzZThiZWQ3NzljMzAxNTQ5MGQ1NDBh"
            "Y2M0NDY1N2UzYjljMmEyNTMzOTUxMTFhZDA0ZTQiLCAiOGM5NGFmNGE0MTU5MDk5NzkzYzU1MGI0"
            "ODYzYWI3M2Y1YjhkYTBlNGRjNDcyZjIzZDdiY2QyMmMwZmQ3MTUyNSIsIDFd",
        },
    ),
    "baseline": (
        {
            "body": "eb7f7db86ab871ef97e9f18191cc802134c7d5b3de9bf59caf09411df2c7ae91",
            "frame": "23fe3a506a77877c5e1e84b5d5a342eef0f10471d8c2aa98be19f1b6451c4326",
        },
        {
            "body": "99d8af984044c73ada97b07cf2361b1711ac36c91acb40d610ff986f475d6cbd",
            "frame": "258ca8cbf34faa1c311db8dfb2e084d0cd7661a29ed948bcfc07dde783411042",
            "cursor": "WyJpbnRlcnByZXRhdGlvbi8yIiwgIjQ0N2YzNjk4NTZhY2Y3NzMwN2U5MzhiNDFkNjQwNmM0ZDky"
            "MjAyYTFjNDNlN2Y5YTRiYjJmMDIwYjc2Y2YyOWIiLCAiOGM5NGFmNGE0MTU5MDk5NzkzYzU1MGI0"
            "ODYzYWI3M2Y1YjhkYTBlNGRjNDcyZjIzZDdiY2QyMmMwZmQ3MTUyNSIsIDFd",
        },
    ),
    "relationship": (
        {
            "body": "d921cf9a042aab40f73b5302f036e18023fed31d1dff0a127df776cc1874e1ae",
            "frame": "69116f0972797a78f0bd5f8f1c04de07213d66e90edd7c08ea925422a0b6ab21",
        },
        {
            "body": "cff7e5167674da6629aa5565e71902e79ee08e4035a44d26bdacf69cd9d1a8ff",
            "frame": "fe2043863b734e7847396582eaafe4032e749e64623ced3ddb98480852c1b28c",
            "cursor": "WyJpbnRlcnByZXRhdGlvbi8yIiwgIjM2MThhMGI2ZDMwZmFkOWM4ZjRlODIyODdlMTc2MzM5ZDc5"
            "MGNlMGVlMjViNWNiZmI5MzlkZWNjODc3MjhiMzQiLCAiZWVkMTk5ODE5MjUwYjQ3ZGY5MDlhNDY3"
            "MmNjMmJkNGZkNmYzNWFlYzZiZjk5ZTI4ZmE2NTA1YzY1NGNhMjg3MiIsIDFd",
        },
    ),
    "relationship_resume": (
        {
            "body": "779b56c3c2299ff7ecf546d2d28d59928edf631f572763b9799fd36fb455eee7",
            "frame": "547229d32564582a3804ad29b41918faf83300fbf4a3168526223f0f885837aa",
        },
        {
            "body": "da0da6a0b1c0d42784adcc2b802a012104a7ba5d6ba8f8808f96d7b42b9b051c",
            "frame": "998a3f579fdd43bb4ebf461105212c24c4f7030972a377ed6bd7befe64d76e23",
            "cursor": "WyJpbnRlcnByZXRhdGlvbi8yIiwgIjM2MThhMGI2ZDMwZmFkOWM4ZjRlODIyODdlMTc2MzM5ZDc5"
            "MGNlMGVlMjViNWNiZmI5MzlkZWNjODc3MjhiMzQiLCAiZWVkMTk5ODE5MjUwYjQ3ZGY5MDlhNDY3"
            "MmNjMmJkNGZkNmYzNWFlYzZiZjk5ZTI4ZmE2NTA1YzY1NGNhMjg3MiIsIDJd",
        },
    ),
}


# Unmarked golden replies that carry selection evidence or an interpretation cursor (P07/P08).
SELECTION_GOLDENS = {
    "daily",
    "analyze",
    "analyze_resume",
    "baseline",
    "baseline_resume",
    "relationship",
    "relationship_resume",
    "sleep_selected",
}
# P12a round 13: and the unmarked coverage reply, whose source labels are keyed.
KEYED_GOLDENS = SELECTION_GOLDENS | {"coverage"}
# E1 closing round (one publication gate): the default spo2 reads with a cursor are narrowed
# to their own metric; the unrelated inputs leave the signature read, so the opaque cursor
# snapshot (third component) moves; old -> new values, everything else in the frame as the
# fixed parent's. Bounded fix round (A4): the unrelated accounting each cursor binds now
# carries its day's revision, so the third component moved again (query hash, offset and
# page as before).
NARROWED_CURSORS = {
    "analyze": (
        {
            "body": "c05db154e594b665c7f0aa30e5c50ff7a18765f97c8ebf174cb62762b556fd36",
            "frame": "4cefe70da96d1c40d4a1d04734f0d155b040a8e6a531e5f08e9ad2a538eb1fb1",
        },
        {
            "body": "1cc21128c3b27cb43c7644398b603b9720519a74c69666e45c0a524db7cf3e2a",
            "cursor": "WyJpbnRlcnByZXRhdGlvbi8yIiwgIjNjNGY1MThhODI0ODMzZThiZWQ3NzljMzAxNTQ5MGQ1NDBh"
            "Y2M0NDY1N2UzYjljMmEyNTMzOTUxMTFhZDA0ZTQiLCAiZTgwYWRmNmVmOWRkYTMwYjE2OGIwYjgy"
            "NDRmMTRkZTM4NDU5YzJlNzdlZjYxMTM5NTNkZGY0MzI3MjJmNDk5NSIsIDFd",
            "frame": "917e1a8e22584d74af77f3df25d3effb234bd06752209419a43d642e401a00a2",
        },
    ),
    "baseline": (
        {
            "body": "d49093740c9fefde37b8d57bdeb1006a372ed88ecb893c78a203a204cbf97471",
            "frame": "bc31eb3277cdb7030bb69513dcf62de871e561a90b8ff3efffd1d3f424619eca",
        },
        {
            "body": "e13072cf56887cedb3ce3631d52fb959e8810bd1983a165eb2d1ff19f65a2a1f",
            "cursor": "WyJpbnRlcnByZXRhdGlvbi8yIiwgIjQ0N2YzNjk4NTZhY2Y3NzMwN2U5MzhiNDFkNjQwNmM0ZDky"
            "MjAyYTFjNDNlN2Y5YTRiYjJmMDIwYjc2Y2YyOWIiLCAiZTgwYWRmNmVmOWRkYTMwYjE2OGIwYjgy"
            "NDRmMTRkZTM4NDU5YzJlNzdlZjYxMTM5NTNkZGY0MzI3MjJmNDk5NSIsIDFd",
            "frame": "89d5a26e813225f28e6902ace3a95c93bb2021f2a27ffc467169362312f82394",
        },
    ),
    "relationship": (
        {
            "body": "7ef26ca1bfdcf199d7e84e4d120be13311f12ac706ab79636de31093de5e8845",
            "frame": "95aeb4b362d17d5bd467f7994c98561861d39ca4c8958872091a1bac60e0d3bf",
        },
        {
            "body": "98fe7721cf84019435e0dad6ca22130eca5360b03e6b265bcd81ca2547960cef",
            "cursor": "WyJpbnRlcnByZXRhdGlvbi8yIiwgIjM2MThhMGI2ZDMwZmFkOWM4ZjRlODIyODdlMTc2MzM5ZDc5"
            "MGNlMGVlMjViNWNiZmI5MzlkZWNjODc3MjhiMzQiLCAiMTQ4YWVkMTgyMjA4Y2VmNTMyZDI5MWRk"
            "M2Q5YzQ4ZDY5ZGU0OWJmZmM5NjBlZWQ0NDdjZTVmMzEyZDE2ZmJmNyIsIDFd",
            "frame": "0744e08b9bac9265a9860f46b4d776f2854ae20930100c142d6d43f2ed3f999d",
        },
    ),
    "relationship_resume": (
        {
            "body": "ea0cbedfe155534bc602c522dd8ff6d9782fac4e77e4b9fcce87c755421a65f2",
            "frame": "8982736b1f13a2c0a5eea707a329fac674cc4843b800d87ac7e80e98f174adc1",
        },
        {
            "body": "728fd2a8543f99aa659ce114a2c4d183f85cba7d9edfd59050e56b34107f8d64",
            "cursor": "WyJpbnRlcnByZXRhdGlvbi8yIiwgIjM2MThhMGI2ZDMwZmFkOWM4ZjRlODIyODdlMTc2MzM5ZDc5"
            "MGNlMGVlMjViNWNiZmI5MzlkZWNjODc3MjhiMzQiLCAiMTQ4YWVkMTgyMjA4Y2VmNTMyZDI5MWRk"
            "M2Q5YzQ4ZDY5ZGU0OWJmZmM5NjBlZWQ0NDdjZTVmMzEyZDE2ZmJmNyIsIDJd",
            "frame": "87ac1f9b6278bdcf8740c840e5e379ae9fe1e3e812fdf9ed0433d779fd184456",
        },
    ),
}
# Version 2 over E1's version 1, after the join (unit F: the canonical method
# source-daily/12 -> /14 and the selected method source-daily/13 -> /15): three more frames
# move in every pinned mode, by method identifiers only. The daily reply's card, result and
# three streams (five tokens /13 -> /15); the analyze and baseline resumptions' summary method
# (one token /12 -> /14). Their receipts, cursors and offsets are unchanged. The four narrowed
# frames carry F's part already. Each new body is checked against its old digest by
# putting the old tokens back (_v2_bodies). Values: the
# generator's output on the frozen join, one process per mode.
V2_METHODS = {
    "daily": ("source-daily/13", "source-daily/15", 5),
    "analyze_resume": ("source-daily/12", "source-daily/14", 1),
    "baseline_resume": ("source-daily/12", "source-daily/14", 1),
}
V2_FRAMES = {
    "plain": {
        "daily": {
            "body": "bf8e8bd2ca45577cb474ab1438aa936413b03bc1421c1a94e730477aca1f7ae0",
            "frame": "acf2d31b551d431ad03e834d05af8248e1d8de4fb32323723a8e7ab085ea9eac",
        },
        "analyze_resume": {
            "body": "c6d6f72bd0dc117f19db7369020dcf74dbd636b8f5f43b88bc514ce8957ba918",
            "frame": "3377bd4a708817ceb593ab9e396290001b7deab1518812f69e6deac84718e341",
        },
        "baseline_resume": {
            "body": "c5c18da0d66b59d4cdb5f54cb963a781426407c4ce00f9cc8be146bf08eb348a",
            "frame": "0a44775d30725b58992c0d34bafd78a0d18c356b2b15d89e399e4988a4ad22d0",
        },
    },
    "fixed-token": {
        "daily": {
            "body": "1d9d17576e53cf1b614c74a8b9c2ba3e6eb354b45f9ff07acf91f860b4a9cb29",
            "frame": "72c64dd5439df4ba0ab482c02e2038d588de4ab95f2deb97dca79a85cfc7207a",
        },
        "analyze_resume": {
            "body": "cd55e5d6fb78b432ea71a6c7ef5eddd350ce04ac4b7f220013464edd1d5e6b62",
            "frame": "8a9b8896f17f08503cb6b1cb31d728a7ed41e7b3115d8cb6962342c6f6fdb4b1",
        },
        "baseline_resume": {
            "body": "befd95b9a28cb5ee809cb4d085c510aacd85defd42f687bee8ce1edf14a09db3",
            "frame": "ed30cbd0a53b307b4aac55b777db830e3c23c2b0ca67c026f2dbb40377161173",
        },
    },
    "pre-p": {
        "daily": {
            "body": "c3564534be32c0c8a2e113df7d520b1053230ee1792be434984dd119970cfd69",
            "frame": "d8a8d5eed07facbc36ec099a85e765c10ed7d42f65d4529e8e76c8d6c9834168",
        },
    },
}
# Round 14: the unmarked coverage frame under the fixed test key of archive_wire_goldens.py.
KEYED_COVERAGE_FRAME = {
    "body": "9194893bf5ce430a4bfcf49ca783961166f3886c600d3e2e68983f12834c9b94",
    "cursor": None,
    "frame": "fd777849b794407e934e1396994b1a9a8d832ff589ab4ad22873b071ad2ce221",
    "offset": None,
    "receipt": "a44f3c799400882af3b2322d6177b7c910c41cfe648dad378768320cafd194c4",
    "success": True,
}


A = "route_canaryA.gpx"
B = "canaryB-event.gpx"
E = "canaryE-record.csv"
D = "canaryD-upper.gpx"
U = "ROUTE_CANARYA.GPX"
X = "canaryX-other.gpx"
XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_US">
 <ExportDate value="2026-12-01 10:00:00 +0100"/>
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="Synthetic Phone" unit="count"
   value="10" startDate="2026-12-01 08:00:00 +0100" endDate="2026-12-01 08:10:00 +0100">
  <MetadataEntry key="SyntheticNote" value="unrelated {X}"/>
  <FileReference path="/electrocardiograms/{E}"/>
  <SyntheticChild note="copy of {E}"/>
 </Record>
 <Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="30" durationUnit="min"
   sourceName="Synthetic Watch" startDate="2026-12-01 08:00:00 +0100"
   endDate="2026-12-01 08:30:00 +0100">
  <MetadataEntry key="SyntheticNote" value="see {A} later"/>
  <MetadataEntry key="SyntheticCase" value="{U}"/>
  <WorkoutEvent type="HKWorkoutEventTypeSegment" date="2026-12-01 08:05:00 +0100">
   <FileReference path="/workout-routes/{B}"/>
  </WorkoutEvent>
  <WorkoutStatistics type="HKQuantityTypeIdentifierHeartRate" startDate="2026-12-01 08:00:00 +0100"
    endDate="2026-12-01 08:30:00 +0100" average="140" unit="count/min"/>
  <WorkoutRoute sourceName="Synthetic Watch" creationDate="2026-12-01 08:31:00 +0100">
   <MetadataEntry key="HKMetadataKeySyncVersion" value="2"/>
   <FileReference path="/workout-routes/{A}"/>
  </WorkoutRoute>
  <SyntheticChild {A}="attribute-named-after-the-file" keep="kept"/>
  <FileReference Path="/workout-routes/{D}"/>
  <FileReference path="/workout-routes/{X}"/>
  <Padding value="{"p" * 70_000}"/>
 </Workout>
</HealthData>
""".encode()


async def test_archive_apple_reference_disclosure_boundaries(sessions, caplog):
    from app.apple.export_xml import ExportParser
    from app.services.providers.apple_archive import write_records

    parser = ExportParser()
    imported = parser.feed(XML) + parser.close()
    async with sessions.begin() as writer:
        await write_records(writer, imported)
        stored = {row.kind: row for row in await writer.scalars(select(AppleRawRecord))}
    caplog.clear()
    chat, browser, bridge = await started(sessions)
    request = dated(datetime(2026, 12, 1, tzinfo=UTC).date(), provider="apple")
    page, ok = await tool(chat, bridge, request)
    assert ok
    entries = {entry["apple_kind"]: entry for entry in page["records"]}
    quantity = entries["quantity"]
    assert quantity["representation"] == "filtered_json"
    assert quantity["payload_policy"] == "apple_file_references_omitted"
    assert quantity["evidence_id"] == protected_direct("apple", stored["quantity"])
    assert quantity["payload"]["metadata"] == {"SyntheticNote": f"unrelated {X}"}
    assert E not in repr(quantity["payload"])
    workout = entries["workout"]
    assert workout["evidence_id"] == protected_direct("apple", stored["workout"])
    assert workout["representation"] == "json_descriptor"
    assert workout["payload_policy"] == "apple_file_references_omitted"
    data = await read_chunks(sessions, request, workout, policy="apple_file_references_omitted")
    permitted = json.loads(data)
    assert permitted["metadata"] == {"SyntheticCase": U}
    assert {"tag": "FileReference", "Path": f"/workout-routes/{D}"} in permitted["children"]
    assert {"tag": "SyntheticChild", "keep": "kept"} in permitted["children"]
    assert "routes" not in permitted
    assert X.encode() not in data
    assert hashlib.sha256(canonical(permitted)).hexdigest() == workout["payload"]["content_sha256"]
    assert workout["payload"]["content_sha256"] != stored["workout"].body_sha256
    assert workout["payload"]["total_bytes"] == len(canonical(permitted))
    for omitted in (A, B, E):
        assert omitted.encode() not in data
        assert omitted not in repr(bridge.sent)
        assert omitted not in repr(receipts(browser))
        assert omitted not in caplog.text


async def test_archive_apple_conflict_refuses_inventory_before_pagination(sessions):
    safe = direct_apple(1, {"value": 7}, type="first-safe-type")
    conflict = direct_apple(
        2, {"routes": ["private/hidden.gpx"]}, type="last-hidden.gpx", kind="workout"
    )
    await add_rows(sessions, safe, conflict)
    for offset in (0, 1, 2):
        await assert_refusal(
            sessions,
            dict(INVENTORY, provider="apple", limit=1, offset=offset),
            "archive_record_unavailable",
        )
    chat, browser, bridge = await started(sessions)
    reply, ok = await tool(chat, bridge, dict(INVENTORY, provider="apple", limit=1))
    assert not ok and reply["code"] == "archive_record_unavailable"
    receipt = receipts(browser)[-1]["calls"][-1]
    assert receipt["by_provider"] == receipt["by_representation"] == {}
    assert receipt["counts"]["metadata_items"] == 0
    (group,) = (await read(sessions, dict(INVENTORY, provider="apple", data_type=safe.type)))[
        "streams"
    ]
    assert group["data_type"] == safe.type and group["count"] == 1


async def test_archive_resting_heart_rate_withholds_both_inputs(sessions):
    from garmin_records import daily_summary, heart_rate

    from app.models.health import RestingHeartRate

    await store_page(sessions, "daily-summaries", [daily_summary(DAY)], T0)
    await store_page(sessions, "heart-rate", [heart_rate(DAY)], T0)
    async with sessions.begin() as writer:
        await normalize_window(writer, DAY, DAY)
        # Without completion, both writer-compatible inputs are possible.
        cell = (await writer.scalars(select(RestingHeartRate))).one()
        rows = (await writer.scalars(select(GarminRawRecord))).all()
    request = dated(provider="garmin")
    for excluded in (False, True, False):
        await set_projection_quarantine(sessions, cell, excluded)
        streams = await listing(sessions, dict(INVENTORY, provider="garmin"), "streams")
        assert {r["data_type"]: r["count"] for r in streams} == (
            {} if excluded else {row.kind: 1 for row in rows}
        )
        for raw in rows:
            native = dict(request, data_type=raw.kind, type_match="native")
            entries = (
                await listing(sessions, native)
                if excluded
                else (await read(sessions, native))["records"]
            )
            assert [r["evidence_id"] for r in entries] == (
                [] if excluded else [protected_direct("garmin", raw)]
            )
            target = RecordOrder(
                provider="garmin", data_type=raw.kind, id=raw.id, start=None, source_day=DAY
            )
            plan = ArchivePlan.from_query(ArchiveQuery.model_validate(native))
            async with sessions() as reader:
                plan = await plan.with_ownership(reader)
                admitted = (
                    await reader.execute(plan.admitted(reader, target, raw.body_sha256))
                ).one_or_none()
                assert (admitted is None) is excluded
                if excluded:
                    with pytest.raises(ArchiveRefusal, match="^invalid_cursor$"):
                        await target_row(reader, plan, target)
                else:
                    assert (await target_row(reader, plan, target)).order == target


@pytest.mark.parametrize("form", ["full", "prefix", "digest"])
@pytest.mark.parametrize("version", ["", ":v2"])
@pytest.mark.parametrize("shared_first", [False, True])
async def test_archive_legacy_activity_quarantine_without_result(
    sessions, form, version, shared_first
):
    prefix = "example" * 9 + "-"
    full_id = prefix + "full"
    other_id = prefix + "peer"
    digest = "sha256:" + base64.urlsafe_b64encode(
        hashlib.sha256(full_id.encode()).digest()
    ).decode().rstrip("=")
    key_part = {"full": full_id, "prefix": prefix, "digest": digest}[form]
    physical = f"garmin:activities:{key_part}{version}"
    start = T0 + timedelta(hours=4)
    legacy, other = (
        direct_garmin(
            ident,
            "activities",
            prefix,
            activity(ident, DAY) | {"activityId": name, "startTimeGMT": utc(start)},
        )
        for ident, name in ((1, full_id), (2, other_id))
    )
    cell = ExerciseSession(
        google_data_point_id=physical,
        source_record_id=f"activities:{key_part}",
        provider=GARMIN,
        start_time=start,
        end_time=start + timedelta(hours=1),
        duration_seconds=3600,
    )
    shared = archive_row(9, {"value": 1}, data_type="exercise", google_data_point_id=physical)
    for group in (
        ((shared,), (legacy, other, cell)) if shared_first else ((legacy, other, cell), (shared,))
    ):
        await add_rows(sessions, *group)
    for enabled in (False, True, False):
        await set_projection_quarantine(sessions, cell, enabled)
        actual = {entry["evidence_id"] for entry in await listing(sessions, dated())}
        all_ids = {
            witness(shared),
            direct_witness("garmin", legacy),
            direct_witness("garmin", other),
        }
        denied = {witness(shared), direct_witness("garmin", legacy)}
        if form == "prefix":
            denied.add(direct_witness("garmin", other))
        assert actual == (all_ids - denied if enabled else all_ids), form


async def test_archive_refuses_pre_filter_garmin_byte_cursor(open_archive=None, postgres=None):
    from pathlib import Path

    from support import pg_backend
    from support.archive_wire_goldens import FROZEN_DATABASE_URL, garmin_policy_frames

    fixture = Path(__file__).parent / "fixtures" / "archive_parent_garmin_byte.json"
    frozen = json.loads(fixture.read_text())
    kwargs = {"open_archive": open_archive} if open_archive is not None else {}
    result = await garmin_policy_frames(frozen["cursor"], **kwargs)
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_ui_token=hashlib.sha256(b"synthetic Garmin policy frames").hexdigest(),
        database_url=FROZEN_DATABASE_URL,
    )
    descriptor_raw = direct_garmin(
        55, "steps", str(DAY), {"notes": "€" * 24_000, "ownerId": "invented-owner-for-cursor"}
    )
    inline_raw = direct_garmin(
        56, "stress", str(DAY), {"steps": 4, "ownerDisplayName": "invented-name"}
    )
    assert frozen["evidence_id"] == direct_witness("garmin", descriptor_raw)
    assert result["evidence_id"] == protected_direct("garmin", descriptor_raw, settings=settings)
    assert result["inline"]["evidence_id"] == protected_direct(
        "garmin", inline_raw, settings=settings
    )
    assert result["inline"]["payload"] == {"steps": 4}
    assert result["policy"] == ["garmin_account_fields_omitted"] * 3
    expected = canonical({"notes": "€" * 24_000})
    assert result["total"] == len(expected) < frozen["total"]
    assert result["digest"] == hashlib.sha256(expected).hexdigest() != frozen["digest"]
    # The frozen cursor was minted on SQLite, and its revision is the digest of that engine's
    # summary of the inputs: PostgreSQL refuses it before the byte projection is compared.
    postgres = pg_backend.BACKEND == "postgres" if postgres is None else postgres
    assert result["replay"] == ("stale_cursor" if postgres else "invalid_cursor")


async def test_archive_byte_cursor_witness_marker(sessions, monkeypatch):
    """Protected byte positions carry a marker; an unmarked one must fetch a new descriptor."""
    from app.core.config import get_settings
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records

    owner = "example.marker"
    monkeypatch.setattr(
        umay_plugin_records,
        "HOST_BINDINGS",
        umay_plugin_records.ArchiveBindings(
            quantities=frozenset({(owner, "delivery", "quantity")})
        ),
    )
    cipher = ArchiveCipher.from_settings(get_settings())
    clean = archive_row(97, {"series": "€" * 24_000})
    filtered = direct_garmin(98, "steps", str(DAY), {"notes": "€" * 24_000, "ownerId": "x-owner"})
    await add_rows(sessions, InstalledPlugin(id=owner, registry_identity="test"))
    await add_rows(
        sessions, clean, filtered, plugin_record(99, owner, {"samples": list(range(22_000))})
    )
    dev_fields = [
        "version",
        "query",
        "revision",
        "mode",
        "target",
        "payload_hash",
        "byte_version",
        "content_sha256",
        "total_bytes",
        "byte_offset",
    ]
    cases = (
        (dated(provider="google", data_type=EXTRA), False),
        (dated(provider="garmin"), True),
        (dated(provider="plugin", data_type="quantity"), True),
    )
    for request, protected in cases:
        (descriptor,) = (await read(sessions, request))["records"]
        assert descriptor["representation"] == "json_descriptor"
        cursor = descriptor["payload"]["chunk_cursor"]
        position = cipher.open(cursor)
        dumped = json.loads(position.model_dump_json())
        # A clean position keeps the earlier serialization field for field.
        assert list(dumped) == dev_fields + (["witness"] if protected else [])
        assert position.witness == ("protected/1" if protected else None)
        whole = await read_chunks(
            sessions,
            request,
            descriptor,
            policy=None
            if not protected or request["provider"] == "plugin"
            else "garmin_account_fields_omitted",
        )
        assert len(whole) == descriptor["payload"]["total_bytes"]
        # The same position without (or with a forged) marker: a fresh descriptor is needed.
        flipped = cipher.seal(
            position.model_copy(update={"witness": None if protected else "protected/1"})
        )
        await assert_refusal(sessions, dict(request, cursor=flipped), "stale_cursor")


async def test_archive_apple_large_dictionary_matches_long_prefixes(sessions):
    prefix = "literal+[]é" * 48
    references = [f"{prefix}-{i}-trail" for i in range(24)]
    values = [f"{prefix}{references[21]}", references[22].upper(), 7]
    permitted = {"samples": [references[22].upper(), 7], "same_text": "original"}
    body = {"routes": references, "samples": values, "same_text": "original"}
    row = direct_apple(1, body, type="synthetic-large-dictionary", kind="workout")
    await add_rows(sessions, row)
    page = await read(sessions, dated(provider="apple"))
    (entry,) = from_page(
        page,
        "records",
        policies={protected_direct("apple", row): "apple_file_references_omitted"},
    )
    assert entry["representation"] == "filtered_json"
    assert entry["payload"] == permitted


def _read_sql(sessions, statements):
    from contextlib import contextmanager

    @contextmanager
    def capture():
        engine = sessions.kw["bind"].sync_engine

        def observe(_conn, _cursor, sql, parameters, _context, _many):
            if sql.lstrip().upper().startswith(("SELECT", "WITH")):
                statements.append((sql, len(parameters), len(sql.encode("utf-8"))))

        event.listen(engine, "before_cursor_execute", observe)
        try:
            yield
        finally:
            event.remove(engine, "before_cursor_execute", observe)

    return capture()


def _has_discovery(statements):
    return sum("archive_quarantine_discovery" in sql for sql, _, _ in statements)


async def test_archive_ownership_branch_shape(sessions):
    statements = []
    with _read_sql(sessions, statements):
        await read(sessions, dated(provider="google", data_type=EXTRA))
    assert _has_discovery(statements) == 1
    assert len(statements) == 3
    assert not any(
        name in sql
        for sql, _, _ in statements
        for name in ("apple_raw_records", "garmin_raw_records", "p11_plugin_winners")
    )
    for provider, kind in (("manual", "height"), ("demo", "weight"), ("plugin", "quantity")):
        statements.clear()
        with _read_sql(sessions, statements):
            await read(sessions, dated(provider=provider, data_type=kind))
        assert not any(
            name in sql
            for sql, _, _ in statements
            for name in ("apple_raw_records", "garmin_raw_records")
        )
        if provider == "manual":
            assert _has_discovery(statements) == 0

    async def probe(request, expected):
        statements.clear()
        with _read_sql(sessions, statements):
            page = await read(sessions, request)
        assert _has_discovery(statements) == 1
        assert len(statements) == expected
        assert not any(
            alias in sql
            for sql, _, _ in statements
            for alias in ("apple_raw_records", "garmin_raw_records", "p11_plugin_winners")
        )
        return page

    request = dated(provider="google", data_type=EXTRA, limit=1)
    await add_rows(
        sessions,
        archive_row(1, {"payload": "€" * 24_000}),
        archive_row(2, {"payload": "a" * 34_000}),
        archive_row(3, {"payload": "b" * 34_000}),
    )
    for first, last in ((4, 9), (9, 65)):
        await add_rows(sessions, *(archive_row(i, {"value": i}) for i in range(first, last)))
        page = await probe(request, 4)
        (descriptor,) = page["records"]
        assert descriptor["representation"] == "json_descriptor"
        chunk = await probe(dict(request, cursor=descriptor["payload"]["chunk_cursor"]), 4)
        assert chunk["records"][0]["representation"] == "json_chunk"
        resumed = await probe(dict(request, cursor=page["next_cursor"]), 5)
        assert resumed["records"][0]["evidence_id"].startswith(f"raw.google.{UUID(int=2)}.")
        spill = await probe(dict(request, offset=1, limit=2), 5)
        assert spill["records"] == resumed["records"] and spill["next_cursor"]


async def test_archive_ownership_carrier_limits(sessions):
    from app.db.archive_ownership import ArchiveOwnershipOverflow, _Encoder

    exact_rows = _Encoder()
    for i in range(1024):
        exact_rows.add((i,))
    with pytest.raises(ArchiveOwnershipOverflow):
        exact_rows.add((1024,))
    assert exact_rows.finish().count == 1024

    payload = "€" * 21840 + "x" * 6
    exact_bytes = _Encoder()
    exact_bytes.add((payload,))
    assert len(exact_bytes.finish().encoded) == 65_536
    with pytest.raises(ArchiveOwnershipOverflow):
        _Encoder().add((payload + "x",))

    cells = [
        Steps(
            google_data_point_id=f"synthetic/{number}",
            start_time=T0,
            end_time=T0,
            count=1,
            is_quarantined=True,
        )
        for number in range(1, 1026)
    ]
    await add_rows(
        sessions,
        *(archive_row(i, {"value": i}, data_type="steps") for i in range(1, 1025)),
        *cells,
    )
    request = dated(provider="google", data_type="steps")
    assert (await read(sessions, request))["records"] == []
    assert (await read(sessions, dated(provider="google", data_type=EXTRA)))["records"] == []


def _observe_transports(monkeypatch):
    from app.db import archive_ownership
    from app.services.umay import archive_rows

    probes, outcomes = [], []
    discover = archive_rows.discover_archive_facts
    certify = archive_ownership._certified_revision

    async def observe(*args, **kwargs):
        found = await discover(*args, **kwargs)
        probes.append(found)
        return found

    def summary(header, exported):
        outcomes.append((int(header[2]), int(header[3]), bool(header[4]), exported.count))
        return certify(header, exported)

    monkeypatch.setattr(archive_rows, "discover_archive_facts", observe)
    monkeypatch.setattr(archive_ownership, "_certified_revision", summary)
    return probes, outcomes


async def _assert_shared_target_withheld(sessions, request, raw):
    target = RecordOrder(provider="google", data_type=raw.data_type, id=raw.id, start=T0)
    async with sessions() as reader:
        plan = await ArchivePlan.from_query(ArchiveQuery.model_validate(request)).with_ownership(
            reader
        )
        assert await reader.scalar(plan.admitted(reader, target, raw.payload_hash)) is None
        with pytest.raises(ArchiveRefusal, match="^invalid_cursor$"):
            await target_row(reader, plan, target)


@pytest.mark.parametrize(("size", "count_cap"), [(8, 8), (9, 8), (1024, 1024), (1025, 1024)])
async def test_archive_cell_overflow_preserves_last_claim(sessions, monkeypatch, size, count_cap):
    from app.db import archive_ownership

    if count_cap < 1024:
        monkeypatch.setattr(archive_ownership, "FACT_LIMIT", count_cap)
    clean, _ = await _seed_cell_window(sessions, size)
    probes, outcomes = _observe_transports(monkeypatch)
    request = dated(provider="google", data_type="steps")
    page = await read(sessions, request)
    assert [row["evidence_id"] for row in from_page(page, "records")] == [
        witness(raw) for raw in clean
    ]
    assert probes[0].probe_count == size
    assert (probes[0].facts is not None) == (size == count_cap == 8)
    if size == count_cap == 8:
        assert len(probes[0].facts.encoded) < 65_536
        assert outcomes[0][2:] == (True, 8)
    else:
        assert outcomes == []
    await _assert_shared_target_withheld(
        sessions, request, archive_row(size, {"value": size}, data_type="steps")
    )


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
async def test_archive_disposition_overflow_preserves_last_owner(
    sessions, monkeypatch, size, count_cap, mixed
):
    from app.db import archive_ownership

    if count_cap < 1024:
        monkeypatch.setattr(archive_ownership, "FACT_LIMIT", count_cap)
    shared_key = "synthetic/disposition"
    flagged = [
        archive_row(
            i, {"value": i}, data_type=f"synthetic-kind-{i}", google_data_point_id=shared_key
        )
        for i in range(1, size + 1)
    ]
    large = archive_row(8001, {"series": "é" * 36_000})
    clean = archive_row(8002, {"value": 2}, source_start_time=T0 + timedelta(hours=1))
    sibling = archive_row(
        8003,
        {},
        data_type=FIT_FILE.name,
        google_data_point_id=shared_key,
        source_start_time=T0 - timedelta(days=40),
    )
    await add_rows(
        sessions,
        *flagged,
        large,
        clean,
        sibling,
        Steps(
            google_data_point_id=shared_key,
            start_time=T0,
            end_time=T0,
            count=1,
            is_quarantined=True,
        ),
    )
    probes, outcomes = _observe_transports(monkeypatch)
    if mixed:
        apple, cell, _ = await _direct_admission_fixture(sessions, "apple")
        await set_projection_quarantine(sessions, cell, True)
        result = await read(sessions, dated())
        rows = {row["evidence_id"]: row for row in from_page(result, "records")}
        direct_ref = direct_witness("apple", apple)
        assert set(rows) == {witness(large), witness(clean), direct_ref}
        assert rows[direct_ref]["projection_quarantined"] is True
        compact_direct = _physical_cell_bytes([{"a": "apple", "b": str(apple.id), "c": 0}])
        assert probes[0].facts.count == 2
        assert outcomes[0] == (
            size + 1,
            64 * size + len(compact_direct),
            size == 1023,
            1024 if size == 1023 else 0,
        )
        return
    request = dated(provider="google", limit=1)
    first = await read(sessions, request)
    (descriptor,) = from_page(first, "records")
    assert descriptor["evidence_id"] == witness(large)
    complete = size <= count_cap and 64 * size + 1 <= 65_536
    assert probes[0].facts.count == 1
    assert outcomes[0] == (size, 64 * size + 1, complete, size if complete else 0)
    following = await read(sessions, dict(request, cursor=first["next_cursor"]))
    assert [row["evidence_id"] for row in following["records"]] == [witness(clean)]
    assert following["next_cursor"] is None
    assert await read_chunks(sessions, request, descriptor) == canonical(large.raw_json)
    for raw in (flagged[0], flagged[-1]):
        await _assert_shared_target_withheld(sessions, request, raw)


def _physical_cell_oracle(size, *, prefix='invented/é/"'):
    return [
        dict(
            zip(
                "abcdefghij",
                (str(UUID(int=50_000 + i)), f"{prefix}{i}", "steps", 0, None, "GOOGLE", 0, 0, 0, 1),
                strict=True,
            )
        )
        for i in range(size)
    ]


def _physical_cell_bytes(rows):
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


@pytest.mark.parametrize("target_bytes", [65_535, 65_536, 65_537, 128])
async def test_archive_carrier_uuid_bytes_match_oracle(sessions, monkeypatch, target_bytes):
    from app.db import archive_ownership

    oversized_field = target_bytes == 128
    if oversized_field:
        monkeypatch.setattr(archive_ownership, "BYTE_LIMIT", target_bytes)
        oracle = _physical_cell_oracle(1, prefix="é" * 70)
    else:
        oracle = _physical_cell_oracle(320)
        spaces, remainder = divmod(target_bytes - len(_physical_cell_bytes(oracle)), len(oracle))
        for index, row in enumerate(oracle):
            row["b"] += "x" * (spaces + (index < remainder))
        assert len(_physical_cell_bytes(oracle)) == target_bytes
    flagged = [
        archive_row(i, {"value": i}, data_type="steps", google_data_point_id=row["b"])
        for i, row in enumerate(oracle, 1)
    ]
    anchor = archive_row(8501, {"value": 0}, data_type="steps")
    await add_rows(
        sessions,
        *flagged,
        anchor,
        *(
            Steps(
                id=UUID(row["a"]),
                google_data_point_id=row["b"],
                start_time=T0,
                end_time=T0,
                count=1,
                is_quarantined=True,
            )
            for row in oracle
        ),
    )
    probes, _ = _observe_transports(monkeypatch)
    request = dated(provider="google", data_type="steps")
    page = await read(sessions, request)
    assert [item["evidence_id"] for item in page["records"]] == [witness(anchor)]
    assert probes[0].probe_count == len(oracle)
    facts = probes[0].facts
    if oversized_field or target_bytes > 65_536:
        assert facts is None
    else:
        assert len(facts.encoded) == target_bytes
        actual = sorted(json.loads(facts.encoded), key=lambda row: row["a"])
        assert _physical_cell_bytes(actual) == _physical_cell_bytes(oracle)
    await _assert_shared_target_withheld(sessions, request, flagged[-1])


@pytest.mark.parametrize("fixture", [300, 600, "history", "marked", "deleted"])
async def test_archive_quarantine_base_served_cases(sessions, monkeypatch, fixture):
    from app.services.umay import archive_rows

    discoveries = []
    discover = archive_rows.discover_archive_facts

    async def observe(*args, **kwargs):
        found = await discover(*args, **kwargs)
        discoveries.append((found.probe_count, found.facts is None))
        return found

    monkeypatch.setattr(archive_rows, "discover_archive_facts", observe)
    if isinstance(fixture, int):
        clean, extra = await _seed_cell_window(sessions, fixture)
        expected = {("google", "steps"): 5, ("google", EXTRA): 1}
    else:
        clean, historical = await _seed_cell_history(sessions, fixture)
        extra, expected = [], {("google", "steps"): 3}
    for filters in ({}, {"provider": "google"}):
        result = await read(sessions, INVENTORY | filters)
        rows = from_page(result, "streams")
        assert {(row["provider"], row["data_type"]): row["count"] for row in rows} == expected
        assert result["next_cursor"] is result["next_offset"] is None
        if fixture in ("marked", "deleted"):
            assert discoveries[-1] == (0, False)
        if fixture in (600, "history"):
            assert discoveries[-1][1]
    for query, records in (
        (dated(provider="google", data_type="steps", limit=200), clean),
        (dated(provider="google", data_type=EXTRA), extra),
        (dated(limit=200), clean + extra),
    ):
        page = await read(sessions, query)
        assert {row["evidence_id"] for row in from_page(page, "records")} == {
            witness(raw) for raw in records
        }
        assert page["next_cursor"] is page["next_offset"] is None
    if isinstance(fixture, str):
        assert (await read(sessions, dict(INVENTORY, data_type="steps")))["streams"][0][
            "count"
        ] == 3
        old = dated(
            (historical + timedelta(days=1)).date(),
            end_date=str((historical + timedelta(days=31)).date()),
            provider="google",
            data_type="total-calories",
        )
        assert (await read(sessions, old))["records"] == []
        week = dated(DAY - timedelta(days=6), end_date=str(DAY))
        assert [row["evidence_id"] for row in (await read(sessions, week))["records"]] == [
            witness(raw) for raw in clean
        ]


async def _seed_cell_window(sessions, size):
    flagged = [archive_row(i, {"value": i}, data_type="steps") for i in range(1, size + 1)]
    clean = [archive_row(i, {"value": i}, data_type="steps") for i in range(5001, 5006)]
    extra = [archive_row(9001, {"other": 1})]
    await add_rows(
        sessions,
        *flagged,
        *clean,
        *extra,
        *(
            Steps(
                google_data_point_id=raw.google_data_point_id,
                start_time=T0,
                end_time=T0,
                count=1,
                is_quarantined=True,
            )
            for raw in flagged
        ),
    )
    return clean, extra


async def _seed_cell_history(sessions, fixture):
    historical = T0 - timedelta(days=1200)
    flagged = [
        archive_row(
            i,
            {"value": i},
            data_type="total-calories",
            source_start_time=historical + timedelta(days=i),
            is_quarantined=fixture == "marked",
            source_deleted_at=T0 if fixture == "deleted" else None,
        )
        for i in range(1, 1101)
    ]
    clean = [archive_row(i, {"value": i}, data_type="steps") for i in range(6001, 6004)]
    await add_rows(
        sessions,
        *flagged,
        *clean,
        *(
            EnergyExpenditure(
                google_data_point_id=raw.google_data_point_id,
                start_time=raw.source_start_time,
                end_time=raw.source_start_time,
                kcal=1,
                is_quarantined=True,
            )
            for raw in flagged
        ),
    )
    return clean, historical


async def test_archive_ownership_paths_have_identical_wire(sessions):
    import itertools
    from dataclasses import replace
    from types import SimpleNamespace

    import time_machine
    from support.archive_wire_goldens import probe

    from app.services.umay import archive_cursor, archive_rows, codex_health

    retained = archive_row(51, {"series": "€" * 24_000})
    clean = archive_row(52, {"steps": 84}, source_start_time=T0 + timedelta(hours=1))
    old, holder = await hold_steps(sessions)
    apple, cell, _ = await _direct_admission_fixture(sessions, "apple")
    await set_projection_quarantine(sessions, cell, True)
    await add_rows(sessions, retained, clean)
    discover = archive_rows.discover_archive_facts

    async def inline(*args, **kwargs):
        found = await discover(*args, **kwargs)
        return replace(found, facts=None)

    async def compare(request):
        settings = evidence_settings(b"synthetic carrier comparison")
        results = []
        for strategy in (discover, inline):
            counter = itertools.count()
            fake_os = SimpleNamespace(
                urandom=lambda n, counter=counter: next(counter).to_bytes(n, "big"),
                getpid=archive_cursor.os.getpid,
            )
            with (
                time_machine.travel(T0, tick=False),
                patch.object(codex_health, "get_settings", lambda: settings),
                patch.object(archive_cursor, "os", fake_os),
                patch.object(archive_rows, "discover_archive_facts", strategy),
            ):
                page, hashes = await probe(sessions, request)
                assert hashes["success"] == ("code" not in page)
                results.append((wire(page), hashes))
        assert results[0] == results[1]
        return json.loads(results[0][0])

    empty = await compare(dated(provider="google", data_type="synthetic-empty"))
    assert empty["records"] == []
    page = await compare(dated())
    by_id = {row["evidence_id"]: row for row in page["records"]}
    assert set(by_id) == {
        witness(retained),
        witness(clean),
        witness(holder),
        direct_witness("apple", apple),
    }
    assert by_id[direct_witness("apple", apple)]["projection_quarantined"] is True
    request = dated(provider="google", data_type=EXTRA, limit=1)
    first = await compare(request)
    resumed = await compare(request | {"cursor": first["next_cursor"]})
    assert [row["evidence_id"] for row in resumed["records"]] == [witness(clean)]
    (descriptor,) = first["records"]
    cursor = descriptor["payload"]["chunk_cursor"]
    expected = canonical(retained.raw_json)
    for offset in range(0, len(expected), CHUNK):
        (chunk,) = (await compare(request | {"cursor": cursor}))["records"]
        piece = chunk["payload"]
        assert piece["record_id"] == chunk["evidence_id"] == witness(retained)
        assert piece["byte_offset"] == offset and piece["total_bytes"] == len(expected)
        assert piece["content_sha256"] == hashlib.sha256(expected).hexdigest()
        assert (
            base64.b64decode(piece["chunk_base64"], validate=True)
            == expected[offset : offset + CHUNK]
        )
        cursor = piece["chunk_cursor"]
    assert cursor is None
    await set_projection_quarantine(sessions, cell, False)
    async with sessions.begin() as writer:
        (await writer.get(RawHealthData, holder.id)).source_deleted_at = T0
    current = await compare(dated(data_type="steps"))
    assert witness(old) in {row["evidence_id"] for row in current["records"]}
    result = await compare(request | {"cursor": descriptor["payload"]["chunk_cursor"]})
    assert result["records"][0]["evidence_id"] == witness(retained)


class _OwnershipStrategies:
    """Run every read under the carrier and both complete-SQL strategies; compare wire bytes.

    The two SQL strategies replace a carrier at the existing planner boundary: the cell
    strategy discards the discovery export (complete SQL C and D in every consuming statement),
    the owner strategy discards the certified disposition export (bound C, complete SQL D)."""

    def __init__(self, monkeypatch, *, owners=True):
        from app.services.umay import archive_cursor, archive_rows

        # Settle the process's tokenless key material before nonces become deterministic.
        archive_cursor._development_material(archive_cursor.os.getpid())
        self.rows = archive_rows
        self.discover = archive_rows.discover_archive_facts
        self.finish = archive_rows.finish_archive_revision
        self.names = ("carrier", "cells", "owners") if owners else ("carrier", "cells")
        self.switched = Counter()
        self.reads = 0
        self.mode = "carrier"
        monkeypatch.setattr(archive_rows, "discover_archive_facts", self._discover)
        monkeypatch.setattr(archive_rows, "finish_archive_revision", self._finish)
        monkeypatch.setitem(globals(), "read", self.read)
        for name in ("_assert_direct_target", "_assert_shared_target_withheld"):
            monkeypatch.setitem(globals(), name, self._each_mode(globals()[name]))

    def _each_mode(self, check):
        async def run(*args, **kwargs):
            for mode in self.names:
                self.mode = mode
                try:
                    await check(*args, **kwargs)
                finally:
                    self.mode = "carrier"
            self.reads += 1

        return run

    async def _discover(self, *args, **kwargs):
        found = await self.discover(*args, **kwargs)
        if self.mode != "cells":
            return found
        self.switched["cells"] += 1
        return replace_dataclass(found, facts=None)

    async def _finish(self, *args, **kwargs):
        revision, exported = await self.finish(*args, **kwargs)
        if self.mode != "owners":
            return revision, exported
        self.switched["owners"] += 1
        return revision, None

    async def read(self, sessions, request):
        import itertools
        from types import SimpleNamespace

        import time_machine

        from app.services.umay import archive_cursor

        now = datetime.now(UTC)
        replies = []
        for mode in self.names:
            counter = itertools.count()
            fake_os = SimpleNamespace(
                urandom=lambda n, counter=counter: next(counter).to_bytes(n, "big"),
                getpid=archive_cursor.os.getpid,
            )
            self.mode = mode
            try:
                with (
                    time_machine.travel(now, tick=False),
                    patch.object(archive_cursor, "os", fake_os),
                ):
                    replies.append(wire(await read_health(sessions, request)))
            finally:
                self.mode = "carrier"
        for mode, reply in zip(self.names[1:], replies[1:], strict=True):
            assert reply == replies[0], (mode, _first_difference(replies[0], reply))
        self.reads += 1
        result = json.loads(replies[0])
        assert len(replies[0]) <= PAGE
        return result


def replace_dataclass(value, **changes):
    from dataclasses import replace

    return replace(value, **changes)


def _first_difference(left: bytes, right: bytes):
    def walk(a, b, path):
        if type(a) is not type(b):
            return path
        if isinstance(a, dict):
            for key in sorted(set(a) | set(b)):
                if key not in a or key not in b:
                    return [*path, key]
                found = walk(a[key], b[key], [*path, key])
                if found is not None:
                    return found
            return None
        if isinstance(a, list):
            if len(a) != len(b):
                return [*path, "len"]
            for index, (x, y) in enumerate(zip(a, b, strict=True)):
                found = walk(x, y, [*path, index])
                if found is not None:
                    return found
            return None
        return None if a == b else path

    return walk(json.loads(left), json.loads(right), [])


async def _moved_garmin_writer(sessions):
    historical = DAY - timedelta(days=40)
    await store_page(sessions, "activities", [activity(37, historical)], T0)
    async with sessions.begin() as writer:
        await normalize_window(writer, historical, historical)
        (old,) = (await writer.scalars(select(ExerciseSession))).all()
        old.is_quarantined = True
    await store_page(sessions, "activities", [activity(37, DAY)], T0 + timedelta(seconds=1))
    await add_rows(sessions, archive_row(500, {"large": "€" * 24_000}))
    request = dated(DAY - timedelta(days=30), end_date=str(DAY))
    page = await read(sessions, request)
    descriptor, moved = page["records"]
    assert moved["projection_quarantined"] is True
    assert await read_chunks(sessions, request, descriptor) == canonical({"large": "€" * 24_000})
    (garmin,) = (await read(sessions, dated(provider="garmin")))["records"]
    assert garmin["projection_quarantined"] is True
    first = await read(sessions, dict(request, limit=1))
    await set_projection_quarantine(sessions, old, False)
    await assert_refusal(
        sessions, dict(request, limit=1, cursor=first["next_cursor"]), "stale_cursor"
    )
    (garmin,) = (await read(sessions, dated(provider="garmin")))["records"]
    assert garmin["projection_quarantined"] is False


async def _withheld_targets(sessions, _monkeypatch):
    await test_direct_admission_rechecks_withheld_target(sessions, "garmin")
    raw, cell, target = await _direct_admission_fixture(sessions, "apple")
    await set_projection_quarantine(sessions, cell, True)
    await _assert_direct_target(sessions, dated(provider="apple"), target, raw, available=True)
    flagged = archive_row(
        21, {"value": 1}, data_type="steps", google_data_point_id=cell.google_data_point_id
    )
    await add_rows(sessions, flagged)
    await _assert_direct_target(sessions, dated(provider="apple"), target, raw, available=False)
    await _assert_shared_target_withheld(sessions, dated(provider="google"), flagged)


async def _held_steps(sessions):
    old, holder = await hold_steps(sessions)
    await add_rows(sessions, archive_row(31, {"anchor": 1}))
    request = dated()
    rows = {row["evidence_id"] for row in await listing(sessions, request)}
    assert witness(holder) in rows and witness(old) not in rows
    first = await read(sessions, dict(request, limit=1))
    async with sessions.begin() as writer:
        (await writer.get(RawHealthData, holder.id)).source_deleted_at = T0
    await assert_refusal(
        sessions, dict(request, limit=1, cursor=first["next_cursor"]), "stale_cursor"
    )
    rows = {row["evidence_id"] for row in await listing(sessions, request)}
    assert witness(old) in rows


async def _all_families(sessions):
    """Every optional store present: the presence probe pays with a paired revision."""
    from app.models.plugins import InstalledPlugin

    raw, cell, _ = await _direct_admission_fixture(sessions, "garmin")
    await add_rows(sessions, InstalledPlugin(id="example.every", registry_identity="test"))
    await add_rows(
        sessions,
        direct_apple(71, {"steps": 7}),
        plugin_record(72, "example.every", {"value": 7}),
        archive_row(73, {"value": 7}, data_type="steps"),
    )
    await set_projection_quarantine(sessions, cell, True)
    await listing(sessions, dated())
    await listing(sessions, INVENTORY, "streams")
    (flagged,) = (await read(sessions, dated(provider="garmin")))["records"]
    assert flagged["projection_quarantined"] is True
    first = await read(sessions, dated(limit=1))
    await set_projection_quarantine(sessions, cell, False)
    await assert_refusal(sessions, dated(limit=1, cursor=first["next_cursor"]), "stale_cursor")


async def _recorded_heart(sessions):
    """A Garmin heart set recorded an unprefixed sample key that a Google raw also uses."""
    from app.models.garmin import GarminHeartMember, GarminHeartSet

    other = DAY - timedelta(days=1)
    pulse = direct_garmin(201, "heart-rate", str(DAY), {"heartRateValues": [[1, 60]]})
    day_b = direct_garmin(202, "steps", str(other), {"steps": 9})
    shared = archive_row(
        203, {"value": 60}, data_type="heart-rate", google_data_point_id="old-pulse"
    )
    anchor = archive_row(204, {"value": 61}, data_type="heart-rate")
    await add_rows(sessions, pulse, day_b, shared, anchor)
    await add_rows(
        sessions,
        GarminHeartSet(
            id=7001,
            source_record_id=f"heart-rate:{DAY}",
            raw_record_id=pulse.id,
            members_sha256="0" * 64,
        ),
        HeartRate(
            google_data_point_id="old-pulse",
            provider=GOOGLE,
            timestamp=T0,
            bpm=60,
            is_quarantined=True,
        ),
        Steps(
            google_data_point_id=f"garmin:steps:{other}:v2",
            source_record_id=f"steps:{other}",
            provider=GARMIN,
            start_time=T0,
            end_time=T0,
            count=9,
            is_quarantined=True,
        ),
    )
    await add_rows(sessions, GarminHeartMember(set_id=7001, sample_key="old-pulse"))
    week = dated(other, end_date=str(DAY))
    listed = {row["evidence_id"]: row for row in await listing(sessions, week)}
    # The recorded writer and the shared raw both claim the cell: both are withheld.
    assert protected_direct("garmin", pulse) not in listed and witness(shared) not in listed
    assert direct_witness("garmin", pulse) not in listed and witness(anchor) in listed
    assert listed[direct_witness("garmin", day_b)]["projection_quarantined"] is True
    streams = await listing(sessions, INVENTORY, "streams")
    assert ("garmin", "heart-rate") not in {(r["provider"], r["data_type"]) for r in streams}
    for request in (dated(provider="garmin"), dated(provider="garmin", data_type="heart-rate")):
        assert await listing(sessions, request) == []
    target = RecordOrder(
        provider="garmin", data_type="heart-rate", start=None, source_day=DAY, id=pulse.id
    )
    await _assert_direct_target(sessions, dated(provider="garmin"), target, pulse, available=False)
    first = await read(sessions, dict(week, limit=1))
    async with sessions.begin() as writer:
        (cell,) = (
            await writer.scalars(
                select(HeartRate).where(HeartRate.google_data_point_id == "old-pulse")
            )
        ).all()
        cell.is_quarantined = False
    await assert_refusal(sessions, dict(week, limit=1, cursor=first["next_cursor"]), "stale_cursor")
    assert direct_witness("garmin", pulse) in {
        row["evidence_id"] for row in await listing(sessions, dated(provider="garmin"))
    }


async def _recorded_heart_other_type(sessions):
    """The recorded heart key is shared with a live Google raw of an incompatible type."""
    from app.models.garmin import GarminHeartMember, GarminHeartSet

    pulse = direct_garmin(211, "heart-rate", str(DAY), {"heartRateValues": [[1, 62]]})
    shared = archive_row(213, {"value": 62}, data_type="steps", google_data_point_id="old-pulse")
    anchor = archive_row(214, {"value": 63}, data_type="steps")
    await add_rows(sessions, pulse, shared, anchor)
    await add_rows(
        sessions,
        GarminHeartSet(
            id=7011,
            source_record_id=f"heart-rate:{DAY}",
            raw_record_id=pulse.id,
            members_sha256="1" * 64,
        ),
        HeartRate(
            google_data_point_id="old-pulse",
            provider=GOOGLE,
            timestamp=T0,
            bpm=62,
            is_quarantined=True,
        ),
    )
    await add_rows(sessions, GarminHeartMember(set_id=7011, sample_key="old-pulse"))
    # Narrow and wide reads agree: the cell has two claimants, so both are withheld.
    for scope in ({"provider": "google"}, {"provider": "google", "data_type": "steps"}, {}):
        listed = {row["evidence_id"] for row in await listing(sessions, dated(**scope))}
        assert witness(shared) not in listed and witness(anchor) in listed, scope
        streams = await listing(sessions, INVENTORY | scope, "streams")
        counts = {(r["provider"], r["data_type"]): r["count"] for r in streams}
        assert counts[("google", "steps")] == 1, scope
        assert ("garmin", "heart-rate") not in counts
    assert await listing(sessions, dated(provider="garmin")) == []
    google = RecordOrder(provider="google", data_type="steps", id=shared.id, start=T0)
    for request in (dated(provider="google"), dated()):
        await _assert_shared_target_withheld(sessions, request, shared)
        async with sessions() as reader:
            plan = await ArchivePlan.from_query(
                ArchiveQuery.model_validate(request)
            ).with_ownership(reader)
            with pytest.raises(ArchiveRefusal, match="^invalid_cursor$"):
                await target_row(reader, plan, google)
    target = RecordOrder(
        provider="garmin", data_type="heart-rate", start=None, source_day=DAY, id=pulse.id
    )
    await _assert_direct_target(sessions, dated(provider="garmin"), target, pulse, available=False)


async def test_archive_recorded_heart_key_shared_with_other_type(sessions):
    await _recorded_heart_other_type(sessions)


@pytest.mark.parametrize("count_cap", [None, 1])
async def test_archive_recorded_heart_member_claims_unprefixed_cell(
    sessions, monkeypatch, count_cap
):
    """Recorded heart membership is a direct claim on a fitting carrier and on overflow."""
    from app.db import archive_ownership

    if count_cap is not None:
        monkeypatch.setattr(archive_ownership, "FACT_LIMIT", count_cap)
    probes, _ = _observe_transports(monkeypatch)
    await _recorded_heart(sessions)
    # The cap decides the path: every discovery fits, or some genuinely overflow.
    overflowed = [found.facts is None for found in probes if found.probe_count]
    assert overflowed and any(overflowed) is (count_cap is not None)


_STRATEGY_FIXTURES = {
    "all_families": lambda sessions, _: _all_families(sessions),
    "recorded_heart": lambda sessions, _: _recorded_heart(sessions),
    "recorded_heart_other_type": lambda sessions, _: _recorded_heart_other_type(sessions),
    "empty": lambda sessions, _: listing(sessions, dated(data_type="synthetic-empty")),
    "one_holder": lambda sessions, _: _held_steps(sessions),
    "two_holders": lambda sessions, _: check_supersession_availability(sessions),
    "fit_holder": lambda sessions, _: test_quarantined_fit_scalar_disqualifies_supersession_holder(
        sessions
    ),
    "foreign_shared": lambda sessions, _: check_cross_channel_exercise_quarantine(
        sessions, True, True
    ),
    "foreign_direct": lambda sessions, _: check_direct_garmin_quarantine(
        sessions, "spo2", shared_first=True
    ),
    "foreign_activity": lambda sessions, _: check_direct_garmin_quarantine(
        sessions, "activities", shared_first=True
    ),
    "sole_direct": lambda sessions, _: check_direct_garmin_quarantine(sessions, "activities"),
    "ambiguous": lambda sessions, _: check_ambiguous_energy_quarantine(sessions),
    "demo_plugin_claims": lambda sessions, _: check_archive_local_claims(sessions, True),
    "plugin_stores": lambda sessions, monkeypatch: test_plugin_native_and_adopted_record_count_once(
        sessions, monkeypatch
    ),
    "moved_writer": lambda sessions, _: _moved_garmin_writer(sessions),
    "withheld_target": _withheld_targets,
    "fit_scalar_cursors": lambda sessions, _: check_fit_scalar_ownership(sessions, "GARMIN", True),
}


@pytest.mark.parametrize("fixture", sorted(_STRATEGY_FIXTURES))
async def test_archive_ownership_strategies_agree_on_fixtures(sessions, monkeypatch, fixture):
    strategies = _OwnershipStrategies(monkeypatch)
    await _STRATEGY_FIXTURES[fixture](sessions, monkeypatch)
    assert strategies.reads
    if fixture != "empty":
        assert strategies.switched["cells"]
    # Every fixture with a quarantined fact also ran the complete-owner path for real; the
    # empty store and the plugin stores (no quarantined cell) have no dispositions to drop.
    assert bool(strategies.switched["owners"]) is (fixture not in ("empty", "plugin_stores"))


async def _scope_rows(sessions, request):
    """Every record a scope admits (orders and digests), and the plan that admitted them."""
    from app.services.umay.archive_rows import candidates

    query = ArchiveQuery.model_validate(request)
    async with sessions() as reader:
        plan = await ArchivePlan.from_query(query).with_ownership(reader)
        rows = await candidates(reader, plan, None)
    assert len(rows) <= query.limit, "widen the consistency window's limit"
    # A list, not a set: a record admitted twice is a fault the comparison must see.
    return sorted(
        ((row.order, row.payload_hash, row.projection_quarantined) for row in rows),
        key=repr,
    )


_REFUSED_TARGET = "refused"


async def _target_admitted(sessions, request, order):
    """The (digest, flag) a target lookup admits, or the refusal marker."""
    async with sessions() as reader:
        query = ArchiveQuery.model_validate(request)
        plan = await ArchivePlan.from_query(query).with_ownership(reader)
        try:
            row = await target_row(reader, plan, order)
        except ArchiveRefusal:
            return _REFUSED_TARGET
        return (row.payload_hash, row.projection_quarantined)


async def assert_narrow_wide_consistent(sessions):
    """Each single-provider scope admits exactly the wide scope's records of that provider,
    with the same flag, and the same target lookups succeed in both scopes."""
    windows = (
        dict(start_date=str(DAY - timedelta(days=30)), end_date=str(DAY)),
        dict(start_date=str(DAY - timedelta(days=61)), end_date=str(DAY - timedelta(days=31))),
        dict(start_date=str(DAY + timedelta(days=1)), end_date=str(DAY + timedelta(days=2))),
    )
    for window in windows:
        base = {"action": "records", **PROTOCOL, "limit": 200, **window}
        wide = await _scope_rows(sessions, base)
        for provider in PROVIDERS:
            narrow_request = dict(base, provider=provider)
            narrow = await _scope_rows(sessions, narrow_request)
            mine = [item for item in wide if item[0].provider == provider]
            assert narrow == mine, ("narrow scope differs", provider, window, narrow, mine)
            for order, digest, flag in mine:
                for request in (base, narrow_request):
                    found = await _target_admitted(sessions, request, order)
                    assert found == (digest, flag), (
                        "target lookup differs",
                        provider,
                        request.get("provider"),
                        order,
                    )
    wide_streams = await listing(sessions, INVENTORY, "streams")
    for provider in PROVIDERS:
        narrow = await listing(sessions, dict(INVENTORY, provider=provider), "streams")
        assert [(r["data_type"], r["count"]) for r in narrow] == [
            (r["data_type"], r["count"]) for r in wide_streams if r["provider"] == provider
        ], provider


@pytest.mark.parametrize("fault", ["wrong_target_digest", "duplicated_narrow_row"])
async def test_archive_consistency_guard_sees_its_faults(sessions, monkeypatch, fault):
    """The guard fails on a wrong target digest of an unflagged record and on a record a
    scope admits twice; neither changes a flag or a set of records."""
    from dataclasses import replace as replaced

    from app.services.umay import archive_rows

    await add_rows(
        sessions,
        archive_row(301, {"value": 1}, data_type="steps"),
        archive_row(302, {"value": 2}, data_type="steps", google_data_point_id="other"),
    )
    await assert_narrow_wide_consistent(sessions)
    if fault == "wrong_target_digest":
        real_target = target_row

        async def wrong(reader, plan, order):
            return replaced(await real_target(reader, plan, order), payload_hash="0" * 64)

        monkeypatch.setitem(globals(), "target_row", wrong)
    else:
        real_rows = archive_rows.candidates

        async def doubled(reader, plan, position):
            rows = await real_rows(reader, plan, position)
            return rows + rows[:1] if plan.query.provider is not None and rows else rows

        monkeypatch.setattr(archive_rows, "candidates", doubled)
    # Each fault must trip its own comparison, not an unrelated check.
    expected = "target lookup differs" if fault == "wrong_target_digest" else "narrow scope differs"
    with pytest.raises(AssertionError, match=expected):
        await assert_narrow_wide_consistent(sessions)


@pytest.mark.parametrize("fixture", sorted(_STRATEGY_FIXTURES))
async def test_archive_narrow_and_wide_scopes_admit_the_same_records(
    sessions, monkeypatch, fixture
):
    await _STRATEGY_FIXTURES[fixture](sessions, monkeypatch)
    await assert_narrow_wide_consistent(sessions)


_FAMILY_ALIASES = {
    "apple": ("archive_apple_writer_hits_discovery", "archive_apple_candidate_rows"),
    "garmin": ("archive_garmin_writer_hits_discovery", "archive_garmin_candidate_rows"),
    "plugin": ("archive_plugin_cell_candidates", "p11_plugin_winners"),
}


_LEDGER_PROBE = "plugin_projection_outputs.normalized_key = archive_quarantined_rows.physical_key"


def _sql_references(sql, name):
    import re

    return len(re.findall(rf"\b(?:FROM|JOIN)\s+{name}\b", sql))


async def _seed_family(sessions, family):
    from app.models.plugins import InstalledPlugin

    if family == "shared":
        await add_rows(sessions, archive_row(41, {"value": 1}, data_type="steps"))
    elif family == "apple":
        await add_rows(sessions, direct_apple(41, {"steps": 1}))
    elif family == "garmin":
        await add_rows(sessions, direct_garmin(41, "steps", str(DAY), {"steps": 1}))
    elif family == "plugin":
        owner = "example.presence"
        await add_rows(sessions, InstalledPlugin(id=owner, registry_identity="test"))
        await add_rows(sessions, plugin_record(41, owner, {"value": 1}))


async def _discovery_and_counts(sessions, request):
    statements = []
    with _read_sql(sessions, statements):
        reply = await read(sessions, request)
    (discovery,) = [sql for sql, _, _ in statements if "archive_quarantine_discovery" in sql]
    return reply, discovery, statements


async def _presence_reply(sessions, request, *, probe):
    import itertools
    from types import SimpleNamespace

    from app.services.umay import archive_cursor

    archive_cursor._development_material(archive_cursor.os.getpid())
    counter = itertools.count()
    fake_os = SimpleNamespace(
        urandom=lambda n: next(counter).to_bytes(n, "big"), getpid=archive_cursor.os.getpid
    )
    with (
        patch.object(archive_cursor, "os", fake_os),
        patch.object(
            ArchivePlan,
            "_presence_probes",
            ArchivePlan._presence_probes if probe else lambda _self: {},
        ),
    ):
        return await _discovery_and_counts(sessions, request)


@pytest.mark.parametrize("family", ["empty", "shared", "apple", "garmin", "plugin"])
async def test_archive_discovery_prepares_only_present_families(sessions, family):
    """Optional matchers are built only for stores this snapshot holds, at no statement cost."""
    await _seed_family(sessions, family)
    for request in (dated(), dated(data_type="steps"), INVENTORY):
        masked, discovery, statements = await _presence_reply(sessions, request, probe=True)
        full, unmasked, baseline = await _presence_reply(sessions, request, probe=False)
        assert wire(masked) == wire(full)
        assert len(statements) <= len(baseline)
        for name, aliases in _FAMILY_ALIASES.items():
            present = name == family
            for alias in aliases:
                assert (alias in discovery) is present, (name, alias)
                assert alias in unmasked
        # One reference to the shared keys and one ledger probe for every table.
        assert _sql_references(discovery, "archive_shared_candidate_keys") == 1
        assert discovery.count(_LEDGER_PROBE) == 1
    # A single-channel read never probes another population.
    for provider in ("apple", "garmin", "plugin", "google"):
        statements = []
        with _read_sql(sessions, statements):
            await read(sessions, dated(provider=provider))
        others = {"apple": "apple_raw_records", "garmin": "garmin_raw_records"}
        assert not any(
            table in sql for sql, _, _ in statements for p, table in others.items() if p != provider
        )


async def test_archive_plugin_cells_join_once(sessions):
    from app.models.plugins import InstalledPlugin

    owner = "example.joined"
    await add_rows(sessions, InstalledPlugin(id=owner, registry_identity="test"))
    await add_rows(sessions, plugin_record(61, owner, {"value": 1}))
    await add_rows(sessions, archive_row(62, {"value": 2}, data_type="steps"))
    await add_rows(sessions, direct_garmin(63, "steps", str(DAY), {"steps": 1}))
    await add_rows(sessions, direct_apple(64, {"steps": 1}))
    for request in (dated(), INVENTORY, dated(provider="plugin")):
        reply, discovery, statements = await _presence_reply(sessions, request, probe=True)
        full, _, baseline = await _presence_reply(sessions, request, probe=False)
        # Every family is present: the probe is paid for by one paired revision statement,
        # and it carries the plugin labels, which an unprobed read reads on their own.
        assert wire(reply) == wire(full)
        assert len(statements) == len(baseline) - (request.get("provider") != "plugin")
        # The verified plugin cells join the quarantined rows once, outside the table union.
        assert _sql_references(discovery, "archive_plugin_cell_candidates") == 1
        assert _sql_references(discovery, "p11_plugin_winners") <= 2
        assert "p11_plugin_quarantined" not in discovery
        if request.get("provider") != "plugin":
            assert _sql_references(discovery, "archive_shared_candidate_keys") == 1
            assert _sql_references(discovery, "archive_quarantine_discovery") == 2
            # One ledger probe for all tables, not one per normalized table.
            assert discovery.count(_LEDGER_PROBE) == 1


async def test_archive_plugin_members_require_ownership(sessions):
    from app.models.health import Weight
    from app.models.plugin_projection import PluginProjectionOutput
    from app.models.plugins import InstalledPlugin
    from app.services.providers import umay_plugin_records
    from app.services.umay.archive_cursor import archive_evidence
    from app.services.umay.archive_rows import LocalAdapter

    owner = "example.owned"
    bindings = umay_plugin_records.plugin_archive_bindings(
        None, signer=archive_evidence(Settings(_env_file=None, app_env="test"))
    )
    async with sessions() as session:
        # No implicit unprepared membership: the mode is required and validated.
        with pytest.raises(TypeError):
            umay_plugin_records.plugin_archive_members(session, bindings)
        with pytest.raises(ValueError, match="Unprepared"):
            umay_plugin_records.plugin_archive_members(session, bindings, membership="read")
        query = ArchiveQuery.model_validate(dated(provider="plugin"))
        unprepared = LocalAdapter("plugin", (), bindings)
        with pytest.raises(ArchiveRefusal, match="^archive_record_unavailable$"):
            unprepared.metadata(session, query)
    # Empty plugin input: nothing listed, no plugin matcher compiled in a wide read.
    _, discovery, _ = await _discovery_and_counts(sessions, dated())
    assert "archive_plugin_cell_candidates" not in discovery
    assert await listing(sessions, dated(provider="plugin")) == []

    await add_rows(sessions, InstalledPlugin(id=owner, state="removed", registry_identity="test"))
    previous = plugin_record(71, owner, {"value": 0})
    winner = plugin_record(72, owner, {"value": 1}, received_at=T0 + timedelta(seconds=1))
    independent = plugin_record(73, owner, {"value": 2}, channel="export")
    flagged = Weight(
        id=UUID(int=74),
        google_data_point_id="plugin:owned",
        provider="PLUGIN:example.owned",
        timestamp=T0,
        kilograms=0,
        is_quarantined=True,
    )
    await add_rows(sessions, previous, winner, independent, flagged)
    await add_rows(
        sessions,
        PluginProjectionOutput(
            kind="weight",
            normalized_key=flagged.google_data_point_id,
            row_id=flagged.id,
            plugin_id=owner,
            provider=flagged.provider,
            source_code=owner,
            output_key="older",
            channel=previous.channel,
            raw_kind=previous.kind,
            source_key=previous.source_key,
            record_id=previous.id,
            source_record_id="synthetic",
            extra_fields={},
        ),
    )
    expected = protected_witness("plugin", "native", independent.id, independent.content_hash)
    # A removed plugin's archived rows stay; the older linked flagged output withholds the winner.
    for request in (dated(provider="plugin"), dated()):
        rows = [row["evidence_id"] for row in await listing(sessions, request)]
        assert [row for row in rows if row.startswith("record.plugin.")] == [expected]
    (stream,) = from_page(await read(sessions, dict(INVENTORY, provider="plugin")), "streams")
    assert stream["count"] == 1
    async with sessions() as session:
        query = ArchiveQuery.model_validate(dated(provider="plugin"))
        rows = (
            await session.execute(umay_plugin_records.plugin_archive_labels(session, bindings))
        ).all()
        kinds = sorted(label for domain, label in rows if domain == "kind")
        channels = sorted(label for domain, label in rows if domain == "channel")
        with pytest.raises(ValueError, match="Unprepared plugin archive labels"):
            umay_plugin_records.plugin_archive_members(session, bindings, membership="candidates")
        candidates = umay_plugin_records.plugin_archive_members(
            session, bindings.with_labels(kinds, channels), membership="candidates"
        )
        enumerated = {str(row.id) for row in (await session.execute(select(candidates))).all()}
        # Candidate enumeration precedes ownership and therefore lists the withheld winner too.
        assert enumerated == {str(UUID(int=72)), str(UUID(int=73))}
        plan = await ArchivePlan.from_query(query).with_ownership(session)
        for record, available in ((winner, False), (independent, True)):
            target = RecordOrder(
                provider="plugin",
                data_type="quantity",
                id=UUID(record.id),
                start=T0,
                plugin_store="native",
            )
            admitted = await session.execute(plan.admitted(session, target, record.content_hash))
            assert (admitted.one_or_none() is not None) is available
            if available:
                assert (await target_row(session, plan, target)).order == target
            else:
                with pytest.raises(ArchiveRefusal, match="^invalid_cursor$"):
                    await target_row(session, plan, target)


@pytest.mark.parametrize(
    ("physical", "source", "withheld"),
    [
        # An uppercase namespace is not the Garmin namespace: the cell is a shared claim.
        ("GARMIN:historical", "steps:old", True),
        # A Garmin key with an uppercase "FIT:" source is a direct writer, not a FIT row.
        ("garmin:steps:2026-12-08", "FIT:old", False),
        ("garmin:steps:2026-12-07", "fit:old", True),
    ],
)
async def test_archive_direct_writer_namespaces_are_case_sensitive(
    sessions, physical, source, withheld
):
    """One definition of a direct writer on both engines: exact, case-sensitive prefixes."""
    raw = archive_row(95, {"value": 5}, data_type="steps", google_data_point_id=physical)
    anchor = archive_row(96, {"value": 6}, data_type="steps")
    cell = Steps(
        google_data_point_id=physical,
        source_record_id=source,
        provider=GARMIN,
        start_time=T0,
        end_time=T0,
        count=5,
        is_quarantined=True,
    )
    await add_rows(sessions, raw, anchor, cell)
    for request in (dated(provider="google", data_type="steps"), dated(data_type="steps")):
        listed = {row["evidence_id"] for row in await listing(sessions, request)}
        assert witness(anchor) in listed
        assert (witness(raw) not in listed) is withheld, request
    (stream,) = from_page(
        await read(sessions, dict(INVENTORY, provider="google", data_type="steps")), "streams"
    )
    assert stream["count"] == 2 - withheld


async def test_archive_mask_includes_out_of_scope_holder(sessions):
    apple, cell, _ = await _direct_admission_fixture(sessions, "apple")
    old = archive_row(230, {"value": 3}, data_type="steps")
    outside = T0 - timedelta(days=40)
    holder = archive_row(
        231,
        {"value": 4},
        data_type=FIT_EXERCISE.name,
        source_start_time=outside,
        google_data_point_id=cell.google_data_point_id,
    )
    await add_rows(sessions, old, holder)
    await add_rows(sessions, steps_link(old, holder, "o" * 64, "o" * 64))
    request = dated(provider="google", data_type="steps")
    assert (await read(sessions, request))["records"] == []
    await set_projection_quarantine(sessions, cell, True)
    statements = []
    with _read_sql(sessions, statements):
        (entry,) = (await read(sessions, request))["records"]
    assert entry["evidence_id"] == witness(old)
    assert sum("apple_raw_records" in sql for sql, _, _ in statements) == 1
    assert not any("garmin_raw_records" in sql for sql, _, _ in statements)
    engine = sessions.kw["bind"].sync_engine
    plans = []
    if engine.dialect.name == "sqlite":

        def explain(_conn, cursor, sql, parameters, _context, _many):
            if "archive_apple_writer_keys" in sql:
                cursor.execute("EXPLAIN QUERY PLAN " + sql, parameters)
                plans.extend(row[-1] for row in cursor.fetchall())

        event.listen(engine, "before_cursor_execute", explain)
        try:
            await read(sessions, request)
        finally:
            event.remove(engine, "before_cursor_execute", explain)
        assert any(
            "SEARCH" in line
            and "ix_apple_raw_records_key" in line
            and "channel=?" in line
            and "kind=?" in line
            and "key=?" in line
            for line in plans
        )
    assert (await read(sessions, dated(provider="apple", data_type=apple.type)))["records"] == []


def _unrelated_cells():
    outside = T0 - timedelta(days=45)
    for i in range(5000):
        model = i % 3
        if i % 2:
            family = "apple:export:" + ("workout" if model == 1 else "quantity")
        else:
            family = "garmin:" + ("steps", "activities", "spo2")[model]
        fields = {"google_data_point_id": f"{family}:unrelated:{i}", "is_quarantined": True}
        if model == 0:
            yield Steps(start_time=outside, end_time=outside, count=1, **fields)
        elif model == 1:
            yield ExerciseSession(start_time=outside, end_time=outside, **fields)
        else:
            yield OxygenSaturation(timestamp=outside, spo2=99, **fields)


async def test_archive_carrier_ignores_unrelated_quarantine(sessions):
    from types import SimpleNamespace

    from app.services.umay import archive_cursor, archive_rows

    captured = []
    discover = archive_rows.discover_archive_facts

    async def observe(*args, **kwargs):
        result = await discover(*args, **kwargs)
        exported = result.facts
        captured.append(
            (result.probe_count, exported is not None, exported.count if exported else None)
        )
        return result

    historical = DAY - timedelta(days=40)
    await store_page(sessions, "activities", [activity(37, historical)], T0)
    async with sessions.begin() as writer:
        await normalize_window(writer, historical, historical)
        (old,) = (await writer.scalars(select(ExerciseSession))).all()
        old.is_quarantined = True
    await store_page(sessions, "activities", [activity(37, DAY)], T0 + timedelta(seconds=1))
    await add_rows(
        sessions,
        archive_row(500, {"large": "€" * 24_000}),
        *(archive_row(i, {"value": i}, data_type="steps") for i in range(501, 510)),
        *(
            Steps(
                google_data_point_id=f"synthetic/{i}",
                start_time=T0,
                end_time=T0,
                count=1,
                is_quarantined=True,
            )
            for i in range(501, 510)
        ),
    )
    request = dated(DAY - timedelta(days=30), end_date=str(DAY))
    statements = []

    async def replies():
        os = SimpleNamespace(urandom=lambda n: b"x" * n, getpid=archive_cursor.os.getpid)
        with patch.object(archive_cursor, "os", os):
            inventory = await read(sessions, INVENTORY)
            page = await read(sessions, request)
            descriptor, moved = page["records"]
            assert moved["projection_quarantined"] is True
            chunk = await read(
                sessions, dict(request, cursor=descriptor["payload"]["chunk_cursor"])
            )
        return tuple(wire(reply) for reply in (inventory, page, chunk))

    before = await replies()
    await add_rows(sessions, *_unrelated_cells())
    with (
        _read_sql(sessions, statements),
        patch.object(archive_rows, "discover_archive_facts", observe),
    ):
        assert await replies() == before
    assert _has_discovery(statements) == 3
    # The fast path: ten facts fit and the exported carrier itself holds all ten, on the
    # inventory, the page and the chunk (a fallback could return the same bytes).
    assert captured == [(10, True, 10)] * 3


# P12a: FIT track sections by file_id and FIT workout_id ------------------------------------
TRACK_SECTIONS = ("track_summary", "samples", "laps", "events")
SECTION_ENVELOPE = ENVELOPE | {
    "date_basis",
    "start_date",
    "end_date",
    "section",
    "file_id",
    "workout_id",
    "available",
    "records",
}


def track_section(selector, name, **extra):
    key = "file_id" if selector.startswith("fit.") else "workout_id"
    return {"action": "records", **PROTOCOL, key: selector, "section": name, **extra}


async def fit_selectors(sessions, settings=None):
    """The file_ids and FIT workout witnesses, as the bounded listings hand them out."""
    undated = dict(UNDATED, provider="fit", data_type=FIT_FILE.name)
    dated_workouts = dated(fit_factory.START.date(), provider="fit", data_type=FIT_EXERCISE.name)
    if settings is None:
        files = await listing(sessions, undated)
        workouts = await listing(sessions, dated_workouts)
    else:
        files = (await read_health(sessions, undated, settings=settings))["records"]
        workouts = (await read_health(sessions, dated_workouts, settings=settings))["records"]
    return [f["payload"]["file_id"] for f in files], [w["evidence_id"] for w in workouts]


async def section_reply(sessions, request, settings=None):
    reply = (
        await read(sessions, request)
        if settings is None
        else await read_health(sessions, request, settings=settings)
    )
    if "error" not in reply:
        expected = SECTION_ENVELOPE | (
            {"reason", "open_routes"} if not reply["available"] else set()
        )
        assert set(reply) == expected
        assert reply["date_basis"] is reply["start_date"] is reply["end_date"] is None
        assert reply["next_offset"] is None and reply["data_type"] is None
        assert_scope(reply, "archive_records", ["fit"])
    return reply


async def walk_section(sessions, request, settings=None):
    pages, cursor = [], None
    for _ in range(64):
        reply = await section_reply(
            sessions, request if cursor is None else dict(request, cursor=cursor), settings
        )
        assert reply["available"] is True
        pages.append(reply)
        cursor = reply["next_cursor"]
        if cursor is None:
            return pages
        assert cursor.startswith("ap1.") and len(cursor) <= 2_048
    pytest.fail("section walk did not reach its end")


async def stored_package(sessions, data):
    from app.models.garmin_tracks import GarminTrack
    from app.services.providers.garmin_track_sources import StoredTrack

    async with sessions() as session:
        row = await session.get(GarminTrack, (hashlib.sha256(data).hexdigest(), 1))
    assert row is not None
    return row, StoredTrack(row.samples, row.laps, row.events, row.summary, row.sample_count)


async def test_track_summary_by_file_and_by_workout(sessions):
    data = fit_factory.track_activity(700, pauses=((600, 900),), splits=(1_000, 4_000))
    await import_activity(sessions, data)
    (file_id,), (workout_id,) = await fit_selectors(sessions)
    row, stored = await stored_package(sessions, data)
    (file_row,) = (await fit_file_rows(sessions)).values()
    replies = [
        await section_reply(sessions, track_section(selector, "track_summary"))
        for selector in (file_id, workout_id)
    ]
    assert replies[0]["file_id"] == file_id and replies[0]["workout_id"] is None
    assert replies[1]["workout_id"] == workout_id and replies[1]["file_id"] is None
    assert replies[0]["records"] == replies[1]["records"]
    (item,) = replies[0]["records"]
    origin = datetime.fromisoformat(row.summary["start_time"])
    assert item == {
        "provider": "fit",
        "data_type": FIT_FILE.name,
        "start": utc(origin),
        "end": utc(origin + timedelta(seconds=row.summary["elapsed_seconds"])),
        "source_timezone": None,
        "payload": {
            "method_version": 1,
            "status": "ready",
            "sample_count": row.sample_count,
            "time_origin": utc(origin),
            "summary": {
                name: row.summary[name]
                for name in (
                    "elapsed_seconds",
                    "moving_seconds",
                    "distance",
                    "average_speed",
                    "maximum_speed",
                    "ascent",
                    "descent",
                    "bounds",
                )
            },
            "file": {"file_id": file_id, "byte_size": len(data), "parser_version": 1},
            "workouts": [workout_id],
            "sections": list(TRACK_SECTIONS),
            "withheld": [],
        },
        "evidence_id": fit_descriptor(file_row)["evidence_id"],
        "representation": "track_summary",
    }
    assert row.sample_count == 700 and item["payload"]["summary"]["bounds"] is not None
    assert hashlib.sha256(data).hexdigest().encode() not in wire(replies[0])


@pytest.mark.parametrize("points", [700, 7_000])
async def test_track_pages_reassemble_without_thinning_or_duplicate_indices(sessions, points):
    from app.services.providers.fit_track_columns import pieces
    from app.services.providers.garmin_track_view import plan_track

    data = fit_factory.track_activity(
        points, pauses=((600, 900), (2_000, 2_300)), splits=(1_000, 4_000, 9_000)
    )
    await import_activity(sessions, data)
    (file_id,), (workout_id,) = await fit_selectors(sessions)
    row, stored = await stored_package(sessions, data)
    origin = datetime.fromisoformat(row.summary["start_time"])
    laps = dict(plan_track(stored, None).laps)
    expected = {
        "samples": json.loads(b"".join(p.encode() for p in pieces(stored.samples))),
        "laps": json.loads(b"".join(p.encode() for p in pieces(stored.laps))) | laps,
        "events": json.loads(b"".join(p.encode() for p in pieces(stored.events))),
    }
    assert expected["events"]["action"] and len(expected["laps"]["time"]) == 4
    # The dashboard's thinned track differs; these pages never thin.
    assert plan_track(stored, 100).rows != list(range(row.sample_count))
    for name, columns in expected.items():
        for selector in (file_id, workout_id):
            pages = await walk_section(sessions, track_section(selector, name))
            joined = {column: [] for column in columns}
            indices = []
            for page in pages:
                (item,) = page["records"]
                payload = item["payload"]
                assert item["representation"] == f"track_{name}"
                assert payload["withheld_columns"] == [] and payload["time_unit"] == "s"
                assert payload["time_origin"] == utc(origin)
                assert list(payload["columns"]) == list(columns)
                assert set(payload["units"]) <= set(columns)
                assert payload["total_rows"] == len(next(iter(columns.values())))
                assert 0 < payload["row_count"] <= 2_000
                first = payload["first_index"]
                assert first == len(indices)
                indices.extend(range(first, first + payload["row_count"]))
                following = payload["next_index"]
                assert following == (
                    None if len(indices) == payload["total_rows"] else first + payload["row_count"]
                )
                for column, values in payload["columns"].items():
                    assert len(values) == payload["row_count"]
                    joined[column].extend(values)
                if name != "events":
                    begin = "start_time" if name == "laps" else "time"
                    seconds = payload["columns"][begin][0]
                    assert item["start"] == utc(origin + timedelta(seconds=seconds))
                assert len(wire(page)) <= PAGE
            assert joined == columns
            assert indices == list(range(len(indices)))
            if name == "samples":
                assert len(indices) == row.sample_count == points
                assert {"latitude", "longitude"} <= set(joined)
                assert (len(pages) == 1) is (points == 700)
                if points == 7_000:
                    assert len(pages) > 1
                    assert all(len(wire(page)) > PAGE - 200 for page in pages[:-1]), (
                        "a page left more than one row of room"
                    )


def file_uuid(selector):
    return UUID(selector.split(".")[-2])


def sealed_free(reply, settings=None):
    """A reply with its sealed continuation opened: nonces differ, positions must not."""
    cursor = reply.get("next_cursor")
    if cursor is None:
        return reply
    cipher = ArchiveCipher.from_settings(settings or get_settings())
    return reply | {"next_cursor": cipher.open(cursor)}


async def unavailable(sessions, request, reason, settings=None):
    reply = await section_reply(sessions, request, settings)
    assert reply["available"] is False and reply["records"] == [] and reply["reason"] == reason
    assert reply["next_cursor"] is None
    assert "undated_fit_listing" in reply["open_routes"]
    return reply


async def test_track_cursor_binds_file_method_section_and_index(sessions, monkeypatch):
    import zlib

    from app.models.garmin_tracks import GarminTrack
    from app.services.umay import archive_sections
    from app.services.umay.archive_cursor import SectionPosition

    settings = evidence_settings()
    first, second = fit_factory.track_activity(7_000), fit_factory.track_activity(3_000, seed=2)
    for data in (first, second):
        await import_activity(sessions, data)
    by_digest = {
        digest: fit_descriptor(row, settings=settings)["payload"]["file_id"]
        for digest, row in (await fit_file_rows(sessions)).items()
    }
    file_a = by_digest[hashlib.sha256(first).hexdigest()]
    file_b = by_digest[hashlib.sha256(second).hexdigest()]
    request = track_section(file_a, "samples")
    page = await section_reply(sessions, request, settings)
    cursor = page["next_cursor"]
    cipher = ArchiveCipher.from_settings(settings)
    position = cipher.open(cursor)
    assert isinstance(position, SectionPosition)
    assert position.next_index == page["records"][0]["payload"]["row_count"]
    assert position.anchor.id == file_uuid(file_a) and position.total_rows == 7_000
    resumed = await section_reply(sessions, request | {"cursor": cursor}, settings)
    assert resumed["records"][0]["payload"]["first_index"] == position.next_index

    async def code(request_fields):
        return (await read_health(sessions, request_fields, settings=settings))["code"]

    # The cursor belongs to its section, file, selector and zone; a list cursor to its list.
    _, (workout_a, _) = await fit_selectors(sessions, settings)
    for other in (
        track_section(file_a, "laps"),
        track_section(file_b, "samples"),
        track_section(file_a, "samples", timezone="Europe/Paris"),
        track_section(workout_a, "samples"),
        dated(fit_factory.START.date()),
    ):
        assert await code(other | {"cursor": cursor}) == "cursor_query_mismatch"
    listed = await read_health(
        sessions, dated(fit_factory.START.date(), limit=1), settings=settings
    )
    assert await code(request | {"cursor": listed["next_cursor"]}) == "cursor_query_mismatch"
    broken = cursor[:-2] + ("A" if cursor[-2] != "A" else "B") + cursor[-1]
    assert await code(request | {"cursor": broken}) == "invalid_cursor"
    # Positions sealed with the installation's key but impossible on unchanged inputs.
    other_file = RecordOrder(
        provider="fit", data_type=FIT_FILE.name, start=None, id=file_uuid(file_b)
    )
    for update, expected in (
        ({"next_index": position.total_rows}, "invalid_cursor"),
        ({"total_rows": position.total_rows + 1}, "invalid_cursor"),
        ({"anchor": other_file}, "invalid_cursor"),
        ({"payload_hash": "0" * 64}, "invalid_cursor"),
        ({"method_version": 2}, "invalid_cursor"),
        ({"content_digest": "0" * 64}, "stale_cursor"),
    ):
        forged = cipher.seal(position.model_copy(update=update))
        assert await code(request | {"cursor": forged}) == expected, update
    # A new package method: the stored package is no longer ready for this method.
    monkeypatch.setattr(archive_sections, "TRACK_METHOD", 2)
    assert await code(request | {"cursor": cursor}) == "stale_cursor"
    await unavailable(sessions, request, "track_not_ready", settings)
    monkeypatch.undo()
    digest = hashlib.sha256(first).hexdigest()

    async def rebuild(transform):
        async with sessions.begin() as writer:
            row = await writer.get(GarminTrack, (digest, 1))
            row.samples = transform(row.samples)

    # Rebuilt (recompressed) with identical content: the walk continues where it was.
    await rebuild(lambda blob: zlib.compress(zlib.decompress(blob), 1))
    again = await section_reply(sessions, request | {"cursor": cursor}, settings)
    assert sealed_free(again, settings) == sealed_free(resumed, settings)
    # Same counts but other content: the walk must restart.
    await rebuild(
        lambda blob: zlib.compress(
            zlib.decompress(blob).replace(b'"cadence":[80', b'"cadence":[81')
        )
    )
    assert await code(request | {"cursor": cursor}) == "stale_cursor"


async def test_workout_witness_resolves_newest_member_file(sessions):
    older, newer = fit_factory.track_activity(700), fit_factory.track_activity(700, endian=">")
    assert older != newer
    for data in (older, newer):
        await import_activity(sessions, data)
    stored = await fit_file_rows(sessions)
    rows = {
        name: stored[hashlib.sha256(data).hexdigest()]
        for name, data in (("older", older), ("newer", newer))
    }
    async with sessions.begin() as writer:
        for offset, name in enumerate(("older", "newer")):
            raw = await writer.get(RawHealthData, rows[name].id)
            raw.last_seen_at = T0 + timedelta(hours=offset)
    files = {name: fit_descriptor(row)["payload"]["file_id"] for name, row in rows.items()}
    _, (workout_id,) = await fit_selectors(sessions)

    async def chosen():
        reply = await section_reply(sessions, track_section(workout_id, "track_summary"))
        return reply["records"][0]["payload"]["file"]["file_id"]

    assert await chosen() == files["newer"]
    summary = await section_reply(sessions, track_section(files["older"], "track_summary"))
    assert summary["records"][0]["payload"]["workouts"] == [workout_id]
    async with sessions.begin() as writer:
        (await writer.get(RawHealthData, rows["newer"].id)).is_quarantined = True
    assert await chosen() == files["older"]
    await unavailable(sessions, track_section(files["newer"], "samples"), "anchor_not_listed")
    async with sessions.begin() as writer:
        (await writer.get(RawHealthData, rows["older"].id)).is_quarantined = True
    await unavailable(sessions, track_section(workout_id, "track_summary"), "no_verified_file_link")


async def test_track_withheld_on_quarantine_overlap(sessions):
    data = fit_factory.track_activity(7_000)
    await import_activity(sessions, data)
    (file_id,), (workout_id,) = await fit_selectors(sessions)
    requests = [
        track_section(selector, name)
        for selector in (file_id, workout_id)
        for name in TRACK_SECTIONS
    ]
    before = [await section_reply(sessions, request) for request in requests]
    cursor = before[1]["next_cursor"]
    assert cursor
    async with sessions() as reader:
        cells = (
            await reader.scalars(select(HeartRate).where(HeartRate.provider.in_((FIT, GARMIN))))
        ).all()
    inside = cells[len(cells) // 2]
    # A quarantined FIT cell outside the file's span withholds nothing.
    outside = HeartRate(
        google_data_point_id="synthetic/outside-span",
        provider=FIT,
        timestamp=fit_factory.START - timedelta(days=1),
        bpm=60,
        is_quarantined=True,
    )
    await add_rows(sessions, outside)
    assert (await section_reply(sessions, requests[0]))["available"] is True
    async with sessions.begin() as writer:
        (await writer.get(HeartRate, inside.id)).is_quarantined = True
    for request in requests:
        await unavailable(sessions, request, "withheld_quarantine_overlap")
    await assert_refusal(sessions, track_section(file_id, "samples", cursor=cursor), "stale_cursor")
    async with sessions.begin() as writer:
        (await writer.get(HeartRate, inside.id)).is_quarantined = False
    after = [await section_reply(sessions, request) for request in requests]
    assert list(map(sealed_free, after)) == list(map(sealed_free, before))
    resumed = await section_reply(sessions, track_section(file_id, "samples", cursor=cursor))
    assert resumed["available"] is True


async def test_heart_only_file_and_unavailable_track_remain_readable(sessions, monkeypatch):
    import struct

    from app.models.garmin_tracks import GarminTrack, GarminTrackSession
    from app.services.providers import garmin_tracks

    hearts = fit_factory.fit_file(
        fit_factory.activity_messages()[:35]
        + fit_factory.definition(2, 20, [(253, 4, 0x86), (3, 1, 2)])
        + b"".join(
            b"\x02" + struct.pack("<IB", fit_factory.STAMP + second, 120 + second)
            for second in range(3)
        )
    )
    invalid, unlinked = (
        fit_factory.track_activity(700, seed=3),
        fit_factory.track_activity(700, seed=4),
    )
    for data in (hearts, invalid):
        await import_activity(sessions, data)

    async def boom(*args, **kwargs):
        raise RuntimeError("synthetic link failure")

    monkeypatch.setattr(garmin_tracks, "link_sessions", boom)
    await import_activity(sessions, unlinked)
    monkeypatch.undo()
    async with sessions.begin() as writer:
        package = await writer.get(GarminTrack, (hashlib.sha256(invalid).hexdigest(), 1))
        package.status = "invalid"
    stored = await fit_file_rows(sessions)
    file_ids = {
        name: fit_descriptor(stored[hashlib.sha256(data).hexdigest()])["payload"]["file_id"]
        for name, data in (("hearts", hearts), ("invalid", invalid), ("unlinked", unlinked))
    }
    # A file without workouts is reached by file_id only, and reads like any other.
    summary = await section_reply(sessions, track_section(file_ids["hearts"], "track_summary"))
    assert summary["records"][0]["payload"]["workouts"] == []
    assert summary["records"][0]["payload"]["sample_count"] == 3
    (page,) = await walk_section(sessions, track_section(file_ids["hearts"], "samples"))
    assert page["records"][0]["payload"]["columns"] == {
        "time": [0, 1, 2],
        "heart_rate": [120, 121, 122],
    }
    for name in ("invalid", "unlinked"):
        for section in TRACK_SECTIONS:
            await unavailable(sessions, track_section(file_ids[name], section), "track_not_ready")
    async with sessions() as reader:
        assert not (
            await reader.scalars(
                select(GarminTrackSession).where(
                    GarminTrackSession.source_sha256 == hashlib.sha256(unlinked).hexdigest()
                )
            )
        ).all()
    workouts = await listing(
        sessions, dated(fit_factory.START.date(), provider="fit", data_type=FIT_EXERCISE.name)
    )
    reasons = []
    for item in workouts:
        reply = await section_reply(sessions, track_section(item["evidence_id"], "track_summary"))
        reasons.append(reply.get("reason"))
    assert sorted(reasons, key=str) == sorted(["no_verified_file_link", "track_not_ready"], key=str)
    # The files themselves stay listed.
    listed = await listing(sessions, dict(UNDATED, provider="fit", data_type=FIT_FILE.name))
    assert {item["payload"]["file_id"] for item in listed} == set(file_ids.values())
    # --rebuild fills the deferred package and link of the failed upload.
    await garmin_tracks.rebuild_tracks(sessions)
    restored = await section_reply(sessions, track_section(file_ids["unlinked"], "track_summary"))
    assert restored["available"] is True and len(restored["records"][0]["payload"]["workouts"]) == 1


async def test_track_selector_identity(sessions):
    """Identity assertions 2, 4, 5, 6, 10 and 11 of the P12 addendum."""
    from app.models.garmin_tracks import GarminTrack
    from app.models.plugins import InstalledPlugin

    settings = evidence_settings()
    data = fit_factory.track_activity(700)
    for _ in range(2):
        await import_activity(sessions, data)
    (file_id,), (workout_id,) = await fit_selectors(sessions, settings)
    async with sessions() as reader:
        assert len((await reader.scalars(select(GarminTrack))).all()) == 1
        (session_row,) = (await reader.scalars(select(ExerciseSession))).all()
    assert (await fit_selectors(sessions, settings)) == ([file_id], [workout_id])
    good = await section_reply(sessions, track_section(file_id, "track_summary"), settings)
    # 11: another installation's key or database namespace names no listed file.
    for other in (
        evidence_settings(b"synthetic replacement"),
        settings.model_copy(update={"database_url": settings.database_url + "_alternate"}),
    ):
        (minted,), _ = await fit_selectors(sessions, other)
        assert minted != file_id
        await unavailable(
            sessions, track_section(minted, "track_summary"), "anchor_not_listed", settings
        )
    # 4: the dashboard workout UUID is not an archive witness.
    dashboard = f"raw.google.{session_row.id}.{workout_id.rsplit('.', 1)[-1]}"
    await unavailable(sessions, track_section(dashboard, "samples"), "anchor_not_listed", settings)
    # 6: a Google exercise is never a track anchor, whatever its witness.
    google = archive_row(70, {"value": 1}, data_type="exercise")
    # 10: a plugin record whose kind spells the FIT file type never resolves as a file.
    await add_rows(
        sessions, google, InstalledPlugin(id="example.archive", registry_identity="test")
    )
    plugin = plugin_record(71, "example.archive", {"value": 1}, kind=FIT_FILE.name)
    await add_rows(sessions, plugin)
    await unavailable(
        sessions, track_section(witness(google), "track_summary"), "anchor_not_listed", settings
    )
    spelled = fit_witness("file", UUID(int=71), plugin.content_hash, settings=settings)
    await unavailable(
        sessions, track_section(spelled, "track_summary"), "anchor_not_listed", settings
    )
    # 5: a corrected FIT exercise: the old witness is no longer listed, the new one reads.
    exercise_id = file_uuid(workout_id)
    async with sessions.begin() as writer:
        raw = await writer.get(RawHealthData, exercise_id)
        corrected = raw.raw_json | {"synthetic_correction": 1}
        raw.raw_json = corrected
        raw.payload_hash = hashlib.sha256(canonical(corrected)).hexdigest()
    await unavailable(
        sessions, track_section(workout_id, "track_summary"), "anchor_not_listed", settings
    )
    _, (current,) = await fit_selectors(sessions, settings)
    assert current != workout_id
    reply = await section_reply(sessions, track_section(current, "track_summary"), settings)
    assert reply["records"][0]["payload"]["file"] == good["records"][0]["payload"]["file"]


async def test_section_reads_add_no_statement_to_other_reads(sessions):
    """List reads never name a section relation; a section read costs a fixed number of
    statements, whatever the track length or the number of FIT files."""
    engine = sessions.kw["bind"].sync_engine
    statements: list[str] = []

    def observe(_conn, _cursor, statement, *_args):
        statements.append(statement)

    async def measured(request):
        statements.clear()
        reply = await read(sessions, request)
        return reply, list(statements)

    markers = ("garmin_track", "p12_")
    event.listen(engine, "before_cursor_execute", observe)
    try:
        long, short = fit_factory.track_activity(7_000), fit_factory.track_activity(700, seed=2)
        for data in (long, short):
            await import_activity(sessions, data)
        stored = await fit_file_rows(sessions)
        selectors = {
            name: fit_descriptor(stored[hashlib.sha256(data).hexdigest()])["payload"]["file_id"]
            for name, data in (("long", long), ("short", short))
        }
        window = fit_factory.START.date()
        for request in (
            INVENTORY,
            dict(INVENTORY, provider="fit"),
            dated(window),
            dated(window, provider="fit", limit=1),
            dated(window, provider="fit", data_type=FIT_EXERCISE.name),
            UNDATED,
            dict(UNDATED, provider="fit", data_type=FIT_FILE.name),
        ):
            reply, executed = await measured(request)
            assert "error" not in reply
            for statement in executed:
                assert not any(marker in statement for marker in markers), request
            if reply.get("next_cursor"):
                _, executed = await measured(dict(request, cursor=reply["next_cursor"]))
                assert not any(m in sql for sql in executed for m in markers)
        counts = {}
        for name, selector in selectors.items():
            for section in TRACK_SECTIONS:
                _, executed = await measured(track_section(selector, section))
                assert any("p12_file_links" in sql for sql in executed)
                assert any("p12_package" in sql for sql in executed)
                assert any("p12_span_quarantine" in sql for sql in executed)
                counts[name, section] = len(executed)
        assert len(set(counts.values())) == 1, counts
        fixed = next(iter(counts.values()))
        # 62 more small files change no section read's statement count.
        for seed in range(3, 65):
            await import_activity(sessions, fit_factory.track_activity(20, seed=seed))
        for section in TRACK_SECTIONS:
            _, executed = await measured(track_section(selectors["short"], section))
            assert len(executed) == fixed
        # Link, ownership preflight, revision, members, package and span: one statement each.
        reads = [sql for sql in executed if sql.lstrip().upper().startswith(("SELECT", "WITH"))]
        assert len(reads) == 6, reads
    finally:
        event.remove(engine, "before_cursor_execute", observe)


def restored_device_names(value, names):
    """``value`` with every label put back to its plain FIT device name (the parent's shape)."""
    text = json.dumps(value, ensure_ascii=False)
    for label, name in names.items():
        text = text.replace(json.dumps(label), json.dumps(name))
    return json.loads(text)


async def test_legacy_fit_records_and_devices_send_only_the_device_label(sessions):
    """Owner decision of 9 December 19:50: the unmarked actions send a FIT device name only as
    the bounded pages' keyed label; without key material ``records`` withholds the name, never
    plain, and ``devices`` refuses (round 12b)."""
    settings = evidence_settings()
    for data in (fit_factory.activity(manufacturer=1), fit_factory.activity(manufacturer=255)):
        await import_activity(sessions, data)
    async with sessions() as session:
        rows = {
            row.id: row
            for row in await session.scalars(
                select(RawHealthData).where(
                    RawHealthData.data_type.in_((FIT_EXERCISE.name, FIT_HEART_RATE.name))
                )
            )
        }
    plain = {row.raw_json["dataSource"]["application"]["packageName"] for row in rows.values()}
    assert {name.split(".")[0] for name in plain} == {"fit", "garmin"}
    labels = {opaque_label("device", name, settings=settings): name for name in plain}
    window = {
        "start_date": str(fit_factory.START.date()),
        "end_date": str(fit_factory.START.date()),
    }
    legacy = [
        {"action": "records", "data_type": kind, **window}
        for kind in (FIT_EXERCISE.name, FIT_HEART_RATE.name)
    ]

    def assert_no_plain_name(value):
        text = json.dumps(value, ensure_ascii=False)
        for name in plain:
            assert name not in text and name.rsplit(".", 1)[-1] not in text

    by_payload = {canonical(row.raw_json): row for row in rows.values()}
    for request in legacy:
        reply = await read_health(sessions, request, settings=settings)
        assert_no_plain_name(reply)
        assert reply["records"]
        for item in reply["records"]:
            application = item["payload"]["dataSource"]["application"]
            assert application["packageName"] in labels
        # Putting the plain name back gives each stored body exactly: one field changed.
        restored = restored_device_names(reply["records"], labels)
        assert [canonical(item["payload"]) in by_payload for item in restored] == [True] * len(
            restored
        )
        assert [
            {key: value for key, value in item.items() if key != "payload"}
            for item in reply["records"]
        ] == [{key: value for key, value in item.items() if key != "payload"} for item in restored]
    devices = await read_health(sessions, {"action": "devices"}, settings=settings)
    assert_no_plain_name(devices)
    fit_devices = [d for d in devices["devices"] if FIT_EXERCISE.name in d["data_types"]]
    assert fit_devices and {d["application"] for d in fit_devices} <= set(labels)
    assert {d["name"] for d in fit_devices} <= {"Garmin FIT", "FIT dosyası"}
    for action in ("inventory", "coverage"):
        assert_no_plain_name(
            await read_health(sessions, {"action": action, **window}, settings=settings)
        )

    # Without key material the read still succeeds; the name is withheld, never sent plain.
    missing = settings.model_copy(update={"app_ui_token": None, "app_env": "production"})
    for request in legacy:
        reply = await read_health(sessions, request, settings=missing)
        assert_no_plain_name(reply)
        for item in reply["records"]:
            application = item["payload"]["dataSource"]["application"]
            assert "packageName" not in application
            assert not any(label in json.dumps(item) for label in labels)
    # P12a round 12b: without key material Umay gets no device list at all.
    devices = await read_health(sessions, {"action": "devices"}, settings=missing)
    assert devices == refusal("archive_record_unavailable")

    # The receipt names the field, never a value; the browser frame and the bridge frame match.
    chat, socket, bridge = await started(sessions)
    _, success = await tool(chat, bridge, legacy[0])
    assert success
    call = receipts(socket)[-1]["calls"][-1]
    assert "records[].payload.dataSource.*.*" in call["fields"]
    assert_no_plain_name(socket.sent)
    assert_no_plain_name(bridge.sent)


def track_with_far_workouts(count=1, *, points=700, seed=1):
    """A track whose file also holds ``count`` more sessions two days before its records."""
    import struct

    data = fit_factory.track_messages(fit_factory.track_points(points, seed))
    for index in range(count):
        start = fit_factory.STAMP - 2 * 86_400 + index * 3_600
        data += b"\x01" + struct.pack("<IIBII", start + 600, start, 1, 600_000, 600_000)
    return fit_factory.fit_file(data)


async def far_and_near_workouts(sessions):
    """The track's own workout and the far one, as raw rows (by start)."""
    async with sessions() as reader:
        rows = (
            await reader.scalars(
                select(RawHealthData)
                .where(RawHealthData.data_type == FIT_EXERCISE.name)
                .order_by(RawHealthData.source_start_time)
            )
        ).all()
    far, near = rows
    return far, near


@pytest.mark.parametrize("quarantined", ["raw", "normalized"])
async def test_quarantined_linked_workout_withholds_its_file_whatever_its_time(
    sessions, quarantined
):
    """A quarantined FIT workout of the file withholds every section by either selector, even
    when its interval lies outside the track's sample span (review B1)."""
    data = track_with_far_workouts(points=7_000)  # Samples span pages: a cursor is open.
    await import_activity(sessions, data)
    (file_id,), workouts = await fit_selectors(sessions)
    far, near = await far_and_near_workouts(sessions)
    assert far.source_start_time < near.source_start_time - timedelta(days=1)
    near_id = next(w for w in workouts if file_uuid(w) == near.id)
    requests = [
        track_section(selector, section)
        for selector in (file_id, near_id)
        for section in ("track_summary", "samples")
    ]
    served = [await section_reply(sessions, request) for request in requests]
    assert all(reply["available"] for reply in served)
    async with sessions.begin() as writer:
        if quarantined == "raw":
            (await writer.get(RawHealthData, far.id)).is_quarantined = True
        else:
            cell = await writer.scalar(
                select(ExerciseSession).where(
                    ExerciseSession.google_data_point_id == far.google_data_point_id
                )
            )
            cell.is_quarantined = True
    # The same reply as any other withheld track: nothing tells this case apart.
    for request in requests:
        await unavailable(sessions, request, "withheld_quarantine_overlap")
    cursors = [served[1]["next_cursor"], served[3]["next_cursor"]]
    assert all(cursors), "the fixture must leave a samples walk open"
    for request, cursor in zip((requests[1], requests[3]), cursors, strict=True):
        await assert_refusal(sessions, request | {"cursor": cursor}, "stale_cursor")


async def test_workout_uses_newest_ready_upload(sessions):
    """Like the dashboard track (review N1): an unready newer upload does not hide an older
    ready one; with none ready the workout answers track_not_ready."""
    from app.models.garmin_tracks import GarminTrack

    older, newer = fit_factory.track_activity(700), fit_factory.track_activity(700, endian=">")
    for data in (older, newer):
        await import_activity(sessions, data)
    stored = await fit_file_rows(sessions)
    rows = {
        "older": stored[hashlib.sha256(older).hexdigest()],
        "newer": stored[hashlib.sha256(newer).hexdigest()],
    }
    async with sessions.begin() as writer:
        for offset, name in enumerate(("older", "newer")):
            (await writer.get(RawHealthData, rows[name].id)).last_seen_at = T0 + timedelta(
                hours=offset
            )
        package = await writer.get(GarminTrack, (hashlib.sha256(newer).hexdigest(), 1))
        package.status = "invalid"
    files = {name: fit_descriptor(row)["payload"]["file_id"] for name, row in rows.items()}
    _, (workout_id,) = await fit_selectors(sessions)
    reply = await section_reply(sessions, track_section(workout_id, "track_summary"))
    assert reply["available"] is True
    assert reply["records"][0]["payload"]["file"]["file_id"] == files["older"]
    await unavailable(sessions, track_section(files["newer"], "track_summary"), "track_not_ready")
    async with sessions.begin() as writer:
        package = await writer.get(GarminTrack, (hashlib.sha256(older).hexdigest(), 1))
        package.status = "invalid"
    await unavailable(sessions, track_section(workout_id, "samples"), "track_not_ready")


async def test_too_many_links_never_tell_a_forged_or_hidden_selector_apart(sessions):
    """Review N2: the link limit is applied after the tag and membership checks, so a forged,
    hidden or unknown selector answers anchor_not_listed exactly like any other."""
    await import_activity(sessions, track_with_far_workouts(17))
    (file_id,), _ = await fit_selectors(sessions)
    first = fit_factory.START.date() - timedelta(days=2)
    listed = dated(first, provider="fit", data_type=FIT_EXERCISE.name)
    workouts = [
        item["evidence_id"]
        for item in await listing(sessions, listed | {"end_date": str(fit_factory.START.date())})
    ]
    assert len(workouts) == 18
    tag = file_id.rsplit(".", 1)[-1]
    forged = file_id[: -len(tag)] + ("0" if tag[0] != "0" else "1") + tag[1:]
    unknown = f"fit.{UUID(int=4_242)}.{tag}"
    for selector in (file_id, workouts[0]):
        await assert_refusal(
            sessions, track_section(selector, "track_summary"), "archive_record_unavailable"
        )

    def without_echo(reply):
        return {k: v for k, v in reply.items() if k not in ("file_id", "workout_id")}

    async def hidden(selector):
        reply = await unavailable(
            sessions, track_section(selector, "track_summary"), "anchor_not_listed"
        )
        return without_echo(reply)

    forged_workout = workouts[0][:-1] + ("0" if workouts[0][-1] != "0" else "1")
    files = [await hidden(forged), await hidden(unknown)]
    unknown_workout = f"raw.google.{UUID(int=4_243)}.{tag}"
    workout_replies = [await hidden(forged_workout), await hidden(unknown_workout)]
    async with sessions.begin() as writer:
        (await writer.get(RawHealthData, file_uuid(file_id))).is_quarantined = True
    files.append(await hidden(file_id))
    assert files[0] == files[1] == files[2]
    assert workout_replies[0] == workout_replies[1]


async def test_track_page_decompresses_its_section_a_fixed_number_of_times(sessions, monkeypatch):
    """Review N3: one pass over the section per page (laps also place their sample rows), the
    same for a short and a long track and for any number of columns."""
    import zlib
    from types import SimpleNamespace

    from app.services.providers import fit_track_columns

    opened = []

    def counted():
        opened.append(1)
        return zlib.decompressobj()

    monkeypatch.setattr(
        fit_track_columns, "zlib", SimpleNamespace(decompressobj=counted, error=zlib.error)
    )
    per_page = {}
    for points, seed in ((700, 1), (20_000, 2)):
        data = fit_factory.track_activity(points, seed=seed, pauses=((600, 900),), splits=(1_000,))
        file_id = await pg_free_track(sessions, data)
        for section in ("samples", "laps", "events"):
            request, cursor, counts = track_section(file_id, section), None, []
            while True:
                opened.clear()
                page = await read(
                    sessions, request if cursor is None else request | {"cursor": cursor}
                )
                counts.append(len(opened))
                if (cursor := page["next_cursor"]) is None:
                    break
            per_page[points, section] = set(counts)
    assert per_page[20_000, "samples"] == per_page[700, "samples"] == {1}, per_page
    assert per_page[20_000, "events"] == per_page[700, "events"] == {1}, per_page
    assert per_page[20_000, "laps"] == per_page[700, "laps"], per_page
    assert max(per_page[20_000, "laps"]) <= 4, per_page


async def pg_free_track(sessions, data):
    await import_activity(sessions, data)
    stored = await fit_file_rows(sessions)
    return fit_descriptor(stored[hashlib.sha256(data).hexdigest()])["payload"]["file_id"]


@pytest.mark.parametrize("piece", [1, 5, 37])
def test_track_section_scan_survives_any_piece_boundary(monkeypatch, piece):
    """The one-pass scan reads names and tokens split anywhere across decompressed pieces."""
    import zlib

    from app.services.providers import fit_track_columns
    from app.services.providers.fit_tracks import derive_track
    from app.services.providers.garmin_track_sources import StoredTrack
    from app.services.providers.umay_fit_sections import section_rows

    package = derive_track(fit_factory.track_activity(300, pauses=((600, 900),), splits=(900,)))
    stored = StoredTrack(
        package.samples, package.laps, package.events, package.summary, package.sample_count
    )
    expected = {
        name: json.loads(zlib.decompress(getattr(stored, name)))
        for name in ("samples", "laps", "events")
    }
    monkeypatch.setattr(fit_track_columns, "OUTPUT_PIECE", piece)
    for name, columns in expected.items():
        unbounded = (-float("inf"), float("inf"))
        rows = section_rows(stored, name, 0, unbounded)
        assert {key: rows.columns[key] for key in columns} == columns
        middle = section_rows(stored, name, 1, unbounded)
        assert {key: middle.columns[key] for key in columns} == {
            key: values[1:] for key, values in columns.items()
        }


def test_owner_verifier_is_named_with_every_policy_in_both_languages():
    """Review N4: the documents say how the owner runs the local verifier and which policy each
    delivered witness takes, including fit_file, which no descriptor names on the wire."""
    from app.services.umay import archive_evidence_verification as verification

    sources = _disclosure_sources()
    policies = {*verification._DIRECT, *verification._FIT, "plugin_health_fields_only"}
    for name in ("guide", "guide_tr"):
        text = sources[name]
        assert "check_archive_evidence(session, settings, witness, policy=policy)" in text, name
        for policy in policies:
            assert f"`{policy}`" in text, (name, policy)
    assert "`fit_file`" in sources["guide"].split("How to run it")[1]
    assert "`fit_file`" in sources["guide_tr"].split("Nasıl çalıştırılır")[1]
    for name in ("privacy", "privacy_tr"):
        assert "UMAY_TRANSFER.md" in sources[name] and "check_archive_evidence" in sources[name]


def unkeyed_fit_device_candidates(manufacturer, serial, product=123):
    """What the parent's devices reply exposed for one guessed FIT device: its package name,
    that name's hash and the 12-hex source fingerprint (the reviewer's serial search)."""
    from app.core.normalization import payload_hash
    from app.services.providers.fit_records import _source

    source = _source({0: 4, 1: manufacturer, 2: product, 3: serial, 4: fit_factory.STAMP}, "0" * 64)
    name = source["application"]["packageName"]
    fingerprint = payload_hash(source)
    return {name, name.rsplit(".", 1)[-1], fingerprint, fingerprint[:12]}


async def test_umay_fit_device_identity_is_keyed_and_the_dashboard_keeps_its_own(sessions):
    """Second review C1: a FIT device's id and fingerprints hash its device name, so Umay gets
    them keyed; the dashboard keeps its identity. Without key material the read refuses (P12a
    round 12b)."""
    from app.services.dashboard_views.devices import device_report

    settings = evidence_settings()
    await import_activity(sessions, fit_factory.activity(manufacturer=255, serial=4243))
    await import_activity(sessions, fit_factory.activity(manufacturer=1))
    from test_devices import archive as google_devices

    await google_devices(sessions)  # A watch, a phone and a scale with no FIT source.
    async with sessions() as session:
        dashboard = [dict(d) for d in (await device_report(session))["devices"]]
    fit_rows = [d for d in dashboard if FIT_EXERCISE.name in d["data_types"]]
    other_rows = [d for d in dashboard if d not in fit_rows]
    assert len(fit_rows) == 2 and other_rows
    # The dashboard's FIT ids are exactly the parent formula: 12 hex of the source fingerprint.
    for candidate in (
        unkeyed_fit_device_candidates(255, 4243),
        unkeyed_fit_device_candidates(1, 4242),
    ):
        assert any(row["id"] in candidate and row["application"] in candidate for row in fit_rows)

    async with sessions() as session:
        # Round 8: the key is applied to the full fingerprint; the dashboard shows 12 characters.
        stored = await session.scalars(select(RawSourceSighting.fingerprint).distinct())
        full = {value[:12]: value for value in stored}

    def keyed(value, *, key=settings):
        label = opaque_label("device", "fingerprint:" + full[value], settings=key)
        return label.removeprefix("device-")[:12]

    first = await read_health(sessions, {"action": "devices"}, settings=settings)
    again = await read_health(sessions, {"action": "devices"}, settings=settings)
    assert first["devices"] == again["devices"]  # Stable within one installation.

    def keyed_prints(row):
        return sorted(keyed(value) for value in row["fingerprints"])

    def expected_id(row):
        # Round 7: the id is the smallest keyed fingerprint of the device.
        return min(keyed_prints(row))

    by_old = {row["id"]: row for row in fit_rows}
    returned = [device for device in first["devices"] if FIT_EXERCISE.name in device["data_types"]]
    # Exactly the host FIT devices come back, each under its keyed id: nothing is skipped.
    assert sorted(device["id"] for device in returned) == sorted(map(expected_id, fit_rows))
    for device in returned:
        old = next(row for row in fit_rows if expected_id(row) == device["id"])
        assert device["fingerprints"] == sorted(keyed(value) for value in old["fingerprints"])
        assert device["id"] in device["fingerprints"]
        other = await read_health(sessions, {"action": "devices"}, settings=evidence_settings(b"x"))
        assert device["id"] not in {d["id"] for d in other["devices"]}
        # Restoring the parent's values gives the parent's row: nothing else moved.
        restored = device | {
            "id": old["id"],
            "fingerprints": old["fingerprints"],
            "application": old["application"],
        }
        assert restored == by_old[old["id"]]

    # Non-FIT devices are the dashboard's but for their keyed source-chain ids (finding 7).
    def dashboard_row(device):
        return next(r for r in other_rows if keyed_prints(r) == device["fingerprints"])

    sent = [d for d in first["devices"] if FIT_EXERCISE.name not in d["data_types"]]
    assert [d["id"] for d in sent] == [expected_id(dashboard_row(d)) for d in sent]
    assert [
        d | {"id": dashboard_row(d)["id"], "fingerprints": dashboard_row(d)["fingerprints"]}
        for d in sent
    ] == other_rows
    # The reviewer's search finds nothing: no guessed serial's unkeyed values appear anywhere.
    text = json.dumps(first)
    for serial in (*range(4_200, 4_300), 4_242, 4_243):
        for manufacturer in (1, 255):
            for value in unkeyed_fit_device_candidates(manufacturer, serial):
                assert value not in text, (manufacturer, serial)
    # Without key material: no device list at all, only the fixed refusal (P12a round 12b).
    missing = settings.model_copy(update={"app_ui_token": None, "app_env": "production"})
    bare = await read_health(sessions, {"action": "devices"}, settings=missing)
    assert bare == refusal("archive_record_unavailable")
    text = json.dumps(bare)
    for row in fit_rows:
        assert row["id"] not in text and all(value not in text for value in row["fingerprints"])


async def test_unmarked_records_never_send_a_fit_file_even_with_a_source_start(sessions):
    """Round 4 finding 4: the unmarked records read excludes the FIT file type itself; a file
    row that wrongly carries a source start still sends nothing of its body, name or digest."""
    body = base64.b64encode(b"synthetic fit bytes").decode()
    digest = hashlib.sha256(b"synthetic fit bytes").hexdigest()
    row = archive_row(
        77,
        {"name": f"garmin-fit:file:{digest}", FIT_FILE.json_key: {"sha256": digest, "body": body}},
        data_type=FIT_FILE.name,
        google_data_point_id=f"garmin-fit:file:{digest}",
    )
    await add_rows(sessions, row)
    request = {
        "action": "records",
        "data_type": FIT_FILE.name,
        "start_date": str(DAY),
        "end_date": str(DAY),
    }
    reply = await read_health(sessions, request)
    assert reply["records"] == [] and reply["next_offset"] is None
    text = json.dumps(reply)
    assert body not in text and digest not in text


async def test_unnamed_fit_workout_needs_the_current_keyed_witness(sessions):
    """Round 4 finding 3: a FIT workout whose body names no device is listed under a keyed
    witness too; the plain version digest, or a previous key's witness, is not listed."""
    settings, rotated = evidence_settings(), evidence_settings(b"synthetic rotation")
    await import_activity(sessions, fit_factory.track_activity(700))
    _, (named,) = await fit_selectors(sessions, settings)
    async with sessions.begin() as writer:
        raw = await writer.get(RawHealthData, file_uuid(named))
        body = json.loads(json.dumps(raw.raw_json))
        del body["dataSource"]["application"]["packageName"]
        raw.raw_json = body
        raw.payload_hash = hashlib.sha256(canonical(body)).hexdigest()
        unnamed = raw
    plain = plain_witness(unnamed)
    keyed = fit_witness("raw", unnamed.id, unnamed.payload_hash, settings=settings)
    listed = dated(fit_factory.START.date(), provider="fit", data_type=FIT_EXERCISE.name)
    (item,) = (await read_health(sessions, listed, settings=settings))["records"]
    assert item["evidence_id"] == keyed and item["representation"] == "raw"
    assert "packageName" not in json.dumps(item["payload"])
    summary = await section_reply(sessions, track_section(keyed, "samples"), settings)
    assert summary["available"] is True
    (file_id,), _ = await fit_selectors(sessions, settings)
    workouts = (await section_reply(sessions, track_section(file_id, "track_summary"), settings))[
        "records"
    ][0]["payload"]["workouts"]
    assert workouts == [keyed]
    await unavailable(sessions, track_section(plain, "samples"), "anchor_not_listed", settings)
    await unavailable(sessions, track_section(keyed, "samples"), "anchor_not_listed", rotated)


@pytest.mark.parametrize("quarantine", [True, False], ids=["quarantined", "displaced-only"])
async def test_displaced_workout_projection_fails_closed(sessions, quarantine):
    """Round 4 finding 2: when a durable file link no longer reaches its workout (another
    writer took the normalized session), the workout's quarantine cannot be established, so
    the file's track is withheld; a file with no link at all stays readable."""
    await import_activity(sessions, track_with_far_workouts())
    (file_id,), workouts = await fit_selectors(sessions)
    far, near = await far_and_near_workouts(sessions)
    near_id = next(w for w in workouts if file_uuid(w) == near.id)
    requests = [
        track_section(selector, section)
        for selector in (file_id, near_id)
        for section in ("track_summary", "samples")
    ]
    for request in requests:
        assert (await section_reply(sessions, request))["available"] is True
    async with sessions.begin() as writer:
        cell = await writer.scalar(
            select(ExerciseSession).where(
                ExerciseSession.google_data_point_id == far.google_data_point_id
            )
        )
        # Another writer's projection now holds the row: the durable link finds no workout.
        cell.provider = GOOGLE
        cell.source_record_id = "synthetic:other-writer"
        if quarantine:
            (await writer.get(RawHealthData, far.id)).is_quarantined = True
    for request in requests:
        await unavailable(sessions, request, "withheld_quarantine_overlap")


@pytest.mark.parametrize(
    "damage",
    [
        "extra_column",
        "word_in_numbers",
        "number_in_actions",
        "bounds_object",
        "bounds_three",
        "text_distance",
    ],
)
async def test_section_boundary_refuses_an_inconsistent_package(sessions, damage):
    """Round 4 finding 5: only the method's columns, value kinds and numeric summary fields
    leave; a package that holds anything else is refused, not passed through."""
    import zlib

    from app.models.garmin_tracks import GarminTrack

    data = fit_factory.track_activity(50, pauses=((100, 200),))
    await import_activity(sessions, data)
    (file_id,), _ = await fit_selectors(sessions)
    async with sessions.begin() as writer:
        row = await writer.get(GarminTrack, (hashlib.sha256(data).hexdigest(), 1))
        samples = json.loads(zlib.decompress(row.samples))
        events = json.loads(zlib.decompress(row.events))
        summary = dict(row.summary)
        if damage == "extra_column":
            samples["device_serial"] = [4243] * len(samples["time"])
        elif damage == "word_in_numbers":
            samples["heart_rate"][0] = "pause"
        elif damage == "number_in_actions":
            events["action"][0] = 7
        elif damage == "bounds_object":
            summary["bounds"] = {"note": "synthetic private text"}
        elif damage == "bounds_three":
            summary["bounds"] = summary["bounds"][:3]
        else:
            summary["distance"] = "synthetic private text"
        row.samples = zlib.compress(json.dumps(samples, separators=(",", ":")).encode())
        row.events = zlib.compress(json.dumps(events, separators=(",", ":")).encode())
        row.summary = summary
    section = {
        "extra_column": "samples",
        "word_in_numbers": "samples",
        "number_in_actions": "events",
    }.get(damage, "track_summary")
    await assert_refusal(sessions, track_section(file_id, section), "archive_record_unavailable")


@pytest.mark.parametrize("body", ["!!!!", "base64-of-other-bytes"])
async def test_section_refuses_a_file_whose_body_fails_its_digest(sessions, body):
    """Round 4 finding 8: a ready track is never served for a file whose stored body is not
    strict base64 or does not decode to its stored SHA-256."""
    data = fit_factory.track_activity(50)
    await import_activity(sessions, data)
    (file_id,), (workout_id,) = await fit_selectors(sessions)
    (row,) = (await fit_file_rows(sessions)).values()
    stored = base64.b64encode(b"synthetic other bytes").decode() if body != "!!!!" else body
    async with sessions.begin() as writer:
        raw = await writer.get(RawHealthData, row.id)
        raw.raw_json = raw.raw_json | {
            FIT_FILE.json_key: raw.raw_json[FIT_FILE.json_key] | {"body": stored}
        }
    for selector in (file_id, workout_id):
        for section in ("track_summary", "samples"):
            await assert_refusal(
                sessions, track_section(selector, section), "archive_record_unavailable"
            )


async def test_track_cursor_binds_time_origin_and_lap_sample_positions(sessions):
    """Round 4 (non-blocking): a rebuilt summary that moves only the time origin, or samples
    that move only the laps' sample positions, make an open walk stale."""
    import zlib

    from app.models.garmin_tracks import GarminTrack

    splits = tuple(range(10, 29_990, 10))  # About 3,000 laps: more than one page.
    data = fit_factory.track_activity(3_000, intervals=[10], splits=splits)
    await import_activity(sessions, data)
    (file_id,), _ = await fit_selectors(sessions)
    key = (hashlib.sha256(data).hexdigest(), 1)
    laps = await read(sessions, track_section(file_id, "laps"))
    assert laps["next_cursor"], "the lap fixture must span pages"
    async with sessions.begin() as writer:
        row = await writer.get(GarminTrack, key)
        stored = json.loads(zlib.decompress(row.samples))
        # Same count; each lap now starts one sample earlier (10 s laps, samples moved by 11 s).
        stored["time"] = [value + 11 for value in stored["time"]]
        row.samples = zlib.compress(json.dumps(stored, separators=(",", ":")).encode())
    await assert_refusal(
        sessions, track_section(file_id, "laps", cursor=laps["next_cursor"]), "stale_cursor"
    )
    data_long = fit_factory.track_activity(7_000, seed=3)
    await import_activity(sessions, data_long)
    stored = await fit_file_rows(sessions)
    long_id = fit_descriptor(stored[hashlib.sha256(data_long).hexdigest()])["payload"]["file_id"]
    page = await read(sessions, track_section(long_id, "samples"))
    assert page["next_cursor"]
    async with sessions.begin() as writer:
        row = await writer.get(GarminTrack, (hashlib.sha256(data_long).hexdigest(), 1))
        moved = datetime.fromisoformat(row.summary["start_time"]) + timedelta(days=1)
        row.summary = row.summary | {"start_time": moved.isoformat()}
    await assert_refusal(
        sessions, track_section(long_id, "samples", cursor=page["next_cursor"]), "stale_cursor"
    )


async def test_google_chain_device_ids_are_keyed_at_the_umay_boundary(sessions):
    """Round 4 finding 7 (owner default): a Google or Health Connect device's id and
    fingerprints hash its whole stored dataSource, hidden members included, so Umay receives
    them keyed; the dashboard keeps its own. Without key material the read refuses (P12a
    round 12b)."""
    from test_devices import NOW, chains, span

    from app.parsers.identity import source_fingerprint
    from app.services.dashboard_views.devices import device_report
    from app.services.identities import source_chain_repository as repository

    def band(hidden):
        # An unsuffixed package and a member the reply never shows, with two possible values.
        return {
            "platform": "FITBIT",
            "recordingMethod": "AUTOMATIC",
            "device": {"displayName": "Synthetic Band", "formFactor": "WATCH", "hidden": hidden},
            "application": {"packageName": "com.example.band"},
        }

    source = band("B")
    found = {"steps": chains((source, span(source, NOW - timedelta(days=2), NOW, NOW)))}
    async with sessions() as session:
        for data_type, value in found.items():
            await repository.write_spans(session, data_type, value.spans, NOW)
        await session.commit()
        (dashboard,) = [dict(d) for d in (await device_report(session))["devices"]]
    public = {source_fingerprint(band(value)) for value in ("A", "B")}
    assert dashboard["id"] == source_fingerprint(source)[:12]
    settings, other = evidence_settings(), evidence_settings(b"synthetic rotation")
    keyed = opaque_label("device", "fingerprint:" + source_fingerprint(source), settings=settings)[
        7:19
    ]
    first = await read_health(sessions, {"action": "devices"}, settings=settings)
    (device,) = first["devices"]
    assert (device["id"], device["fingerprints"]) == (keyed, [keyed])
    assert device | {"id": dashboard["id"], "fingerprints": dashboard["fingerprints"]} == dashboard
    again = await read_health(sessions, {"action": "devices"}, settings=settings)
    assert again["devices"] == first["devices"]  # Stable within one installation.
    rotated = (await read_health(sessions, {"action": "devices"}, settings=other))["devices"][0]
    assert rotated["id"] != keyed
    for reply in (first, rotated):
        text = json.dumps(reply)
        for digest in public:
            assert digest not in text and digest[:12] not in text
    missing = settings.model_copy(update={"app_ui_token": None, "app_env": "production"})
    bare = await read_health(sessions, {"action": "devices"}, settings=missing)
    assert bare == refusal("archive_record_unavailable")


DAMAGED_SECTIONS = {
    # The reviewer's example: a column hidden inside a private object at a lower level.
    "nested_object": (
        "events",
        lambda text: text[:-1] + ',"private":{"time":[37],"action":["pause"]}}',
    ),
    "only_nested": ("events", lambda text: '{"private":{"time":[37],"action":["pause"]}}'),
    "duplicate_column": ("events", lambda text: text[:-1] + ',"time":[37]}'),
    "trailing_bytes": ("events", lambda text: text + "x"),
    "unclosed": ("events", lambda text: text[:-1]),
    "whitespace": ("events", lambda text: text.replace(":[", ": [", 1)),
    "word_far_outside_window": (
        "samples",
        lambda text: _swap_token(text, "heart_rate", 6_500, '"pause"'),
    ),
    "number_too_large": ("samples", lambda text: _swap_token(text, "heart_rate", 6_500, "1e999")),
    "long_integer": ("samples", lambda text: _swap_token(text, "heart_rate", 6_500, "9" * 400)),
    "nan_word": ("samples", lambda text: _swap_token(text, "speed", 6_500, "NaN")),
    "short_column": ("samples", lambda text: _swap_token(text, "cadence", 6_500, None)),
    "object_token": ("samples", lambda text: _swap_token(text, "power", 3, '{"a":1}')),
    "null_time": ("samples", lambda text: _swap_token(text, "time", 6_500, "null")),
}


def _swap_token(text, column, index, token):
    """``text`` with the token at ``index`` of ``column`` replaced (``None``: removed)."""
    start = text.index(f'"{column}":[') + len(f'"{column}":[')
    end = text.index("]", start)
    values = text[start:end].split(",")
    if token is None:
        del values[index]
    else:
        values[index] = token
    return text[:start] + ",".join(values) + text[end:]


@pytest.mark.parametrize("damage", sorted(DAMAGED_SECTIONS))
async def test_section_parses_only_the_top_level_columns_and_checks_every_token(sessions, damage):
    """Round 5 finding 5: a section is the stored top-level column object, nothing else; every
    token of the section is checked, not only those of the requested rows."""
    import zlib

    from app.models.garmin_tracks import GarminTrack

    data = fit_factory.track_activity(7_000, pauses=((600, 900),))
    await import_activity(sessions, data)
    (file_id,), _ = await fit_selectors(sessions)
    section, damaged = DAMAGED_SECTIONS[damage]
    async with sessions.begin() as writer:
        row = await writer.get(GarminTrack, (hashlib.sha256(data).hexdigest(), 1))
        text = zlib.decompress(getattr(row, section)).decode()
        setattr(row, section, zlib.compress(damaged(text).encode()))
    # The first page alone: the damage lies far outside its rows in several cases.
    await assert_refusal(sessions, track_section(file_id, section), "archive_record_unavailable")


async def add_fit_file_with_body(sessions, template_data, number, body, content):
    """A file row whose stored body is ``body`` and whose recorded digest is ``content``,
    with the template's ready package under that digest: only the body differs."""
    from app.models.garmin_tracks import GarminTrack

    name = f"garmin-fit:file:{content}"
    payload = {
        "name": name,
        FIT_FILE.json_key: {
            "sha256": content,
            "encoding": "base64",
            "body": body,
            "parserVersion": 1,
        },
    }
    row = archive_row(
        number, payload, data_type=FIT_FILE.name, google_data_point_id=name, source_start_time=None
    )
    async with sessions.begin() as writer:
        template = await writer.get(GarminTrack, (hashlib.sha256(template_data).hexdigest(), 1))
        writer.add(row)
        writer.add(
            GarminTrack(
                source_sha256=content,
                method_version=1,
                status="ready",
                samples=template.samples,
                laps=template.laps,
                events=template.events,
                summary=template.summary,
                sample_count=template.sample_count,
            )
        )
    return fit_descriptor(row)["payload"]["file_id"]


@pytest.mark.parametrize(
    "body", ["json_true", "over_limit", "under_limit", "unpaired_surrogate", "non_ascii"]
)
async def test_section_body_must_be_a_string_of_at_most_the_fit_limit(sessions, body):
    """Round 5 item 8a: the body must be a JSON string (PostgreSQL would read a boolean as the
    text "true") whose exact decoded size is at most MAX_FIT_BYTES, checked before decoding;
    the same answer on both engines and for every section."""
    from app.core.fit import MAX_FIT_BYTES

    data = fit_factory.track_activity(50)
    await import_activity(sessions, data)
    if body == "json_true":
        stored, content = True, hashlib.sha256(base64.b64decode("true")).hexdigest()
    elif body in ("unpaired_surrogate", "non_ascii"):
        # Round 6: text that is not ASCII is refused like any other invalid body. The stored
        # JSON holds the escape itself, as another writer could store it; PostgreSQL already
        # rejects an unpaired surrogate when the JSON is stored.
        content = hashlib.sha256(b"\0\0\0").hexdigest()
        file_id = await add_fit_file_with_body(sessions, data, 81, "AAAA", content)
        escape = "\\ud800" if body == "unpaired_surrogate" else "\\u00e9"
        postgres = sessions.kw["bind"].dialect.name == "postgresql"
        async with sessions() as reader:
            row = await reader.get(RawHealthData, file_uuid(file_id))
            text = json.dumps(row.raw_json).replace('"AAAA"', f'"{escape}AAA"')
        value = cast(literal(text), JSONB) if postgres else literal(text)
        change = sql_update(RawHealthData).where(RawHealthData.id == file_uuid(file_id))
        if body == "unpaired_surrogate" and postgres:
            with pytest.raises(DBAPIError):
                async with sessions.begin() as writer:
                    await writer.execute(change.values(raw_json=value))
            return
        async with sessions.begin() as writer:
            await writer.execute(change.values(raw_json=value))
        for section in TRACK_SECTIONS:
            await assert_refusal(
                sessions, track_section(file_id, section), "archive_record_unavailable"
            )
        return
    else:
        raw = bytes(MAX_FIT_BYTES + (1 if body == "over_limit" else 0))
        stored, content = base64.b64encode(raw).decode(), hashlib.sha256(raw).hexdigest()
    file_id = await add_fit_file_with_body(sessions, data, 81, stored, content)
    for section in TRACK_SECTIONS:
        if body == "under_limit":
            reply = await section_reply(sessions, track_section(file_id, section))
            assert reply["available"] is True
        else:
            await assert_refusal(
                sessions, track_section(file_id, section), "archive_record_unavailable"
            )


async def test_integrity_check_hashes_only_the_admitted_selected_file(sessions, monkeypatch):
    """Round 5 item 8b: the body digest is computed once per read, for the selected file only,
    after its tag and membership are checked, and only a comparison bit reaches the
    application; a forged, unknown or crowded selector costs no hash."""
    from app.services.umay import archive_sections

    engine = sessions.kw["bind"].sync_engine
    hashing: list[str] = []

    def observe(_conn, _cursor, statement, *_args):
        if "archive_fit_body_digest" in statement or "sha256(decode" in statement:
            hashing.append(statement)

    older, newer = fit_factory.track_activity(700), fit_factory.track_activity(700, endian=">")
    for data in (older, newer):
        await import_activity(sessions, data)
    (file_a, _), (workout,) = await fit_selectors(sessions)
    await import_activity(sessions, track_with_far_workouts(17, seed=5))
    stored_rows = await fit_file_rows(sessions)
    digests = set(stored_rows)
    crowded = next(
        fit_descriptor(row)["payload"]["file_id"]
        for digest, row in stored_rows.items()
        if digest not in {hashlib.sha256(older).hexdigest(), hashlib.sha256(newer).hexdigest()}
    )
    forged = file_a[:-1] + ("0" if file_a[-1] != "0" else "1")
    unknown = f"fit.{UUID(int=9_999)}.{file_a.rsplit('.', 1)[-1]}"
    packages = []
    original = archive_sections._Package

    def captured(*args, **kwargs):
        packages.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(archive_sections, "_Package", captured)
    event.listen(engine, "before_cursor_execute", observe)
    try:
        counts = {}
        for name, selector in (
            ("file", file_a),
            ("workout", workout),
            ("forged", forged),
            ("unknown", unknown),
            ("crowded", crowded),
        ):
            hashing.clear()
            reply = await read(sessions, track_section(selector, "samples"))
            counts[name] = len(hashing)
            assert not any(digest in json.dumps(reply) for digest in digests)
            if name in ("file", "workout"):
                (statement,) = hashing
                assert "p12_package" in statement  # Hashed with the selected file's package.
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert counts == {"file": 1, "workout": 1, "forged": 0, "unknown": 0, "crowded": 0}, counts
    # The application receives one comparison bit per read, never a digest.
    assert packages
    for args, kwargs in packages:
        values = [*args, *kwargs.values()]
        assert not any(isinstance(v, str) and v in digests for v in values)
        assert any(v is True for v in values)


@pytest.mark.parametrize("anchor", ["workout", "file"])
async def test_malformed_stored_digest_is_an_unlisted_anchor(sessions, anchor):
    """Round 5 item 3: a row whose stored version digest is not 64 lowercase hex characters
    cannot be signed, so it is not listed: any selector naming it answers exactly like an
    unknown one, and a sibling summary omits its unusable witness."""
    await import_activity(sessions, track_with_far_workouts())
    (file_id,), workouts = await fit_selectors(sessions)
    far, near = await far_and_near_workouts(sessions)
    near_id = next(w for w in workouts if file_uuid(w) == near.id)
    target = far.id if anchor == "workout" else file_uuid(file_id)
    async with sessions.begin() as writer:
        raw = await writer.get(RawHealthData, target)
        if anchor == "workout":
            body = json.loads(json.dumps(raw.raw_json))
            del body["dataSource"]["application"]["packageName"]
            raw.raw_json = body
        raw.payload_hash = "g" * 64
    tag = file_id.rsplit(".", 1)[-1]
    prefix = "raw.google" if anchor == "workout" else "fit"
    selectors = [f"{prefix}.{target}.{tag}", f"{prefix}.{UUID(int=4_321)}.{tag}"]

    def without_echo(reply):
        return {k: v for k, v in reply.items() if k not in ("file_id", "workout_id")}

    replies = [
        without_echo(await unavailable(sessions, track_section(s, "samples"), "anchor_not_listed"))
        for s in selectors
    ]
    assert replies[0] == replies[1]
    if anchor == "workout":
        summary = await section_reply(sessions, track_section(file_id, "track_summary"))
        assert summary["records"][0]["payload"]["workouts"] == [near_id]
    else:
        await unavailable(
            sessions, track_section(near_id, "track_summary"), "no_verified_file_link"
        )


def _visible_order(rows):
    return sorted(rows, key=lambda row: json.dumps(row, sort_keys=True, default=str))


async def test_tied_chain_devices_are_ordered_by_what_the_reply_shows(sessions):
    """Round 5 item 7: two host devices tied on status, last data and name are ordered by
    their projected (keyed) fields, never by their unkeyed fingerprints, so a known comparison
    row cannot tell them apart by position; the dashboard keeps its own order."""
    from test_devices import NOW, chains, span

    from app.services.dashboard_views.devices import device_report
    from app.services.identities import source_chain_repository as repository

    settings = evidence_settings()

    def band(hidden):
        return {
            "platform": "FITBIT",
            "recordingMethod": "AUTOMATIC",
            "device": {"displayName": "Synthetic Band", "formFactor": "WATCH", "hidden": hidden},
            "application": {"packageName": "com.example.band"},
        }

    # Pick hidden values whose dashboard (fingerprint) order differs from the keyed order.
    from app.parsers.identity import source_fingerprint

    def keyed(source):
        value = source_fingerprint(source)
        return opaque_label("device", "fingerprint:" + value, settings=settings)[7:19]

    pair = next(
        (band(f"A{i}"), band(f"B{i}"))
        for i in range(64)
        if (source_fingerprint(band(f"A{i}")) < source_fingerprint(band(f"B{i}")))
        != (keyed(band(f"A{i}")) < keyed(band(f"B{i}")))
    )
    found = {"steps": chains(*((s, span(s, NOW - timedelta(days=2), NOW, NOW)) for s in pair))}
    async with sessions() as session:
        for data_type, value in found.items():
            await repository.write_spans(session, data_type, value.spans, NOW)
        await session.commit()
        dashboard = [dict(d) for d in (await device_report(session))["devices"]]
    assert [d["id"] for d in dashboard] == sorted(d["id"] for d in dashboard)
    umay = (await read_health(sessions, {"action": "devices"}, settings=settings))["devices"]
    assert [d["id"] for d in umay] == [d["id"] for d in _visible_order(umay)]
    # The dashboard lists the pair in raw fingerprint order; Umay does not follow it.
    assert [d["id"] for d in umay] != [keyed(s) for s in sorted(pair, key=source_fingerprint)]


async def test_parent_issued_fit_byte_cursor_is_refused(sessions):
    """A byte cursor the pre-P12a parent actually issued for a device-named FIT record (frozen
    bytes, not re-sealed with today's codec) is refused: its record is now labelled."""
    from pathlib import Path

    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "archive_parent_fit_byte_cursor.json").read_text()
    )
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_ui_token=hashlib.sha256(b"P12a frozen parent FIT byte cursor").hexdigest(),
    )
    body = {
        "dataSource": {"application": {"packageName": "fit." + "a" * 64}},
        "notes": "€" * 22_000,
    }
    row = archive_row(90, body, data_type=FIT_EXERCISE.name)
    await add_rows(sessions, row)
    assert fixture["parent_evidence_id"] == plain_witness(row)
    request = dated(provider="fit", data_type=FIT_EXERCISE.name)
    reply = await read_health(sessions, request | {"cursor": fixture["token"]}, settings=settings)
    assert reply == PROTOCOL | {"error": "archive_page_refused", "code": "invalid_cursor"}
    # The same request without the frozen cursor serves the labelled record under a keyed id.
    (item,) = (await read_health(sessions, request, settings=settings))["records"]
    assert item["evidence_id"] != fixture["parent_evidence_id"]
    assert item["payload_policy"] == "fit_device_names_keyed"


LAP_SAMPLE_DAMAGE = {
    # The reviewer's example: a private nested time array ahead of the top-level one.
    "nested_time_first": lambda text: '{"private":{"time":[0,1,20]},' + text[1:],
    "nested_time_only": lambda text: '{"private":{"time":[0,1,20]}}',
    "nested_time_after": lambda text: text[:-1] + ',"private":{"time":[0,1,20]}}',
    "time_short": lambda text: _swap_token(text, "time", 6_500, None),
    "time_word": lambda text: _swap_token(text, "time", 6_500, '"pause"'),
    "time_null": lambda text: _swap_token(text, "time", 6_500, "null"),
    "other_column_damaged": lambda text: _swap_token(text, "heart_rate", 6_500, '"pause"'),
    "trailing_bytes": lambda text: text + "x",
}


@pytest.mark.parametrize("damage", sorted(LAP_SAMPLE_DAMAGE))
async def test_lap_indices_come_from_the_validated_top_level_sample_times(sessions, damage):
    """Round 6 finding 5: a laps page places each lap on the sample rows through the samples'
    validated top-level time column, whose count must equal the stored sample count. Damage
    anywhere in the samples package refuses the laps read; nothing nested can move an index."""
    import zlib

    from app.models.garmin_tracks import GarminTrack

    data = fit_factory.track_activity(7_000, pauses=((600, 900),), splits=(1_000, 4_000, 9_000))
    await import_activity(sessions, data)
    (file_id,), _ = await fit_selectors(sessions)
    intact = await section_reply(sessions, track_section(file_id, "laps"))
    assert intact["records"][0]["payload"]["columns"]["start_index"][1:]
    async with sessions.begin() as writer:
        row = await writer.get(GarminTrack, (hashlib.sha256(data).hexdigest(), 1))
        text = zlib.decompress(row.samples).decode()
        row.samples = zlib.compress(LAP_SAMPLE_DAMAGE[damage](text).encode())
    await assert_refusal(sessions, track_section(file_id, "laps"), "archive_record_unavailable")


@pytest.mark.parametrize(
    "body, package, expected",
    [
        ("invalid", "none", "archive_record_unavailable"),
        ("invalid", "invalid", "archive_record_unavailable"),
        ("invalid", "ready", "archive_record_unavailable"),
        ("mismatch", "none", "archive_record_unavailable"),
        ("valid", "none", "track_not_ready"),
        ("valid", "invalid", "track_not_ready"),
    ],
)
async def test_selected_file_integrity_precedes_track_readiness(sessions, body, package, expected):
    """Round 6: a listed file selected by its tag is checked before its package is: a body that
    is not strict base64 or does not decode to the stored digest refuses the read whether or not
    a package exists (as documented and as before); an intact file without a ready
    package answers track_not_ready."""
    from app.models.garmin_tracks import GarminTrack

    data = fit_factory.track_activity(50)
    await import_activity(sessions, data)
    raw = b"synthetic FIT body"
    content = hashlib.sha256(raw).hexdigest()
    stored = {
        "invalid": "!!!!",
        "mismatch": base64.b64encode(b"another body").decode(),
        "valid": base64.b64encode(raw).decode(),
    }[body]
    file_id = await add_fit_file_with_body(sessions, data, 83, stored, content)
    async with sessions.begin() as writer:
        track = await writer.get(GarminTrack, (content, 1))
        if package == "none":
            await writer.delete(track)
        elif package == "invalid":
            track.status = "invalid"
    for section in TRACK_SECTIONS:
        request = track_section(file_id, section)
        if expected == "track_not_ready":
            await unavailable(sessions, request, "track_not_ready")
        else:
            await assert_refusal(sessions, request, expected)


TIME_DAMAGE = {
    # The writer always stores an event's timestamp; laps may lack one.
    "event_time_null": ("events", "events", lambda t: _swap_token(t, "time", 0, "null")),
    "event_time_huge": ("events", "events", lambda t: _swap_token(t, "time", 0, "1e18")),
    "sample_time_huge": ("samples", "samples", lambda t: _swap_token(t, "time", 6_500, "1e308")),
    "sample_time_far_back": (
        "samples",
        "samples",
        lambda t: _swap_token(t, "time", 6_500, "-99999999999999"),
    ),
    "lap_time_huge": ("laps", "laps", lambda t: _swap_token(t, "time", 1, "1e308")),
    "lap_start_huge": ("laps", "laps", lambda t: _swap_token(t, "start_time", 2, "1e308")),
    # A laps read also reads the sample times that place each lap.
    "sample_time_huge_for_laps": (
        "samples",
        "laps",
        lambda t: _swap_token(t, "time", 6_500, "1e308"),
    ),
}


@pytest.mark.parametrize("damage", sorted(TIME_DAMAGE))
async def test_section_times_must_be_present_where_written_and_representable(sessions, damage):
    """Round 6: an event row without a time is refused, and so is any time offset that does not
    name a representable instant from the track's origin (1e308 is finite but overflows), in
    every row of the section, not only the page's first and last."""
    import zlib

    from app.models.garmin_tracks import GarminTrack

    data = fit_factory.track_activity(7_000, pauses=((600, 900),), splits=(1_000, 4_000, 9_000))
    await import_activity(sessions, data)
    (file_id,), _ = await fit_selectors(sessions)
    stored_section, read_section_name, damaged = TIME_DAMAGE[damage]
    async with sessions.begin() as writer:
        row = await writer.get(GarminTrack, (hashlib.sha256(data).hexdigest(), 1))
        text = zlib.decompress(getattr(row, stored_section)).decode()
        setattr(row, stored_section, zlib.compress(damaged(text).encode()))
    await assert_refusal(
        sessions, track_section(file_id, read_section_name), "archive_record_unavailable"
    )


@pytest.mark.parametrize("field", ["elapsed_seconds"])
async def test_summary_span_must_be_representable(sessions, field):
    """Round 6: the package's elapsed time sets the span checked against quarantine; a finite
    value that overflows the instant refuses every section read with the fixed error."""
    from app.models.garmin_tracks import GarminTrack

    data = fit_factory.track_activity(50)
    await import_activity(sessions, data)
    (file_id,), _ = await fit_selectors(sessions)
    async with sessions.begin() as writer:
        row = await writer.get(GarminTrack, (hashlib.sha256(data).hexdigest(), 1))
        row.summary = row.summary | {field: 1e308}
    for section in TRACK_SECTIONS:
        await assert_refusal(
            sessions, track_section(file_id, section), "archive_record_unavailable"
        )


async def test_lap_times_stay_nullable(sessions):
    """Round 6: a lap without an end time (the writer omits it when the FIT lap has none) is
    still served, with a null index."""
    import zlib

    from app.models.garmin_tracks import GarminTrack

    data = fit_factory.track_activity(700, splits=(1_000,))
    await import_activity(sessions, data)
    (file_id,), _ = await fit_selectors(sessions)
    async with sessions.begin() as writer:
        row = await writer.get(GarminTrack, (hashlib.sha256(data).hexdigest(), 1))
        text = zlib.decompress(row.laps).decode()
        row.laps = zlib.compress(_swap_token(text, "time", 0, "null").encode())
    reply = await section_reply(sessions, track_section(file_id, "laps"))
    columns = reply["records"][0]["payload"]["columns"]
    assert columns["time"][0] is None and columns["end_index"][0] is None


def _scripted_save(replies):
    """A ``save`` for the golden generator's channel walk that answers from ``replies``."""
    chunk = {"representation": "json_chunk", "payload": {"chunk_cursor": "next"}}
    default = PROTOCOL | {"records": [chunk], "next_cursor": "next"}

    async def save(_sessions, name, _request, _original=None):
        return replies.get(name, default)

    return save


def _refused(code):
    return PROTOCOL | {"error": "archive_page_refused", "code": code}


GENERATOR_REPLIES = {
    # (provider, parent mode, injected replies, accepted)
    "fresh_ok": ("google", False, {}, True),
    "fresh_second_refused": (
        "google",
        False,
        {"chunk_second": _refused("invalid_cursor")},
        False,
    ),
    "fresh_fit_second_refused": (
        "fit",
        False,
        {"chunk_second": _refused("invalid_cursor")},
        False,
    ),
    "fresh_resume_not_a_chunk": (
        "fit",
        False,
        {
            "chunk_resume": PROTOCOL
            | {"records": [{"representation": "json_descriptor", "payload": {"chunk_cursor": "x"}}]}
        },
        False,
    ),
    "fresh_second_not_a_chunk": (
        "google",
        False,
        {"chunk_second": PROTOCOL | {"records": [{"representation": "json_descriptor"}]}},
        False,
    ),
    "parent_fit_ok": (
        "fit",
        True,
        {"chunk_resume": _refused("stale_cursor"), "chunk_second": _refused("stale_cursor")},
        True,
    ),
    "parent_fit_second_other_code": (
        "fit",
        True,
        {"chunk_resume": _refused("stale_cursor"), "chunk_second": _refused("invalid_cursor")},
        False,
    ),
    "parent_fit_second_served": (
        "fit",
        True,
        {"chunk_resume": _refused("stale_cursor")},
        False,
    ),
    "parent_fit_refusal_with_extra": (
        "fit",
        True,
        {
            "chunk_resume": _refused("stale_cursor") | {"records": []},
            "chunk_second": _refused("stale_cursor"),
        },
        False,
    ),
    "parent_google_second_refused": (
        "google",
        True,
        {"chunk_second": _refused("stale_cursor")},
        False,
    ),
}


@pytest.mark.parametrize("case", sorted(GENERATOR_REPLIES))
async def test_golden_generator_accepts_only_chunks_and_the_frozen_fit_refusal(case):
    """Round 6: the frozen-wire generator requires a json_chunk on every successful byte
    resumption (the final chunk_second included) and, on a frozen FIT resumption, exactly the
    stale_cursor refusal, for both steps of the walk."""
    from support.archive_wire_goldens import channel

    provider, with_parent, replies, accepted = GENERATOR_REPLIES[case]
    names = ("inventory_resume", "record_resume", "query_mismatch", "chunk_resume", "chunk_second")
    parent = {(provider, name): f"parent-{name}" for name in names} if with_parent else None
    walk = channel(None, provider, "synthetic-type", _scripted_save(replies), parent)
    if accepted:
        await walk
    else:
        with pytest.raises(AssertionError):
            await walk


@pytest.mark.parametrize(
    "start, elapsed",
    [
        ("9999-12-31T22:00:00-01:00", 3_600),  # The end is past the calendar in UTC.
        ("9999-12-31T23:30:00-01:00", 0),  # The start itself is past it in UTC.
        ("0001-01-01T00:30:00+01:00", 60),  # The start is before it in UTC.
    ],
)
async def test_track_start_and_end_must_be_representable_in_utc(sessions, start, elapsed):
    """Round 7: the stored start is read in UTC and both ends of the span are checked inside the
    refusal guard; a start whose UTC instant (or end) leaves the calendar refuses every section
    with the fixed error instead of overflowing while the page is written."""
    from app.models.garmin_tracks import GarminTrack

    data = fit_factory.track_activity(50)
    await import_activity(sessions, data)
    (file_id,), _ = await fit_selectors(sessions)
    async with sessions.begin() as writer:
        row = await writer.get(GarminTrack, (hashlib.sha256(data).hexdigest(), 1))
        row.summary = row.summary | {"start_time": start, "elapsed_seconds": elapsed}
    for section in TRACK_SECTIONS:
        await assert_refusal(
            sessions, track_section(file_id, section), "archive_record_unavailable"
        )


STREAM_DAMAGE = {
    "trailer_cut": lambda blob: blob[:-1],
    "second_stream": lambda blob: blob + zlib_compress(b'{"time":[1]}'),
    "trailing_byte": lambda blob: blob + b"\0",
}


def zlib_compress(data):
    import zlib

    return zlib.compress(data)


@pytest.mark.parametrize("damage", sorted(STREAM_DAMAGE))
@pytest.mark.parametrize(
    "stored, read",
    [
        ("samples", "samples"),
        ("samples", "laps"),
        ("laps", "laps"),
        ("events", "events"),
    ],
)
async def test_section_package_must_be_one_complete_compressed_stream(
    sessions, stored, read, damage
):
    """Round 7: each column set is exactly one zlib stream read to its end: a cut trailer
    (the checksum unchecked), a second stream or any byte after the first refuses the read,
    including a laps read that places its laps on the sample times."""
    from app.models.garmin_tracks import GarminTrack

    data = fit_factory.track_activity(700, pauses=((600, 900),), splits=(1_000,))
    await import_activity(sessions, data)
    (file_id,), _ = await fit_selectors(sessions)
    await section_reply(sessions, track_section(file_id, read))  # Served while intact.
    async with sessions.begin() as writer:
        row = await writer.get(GarminTrack, (hashlib.sha256(data).hexdigest(), 1))
        setattr(row, stored, STREAM_DAMAGE[damage](getattr(row, stored)))
    await assert_refusal(sessions, track_section(file_id, read), "archive_record_unavailable")


_READ_PIECES = """
import sys
from app.services.providers.fit_track_columns import TrackFormatError, pieces

try:
    sys.stdout.write("".join(pieces(open(sys.argv[1], "rb").read())))
except TrackFormatError:
    sys.stdout.write("refused")
"""


@pytest.mark.parametrize("damage", sorted(STREAM_DAMAGE))
def test_shared_decompression_ends_on_any_stored_bytes(damage, tmp_path):
    """Round 7 sibling: the shared reader of a stored column set (dashboard and Umay) stops at
    the end of the first stream instead of looping when bytes follow it; the dashboard keeps
    reading what that stream holds, Umay's strict read refuses. The reader runs in a child
    process so that a reader that never returns fails the test instead of hanging it."""
    import subprocess
    import sys
    from pathlib import Path

    from app.services.providers.fit_track_columns import TrackFormatError, pieces
    from app.services.providers.fit_tracks import derive_track

    blob = derive_track(fit_factory.track_activity(700, splits=(1_000,))).samples
    damaged = STREAM_DAMAGE[damage](blob)
    (tmp_path / "blob").write_bytes(damaged)
    root = Path(__file__).resolve().parent.parent
    try:
        read = subprocess.run(
            [sys.executable, "-c", _READ_PIECES, str(tmp_path / "blob")],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=root,
            check=True,
        ).stdout
    except subprocess.TimeoutExpired:
        pytest.fail("the shared reader did not stop")
    intact = "".join(pieces(blob))
    if damage != "trailer_cut":
        assert read == intact
    with pytest.raises(TrackFormatError):
        list(pieces(damaged, whole=True))
    assert "".join(pieces(blob, whole=True)) == intact


# E1 closing round: the parent's own page facts of the narrowed default reads (captured by
# tests/support/archive_wire_bodies.py on an export of the fixed parent, never
# from this tree): each page without its cursor, and the cursor's version, query hash and
# offset. Only the snapshot component (NARROWED_CURSORS) may differ.
# Recorded by E1 without F. Each analyze and baseline page re-recorded from the
# F-carrying parent of the working join (never the tree under test): its only change
# is F's canonical method id, source-daily/12 -> source-daily/14. Derivation and
# check: a one-off script that re-recorded the pages.
PARENT_NARROWED_PAGES = [
    {
        "action": "analyze",
        "cursor": [
            "interpretation/2",
            "3c4f518a824833e8bed779c3015490d540acc44657e3b9c2a253395111ad04e4",
            1,
        ],
        "page": "0e30a6d40d74752ff522fa786e7026e29226269758ef663200ec3cbf7b7131d0",
    },
    {
        "action": "analyze_resume",
        "cursor": [None, None, None],
        "page": "826cc16f716eac04020cc51c5f6f635eabc63f03b9340bdeff858ab57b38057d",
    },
    {
        "action": "baseline",
        "cursor": [
            "interpretation/2",
            "447f369856acf77307e938b41d6406c4d92202a1c43e7f9a4bb2f020b76cf29b",
            1,
        ],
        "page": "94c664a06133ac41ccceb20a13f87bbd6d289653f1aef0e71b50c339604ad79a",
    },
    {
        "action": "baseline_resume",
        "cursor": [None, None, None],
        "page": "063c2c6a549879674383638b4ef1e070b9073560c39425a1851aaee7728691d0",
    },
    {
        "action": "relationship",
        "cursor": [
            "interpretation/2",
            "3618a0b6d30fad9c8f4e82287e176339d790ce0ee25b5cbfb939decc87728b34",
            1,
        ],
        "page": "68c087c02095fa1079e484c64c3668530785defbea517f23498d1ac6afd7c57b",
    },
    {
        "action": "relationship_resume",
        "cursor": [
            "interpretation/2",
            "3618a0b6d30fad9c8f4e82287e176339d790ce0ee25b5cbfb939decc87728b34",
            2,
        ],
        "page": "49e53d831061571169cfcf3ce33d3d44727e78f76ae2365d40035497e73aa859",
    },
]


def test_narrowed_default_cursors_move_only_their_snapshot():
    import base64
    import os
    import subprocess
    import sys
    from pathlib import Path

    tests = Path(__file__).resolve().parent
    env = os.environ | {
        "PYTHONHASHSEED": "0",
        "PYTHONPATH": os.pathsep.join(map(str, (tests.parent, tests, tests / "support"))),
        "HEALTHOS_TEST_BACKEND": "sqlite",
    }
    script = [sys.executable, tests / "support" / "archive_wire_bodies.py"]
    assert json.loads(subprocess.check_output(script, env=env)) == PARENT_NARROWED_PAGES
    frozen = json.loads((tests / "fixtures" / "archive_parent_wire.json").read_text())
    for key, (_, new) in NARROWED_CURSORS.items():
        old = json.loads(base64.urlsafe_b64decode(frozen["unmarked"][key]["cursor"]))
        moved = json.loads(base64.urlsafe_b64decode(new["cursor"]))
        assert (old[0], old[1], old[3]) == (moved[0], moved[1], moved[3]), key
        assert old[2] != moved[2], key
