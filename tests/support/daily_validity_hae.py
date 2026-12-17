"""HAE daily quantity and quarantine controls for both database engines."""

from decimal import Decimal
from hashlib import sha256
from json import dumps

from apple_fixtures import hae_body, hae_metric
from sqlalchemy import Text, cast, insert, literal, select
from test_apple_readers import BAND, DAY, ZONE, at

from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.health import (
    HeartRate,
    HeartRateVariability,
    OxygenSaturation,
    RestingHeartRate,
    ScalarMetric,
    Steps,
)
from app.models.state import RawJSON
from app.services.providers import apple_readers
from app.services.providers.apple_normalize import normalize_archive, rebuild_values
from app.services.providers.apple_receiver import receive_hae
from app.services.readers import ArchiveTrace, daily_window

_ABSENT = object()
_NO_VALUE = (None, None)

# Order on both axes: absent, null, unreadable, negative, zero, rounds to zero, positive.
# Each cell selects a literal (stored, daily) pair from its input axis. If neither
# field qualifies, the legacy first numeric field still determines the projection.
_STEPS_CHOICES = (
    "QQQQQQQ",
    "QQQQQQQ",
    "QQQQQQQ",
    "AAAAQQQ",
    "AAAAAAA",
    "AAAAAAA",
    "AAAAAAA",
)
_SCALAR_CHOICES = (
    "QQQQQQQ",
    "QQQQQQQ",
    "QQQQQQQ",
    "AAAAAAQ",
    "AAAAAAQ",
    "AAAAAAQ",
    "AAAAAAA",
)


def _quantity_matrix(kind, unit, choices, avg_numbers, qty_numbers):
    missing = ((_ABSENT, _NO_VALUE), (None, _NO_VALUE), ("unreadable", _NO_VALUE))
    for (avg, avg_result), choices_by_qty in zip(missing + avg_numbers, choices, strict=True):
        for (qty, qty_result), field in zip(missing + qty_numbers, choices_by_qty, strict=True):
            yield kind, unit, avg, qty, *(avg_result if field == "A" else qty_result)


_STEPS = ((-1, ("-1", None)), (0, ("0", 0)), ("0.0004", ("0", 0)))
_REST = ((-1, ("-1", None)), (0, ("0", None)), ("0.0004", ("0", None)))
_HRV = ((-1, ("-1000", None)), (0, ("0", None)), ("1e-10000", ("0", None)))
_SPO2 = ((-1, _NO_VALUE), (0, ("0", None)), ("0.0000004", ("0", None)))

HAE_CHOICES = (
    *_quantity_matrix(
        "step_count",
        "count",
        _STEPS_CHOICES,
        _STEPS + ((61, ("61", 61)),),
        _STEPS + ((62, ("62", 62)),),
    ),
    *_quantity_matrix(
        "resting_heart_rate",
        "count/min",
        _SCALAR_CHOICES,
        _REST + ((61, ("61", 61)),),
        _REST + ((62, ("62", 62)),),
    ),
    *_quantity_matrix(
        "heart_rate_variability",
        "s",
        _SCALAR_CHOICES,
        _HRV + ((0.032, ("32", 32)),),
        _HRV + ((0.025, ("25", 25)),),
    ),
    *_quantity_matrix(
        "blood_oxygen_saturation",
        "%",
        _SCALAR_CHOICES,
        _SPO2 + ((1, ("100", 100)),),
        _SPO2 + ((0.97, ("97", 97)),),
    ),
    ("step_count", "count", "-0", 62, "0", 0),
    ("step_count", "count", -1, 9, "9", 9),
    ("step_count", "count", "-0.0001", "0.0004", "0", 0),
    ("step_count", "count", "-0.0001", 0, "0", 0),
    ("step_count", "count", "-0.0001", 9, "9", 9),
    ("step_count", "count", "-0.0001", -1, "0", None),
    ("step_count", "count", True, 9, "9", 9),
    ("step_count", "count", "1e100", 9, None, None),
    ("resting_heart_rate", "count/min", "0.0005", 62, "0.001", 0.001),
    ("resting_heart_rate", "count/min", "1e100", 62, None, None),
    ("resting_heart_rate", "count/min", "1e-999999999999999999", 62, "62", 62),
    ("resting_heart_rate", "count/min", "1e-100000000000000000000", 62, "62", 62),
    ("step_count", "count", "1e-100000000000000000000", None, None, None),
    ("heart_rate_variability", "s", -1, -0.025, "-1000", None),
    ("heart_rate_variability", "unsupported", -1, 0.025, None, None),
    ("blood_oxygen_saturation", "%", 0, 0.005, "0.5", 0.5),
    ("blood_oxygen_saturation", "%", "-1e-10000", 0.97, "97", 97),
    ("blood_oxygen_saturation", "%", 101, 0.97, None, None),
    ("blood_oxygen_saturation", "%", 0, 101, "0", None),
    ("heart_rate", "count/min", 0, 62, "0", None),
)

