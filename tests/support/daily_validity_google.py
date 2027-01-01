"""Synthetic Google validity vectors shared by both database lanes."""

from datetime import timedelta
from decimal import Decimal
from json import dumps, loads
from typing import Literal
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from derived_records import DAY, T0, point, steps, store, summary
from sqlalchemy import Text, cast, event, insert, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.records import RecordType
from app.core.timeutil import as_utc
from app.db.dialect import database, text_bytes
from app.models.health import Steps
from app.models.identity_tables import RawHealthDataSupersession
from app.models.raw_seen import RawHealthDataSeen
from app.models.state import RawHealthData, RawJSON
from app.services.dashboard_views import selected_build_context
from app.services.interpretation import (
    google_daily_readers,
    google_step_packets,
    google_summary_values,
)
from app.services.interpretation.google_summary_values import civil_summary_candidates
from app.services.interpretation.interpretation_inputs import BudgetError
from app.services.interpretation.interpretation_intraday import _intraday_measurement
from app.services.readers import (
    ArchiveTrace,
    CalendarRead,
    DailyInputBudget,
    DailyInputLimit,
    DashboardSources,
    PacketsUnusable,
    daily_window,
    packed_documents,
    step_maintenance,
)

REST = "daily-resting-heart-rate"
HRV = "daily-heart-rate-variability"
SPO2 = "daily-oxygen-saturation"
WINDOW = daily_window(DAY, 1, ZoneInfo("UTC"))
HRV_DEEP = "deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds"
GOOGLE_SCALARS = [
    (REST, "resting_bpm", {"beatsPerMinute": 61}, {"beatsPerMinute": later}, expected, field)
    for later, expected, field in (
        (-1, 61, "beatsPerMinute"),
        (0, 61, "beatsPerMinute"),
        ("none", 61, "beatsPerMinute"),
        ("NaN", 61, "beatsPerMinute"),
        ("1e1000", 61, "beatsPerMinute"),
        (59, 59, "beatsPerMinute"),
    )
] + [
    (HRV, "hrv_ms", {"rmssd": 61}, {HRV_DEEP: 0, "rmssd": 31}, 31, "rmssd"),
    (HRV, "hrv_ms", {"rmssd": 61}, {HRV_DEEP: 33, "rmssd": 31}, 33, HRV_DEEP),
    (SPO2, "spo2", {"average": 61}, {"averagePercentage": -1, "percentage": 97}, 97, "percentage"),
    (
        SPO2,
        "spo2",
        {"average": 61},
        {"averagePercentage": "-0", "percentage": 97},
        97,
        "percentage",
    ),
    (
        SPO2,
        "spo2",
        {"average": 61},
        {"averagePercentage": True, "percentage": 97},
        97,
        "percentage",
    ),
    (
        SPO2,
        "spo2",
        {"average": 61},
        {"averagePercentage": 95, "percentage": 97},
        95,
        "averagePercentage",
    ),
    (
        SPO2,
        "spo2",
        {"average": 61},
        {"averagePercentage": "Infinity", "percentage": 97},
        61,
        "average",
    ),
]
GOOGLE_STEPS = [
    ({"count": -1, "countSum": 9}, 9),
    ({"count": "-1e-10000", "countSum": 9}, 9),
    ({"count": "-0", "countSum": 9}, 0),
    ({"count": 0, "countSum": 9}, 0),
    ({"count": 8, "countSum": 9}, 8),
    ({"count": False, "countSum": 9}, 9),
    ({"count": "-1", "countSum": -9}, None),
    ({"count": "NaN", "countSum": 9}, None),
    ({"count": "1e1000", "countSum": 9}, None),
]


async def _raw(session, record):
    return await session.scalar(
        select(RawHealthData).where(RawHealthData.google_data_point_id == record["name"])
    )


async def _summary(sessions, metric, record, result, sources, *, decoded=1):
    expected, field = result
    for projected in (False, True):
        trace = ArchiveTrace(decoded_summaries={})
        found = {}
        async with sessions() as session:
            await google_daily_readers.read_summaries(
                session,
                WINDOW,
                DashboardSources(
                    sources.include_source_deleted,
                    sources.metrics,
                    project_google_summaries=projected,
                ),
                found,
                trace,
            )
            if expected is None:
                assert found == trace.scalars == trace.decoded_summaries == {}
                continue
            assert set(found) == {"FITBIT"}
            assert found["FITBIT"].days[DAY][metric].value == expected
            raw_id, sha = (
                await session.execute(
                    select(RawHealthData.id, RawHealthData.payload_hash).where(
                        RawHealthData.google_data_point_id == record["name"]
                    )
                )
            ).one()
        [witness] = trace.scalars.values()
        assert witness.method_version == f"google/{metric}/{field}/1"
        assert witness.ids == (f"raw.google.{raw_id}.{sha}",)
        assert trace.decoded_summaries == {(DAY, metric, "FITBIT"): decoded}


async def check_google_oversized_platform(sessions):
    record = summary(REST, "platform", beatsPerMinute=61, source={"platform": "platform-probe"})
    raw = dumps(record).replace('"platform-probe"', "9" * 4301)
    async with sessions.begin() as session:
        document = literal(raw, Text)
        identifier = await session.scalar(
            insert(RawHealthData)
            .values(
                data_type=REST,
                google_data_point_id=record["name"],
                raw_json=cast(document, RawJSON)
                if database(session).raw_json_respells_numbers
                else document,
                payload_hash="a" * 64,
                source_start_time=T0,
                source_end_time=T0,
                first_seen_at=T0,
                last_seen_at=T0,
            )
            .returning(RawHealthData.id)
        )
    for projected in (False, True):
        found, trace = {}, ArchiveTrace(decoded_summaries={})
        sources = DashboardSources(metrics=("resting_bpm",), project_google_summaries=projected)
        async with sessions() as session:
            await google_daily_readers.read_summaries(session, WINDOW, sources, found, trace)
        assert set(found) == {"GOOGLE"}
        assert found["GOOGLE"].days[DAY]["resting_bpm"].value == 61
        assert trace.decoded_summaries == {(DAY, "resting_bpm", "GOOGLE"): 1}
        [witness] = trace.scalars.values()
        assert witness.method_version == "google/resting_bpm/beatsPerMinute/1"
        assert witness.ids == (f"raw.google.{identifier}.{'a' * 64}",)


