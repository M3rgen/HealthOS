"""Shared invented inputs and literal expectations for both database engines."""

import json
from decimal import Decimal
from uuid import UUID

from apple_norm_records import quantity
from sqlalchemy import Text, cast, select
from test_garmin_normalize import DAY, NOW
from test_garmin_step_validity import insert_raw_json

from app.core.normalization import prepare_numeric
from app.core.records import RecordType
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import (
    HeartRateVariability,
    OxygenSaturation,
    RestingHeartRate,
    SleepSession,
    Steps,
)
from app.parsers.common import number
from app.parsers.normalize import normalize
from app.services.providers.apple_normalize import prepare_record
from app.services.providers.apple_normalize_values import number as apple_number
from app.services.providers.garmin_daily_summary import day_summary
from app.services.providers.garmin_daily_values import scalar_values
from app.services.shared import finite_number
from support import pg_backend

METRICS = (
    "steps",
    "sleep_seconds",
    "resting_bpm",
    "hrv_ms",
    "spo2",
)
# Token, raw positive/sign admission, usable at the binary64 read boundary.
VECTORS = (
    ("null", (False, False), False),
    ("false", (False, False), False),
    ('"none"', (False, False), False),
    ('"NaN"', (False, False), False),
    ('"Infinity"', (False, False), False),
    ("-1", (False, False), True),
    ("-0.0001", (False, False), True),
    ("-0", (True, False), True),
    ("0", (True, False), True),
    ("12", (True, True), True),
    ("0.0005", (True, True), True),
    ("1e400", (True, True), False),
    ('"-1e-10000"', (False, False), False),
    ("-1e-1000", (False, False), False),
    ('"1e-10000"', (True, True), False),
)

GARMIN_SCALAR_BINDINGS = (
    (None, 50, 50),
    ("false", 50, None),
    ("null", 50, None),
    ('"none"', 50, None),
    ('"Infinity"', 50, None),
    ("0", 50, None),
    ("0.00004", 50, None),
    ("1e-1000", 50, None),
    ("0.00005", 50, 50),
    ("61", 0, None),
    ("61", 50, 50),
    ("99999999.99995", 50, None),
)

GARMIN_SCALAR_ROOTS = (
    ("false", "false", "false", (41, "alternate"), (None, None)),
    ("zero", "0", "0", (41, "alternate"), (None, None)),
    ("empty-string", '""', '""', (41, "alternate"), (None, None)),
    ("empty-object", "{}", "{}", (41, "alternate"), (None, None)),
    (
        "invalid-member",
        '{"lastNightAvg": false}',
        '{"averageSpO2": false}',
        (None, None),
        (None, None),
    ),
    ("missing-member", '{"other": 17}', '{"other": 17}', (None, None), (None, None)),
    ("valid", '{"lastNightAvg": 61}', '{"averageSpO2": 61}', (50, "primary"), (50, "primary")),
)

GARMIN_SCALAR_STATES = (
    ("legacy", (50, "projection")),
    ("unpublished-bound", None),
    ("published-resolved", None),
    ("published-empty", (None, None)),
    ("published-dangling", (None, None)),
    ("published-dangling-primary", (None, None)),
    ("demo-zero", (0, "projection")),
    ("demo-positive", (50, "projection")),
)

GARMIN_STEP_TOKENS = (("1e-1000", None), ('"1e-10000"', None), ("-0.0", 0), ("0.0004", 0))

GARMIN_BOUND_STEP_ZEROS = (
    ('{"totalSteps": "1e-100000000000000000000"}', None),
    ('{"totalSteps": "1e400"}', None),
    ('{"totalSteps": "NaN"}', None),
    ('{"totalSteps": "none"}', None),
    ('{"totalSteps": false}', None),
    ('{"totalSteps": null}', None),
    ("{}", None),
    ('{"totalSteps": -0.0}', 0),
    ('{"totalSteps": "-0.0"}', 0),
    ('{"totalSteps": 0.0004}', 0),
    ('{"totalSteps": "0.0004"}', 0),
    ('{"totalSteps": "2e-324"}', None),
    ('{"totalSteps": "3e-324"}', 0),
    (None, 0),
)

GARMIN_STEP_PUBLICATIONS = (
    ("legacy", False, 0),
    ("exact", False, 0),
    ("exact", True, 0),
    *(
        (identity, pending, None)
        for identity in ("empty", "dangling", "wrong-day", "wrong-kind")
        for pending in (False, True)
    ),
)