HAE_EXACT_SHIFTS = (
    (
        "blood_oxygen_saturation",
        "%",
        "0.00000049999999999999999999999999999999999",
        0.97,
        "97",
        97,
    ),
    ("blood_oxygen_saturation", "%", "0.0000004999999", 0.97, "97", 97),
    ("blood_oxygen_saturation", "%", "0.0000005", 0.97, "0.0001", None),
    ("heart_rate_variability", "s", "2.470328229206232720882843964341105e-327", 0.025, "25", 25),
    (
        "heart_rate_variability",
        "s",
        "2.470328229206232720882843964341108e-327",
        0.025,
        "5e-324",
        None,
    ),
)


TARGETS = {
    "step_count": (Steps, "count", "steps"),
    "resting_heart_rate": (RestingHeartRate, "bpm", "resting_bpm"),
    "heart_rate_variability": (HeartRateVariability, "metrics", "hrv_ms"),
    "blood_oxygen_saturation": (OxygenSaturation, "spo2", "spo2"),
    "heart_rate": (HeartRate, "bpm", None),
}

HAE_OVERFLOW_CASES = (
    ("step_count", "count", 9),
    ("resting_heart_rate", "count/min", 62),
    ("heart_rate_variability", "s", 0.025),
    ("blood_oxygen_saturation", "%", 0.97),
)


def _request(kind, unit, avg, qty):
    quantities = {
        name: value for name, value in (("Avg", avg), ("qty", qty)) if value is not _ABSENT
    }
    point = {"date": at(8).isoformat(), "source": BAND, **quantities}
    return hae_body(metrics=[hae_metric(kind, unit, point)]), point


async def check_hae_choice(sessions, vector):
    kind, unit, avg, qty, stored, expected = vector
    payload, point = _request(kind, unit, avg, qty)
    assert await receive_hae(sessions, payload, {}) == "ok"
    model, column, metric = TARGETS[kind]
    async with sessions() as session:
        raw = (await session.scalars(select(AppleRawRecord))).one()
        assert raw.body["point"] == point
        row = (await session.scalars(select(model))).one_or_none()
        if stored is None:
            assert row is None
        else:
            assert row is not None
            assert row.source_record_id == f"hae:{kind}:{raw.key}"
            assert row.google_data_point_id == f"apple:hae:hae-metric:{raw.key}"
            value = getattr(row, column)
            if model is HeartRateVariability:
                assert row.rmssd is None
                value = value["sdnn_ms"]
            assert Decimal(str(value)) == Decimal(stored)
        if metric is not None:
            window = daily_window(DAY, 1, ZONE)
            trace = ArchiveTrace()
            days, _ = await apple_readers.daily_values(
                session, window, ZONE, (metric,), trace=trace
            )
            assert days == ({} if expected is None else {DAY: {metric: expected}})
            assert (await apple_readers.daily_values(session, window, ZONE, (metric,)))[0] == days
            if expected is not None:
                assert set(trace.scalars) == {(DAY, metric, "HEALTH_KIT")}
                assert trace.scalars[DAY, metric, "HEALTH_KIT"].ids == (
                    f"raw.apple.{raw.id}.{raw.body_sha256}",
                )
            else:
                assert trace.scalars == {}
            if metric == "steps" and avg == -1 and qty in (0, "0.0004"):
                bounds = await apple_readers.archive_bounds(session, "steps", DAY, ZONE)
                edge = DAY if expected is not None else None
                assert (bounds.earliest, bounds.latest) == (edge, edge)
            if metric == "steps" and avg == "-0.0001" and qty == 9:
                # The old writer could fit the negative Avg to zero on this raw point.
                row.count = Decimal(0)
                await session.flush()
                trace = ArchiveTrace()
                days, _ = await apple_readers.daily_values(
                    session, window, ZONE, (metric,), trace=trace
                )
                assert days == {} and trace.scalars == {}