async def check_google_summary(sessions, monkeypatch, vector, identity):
    kind, metric, first, later, expected, field = vector
    monkeypatch.setattr(google_daily_readers, "_SUMMARY_BATCH", 1)
    a, b = summary(kind, "a", **first), summary(kind, "b", **later)
    sources = DashboardSources(metrics=(metric,))
    if identity == "correction":
        b["name"] = a["name"]
        await store(sessions, kind, a)
        await store(sessions, kind, b)
        await _summary(sessions, metric, b, (expected if expected != 61 else None, field), sources)
        return
    await store(sessions, kind, a, b)
    await _summary(
        sessions,
        metric,
        a if expected == 61 else b,
        (expected, field),
        sources,
        decoded=1 if expected == 61 else 2,
    )


async def check_google_summary_identity(sessions, monkeypatch, identity):
    monkeypatch.setattr(google_daily_readers, "_SUMMARY_BATCH", 1)
    a, b = summary(REST, "a", beatsPerMinute=61), summary(REST, "b", beatsPerMinute=59)
    await store(sessions, REST, a, b)
    async with sessions.begin() as session:
        older, newer = await _raw(session, a), await _raw(session, b)
        older.last_seen_at = newer.last_seen_at = T0
        if identity == "resighted":
            session.add(RawHealthDataSeen(raw_id=older.id, last_seen_at=T0 + timedelta(hours=1)))
        elif identity == "deleted":
            newer.source_deleted_at = T0
        elif identity == "quarantined":
            newer.is_quarantined = True
        else:
            session.add(
                RawHealthDataSupersession(
                    old_raw_id=newer.id,
                    new_raw_id=older.id,
                    data_type=REST,
                    old_google_data_point_id=b["name"],
                    new_google_data_point_id=a["name"],
                    reason="duplicate",
                    old_fingerprint="a" * 64,
                    new_fingerprint="a" * 64,
                    same_reading=True,
                    new_payload_hash=older.payload_hash,
                )
            )
    await _summary(
        sessions,
        "resting_bpm",
        a,
        (61, "beatsPerMinute"),
        DashboardSources(),
        decoded=2 if identity == "resighted" else 1,
    )
    if identity == "deleted":
        await _summary(
            sessions,
            "resting_bpm",
            b,
            (59, "beatsPerMinute"),
            DashboardSources(include_source_deleted=True),
            decoded=2,
        )


async def check_google_summary_civil_day(
    sessions, monkeypatch, hours, resighted, *, packets: bool | Literal["fixture"] = False
):
    monkeypatch.setattr(google_daily_readers, "_SUMMARY_BATCH", 1)
    await _civil_packets(sessions, monkeypatch, packets)
    sample = T0 + timedelta(hours=hours)
    a = summary(REST, "a", beatsPerMinute=61, sampleTime={"physicalTime": sample.isoformat()})
    b = summary(REST, "b", beatsPerMinute=59)
    await store(sessions, REST, a, b)
    winner, value = (a, 61) if resighted == "a" else (b, 59)
    async with sessions.begin() as session:
        older, newer = await _raw(session, a), await _raw(session, b)
        assert as_utc(older.source_start_time) == sample
        assert as_utc(newer.source_start_time) == T0
        older.last_seen_at = newer.last_seen_at = T0
        session.add(
            RawHealthDataSeen(
                raw_id=(older if resighted == "a" else newer).id,
                last_seen_at=T0 + timedelta(days=2),
            )
        )
    await _civil_summary_modes(sessions, winner, value, decoded=2, packets=packets)
    async with sessions() as session:
        bounds = await google_daily_readers.archive_bounds(
            session, "heart", DAY + timedelta(days=1), ZoneInfo("UTC")
        )
    assert bounds.earliest == bounds.latest == DAY
    tomorrow = daily_window(DAY + timedelta(days=1), 1, ZoneInfo("UTC"))
    for projected in (False, True):
        trace = ArchiveTrace(decoded_summaries={})
        sources = DashboardSources(metrics=("resting_bpm",), project_google_summaries=projected)
        async with sessions() as session:
            reads = await google_daily_readers.daily_values(
                session, tomorrow, tomorrow.first, ZoneInfo("UTC"), sources, trace
            )
        assert reads == () and trace.scalars == trace.decoded_summaries == {}


async def _civil_summary_modes(
    sessions, record, value, *, decoded=1, packets: bool | Literal["fixture"] = False
):
    for projected in (False, True):
        for packed in (False, True) if packets else (False,):
            trace = ArchiveTrace(decoded_summaries={}, dashboard_step_packets=packed)
            sources = DashboardSources(
                metrics=("resting_bpm", "steps") if packets else ("resting_bpm",),
                project_google_summaries=projected,
            )
            async with sessions() as session:
                raw = await _raw(session, record)
                packet_reader = google_daily_readers.packed_steps
                attempts = packet_reader.await_count if isinstance(packet_reader, AsyncMock) else 0
                reads = await google_daily_readers.daily_values(
                    session, WINDOW, DAY, ZoneInfo("UTC"), sources, trace
                )
                if packets:
                    assert isinstance(packet_reader, AsyncMock)
                    assert packet_reader.await_count == attempts + int(packed)
                assert len(reads) == 1
                assert reads[0].days[DAY]["resting_bpm"].value == value
                if packets:
                    assert reads[0].days[DAY]["steps"].value == 13
                witness = trace.scalars[DAY, "resting_bpm", "FITBIT"]
                assert witness.method_version == "google/resting_bpm/beatsPerMinute/1"
                assert witness.ids == (f"raw.google.{raw.id}.{raw.payload_hash}",)
                assert trace.decoded_summaries == {(DAY, "resting_bpm", "FITBIT"): decoded}