async def check_garmin_step_publication(sessions, identity, pending, expected):
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from garmin_records import store_page

    from app.services.providers import garmin_readers
    from app.services.providers.garmin_normalize import build_rows, write_rows
    from app.services.providers.garmin_steps import step_values

    rows, _ = build_rows({"steps": {str(DAY): {"totalSteps": 0}}}, DAY, DAY, "Test")
    (normalized,) = rows[Steps]
    key = f"steps:{DAY}"
    if identity == "wrong-day":
        yesterday = DAY - timedelta(days=1)
        await store_page(
            sessions, "steps", [{"calendarDate": str(yesterday), "totalSteps": 0}], NOW
        )
    async with sessions.begin() as session:
        await write_rows(session, Steps, [normalized])
        bindings = {}
        if identity == "dangling":
            bindings["steps"] = 789
        elif identity == "wrong-day":
            bindings["steps"] = await session.scalar(
                select(GarminRawRecord.id).where(GarminRawRecord.key == str(yesterday))
            )
        elif identity in ("wrong-kind", "exact"):
            kind = "sleep" if identity == "wrong-kind" else "steps"
            bindings["steps"] = await insert_raw_json(session, kind, '{"totalSteps": 0}')
        if identity != "legacy":
            session.add(
                GarminDailyProjection(
                    source_record_id=key,
                    normalized_key=normalized["google_data_point_id"],
                    raw_record_ids=bindings,
                )
            )
        raw = await session.get(GarminRawRecord, bindings["steps"]) if identity == "exact" else None
    if pending:
        await store_page(
            sessions,
            "steps",
            [{"calendarDate": str(DAY), "totalSteps": -1}],
            NOW + timedelta(minutes=1),
        )
    trace = {}
    async with sessions() as session:
        untraced = [row async for row in step_values(session, DAY, DAY)]
        traced = [row async for row in step_values(session, DAY, DAY, evidence=trace)]
        bounds = await garmin_readers.archive_bounds(session, "steps", DAY, ZoneInfo("UTC"))
    edge = DAY if expected is not None else None
    assert (bounds.earliest, bounds.latest) == (edge, edge)
    assert untraced == traced == ([] if expected is None else [(key, expected)])
    if expected is None:
        assert trace == {}
    elif raw is None:
        assert trace[key].validation_branch is None
        assert trace[key].ids[0].startswith("projection.garmin.steps.")
    else:
        assert trace[key].validation_branch == "steps.totalSteps"
        assert trace[key].ids == (f"raw.garmin.{raw.id}.{raw.body_sha256}",)


async def check_garmin_bound_step_zero(sessions, body, expected):
    from zoneinfo import ZoneInfo

    from app.services.providers import garmin_readers
    from app.services.providers.garmin_normalize import build_rows, write_rows
    from app.services.providers.garmin_steps import step_values

    rows, _ = build_rows({"steps": {str(DAY): {"totalSteps": 0}}}, DAY, DAY, "Test")
    async with sessions.begin() as session:
        await write_rows(session, Steps, rows[Steps])
        if body is not None:
            await insert_raw_json(session, "steps", body)
    zone = ZoneInfo("UTC")
    evidence = {}
    key = f"steps:{DAY}"
    async with sessions() as session:
        for trace in (None, evidence):
            values = [row async for row in step_values(session, DAY, DAY, evidence=trace)]
            assert values == ([] if expected is None else [(key, expected)])
        bounds = await garmin_readers.archive_bounds(session, "steps", DAY, zone)
    edge = DAY if expected is not None else None
    assert (bounds.earliest, bounds.latest) == (edge, edge)
    assert list(evidence) == ([] if expected is None else [key])


async def check_garmin_step_underflow(sessions, token, expected):
    from zoneinfo import ZoneInfo

    from app.services.providers import garmin_readers
    from app.services.providers.garmin_normalize import normalize_window

    async with sessions.begin() as session:
        body = f'{{"calendarDate": "{DAY}", "totalSteps": {token}}}'
        await insert_raw_json(session, "steps", body)
        await normalize_window(session, DAY, DAY)
        (stored,) = (await session.scalars(select(Steps.count))).all()
        assert stored == Decimal(0)
    zone = ZoneInfo("UTC")
    async with sessions() as session:
        values = await garmin_readers.daily_values(session, DAY, DAY, zone, metrics=("steps",))
        assert values == ({} if expected is None else {DAY: {"steps": expected}})
        bounds = await garmin_readers.archive_bounds(session, "steps", DAY, zone)
        edge = DAY if expected is not None else None
        assert (bounds.earliest, bounds.latest) == (edge, edge)


