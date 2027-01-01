"""Duplicate diagnostics on synthetic raw rows, including inconsistent archives."""

import random
from collections import Counter
from datetime import timedelta

import pytest
from identity_records import NEW_NAME, OLD_NAME, T0, fitbit, heart, steps
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.core.jsonb import stored_body
from app.core.records import RecordType
from app.models.eligibility import NORMALIZED_TABLES, raw_counted
from app.models.health import HeartRate, ScalarMetric
from app.models.identity_tables import RawHealthDataSupersession
from app.models.state import RawHealthData
from app.parsers.identity import reading, record_identity, source_fingerprint
from app.services.identities import identity_verification as verify
from app.services.identities.source_chain_model import Chains

LATER = T0 + timedelta(hours=1)


def _row(key, body=None, *, kind="heart-rate", start=T0, **flags):
    return RawHealthData(
        data_type=kind,
        google_data_point_id=key,
        source_start_time=start,
        raw_json={"tag": key, **(heart(60) if body is None else body)},
        payload_hash="synthetic",
        first_seen_at=T0,
        last_seen_at=T0,
        **flags,
    )


async def test_window_is_narrow_and_only_eligible_shared_rows_reach_the_reader(
    sessions, monkeypatch
):
    async with sessions.begin() as session:
        session.add_all(
            [
                _row("one"),
                _row("two"),
                _row("deleted", source_deleted_at=LATER),
                _row("raw", is_quarantined=True),
                _row("normalized"),
                HeartRate(
                    google_data_point_id="normalized", timestamp=T0, bpm=60, is_quarantined=True
                ),
                # A misplaced scalar quarantine counts even for a dedicated type.
                _row("scalar"),
                ScalarMetric(
                    google_data_point_id="scalar",
                    data_type="heart-rate",
                    start_time=T0,
                    is_quarantined=True,
                ),
                ScalarMetric(
                    google_data_point_id="one",
                    data_type="other",
                    start_time=T0,
                    is_quarantined=True,
                ),
                _row("other-type", steps(100), kind="steps"),
                _row("null-a", start=None),
                _row("null-b", start=None),
                _row("left-alone", start=LATER),
                _row("lost", start=LATER, is_quarantined=True),
            ]
        )
        await session.flush()
        streamed, read = [], []
        stream = session.stream

        async def recorded(query):
            streamed.append(query)
            return await stream(query)

        monkeypatch.setattr(session, "stream", recorded)
        monkeypatch.setattr(verify, "stored_body", lambda text: read.append(stored_body(text)))
        monkeypatch.setattr(verify, "readable", lambda body: False)
        assert await verify._counted_twice(session, {}) == {}
        assert sorted(body["tag"] for body in read) == ["one", "two"]
        # Eligibility is tested once, and no body goes through the window's sort.
        (query,) = streamed
        sql = " ".join(str(query.compile(dialect=postgresql.dialect())).split())
        assert sql.count("FROM raw_health_data_supersessions") == 1
        for table in NORMALIZED_TABLES:
            assert sql.count(f"FROM {table} ") == 1
        assert list(query.get_final_froms()[0].left.c.keys()) == [
            "id",
            "data_type",
            "source_start_time",
            "copies",
        ]


@pytest.mark.parametrize(
    ("holder_state", "hidden"),
    [
        ("live", True),
        ("deleted", False),
        ("quarantined", False),
        ("normalized-quarantine", True),
        ("lapsed", False),
    ],
)
async def test_holder_by_id_even_with_wrong_keys_and_another_start(sessions, holder_state, hidden):
    old, peer = _row("old"), _row("peer")
    holder = _row(
        "holder",
        start=LATER,
        source_deleted_at=T0 if holder_state == "deleted" else None,
        is_quarantined=holder_state == "quarantined",
    )
    async with sessions.begin() as session:
        session.add_all([old, peer, holder])
        if holder_state == "normalized-quarantine":
            session.add(
                HeartRate(google_data_point_id="holder", timestamp=T0, bpm=60, is_quarantined=True)
            )
        await session.flush()
        session.add(
            RawHealthDataSupersession(
                old_raw_id=old.id,
                new_raw_id=holder.id,
                data_type="wrong-type",
                old_google_data_point_id="wrong-old",
                new_google_data_point_id="wrong-new",
                reason="duplicate",
                old_fingerprint="a",
                new_fingerprint="b" if holder_state == "lapsed" else "a",
                same_reading=True,
                new_payload_hash=holder.payload_hash,
            )
        )
        expected = {} if hidden else {"heart-rate": (1, 1)}
        assert await verify._counted_twice(session, {}) == expected