def discordant_rest(name="z", *, hours=24, value=61, **kwargs):
    sample = T0 + timedelta(hours=hours)
    return summary(
        REST, name, beatsPerMinute=value, sampleTime={"physicalTime": sample.isoformat()}, **kwargs
    )


def supersede_rest(old, new, *, fingerprints=("a" * 64, "a" * 64)):
    return RawHealthDataSupersession(
        old_raw_id=old.id,
        new_raw_id=new.id,
        data_type=REST,
        old_google_data_point_id=old.google_data_point_id,
        new_google_data_point_id=new.google_data_point_id,
        reason="duplicate",
        old_fingerprint=fingerprints[0],
        new_fingerprint=fingerprints[1],
        same_reading=True,
        new_payload_hash=new.payload_hash,
    )


async def _civil_packets(sessions, monkeypatch, packets):
    if not packets:
        return
    record = steps(count=13)
    await store(sessions, "steps", record)
    if packets == "fixture":
        async with sessions() as session:
            raw = await _raw(session, record)
            witness = f"raw.google.{raw.id}.{raw.payload_hash}"

        async def documents(*args, **kwargs):
            assert kwargs["with_evidence"]
            yield record, witness

        monkeypatch.setattr(google_step_packets, "packed_documents", documents)
    else:
        await step_maintenance.refresh_step_hours(sessions)
    original = google_daily_readers.packed_steps

    async def require_packet(*args, **kwargs):
        assert await original(*args, **kwargs)
        return True

    monkeypatch.setattr(google_daily_readers, "packed_steps", AsyncMock(side_effect=require_packet))


async def check_civil_rejected_rivals(sessions, monkeypatch, state, *, packets=False):
    monkeypatch.setattr(google_daily_readers, "_SUMMARY_BATCH", 1)
    await _civil_packets(sessions, monkeypatch, packets)
    a = summary(REST, "a", beatsPerMinute=59)
    b = discordant_rest(value={"negative": -1, "zero": 0}.get(state, 61))
    await store(sessions, REST, a, b)
    async with sessions.begin() as session:
        older, newer = await _raw(session, a), await _raw(session, b)
        older.last_seen_at, newer.last_seen_at = T0, T0 + timedelta(days=1)
    if state not in ("negative", "zero"):
        await _civil_summary_modes(sessions, b, 61, decoded=2, packets=packets)
        async with sessions.begin() as session:
            older, newer = await _raw(session, a), await _raw(session, b)
            if state == "superseded":
                session.add(supersede_rest(newer, older))
            elif state == "quarantined":
                newer.is_quarantined = True
            else:
                newer.source_deleted_at = T0 + timedelta(days=2)
    await _civil_summary_modes(sessions, a, 59, packets=packets)


async def check_civil_rivals(sessions, monkeypatch, *, packets=False):
    monkeypatch.setattr(google_daily_readers, "_SUMMARY_BATCH", 1)
    await _civil_packets(sessions, monkeypatch, packets)
    a = discordant_rest()
    await store(
        sessions,
        REST,
        *(summary(REST, f"rival-{i:02}", beatsPerMinute=59) for i in range(64)),
        a,
    )
    await _civil_summary_modes(sessions, a, 61, decoded=65, packets=packets)


# Spelling of the retained JSON date member and its September 29 civil key.
# A 29 followed by 4,096 fractional zeros has 4,098 coefficient digits.
_DAY_KEY = "2026-09-29"
_DATE_OBJECT = '{"year": 2026, "month": 9, "day": %s}'
DATE_PARTS = (
    ('{"year": 2026.0, "month": 9.0, "day": 29.0}', _DAY_KEY),
    ('{"year": 2026, "month": 13, "day": 29}', None),
    (_DATE_OBJECT % "0", None),
    (_DATE_OBJECT % "29.25", None),
    ('{"year": 2026, "month": 2, "day": 30}', None),
    ('"2026-09-2-9"', None),
    ('"2026-W40-2"', _DAY_KEY),
    pytest.param(_DATE_OBJECT % dumps("0" * 4298 + "29"), _DAY_KEY, id="string-4300-digits"),
    pytest.param(
        _DATE_OBJECT % dumps("0_" * 4298 + "٢_９"),
        _DAY_KEY,
        id="string-4300-digits-with-separators",
    ),
    pytest.param(_DATE_OBJECT % dumps("0" * 4299 + "29"), None, id="string-4301-digits"),
    pytest.param(_DATE_OBJECT % dumps("0" * 4301 + "29"), None, id="string-4301-leading-zeros"),
    (_DATE_OBJECT % dumps("\u2003+٢_９\t"), _DAY_KEY),
    (_DATE_OBJECT % dumps("\u001c29"), None),
    (_DATE_OBJECT % dumps("2__9"), None),
    pytest.param(
        _DATE_OBJECT % ("29." + "0" * 4094), _DAY_KEY, id="number-4096-coefficient-digits"
    ),
    pytest.param(_DATE_OBJECT % ("29." + "0" * 4095), None, id="number-4097-coefficient-digits"),
    pytest.param(_DATE_OBJECT % ("29." + "0" * 4096), None, id="number-4096-fractional-zeros"),
    (_DATE_OBJECT % "29.00000000000000000000000000001", None),
    pytest.param(_DATE_OBJECT % ("29e" + "0" * 19_997), _DAY_KEY, id="zero-exponent-at-limit"),
    pytest.param(_DATE_OBJECT % ("29e" + "0" * 19_998), _DAY_KEY, id="zero-exponent-over-limit"),
    pytest.param(_DATE_OBJECT % ("29e-" + "0" * 21_000), _DAY_KEY, id="padded-negative-zero"),
    pytest.param(_DATE_OBJECT % ("29e+" + "0" * 21_000), _DAY_KEY, id="padded-positive-zero"),
    (_DATE_OBJECT % "2.9e1", _DAY_KEY),
    (_DATE_OBJECT % "290e-1", _DAY_KEY),
    pytest.param(
        _DATE_OBJECT % ("2.9e" + "0" * 19_995 + "1"), _DAY_KEY, id="nonzero-exponent-at-limit"
    ),
    pytest.param(
        _DATE_OBJECT % ("2.9e" + "0" * 19_996 + "1"), _DAY_KEY, id="nonzero-exponent-over-limit"
    ),
    pytest.param(
        _DATE_OBJECT % ("2.9E+" + "0" * 21_000 + "1"), _DAY_KEY, id="padded-positive-exponent"
    ),
    pytest.param(
        _DATE_OBJECT % ("290e-" + "0" * 20_000 + "1"), _DAY_KEY, id="padded-negative-exponent"
    ),
    pytest.param(
        _DATE_OBJECT % ("0." + "0" * 20_000 + "29e20002"), _DAY_KEY, id="long-mantissa-cancels"
    ),
    pytest.param(
        _DATE_OBJECT % ("29" + "0" * 4094 + "e-4094"), _DAY_KEY, id="retained-4096-digits"
    ),
    pytest.param(_DATE_OBJECT % ("29" + "0" * 4095 + "e-4095"), None, id="retained-4097-digits"),
)


