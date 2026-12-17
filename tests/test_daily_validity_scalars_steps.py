"""Regressions for exact daily scalar and step decisions."""

from datetime import timedelta
from decimal import MAX_EMAX, Context, Decimal, InvalidOperation, Rounded, localcontext
from hashlib import sha256
from json import dumps
from tracemalloc import get_traced_memory, start, stop
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import apple_fixtures as fx
import pytest
from apple_norm_records import hae_metric, stamp
from garmin_records import store_page
from sqlalchemy import Text, cast, func, insert, literal, select, update
from support.daily_determinism import check_apple_adjacent_steps, check_google_adjacent_steps
from test_apple_readers import DAY, ZONE, at

from app.apple.export_xml import ExportParser
from app.core.daily_operands import OperandIssue, strict_signed_operand
from app.core.providers import APPLE, apple_record_key
from app.db.base import Base
from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import HeartRateVariability, OxygenSaturation, ScalarMetric, Steps
from app.models.state import RawJSON
from app.parsers.common import number
from app.services.providers import (
    apple_archive,
    apple_normalize,
    apple_readers,
    apple_steps,
    garmin_readers,
)
from app.services.providers.apple_normalize_rows import export_step_quantity
from app.services.providers.apple_receiver import receive_hae
from app.services.providers.apple_steps import step_days
from app.services.providers.garmin_bounded import recover_daily
from app.services.providers.garmin_current import pending_daily_days
from app.services.providers.garmin_normalize import build_rows, normalize_window, write_rows
from app.services.readers import ArchiveBounds, ArchiveTrace, daily_window

EXPORT_STEPS = (
    ("0.0001" + "0" * 4095, 0),
    ("0.0001" + "0" * 4096, 0),
    ("-0." + "0" * 19998, 0),
    ("-0." + "0" * 19997 + "1", None),
    ("1e-10000", None),
)
APPLE_UNIT_CONTEXTS = (
    "hae-p1-trap",
    "hae-p1",
    "hae-emax1",
    "hae-default",
    "oxygen-p28",
    "oxygen-p60",
    "sdnn-p2",
)


def test_unreadable_number_leaves_decimal_flags_clear():
    with localcontext(Context()) as context:
        assert number("unknown") is None
        assert not any(context.flags.values())


def export_quantity(kind, value, unit, start):
    return fx.record(
        "HKQuantityTypeIdentifier" + kind,
        value,
        unit=unit,
        start=stamp(start),
        end=stamp(start + timedelta(minutes=5)),
    )


def parse_export(*elements):
    parser = ExportParser()
    return parser.feed(fx.export_xml(*elements)) + parser.close()


async def archive_and_normalize(sessions, records):
    async with sessions.begin() as session:
        new = await apple_archive.write_records(session, records)
        await apple_normalize.normalize_records(session, new)


async def check_export_step_zero(sessions, spelling, expected, stored="0.000"):
    await archive_and_normalize(
        sessions, parse_export(export_quantity("StepCount", spelling, "count", at(8)))
    )
    async with sessions() as session:
        raw = (await session.scalars(select(AppleRawRecord))).one()
        assert raw.body["value"] == spelling
        assert (await session.scalars(select(Steps.count))).one() == Decimal(stored)
        trace = ArchiveTrace()
        window = daily_window(DAY, 1, ZONE)
        days, chart = await apple_readers.daily_values(
            session, window, ZONE, ("steps",), trace=trace
        )
        assert (days, chart) == await apple_readers.daily_values(session, window, ZONE, ("steps",))
        assert days == ({} if expected is None else {DAY: {"steps": expected}})
        if expected is None:
            assert trace.scalars == {}
        else:
            assert set(trace.scalars) == {(DAY, "steps", "HEALTH_KIT")}
            assert trace.scalars[DAY, "steps", "HEALTH_KIT"].ids == (
                f"raw.apple.{raw.id}.{raw.body_sha256}",
            )
        edge = DAY if expected is not None else None
        assert await apple_readers.archive_bounds(session, "steps", DAY, ZONE) == ArchiveBounds(
            edge, edge
        )


