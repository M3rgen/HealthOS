"""Literal operands, storage decisions and raw witnesses across the daily entry paths."""

from dataclasses import dataclass
from datetime import UTC, timedelta
from decimal import Decimal, InvalidOperation, getcontext
from hashlib import sha256
from json import dumps, loads
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from derived_records import DAY, T0, point, steps, store, summary
from garmin_records import store_page
from sqlalchemy import Text, cast, insert, literal, select
from test_apple_readers import DAY as APPLE_DAY
from test_apple_readers import at

from app.core.daily_operands import json_operand
from app.core.records import RecordType
from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminRawRecord
from app.models.health import (
    HeartRateVariability,
    OxygenSaturation,
    RestingHeartRate,
    ScalarMetric,
    Steps,
)
from app.models.state import RawHealthData, RawJSON
from app.models.step_projection import StepProjectionState
from app.parsers.google_daily import daily_field
from app.services.archive import normalize
from app.services.interpretation import google_daily_readers, google_step_packets
from app.services.interpretation.google_step_packets import packed_steps
from app.services.interpretation.interpretation_intraday import _intraday_measurement
from app.services.providers import apple_readers
from app.services.providers.apple_normalize import normalize_archive, rebuild_values
from app.services.providers.apple_normalize_rows import hae_quantity_choice
from app.services.providers.apple_receiver import receive_hae
from app.services.providers.garmin_normalize import normalize_window
from app.services.readers import (
    ArchiveBounds,
    ArchiveTrace,
    CalendarRead,
    DashboardSources,
    daily_window,
    read_current_steps,
    step_maintenance,
)
from app.services.readers.step_packets import packed_documents
from support.daily_validity_garmin import BACKUP, MAIN, NOW, _read_resting, _records
from support.daily_validity_garmin import DAY as GARMIN_DAY
from support.daily_validity_google import HRV, REST, SPO2, WINDOW, _summary
from support.daily_validity_hae import TARGETS, ZONE, _request

STEPS, GARMIN = "steps", "garmin"
HAE_STEPS, HAE_REST, HAE_HRV, HAE_SPO2 = (
    "step_count",
    "resting_heart_rate",
    "heart_rate_variability",
    "blood_oxygen_saturation",
)
APPLE_UNITS = {HAE_STEPS: "count", HAE_REST: "count/min", HAE_HRV: "s", HAE_SPO2: "%"}
APPLE_TARGETS = {HAE_STEPS: "steps", HAE_REST: "resting", HAE_HRV: "hrv", HAE_SPO2: "spo2"}
GOOGLE_FIELDS = {
    STEPS: ("steps", ("count", "countSum", "steps")),
    REST: ("resting_bpm", ("beatsPerMinute",)),
    HRV: (
        "hrv_ms",
        (
            "averageHeartRateVariabilityMilliseconds",
            "rootMeanSquareOfSuccessiveDifferencesMilliseconds",
            "deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds",
            "rmssd",
        ),
    ),
    SPO2: ("spo2", ("averagePercentage", "percentage", "average")),
}
OVERSIZED = "9" * 4301
MISSING_WIRE_NUMBER = "no-json-number"
RETAINED_NUMBER_ONLY = "retained-number-only"
CONTAINER = "native-container"
RETAINED_CONTAINER = "retained-container"
LOCAL_NUMBER_ONLY = "outside-jsonb-exponent"
BOTH = "number-and-string"


@dataclass(frozen=True)
class Decision:
    field: str | None
    stored: str | None
    day: float | None
    null_row: bool = False


@dataclass(frozen=True)
class Vector:
    projection: str
    spelling: str
    expected: Decision
    availability: str = BOTH
    lone: bool = False
    backup_operand: bool = False
    diagnostic: bool = False
    neighbor: bool = False


_ABSENT = Decision(None, None, None)
_FALLBACK = {
    STEPS: Decision("countSum", "9", 9),
    REST: _ABSENT,
    HRV: Decision("rmssd", "31", 31),
    SPO2: Decision("percentage", "97", 97),
    GARMIN: Decision(BACKUP, "58", 58),
    HAE_STEPS: Decision("qty", "9", 9),
    HAE_REST: Decision("qty", "62", 62),
    HAE_HRV: Decision("qty", "25", 25),
    HAE_SPO2: Decision("qty", "97", 97),
}
_NONFINITE = {**_FALLBACK, STEPS: _ABSENT, HRV: _ABSENT, SPO2: _ABSENT}


