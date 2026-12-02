"""Standalone Apple acceptance rules applied to core rows and their raw evidence."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import apple_fixtures as fx
import pytest
from apple_norm_records import activity_summary, hae_metric, hae_workout, quantity, sleep
from sqlalchemy import select

from app.apple.export_xml import ExportParser
from app.apple.hae import parse_hae
from app.core.providers import APPLE, GOOGLE, apple_record_key
from app.models.apple import AppleRawRecord
from app.models.health import ScalarMetric, SleepSession
from app.services.providers import apple_archive, apple_normalize

T = datetime(2031, 5, 17, 9, tzinfo=UTC)


def _export(*elements):
    parser = ExportParser()
    return parser.feed(fx.export_xml(*elements)) + parser.close()


@pytest.mark.parametrize(
    ("name", "unit", "value", "table", "column", "expected"),
    [
        ("StepCount", "count", "73", "steps", "count", "73"),
        ("DistanceWalkingRunning", "mi", "1.5", "distance", "meters", "2414.016"),
        ("DistanceCycling", "yd", "2", "distance", "meters", "1.8288"),
        ("ActiveEnergyBurned", "kJ", "418.4", "energy_expenditure", "kcal", "100"),
        ("BasalEnergyBurned", "cal", "60", "energy_expenditure", "kcal", "0.06"),
        ("ActiveEnergyBurned", "Cal", "60", "energy_expenditure", "kcal", "60"),
        ("HeartRate", "count/min", "71", "heart_rate", "bpm", "71"),
        ("RestingHeartRate", "count/min", "59", "resting_heart_rate", "bpm", "59"),
        ("OxygenSaturation", "%", "0.96", "oxygen_saturation", "spo2", "96"),
        (
            "RespiratoryRate",
            "count/min",
            "14.75",
            "respiratory_rate",
            "breaths_per_minute",
            "14.75",
        ),
        ("VO2Max", "mL/min·kg", "43.2", "vo2_max", "ml_per_kg_min", "43.2"),
        ("BodyMass", "lb", "165", "weight", "kilograms", "74.84274"),
        ("BodyTemperature", "degF", "99.5", "temperature", "celsius", "37.5"),
        ("AppleSleepingWristTemperature", "degC", "35.2", "temperature", "celsius", "35.2"),
    ],
)
def test_export_type_unit_and_provenance(name, unit, value, table, column, expected):
    (raw,) = _export(fx.record("HKQuantityTypeIdentifier" + name, value, unit=unit))
    rows, reasons = apple_normalize.prepare_record(raw)
    assert reasons == ()
    ((model, fields),) = rows
    assert model.__tablename__ == table
    assert fields[column] == Decimal(expected)
    assert fields.get("timestamp", fields.get("start_time")) == raw.start
    if table in ("steps", "distance", "energy_expenditure"):
        assert fields["end_time"] - fields["start_time"] == timedelta(minutes=5)
    if table in ("respiratory_rate", "vo2_max", "temperature"):
        assert fields["metric_type"] == raw.type
    assert fields["provider"] == APPLE
    assert fields["google_data_point_id"] == apple_record_key(raw.channel, raw.kind, raw.key)
    assert fields["source_record_id"] == f"export:{raw.type}:{raw.key}"
    assert fields["source_timezone"] == "+01:00"


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (quantity("StepCount", "1e100", "count", T), "projection_range"),
        (quantity("OxygenSaturation", "101", "%", T), "projection_range"),
        (quantity("OxygenSaturation", "-0.5", "%", T), "projection_range"),
        (quantity("HeartRateVariabilitySDNN", "1e400", "ms", T), "projection_range"),
        (quantity("StepCount", "7", "count", T, T - timedelta(minutes=2)), "projection_interval"),
        (quantity("HeartRate", "7", "bpm", T, T - timedelta(minutes=2)), "projection_interval"),
        (quantity("Unknown", "7", "u", T, T - timedelta(minutes=2)), "projection_interval"),
        (
            hae_workout({"name": "Test Walk", "start": T.isoformat(), "duration": "1e500"}),
            "unrepresentable_measurement",
        ),
        (
            hae_workout(
                {
                    "name": "Test Walk",
                    "start": T.isoformat(),
                    "end": (T - timedelta(minutes=2)).isoformat(),
                    "duration": 240,
                }
            ),
            "projection_interval",
        ),
        (
            hae_metric(
                "sleep_analysis",
                "hr",
                {
                    "start": T.isoformat(),
                    "end": (T - timedelta(minutes=2)).isoformat(),
                    "qty": 3,
                    "value": "core",
                },
            ),
            "projection_interval",
        ),
        (
            hae_metric(
                "sleep_analysis",
                "hr",
                {
                    "sleepStart": T.isoformat(),
                    "sleepEnd": (T - timedelta(minutes=2)).isoformat(),
                    "totalSleep": 3,
                },
            ),
            "projection_interval",
        ),
        (
            hae_metric(
                "step_count",
                "count",
                {"date": "9999-12-31 23:00:00 +0000", "qty": 3},
                aggregation="day",
            ),
            "unrepresentable_measurement",
        ),
        (activity_summary("9999-12-31", appleStandHours="5"), "unrepresentable_measurement"),
        (replace(quantity("VO2Max", "42", "mL/min·kg", T), type="VO2Max"), None),
    ],
)
def test_unrepresentable_measurements_are_counted_without_changing_the_evidence(raw, reason):
    expected = raw.body.copy(), raw.digest
    rows, reasons = apple_normalize.prepare_record(raw)
    if reason is None:
        assert rows and reasons == ()
    else:
        assert rows == [] and reasons == (reason,)
    assert (raw.body, raw.digest) == expected


def test_fractional_precision_rejection_and_exact_integer():
    fractional, exact = _export(
        fx.record(value="99999999999999999.001"),
        fx.record(value="99999999999999999"),
    )
    assert apple_normalize.prepare_record(fractional) == ([], ("projection_precision",))
    assert fractional.body["value"] == "99999999999999999.001"
    ((_, fields),), reasons = apple_normalize.prepare_record(exact)
    assert reasons == () and fields["count"] == Decimal("99999999999999999.000")


def test_invalid_identity_does_not_discard_valid_scalar_siblings():
    oversized = "test-field-" + "x" * 520
    (raw,) = parse_hae(
        fx.hae_body(
            metrics=[
                fx.hae_metric(
                    "blood_pressure",
                    "mmHg",
                    {
                        "date": T.isoformat(),
                        "diastolic": 72,
                        "systolic": 115,
                        oversized: 19,
                    },
                ),
            ]
        )
    ).records
    rows, reasons = apple_normalize.prepare_record(raw)
    assert reasons == ("projection_identity",)
    assert [(row["google_data_point_id"].split(":")[-1], row["value"]) for _, row in rows] == [
        ("diastolic", 72),
        ("systolic", 115),
    ]
    assert oversized in raw.body["point"]


@pytest.mark.parametrize(
    ("annotation", "reason"),
    [
        ("test\x00text", "projection_text"),
        ("漢" * 3000, "projection_budget"),
        ("x" * 8193, "projection_text"),
        (2**257, "projection_range"),
    ],
)
def test_unrepresentable_scalar_attributes_keep_evidence(annotation, reason):
    raw = hae_metric("test_metric", "u", {"date": T.isoformat(), "qty": 7, "note": annotation})
    assert apple_normalize.prepare_record(raw) == ([], (reason,))
    assert raw.body["point"]["note"] == annotation


def test_hae_offset_uses_the_first_valid_start_and_summary_uses_its_own_start():
    raw = hae_metric(
        "step_count",
        "count",
        {
            "start": "invalid +0525",
            "startDate": "2031-05-17 09:00:00 +0230",
            "qty": 7,
        },
    )
    ((_, values),), reasons = apple_normalize.prepare_record(raw)
    assert reasons == ()
    assert values["source_timezone"] == "+02:30"
    assert values["start_time"] == datetime(2031, 5, 17, 6, 30, tzinfo=UTC)

    summary = hae_metric(
        "sleep_analysis",
        "hr",
        {
            "start": "2031-05-17 00:00:00 +0000",
            "sleepStart": "2031-05-17 09:00:00 +0230",
            "sleepEnd": "2031-05-17 15:00:00 +0230",
        },
    )
    ((_, values),), reasons = apple_normalize.prepare_record(summary)
    assert reasons == () and values["source_timezone"] == "+02:30"
    assert values["duration_seconds"] is None
    assert values["start_time"] == datetime(2031, 5, 17, 6, 30, tzinfo=UTC)


async def test_archive_replay_retains_full_descriptors_for_projection_validation(sessions):
    fixture_source = "Test Source " + "s" * 260
    good, too_long = _export(
        fx.record(source=fixture_source),
        fx.record("HKQuantityTypeIdentifier" + "x" * 510, 8),
    )
    async with sessions.begin() as session:
        fresh = await apple_archive.write_records(session, [good, too_long])
        stats = await apple_normalize.normalize_records(session, fresh)
        assert (stats.inserted, stats.skipped) == (1, 1)
    async with sessions.begin() as session:
        raw_rows = (await session.scalars(select(AppleRawRecord).order_by(AppleRawRecord.id))).all()
        assert raw_rows[0].source_name == fixture_source[:255]
        assert raw_rows[1].type == too_long.type[:128]
        assert [apple_archive.record_from_row(row) for row in raw_rows] == [good, too_long]
        stats = await apple_normalize.normalize_archive(session)
        assert (stats.inserted, stats.updated, stats.unchanged, stats.skipped) == (0, 0, 1, 1)


async def test_scalar_collisions_use_both_columns_of_the_unique_key(sessions):
    raw = quantity("SyntheticQuantity", 7, "u", T)
    ((model, desired),) = apple_normalize.rows_for_record(raw)
    assert model is ScalarMetric
    async with sessions.begin() as session:
        session.add(ScalarMetric(**{**desired, "provider": GOOGLE, "data_type": "other_metric"}))
        stats = await apple_normalize.normalize_records(session, [raw])
        assert (stats.inserted, stats.updated, stats.unchanged) == (1, 0, 0)
        entries = (await session.scalars(select(ScalarMetric))).all()
        assert {(row.provider, row.data_type) for row in entries} == {
            (GOOGLE, "other_metric"),
            (APPLE, desired["data_type"]),
        }


async def test_write_rows_rejects_another_provider_at_the_boundary(sessions):
    raw = quantity("SyntheticQuantity", 7, "u", T)
    ((model, fields),) = apple_normalize.rows_for_record(raw)
    async with sessions.begin() as session:
        with pytest.raises(ValueError, match="requires Apple rows"):
            await apple_normalize.write_rows(session, model, [{**fields, "provider": GOOGLE}])
        assert (await session.scalars(select(ScalarMetric))).all() == []


@pytest.mark.parametrize(
    ("month", "day", "start_hour", "end_day", "end_hour", "hours"),
    [
        (5, 17, 9, 17, 15, 6),
        (5, 17, 23, 18, 7, 8),
        (3, 30, 1, 30, 5, 3),
        (10, 26, 1, 26, 5, 5),
    ],
    ids=("daytime", "crosses-midnight", "spring-forward", "fall-back"),
)
def test_sleep_uses_its_own_utc_interval(month, day, start_hour, end_day, end_hour, hours):
    zone = ZoneInfo("Europe/Brussels")
    start = datetime(2031, month, day, start_hour, tzinfo=zone)
    end = datetime(2031, month, end_day, end_hour, tzinfo=zone)
    raw = sleep("AsleepCore", start, end)
    ((model, row),), reasons = apple_normalize.prepare_record(raw)
    assert model is SleepSession and reasons == ()
    assert row["start_time"] == start.astimezone(UTC)
    assert row["end_time"] == end.astimezone(UTC)
    assert row["duration_seconds"] == row["light_sleep_seconds"] == hours * 3600
    assert row["source_timezone"] == start.strftime("%z")[:3] + ":00"
    assert apple_normalize.sleep_stage(row["source_record_id"]) == "core"