@pytest.mark.parametrize(("spelling", "expected"), EXPORT_STEPS, ids=range(len(EXPORT_STEPS)))
async def test_export_step_zero(sessions, spelling, expected):
    await check_export_step_zero(sessions, spelling, expected)


async def check_export_step_decision_workspace(sessions, digits, arabic):
    spelling = "0.0001" + "0" * digits
    if arabic:
        spelling = spelling.translate(str.maketrans("01", "٠١"))
    start()
    try:
        decision = export_step_quantity(spelling)
        _, peak = get_traced_memory()
    finally:
        stop()
    assert decision == (Decimal("0.000"), True)
    print(f"Export decision peak ({digits:,}, Arabic-Indic={arabic}): {peak:,} bytes")
    assert peak < 256 * 1024
    await check_export_step_zero(sessions, spelling, 0)


@pytest.mark.parametrize("digits", [32_768, 262_144])
@pytest.mark.parametrize("arabic", [False, True])
async def test_export_step_decision_workspace(sessions, digits, arabic):
    await check_export_step_decision_workspace(sessions, digits, arabic)


EXPORT_STEP_FITS = (
    ("0.00049999999999", "0.000", 0),
    ("0.0005", "0.001", 0),
)


@pytest.mark.parametrize(("spelling", "stored", "day"), EXPORT_STEP_FITS)
async def test_export_step_fit(sessions, spelling, stored, day):
    await check_export_step_zero(sessions, spelling, day, stored)


@pytest.mark.parametrize(
    ("spelling", "reason"),
    [
        ("99999999999999999.9994", "projection_precision"),
        ("99999999999999999.9995", "projection_range"),
        ("1e17", "projection_range"),
    ],
)
def test_export_step_range(spelling, reason):
    (record,) = parse_export(export_quantity("StepCount", spelling, "count", at(8)))
    assert apple_normalize.prepare_record(record) == ([], (reason,))
    assert not apple_steps._bound_step_zero(None, None, dumps(spelling))


def test_export_step_binary64_midpoint():
    midpoint = "0." + str(5**1075).zfill(1075)
    assert export_step_quantity(midpoint + "0" * 1000) == (Decimal("0.000"), False)
    assert export_step_quantity(midpoint + "0" * 1000 + "1") == (Decimal("0.000"), True)


def test_garmin_overlength_sign_workspace():
    negative = " -٠." + "٠" * 262_144 + "١e-١ "
    start()
    try:
        decision = strict_signed_operand(negative)
        _, peak = get_traced_memory()
    finally:
        stop()
    assert decision is OperandIssue.NEGATIVE_UNREPRESENTABLE
    assert peak < 256 * 1024
    assert strict_signed_operand(negative + "x") is OperandIssue.TOO_LONG
    assert strict_signed_operand("-٠." + "٠" * 262_144) is OperandIssue.TOO_LONG


def _unit_case(case, spelling=None):
    if case.startswith("hae"):
        context = Context(prec=1) if "p1" in case else Context()
        if case == "hae-p1-trap":
            context.traps[Rounded] = True
        if case == "hae-emax1":
            context.Emax = 1
        record = hae_metric(
            "heart_rate_variability",
            "s",
            {"date": stamp(at(8)), "Avg": -1, "qty": spelling or 0.025},
        )
        return (record,), context, HeartRateVariability, "hrv_ms", (25,), 25
    if case == "sdnn-p2":
        records = parse_export(
            export_quantity("HeartRateVariabilitySDNN", spelling or "0.0251", "s", at(8))
        )
        return records, Context(prec=2), HeartRateVariability, "hrv_ms", (25.1,), 25.1
    records = parse_export(
        export_quantity("OxygenSaturation", spelling or "0.9700044" + "9" * 31, "%", at(7)),
        export_quantity("OxygenSaturation", "0.970006", "%", at(8)),
    )
    expected = (Decimal("97.0004"), Decimal("97.0006"))
    return (
        records,
        Context(prec=int(case.removeprefix("oxygen-p"))),
        OxygenSaturation,
        "spo2",
        expected,
        97,
    )


