"""Raw link diagnostics on synthetic archives, including inconsistent stored keys."""

import re
from collections import Counter
from uuid import UUID

import pytest
from identity_records import NEW_NAME, T0, heart
from sqlalchemy import text

from app.models.identity_tables import (
    RawHealthDataIdentity,
    RawHealthDataSupersession,
    RawSourceDevice,
)
from app.models.raw_versions import RawHealthDataEvent, RawHealthDataVersion
from app.models.state import RawHealthData
from app.services.identities import identity_verification as verify


def _row(number, *, kind="heart-rate", deleted=False, quarantined=False):
    return RawHealthData(
        id=UUID(int=number),
        data_type=kind,
        google_data_point_id=f"point-{number}",
        raw_json=heart(60),
        payload_hash="synthetic",
        first_seen_at=T0,
        last_seen_at=T0,
        source_deleted_at=T0 if deleted else None,
        is_quarantined=quarantined,
    )


def _link(old, new, *, fingerprint="a"):
    return RawHealthDataSupersession(
        old_raw_id=old.id,
        new_raw_id=new.id,
        data_type=old.data_type,
        old_google_data_point_id=old.google_data_point_id,
        new_google_data_point_id=new.google_data_point_id,
        old_fingerprint="a",
        new_fingerprint=fingerprint,
        reason="duplicate",
        same_reading=True,
        new_payload_hash=new.payload_hash,
    )


async def _check(session):
    await session.flush()
    errors, notes = [], []
    await verify._verify_raw_links(session, errors, notes)
    return Counter(errors), notes


async def _stored_id(session, row):
    # Textual SQL reports UUIDs in the driver's own spelling.
    return await session.scalar(
        text("SELECT id FROM raw_health_data WHERE google_data_point_id = :key"),
        {"key": row.google_data_point_id},
    )


def _again(count):
    return (
        f"{count} superseded row(s) count again: every row that held each was "
        "marked deleted at the source while the row itself is live"
    )


def test_key_checks_share_one_raw_reference_without_bodies():
    sql = str(verify._RAW_KEYS_SQL)
    assert len(re.findall(r"\braw_health_data\b", sql)) == 1
    assert "raw_json" not in sql


async def test_aliases_and_links_keep_independent_multiplicities(sessions):
    old, first, second, third = _row(10), _row(20, deleted=True), _row(30), _row(40)
    async with sessions() as session:
        session.add_all([old, first, second, third])
        await session.flush()
        for kind, key, point in (
            ("heart-rate", "ok", "point-10"),
            ("steps", "ok", "point-10"),
            ("heart-rate", "", "point-20"),
            ("heart-rate", "other", "point-20"),
        ):
            session.add(
                RawHealthDataIdentity(
                    data_type=kind, identity_key=key, raw_id=old.id, google_data_point_id=point
                )
            )
        both = _link(old, first)
        both.old_google_data_point_id = "point-20"
        both.new_google_data_point_id = "point-10"
        inactive = _link(old, second, fingerprint="b")
        inactive.new_google_data_point_id = "point-40"
        left = _link(old, third, fingerprint="c")
        left.old_google_data_point_id = "point-30"
        session.add_all([both, inactive, left, _link(second, third)])
        raw_id = await _stored_id(session, old)
        errors, notes = await _check(session)
        assert errors == {
            "identity alias steps/ok does not match its raw row": 1,
            "identity alias heart-rate/ does not match its raw row": 1,
            "identity alias heart-rate/other does not match its raw row": 1,
            f"supersession of raw row {raw_id} does not match its rows": 3,
        }
        assert notes == [_again(1)]


@pytest.mark.parametrize("wrong_end", ["old", "new"])
async def test_type_alone_can_disagree_at_either_end(sessions, wrong_end):
    old = _row(10, kind="steps" if wrong_end == "old" else "heart-rate")
    new = _row(20, kind="steps" if wrong_end == "new" else "heart-rate")
    async with sessions() as session:
        session.add_all([old, new])
        await session.flush()
        link = _link(old, new)
        link.data_type = "heart-rate"
        session.add(link)
        raw_id = await _stored_id(session, old)
        assert await _check(session) == (
            {f"supersession of raw row {raw_id} does not match its rows": 1},
            [],
        )


