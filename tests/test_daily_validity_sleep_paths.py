"""Cross-check literal sleep operands at their provider entry points."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation, localcontext
from hashlib import sha256
from importlib import import_module
from json import dumps, loads

import pytest
from apple_fixtures import hae_body, hae_metric
from derived_records import sleep as google_sleep
from derived_records import store
from garmin_records import sleep as garmin_sleep
from garmin_records import store_page
from sqlalchemy import Text, cast, delete, insert, select
from support.daily_operand_matrix import _document
from support.daily_validity_sleep import (
    DAY,
    MIDNIGHT,
    STOP,
    WINDOW,
    ZONE,
    apple_settings,
    night,
    point,
    rank,
    records,
    scans,
)
from support.pg_backend import BACKEND
from test_apple_readers import ingest

from app.apple.hae import parse_hae
from app.core import daily_operands
from app.core.normalization import number, payload_hash
from app.core.providers import APPLE, GARMIN
from app.core.retained_identity import public_metadata
from app.google_health.data_types import REGISTRY
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import SleepSession
from app.models.state import RawHealthData
from app.parsers.common import payload_for
from app.parsers.sleep import exact_sleep_payload, sleep_document_metadata
from app.services.dashboard_views.selected_build import selected_build_context
from app.services.dashboard_views.sleep_sessions import SleepItem, assign_roles
from app.services.interpretation import google_daily_readers as google
from app.services.interpretation import sleep_timeline as timeline
from app.services.providers import (
    apple_normalize,
    apple_readers,
    apple_sleep,
    garmin_current,
    garmin_sleep_values,
)
from app.services.providers import garmin_readers as garmin
from app.services.providers.garmin_bounded import recover_daily
from app.services.providers.garmin_normalize import normalize_values, normalize_window
from app.services.readers import (
    ArchiveBounds,
    ArchiveTrace,
    DailyInputBudget,
    DailyInputLimit,
    DashboardSources,
)
from app.services.synchronization import coverage_reading
from app.services.synchronization.coverage_types import Metric, Window
from app.services.synchronization.retrieval_coverage import presence

START = MIDNIGHT + timedelta(hours=1)
END = START + timedelta(hours=4)
NINES = "9" * 4301
LONG_PERIOD = "1." + "1" * 4096
UNDERFLOW = "1e-100000000000000000000"
NEGATIVE_UNDERFLOW = "-" + UNDERFLOW
LEADING_ZEROS = "٠" * 4097 + "٨"
CORE_TIE = "0.000000500000000000000000001"
STAGE_THRESHOLD = "10799.99999949999999999999999"
COLUMN_THRESHOLD = "10799.9994999999999999999999999"
AWAKE_TIE = "0.0004999999999999999999999"
CARRY = "99999999999.9995"
BELOW_CARRY = "99999999999.9994999999"
APPLE_FIELDS = ("qty", "totalSleep", "core")
GARMIN_FIELDS = ("sleepTimeSeconds", "awakeSleepSeconds")
GARMIN_KINDS = ("sleep", "sleep-summaries")
GOOGLE_FIELDS = ("duration", "minutesAsleep")
MARKER = "matrix-value"


@dataclass(frozen=True)
class Decision:
    stored: str | None
    day: float | None
    role: str | None = None
    row: bool = True


@dataclass(frozen=True)
class Vector:
    field: str
    spelling: str
    decision: Decision
    # Native JSON numbers that have a retained spelling different from the wire value
    # are exercised directly in storage. The ordinary arrival decoder is unchanged.
    forms: str = "both"
    companion: str | int | None = None
    units: str = "s"


NO_STAGE = Decision(None, None, row=False)
REJECTED = Decision(None, None)
VECTORS = (
    Vector("qty", CORE_TIE, Decision("0", 0.000001, "additional"), "retained"),
    Vector("qty", "2.9999999996", Decision("10800", 10799.999999, "additional"), units="hr"),
    Vector("qty", STAGE_THRESHOLD, Decision("10800", 10799.999999, "additional"), "retained"),
    Vector("qty", "0.0000005", NO_STAGE),
    Vector("qty", "0.0000015", Decision("0", 0.000002, "additional")),
    Vector("qty", "0.0000025", Decision("0", 0.000002, "additional")),
    Vector("qty", "-0", NO_STAGE),
    Vector("qty", LEADING_ZEROS, Decision("8", 8, "additional"), "string"),
    *(
        Vector(field, COLUMN_THRESHOLD, Decision("10799.999", 10799.999, "additional"), "retained")
        for field in ("totalSleep", "core", "sleepTimeSeconds")
    ),
    Vector("totalSleep", "-0", Decision("0", 0, "additional")),
    Vector("totalSleep", "7200", Decision("7200", 7200, "additional"), companion=NINES),
    Vector("totalSleep", "1e-325", REJECTED, "retained", 60),
    Vector("totalSleep", "-1e-9999999999999999999999", REJECTED, "local", 60),
    Vector("core", "-0", Decision("0", 0, "additional")),
    Vector("awakeSleepSeconds", AWAKE_TIE, Decision("0", 10800, "main"), "retained", 10800),
    Vector(
        "sleepTimeSeconds",
        BELOW_CARRY,
        Decision("99999999999.999", 0.009, "additional"),
        "retained",
        "99999999999.990",
    ),
    Vector(
        "sleepTimeSeconds",
        "99999999999.9994",
        Decision("99999999999.999", 28800, "main"),
        companion=0,
    ),
    Vector("sleepTimeSeconds", CARRY, REJECTED, companion=1200),
    Vector("sleepTimeSeconds", "100000000005", REJECTED, companion="100000000001"),
    Vector("sleepTimeSeconds", "unknown", Decision(None, 27600, "main"), "string", 1200),
    Vector("sleepTimeSeconds", "-0", Decision("0", 0, "additional")),
    Vector("awakeSleepSeconds", "-0", Decision("0", 28800, "main")),
    Vector("awakeSleepSeconds", "-0.0001", Decision("0", None)),
    Vector("duration", "-0", Decision("0", None)),
    Vector("duration", "14400", Decision("14400", 14400, "main")),
    Vector("duration", "unknown", Decision("14400", 14400, "main"), "string"),
    Vector("duration", LONG_PERIOD + "s", NO_STAGE, "string"),
    Vector("minutesAsleep", LONG_PERIOD, NO_STAGE, "retained"),
    Vector("minutesAsleep", "-0", Decision("14400", 0, "additional")),
    Vector("minutesAsleep", LEADING_ZEROS, Decision("14400", 480, "additional"), "string"),
    *(
        Vector(
            field,
            spelling,
            NO_STAGE if field == "qty" or field in GOOGLE_FIELDS else REJECTED,
            "local",
            60 if field == "totalSleep" else None,
        )
        for field in (*APPLE_FIELDS, *GARMIN_FIELDS, *GOOGLE_FIELDS)
        for spelling in (UNDERFLOW, NEGATIVE_UNDERFLOW)
    ),
    *(
        Vector(field, spelling, decision, "string", companion)
        for spelling in ("İnf", "ıNF", "ſNaN", "NaN٨")
        for field, decision, companion in (
            (
                "totalSleep",
                REJECTED if spelling == "NaN٨" else Decision("60", 60, "additional"),
                60,
            ),
            (
                "duration",
                NO_STAGE if spelling == "NaN٨" else Decision("14400", 14400, "main"),
                None,
            ),
            (
                "minutesAsleep",
                NO_STAGE if spelling == "NaN٨" else Decision("14400", 14400, "main"),
                None,
            ),
            (
                "sleepTimeSeconds",
                REJECTED if spelling == "NaN٨" else Decision(None, 28800, "main"),
                None,
            ),
            (
                "awakeSleepSeconds",
                REJECTED if spelling == "NaN٨" else Decision(None, 28800, "main"),
                None,
            ),
        )
    ),
)


@dataclass(frozen=True)
class Case:
    vector: Vector
    kind: str
    form: str

    @property
    def operand(self):
        return dumps(self.vector.spelling) if self.form == "string" else self.vector.spelling

    @property
    def arrival(self):
        return self.form == "string" or self.vector.forms == "both"


def matrix_cases(*, postgres=False):
    for index, vector in enumerate(VECTORS):
        kinds = (
            GARMIN_KINDS
            if vector.field in GARMIN_FIELDS
            else ((APPLE,) if vector.field in APPLE_FIELDS else ("GOOGLE",))
        )
        for kind in kinds:
            for form in ("string", "number"):
                if form == "number" and (
                    vector.forms == "string" or postgres and vector.forms == "local"
                ):
                    continue
                yield pytest.param(
                    Case(vector, kind, form), id=f"{index}-{kind}-{vector.field}-{form}"
                )


async def _insert_document(session, model, document, **fields):
    column = "raw_json" if model is RawHealthData else "body"
    sha = sha256(document.encode()).hexdigest()
    sha_column = "payload_hash" if model is RawHealthData else "body_sha256"
    return (
        await session.execute(
            insert(model)
            .values(**fields, **{column: _document(session, document), sha_column: sha})
            .returning(model.id)
        )
    ).scalar_one(), sha


def _witness(archive, reference):
    identifier, sha = reference
    return f"raw.{archive}.{identifier}.{sha}"


async def _check_stored(session, decision, field="duration_seconds"):
    row = await session.scalar(select(SleepSession))
    assert (row is not None) == decision.row
    if row is not None:
        stored = Decimal(decision.stored) if decision.stored is not None else None
        assert getattr(row, field) == stored
    return row


def _check_trace(trace, source, decision, witness):
    if decision.day is None:
        assert trace.sleeps == {}
        return []
    [item] = trace.sleeps[DAY, source]
    assert item.value == decision.day
    assert item.evidence.ids == (witness,)
    ranked = SleepItem(
        "matrix",
        source,
        source,
        item.start,
        item.end,
        item.value,
        item.assumptions,
        item.evidence.method_version,
        item.evidence.ids,
        exact_seconds=item.exact_seconds,
    )
    role = "main" if assign_roles([ranked], None).main is ranked else "additional"
    assert role == decision.role
    return [item]


async def _check_apple(sessions, decision, raw):
    async with sessions() as session:
        row = await _check_stored(session, decision)
        trace = ArchiveTrace()
        days = await apple_sleep.sleep_days(session, MIDNIGHT, STOP, ZONE, trace=trace)
        assert days == ({} if decision.day is None else {DAY: decision.day})
        assert await apple_readers.archive_bounds(session, "sleep", DAY, ZONE) == _bounds(decision)
        items = _check_trace(trace, "HEALTH_KIT", decision, _witness("apple", raw))
        members = {(AppleRawRecord.__tablename__, raw[0]): 1}
        if row is not None:
            members[SleepSession.__tablename__, row.id] = 1
        recovered = await apple_sleep.recover_apple_sleep(session, STOP, members)
        assert [(item.value, item.exact_seconds, item.evidence) for item in recovered] == [
            (item.value, item.exact_seconds, item.evidence) for item in items
        ]


def _bounds(decision):
    edge = None if decision.day is None else DAY
    return ArchiveBounds(edge, edge)


def _apple_point(case):
    field, companion = case.vector.field, case.vector.companion
    if field == "qty":
        return point(START, None, value="Core", qty=MARKER)
    parts = {field: MARKER}
    if companion is not None:
        parts["deep"] = MARKER + "-unused" if companion == NINES else companion
    return night(START, END, **parts)


async def _seed_apple(sessions, case):
    fragment = _apple_point(case)
    # Retain exact JSON text even when the ordinary wire parser would round a number.
    body = {"metric": "sleep_analysis", "units": case.vector.units, "point": fragment}
    document = dumps(body).replace(dumps(MARKER), case.operand)
    document = document.replace(dumps(MARKER + "-unused"), NINES)
    async with sessions.begin() as session:
        return await _insert_document(
            session,
            AppleRawRecord,
            document,
            channel="hae",
            kind="hae-metric",
            type="sleep_analysis",
            key="matrix",
            start_time=START,
            end_time=END if "sleepEnd" in fragment else None,
            source_name=fragment["source"],
            first_seen_at=MIDNIGHT,
        )


async def _apple(sessions, case):
    decision = case.vector.decision
    if case.arrival and case.vector.companion != NINES:
        body = hae_body(
            metrics=[hae_metric("sleep_analysis", case.vector.units, _apple_point(case))]
        )
        request = body.replace(dumps(MARKER).encode(), case.operand.encode())
        await ingest(sessions, *parse_hae(request).records)
        async with sessions.begin() as session:
            raw = (
                await session.execute(select(AppleRawRecord.id, AppleRawRecord.body_sha256))
            ).one()
        await _check_apple(sessions, decision, raw)
    else:
        raw = await _seed_apple(sessions, case)
    async with sessions.begin() as session:
        await session.execute(delete(SleepSession))
        await apple_normalize.normalize_archive(session, batch=1)
    await _check_apple(sessions, decision, raw)
    async with sessions.begin() as session:
        await session.execute(delete(SleepSession))
    await apple_normalize.rebuild_values(sessions, batch=1)
    await _check_apple(sessions, decision, raw)


def _garmin_document(case):
    field, companion = case.vector.field, case.vector.companion
    body = {
        **garmin_sleep(DAY),
        "sleepStartTimestampGMT": int(START.timestamp()) * 1000,
        "sleepEndTimestampGMT": int((START + timedelta(hours=8)).timestamp()) * 1000,
        "sleepTimeSeconds": 28800,
        "awakeSleepSeconds": 0,
    }
    if companion is not None:
        other = next(name for name in GARMIN_FIELDS if name != field)
        body[other] = companion
    return dumps({**body, field: MARKER}).replace(dumps(MARKER), case.operand)


async def _seed_garmin(sessions, kind, document):
    async with sessions.begin() as session:
        return await _insert_document(
            session,
            GarminRawRecord,
            document,
            kind=kind,
            key=str(DAY),
            first_seen_at=MIDNIGHT,
        )


async def _check_garmin(sessions, case, raw):
    decision = case.vector.decision
    column = "awake_seconds" if case.vector.field == "awakeSleepSeconds" else "duration_seconds"
    async with sessions() as session:
        await _check_stored(session, decision, column)
        trace = ArchiveTrace()
        result = {} if decision.day is None else {DAY: {"sleep_seconds": decision.day}}
        for reading in (
            garmin.DailyReading(("sleep_seconds",), GARMIN),
            garmin.DailyReading(("sleep_seconds",), GARMIN, trace),
        ):
            assert await garmin.read_daily_values(session, DAY, DAY, ZONE, reading) == result
        assert await garmin.archive_bounds(session, "sleep", DAY, ZONE) == _bounds(decision)
        items = _check_trace(trace, GARMIN, decision, _witness("garmin", raw))
        if items:
            assert items[0].evidence.validation_branch == case.kind


async def _garmin(sessions, case):
    document = _garmin_document(case)
    if case.arrival:
        await store_page(sessions, case.kind, [loads(document)], MIDNIGHT)
        async with sessions() as session:
            raw = (
                await session.execute(select(GarminRawRecord.id, GarminRawRecord.body_sha256))
            ).one()
    else:
        raw = await _seed_garmin(sessions, case.kind, document)
    neighbor = DAY + timedelta(days=1)
    await recover_daily(sessions, neighbor, neighbor, device="Synthetic")
    await _check_garmin(sessions, case, raw)
    async with sessions.begin() as session:
        await session.execute(delete(SleepSession))
        await normalize_window(session, DAY, DAY)
    await _check_garmin(sessions, case, raw)
    async with sessions.begin() as session:
        await session.execute(delete(SleepSession))
        await normalize_values(session, DAY, DAY, device="Synthetic")
    await _check_garmin(sessions, case, raw)


async def _seed_google(sessions, document, name, start=START, end=END):
    async with sessions.begin() as session:
        return await _insert_document(
            session,
            RawHealthData,
            document,
            data_type="sleep",
            google_data_point_id=name,
            source_start_time=start,
            source_end_time=end,
            first_seen_at=MIDNIGHT,
            last_seen_at=MIDNIGHT,
        )


async def _google_trace(session):
    reads, untraced, trace = {}, {}, ArchiveTrace()
    await google.read_sleep(session, WINDOW, ZONE, DashboardSources(), reads, trace)
    await google.read_sleep(session, WINDOW, ZONE, DashboardSources(), untraced)
    assert untraced == reads
    daily = reads["FITBIT"].days[DAY]["sleep_seconds"].value if reads else None
    return daily, trace


async def _google(sessions, case):
    payload = (
        {"duration": MARKER}
        if case.vector.field == "duration"
        else {"summary": {"minutesAsleep": MARKER}}
    )
    record = google_sleep("matrix", START, END, **payload)
    document = dumps(record).replace(dumps(MARKER), case.operand)
    decision = case.vector.decision
    if case.arrival:
        await store(sessions, "sleep", loads(document))
        async with sessions() as session:
            await _check_stored(session, decision)
            raw = (
                await session.execute(select(RawHealthData.id, RawHealthData.payload_hash))
            ).one()
    else:
        raw = await _seed_google(sessions, document, record["name"])
    async with sessions() as session:
        daily, trace = await _google_trace(session)
        assert daily == decision.day
        assert await google.archive_bounds(session, "sleep", DAY, ZONE) == _bounds(decision)
        _check_trace(trace, "FITBIT", decision, _witness("google", raw))
        retained = await session.scalar(select(cast(RawHealthData.raw_json, Text)))
        _check_google_timeline(case, retained)


def _check_google_timeline(case, document):
    row = SleepSession(start_time=START, end_time=END)
    result = timeline.sleep_timeline([(row, exact_sleep_payload(document))])
    [details] = result["sessions"]
    field, spelling = case.vector.field, case.vector.spelling
    if field == "duration":
        expected = {"-0": 0, "14400": 14400}.get(spelling)
        assert details["payload_period_seconds"] == expected
        assert ("unsupported_or_missing_value:period_seconds" in result["reason_codes"]) == (
            expected is None
        )
    else:
        expected = {"-0": 0, LEADING_ZEROS: 480}.get(spelling)
        assert details["supplied_asleep_seconds"] == expected


async def check_sleep_path_matrix(sessions, case, trap):
    with localcontext() as context:
        context.traps[InvalidOperation] = trap
        context.clear_flags()
        run = {APPLE: _apple, "GOOGLE": _google}.get(case.kind, _garmin)
        await run(sessions, case)
        assert not any(context.flags.values())


@pytest.mark.parametrize("case", list(matrix_cases(postgres=BACKEND == "postgres")))
@pytest.mark.parametrize("trap", [False, True])
async def test_sleep_exact_operand_path_matrix(sessions, case, trap):
    await check_sleep_path_matrix(sessions, case, trap)


@pytest.mark.parametrize(
    "path", ["apple-archive", "apple-rebuild", "garmin-window", "garmin-values"]
)
async def test_sleep_matrix_detects_detached_writer(sessions, monkeypatch, path):
    if path.startswith("apple"):
        vector = next(vector for vector in VECTORS if vector.spelling == CORE_TIE)
        case = Case(vector, APPLE, "number")
        raw = await _seed_apple(sessions, case)
        monkeypatch.setattr(apple_normalize, "exact_json_loads", lambda text, **_: loads(text))
        if path == "apple-archive":
            async with sessions.begin() as session:
                await apple_normalize.normalize_archive(session, batch=1)
        else:
            await apple_normalize.rebuild_values(sessions, batch=1)
        with pytest.raises(AssertionError):
            await _check_apple(sessions, vector.decision, raw)
    else:
        vector = next(vector for vector in VECTORS if vector.spelling == AWAKE_TIE)
        case = Case(vector, "sleep-summaries", "number")
        raw = await _seed_garmin(sessions, case.kind, _garmin_document(case))
        if path == "garmin-values":
            await recover_daily(
                sessions, DAY + timedelta(days=1), DAY + timedelta(days=1), device="Synthetic"
            )
            await _check_garmin(sessions, case, raw)
        monkeypatch.setattr(garmin_current, "_exact_sleep_body", loads)
        async with sessions.begin() as session:
            if path == "garmin-window":
                await normalize_window(session, DAY, DAY)
            else:
                await session.execute(delete(SleepSession))
                await normalize_values(session, DAY, DAY, device="Synthetic")
        with pytest.raises(AssertionError):
            await _check_garmin(sessions, case, raw)


@pytest.mark.parametrize("path", ["archive", "rebuild"])
@pytest.mark.parametrize("form", ["string", "number"])
async def test_apple_sleep_replay_converts_each_contributing_part_once(
    sessions, monkeypatch, path, form
):
    spelling = "111.9012"
    operand = Decimal(spelling)
    calls = []
    decode = daily_operands.exact_operand

    def count(value, **kwargs):
        if value == spelling or value == operand:
            calls.append(type(value))
        return decode(value, **kwargs)

    decision = Decision("171.901", 171.901, "additional")
    await _seed_apple(sessions, Case(Vector("core", spelling, decision, companion=60), APPLE, form))
    monkeypatch.setattr(daily_operands, "exact_operand", count)
    if path == "archive":
        async with sessions.begin() as session:
            await apple_normalize.normalize_archive(session, batch=1)
    else:
        await apple_normalize.rebuild_values(sessions, batch=1)
    assert calls == [str] or (form == "number" and calls == [str, Decimal])
    async with sessions() as session:
        row = await _check_stored(session, decision)
        assert row is not None
        assert row.light_sleep_seconds == Decimal("111.901")
        assert row.deep_sleep_seconds == Decimal("60")


async def _seed_google_documents(sessions, case):
    source = {"platform": "FITBIT", "device": {"displayName": "Synthetic", "version": 1.5}}
    payload = {case: MARKER}
    if case == "date":
        payload = {
            "date": {"year": 2026.0, "month": 9.0, "day": 29.0},
            "summary": {
                "minutesAsleep": 0,
            },
        }
    if case == "underflow":
        payload = {"summary": {"minutesAsleep": MARKER}}
    main = google_sleep("main", START, END, source=source, **payload)
    if case == "date":
        main["sleep"].pop("interval")
        main.update(startTime=START.isoformat(), endTime=END.isoformat())
    if case == "underflow":
        main["dataSource"] = {**source, "id": "main"}
    nap_start = END + timedelta(hours=1)
    nap_end = nap_start + timedelta(minutes=15)
    nap = google_sleep("nap", nap_start, nap_end, source=source)
    spelling = "1e-325" if case == "underflow" else NINES
    raw = await _seed_google(sessions, dumps(main).replace(dumps(MARKER), spelling), main["name"])
    nap_raw = await _seed_google(sessions, dumps(nap), nap["name"], nap_start, nap_end)
    async with sessions.begin() as session:
        for record, start, end in ((main, START, END), (nap, nap_start, nap_end)):
            session.add(
                SleepSession(
                    google_data_point_id=record["name"],
                    start_time=start,
                    end_time=end,
                    duration_seconds=14400 if case == "underflow" and record is main else None,
                )
            )
    return source, raw, nap_raw


async def check_google_bounded_documents(sessions, case):
    source, raw, nap = await _seed_google_documents(sessions, case)
    async with sessions() as session:
        daily, trace = await _google_trace(session)
        expected = [(900, (_witness("google", nap),))]
        if case == "unused":
            expected.insert(0, (14400, (_witness("google", raw),)))
        assert daily == (15300 if case == "unused" else 900)
        assert [(item.value, item.evidence.ids) for item in trace.sleeps[DAY, "FITBIT"]] == expected
        assert await google.archive_bounds(session, "sleep", DAY, ZONE) == ArchiveBounds(DAY, DAY)
        window = Window(DAY, DAY, DAY + timedelta(days=1), ZONE)
        streams, invalid = await coverage_reading.google_streams(
            session, Metric("sleep_seconds", "sleep", "sleep"), window
        )
        assert (list(streams), invalid) == ([payload_hash(source)], 2 - len(expected))
        assert streams[payload_hash(source)].records == len(expected)
        days, _, exclusions = await presence(session, REGISTRY["sleep"], window)
        assert days == {DAY}
        assert exclusions["invalid_shape"] == invalid


@pytest.mark.parametrize("case", ["duration", "unused", "date", "underflow"])
async def test_google_sleep_bounds_and_coverage_decode_bounded_documents(sessions, case):
    await check_google_bounded_documents(sessions, case)


@pytest.mark.parametrize("path", [google, coverage_reading], ids=["reader", "coverage"])
async def test_sleep_matrix_detects_unbounded_google_loading(sessions, monkeypatch, path):
    def unbounded(document):
        record = loads(document)
        return record, payload_for(REGISTRY["sleep"], record)

    monkeypatch.setattr(path, "sleep_document", unbounded)
    with pytest.raises(ValueError, match="digit"):
        await check_google_bounded_documents(sessions, "duration")


@pytest.mark.parametrize("path", [google, coverage_reading], ids=["reader", "coverage"])
async def test_sleep_matrix_detects_detached_google_evidence(sessions, monkeypatch, path):
    def metadata_only(document):
        record = sleep_document_metadata(document)
        return record, public_metadata(payload_for(REGISTRY["sleep"], record))

    monkeypatch.setattr(path, "sleep_document", metadata_only)
    with pytest.raises(AssertionError):
        await check_google_bounded_documents(sessions, "duration")


def _google_source_record(index, identifier, display_name):
    source = {
        "platform": "FITBIT",
        "device": {
            "id": identifier,
            "displayName": display_name,
            "model": "Synthetic",
            "version": 1.5,
        },
    }
    start = START + timedelta(minutes=15 * index)
    end = start + timedelta(minutes=15)
    return google_sleep(str(index), start, end, source=source, summary={"minutesAsleep": 15})


async def check_google_source_identities(sessions, vary_display_name):
    values = (None, int("9" * 4097), int("8" * 4097), int("1" * 4096))
    records = [
        _google_source_record(index, value, value if vary_display_name else None)
        for index, value in enumerate(values)
    ]
    await store(sessions, "sleep", *records)
    window = Window(DAY, DAY, DAY + timedelta(days=1), ZONE)
    async with sessions() as session:
        streams, invalid = await coverage_reading.google_streams(
            session, Metric("sleep_seconds", "sleep", "sleep"), window
        )
        assert [stream.records for stream in streams.values()] == [1, 1, 1, 1]
        assert list(streams) == [payload_hash(record["dataSource"]) for record in records]
        assert invalid == 0
        assert (await _google_trace(session))[0] == 3600


async def check_google_oversized_source_identity(sessions):
    await store(sessions, "sleep", _google_source_record(0, None, None))
    record = _google_source_record(1, MARKER, MARKER)
    start = START + timedelta(minutes=15)
    end = start + timedelta(minutes=15)
    document = dumps(record).replace(dumps(MARKER), NINES)
    await _seed_google(sessions, document, record["name"], start, end)
    async with sessions.begin() as session:
        session.add(
            SleepSession(google_data_point_id=record["name"], start_time=start, end_time=end)
        )
    window = Window(DAY, DAY, DAY + timedelta(days=1), ZONE)
    async with sessions() as session:
        streams, invalid = await coverage_reading.google_streams(
            session, Metric("sleep_seconds", "sleep", "sleep"), window
        )
        assert [stream.records for stream in streams.values()] == [1, 1]
        assert [stream.device for stream in streams.values()] == ["Synthetic", None]
        assert invalid == 0
        assert (await _google_trace(session))[0] == 1800


@pytest.mark.parametrize("vary_display_name", [True, False])
async def test_google_sleep_coverage_preserves_source_identities(sessions, vary_display_name):
    await check_google_source_identities(sessions, vary_display_name)


async def test_google_sleep_coverage_preserves_oversized_source_identity(sessions):
    await check_google_oversized_source_identity(sessions)


async def check_garmin_selected_body(sessions, primary):
    kind = "sleep-summaries"
    good = Case(Vector("awakeSleepSeconds", "0", Decision("0", 28800, "main")), kind, "number")
    await _seed_garmin(sessions, "sleep", primary)
    alternate = await _seed_garmin(sessions, kind, _garmin_document(good))
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    await _check_garmin(sessions, good, alternate)
    bad = Case(Vector("awakeSleepSeconds", "-0.0001", Decision("0", None)), kind, "number")
    alternate = await _seed_garmin(sessions, kind, _garmin_document(bad))
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    async with sessions() as session:
        query = garmin_sleep_values._query(MIDNIGHT, STOP, GARMIN, traced=True, session=session)
        _, *binding = (await session.execute(query)).one()
        _, awake, origin = garmin_sleep_values._sleep_source(binding)
        assert Decimal(awake) == Decimal("-0.0001")
        assert origin == [*alternate, kind, True]
    await _check_garmin(sessions, bad, alternate)


async def check_garmin_empty_completion(sessions, kind):
    good = Case(
        Vector("awakeSleepSeconds", "1200", Decision("1200", 27600, "main")), kind, "number"
    )
    raw = await _seed_garmin(sessions, kind, _garmin_document(good))
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    await _check_garmin(sessions, good, raw)
    empty = await _seed_garmin(sessions, kind, "{  }")
    async with sessions.begin() as session:
        row = await session.scalar(select(SleepSession))
        session.add(
            GarminDailyProjection(
                source_record_id=row.source_record_id,
                normalized_key=row.google_data_point_id,
                raw_record_ids={kind: empty[0]},
            )
        )
    bad = Case(Vector("awakeSleepSeconds", "1200", Decision("1200", None)), kind, "number")
    await _check_garmin(sessions, bad, empty)


@pytest.mark.parametrize("primary", ["{  }", "false", "0", '""'])
async def test_garmin_sleep_resolves_the_used_whole_body(sessions, primary):
    await check_garmin_selected_body(sessions, primary)


@pytest.mark.parametrize("kind", GARMIN_KINDS)
async def test_garmin_sleep_completed_empty_body_cannot_use_projection(sessions, kind):
    await check_garmin_empty_completion(sessions, kind)


async def test_sleep_matrix_detects_detached_whole_body_choice(sessions, monkeypatch):
    resolve = garmin_sleep_values._sleep_source

    def compact_only(binding):
        publication, primary_id, alternate_id, _, *rest = binding
        return resolve((publication, primary_id, alternate_id, "true", *rest))

    monkeypatch.setattr(garmin_sleep_values, "_sleep_source", compact_only)
    with pytest.raises(AssertionError):
        await check_garmin_selected_body(sessions, "{  }")


async def check_google_timeline_rejected_correction(sessions):
    record = google_sleep("corrected", START, END, duration="14400s")
    await store(sessions, "sleep", record)
    async with sessions() as session:
        daily, trace = await _google_trace(session)
        assert daily == 14400
        assert [item.value for item in trace.sleeps[DAY, "FITBIT"]] == [14400]
    record["sleep"]["duration"] = LONG_PERIOD + "s"
    await store(sessions, "sleep", record)
    async with sessions() as session:
        daily, trace = await _google_trace(session)
        assert daily is None and trace.sleeps == {}
        assert await google.archive_bounds(session, "sleep", DAY, ZONE) == ArchiveBounds(None, None)
        retained = await session.scalar(
            select(cast(RawHealthData.raw_json, Text)).order_by(RawHealthData.last_seen_at.desc())
        )
    case = Case(Vector("duration", LONG_PERIOD + "s", NO_STAGE), "GOOGLE", "string")
    _check_google_timeline(case, retained)


async def test_google_sleep_timeline_rejects_corrected_period(sessions):
    await check_google_timeline_rejected_correction(sessions)


async def test_sleep_matrix_detects_detached_timeline(sessions, monkeypatch):
    monkeypatch.setattr(timeline, "sleep_duration_operand", lambda value: Decimal(value[:-1]))
    with pytest.raises(AssertionError):
        await check_google_timeline_rejected_correction(sessions)


async def test_sleep_matrix_detects_detached_write_gate(sessions, monkeypatch):
    write_parser = import_module("app.parsers.normalize")
    monkeypatch.setattr(write_parser, "sleep_operand", lambda value, **_: number(value))
    case = Case(Vector("minutesAsleep", LONG_PERIOD, NO_STAGE), "GOOGLE", "string")
    with pytest.raises(AssertionError):
        await check_sleep_path_matrix(sessions, case, True)


@pytest.mark.parametrize("trap", [False, True])
@pytest.mark.parametrize(
    "label,unit",
    [("awake", "minutes"), ("awake", "seconds"), ("wake", "seconds"), ("restless", "seconds")],
)
@pytest.mark.parametrize(
    "spelling,expected",
    [(UNDERFLOW, None), ("İnf", 13500), ("-0", 14400)],
    ids=["underflow", "unreadable", "signed-zero"],
)
async def test_google_sleep_stage_paths_share_numeric_admission(
    sessions, trap, label, unit, spelling, expected
):
    with localcontext() as context:
        context.traps[InvalidOperation] = trap
        stage = {
            "stage": label,
            "startTime": START.isoformat(),
            "endTime": (START + timedelta(minutes=15)).isoformat(),
        }
        stage["duration"] = spelling
        payload = {"stages": [stage]}
        if unit == "minutes" and spelling != "İnf":
            payload = {"summary": {"stagesSummary": [{"type": label, "minutes": spelling}]}}
        await store(sessions, "sleep", google_sleep("stage", START, END, **payload))
        async with sessions() as session:
            daily, trace = await _google_trace(session)
            assert daily == expected
            row = await session.scalar(select(SleepSession))
            assert (row is None) is (expected is None)
            if expected is not None:
                [item] = trace.sleeps[DAY, "FITBIT"]
                branch = 900 if spelling == "İnf" else 0
                assert item.exact_seconds == expected
                if label != "restless":
                    assert row.awake_seconds == branch
            else:
                assert trace.sleeps == {}
        assert not any(context.flags.values())


@pytest.mark.parametrize(
    "period,expected",
    [
        (LONG_PERIOD, NO_STAGE),
        ("unknown", Decision("14400", 7200)),
        ("0", Decision("14400", 7200)),
        ("240", Decision("14400", 7200)),
    ],
    ids=["rejected", "unreadable", "zero", "ratio"],
)
async def test_google_sleep_write_gate_keeps_nullable_efficiency(sessions, period, expected):
    record = google_sleep(
        "efficiency", START, END, summary={"minutesAsleep": "120", "minutesInSleepPeriod": period}
    )
    await store(sessions, "sleep", record)
    async with sessions() as session:
        row = await _check_stored(session, expected)
        if row is not None:
            assert row.efficiency == (50 if period == "240" else None)


async def check_garmin_unused_stage(sessions, kind):
    case = Case(
        Vector("sleepTimeSeconds", "28800", Decision("28800", 28800, "main")), kind, "number"
    )
    body = loads(_garmin_document(case))
    document = dumps({**body, "deepSleepSeconds": MARKER}).replace(dumps(MARKER), NINES)
    raw = await _seed_garmin(sessions, kind, document)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
        row = await session.scalar(select(SleepSession))
        assert row.deep_sleep_seconds is None
        assert row.light_sleep_seconds is not None
    await _check_garmin(sessions, case, raw)
    async with sessions.begin() as session:
        await session.execute(delete(SleepSession))
        await normalize_values(session, DAY, DAY, device="Synthetic")
        row = await session.scalar(select(SleepSession))
        assert row.deep_sleep_seconds is None
        assert row.light_sleep_seconds is not None
    await _check_garmin(sessions, case, raw)


@pytest.mark.parametrize("kind", GARMIN_KINDS)
async def test_garmin_unused_oversized_stage_is_local(sessions, kind):
    await check_garmin_unused_stage(sessions, kind)


async def check_apple_replay_revision_barrier(sessions):
    good = Vector("totalSleep", "10800", Decision("10800", 10800, "main"))
    raw = await _seed_apple(sessions, Case(good, APPLE, "number"))
    async with sessions.begin() as session:
        await apple_normalize.normalize_archive(session, batch=1)
    await _check_apple(sessions, good.decision, raw)
    bad = Vector("totalSleep", UNDERFLOW, REJECTED, "local", 60)
    raw = await _seed_apple(sessions, Case(bad, APPLE, "string"))
    async with sessions.begin() as session:
        await apple_normalize.normalize_archive(session, batch=1)
    await _check_apple(sessions, bad.decision, raw)
    async with sessions.begin() as session:
        await session.execute(delete(SleepSession))
    await apple_normalize.rebuild_values(sessions, batch=1)
    await _check_apple(sessions, bad.decision, raw)


async def test_apple_sleep_replay_keeps_newest_null_barrier(sessions):
    await check_apple_replay_revision_barrier(sessions)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scan", [False, True])
async def test_apple_sleep_widens_to_eight_days(sessions, monkeypatch, reverse, scan):
    core = MIDNIGHT - timedelta(days=6) + timedelta(hours=19)
    await ingest(
        sessions,
        *records(
            [
                point(core, core + timedelta(hours=4, minutes=30), value="Core"),
                point(MIDNIGHT - timedelta(days=5), MIDNIGHT, value="Awake"),
                point(START, START + timedelta(minutes=10), value="Awake"),
                point(START, START + timedelta(minutes=20), value="Awake", source="Band"),
                point(END, END + timedelta(minutes=15), value="REM", source="Ring"),
            ]
        ),
    )
    await rank(sessions, reverse)
    reaches = []
    preflight = apple_sleep._preflight_range
    async with sessions() as session:
        await scans(session, scan)
        core_id = await session.scalar(
            select(AppleRawRecord.id).where(AppleRawRecord.start_time == core)
        )
        core_input = (AppleRawRecord.__tablename__, core_id)
        add_stage = apple_sleep.AppleSleep.add_stage
        active_budget = DailyInputBudget(10, 50_000)

        async def record_reach(session, stop, since, budget):
            reaches.append((MIDNIGHT - since).days)
            await preflight(session, stop, since, budget)

        def charged(group, start, end, *, asleep):
            if start == core:
                assert core_input in active_budget.inputs
            add_stage(group, start, end, asleep=asleep)

        with monkeypatch.context() as patch:
            patch.setattr(apple_sleep, "_preflight_range", record_reach)
            patch.setattr(apple_sleep.AppleSleep, "add_stage", charged)
            trace = ArchiveTrace(budget=active_budget)
            await apple_sleep.preflight_sleep_days(session, MIDNIGHT, STOP, active_budget)
            assert await apple_sleep.sleep_days(session, MIDNIGHT, STOP, ZONE, trace=trace) == {
                DAY: 17100
            }
            assert reaches == [1, 2, 4, 8]
            assert len(active_budget.inputs) == 10
            picked = trace.sleeps[DAY, "HEALTH_KIT"]
            recovered = await apple_sleep.recover_apple_sleep(session, STOP, active_budget.inputs)
            assert [item.value for item in picked] == [16200, 900]
            assert [item.value for item in recovered] == [16200, 900]
            active_budget = DailyInputBudget(9, 50_000)
            refused = ArchiveTrace(budget=active_budget)
            await apple_sleep.preflight_sleep_days(session, MIDNIGHT, STOP, active_budget)
            with pytest.raises(DailyInputLimit):
                await apple_sleep.sleep_days(session, MIDNIGHT, STOP, ZONE, trace=refused)
            assert refused.sleeps == {}
        wide = await apple_sleep.sleep_days(session, MIDNIGHT - timedelta(days=7), STOP, ZONE)
        assert wide == {DAY: 17100}
        selected = await selected_build_context(apple_settings()).build(session, DAY, "UTC")
        assert selected.sleep.total_seconds == 17100