async def check_garmin_scalar_binding(sessions, metric, projected, token, stored, expected):
    kind, field, model, column, prefix = {
        "hrv_ms": ("hrv-summaries", "lastNightAvg", HeartRateVariability, "rmssd", "hrv"),
        "spo2": ("spo2", "averageSpO2", OxygenSaturation, "spo2", "spo2"),
    }[metric]
    key = f"{prefix}:{DAY}"
    normalized_key = f"synthetic:{key}"
    async with sessions.begin() as session:
        session.add(
            model(
                provider="GARMIN",
                google_data_point_id=normalized_key,
                source_record_id=key,
                timestamp=NOW,
                **{column: Decimal(stored)},
            )
        )
        bindings = {}
        if token is not None:
            raw_id = await insert_raw_json(session, kind, f'{{"{field}": {token}}}')
            bindings[kind] = raw_id
        if projected:
            session.add(
                GarminDailyProjection(
                    source_record_id=key,
                    raw_record_ids=bindings,
                    normalized_key=normalized_key,
                )
            )
    if projected and token is None:
        expected = None
    expected_rows = [] if expected is None else [(key, expected)]
    async with sessions() as session:
        for evidence in (None, {}):
            rows = [
                row async for row in scalar_values(session, metric, DAY, DAY, evidence=evidence)
            ]
            assert rows == expected_rows
            if evidence is not None:
                assert list(evidence) == [key for key, _ in expected_rows]


def garmin_scalar_publications():
    for metric, root_index, expected_index in (("hrv_ms", 1, 3), ("spo2", 2, 4)):
        for state, fixed in GARMIN_SCALAR_STATES:
            if metric == "spo2" and state == "published-dangling-primary":
                continue
            for root in GARMIN_SCALAR_ROOTS:
                yield metric, state, root[0], root[root_index], fixed or root[expected_index]


async def check_garmin_scalar_publication(sessions, metric, state, body, expected):
    kind, model, column, prefix = {
        "hrv_ms": ("hrv-summaries", HeartRateVariability, "rmssd", "hrv"),
        "spo2": ("spo2", OxygenSaturation, "spo2", "spo2"),
    }[metric]
    key = f"{prefix}:{DAY}"
    normalized_key = f"synthetic:{key}"
    row_id = UUID(int=1)
    provider = "DEMO" if state.startswith("demo-") else "GARMIN"
    stored = 0 if state == "demo-zero" else 50
    if metric == "hrv_ms" and state in ("unpublished-bound", "published-resolved"):
        if body in ("false", "0", '""', "{}"):
            stored = 41
    async with sessions.begin() as session:
        session.add(
            model(
                id=row_id,
                provider=provider,
                google_data_point_id=normalized_key,
                source_record_id=key,
                timestamp=NOW,
                **{column: Decimal(stored)},
            )
        )
        raw_ids = await _seed_scalar_inputs(session, kind, body, state)
        if state.startswith("published-") or provider == "DEMO":
            session.add(
                GarminDailyProjection(
                    source_record_id=key,
                    raw_record_ids=raw_ids,
                    normalized_key=normalized_key,
                )
            )
        witnesses = {
            raw.kind: f"raw.garmin.{raw.id}.{raw.body_sha256}"
            for raw in await session.scalars(select(GarminRawRecord))
        }
    value, branch = expected
    evidence = {}
    async with sessions() as session:
        for trace in (None, evidence):
            rows = [
                row
                async for row in scalar_values(session, metric, DAY, DAY, provider, evidence=trace)
            ]
            assert rows == ([] if value is None else [(key, value)])
    if branch is None:
        assert evidence == {}
        if state in ("published-empty", "published-dangling", "published-dangling-primary"):
            await _check_empty_scalar_receipt(sessions, metric)
        return
    (item,) = evidence.values()
    published = state == "published-resolved"
    method = "published_normalized" if published else "legacy_normalized"
    assert item.method_version == f"{provider.lower()}/{metric}/{method}/1"
    assert (
        item.validation_branch
        == {
            "projection": None,
            "alternate": "hrv.hrvSummary.lastNightAvg",
            "primary": {
                "hrv_ms": "hrv-summaries.lastNightAvg",
                "spo2": "spo2.averageSpO2",
            }[metric],
        }[branch]
    )
    if published:
        assert item.ids == (witnesses["hrv" if branch == "alternate" else kind],)
    else:
        (witness,) = item.ids
        assert witness.rsplit(".", 1)[0] == f"projection.{provider.lower()}.{prefix}.{row_id}"