def _common_vectors():
    for projection, fallback in _FALLBACK.items():
        for spelling, availability in (
            ("bad", MISSING_WIRE_NUMBER),
            ("[9]", CONTAINER),
            ('{"value":9}', CONTAINER),
            ("-1e100000000000000000000", LOCAL_NUMBER_ONLY),
            (OVERSIZED, RETAINED_NUMBER_ONLY),
            ("-" + OVERSIZED, RETAINED_NUMBER_ONLY),
        ):
            yield Vector(projection, spelling, fallback, availability)
        for spelling in ("NaN", "-Infinity"):
            yield Vector(projection, spelling, _NONFINITE[projection], MISSING_WIRE_NUMBER)
        for spelling, availability in (
            ("1e400", RETAINED_NUMBER_ONLY),
            ("1e1_000", MISSING_WIRE_NUMBER),
            ("1e1_000_000_000_000_000_000_000", MISSING_WIRE_NUMBER),
            ("1e100000000000000000000", LOCAL_NUMBER_ONLY),
        ):
            expected = Decision(None, None, None, null_row=True) if projection == HRV else _ABSENT
            yield Vector(projection, spelling, expected, availability)


VECTORS = (
    *_common_vectors(),
    Vector(STEPS, "-1e400", _FALLBACK[STEPS], RETAINED_NUMBER_ONLY),
    Vector(STEPS, "-1e-10000", _FALLBACK[STEPS], RETAINED_NUMBER_ONLY),
    Vector(STEPS, "1e-10000", _ABSENT, RETAINED_NUMBER_ONLY),
    Vector(STEPS, "-0", Decision("count", "0", 0)),
    Vector(STEPS, "61", Decision("count", "61", 61)),
    Vector(REST, "61", Decision("beatsPerMinute", "61", 61)),
    Vector(
        REST,
        "0.00049999999999999999999",
        Decision("beatsPerMinute", "0", 0.0005),
        RETAINED_NUMBER_ONLY,
    ),
    Vector(REST, "1" + "0" * 4096 + "e-4096", _ABSENT, MISSING_WIRE_NUMBER),
    Vector(HRV, "61", Decision("averageHeartRateVariabilityMilliseconds", "61", 61)),
    Vector(
        HRV,
        "61",
        Decision("averageHeartRateVariabilityMilliseconds", "39", 61),
        backup_operand=True,
    ),
    Vector(HRV, "1e-10000", Decision(None, "0", None), RETAINED_NUMBER_ONLY),
    Vector(HRV, "-1e-10000", Decision("rmssd", "0", 31), RETAINED_NUMBER_ONLY),
    Vector(SPO2, "61", Decision("averagePercentage", "61", 61)),
    Vector(SPO2, "1e-10000", Decision(None, "0", None), RETAINED_NUMBER_ONLY),
    Vector(SPO2, "-1e-10000", _FALLBACK[SPO2], RETAINED_NUMBER_ONLY),
    Vector(SPO2, "1e-100000000000000000000", Decision(None, "0", None), LOCAL_NUMBER_ONLY),
    Vector(SPO2, "1e-10000", Decision(None, "0", None), RETAINED_NUMBER_ONLY, lone=True),
    Vector(SPO2, "1e-324", Decision(None, "0", None), RETAINED_NUMBER_ONLY, lone=True),
    Vector(SPO2, "bad", _ABSENT, MISSING_WIRE_NUMBER, diagnostic=True),
    Vector(SPO2, OVERSIZED, _ABSENT, RETAINED_NUMBER_ONLY, lone=True, neighbor=True),
    Vector(SPO2, "9" * 100_000, _ABSENT, MISSING_WIRE_NUMBER, lone=True, neighbor=True),
    Vector(GARMIN, "9999999.9994", Decision(MAIN, "9999999.999", 9999999.999)),
    Vector(GARMIN, "9999999.9995", _ABSENT),
    Vector(GARMIN, "[" + OVERSIZED + "]", _FALLBACK[GARMIN], RETAINED_CONTAINER),
    Vector(GARMIN, "0.00049999999999999999999", _FALLBACK[GARMIN], RETAINED_NUMBER_ONLY),
    Vector(
        GARMIN,
        "9999999.9994999999999999999999",
        Decision(MAIN, "9999999.999", 9999999.999),
        RETAINED_NUMBER_ONLY,
    ),
    Vector(
        GARMIN, "61.123499999999999999999", Decision(MAIN, "61.123", 61.123), RETAINED_NUMBER_ONLY
    ),
    Vector(
        GARMIN,
        "61.123499999999999999999",
        Decision(BACKUP, "61.123", 61.123),
        RETAINED_NUMBER_ONLY,
        backup_operand=True,
    ),
    Vector(HAE_STEPS, "-1e-10000", _FALLBACK[HAE_STEPS], RETAINED_NUMBER_ONLY),
    Vector(HAE_STEPS, "-0", Decision("Avg", "0", 0)),
    Vector(HAE_REST, "0.00049999999999999999999", _FALLBACK[HAE_REST], RETAINED_NUMBER_ONLY),
    Vector(
        HAE_REST,
        "0.00049999999999999999999",
        Decision(None, "-1", None),
        RETAINED_NUMBER_ONLY,
        backup_operand=True,
    ),
    Vector(HAE_SPO2, "0.00000049999999999999999999999", _FALLBACK[HAE_SPO2], RETAINED_NUMBER_ONLY),
    Vector(
        HAE_SPO2,
        "0.00000049999999999999999999999",
        _ABSENT,
        RETAINED_NUMBER_ONLY,
        backup_operand=True,
    ),
    Vector(HAE_SPO2, "100.00000000000000001", _ABSENT, RETAINED_NUMBER_ONLY),
    Vector(
        HAE_SPO2,
        "0.00000049999999999999999999999999999999999",
        _FALLBACK[HAE_SPO2],
        RETAINED_NUMBER_ONLY,
    ),
    Vector(HAE_SPO2, "0.0000004999999", _FALLBACK[HAE_SPO2]),
    Vector(HAE_SPO2, "0.0000005", Decision("Avg", "0.0001", None)),
    Vector(HAE_SPO2, "-1e999999999999999999", _FALLBACK[HAE_SPO2], MISSING_WIRE_NUMBER),
    Vector(HAE_HRV, "-1e999999999999999999", _FALLBACK[HAE_HRV], MISSING_WIRE_NUMBER),
    Vector(
        HAE_HRV,
        "2.470328229206232720882843964341105e-327",
        _FALLBACK[HAE_HRV],
        RETAINED_NUMBER_ONLY,
    ),
    Vector(
        HAE_HRV,
        "2.470328229206232720882843964341108e-327",
        Decision("Avg", "5e-324", None),
        RETAINED_NUMBER_ONLY,
    ),
    Vector(
        HAE_HRV,
        "2.470328229206232720882843964341108e-327",
        Decision("qty", "5e-324", None),
        RETAINED_NUMBER_ONLY,
        backup_operand=True,
    ),
    Vector(HAE_REST, "1e-999999999999999999", _FALLBACK[HAE_REST], LOCAL_NUMBER_ONLY),
    Vector(HAE_REST, "1e-100000000000000000000", _FALLBACK[HAE_REST], LOCAL_NUMBER_ONLY),
    Vector(REST, "1e-100000000000000000000", Decision(None, "0", None), LOCAL_NUMBER_ONLY),
    Vector(HRV, "1e-100000000000000000000", Decision(None, "0", None), LOCAL_NUMBER_ONLY),
    Vector("export-steps", "0.0001" + "0" * 4096, Decision("value", "0", 0), MISSING_WIRE_NUMBER),
    Vector("export-steps", "-0." + "0" * 19998, Decision("value", "0", 0), MISSING_WIRE_NUMBER),
    Vector(
        "export-steps", "-0." + "0" * 19997 + "1", Decision(None, "0", None), MISSING_WIRE_NUMBER
    ),
    Vector("export-steps", "1e-10000", Decision(None, "0", None), MISSING_WIRE_NUMBER),
    Vector("hae-p1-trap", "0.025", Decision("qty", "25", 25), MISSING_WIRE_NUMBER),
    Vector("hae-emax1", "0.025", Decision("qty", "25", 25), MISSING_WIRE_NUMBER),
    Vector("sdnn-p2", "0.0251", Decision("value", "25.1", 25.1), MISSING_WIRE_NUMBER),
    Vector(
        "oxygen-p28",
        "0.9700044" + "9" * 31,
        Decision("value", "97.0004", 97),
        MISSING_WIRE_NUMBER,
    ),
    Vector("garmin-leaf:steps", "-1e-10000", _ABSENT, MISSING_WIRE_NUMBER),
    Vector("garmin-leaf:steps", "-1e100000000000000000000", _ABSENT, LOCAL_NUMBER_ONLY),
    *(
        Vector(f"garmin-leaf:{metric}", "-1e-100000000000000000000", _ABSENT, LOCAL_NUMBER_ONLY)
        for metric in ("steps", "hrv_ms", "spo2", "resting_bpm")
    ),
    Vector(
        "garmin-nested-hrv",
        "37.000049999999999999999",
        Decision("lastNightAvg", "37.0000", 37.0),
        RETAINED_NUMBER_ONLY,
    ),
)