async def check_civil_date_parts(sessions, date_spelling, expected):
    b = discordant_rest()
    b[RecordType(REST).json_key]["date"] = "date-probe"
    await _insert_civil_fixture(sessions, b, date_spelling=date_spelling)
    async with sessions() as session:
        relation = civil_summary_candidates(session, DAY, DAY + timedelta(days=1), (REST,))
        keys = (await session.scalars(select(relation.c.civil_day))).all()
        assert keys == ([expected] if expected else [])
    neighbor = summary(REST, "a", beatsPerMinute=61)
    await store(sessions, REST, neighbor)
    async with sessions.begin() as session:
        (await _raw(session, neighbor)).last_seen_at = T0
    await _civil_summary_modes(
        sessions,
        b if expected else neighbor,
        61.5 if expected else 61,
        decoded=2 if expected else 1,
    )


async def _insert_civil_fixture(
    sessions, record, *, hours=24, date_spelling=None, value: str | float = 61.5
):
    record[RecordType(REST).json_key]["beatsPerMinute"] = value
    started = T0 + timedelta(hours=hours)
    async with sessions.begin() as session:
        spelling = dumps(record)
        if date_spelling is not None:
            spelling = spelling.replace('"date-probe"', date_spelling)
        body = literal(spelling, Text)
        await session.execute(
            insert(RawHealthData).values(
                data_type=REST,
                google_data_point_id=record["name"],
                raw_json=cast(body, RawJSON)
                if database(session).raw_json_respells_numbers
                else body,
                payload_hash="a" * 64,
                source_start_time=started,
                source_end_time=started,
                first_seen_at=T0,
                last_seen_at=T0 + timedelta(days=1),
            )
        )


async def check_civil_summary_budget(sessions, monkeypatch, unit, short, previous):
    monkeypatch.setattr(google_daily_readers, "_SUMMARY_BATCH", 1)
    valid = summary(REST, "a", beatsPerMinute=59)
    rejected = discordant_rest(value=0)
    await store(sessions, REST, valid, rejected)
    timestamp_only = discordant_rest("bad-date", day=DAY + timedelta(days=1))
    await _insert_civil_fixture(sessions, timestamp_only, hours=0)
    async with sessions() as session:
        ids = (
            await session.execute(
                select(
                    RawHealthData.id,
                    cast(RawHealthData.id, Text).label("id_text"),
                    cast(RawHealthData.raw_json, Text).label("body_text"),
                )
            )
        ).all()
        sizes = {
            ("raw_health_data", identifier): len((id_text + body).encode())
            for identifier, id_text, body in ids
        }
        winner = await _raw(session, valid)
        expected = f"raw.google.{winner.id}.{winner.payload_hash}"
    total = sum(sizes.values())
    rows, size = 3, total
    if short:
        rows, size = (2, total) if unit == "rows" else (3, total - 1)
    for projected in (False, True):
        parent = DailyInputBudget(rows, size) if previous else None
        original = {}
        if parent is not None:
            member, member_size = next(iter(sizes.items()))
            parent.add(*member, member_size, scope="google.resting_bpm")
            original = parent.inputs.copy()
        budget = DailyInputBudget(rows, size, parent)
        trace = ArchiveTrace(budget=budget, decoded_summaries={})
        sources = DashboardSources(metrics=("resting_bpm",), project_google_summaries=projected)

        def charge_before_decode(decode, budget=budget):
            def check(*args):
                assert not short
                assert budget.inputs == sizes
                return decode(*args)

            return check

        found = {}
        with monkeypatch.context() as patch:
            for name in ("exact_json_loads", "json_operand"):
                patch.setattr(
                    google_summary_values,
                    name,
                    charge_before_decode(getattr(google_summary_values, name)),
                )
            async with sessions() as session:
                read = google_daily_readers.read_summaries(session, WINDOW, sources, found, trace)
                if short:
                    with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
                        await read
                    assert found == trace.scalars == trace.decoded_summaries == budget.inputs == {}
                    assert parent is None or parent.inputs == original
                    continue
                await read
        assert parent is None or parent.inputs == original
        budget.commit()
        assert parent is None or parent.inputs == sizes
        assert budget.inputs == sizes and budget.size == total
        assert budget.memberships == dict.fromkeys(sizes, {"google.resting_bpm"})
        assert found["FITBIT"].days[DAY]["resting_bpm"].value == 59
        witness = trace.scalars[DAY, "resting_bpm", "FITBIT"]
        assert witness.ids == (expected,)
        assert witness.method_version == "google/resting_bpm/beatsPerMinute/1"
        assert trace.decoded_summaries == {(DAY, "resting_bpm", "FITBIT"): 1}