async def _seed_scalar_inputs(session, kind, body, state):
    if state == "legacy":
        return {}
    inputs = {kind: await insert_raw_json(session, kind, body)}
    if kind == "hrv-summaries":
        inputs["hrv"] = await insert_raw_json(
            session, "hrv", '{"hrvSummary": {"lastNightAvg": 41}}'
        )
    if state in ("published-empty", "demo-zero", "demo-positive"):
        return {}
    if state == "published-dangling":
        return {kind: 789}
    if state == "published-dangling-primary":
        inputs[kind] = 789
    return inputs


async def _check_empty_scalar_receipt(sessions, metric):
    from datetime import UTC, datetime, time, timedelta

    from test_host_health_read import request

    from app.core import plugin_health_contract as health
    from app.plugin_health_context import _issue
    from app.services.dashboard_views.active_readers import ArchiveSelection
    from app.services.dashboard_views.host_health_read import HealthTrace, read_host_health
    from app.services.identities import Policy
    from app.services.providers.ingestion_readers import GARMIN_ARCHIVE

    trace = HealthTrace()
    archives = (GARMIN_ARCHIVE,)
    async with sessions() as session:
        page = await read_host_health(
            session,
            request(metric, first=DAY, cutoff=NOW),
            selection=ArchiveSelection.capture(archives, archives),
            policy=Policy(),
            trace=trace,
        )
    (row,) = page["rows"]
    (traced,) = trace.rows
    assert (row["value"], row["selected"], row["method_version"], row["evidence"]["ids"]) == (
        None,
        None,
        None,
        (),
    )
    assert traced.evidence is None
    start = datetime.combine(DAY, time.min, UTC)
    invocation = health.Invocation(
        "fixture.consumer", 1, "fixture", "metric", (start, start + timedelta(days=1))
    )
    ledger = health.ReceiptLedger(invocation)
    issued = _issue(ledger, page, trace)
    receipt, _ = ledger.lookup(issued.ref, invocation=invocation)
    assert receipt.evidence_ids == ((),)


GARMIN_HRV_ROOT_SPELLINGS = (
    ("{}", "{ }"),
    ("[]", "[ ]"),
    ("false", " false "),
    ("null", " null "),
    ('""', ' "" '),
)


async def check_garmin_hrv_root_spellings(sessions, compact, spaced):
    from app.services.providers.garmin_daily_summary import daily_summaries
    from app.services.providers.garmin_normalize import normalize_window

    async with sessions.begin() as session:
        alternate = await insert_raw_json(session, "hrv", '{"hrvSummary": {"lastNightAvg": 41}}')
        sha = await session.scalar(
            select(GarminRawRecord.body_sha256).where(GarminRawRecord.id == alternate)
        )
    key = f"hrv:{DAY}"
    for body in (compact, spaced):
        async with sessions.begin() as session:
            await insert_raw_json(session, "hrv-summaries", body)
            await normalize_window(session, DAY, DAY)
            assert await session.scalar(select(HeartRateVariability.rmssd)) == Decimal(41)
        async with sessions() as session:
            evidence = {}
            untraced = [row async for row in scalar_values(session, "hrv_ms", DAY, DAY)]
            traced = [
                row async for row in scalar_values(session, "hrv_ms", DAY, DAY, evidence=evidence)
            ]
            (summary,) = await daily_summaries(session, DAY, DAY)
        assert (untraced, traced, summary["hrv_last_night_average"]) == (
            [(key, 41)],
            [(key, 41)],
            41,
        )
        assert evidence[key].validation_branch == "hrv.hrvSummary.lastNightAvg"
        assert evidence[key].ids == (f"raw.garmin.{alternate}.{sha}",)


GARMIN_SCALAR_IDENTITIES = (
    ("spo2", "wrong-day", None),
    ("spo2", "wrong-kind", None),
    ("hrv_ms", "wrong-alternate", None),
    ("spo2", "boolean", None),
    ("spo2", "text", None),
    ("spo2", "float", None),
    ("spo2", "out-of-range", None),
    ("spo2", "exact", 50),
    ("hrv_ms", "exact", 50),
)