def _sample_value(model, values):
    return values["metrics"]["sdnn_ms"] if model is HeartRateVariability else values["spo2"]


async def _check_unit_rows(sessions, model, metric, samples, mean):
    async with sessions() as session:
        rows = (await session.scalars(select(model).order_by(model.timestamp))).all()
        assert tuple(_sample_value(model, vars(row)) for row in rows) == samples
        days, _ = await apple_readers.daily_values(
            session, daily_window(DAY, 1, ZONE), ZONE, (metric,)
        )
        assert days == {DAY: {metric: mean}}


async def check_apple_exact_units(sessions, case, spelling=None):
    records, context, model, metric, samples, mean = _unit_case(case, spelling)
    with localcontext(context) as active:
        for record, sample in zip(records, samples, strict=True):
            rows, reasons = apple_normalize.prepare_record(record)
            assert reasons == ()
            ((target, values),) = rows
            assert target is model
            assert _sample_value(model, values) == sample
        await archive_and_normalize(sessions, records)
        await _check_unit_rows(sessions, model, metric, samples, mean)
        async with sessions.begin() as session:
            await apple_normalize.normalize_archive(session, batch=1)
        await _check_unit_rows(sessions, model, metric, samples, mean)
        await apple_normalize.rebuild_values(sessions, batch=1)
        await _check_unit_rows(sessions, model, metric, samples, mean)
        assert not any(active.flags.values())


@pytest.mark.parametrize("case", APPLE_UNIT_CONTEXTS)
async def test_apple_exact_units(sessions, case):
    await check_apple_exact_units(sessions, case)


def hostile_context(trap):
    traps = [InvalidOperation, Rounded] if trap else [InvalidOperation]
    return Context(prec=1, Emax=1, traps=traps)


async def check_hae_step_correction(sessions, trap):
    with localcontext(hostile_context(trap)) as context:
        for value in (61, 62):
            body = fx.hae_body(metrics=[fx.hae_steps(qty=value, date=stamp(at(8)))])
            assert await receive_hae(sessions, body, {}) == "ok"
        assert await receive_hae(sessions, body, {}) == "duplicate"
        async with sessions.begin() as session:
            stats = await apple_normalize.normalize_archive(session, batch=1)
            assert (stats.inserted, stats.updated, stats.unchanged) == (0, 0, 1)
            assert (await session.scalars(select(Steps.count))).one() == Decimal("62.000")
            days, _ = await apple_readers.daily_values(
                session, daily_window(DAY, 1, ZONE), ZONE, ("steps",)
            )
            assert days == {DAY: {"steps": 62}}
        assert not any(context.flags.values())


@pytest.mark.parametrize("trap", [False, True])
async def test_hae_step_correction(sessions, trap):
    await check_hae_step_correction(sessions, trap)


async def check_garmin_step_correction(sessions, trap):
    with localcontext(hostile_context(trap)) as context:
        for version, value in enumerate((61, 62)):
            await store_page(
                sessions,
                "steps",
                [{"calendarDate": str(DAY), "totalSteps": value}],
                at(8) + timedelta(minutes=version),
            )
            async with sessions.begin() as session:
                stats = await normalize_window(session, DAY, DAY)
                assert (stats.inserted, stats.updated) == (1 - version, version)
        async with sessions.begin() as session:
            stats = await normalize_window(session, DAY, DAY)
            assert (stats.inserted, stats.updated, stats.unchanged) == (0, 0, 1)
            trace = ArchiveTrace()
            reading = garmin_readers.DailyReading(("steps",), "GARMIN", trace)
            days = await garmin_readers.read_daily_values(session, DAY, DAY, ZONE, reading)
            raw = await session.get(GarminRawRecord, 2)
            assert (await session.scalars(select(Steps.count))).one() == Decimal("62.000")
            assert days == {DAY: {"steps": 62}}
            assert trace.scalars[DAY, "steps", "GARMIN"].ids == (f"raw.garmin.2.{raw.body_sha256}",)
        assert not any(context.flags.values())


