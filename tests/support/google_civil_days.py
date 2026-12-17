"""Shared checks for the sparse civil-day index of Google daily summaries (migration 0063)."""

import uuid
from datetime import UTC, timedelta

from derived_records import DAY, T0, store, summary
from sqlalchemy import case, func, select, update

from app.core.records import RecordType
from app.db.dialect import database
from app.google_health.data_types import REGISTRY
from app.models.google_civil_days import GoogleSummaryDiscordantDay
from app.models.state import RawHealthData
from app.services.archive.storage import store_records
from support.daily_validity_google import (
    HRV,
    REST,
    SPO2,
    _insert_civil_fixture,
    _raw,
    discordant_rest,
    supersede_rest,
)

KINDS = (REST, HRV, SPO2)
_NEXT = DAY + timedelta(days=1)


def _payload():
    raw = RawHealthData
    arms = []
    for kind in KINDS:
        spec = RecordType(kind)
        keys = (spec.json_key, spec.payload_key, kind)
        arms.append(
            (raw.data_type == kind, func.coalesce(*(raw.raw_json.op("->")(key) for key in keys)))
        )
    return case(*arms)


def _utc(moment):
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(UTC)


async def stored(sessions):
    """The index's live keys: rows whose ``civil_day`` is not NULL."""
    side = GoogleSummaryDiscordantDay
    async with sessions() as session:
        rows = await session.execute(
            select(side.raw_id, side.data_type, side.civil_day).where(side.civil_day.is_not(None))
        )
        return {(str(raw_id), kind, day) for raw_id, kind, day in rows}


async def scan(sessions):
    """Every summary scanned with the relation's own day expression, kept where discordant."""
    raw = RawHealthData
    async with sessions() as session:
        day = database(session).google_summary_day(_payload(), raw.__table__)
        rows = await session.execute(
            select(raw.id, raw.data_type, raw.source_start_time, day).where(
                raw.data_type.in_(KINDS)
            )
        )
        return {
            (str(raw_id), kind, key)
            for raw_id, kind, start, key in rows
            if key is not None and (start is None or _utc(start).date().isoformat() != key)
        }


def _with_date(record, kind, value):
    record[RecordType(kind).json_key]["date"] = value
    return record


def _sample(hours):
    return {"sampleTime": {"physicalTime": (T0 + timedelta(hours=hours)).isoformat()}}


async def _ids(sessions, *records):
    async with sessions() as session:
        return [str((await _raw(session, record)).id) for record in records]


async def seed_vectors(sessions):
    """Store the vector rows through the writer; return the literal expected index."""
    resting = {
        "aligned": summary(REST, "aligned", beatsPerMinute=60),
        "m1": discordant_rest("m1", hours=-1),
        "p1": discordant_rest("p1", hours=1),
        "p24": discordant_rest("p24", hours=24),
        "m24": discordant_rest("m24", hours=-24),
        "far": discordant_rest("far", hours=240),
        "null-start": discordant_rest("null-start", hours=24),
        "month-13": _with_date(
            discordant_rest("month-13", hours=24), REST, {"year": 2026, "month": 13, "day": 29}
        ),
        "whole": _with_date(
            discordant_rest("whole", hours=24), REST, {"year": 2026.0, "month": 9.0, "day": 29.0}
        ),
        "held": discordant_rest("held", hours=24),
        "holder": discordant_rest("holder", hours=24, value=62),
        "quarantined": discordant_rest("quarantined", hours=24),
        "deleted": discordant_rest("deleted", hours=24),
    }
    hrv = summary(HRV, "hrv", averageHeartRateVariabilityMilliseconds=31, **_sample(24))
    spo2 = summary(SPO2, "spo2", averagePercentage=97, **_sample(24))
    await store(sessions, REST, *resting.values())
    await store(sessions, HRV, hrv)
    await store(sessions, SPO2, spo2)
    async with sessions.begin() as session:
        # The writer always derives a start from the payload date; a missing start is set here.
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.google_data_point_id == resting["null-start"]["name"])
            .values(source_start_time=None)
        )
        held, holder = await _raw(session, resting["held"]), await _raw(session, resting["holder"])
        session.add(supersede_rest(held, holder))
        (await _raw(session, resting["quarantined"])).is_quarantined = True
        (await _raw(session, resting["deleted"])).source_deleted_at = T0 + timedelta(days=2)
    keyed = [
        *((REST, resting[name]) for name in ("m1", "p24", "m24", "far", "null-start", "whole")),
        *((REST, resting[name]) for name in ("held", "holder", "quarantined", "deleted")),
        (HRV, hrv),
        (SPO2, spo2),
    ]
    identifiers = await _ids(sessions, *(record for _, record in keyed))
    return {
        (identifier, kind, DAY.isoformat())
        for identifier, (kind, _) in zip(identifiers, keyed, strict=True)
    }


async def check_discordant_rows(sessions):
    expected = await seed_vectors(sessions)
    assert len(expected) == 12
    assert await stored(sessions) == expected
    assert await scan(sessions) == expected


_ABSENT = "absent"


