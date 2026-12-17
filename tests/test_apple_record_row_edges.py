"""Apple records at the edges of normalization: what becomes a row, and what is left out.

``candidate_rows`` is pure: synthetic records in, (table, values) out, no database. The
stored effect of the common shapes is in tests/test_apple_normalize.py.
"""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from apple_norm_records import (
    PLUS_ONE,
    activity_summary,
    category,
    hae_metric,
    hae_workout,
    quantity,
    stamp,
    workout,
)

from app.models.health import (
    Distance,
    EnergyExpenditure,
    ExerciseSession,
    ScalarMetric,
    SleepSession,
    Temperature,
    Weight,
)
from app.services.providers.apple_normalize_rows import candidate_rows

T = datetime(2026, 11, 6, 7, 0, tzinfo=PLUS_ONE)


def models(rows):
    return [model for model, _ in rows]


def test_a_sleep_stage_is_read_regardless_of_case_and_spacing():
    rows = candidate_rows(
        hae_metric(
            "sleep_analysis",
            "hr",
            {
                "start": stamp(T),
                "end": stamp(T + timedelta(hours=1)),
                "value": "  In Bed ",
            },
        )
    )
    assert models(rows) == [SleepSession]
    assert rows[0][1]["duration_seconds"] == Decimal("3600.0")


def test_a_sleep_point_without_an_end_takes_its_length_from_the_quantity():
    point = {"start": stamp(T), "value": "deep", "qty": 1.5}
    ((model, values),) = candidate_rows(hae_metric("sleep_analysis", "hr", point))
    assert model is SleepSession
    assert values["end_time"] - values["start_time"] == timedelta(hours=1, minutes=30)
    assert values["deep_sleep_seconds"] == Decimal("5400.0")
    for qty in (None, 0, -1):
        point = {"start": stamp(T), "value": "deep", "qty": qty}
        assert candidate_rows(hae_metric("sleep_analysis", "hr", point)) == []
    # An export segment that ends where it starts has no quantity to fall back on.
    assert (
        candidate_rows(category("SleepAnalysis", "HKCategoryValueSleepAnalysisAwake", T, T)) == []
    )


def test_an_unknown_sleep_stage_is_left_out():
    point = {"start": stamp(T), "end": stamp(T + timedelta(hours=1)), "value": "dozing"}
    assert candidate_rows(hae_metric("sleep_analysis", "hr", point)) == []


def test_a_summarized_night_without_a_total_sums_its_stages():
    point = {
        "sleepStart": stamp(T),
        "sleepEnd": stamp(T + timedelta(hours=8)),
        "core": 4,
        "deep": 1.5,
        "rem": None,
    }
    ((model, values),) = candidate_rows(hae_metric("sleep_analysis", "hr", point))
    assert model is SleepSession
    assert values["duration_seconds"] == Decimal.from_float(5.5 * 3600)
    no_stages = {"sleepStart": stamp(T), "sleepEnd": stamp(T + timedelta(hours=8)), "inBed": 8}
    ((_, empty),) = candidate_rows(hae_metric("sleep_analysis", "hr", no_stages))
    assert empty["duration_seconds"] is None


def test_a_summarized_night_of_no_length_is_left_out():
    point = {"sleepStart": stamp(T), "sleepEnd": stamp(T), "totalSleep": 0}
    assert candidate_rows(hae_metric("sleep_analysis", "hr", point)) == []


@pytest.mark.parametrize(
    ("name", "unit"),
    [
        ("DistanceWalkingRunning", "furlong"),
        ("ActiveEnergyBurned", "erg-of-doom"),
        ("BodyMass", "stone-ish"),
        ("BodyTemperature", "kelvinish"),
    ],
)
def test_a_measurement_in_an_unknown_unit_is_kept_as_a_plain_scalar(name, unit):
    end = T + timedelta(minutes=5)
    ((model, values),) = candidate_rows(quantity(name, "12", unit, T, end))
    # Never converted by guess: the value and its own unit stay as they were sent.
    assert model is ScalarMetric
    assert (values["data_type"], values["value"], values["unit"]) == (
        f"apple:HKQuantityTypeIdentifier{name}",
        Decimal("12"),
        unit,
    )