@pytest.mark.parametrize("trap", [False, True])
async def test_garmin_step_correction(sessions, trap):
    await check_garmin_step_correction(sessions, trap)


async def check_stale_export_oxygen(sessions, trap, rebuild):
    records, _, model, metric, samples, mean = _unit_case("oxygen-p28")
    await archive_and_normalize(sessions, records)
    async with sessions.begin() as session:
        first = await session.scalar(select(model.id).order_by(model.timestamp).limit(1))
        await session.execute(
            update(model).where(model.id == first).values(spo2=Decimal("97.0005"))
        )
    with localcontext(hostile_context(trap)) as context:
        if rebuild:
            stats = await apple_normalize.rebuild_values(sessions, batch=1)
        else:
            async with sessions.begin() as session:
                stats = await apple_normalize.normalize_archive(session, batch=1)
        assert (stats.inserted, stats.updated, stats.unchanged) == (0, 1, 1)
        await _check_unit_rows(sessions, model, metric, samples, mean)
        assert not any(context.flags.values())


@pytest.mark.parametrize("trap", [False, True])
@pytest.mark.parametrize("rebuild", [False, True])
async def test_stale_export_oxygen(sessions, trap, rebuild):
    await check_stale_export_oxygen(sessions, trap, rebuild)


EXPORT_REJECTIONS = (
    ("HeartRateVariabilitySDNN", "1e999999999999999999", "s", False),
    ("OxygenSaturation", "-1e999999999999999999", "%", False),
    ("StepCount", "1e-100000000000000000000", "count", False),
    ("StepCount", "1e-100000000000000000000", "count", True),
    ("StepCount", "NaN", "count", False),
)
EXPORT_ZERO_PROJECTIONS = (
    ("HeartRateVariabilitySDNN", "s", MAX_EMAX - 2, "heart_rate_variability"),
    ("HeartRateVariabilitySDNN", "s", MAX_EMAX - 1, "heart_rate_variability"),
    ("HeartRateVariabilitySDNN", "s", MAX_EMAX, "heart_rate_variability"),
    ("HeartRateVariabilitySDNN", "s", MAX_EMAX + 1, "scalar_metrics"),
    ("OxygenSaturation", "%", MAX_EMAX - 1, "oxygen_saturation"),
    ("OxygenSaturation", "%", MAX_EMAX, "oxygen_saturation"),
    ("OxygenSaturation", "%", MAX_EMAX + 1, "scalar_metrics"),
)


async def _check_export_projection_set(sessions, record, expected):
    key = apple_record_key(record.channel, record.kind, record.key)
    async with sessions() as session:
        projections = {}
        for table in Base.metadata.sorted_tables:
            if "google_data_point_id" in table.c and "provider" in table.c:
                rows = await session.execute(select(table).where(table.c.provider == APPLE))
                if found := rows.mappings().all():
                    projections[table.name] = found
        assert set(projections) == ({expected} if expected else set())
        assert (await session.scalars(select(AppleRawRecord.body))).one() == record.body
        if expected:
            (row,) = projections[expected]
            assert row["google_data_point_id"] == key
            await _check_export_projection_value(session, record, expected, row)
            return row["id"]


async def _check_export_projection_value(session, record, table, row):
    if table == "scalar_metrics":
        assert row["data_type"] == f"apple:{record.type}"
        assert row["value"] is None
        assert row["attributes"] == {"value": record.body["value"]}
        return
    if table == "heart_rate_variability":
        signed_zero = "-0.0" if record.body["value"].startswith("-") else "0.0"
        sdnn_ms = row["metrics"]["sdnn_ms"]
        assert isinstance(sdnn_ms, float) and str(sdnn_ms) == signed_zero
    else:
        assert row["spo2"] == Decimal("0.0000")
    days, _ = await apple_readers.daily_values(
        session, daily_window(DAY, 1, ZONE), ZONE, ("hrv_ms", "spo2")
    )
    assert days == {}