async def check_garmin_scalar_identity(sessions, metric, identity, pending, expected):
    from datetime import timedelta

    from garmin_records import store_page

    from app.services.providers.garmin_normalize import normalize_window

    kind, field, model, column, prefix = {
        "hrv_ms": ("hrv-summaries", "lastNightAvg", HeartRateVariability, "rmssd", "hrv"),
        "spo2": ("spo2", "averageSpO2", OxygenSaturation, "spo2", "spo2"),
    }[metric]
    key = f"{prefix}:{DAY}"
    if pending:
        await store_page(sessions, kind, [{"calendarDate": str(DAY), field: 50}], NOW)
        async with sessions.begin() as session:
            await normalize_window(session, DAY, DAY)
    if identity == "wrong-day":
        yesterday = DAY - timedelta(days=1)
        await store_page(sessions, kind, [{"calendarDate": str(yesterday), field: 61}], NOW)
    async with sessions.begin() as session:
        normalized_key = await session.scalar(select(model.google_data_point_id))
        if not pending:
            normalized_key = f"synthetic:{key}"
            session.add(
                model(
                    provider="GARMIN",
                    google_data_point_id=normalized_key,
                    source_record_id=key,
                    timestamp=NOW,
                    **{column: Decimal(50)},
                )
            )
        good_id = await insert_raw_json(session, kind, json.dumps({field: 61}))
        bindings = {kind: good_id}
        if identity == "wrong-day":
            bindings[kind] = await session.scalar(
                select(GarminRawRecord.id).where(
                    GarminRawRecord.kind == kind, GarminRawRecord.key == str(yesterday)
                )
            )
        elif identity == "wrong-kind":
            bindings[kind] = await insert_raw_json(session, "sleep", json.dumps({field: 61}))
        elif identity == "wrong-alternate":
            bindings["hrv"] = await insert_raw_json(
                session, "sleep", '{"hrvSummary": {"lastNightAvg": 41}}'
            )
        elif identity != "exact":
            bindings[kind] = {
                "boolean": True,
                "text": str(good_id),
                "float": float(good_id),
                "out-of-range": 2**63,
            }[identity]
        session.add(
            GarminDailyProjection(
                source_record_id=key, normalized_key=normalized_key, raw_record_ids=bindings
            )
        )
        good_sha = await session.scalar(
            select(GarminRawRecord.body_sha256).where(GarminRawRecord.id == good_id)
        )
    if pending:
        await store_page(
            sessions, kind, [{"calendarDate": str(DAY), field: -1}], NOW + timedelta(minutes=1)
        )
    trace = {}
    async with sessions() as session:
        for evidence in (None, trace):
            rows = [
                row async for row in scalar_values(session, metric, DAY, DAY, evidence=evidence)
            ]
            assert rows == ([] if expected is None else [(key, expected)])
    if expected is None:
        assert trace == {}
        await _check_empty_scalar_receipt(sessions, metric)
    else:
        assert trace[key].ids == (f"raw.garmin.{good_id}.{good_sha}",)
        assert trace[key].validation_branch == f"{kind}.{field}"


async def check_apple_heart_nonfinite_bounds(sessions, has_valid, *, postgres=False):
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from app.services.providers import apple_readers
    from app.services.readers import daily_window

    nonfinite = (
        Decimal("NaN") if postgres or pg_backend.BACKEND == "postgres" else Decimal("Infinity")
    )
    middle = NOW.date()
    latest = middle + timedelta(days=1)
    zone = ZoneInfo("UTC")
    readings = [(-1, nonfinite), (1, nonfinite)]
    if has_valid:
        readings.append((0, Decimal(61)))
    async with sessions.begin() as session:
        for offset, bpm in readings:
            session.add(
                RestingHeartRate(
                    provider="APPLE",
                    google_data_point_id=f"apple:heart:{offset}",
                    timestamp=NOW + timedelta(days=offset),
                    bpm=bpm,
                )
            )
    async with sessions() as session:
        window = daily_window(latest, 3, zone)
        values, _ = await apple_readers.daily_values(session, window, zone, ("resting_bpm",))
        assert values == ({middle: {"resting_bpm": 61}} if has_valid else {})
        bounds = await apple_readers.archive_bounds(session, "heart", latest, zone)
        expected = middle if has_valid else None
        assert (bounds.earliest, bounds.latest) == (expected, expected)