async def check_lone_remote_bounds(sessions):
    await store(sessions, REST, discordant_rest())
    async with sessions() as session:
        bounds = await google_daily_readers.archive_bounds(session, "heart", DAY, ZoneInfo("UTC"))
    assert bounds.earliest == bounds.latest == DAY


async def check_selected_civil_charge(sessions):
    record = discordant_rest()
    await store(sessions, REST, record)
    context = selected_build_context()
    budget = DailyInputBudget(1, 10_000)
    async with sessions() as session:
        raw = await _raw(session, record)
        result = await context.build(session, DAY, "UTC", budget=budget)
        assert result.selected["resting_bpm"].value == 61
        assert result.selected["resting_bpm"].evidence.ids == (
            f"raw.google.{raw.id}.{raw.payload_hash}",
        )
        assert result.input_rows == 1
        assert list(budget.inputs) == [("raw_health_data", raw.id)]
        assert result.input_bytes == budget.size > 0
        with pytest.raises(BudgetError, match="input_budget_exceeded"):
            await context.build(session, DAY, "UTC", budget=DailyInputBudget(0, 0))


class _PayloadCursor:
    def __init__(self, rows, delivered, width, closed):
        self.rows = rows
        self.delivered = delivered
        self.width = width
        self.closed = closed

    async def __aiter__(self):
        async for row in self.rows:
            self.delivered.append(sum(len(value) for value in row[1 : 1 + self.width] if value))
            yield row

    async def close(self):
        await self.rows.close()
        self.closed.append(True)


def _observe_refused_payload(monkeypatch, projected):
    stream = AsyncSession.stream
    delivered, closed, decoded = [], [], []

    async def watch(session, statement, *args, **kwargs):
        rows = await stream(session, statement, *args, **kwargs)
        if "summary_days" in str(statement):
            return _PayloadCursor(rows, delivered, 2 if projected else 1, closed)
        return rows

    def track_decode(function):
        def observe(*args, **kwargs):
            decoded.append(function.__name__)
            return function(*args, **kwargs)

        return observe

    monkeypatch.setattr(AsyncSession, "stream", watch)
    for name in ("exact_json_loads", "json_operand"):
        decoder = getattr(google_summary_values, name)
        monkeypatch.setattr(google_summary_values, name, track_decode(decoder))
    return delivered, closed, decoded


async def check_civil_payload_refusal(sessions, monkeypatch, mode, batch, projected):
    monkeypatch.setattr(google_daily_readers, "_SUMMARY_BATCH", batch)
    probe = discordant_rest()
    large = mode != "direct"
    value = "x" * (16 * 1024**2 + 1 if large else 1_200_000)
    if not large:
        if projected:
            probe.pop("dataSource")
        payload = probe[RecordType(REST).json_key]
        payload["beatsPerMinute"] = value
        payload["padding"] = ""
        payload["padding"] = "y" * (1_700_301 - len(dumps(probe)))
    await _insert_civil_fixture(sessions, probe, value=value)
    delivered, closed, decoded = _observe_refused_payload(monkeypatch, projected)
    async with sessions() as session:
        if mode.startswith("selected"):
            budget = DailyInputBudget(50_000, 16 * 1024**2) if mode == "selected-parent" else None
            with pytest.raises(BudgetError, match="input_budget_exceeded"):
                await selected_build_context().build(session, DAY, "UTC", budget=budget)
            assert budget is None or budget.inputs == {}
        else:
            sources = DashboardSources(metrics=("resting_bpm",), project_google_summaries=projected)
            budget = DailyInputBudget(50_000, 16 * 1024**2) if large else DailyInputBudget(0, 0)
            trace = ArchiveTrace(budget=budget, decoded_summaries={})
            found = {}
            with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
                await google_daily_readers.read_summaries(session, WINDOW, sources, found, trace)
            assert found == trace.scalars == trace.decoded_summaries == budget.inputs == {}
    assert delivered == [0]
    assert decoded == []
    assert closed == [True]


def _rest_replacement(hours, padding=0):
    record = discordant_rest("a", hours=hours, value=62)
    if padding:
        record[RecordType(REST).json_key]["padding"] = "x" * padding
    return record


async def _rest_identity_and_charge(sessions, record):
    async with sessions() as session:
        raw = RawHealthData
        size = text_bytes(session, raw.id) + text_bytes(session, raw.raw_json)
        identifier, charge = (
            await session.execute(
                select(raw.id, size).where(raw.google_data_point_id == record["name"])
            )
        ).one()
        # PostgreSQL renders the same UUID with four hyphens.
        return (
            ("raw_health_data", identifier),
            charge,
            4 * database(session).raw_json_respells_numbers,
        )