async def check_export_rejection(sessions, kind, spelling, unit, seeded):
    (record,) = parse_export(export_quantity(kind, spelling, unit, at(8)))
    expected = "scalar_metrics" if kind == "StepCount" else None
    if seeded:
        async with sessions.begin() as session:
            await apple_archive.write_records(session, [record])
            await session.execute(
                insert(ScalarMetric).values(
                    google_data_point_id=apple_record_key(record.channel, record.kind, record.key),
                    provider=APPLE,
                    source_record_id=f"{record.channel}:{record.type}:{record.key}",
                    source_timezone="+01:00",
                    device=record.source_name or record.device,
                    data_type=f"apple:{record.type}",
                    start_time=record.start,
                    end_time=record.end,
                    value=None,
                    unit=unit,
                    attributes={"value": spelling},
                )
            )
    else:
        await archive_and_normalize(sessions, [record])
    await _check_export_projection_replays(sessions, record, expected, seeded=seeded)


async def _check_export_projection_replays(sessions, record, expected, *, seeded=False):
    original_id = await _check_export_projection_set(sessions, record, expected)
    async with sessions.begin() as session:
        stats = await apple_normalize.normalize_archive(session, batch=1)
        if seeded:
            assert (stats.inserted, stats.updated, stats.unchanged) == (0, 0, 1)
    assert await _check_export_projection_set(sessions, record, expected) == original_id
    await apple_normalize.rebuild_values(sessions, batch=1)
    assert await _check_export_projection_set(sessions, record, expected) == original_id


@pytest.mark.parametrize(("kind", "spelling", "unit", "seeded"), EXPORT_REJECTIONS)
async def test_export_rejection(sessions, kind, spelling, unit, seeded):
    await check_export_rejection(sessions, kind, spelling, unit, seeded)


async def check_export_zero_projection(sessions, kind, spelling, unit, expected):
    (record,) = parse_export(export_quantity(kind, spelling, unit, at(8)))
    await archive_and_normalize(sessions, [record])
    await _check_export_projection_replays(sessions, record, expected)


@pytest.mark.parametrize("sign", ["", "-"], ids=["positive", "negative"])
@pytest.mark.parametrize(("kind", "unit", "exponent", "expected"), EXPORT_ZERO_PROJECTIONS)
async def test_export_zero_projection(sessions, kind, unit, exponent, expected, sign):
    await check_export_zero_projection(sessions, kind, f"{sign}0e{exponent}", unit, expected)


async def check_export_oxygen_projection_zero(sessions):
    records = parse_export(
        export_quantity("OxygenSaturation", "-5e-1000029", "%", at(7)),
        export_quantity("OxygenSaturation", "-5.0001e-1000029", "%", at(8)),
    )
    await archive_and_normalize(sessions, records)

    async def check_projection():
        async with sessions() as session:
            (row,) = (await session.scalars(select(OxygenSaturation))).all()
            first = records[0]
            key = apple_record_key(first.channel, first.kind, first.key)
            assert row.google_data_point_id == key
            assert row.spo2 == Decimal("0.0000")
            assert (await session.scalars(select(ScalarMetric))).first() is None
            days, _ = await apple_readers.daily_values(
                session, daily_window(DAY, 1, ZONE), ZONE, ("spo2",)
            )
            assert days == {}

    await check_projection()
    async with sessions.begin() as session:
        await apple_normalize.normalize_archive(session, batch=1)
    await check_projection()
    await apple_normalize.rebuild_values(sessions, batch=1)
    await check_projection()


async def test_export_oxygen_projection_zero(sessions):
    await check_export_oxygen_projection_zero(sessions)