async def check_metric_domain(sessions):
    from app.core.daily_validity import eligible_daily, first_daily_field

    keys = [f"v{index}" for index in range(len(VECTORS))]
    body = (
        "{"
        + ",".join(f'"{key}":{vector[0]}' for key, vector in zip(keys, VECTORS, strict=True))
        + "}"
    )
    async with sessions.begin() as session:
        raw_id = await insert_raw_json(session, "daily-validity", body)
        retained = (
            await session.execute(
                select(*(cast(GarminRawRecord.body.op("->")(key), Text) for key in keys)).where(
                    GarminRawRecord.id == raw_id
                )
            )
        ).one()
    for provider, parse in (("GOOGLE", number), ("GARMIN", number), ("APPLE", apple_number)):
        for metric in METRICS:
            for (token, signs, binary), stored in zip(VECTORS, retained, strict=True):
                value = json.loads(token, parse_float=Decimal, parse_int=Decimal)
                archived = json.loads(stored, parse_float=Decimal, parse_int=Decimal)
                expected = signs[metric not in ("steps", "sleep_seconds")]
                for candidate in (value, archived):
                    parsed = parse(candidate)
                    assert eligible_daily(metric, parsed) is expected, (provider, metric, token)
                    assert (finite_number(candidate) is not None) is binary
                    chosen, selected, diagnostic = first_daily_field(
                        metric, {"primary": candidate, "backup": 31}, ("primary", "backup"), parse
                    )
                    assert (chosen, selected, diagnostic) == (
                        ("primary", Decimal(token.strip('"')), "primary")
                        if expected
                        else ("backup", Decimal(31), "primary")
                    )
    assert first_daily_field("steps", {}, ("count",), number) == (None, None, None)
    assert first_daily_field("spo2", {"average": 0}, ("average",), number) == (
        None,
        None,
        "average",
    )
    for model, column, below, tie, rounded in (
        (Steps, "count", "0.0004", "0.0005", "0.001"),
        (SleepSession, "duration_seconds", "0.0004", "0.0005", "0.001"),
        (RestingHeartRate, "bpm", "0.0004", "0.0005", "0.001"),
        (HeartRateVariability, "rmssd", "0.00004", "0.00005", "0.0001"),
        (OxygenSaturation, "spo2", "0.00004", "0.00005", "0.0001"),
    ):
        for source, stored_value in ((below, "0"), (tie, rounded)):
            values = {column: Decimal(source)}
            prepare_numeric(model, values)
            assert values[column] == Decimal(stored_value)


async def check_shared_controls(sessions):
    apple = [
        quantity("BodyMass", 72, "kg", NOW),
        quantity("BodyTemperature", "-0.5", "degC", NOW),
        quantity("HeartRate", 0, "count/min", NOW),
    ]
    snapshots = []
    for record, column in zip(apple, ("kilograms", "celsius", "bpm"), strict=True):
        rows, reasons = prepare_record(record)
        ((model, fields),) = rows
        snapshots.append((model.__name__, fields[column], reasons))
    assert snapshots == [
        ("Weight", Decimal("72"), ()),
        ("Temperature", Decimal("-0.5"), ()),
        ("HeartRate", Decimal("0"), ()),
    ]
    kind = RecordType("oxygen-saturation")
    oxygen = normalize(
        kind,
        {
            kind.json_key: {
                "sampleTime": {"physicalTime": NOW.isoformat()},
                "spo2": 0,
            }
        },
    )
    assert oxygen is not None and oxygen.values["spo2"] == 0
    day = day_summary(str(DAY), {"daily-summaries": {"bodyBattery": {"latestValue": 0}}})
    assert tuple(day["body_battery"].values()) == (None, None, 0, None, None)
    key = f"resting-heart-rate:{DAY}"
    async with sessions.begin() as session:
        session.add(
            RestingHeartRate(
                provider="DEMO",
                google_data_point_id="demo-control",
                source_record_id=key,
                timestamp=NOW,
                bpm=0,
            )
        )
    async with sessions() as session:
        assert [row async for row in scalar_values(session, "resting_bpm", DAY, DAY, "DEMO")] == [
            (key, 0.0),
        ]