def test_measurements_in_known_units_are_converted():
    end = T + timedelta(minutes=5)
    rows = [
        candidate_rows(quantity("DistanceWalkingRunning", "1.5", "km", T, end)),
        candidate_rows(quantity("ActiveEnergyBurned", "12", "kcal", T, end)),
        candidate_rows(quantity("BodyMass", "70", "kg", T)),
        candidate_rows(quantity("BodyTemperature", "98.6", "degF", T)),
    ]
    assert [models(found) for found in rows] == [
        [Distance],
        [EnergyExpenditure],
        [Weight],
        [Temperature],
    ]
    assert rows[0][0][1]["meters"] == 1500
    assert round(rows[3][0][1]["celsius"], 1) == Decimal("37.0")


def test_a_hae_point_of_named_values_gives_one_scalar_each():
    point = {"date": stamp(T), "Min": 50, "Max": "70", "note": "text", "source": "Test Watch"}
    rows = candidate_rows(hae_metric("custom_metric", "count", point))
    assert models(rows) == [ScalarMetric, ScalarMetric]
    assert sorted(values["data_type"] for _, values in rows) == [
        "apple:custom_metric:Max",
        "apple:custom_metric:Min",
    ]


def test_generic_records_keep_metadata_and_text_values_but_not_blank_ones():
    record = quantity("UnmappedThing", "3", "count", T, metadata={"origin": "synthetic"})
    ((model, values),) = candidate_rows(record)
    assert model is ScalarMetric and values["attributes"] == {"metadata": {"origin": "synthetic"}}
    end = T + timedelta(minutes=1)
    assert candidate_rows(category("MindfulSession", "   ", T, end)) == []
    ((_, text),) = candidate_rows(
        category("MindfulSession", "HKCategoryValueNotApplicable", T, end)
    )
    assert text["attributes"] == {"value": "HKCategoryValueNotApplicable"}
    unreadable = quantity("UnmappedThing", "", "count", T)
    assert candidate_rows(unreadable) == []


def test_activity_summaries_need_a_readable_day_and_skip_units_and_blanks():
    assert candidate_rows(activity_summary("not a day", appleExerciseTime="3")) == []
    rows = candidate_rows(
        activity_summary(
            "2026-11-06",
            appleExerciseTime="30",
            appleExerciseTimeGoal="n/a",
            activeEnergyBurned="400",
            activeEnergyBurnedUnit="kcal",
        )
    )
    assert sorted(values["data_type"] for _, values in rows) == [
        "apple:ActivitySummary:activeEnergyBurned",
        "apple:ActivitySummary:appleExerciseTime",
    ]


def test_workout_statistics_skip_malformed_entries():
    statistics = [
        "not an entry",
        {"type": "HKQuantityTypeIdentifierActiveEnergyBurned", "sum": "n/a"},
        {"type": "HKQuantityTypeIdentifierActiveEnergyBurned", "sum": "250", "unit": "kcal"},
    ]
    record = workout("Running", T, T + timedelta(minutes=30), statistics=statistics)
    ((model, values),) = candidate_rows(record)
    assert model is ExerciseSession and values["calories_kcal"] == Decimal("250")


def hae(**fields):
    body = {"id": "w1", "name": "Walk", "start": stamp(T), **fields}
    return candidate_rows(hae_workout(body))


def test_hae_workout_quantities_sum_lists_of_one_unit_only():
    end = stamp(T + timedelta(minutes=40))
    ((_, summed),) = hae(
        end=end,
        activeEnergyBurned=[
            {"qty": 10, "units": "kcal"},
            "noise",
            {"qty": None},
            {"qty": 5, "units": "kcal"},
        ],
        distance=[{"qty": 1, "units": "km"}, {"qty": 500, "units": "m"}],
    )
    assert summed["calories_kcal"] == Decimal("15")
    assert summed["distance_meters"] is None  # two units: no sum
    ((_, plain),) = hae(end=end, activeEnergy=7, distance=[])
    assert plain["calories_kcal"] == Decimal("7") and plain["distance_meters"] is None


def test_a_hae_workout_without_a_usable_interval_is_left_out():
    assert candidate_rows(hae_workout({"id": "w2", "name": "Walk"})) == []
    assert hae() == []  # no end and no duration
    assert hae(duration=0) == []
    ((_, values),) = hae(duration=600)
    assert values["end_time"] - values["start_time"] == timedelta(minutes=10)