async def check_civil_summary_credit(sessions, monkeypatch, replacement, projected, previous):
    initial = _rest_replacement(1, 1) if replacement == "shrink" else discordant_rest("a", hours=1)
    await store(sessions, REST, initial)
    member, size, offset = await _rest_identity_and_charge(sessions, initial)
    assert size == (311 if replacement == "shrink" else 295) + offset
    charged = DailyInputBudget(1, size)
    charged.add(*member, size, scope="google.resting_bpm")
    budget = DailyInputBudget(1, size, charged) if previous else charged
    if replacement != "unchanged":
        record = _rest_replacement(1, 16 * 1024**2 + 1 if replacement == "grow" else 0)
        await store(sessions, REST, record)
        new_size = 16_777_527 if replacement == "grow" else 295
        assert await _rest_identity_and_charge(sessions, record) == (
            member,
            new_size + offset,
            offset,
        )
    refused = replacement in ("grow", "shrink")
    delivered, closed, decoded = _observe_refused_payload(monkeypatch, projected)
    sources = DashboardSources(metrics=("resting_bpm",), project_google_summaries=projected)
    trace = ArchiveTrace(budget=budget, decoded_summaries={})
    found = {}
    async with sessions() as session:
        read = google_daily_readers.read_summaries(session, WINDOW, sources, found, trace)
        if refused:
            with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
                await read
        else:
            await read
    assert charged.inputs == {member: size} and charged.size == size
    assert closed == [True]
    if refused:
        assert found == trace.scalars == trace.decoded_summaries == {}
        assert delivered == [0] and decoded == []
        assert budget.inputs == ({} if previous else charged.inputs)
    else:
        budget.commit()
        assert found["FITBIT"].days[DAY]["resting_bpm"].value == (
            61 if replacement == "unchanged" else 62
        )
        assert budget.inputs == {member: size} and budget.size == size
        assert budget.memberships == {member: {"google.resting_bpm"}}
        assert delivered[0] > 0 and decoded


async def check_overlapping_summary_credit(sessions, monkeypatch, replacement, projected):
    unpadded = discordant_rest("a", hours=1)
    padded = _rest_replacement(1, 1)
    initial = padded if replacement == "shrink" else unpadded
    middle = unpadded if replacement == "shrink" else padded
    if replacement == "same-size":
        middle = _rest_replacement(1)
    await store(sessions, REST, initial)
    member, child_size, offset = await _rest_identity_and_charge(sessions, initial)
    assert child_size == (311 if replacement == "shrink" else 295) + offset
    parent = DailyInputBudget(1, 311 + offset)
    child = DailyInputBudget(1, 311 + offset, parent)
    sources = DashboardSources(metrics=("resting_bpm",), project_google_summaries=projected)

    async def read(budget):
        async with sessions() as session:
            await google_daily_readers.read_summaries(
                session, WINDOW, sources, {}, ArchiveTrace(budget=budget)
            )

    await read(child)
    await store(sessions, REST, middle)
    await read(parent)
    await store(sessions, REST, initial)
    parent_size = (311 if replacement == "grow" else 295) + offset
    assert child.inputs == {member: child_size}
    assert parent.inputs == {member: parent_size}
    delivered, closed, decoded = _observe_refused_payload(monkeypatch, projected)
    statements = []
    async with sessions() as session:
        bind = (await session.connection()).sync_connection
        event.listen(bind, "before_cursor_execute", lambda *args: statements.append(args[2]))
        found = {}
        trace = ArchiveTrace(budget=child, decoded_summaries={})
        reread = google_daily_readers.read_summaries(session, WINDOW, sources, found, trace)
        if replacement == "same-size":
            await reread
            assert found["FITBIT"].days[DAY]["resting_bpm"].value == 61
            assert len(statements) == 1 and sum(delivered) > 0
        else:
            with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
                await reread
            assert sum(delivered) == 0
            assert statements == closed == decoded == []
            assert found == trace.scalars == trace.decoded_summaries == {}
    assert child.inputs == {member: child_size}
    assert parent.inputs == {member: parent_size}


async def check_fresh_replacement_refusal(sessions, monkeypatch, projected):
    initial = discordant_rest("a", hours=1)
    await store(sessions, REST, initial)
    member, size, offset = await _rest_identity_and_charge(sessions, initial)
    assert size == 295 + offset
    record = _rest_replacement(1, 16 * 1024**2 + 1)
    await store(sessions, REST, record)
    assert await _rest_identity_and_charge(sessions, record) == (
        member,
        16_777_527 + offset,
        offset,
    )
    delivered, closed, decoded = _observe_refused_payload(monkeypatch, projected)
    sources = DashboardSources(metrics=("resting_bpm",), project_google_summaries=projected)
    trace = ArchiveTrace(budget=DailyInputBudget(1, size))
    async with sessions() as session:
        with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
            await google_daily_readers.read_summaries(session, WINDOW, sources, {}, trace)
    assert delivered == [0] and closed == [True] and decoded == []


async def check_selected_credit_replacement(sessions, monkeypatch, hours, interleaved):
    initial = discordant_rest("a", hours=hours)
    await store(sessions, REST, initial)
    member, size, offset = await _rest_identity_and_charge(sessions, initial)
    assert size == 295 + offset
    charged = DailyInputBudget(1, size)
    charged.add(*member, size, scope="google.resting_bpm")
    record = _rest_replacement(hours, 16 * 1024**2 + 1)
    delivered, closed, decoded = _observe_refused_payload(monkeypatch, False)
    if interleaved:
        await _interleave_summary_correction(sessions, monkeypatch, record, member, size)
    else:
        await store(sessions, REST, record)
    context = selected_build_context()
    async with sessions() as session:
        with pytest.raises(BudgetError, match="input_budget_exceeded"):
            await context.build(session, DAY, "UTC", budget=charged)
    assert charged.inputs == {member: size} and charged.size == size
    assert decoded == []
    assert sum(delivered) == 0 and closed == [True] * len(delivered)
    if interleaved:
        assert delivered == [0]
    async with sessions() as session:
        assert (await _raw(session, record)).id == member[1]