async def test_duplicate_counts_and_note_order_keep_readings_sources_and_devices(sessions):
    old, new = (source_fingerprint(fitbit(name)) for name in (OLD_NAME, NEW_NAME))
    chains = {"heart-rate": Chains(links=[(old, new)])}
    async with sessions.begin() as session:
        session.add_all(
            [
                _row("a", steps(100), kind="steps"),
                _row("b", steps(100, civil=True), kind="steps"),
                _row("c", steps(100), kind="steps"),
                _row("first", heart(60)),
                _row("renamed", heart(60, name=NEW_NAME)),
                _row("named", {"name": "example", **heart(60)}),
                _row("missing-time", {}),
                _row("second", heart(60, at=LATER), start=LATER),
                _row("changed", heart(70, at=LATER), start=LATER),
            ]
        )
        assert await verify._counted_twice(session, {}) == {"heart-rate": (0, 1), "steps": (1, 1)}
        assert await verify._counted_twice(session, chains) == {
            "heart-rate": (1, 1),
            "steps": (1, 1),
        }
        assert await verify._duplicate_notes(session, chains) == [
            note
            for kind in ("heart-rate", "steps")
            for note in (
                f"1 record(s) of {kind} are counted more than once within one "
                "device (rows of one key and reading that no link in force joins yet): the next "
                "identity-backfill links them, unless they are listed under conflicts",
                f"1 record(s) of {kind} have more than one counted row of one source "
                "(an older value counted beside the one returned last, which a reading of its "
                "own kept visible): the next complete fetch of their window marks the one no "
                "longer returned",
            )
        ]


def _random_rows(rng):
    """Raw rows sharing a few starts, some deleted, quarantined, renamed, named or unreadable."""
    kinds = {"heart-rate": heart, "steps": steps}
    rows = []
    for number in range(rng.randint(4, 14)):
        kind, start = rng.choice(list(kinds)), rng.choice([T0, T0, LATER, None])
        body = kinds[kind](rng.choice([60, 70]), start or T0)
        body["dataSource"] = fitbit(rng.choice([OLD_NAME, NEW_NAME, "Third Band"]))
        if rng.random() < 0.1:
            body = rng.choice([{"name": "example", **body}, {}])
        state = rng.random()
        rows.append(
            _row(
                f"row-{number}",
                body,
                kind=kind,
                start=start,
                source_deleted_at=LATER if state < 0.12 else None,
                is_quarantined=0.12 <= state < 0.24,
            )
        )
    return rows


def _random_link(rng, old, holder):
    one, other = rng.choice([("a", "a"), ("a", "b")])  # in force, or its two sources are not one
    return RawHealthDataSupersession(
        old_raw_id=old.id,
        new_raw_id=holder.id,
        data_type=old.data_type,
        old_google_data_point_id=old.google_data_point_id,
        new_google_data_point_id=holder.google_data_point_id,
        reason="duplicate",
        old_fingerprint=one,
        new_fingerprint=other,
        same_reading=True,
        new_payload_hash=holder.payload_hash,
    )


def _counts_by_hand(rows, chains):
    """What ``_counted_twice`` says, from the counted rows alone: no grouping in SQL."""
    records, sources = Counter(), Counter()
    for row in rows:
        spec = RecordType(row.data_type)
        identity = record_identity(spec, row.raw_json)
        if row.source_start_time is None or identity is None:
            continue
        at = (row.data_type, row.source_start_time)
        device = chains[row.data_type].device(identity.source)
        records[(*at, identity.match, device, reading(spec, row.raw_json))] += 1
        sources[(*at, identity.key, identity.source)] += 1
    found = {}
    for kind in {row.data_type for row in rows}:
        counts = tuple(
            sum(1 for key, count in counter.items() if key[0] == kind and count > 1)
            for counter in (records, sources)
        )
        if any(counts):
            found[kind] = counts
    return found


async def test_random_archives_count_as_their_counted_rows_do_by_hand(sessions):
    old, new = (source_fingerprint(fitbit(name)) for name in (OLD_NAME, NEW_NAME))
    chains = {"heart-rate": Chains(links=[(old, new)]), "steps": Chains()}
    found = 0
    for seed in range(40):
        rng = random.Random(seed)
        async with sessions() as session:
            rows = _random_rows(rng)
            session.add_all(rows)
            await session.flush()
            pairs = {tuple(rng.sample(range(len(rows)), 2)) for _ in range(rng.randint(0, 4))}
            session.add_all(_random_link(rng, rows[a], rows[b]) for a, b in sorted(pairs))
            session.add_all(
                HeartRate(
                    google_data_point_id=row.google_data_point_id,
                    timestamp=T0,
                    bpm=60,
                    is_quarantined=rng.random() < 0.3,
                )
                for row in rows
                if row.data_type == "heart-rate"
            )
            await session.flush()
            counted = (await session.scalars(select(RawHealthData).where(raw_counted()))).all()
            expected = _counts_by_hand(counted, chains)
            assert await verify._counted_twice(session, chains) == expected, f"seed {seed}"
            found += bool(expected)
            await session.rollback()
    assert found >= 10  # the archives do hold records counted twice