async def _side(sessions, identifier):
    """The index row of one raw id: absent, NULL (kept after discordance) or its key."""
    async with sessions() as session:
        row = await session.get(GoogleSummaryDiscordantDay, uuid.UUID(identifier))
        return _ABSENT if row is None else row.civil_day


async def check_corrections(sessions):
    def version(name, hours, day=DAY, date=None):
        record = discordant_rest(name, hours=hours, day=day)
        return record if date is None else _with_date(record, REST, date)

    identifier = None
    # A concordant row never gets an index row; once discordant, the row stays and only
    # its key is nulled when the summary agrees again or loses a valid date.
    for record, key, row in (
        (version("moving", 0), None, _ABSENT),
        (version("moving", 24), DAY.isoformat(), DAY.isoformat()),
        (version("moving", 24, date={"year": 2026, "month": 13, "day": 29}), None, None),
        (version("moving", 0), None, None),
        (version("moving", 72, day=_NEXT), _NEXT.isoformat(), _NEXT.isoformat()),
    ):
        await store(sessions, REST, record)
        if identifier is None:
            (identifier,) = await _ids(sessions, record)
        live = await stored(sessions)
        assert live == await scan(sessions)
        assert live == ({(identifier, REST, key)} if key else set())
        assert await _side(sessions, identifier) == row
    await store(sessions, REST, version("agrees", 24))
    (agreeing,) = await _ids(sessions, version("agrees", 24))
    assert await _side(sessions, agreeing) == DAY.isoformat()
    await store(sessions, REST, version("agrees", 0))
    assert await _side(sessions, agreeing) is None
    batch = [discordant_rest(f"batch-{index}", hours=24) for index in range(3)]
    await store(sessions, REST, *batch)
    added = {(raw_id, REST, DAY.isoformat()) for raw_id in await _ids(sessions, *batch)}
    assert (
        await stored(sessions)
        == await scan(sessions)
        == {
            (identifier, REST, _NEXT.isoformat()),
            *added,
        }
    )
    async with sessions() as session:
        await store_records(session, REGISTRY[REST], [discordant_rest("rolled-back", hours=24)])
        await session.rollback()
    assert await stored(sessions) == await scan(sessions)


async def check_retained_date_parts(sessions, spelling, expected):
    """Through the raw-row trigger, the frozen extractor decides E2's shared date table."""
    record = discordant_rest("retained")
    record[RecordType(REST).json_key]["date"] = "date-probe"
    await _insert_civil_fixture(sessions, record, date_spelling=spelling)
    (identifier,) = await _ids(sessions, record)
    live = await stored(sessions)
    assert live == ({(identifier, REST, expected)} if expected else set())
    assert live == await scan(sessions)


# Step 10 (F1-c): the relation's remote arm reads the sparse index.
SPARSE_INDEX = "ix_google_summary_discordant_type_day"


def _windows():
    return (
        (DAY, DAY + timedelta(days=1)),
        (DAY, DAY + timedelta(days=2)),
        (DAY - timedelta(days=1), DAY + timedelta(days=3)),
        (DAY - timedelta(days=60), DAY + timedelta(days=60)),
    )


async def check_sparse_arm_matches_scan_arm(sessions):
    """The relation's candidates equal a scan: the physical arm as the relation builds it,
    plus every row outside the window (or without a start) whose key lies in range."""
    from sqlalchemy import or_, union

    from app.services.interpretation.google_summary_values import (
        civil_summary_candidates,
        google_summary_key,
    )

    await seed_vectors(sessions)
    await store(
        sessions,
        REST,
        summary(REST, "next-aligned", _NEXT, beatsPerMinute=63),
        discordant_rest("next-remote", day=_NEXT, hours=48, value=64),
    )
    raw = RawHealthData
    async with sessions() as session:
        key = google_summary_key(session, raw, KINDS).label("civil_day")
        for first, following in _windows():
            start, stop = (_utc_midnight(edge) for edge in (first, following))
            physical = select(raw.id, key).where(
                raw.data_type.in_(KINDS),
                raw.source_start_time >= start,
                raw.source_start_time < stop,
            )
            remote = select(raw.id, key).where(
                raw.data_type.in_(KINDS),
                or_(
                    raw.source_start_time < start,
                    raw.source_start_time >= stop,
                    raw.source_start_time.is_(None),
                ),
                key >= first.isoformat(),
                key < following.isoformat(),
            )
            oracle = set((await session.execute(union(physical, remote))).all())
            relation = civil_summary_candidates(session, first, following, KINDS)
            found = (await session.execute(select(relation.c.id, relation.c.civil_day))).all()
            assert len(found) == len(set(found)), (first, following)
            assert set(found) == oracle, (first, following)
            assert oracle, (first, following)


def _utc_midnight(day):
    from datetime import datetime, time

    return datetime.combine(day, time.min, UTC)