GARMIN_NEGATIVES = ("-1e-10000", "-1e-100000000000000000000", "-1e100000000000000000000")
GARMIN_LEAVES = {
    "steps": ("steps", "totalSteps", 7000),
    "hrv_ms": ("hrv-summaries", "lastNightAvg", 37),
    "spo2": ("spo2", "averageSpO2", 97),
    "resting_bpm": ("heart-rate", "restingHeartRate", 58),
}


async def _stale_garmin_binding(sessions, metric, token, published):
    kind, field, value = GARMIN_LEAVES[metric]
    stamp = at(8)
    rows, _ = build_rows({kind: {str(DAY): {field: value}}}, DAY, DAY, "Test")
    neighbor = DAY + timedelta(days=1)
    await store_page(sessions, kind, [{"calendarDate": str(neighbor), field: value}], stamp)
    async with sessions.begin() as session:
        body = '{"' + field + '": ' + token + "}"
        document = literal(body, Text)
        raw_id = await session.scalar(
            insert(GarminRawRecord)
            .values(
                kind=kind,
                key=str(DAY),
                body=cast(document, RawJSON)
                if database(session).raw_json_respells_numbers
                else document,
                body_sha256=sha256(body.encode()).hexdigest(),
                first_seen_at=stamp,
            )
            .returning(GarminRawRecord.id)
        )
        for model, records in rows.items():
            await write_rows(session, model, records)
            if published:
                session.add(
                    GarminDailyProjection(
                        source_record_id=records[0]["source_record_id"],
                        raw_record_ids={kind: raw_id},
                        normalized_key=records[0]["google_data_point_id"],
                    )
                )
        await normalize_window(session, neighbor, neighbor)


async def check_garmin_negative_leaf(sessions, metric, token, published, trap):
    await _stale_garmin_binding(sessions, metric, token, published)
    _, _, value = GARMIN_LEAVES[metric]
    neighbor = DAY + timedelta(days=1)
    zone = ZoneInfo("UTC")
    with localcontext() as context:
        context.traps[InvalidOperation] = trap
        async with sessions() as session:
            for trace in (None, ArchiveTrace()):
                reading = garmin_readers.DailyReading((metric,), "GARMIN", trace)
                days = await garmin_readers.read_daily_values(session, DAY, neighbor, zone, reading)
                assert days == {neighbor: {metric: value}}
                if trace is not None:
                    assert set(trace.scalars) == {(neighbor, metric, "GARMIN")}
            if metric in {"steps", "resting_bpm"}:
                history = "steps" if metric == "steps" else "heart"
                assert await garmin_readers.archive_bounds(
                    session, history, DAY, zone
                ) == ArchiveBounds(None, None)
                assert await garmin_readers.archive_bounds(
                    session, history, neighbor, zone
                ) == ArchiveBounds(neighbor, neighbor)
        if token.strip('"') in GARMIN_NEGATIVES[1:]:
            async with sessions.begin() as session:
                await normalize_window(session, DAY, DAY)
                state = GarminDailyProjection
                projection = "resting-heart-rate" if metric == "resting_bpm" else metric
                if metric == "hrv_ms":
                    projection = "hrv"
                keys = await session.execute(
                    select(state.normalized_key)
                    .where(state.source_record_id == f"{projection}:{DAY}")
                    .order_by(state.id.desc())
                )
                assert keys.first() == (None,)
        assert not any(context.flags.values())


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("spelling", GARMIN_NEGATIVES)
async def test_garmin_quoted_negative_steps(sessions, spelling, published):
    await check_garmin_negative_leaf(sessions, "steps", dumps(spelling), published, True)


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("trap", [False, True])
@pytest.mark.parametrize("metric", GARMIN_LEAVES)
async def test_garmin_bare_negative_leaf(sessions, metric, trap, published):
    await check_garmin_negative_leaf(sessions, metric, GARMIN_NEGATIVES[1], published, trap)