async def check_apple_negative(sessions):
    from datetime import timedelta

    from apple_norm_records import hae_metric, stamp
    from test_apple_readers import DAY, ZONE, at, ingest

    from app.models.apple import AppleRawRecord
    from app.services.providers import apple_readers
    from app.services.readers import ArchiveTrace, daily_window

    before = DAY - timedelta(days=1)
    after = DAY + timedelta(days=1)
    latest = DAY + timedelta(days=2)
    timed = hae_metric("step_count", "count", {"date": stamp(at(8)), "qty": 30})
    bucket = hae_metric(
        "step_count", "count", {"date": stamp(at(0)), "qty": -4}, aggregation="days"
    )
    tiny_export = quantity("StepCount", "-0.0001", "count", at(6, day=before))
    old = hae_metric("step_count", "count", {"date": stamp(at(6, day=after)), "qty": 0})
    tiny_hae = hae_metric("step_count", "count", {"date": stamp(at(6, day=after)), "qty": -0.0001})
    negative_daily = hae_metric(
        "step_count",
        "count",
        {"date": stamp(at(0, day=latest)), "qty": -4},
        aggregation="days",
    )
    good = hae_metric("resting_heart_rate", "count/min", {"date": stamp(at(7)), "qty": 61})
    await ingest(
        sessions,
        timed,
        bucket,
        tiny_export,
        old,
        negative_daily,
        good,
        quantity("RestingHeartRate", -1, "count/min", at(7)),
        quantity("RestingHeartRate", -1, "count/min", at(19)),
        quantity("RestingHeartRate", -1, "count/min", at(8, day=after)),
        quantity("HeartRateVariabilitySDNN", -20, "ms", at(8)),
        quantity("HeartRateVariabilitySDNN", 30, "ms", at(9)),
    )
    await ingest(sessions, tiny_hae)
    window = daily_window(latest, 4, ZONE)
    async with sessions() as session:
        counts = (await session.scalars(select(Steps.count).where(Steps.count == 0))).all()
        assert counts == [Decimal(0), Decimal(0)]
        raw = await session.scalar(select(AppleRawRecord).where(AppleRawRecord.key == good.key))
        trace = ArchiveTrace()
        metrics = ("steps", "resting_bpm", "hrv_ms")
        expected = {DAY: {"steps": 30, "resting_bpm": 61, "hrv_ms": 30}}
        days, _ = await apple_readers.daily_values(session, window, ZONE, metrics, trace=trace)
        assert days == expected
        assert (await apple_readers.daily_values(session, window, ZONE, metrics))[0] == expected
        assert trace.scalars[DAY, "resting_bpm", "HEALTH_KIT"].ids == (
            f"raw.apple.{raw.id}.{raw.body_sha256}",
        )
        for metric in ("steps", "heart"):
            bounds = await apple_readers.archive_bounds(session, metric, latest, ZONE)
            assert (bounds.earliest, bounds.latest) == (DAY, DAY)

    await ingest(sessions, quantity("StepCount", "-0", "count", at(7, day=after)))
    async with sessions() as session:
        days, _ = await apple_readers.daily_values(session, window, ZONE, ("steps",))
        assert days == {DAY: {"steps": 30}, after: {"steps": 0}}


async def _store_scalar_days(sessions, days):
    from datetime import UTC, datetime, timedelta

    from derived_records import steps, store, summary
    from garmin_records import store_page
    from test_apple_readers import ingest

    from app.services.providers.garmin_normalize import normalize_window

    google = (
        ("daily-resting-heart-rate", "beatsPerMinute", 58),
        ("daily-heart-rate-variability", "rmssd", 31),
        ("daily-oxygen-saturation", "averagePercentage", 97),
    )
    for kind, field, positive in google:
        await store(
            sessions,
            kind,
            *(
                summary(kind, day.isoformat(), day, **{field: positive if index == 1 else 0})
                for index, day in enumerate(days)
            ),
        )
    for kind, field, positive in (
        ("heart-rate", "restingHeartRate", 58),
        ("hrv-summaries", "lastNightAvg", 31),
        ("spo2", "averageSpO2", 97),
    ):
        for index, day in enumerate(days):
            payload = {"calendarDate": str(day), field: positive if index == 2 else -0.0}
            await store_page(sessions, kind, [payload], NOW)
    start = datetime.combine(days[2], datetime.min.time(), UTC)
    await store(sessions, "steps", steps("measured-zero", 0, start))
    await store_page(sessions, "steps", [{"calendarDate": str(days[2]), "totalSteps": 12}], NOW)
    sleep = {
        "calendarDate": str(days[2]),
        "sleepStartTimestampGMT": int(start.timestamp()) * 1000,
        "sleepEndTimestampGMT": (int(start.timestamp()) + 3600) * 1000,
        "sleepTimeSeconds": 3600,
        "awakeSleepSeconds": 0,
    }
    await store_page(sessions, "sleep", [sleep], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, days[0], days[-1])

    records = []
    for index, day in enumerate(days):
        at = datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=7)
        for name, unit, value, tiny in (
            ("RestingHeartRate", "count/min", 58, "0.0004"),
            ("HeartRateVariabilitySDNN", "ms", 31, "0.0004"),
            ("OxygenSaturation", "%", "0.97", "0.000004"),
        ):
            records.append(
                quantity(name, value if index == 3 else tiny if index == 4 else 0, unit, at)
            )
            if index == 3:
                records.append(quantity(name, 0, unit, at + timedelta(hours=1)))
        if index == 3:
            records.append(quantity("HeartRate", 63, "count/min", at))
            records.append(quantity("HeartRate", 0, "count/min", at + timedelta(hours=1)))
    await ingest(sessions, *records)


