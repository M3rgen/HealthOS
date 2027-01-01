"""The joined sighting stream must verify exactly the links the scalar lookups did."""

from datetime import timedelta
from unittest.mock import Mock
from uuid import UUID

import pytest
from identity_records import HEART, NEW_NAME, SEDENTARY, T0, heart, sedentary
from sqlalchemy import insert, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from app.core.records import RecordType
from app.core.timeutil import as_utc
from app.db.dialect import database
from app.models.identity_tables import RawHealthDataSupersession
from app.models.raw_seen import RawHealthDataSeen, last_seen
from app.models.state import RawHealthData
from app.parsers.common import payload_hash
from app.parsers.identity import source_fingerprint
from app.services.identities import identity_verification_links as verifier
from app.services.identities.source_chain_model import Chains

HOUR = timedelta(hours=1)
DIFFERING = (
    "1 live superseded row(s) hold a value their holder no longer has (an older value of the "
    "record; the next complete fetch of their window marks them)"
)
STALE = (
    "1 superseded row(s) were returned after the row hiding them, with another reading or end: "
    "hidden behind a stale holder until a complete fetch of their window marks it "
    "(a fetch that was not complete leaves it)"
)
VOID = (
    "1 supersession(s) are no longer in force (their two sources are no longer one device: "
    "a chain was rejected or refuted, or the owner decided them distinct); the rows they "
    "linked count on their own"
)
STACKED = (
    "1 holder row(s) are in turn superseded by another row "
    "(two-link chains; readers follow both links)"
)


def _row(number, body, hour=0, *, spec=HEART, deleted=False, quarantined=False):
    return RawHealthData(
        id=UUID(int=number),
        google_data_point_id=f"example-{number}",
        data_type=spec.name,
        raw_json=body,
        payload_hash=payload_hash(body),
        first_seen_at=T0,
        last_seen_at=T0 + hour * HOUR,
        source_deleted_at=T0 if deleted else None,
        is_quarantined=quarantined,
    )


def _link(old, new):
    return RawHealthDataSupersession(
        old_raw_id=old.id,
        new_raw_id=new.id,
        data_type=old.data_type,
        old_google_data_point_id=old.google_data_point_id,
        new_google_data_point_id=new.google_data_point_id,
        old_fingerprint=source_fingerprint(old.raw_json["dataSource"]),
        new_fingerprint=source_fingerprint(new.raw_json["dataSource"]),
        reason="display-name-change",
        same_reading=True,
        new_payload_hash=new.payload_hash,
    )


def _row_lookup(raw_id):
    return select(last_seen(RawHealthData)).where(RawHealthData.id == raw_id).scalar_subquery()


def test_sightings_are_joined_not_looked_up_per_link():
    sql = str(verifier._supersession_query().compile(dialect=postgresql.dialect()))
    assert sql.count("LEFT OUTER JOIN raw_health_data_seen") == 2
    assert sql.count("SELECT ") == 1


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (None, None, (2, 1)),
        (None, 3, (2, 3)),
        (4, None, (4, 1)),
        (1, 1, (2, 1)),
        (3, 3, (3, 3)),
        (4, 3, (4, 3)),
    ],
)
async def test_last_seen_and_stale_counts(sessions, monkeypatch, old, new, expected):
    first, holder = _row(10, heart(60), 2), _row(20, heart(80), 1)
    async with sessions() as session:
        session.add_all([first, holder])
        await session.flush()
        link = _link(first, holder)
        session.add(link)
        for row, hour in ((first, old), (holder, new)):
            if hour is not None:
                session.add(RawHealthDataSeen(raw_id=row.id, last_seen_at=T0 + hour * HOUR))
        joined = (await session.execute(verifier._supersession_query())).one()
        rows = (_row_lookup(link.old_raw_id), _row_lookup(link.new_raw_id))
        assert tuple(joined[9:11]) == (await session.execute(select(*rows))).one()
        assert tuple(map(as_utc, joined[9:11])) == tuple(T0 + h * HOUR for h in expected)
        reading = Mock(wraps=verifier.reading)
        monkeypatch.setattr(verifier, "reading", reading)
        notes = [DIFFERING, STALE] if expected[0] > expected[1] else [DIFFERING]
        assert await verifier.verify_supersessions(session, {}, RecordType) == ([], notes)
        assert reading.call_count == 2


async def test_the_schema_keeps_one_sighting_row_per_record(sessions):
    """What lets verify join the sightings: a second row would judge a link twice."""
    async with sessions() as session:
        session.add(_row(10, heart(60)))
        await session.flush()
        sighting = insert(RawHealthDataSeen).values(raw_id=UUID(int=10), last_seen_at=T0)
        await session.execute(sighting)
        with pytest.raises(IntegrityError) as refused:
            await session.execute(sighting)
        assert database(session).unique_violation(refused.value)


async def test_shared_endpoints_and_ordered_notes(sessions):
    a = _row(10, heart(60), 2)
    b = _row(20, heart(80), 1)
    c = _row(30, heart(80))
    other = _row(40, heart(90, name=NEW_NAME))
    rejected = _link(a, other)
    pair = (rejected.old_fingerprint, rejected.new_fingerprint)
    chains = {HEART.name: Chains([pair], chain_decisions={pair: "reject"})}
    async with sessions() as session:
        session.add_all([a, b, c, other])
        await session.flush()
        session.add_all([_link(a, b), _link(b, c), rejected])
        session.add(RawHealthDataSeen(raw_id=b.id, last_seen_at=T0 + HOUR))
        assert await verifier.verify_supersessions(session, chains, RecordType) == (
            [],
            [DIFFERING, STALE, VOID, STACKED],
        )


async def test_deleted_quarantined_hollow_and_growing_rows(sessions):
    hollow = {"name": "example/dataPoints/", **heart(60)}
    pairs = [
        (_row(10, heart(60), 1, deleted=True), _row(20, heart(80))),
        (_row(30, heart(60), 1), _row(40, heart(80), deleted=True)),
        (_row(50, heart(60), 1), _row(60, heart(80), quarantined=True)),
        (_row(70, hollow, 1), _row(80, hollow)),
        (
            _row(90, sedentary(20), 1, spec=SEDENTARY),
            _row(100, sedentary(10), spec=SEDENTARY),
        ),
    ]
    async with sessions() as session:
        session.add_all([row for pair in pairs for row in pair])
        await session.flush()
        session.add_all([_link(*pair) for pair in pairs])
        assert await verifier.verify_supersessions(session, {}, RecordType) == (
            [],
            [DIFFERING, STALE],
        )