async def _interleave_summary_correction(sessions, monkeypatch, record, member, size):
    preflight = DailyInputBudget.preflight
    stream = AsyncSession.stream
    ready = False

    async def preflight_summary(budget, session, statement):
        nonlocal ready
        await preflight(budget, session, statement)
        ready |= budget.inputs == {member: size}

    async def collect_after_commit(session, statement, *args, **kwargs):
        if "summary_admission" in str(statement):
            assert ready
            await store(sessions, REST, record)
        return await stream(session, statement, *args, **kwargs)

    monkeypatch.setattr(DailyInputBudget, "preflight", preflight_summary)
    monkeypatch.setattr(AsyncSession, "stream", collect_after_commit)


class _MixedReadCursor:
    def __init__(self, rows, capture):
        self.rows = rows
        self.capture = capture

    async def __aiter__(self):
        async for row in self.rows:
            self.capture.append(
                tuple(len(value) if isinstance(value, str) else value for value in row)
            )
            yield row

    async def close(self):
        await self.rows.close()


async def _mixed_packet_mode(sessions, monkeypatch, mode, record):
    if mode == "pg-packet":
        await step_maintenance.refresh_step_hours(sessions)
        return
    if mode == "raw":
        return

    async def documents(session, *args, **kwargs):
        if mode == "fallback":
            raise PacketsUnusable
        assert kwargs["with_evidence"]
        raw = RawHealthData
        rows = await session.stream(
            select(cast(raw.raw_json, Text), raw.id, raw.payload_hash).where(
                raw.google_data_point_id == record["name"]
            )
        )
        try:
            async for body, identifier, sha in rows:
                yield loads(body), f"raw.google.{identifier}.{sha}"
        finally:
            await rows.close()

    monkeypatch.setattr(google_step_packets, "packed_documents", documents)


async def check_mixed_civil_refusal(sessions, monkeypatch, mode, projected):
    record = steps(count=13)
    await store(sessions, "steps", record)
    rest = discordant_rest()
    await store(sessions, REST, rest)
    (_, identifier), size, _ = await _rest_identity_and_charge(sessions, rest)
    await _mixed_packet_mode(sessions, monkeypatch, mode, record)
    packet = AsyncMock(wraps=google_daily_readers.packed_steps)
    monkeypatch.setattr(google_daily_readers, "packed_steps", packet)
    stream = AsyncSession.stream
    statements, cursors = [], []

    def executed(*args):
        statements.append(args[2])

    async def watch(session, statement, *args, **kwargs):
        rows = await stream(session, statement, *args, **kwargs)
        cursors.append([])
        return _MixedReadCursor(rows, cursors[-1])

    monkeypatch.setattr(AsyncSession, "stream", watch)
    delivered, closed, decoded = _observe_refused_payload(monkeypatch, projected)
    async with sessions() as session:
        sources = DashboardSources(
            metrics=("steps", "resting_bpm"), project_google_summaries=projected
        )
        budget = DailyInputBudget(0, 0)
        trace = ArchiveTrace(
            budget=budget, decoded_summaries={}, dashboard_step_packets=mode != "raw"
        )
        bind = session.get_bind()
        event.listen(bind, "before_cursor_execute", executed)
        try:
            with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
                await google_daily_readers.daily_values(
                    session, WINDOW, DAY, ZoneInfo("UTC"), sources, trace
                )
        finally:
            event.remove(bind, "before_cursor_execute", executed)
    assert len(statements) == len(cursors) == 1, cursors
    assert "summary_admission" in statements[0]
    assert cursors == [
        [
            (
                len(REST),
                *((None,) * (2 if projected else 1)),
                len(DAY.isoformat()),
                identifier,
                64,
                len("raw_health_data"),
                identifier,
                size,
                len("google.resting_bpm"),
                True,
                False,
            )
        ]
    ]
    assert delivered == [0] and closed == [True] and decoded == []
    packet.assert_not_awaited()
    assert budget.inputs == budget.memberships == {}
    assert trace.scalars == trace.decoded_summaries == {}


async def _refresh_packets(sessions):
    for _ in range(10):
        await step_maintenance.refresh_step_hours(sessions)
        if await step_maintenance.fill_is_ready(sessions):
            break
    await step_maintenance.refresh_step_hours(sessions)


async def check_google_steps(sessions, fields, expected, *, packets=False, exact=False):
    interval = {"startTime": T0.isoformat(), "endTime": (T0 + timedelta(hours=1)).isoformat()}
    record = point("steps", "one", {"interval": interval, **fields})
    live = None
    if packets and expected is None:
        live = await _seed_packet_rejection(sessions, record, interval)
    stats = await store(sessions, "steps", record)
    assert stats.normalized == int(expected is not None)
    if live is not None:
        async with sessions() as session:
            raw = await _raw(session, record)
            projection = await session.scalar(
                select(Steps).where(Steps.google_data_point_id == record["name"])
            )
            assert raw.raw_json == record
            assert projection is not None and projection.count == 77
    if exact:
        exact_record = point(
            "steps", "exact", {"interval": interval, "count": "probe", "countSum": 9}
        )
        async with sessions.begin() as session:
            await _insert_exact(session, "steps", exact_record, "-1e-10000")
            session.add(
                Steps(
                    google_data_point_id=exact_record["name"],
                    start_time=T0,
                    end_time=T0 + timedelta(hours=1),
                    count=0,
                )
            )
    value, field, _ = _intraday_measurement("steps", fields)
    assert (value, field) == (expected, "count")
    if packets:
        await _refresh_packets(sessions)
    calendar = CalendarRead(DAY, ZoneInfo("UTC"), DashboardSources())
    if live is not None:
        # The corrected raw payload must itself reach the packet decoder.
        async with sessions() as session:
            documents = [
                document
                async for document in packed_documents(
                    session, WINDOW.start, WINDOW.start, WINDOW.stop, lambda *_: True
                )
            ]
            assert documents == [record, live]
    for packed in (False, True) if packets else (False,):
        found, trace = {}, ArchiveTrace()
        async with sessions() as session:
            if packed:
                assert await google_step_packets.packed_steps(
                    session, WINDOW, found, calendar, trace=trace
                )
            else:
                await google_daily_readers.read_steps(
                    session, WINDOW, found, calendar=calendar, trace=trace
                )
            existing = await _raw(session, live if live is not None else record)
            archived = await _raw(session, exact_record) if exact else None
        if expected is None and live is None:
            assert found == trace.scalars == {}
            continue
        total = 18 if exact else 13 if live is not None else expected
        assert found["FITBIT"].days[DAY]["steps"].value == total
        [witness] = trace.scalars.values()
        assert witness.method_version == "google/steps/interval_prorated/1"
        assert set(witness.ids) == {
            f"raw.google.{row.id}.{row.payload_hash}" for row in (existing, archived) if row
        }