# These forms have distinct entry paths. For retained numbers binary64 reception
# cannot reproduce the token. Unbounded exponent grammar is tested as a number
# on the test engine and as a quoted value on both engines.
def matrix_forms(*, postgres=False):
    for index, vector in enumerate(VECTORS):
        forms = ["string"]
        if vector.availability != MISSING_WIRE_NUMBER and (
            not postgres or vector.availability != LOCAL_NUMBER_ONLY
        ):
            forms.append(
                "container" if vector.availability in (CONTAINER, RETAINED_CONTAINER) else "number"
            )
        for form in forms:
            name = f"{vector.projection}-{index}-{form}"
            if vector.projection.startswith("garmin-leaf:"):
                yield index, form, False, f"{name}-legacy"
                yield index, form, True, f"{name}-published"
            else:
                yield index, form, None, name


def _document(session, text):
    document = literal(text, Text)
    return cast(document, RawJSON) if database(session).raw_json_respells_numbers else document


def _scalar(value):
    return None if value is None else Decimal(str(value))


def _projection(session, model):
    return session.scalar(select(model))


def _google_point(vector, operand):
    kind = vector.projection
    if kind == STEPS:
        interval = {"startTime": T0.isoformat(), "endTime": (T0 + timedelta(hours=1)).isoformat()}
        return point(kind, "matrix", {"interval": interval, "count": operand, "countSum": 9})
    _, fields = GOOGLE_FIELDS[kind]
    aliases = {} if vector.lone or len(fields) == 1 else {fields[-1]: 31}
    if kind == SPO2 and not vector.lone:
        aliases = {"percentage": 97}
        if vector.diagnostic:
            aliases = {"percentage": "NaN", "average": 97}
    if kind == HRV and vector.backup_operand:
        aliases[fields[1]] = 39
    return summary(kind, "matrix", **{fields[0]: operand, **aliases})