async def relation_plan(session):
    """The query plan of the compiled relation, as text (both engines)."""
    from datetime import datetime

    from sqlalchemy import text

    from app.services.interpretation.google_summary_values import civil_summary_candidates

    relation = civil_summary_candidates(session, DAY, _NEXT, KINDS)
    connection = await session.connection()
    compiled = select(relation).compile(
        dialect=connection.dialect, compile_kwargs={"render_postcompile": True}
    )
    values = [compiled.params[name] for name in compiled.positiontup or ()]
    if connection.dialect.name == "postgresql":
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        rows = await connection.exec_driver_sql(f"EXPLAIN (FORMAT JSON) {compiled}", tuple(values))
        return str(rows.scalar_one())
    values = [value.isoformat() if isinstance(value, datetime) else value for value in values]
    rows = await connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {compiled}", tuple(values))
    return "\n".join(str(row[-1]) for row in rows)


# The extractor decides every side key; a damaged one must be visible to verification.
REMOTE = "remote-alone"
ALIGNED_AND_REMOTE = "aligned-and-remote"


async def store_reviewer_case(sessions, case):
    """GF closing review: a remote 61 for DAY alone, or an older aligned 59 and a newer
    remote 61. With a healthy index the day reads 61 in both."""
    records = [discordant_rest("remote", hours=24, value=61)]
    if case == ALIGNED_AND_REMOTE:
        records.insert(0, summary(REST, "aligned", beatsPerMinute=59))
    for record in records:
        await store(sessions, REST, record)


async def archive_errors(sessions):
    """The owner's integrity verification (``healthos verify``), its error lines only."""
    from app.services.archive.archive_verification import verify_archive

    async with sessions() as session:
        *_, errors, _notes, _failed = await verify_archive(session)
    return errors


def membership_error(missing, obsolete):
    return (
        f"civil-day index: {missing} discordant daily summaries without their key, "
        f"{obsolete} obsolete or extra keys"
    )


async def check_obsolete_and_extra_keys(sessions):
    """A side key that no longer matches the payload, and one for a concordant summary."""
    remote = discordant_rest("moved", hours=24)
    aligned = summary(REST, "aligned-extra", beatsPerMinute=59)
    await store(sessions, REST, remote, aligned)
    assert membership_error(0, 0) not in await archive_errors(sessions)
    async with sessions.begin() as session:
        moved, plain = await _raw(session, remote), await _raw(session, aligned)
        await session.execute(
            update(GoogleSummaryDiscordantDay)
            .where(GoogleSummaryDiscordantDay.raw_id == moved.id)
            .values(civil_day="2026-01-01")
        )
        session.add(
            GoogleSummaryDiscordantDay(raw_id=plain.id, data_type=REST, civil_day=DAY.isoformat())
        )
    # The moved key is obsolete and its summary's own key is now missing; the concordant
    # summary's key is extra.
    assert membership_error(1, 2) in await archive_errors(sessions)


def _cell_value(revision):
    cell = revision.cell
    return None if cell is None else cell["value"]


async def check_stored_key_is_checked_against_the_record(sessions):
    """GF closing review, F1: a changed ``civil_day`` puts no summary on a wrong day. A remote
    candidate counts only where its own raw record gives the stored key; the hidden omission
    on the right day is what ``healthos verify`` reports, and a normal correction ends it."""
    from app.services.dashboard_views import selected_build_context
    from app.services.identities import Policy
    from support.civil_day_invalidation import _build

    context = selected_build_context(policy=Policy())
    wrong = DAY - timedelta(days=7)
    record = discordant_rest("edited", hours=24)
    await store(sessions, REST, record)
    async with sessions.begin() as session:
        raw_id = (await _raw(session, record)).id
        await session.execute(
            update(GoogleSummaryDiscordantDay)
            .where(GoogleSummaryDiscordantDay.raw_id == raw_id)
            .values(civil_day=wrong.isoformat())
        )
    assert _cell_value(await _build(sessions, context, wrong)) is None
    assert await archive_errors(sessions) == [membership_error(1, 1)]
    await store(sessions, REST, discordant_rest("edited", hours=24, value=62))
    assert await archive_errors(sessions) == []
    assert _cell_value(await _build(sessions, context, wrong)) is None
    assert _cell_value(await _build(sessions, context, DAY)) == 62


async def check_dormant_type_is_set_again(sessions):
    """GF closing review, F1: a dormant index row (key NULL) whose type was changed gets the
    raw record's type back when the summary becomes discordant again."""
    from app.services.dashboard_views import selected_build_context
    from app.services.identities import Policy
    from support.civil_day_invalidation import _build

    context = selected_build_context(policy=Policy())
    await store(sessions, REST, discordant_rest("dormant", hours=24))
    await store(sessions, REST, discordant_rest("dormant", hours=0))
    async with sessions.begin() as session:
        raw_id = (await _raw(session, discordant_rest("dormant", hours=0))).id
        await session.execute(
            update(GoogleSummaryDiscordantDay)
            .where(GoogleSummaryDiscordantDay.raw_id == raw_id)
            .values(data_type="steps")
        )
    assert await archive_errors(sessions) == []
    await store(sessions, REST, discordant_rest("dormant", hours=24))
    async with sessions() as session:
        side = await session.get(GoogleSummaryDiscordantDay, raw_id)
        assert (side.data_type, side.civil_day) == (REST, DAY.isoformat())
    assert await archive_errors(sessions) == []
    assert _cell_value(await _build(sessions, context, DAY)) == 61