def _assert_scalar_roles(collected, days, step_expected):
    metrics = ("resting_bpm", "hrv_ms", "spo2")
    expected = (
        (None, (None, None, None)),
        ("FITBIT", (58, 31, 97)),
        ("GARMIN", (58, 31, 97)),
        ("HEALTH_KIT", (58, 31, 97)),
        (None, (None, None, None)),
    )
    for day, (source, values) in zip(days, expected, strict=True):
        for metric, value in zip(metrics, values, strict=True):
            decision = collected.resolve(day, metric, include_alternatives=True)
            selected = decision.resolution.selected
            assert (
                decision.resolution.value,
                selected.source if selected is not None else None,
                decision.resolution.alternatives,
                decision.alternatives,
            ) == (value, source, (), ())
            evidence_entries = {
                (key[2], len(item.ids))
                for _, evidence in collected.reads
                if evidence is not None
                for key, item in evidence.scalars.items()
                if key[:2] == (day, metric)
            }
            assert evidence_entries == ({(source, 1)} if source is not None else set())
    steps = collected.resolve(days[2], "steps", include_alternatives=True).resolution
    assert (
        (steps.selected.source, steps.value),
        *((item.source, item.value) for item in steps.alternatives),
    ) == step_expected
    assert collected.resolve(days[2], "sleep_seconds").resolution.value == 3600


async def check_zero_scalar(sessions):
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from derived_records import DAY

    from app.services.dashboard_views.active_readers import ArchiveSelection
    from app.services.dashboard_views.dashboard_daily import DailyTrace, collect_days
    from app.services.identities import Policy
    from app.services.providers import apple_readers, garmin_daily_summary, garmin_readers
    from app.services.providers.ingestion_readers import (
        APPLE_ARCHIVE,
        GARMIN_ARCHIVE,
        GOOGLE_ARCHIVE,
    )
    from app.services.readers import CalendarRead, DashboardSources, daily_window

    days = tuple(DAY + timedelta(days=index) for index in range(5))
    await _store_scalar_days(sessions, days)
    zone = ZoneInfo("UTC")
    window = daily_window(days[-1], 5, zone)
    archives = (GOOGLE_ARCHIVE, GARMIN_ARCHIVE, APPLE_ARCHIVE)
    selection = ArchiveSelection.capture(archives, archives)
    async with sessions() as session:
        for projected in (False, True):
            sources = DashboardSources(project_google_summaries=projected)
            calendar = CalendarRead(end_date=days[-1], zone=zone, sources=sources)
            for health, step_expected in (
                (("FITBIT", "GARMIN", "HEALTH_KIT"), (("FITBIT", 0), ("GARMIN", 12))),
                (("GARMIN", "HEALTH_KIT", "FITBIT"), (("GARMIN", 12), ("FITBIT", 0))),
                (("HEALTH_KIT", "FITBIT", "GARMIN"), (("FITBIT", 0), ("GARMIN", 12))),
            ):
                collected = await collect_days(
                    session,
                    window,
                    Policy(health=health, activity=("FITBIT", "GARMIN")),
                    selection,
                    calendar=calendar,
                    trace=DailyTrace(capture_summary_rivals=True),
                )
                _assert_scalar_roles(collected, days, step_expected)
                google_trace = collected.reads[0][1]
                assert google_trace.decoded_summaries == {
                    (days[1], metric, "FITBIT"): 1 for metric in ("resting_bpm", "hrv_ms", "spo2")
                }
        for index, archive in enumerate(archives, start=1):
            bounds = await archive.archive_bounds(session, "heart", days[-1], zone)
            assert (bounds.earliest, bounds.latest) == (days[index], days[index])
        pulse = await apple_readers.heart_rate_samples(session, window.start, window.stop)
        assert [value for _, value in pulse] == [63, 0]
        raw_days = await garmin_daily_summary.daily_summaries(session, days[0], days[-1])
        fields = ("resting_heart_rate", "hrv_last_night_average", "spo2_average")
        assert [tuple(row[field] for field in fields) for row in raw_days] == [
            (None, None, None),
            (None, None, None),
            (58, 31, 97),
            (None, None, None),
            (None, None, None),
        ]
        assert raw_days[2]["sleep_stages_seconds"]["awake"] == 0
        assert (await garmin_readers.daily_values(session, days[0], days[0], zone)) == {}