_GOOGLE_MODELS = {
    STEPS: (Steps, "count"),
    REST: (RestingHeartRate, "bpm"),
    HRV: (HeartRateVariability, "rmssd"),
    SPO2: (OxygenSaturation, "spo2"),
}


async def _google_archive(session, kind, record, operand, *, start=T0):
    text = dumps(record).replace('"matrix-operand"', operand)
    await session.execute(
        insert(RawHealthData).values(
            data_type=kind,
            google_data_point_id=record["name"],
            raw_json=_document(session, text),
            payload_hash=sha256(text.encode()).hexdigest(),
            source_start_time=start,
            source_end_time=start + timedelta(hours=int(kind == STEPS)),
            first_seen_at=T0,
            last_seen_at=T0,
        )
    )


async def _google(sessions, vector, operand, arrival):
    kind, expected = vector.projection, vector.expected
    metric, fields = GOOGLE_FIELDS[kind]
    spec = RecordType(kind)
    # Parser calls use the native wire value where available. Retained-only
    # forms pass an exact leaf here, then exercise the raw reader with JSON text.
    record = _google_point(vector, loads(operand) if arrival else json_operand(operand))
    assert _google_choice(metric, record[spec.json_key], fields) == (
        expected.field if expected.field else fields[0],
        expected.day,
    )
    model, column = _GOOGLE_MODELS[kind]
    normalized = normalize(spec, record)
    assert (normalized is not None) == (expected.stored is not None or expected.null_row)
    assert (normalized.values[column] if normalized is not None else None) == _scalar(
        expected.stored
    )
    if kind == STEPS:
        _google_step_selectors(record, expected.day)
    if arrival:
        await store(sessions, kind, record)
        async with sessions() as session:
            row = await _projection(session, model)
            assert (row is not None) == (expected.stored is not None or expected.null_row)
            if row is not None:
                assert getattr(row, column) == _scalar(expected.stored)
                assert row.google_data_point_id == record["name"]
        if kind == STEPS:
            # Give an otherwise rejected correction a retained projection to exercise the reader.
            if expected.stored is None:
                await store(sessions, kind, _google_point(vector, 77))
                await store(sessions, kind, record)
    else:
        if kind == STEPS:
            # The exact archived operand can have a retained normalized key from an earlier version.
            async with sessions.begin() as session:
                session.add(
                    Steps(
                        google_data_point_id=record["name"],
                        count=77,
                        start_time=T0,
                        end_time=T0 + timedelta(hours=1),
                    )
                )
        record = _google_point(vector, "matrix-operand")
        async with sessions.begin() as session:
            await _google_archive(session, kind, record, operand)
    if kind == STEPS:
        async with sessions() as session:
            retained = await _projection(session, Steps)
            assert retained.google_data_point_id == record["name"]
            assert retained.count == (
                77 if not arrival or expected.stored is None else _scalar(expected.stored)
            )
        await _google_step_readers(sessions, expected.day, record)
    else:
        result = expected.day, expected.field
        if vector.neighbor:
            record = summary(SPO2, "good-neighbor", averagePercentage=61)
            await store(sessions, SPO2, record)
            result = 61, "averagePercentage"
        await _summary(sessions, metric, record, result, DashboardSources(metrics=(metric,)))