async def check_garmin_hrv_overflow_metadata(sessions):
    await store_page(
        sessions,
        "hrv-summaries",
        [{"calendarDate": str(DAY), "lastNightAvg": "1e400", "status": "fixture"}],
        at(8),
    )
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
        row = (await session.scalars(select(HeartRateVariability))).one()
        assert row.rmssd is None
        assert row.metrics == {"status": "fixture"}
        assert (
            await garmin_readers.daily_values(
                session, DAY, DAY, ZoneInfo("UTC"), metrics=("hrv_ms",)
            )
            == {}
        )


async def test_garmin_hrv_overflow_metadata(sessions):
    await check_garmin_hrv_overflow_metadata(sessions)


async def check_garmin_unresolved_pending(sessions, extra, identifier):
    kind, field, _ = GARMIN_LEAVES["resting_bpm"]
    neighbor = DAY + timedelta(days=1)
    zone = ZoneInfo("UTC")
    for day, value in ((DAY, 58), (neighbor, 61)):
        await store_page(sessions, kind, [{"calendarDate": str(day), field: value}], at(8))
    state = GarminDailyProjection
    async with sessions.begin() as session:
        await normalize_window(session, DAY, neighbor)
        key = f"resting-heart-rate:{DAY}"
        published = (
            await session.scalars(select(state).where(state.source_record_id == key))
        ).one()
        session.add(
            state(
                source_record_id=key,
                normalized_key=published.normalized_key,
                raw_record_ids={**published.raw_record_ids, extra: identifier},
            )
        )
    async with sessions() as session:
        pending = pending_daily_days(adapter=database(session))
        tracked = select(func.count()).select_from(state).where(state.source_record_id == key)
        metrics = ("resting_bpm",)
        assert await garmin_readers.daily_values(session, DAY, neighbor, zone, metrics=metrics) == {
            neighbor: {"resting_bpm": 61}
        }
        assert list(await session.scalars(pending)) == [str(DAY)]
        assert await session.scalar(tracked) == 2
    for _ in range(2):
        await recover_daily(sessions, neighbor, neighbor, device="Garmin")
        async with sessions() as session:
            assert list(await session.scalars(pending)) == []
            assert await session.scalar(tracked) == 3
            assert await garmin_readers.daily_values(
                session, DAY, neighbor, zone, metrics=metrics
            ) == {DAY: {"resting_bpm": 58}, neighbor: {"resting_bpm": 61}}


@pytest.mark.parametrize(("extra", "identifier"), [("extra", 17), ("daily-summaries", 777)])
async def test_garmin_unresolved_pending(sessions, extra, identifier):
    await check_garmin_unresolved_pending(sessions, extra, identifier)


async def test_apple_wide_steps_keep_only_live_hours():
    zone = ZoneInfo("UTC")
    window = daily_window(DAY, 4000, zone)
    rows = AsyncMock()
    rows.__aiter__.return_value = [
        (
            f"export:quantity:{device}",
            device,
            window.start,
            window.stop,
            Decimal(96000),
            None,
            False,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
        )
        for device in ("one", "two", "three")
    ]
    session = AsyncMock()
    session.stream.return_value = rows
    start()
    try:
        days, chart = await step_days(session, window, zone)
        _, peak = get_traced_memory()
    finally:
        stop()
    assert days == {window.first + timedelta(days=index): 24 for index in range(4000)}
    assert chart == [1] * 24
    print(f"Apple wide step peak: {peak:,} bytes")
    assert peak < 8 * 1024 * 1024
    rows.close.assert_awaited_once()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scan", [False, True])
async def test_exact_google_adjacent_steps(sessions, monkeypatch, reverse, scan):
    await check_google_adjacent_steps(sessions, monkeypatch, reverse, scan)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scan", [False, True])
async def test_exact_apple_adjacent_steps(sessions, monkeypatch, reverse, scan):
    await check_apple_adjacent_steps(sessions, monkeypatch, reverse, scan)