async def check_hae_projection_flags(sessions):
    kind, unit = "resting_heart_rate", "count/min"
    first, point = _request(kind, unit, 61, 62)
    correction, fixed = _request(kind, unit, 0, 62)
    assert await receive_hae(sessions, first, {}) == "ok"
    async with sessions.begin() as session:
        row = (await session.scalars(select(RestingHeartRate))).one()
        identity = (row.id, row.google_data_point_id, row.source_record_id)
        row.is_quarantined = True
        row.quarantine_reason = "Synthetic owner exclusion"
    assert await receive_hae(sessions, correction, {}) == "ok"
    async with sessions() as session:
        row = (await session.scalars(select(RestingHeartRate))).one()
        assert (row.id, row.google_data_point_id, row.source_record_id) == identity
        assert row.bpm == 62
        assert row.is_quarantined and row.quarantine_reason == "Synthetic owner exclusion"
        raw = (await session.scalars(select(AppleRawRecord).order_by(AppleRawRecord.id))).all()
        assert [r.body["point"] for r in raw] == [point, fixed]
        assert len({r.key for r in raw}) == 1
        days, _ = await apple_readers.daily_values(
            session, daily_window(DAY, 1, ZONE), ZONE, ("resting_bpm",)
        )
        assert days == {}


async def check_hae_overflow(sessions, case):
    kind, unit, qty = case
    payload, point = _request(kind, unit, "1e400", qty)
    generic, _ = _request("mystery_metric", "widgets", 8, 7)
    assert await receive_hae(sessions, generic, {}) == "ok"
    assert await receive_hae(sessions, payload, {}) == "ok"
    await _assert_overflow_projections(sessions, kind, point)
    async with sessions.begin() as session:
        await normalize_archive(session, batch=1)
    await _assert_overflow_projections(sessions, kind, point)
    await rebuild_values(sessions, batch=1)
    await _assert_overflow_projections(sessions, kind, point)


async def _assert_overflow_projections(sessions, kind, point):
    model, _, metric = TARGETS[kind]
    async with sessions() as session:
        raw = await session.scalar(select(AppleRawRecord).where(AppleRawRecord.type == kind))
        assert raw.body["point"] == point
        assert await session.scalar(select(model)) is None
        generic = (await session.scalars(select(ScalarMetric))).one()
        assert generic.data_type == "apple:mystery_metric"
        assert generic.value == 7 and generic.attributes["Avg"] == 8
        days, _ = await apple_readers.daily_values(
            session, daily_window(DAY, 1, ZONE), ZONE, (metric,)
        )
        assert days == {}


async def check_hae_oversized_predecessor(sessions):
    kind, unit = "resting_heart_rate", "count/min"
    async with sessions.begin() as session:
        for offset, avg in enumerate(("huge-probe", 17)):
            _, point = _request(kind, unit, avg, None)
            body = dumps({"metric": kind, "units": unit, "point": point})
            body = body.replace('"huge-probe"', "9" * 4301)
            document = literal(body, Text)
            await session.execute(
                insert(AppleRawRecord).values(
                    channel="hae",
                    kind="hae-metric",
                    type=kind,
                    key="previous",
                    body=cast(document, RawJSON)
                    if database(session).raw_json_respells_numbers
                    else document,
                    body_sha256=sha256(body.encode()).hexdigest(),
                    first_seen_at=at(8 + offset),
                    start_time=at(8),
                    source_name=BAND,
                )
            )
        await normalize_archive(session, batch=1)
        assert await session.scalar(select(RestingHeartRate.bpm)) == 17
    await rebuild_values(sessions, batch=1)
    async with sessions() as session:
        row = (await session.scalars(select(RestingHeartRate))).one()
        assert (row.google_data_point_id, row.bpm) == ("apple:hae:hae-metric:previous", 17)