def _google_choice(metric, payload, fields):
    field, value = daily_field(metric, payload, fields)
    return field, None if value is None else float(value)


def _google_step_selectors(record, expected):
    value = read_current_steps(record)
    assert (value[-1] if value else None) == expected
    assert _intraday_measurement(STEPS, record[RecordType(STEPS).json_key])[:2] == (
        expected,
        "count",
    )


async def _google_step_readers(sessions, expected, record):
    calendar = CalendarRead(DAY, ZoneInfo("UTC"), DashboardSources())
    reads, trace = {}, ArchiveTrace()
    async with sessions() as session:
        await google_daily_readers.read_steps(
            session, WINDOW, reads, calendar=calendar, trace=trace
        )
        untraced = {}
        await google_daily_readers.read_steps(session, WINDOW, untraced, calendar=calendar)
        assert untraced == reads
        bounds = await google_daily_readers.archive_bounds(session, STEPS, DAY, calendar.zone)
        edge = DAY if expected is not None else None
        assert (bounds.earliest, bounds.latest) == (edge, edge)
        if expected is None:
            assert reads == trace.scalars == {}
        else:
            assert reads["FITBIT"].days[DAY][STEPS].value == expected
            [witness] = trace.scalars.values()
            raw_id, sha = (
                await session.execute(
                    select(RawHealthData.id, RawHealthData.payload_hash)
                    .where(RawHealthData.google_data_point_id == record["name"])
                    .order_by(RawHealthData.last_seen_at.desc())
                    .limit(1)
                )
            ).one()
            assert witness.ids == (f"raw.google.{raw_id}.{sha}",)
    if not database(sessions).raw_json_respells_numbers:
        return
    await _refresh_packets(sessions)
    packet_reads, packet_trace = {}, ArchiveTrace()
    async with sessions() as session:
        assert await packed_steps(session, WINDOW, packet_reads, calendar, trace=packet_trace)
    assert packet_reads == reads
    assert packet_trace.scalars == trace.scalars


async def _refresh_packets(sessions):
    for _ in range(10):
        await step_maintenance.refresh_step_hours(sessions)
        if await step_maintenance.fill_is_ready(sessions):
            break
    await step_maintenance.refresh_step_hours(sessions)


async def _step_bounds_probe(sessions, payload_start, indexed_start, operand):
    probe = steps("probe", "matrix-operand", payload_start)
    probe["steps"]["countSum"] = 9
    async with sessions.begin() as session:
        session.add(
            Steps(
                google_data_point_id=probe["name"],
                count=77,
                start_time=indexed_start,
                end_time=indexed_start + timedelta(hours=1),
            )
        )
        await _google_archive(session, STEPS, probe, operand, start=indexed_start)