async def test_count_once_per_live_old_row_across_all_in_force_holders(sessions):
    a, b, c, d = _row(10), _row(20, quarantined=True), _row(30, deleted=True), _row(40)
    gone, lost, live = _row(50, deleted=True), _row(60, deleted=True), _row(70, quarantined=True)
    async with sessions() as session:
        session.add_all([a, b, c, d, gone, lost, live])
        await session.flush()
        session.add_all(
            [
                _link(a, gone),
                _link(a, lost),
                _link(a, live, fingerprint="b"),
                _link(b, gone),
                _link(c, gone),
                _link(d, lost, fingerprint="b"),
            ]
        )
        assert await _check(session) == ({}, [_again(2)])
        # A quarantined holder still blocks this note, even beside two deleted ones.
        session.add(_link(a, b))
        assert await _check(session) == ({}, [_again(1)])
        session.add(_link(b, live))
        assert await _check(session) == ({}, [])


async def test_latest_device_for_the_link_type_controls_both_ends(sessions):
    old, gone, live = _row(10), _row(20, deleted=True), _row(30)
    async with sessions() as session:
        session.add_all([old, gone, live])
        await session.flush()
        first = _link(old, gone, fingerprint="b")
        first.data_type = "steps"
        session.add_all([first, _link(old, live, fingerprint="b")])
        raw_id = await _stored_id(session, old)
        errors = {f"supersession of raw row {raw_id} does not match its rows": 1}
        assert await _check(session) == (errors, [])
        for kind, fingerprint, device, notes in (
            ("steps", "a", "one", []),
            ("steps", "b", "one", [_again(1)]),
            ("heart-rate", "a", "one", [_again(1)]),
            ("heart-rate", "b", "one", []),
            ("heart-rate", "b", "two", [_again(1)]),
            ("steps", "a", "two", []),
        ):
            session.add(
                RawSourceDevice(
                    data_type=kind, fingerprint=fingerprint, device=device, decided_at=T0
                )
            )
            assert await _check(session) == (errors, notes)


async def test_cycles_merge_events_and_foreign_history_survive_together(sessions):
    a, b, c = _row(10), _row(20), _row(30)
    async with sessions() as session:
        session.add_all([a, b, c])
        await session.flush()
        session.add_all([_link(a, b), _link(b, a, fingerprint="b")])
        for row in (b, c, c):
            session.add(
                RawHealthDataEvent(
                    raw_id=row.id,
                    data_type=row.data_type,
                    google_data_point_id=row.google_data_point_id,
                    event="identity-merged",
                    occurred_at=T0,
                )
            )
        for row, version in ((b, 1), (a, 1), (a, 2), (c, 1)):
            body = heart(70, name=NEW_NAME)
            if row is c:
                body["dataPointName"] = "example"
            session.add(
                RawHealthDataVersion(
                    raw_id=row.id,
                    data_type=row.data_type,
                    google_data_point_id=row.google_data_point_id,
                    version=version,
                    raw_json=body,
                    payload_hash="earlier",
                    last_seen_at=T0,
                    superseded_at=T0,
                    source="legacy",
                )
            )
        first, second, third = [await _stored_id(session, row) for row in (a, b, c)]
        errors, notes = await _check(session)
        assert errors == {
            f"supersession of raw row {first} forms a cycle": 1,
            f"supersession of raw row {second} forms a cycle": 1,
            f"raw row {third} has an identity-merged event but no supersession link "
            "(the supersession table lost rows or was replaced)": 2,
            "2 raw row(s) of heart-rate hold payloads of more than one source "
            f"in their history (e.g. {a.id}): one source's payload "
            "was written onto another source's row": 1,
        }
        assert notes == []