async def _seed_packet_rejection(sessions, record, interval):
    seed = point("steps", "one", {"interval": interval, "count": 77})
    assert seed["name"] == record["name"]
    live = point(
        "steps",
        "live",
        {
            "interval": {
                "startTime": (T0 + timedelta(hours=2)).isoformat(),
                "endTime": (T0 + timedelta(hours=3)).isoformat(),
            },
            "count": 13,
        },
    )
    await store(sessions, "steps", seed, live)
    return live


STEP_EXPONENTS = (
    ("1e-999999999999999999", None),
    ("1e-100000000000000000000", None),
    ("-1e100000000000000000000", 9),
    ("1e100000000000000000000", None),
    ("-1e400", 9),
    ("NaN", None),
    ("-Infinity", None),
)


async def check_google_step_exponent(sessions, count, expected, *, correction):
    interval = {"startTime": T0.isoformat(), "endTime": (T0 + timedelta(hours=1)).isoformat()}
    fields = {"count": count, "countSum": 9}
    record = point("steps", "one", {"interval": interval, **fields})
    if correction:
        await store(sessions, "steps", point("steps", "one", {"interval": interval, "count": 77}))
    await store(sessions, "steps", record)
    assert _intraday_measurement("steps", fields)[:2] == (expected, "count")
    calendar = CalendarRead(DAY, ZoneInfo("UTC"), DashboardSources())
    found, trace = {}, ArchiveTrace()
    async with sessions() as session:
        raw = await _raw(session, record)
        projection = await session.scalar(select(Steps))
        stored = expected if expected is not None else (77 if correction else None)
        assert (projection.count if projection is not None else None) == stored
        await google_daily_readers.read_steps(
            session, WINDOW, found, calendar=calendar, trace=trace
        )
        bounds = await google_daily_readers.archive_bounds(session, "steps", DAY, calendar.zone)
    edge = DAY if expected is not None else None
    assert (bounds.earliest, bounds.latest) == (edge, edge)
    if expected is None:
        assert found == trace.scalars == {}
    else:
        assert found["FITBIT"].days[DAY]["steps"].value == expected
        [witness] = trace.scalars.values()
        assert witness.method_version == "google/steps/interval_prorated/1"
        assert witness.ids == (f"raw.google.{raw.id}.{raw.payload_hash}",)


async def _insert_exact(session, kind, record, spelling):
    raw_text = dumps(record).replace('"probe"', spelling)
    adapter = database(session)
    document = literal(raw_text, Text)
    await session.execute(
        insert(RawHealthData).values(
            data_type=kind,
            google_data_point_id=record["name"],
            raw_json=cast(document, RawJSON) if adapter.raw_json_respells_numbers else document,
            payload_hash="a" * 64,
            source_start_time=T0,
            source_end_time=T0 + timedelta(hours=1) if kind == "steps" else T0,
            first_seen_at=T0,
            last_seen_at=T0,
        )
    )
    stored = await session.scalar(
        select(adapter.retained_text(RawHealthData.raw_json)).where(
            RawHealthData.google_data_point_id == record["name"]
        )
    )
    member = "count" if kind == "steps" else "averagePercentage"
    decoded = loads(stored, parse_float=Decimal)
    assert decoded[RecordType(kind).json_key][member] == Decimal(spelling)


async def check_google_summary_exact_token(sessions, spelling):
    record = summary(SPO2, "exact", averagePercentage="probe", percentage=97)
    async with sessions.begin() as session:
        await _insert_exact(session, SPO2, record, spelling)
    result = (97, "percentage") if spelling.startswith("-") else (None, None)
    await _summary(sessions, "spo2", record, result, DashboardSources())


async def check_google_oversized_date_component(sessions, year):
    readable = summary(REST, "in-range", beatsPerMinute=61)
    await store(sessions, REST, readable)
    async with sessions.begin() as session:
        for name, shift in (("distant", 500), ("in-window", 0)):
            bad = summary(REST, name, beatsPerMinute=59)
            bad[RecordType(REST).json_key]["date"] = {"year": "huge-year", "month": 9, "day": 29}
            text = dumps(bad).replace('"huge-year"', year)
            document = literal(text, Text)
            day = T0 + timedelta(days=shift)
            await session.execute(
                insert(RawHealthData).values(
                    data_type=REST,
                    google_data_point_id=bad["name"],
                    raw_json=cast(document, RawJSON)
                    if database(session).raw_json_respells_numbers
                    else document,
                    payload_hash="a" * 64,
                    source_start_time=day,
                    source_end_time=day,
                    first_seen_at=T0,
                    last_seen_at=T0,
                )
            )
    await _summary(
        sessions,
        "resting_bpm",
        readable,
        (61, "beatsPerMinute"),
        DashboardSources(metrics=("resting_bpm",)),
    )