async def _local_tail_packets(sessions, monkeypatch):
    # The test engine has no packet builder. Supply wire-format packets to the real
    # unpacker at its cursor boundary, preserving the archive's raw numeric text.
    raw = RawHealthData
    packets = []
    async with sessions.begin() as session:
        session.add(StepProjectionState(id=1, ready=True))
        rows = await session.execute(
            select(
                raw.id,
                raw.google_data_point_id,
                raw.source_start_time,
                raw.source_end_time,
                cast(raw.raw_json, Text),
            ).order_by(raw.source_start_time)
        )
        for identifier, key, start, end, document in rows:
            left, right = start.replace(tzinfo=UTC), end.replace(tzinfo=UTC)
            entry = dumps([str(identifier), key, left.isoformat(), right.isoformat()])
            packets.append((True, left, True, f"[{entry[:-1]}, {document}]]"))

    async def documents(_session, lo, start, stop, keep):
        cursor = MagicMock()
        cursor.__aiter__.return_value = [row for row in packets if lo <= row[1] < stop]
        cursor.close = AsyncMock()
        carrier = MagicMock(stream=AsyncMock(return_value=cursor))
        async for record in packed_documents.__wrapped__(carrier, lo, start, stop, keep):
            yield record

    monkeypatch.setattr(google_step_packets, "packed_documents", documents)


async def check_step_bounds_matrix(sessions, monkeypatch, path):
    reader = google_daily_readers
    zone = ZoneInfo("UTC")
    if path == "second-window":
        early = T0 - timedelta(days=10)
        await _step_bounds_probe(sessions, early, early, "1e-10000")
        await store(sessions, STEPS, steps("live", 13))
        with patch.object(
            reader._StepPass, "read", autospec=True, side_effect=reader._StepPass.read
        ) as read:
            async with sessions() as session:
                assert await reader.archive_bounds(session, STEPS, DAY, zone) == ArchiveBounds(
                    DAY, DAY
                )
            assert read.await_count >= 2
        return
    if path == "unordered":
        await _step_bounds_probe(sessions, T0, T0 + timedelta(hours=3), "-1e-10000")
        await store(sessions, STEPS, steps("live", 13, T0 + timedelta(hours=1)))
        with patch.object(reader, "_full_step_bounds", wraps=reader._full_step_bounds) as full:
            async with sessions() as session:
                assert await reader.archive_bounds(session, STEPS, DAY, zone) == ArchiveBounds(
                    DAY, DAY
                )
            full.assert_awaited_once()
        return
    first, last = T0 - timedelta(days=8), T0 - timedelta(days=1)
    await _step_bounds_probe(sessions, T0, T0, "1e-10000")
    await store(sessions, STEPS, steps("head-live", 11, first), steps("tail-live", 13, last))
    if database(sessions).raw_json_respells_numbers:
        await _refresh_packets(sessions)
    else:
        await _local_tail_packets(sessions, monkeypatch)
    original_tail = reader.packed_tail

    async def must_serve_tail(*args):
        assert await original_tail(*args)
        return True

    with patch.object(reader, "packed_tail", side_effect=must_serve_tail) as tail:
        async with sessions() as session:
            result = await reader.archive_bounds(session, STEPS, DAY, zone)
        assert result == ArchiveBounds(first.date(), last.date())
        tail.assert_awaited_once()


async def check_resting_bounds_matrix(sessions):
    await store(
        sessions,
        REST,
        summary(REST, "older", day=DAY - timedelta(days=1), beatsPerMinute=61),
        summary(REST, "live", beatsPerMinute="0.00049999999999999999999"),
    )
    async with sessions() as session:
        bounds = await google_daily_readers.archive_bounds(session, "heart", DAY, ZoneInfo("UTC"))
    assert bounds == ArchiveBounds(DAY - timedelta(days=1), DAY)


async def _garmin(sessions, vector, operand, arrival):
    expected = vector.expected
    main, backup = ("matrix-operand", 58) if not vector.backup_operand else (-2, "matrix-operand")
    for kind, body in _records(main, backup).items():
        text = dumps(body)
        if "matrix-operand" not in text or arrival:
            await store_page(
                sessions, kind, [loads(text.replace('"matrix-operand"', operand))], NOW
            )
            continue
        text = text.replace('"matrix-operand"', operand)
        async with sessions.begin() as session:
            await session.execute(
                insert(GarminRawRecord).values(
                    kind=kind,
                    key=str(GARMIN_DAY),
                    body=_document(session, text),
                    body_sha256=sha256(text.encode()).hexdigest(),
                    first_seen_at=NOW,
                )
            )
    async with sessions.begin() as session:
        await normalize_window(session, GARMIN_DAY, GARMIN_DAY)
        row = await _projection(session, RestingHeartRate)
        assert (row is not None) == (expected.stored is not None)
        if row is not None:
            assert row.bpm == _scalar(expected.stored)
            assert row.google_data_point_id == f"garmin:resting-heart-rate:{GARMIN_DAY}:v2"
        ids = await session.execute(
            select(GarminRawRecord.kind, GarminRawRecord.id, GarminRawRecord.body_sha256)
        )
        by_kind = {kind: (identifier, sha) for kind, identifier, sha in ids}
    if expected.field is None:
        await _read_resting(sessions, None)
    else:
        method = "raw_backup" if expected.field == BACKUP else "published_normalized"
        await _read_resting(sessions, expected.day, *by_kind[expected.field], method)


async def _apple_archive(sessions, kind, unit, point_body, operand):
    text = dumps({"metric": kind, "units": unit, "point": point_body})
    text = text.replace('"matrix-operand"', operand)
    async with sessions.begin() as session:
        await session.execute(
            insert(AppleRawRecord).values(
                channel="hae",
                kind="hae-metric",
                type=kind,
                key="matrix",
                body=_document(session, text),
                body_sha256=sha256(text.encode()).hexdigest(),
                start_time=at(8),
                first_seen_at=at(8),
                source_name=point_body["source"],
            )
        )


async def _apple_observation(sessions, kind, expected):
    model, column, metric = TARGETS[kind]
    async with sessions() as session:
        row = await _projection(session, model)
        assert (row is not None) == (expected.stored is not None)
        assert await _projection(session, ScalarMetric) is None
        raw_id, sha, key = (
            await session.execute(
                select(AppleRawRecord.id, AppleRawRecord.body_sha256, AppleRawRecord.key)
            )
        ).one()
        if row is not None:
            value = getattr(row, column)
            if model is HeartRateVariability:
                assert row.rmssd is None
                value = value["sdnn_ms"]
            assert _scalar(value) == _scalar(expected.stored)
            assert row.google_data_point_id == f"apple:hae:hae-metric:{key}"
        trace = ArchiveTrace()
        days, _ = await apple_readers.daily_values(
            session, daily_window(APPLE_DAY, 1, ZONE), ZONE, (metric,), trace=trace
        )
        assert days == ({} if expected.day is None else {APPLE_DAY: {metric: expected.day}})
        if expected.day is None:
            assert trace.scalars == {}
        else:
            assert trace.scalars[APPLE_DAY, metric, "HEALTH_KIT"].ids == (
                f"raw.apple.{raw_id}.{sha}",
            )


async def _apple(sessions, vector, operand, arrival):
    kind, expected = vector.projection, vector.expected
    unit = APPLE_UNITS[kind]
    qty = {HAE_STEPS: 9, HAE_REST: 62, HAE_HRV: 0.025, HAE_SPO2: 0.97}[kind]
    value = loads(operand) if arrival else "matrix-operand"
    avg, qty = (-1, value) if vector.backup_operand else (value, qty)
    request, point_body = _request(kind, unit, avg, qty)
    from app.services.providers import apple_normalize_rows

    actual_chooser = apple_normalize_rows.hae_quantity_choice
    assert actual_chooser is hae_quantity_choice
    with patch.object(apple_normalize_rows, "hae_quantity_choice", wraps=actual_chooser) as chooser:
        if arrival:
            assert await receive_hae(sessions, request, {}) == "ok"
            await _apple_observation(sessions, kind, expected)
        else:
            await _apple_archive(sessions, kind, unit, point_body, operand)
        async with sessions.begin() as session:
            await normalize_archive(session, batch=1)
        await _apple_observation(sessions, kind, expected)
        await rebuild_values(sessions, batch=1)
        # Each entry must hand exact operands to the actual field chooser.
        assert chooser.call_count == 2 + arrival
        for args, _ in chooser.call_args_list:
            assert args[0] == APPLE_TARGETS[kind]
            assert actual_chooser(*args)[0] == expected.field
    await _apple_observation(sessions, kind, expected)
    if kind == HAE_STEPS and vector.spelling == "-1e-10000":
        async with sessions() as session:
            row = (await session.scalars(select(Steps))).one()
            row.count = Decimal(0)
            await session.flush()
            trace = ArchiveTrace()
            days, _ = await apple_readers.daily_values(
                session, daily_window(APPLE_DAY, 1, ZONE), ZONE, ("steps",), trace=trace
            )
            assert days == trace.scalars == {}


async def check_exact_operand_path_matrix(sessions, index, form, published):
    vector = VECTORS[index]
    operand = dumps(vector.spelling) if form == "string" else vector.spelling
    arrival = form == "string" or vector.availability in (BOTH, CONTAINER)
    if vector.projection == "export-steps":
        from test_daily_validity_scalars_steps import check_export_step_zero

        from app.services.providers import apple_normalize_rows, apple_steps

        decide = apple_normalize_rows.export_step_quantity
        read_guard = apple_steps.export_step_quantity
        assert read_guard is decide
        with (
            patch.object(apple_normalize_rows, "export_step_quantity", wraps=decide) as writer,
            patch.object(apple_steps, "export_step_quantity", wraps=read_guard) as guard,
        ):
            await check_export_step_zero(sessions, vector.spelling, vector.expected.day)
            writer.assert_called_once_with(vector.spelling)
            assert guard.call_count >= 4
            assert all(call.args == (vector.spelling,) for call in guard.call_args_list)
    elif vector.projection in {"hae-p1-trap", "hae-emax1", "sdnn-p2", "oxygen-p28"}:
        from test_daily_validity_scalars_steps import check_apple_exact_units

        from app.services.providers import apple_normalize_rows

        shift = apple_normalize_rows._quantity_in_target_unit
        expected_calls = 8 if vector.projection == "oxygen-p28" else 4
        with patch.object(apple_normalize_rows, "_quantity_in_target_unit", wraps=shift) as apply:
            await check_apple_exact_units(sessions, vector.projection, vector.spelling)
            assert apply.call_count == expected_calls
    elif vector.projection.startswith("garmin-leaf:"):
        metric = vector.projection.removeprefix("garmin-leaf:")
        assert published is not None
        await _garmin_leaf(sessions, metric, operand, published)
    elif vector.projection == "garmin-nested-hrv":
        await _garmin_nested_hrv(sessions, operand, vector.expected)
    elif vector.projection == GARMIN:
        await _garmin(sessions, vector, operand, arrival)
    elif vector.projection in APPLE_UNITS:
        await _apple(sessions, vector, operand, arrival)
    else:
        await _google(sessions, vector, operand, arrival)


async def _garmin_leaf(sessions, metric, operand, published):
    from test_daily_validity_scalars_steps import check_garmin_negative_leaf

    from app.services.providers import (
        garmin_current,
        garmin_daily_numbers,
        garmin_daily_values,
        garmin_steps,
    )

    reader = garmin_steps if metric == "steps" else garmin_daily_values
    lookup = "parsed_leaf" if metric == "steps" else "_parsed"
    read_leaf = getattr(reader, lookup)
    write_leaf = garmin_current.parsed_leaf
    assert read_leaf is write_leaf is garmin_daily_numbers.parsed_leaf
    with (
        patch.object(reader, lookup, wraps=read_leaf) as guard,
        patch.object(garmin_current, "parsed_leaf", wraps=write_leaf) as writer,
    ):
        await check_garmin_negative_leaf(
            sessions, metric, operand, published, getcontext().traps[InvalidOperation]
        )
        assert any(call.args == (operand,) for call in guard.call_args_list)
        if operand != dumps("-1e-10000"):
            assert any(call.args == (operand,) for call in writer.call_args_list)


async def _garmin_nested_hrv(sessions, operand, expected):
    from app.services.providers import garmin_current, garmin_daily_numbers, garmin_readers

    write_leaf = garmin_current.parsed_leaf
    assert write_leaf is garmin_daily_numbers.parsed_leaf
    body = '{"hrvSummary": {"lastNightAvg": ' + operand + "}}"
    digest = sha256(body.encode()).hexdigest()
    async with sessions.begin() as session:
        raw_id = await session.scalar(
            insert(GarminRawRecord)
            .values(
                kind="hrv",
                key=str(GARMIN_DAY),
                body=_document(session, body),
                body_sha256=digest,
                first_seen_at=NOW,
            )
            .returning(GarminRawRecord.id)
        )
        with patch.object(garmin_current, "parsed_leaf", wraps=write_leaf) as writer:
            await normalize_window(session, GARMIN_DAY, GARMIN_DAY)
        assert (await _projection(session, HeartRateVariability)).rmssd == _scalar(expected.stored)
        writer.assert_called_once_with(operand)
        trace = ArchiveTrace()
        reading = garmin_readers.DailyReading(("hrv_ms",), "GARMIN", trace)
        days = await garmin_readers.read_daily_values(
            session, GARMIN_DAY, GARMIN_DAY, ZoneInfo("UTC"), reading
        )
        assert days == {GARMIN_DAY: {"hrv_ms": expected.day}}
        witness = trace.scalars[GARMIN_DAY, "hrv_ms", "GARMIN"]
        assert witness.ids == (f"raw.garmin.{raw_id}.{digest}",)
