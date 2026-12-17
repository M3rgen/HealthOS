"""Interpretation edge cases through the real reader and SQLite archive."""

import json
from datetime import date, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from derived_records import (
    DAY,
    PHONE,
    T0,
    manual,
    point,
    snapshot,
    steps,
    store,
    summary,
)
from interpretation_records import call, resting
from sqlalchemy import select

from app.models.derived import DerivedDay
from app.services.archive.manual_flags import record_flag
from app.services.interpretation import health_interpretation, interpretation_inputs
from app.services.interpretation.interpretation_measures import FRESH_DAYS, VO2_FRESH_DAYS
from app.services.interpretation.interpretation_stats import COLD_START_DAYS, MIN_BASELINE_DAYS
from app.services.interpretation.interpretation_types import ACTIONS, Interpretation, Refusal
from app.services.umay import codex_health


@pytest.mark.parametrize(
    "kind,field,threshold",
    [
        ("daily-respiratory-rate", "breathsPerMinute", FRESH_DAYS),
        ("daily-vo2-max", "vo2Max", VO2_FRESH_DAYS),
    ],
)
@pytest.mark.parametrize("extra,freshness", [(0, "recent"), (1, "stale")])
async def test_measurement_freshness_includes_threshold_day(
    sessions, kind, field, threshold, extra, freshness
):
    age = threshold + extra
    measured = DAY - timedelta(days=age)
    await store(sessions, kind, summary(kind, day=measured, **{field: 42}))
    row = (await call(sessions, "physiology", data_type=kind, start_date=str(measured)))[
        "summaries"
    ][0]
    assert row["state"] == "available" and row["statistics"]["count"] == 1
    assert row["age_days"] == age and row["last_date"] == str(measured)
    assert row["freshness"] == freshness


async def test_vo2_keeps_its_longer_freshness_window(sessions):
    age = FRESH_DAYS + 1
    assert FRESH_DAYS < age <= VO2_FRESH_DAYS
    measured = DAY - timedelta(days=age)
    for kind, field in [
        ("daily-vo2-max", "vo2Max"),
        ("daily-respiratory-rate", "breathsPerMinute"),
    ]:
        await store(sessions, kind, summary(kind, day=measured, **{field: 42}))
    rows = (await call(sessions, "physiology", start_date=str(measured)))["summaries"]
    present = {row["metric"]: row for row in rows if row["state"] == "available"}
    assert set(present) == {"daily-vo2-max", "daily-respiratory-rate"}
    assert all(row["age_days"] == age for row in present.values())
    assert present["daily-vo2-max"]["freshness"] == "recent"
    assert present["daily-respiratory-rate"]["freshness"] == "stale"


@pytest.mark.parametrize(
    "count,reasons",
    [
        (COLD_START_DAYS - 1, {"cold_start", "insufficient_baseline_days"}),
        (COLD_START_DAYS, {"insufficient_baseline_days"}),
        (MIN_BASELINE_DAYS - 1, {"insufficient_baseline_days"}),
        (MIN_BASELINE_DAYS, set()),
    ],
)
async def test_baseline_support_boundaries_have_exact_reasons(sessions, count, reasons):
    await resting(sessions, [50] * count, start=DAY - timedelta(days=count))
    await resting(sessions, [90])
    result = await call(sessions, "analyze", metric="resting_bpm")
    row = result["summaries"][0]
    assert row["support_days"] == row["statistics"]["count"] == count
    assert set(row["reason_codes"]) == reasons | {
        "insufficient_calendar_support",
        "missing_comparable_days",
        "zero_mad",
    }
    assert not row["eligible"] and row["percentile"] is None
    assert not result["candidates"]


@pytest.mark.parametrize("action", sorted(ACTIONS))
@pytest.mark.parametrize("lookback", [14, 56, 90])
@pytest.mark.parametrize("zone,extra", [("UTC", -90), ("UTC", -1), ("UTC", 0), ("Etc/GMT-14", 1)])
async def test_unrepresentable_interpretation_window_refuses_before_any_database_access(
    monkeypatch, action, lookback, zone, extra
):
    history = lookback if action in {"baseline", "analyze"} else 0
    day = date.min + timedelta(days=max(0, history + extra))
    sessions = Mock(side_effect=AssertionError("must validate before opening a session"))
    build = AsyncMock(side_effect=AssertionError("must validate before building derived days"))
    monkeypatch.setattr(codex_health, "build_range", build)
    result = await call(
        sessions,
        action,
        start_date=str(day),
        end_date=str(day),
        timezone=zone,
        lookback_days=lookback,
        metric="steps",
        other_metric="resting_bpm",
    )
    assert Refusal.model_validate(result).code == "invalid_query"
    assert result["reason_codes"] == ["invalid_query"]
    sessions.assert_not_called()
    build.assert_not_called()


@pytest.mark.parametrize("action", ["baseline", "analyze"])
@pytest.mark.parametrize("lookback", [14, 56, 90])
@pytest.mark.parametrize("zone,margin", [("UTC", 1), ("Etc/GMT-14", 2), ("Etc/GMT+12", 1)])
async def test_first_representable_baseline_keeps_entire_history_and_separate_sources(
    sessions, action, lookback, zone, margin
):
    first = date.min + timedelta(days=margin)
    day = first + timedelta(days=lookback)
    # A1 requires positive resting BPM; keep both source rows eligible at the date boundary.
    await resting(sessions, [50] * lookback + [49], start=first)
    await resting(sessions, [48], start=day, source=PHONE)
    async with sessions() as session:
        before = await snapshot(session)
    result = await call(
        sessions,
        action,
        start_date=str(day),
        end_date=str(day),
        timezone=zone,
        lookback_days=lookback,
        metric="resting_bpm",
    )
    rows = Interpretation.model_validate(result).summaries
    assert len(rows) == 2 and len({r.source for r in rows}) == 2
    reference = next(r for r in result["summaries"] if r["eligible"])
    assert {row["value"] for row in result["summaries"]} == {48, 49}
    assert reference["statistics"]["count"] == lookback
    expected = [str(first + timedelta(days=i)) for i in range(lookback)]
    assert reference["comparison_dates"] == expected
    async with sessions() as session:
        assert await snapshot(session) == before
        cached = list(await session.scalars(select(DerivedDay).order_by(DerivedDay.day)))
        assert [r.day for r in cached] == [first + timedelta(days=i) for i in range(lookback + 1)]
        assert all(r.revision == r.built_revision for r in cached)


@pytest.mark.parametrize("action", sorted(ACTIONS - {"baseline", "analyze"}))
@pytest.mark.parametrize("zone,margin", [("UTC", 1), ("Etc/GMT-14", 2), ("Etc/GMT+12", 1)])
async def test_other_interpretations_accept_first_representable_padded_day(
    sessions, action, zone, margin
):
    day = date.min + timedelta(days=margin)
    # A1 keeps a positive resting sample eligible for the earliest relationship pair.
    await resting(sessions, [61], start=day)
    async with sessions() as session:
        before = await snapshot(session)
    result = await call(
        sessions,
        action,
        start_date=str(day),
        end_date=str(day),
        timezone=zone,
        lookback_days=90,
        metric="resting_bpm",
        other_metric="resting_bpm",
        lags=[-14, 0, 14],
    )
    assert Interpretation.model_validate(result).action == action
    if action == "relationship":
        assert [r["support_pairs"] for r in result["summaries"]] == [0, 1, 0]
    async with sessions() as session:
        assert await snapshot(session) == before


async def test_unrelated_intraday_records_do_not_consume_daily_input_budget(sessions, monkeypatch):
    await resting(sessions, [50])
    await store(
        sessions,
        "heart-rate",
        *[
            point(
                "heart-rate",
                str(i),
                {
                    "sampleTime": {"physicalTime": (T0 + timedelta(seconds=i)).isoformat()},
                    "beatsPerMinute": 60,
                },
            )
            for i in range(10)
        ],
    )
    monkeypatch.setattr(interpretation_inputs, "MAX_INPUT_RECORDS", 5)
    assert "error" not in await call(sessions, "baseline", metric="resting_bpm")
    assert (await call(sessions, "intraday", data_type="heart-rate"))[
        "code"
    ] == "input_budget_exceeded"


async def test_change_during_calculation_is_refused_instead_of_mixing_snapshots(
    sessions, monkeypatch
):
    def weight(value):
        return point(
            "weight", "one", {"sampleTime": {"physicalTime": T0.isoformat()}, "weightGrams": value}
        )

    await store(sessions, "weight", weight(70000))
    original = health_interpretation.load_inputs
    reads = 0

    async def changing(*args, **kwargs):
        nonlocal reads
        reads += 1
        if reads == 2:
            await store(sessions, "weight", weight(80000))
        return await original(*args, **kwargs)

    monkeypatch.setattr(health_interpretation, "load_inputs", changing)
    assert (await call(sessions, "longitudinal", data_type="weight"))[
        "code"
    ] == "inputs_changed_retry"


@pytest.mark.parametrize("source", [None, "opaque", []])
async def test_unknown_intraday_sources_are_not_implicitly_one_device(sessions, source):
    await store(
        sessions,
        "heart-rate",
        *[
            point(
                "heart-rate",
                str(i),
                {
                    "sampleTime": {"physicalTime": (T0 + timedelta(seconds=60 * i)).isoformat()},
                    "beatsPerMinute": 60 + i,
                },
                source=source,
            )
            for i in range(2)
        ],
    )
    rows = (await call(sessions, "intraday", data_type="heart-rate"))["summaries"]
    assert len(rows) == 2 and all(row["supported_seconds"] == 0 for row in rows)


@pytest.mark.parametrize(
    "supplied,reason",
    [
        *[(v, "numeric_overflow:unit_conversion") for v in ("1e10000", "-1e10000")],
        *[(v, "unsupported_or_missing_value") for v in ("NaN", "Infinity", "-Infinity")],
    ],
)
async def test_numeric_strings_are_missing_evidence_alongside_measured_zero(
    sessions, supplied, reason
):
    kind = "daily-sleep-temperature-derivations"
    await store(sessions, kind, summary(kind, "bad", baselineTemperatureCelsius=36))
    await store(sessions, kind, summary(kind, "bad", baselineTemperatureCelsius=supplied))
    await store(
        sessions,
        kind,
        summary(kind, "zero", day=DAY - timedelta(days=1), baselineTemperatureCelsius=0),
    )
    await manual(sessions, 70)
    flagged = await manual(sessions, 999)
    async with sessions() as session, session.begin():
        await record_flag(session, flagged, "test", True)
        before = await snapshot(session)
    result = await call(
        sessions, "physiology", data_type=kind, start_date=str(DAY - timedelta(days=1))
    )
    row = result["summaries"][0]
    assert row["state"] == "available" and row["statistics"]["count"] == 1
    assert row["statistics"]["median"] == 0
    assert reason in row["reason_codes"]
    assert [e["value"] for e in row["evidence"]] == [0, None]
    Interpretation.model_validate(result)
    json.dumps(result, allow_nan=False)
    await call(sessions, "longitudinal", data_type="weight")
    async with sessions() as session:
        assert await snapshot(session) == before


@pytest.mark.parametrize(
    "values,center,mad,p10,p90",
    [
        ([-1.7e308, 1.7e308], 0, 1.7e308, -1.36e308, 1.36e308),
        ([1.7e308, 1.7e308], 1.7e308, 0, 1.7e308, 1.7e308),
        ([-1.7e308, -1.7e308, 1.7e308], -1.7e308, 0, -1.7e308, 1.02e308),
    ],
)
async def test_finite_extremes_keep_representable_statistics_and_explain_change(
    sessions, values, center, mad, p10, p90
):
    for index, value in enumerate(values):
        await store(
            sessions,
            "core-body-temperature",
            point(
                "core-body-temperature",
                str(index),
                {
                    "sampleTime": {"physicalTime": (T0 + timedelta(minutes=index)).isoformat()},
                    "temperatureCelsius": value,
                },
            ),
        )
    async with sessions() as session:
        before = await snapshot(session)
    result = await call(sessions, "physiology", data_type="core-body-temperature")
    row = result["summaries"][0]
    stats = row["statistics"]
    assert stats["median"] == center and stats["mad"] == mad
    assert stats["count"] == len(values)
    assert stats["p10"] == pytest.approx(p10) and stats["p90"] == pytest.approx(p90)
    assert [e["value"] for e in row["evidence"]] == values
    if values[0] != values[-1]:
        assert row["change"] is None and "numeric_overflow:change" in row["reason_codes"]
    else:
        assert row["change"] == 0
    assert result == await call(sessions, "physiology", data_type="core-body-temperature", limit=1)
    Interpretation.model_validate(result)
    json.dumps(result, allow_nan=False)
    async with sessions() as session:
        assert await snapshot(session) == before


@pytest.mark.parametrize(
    "floor,scale,expected_z", [(1e-200, 1e-100, None), (1, 1.7e308, 1 / 1.4826)]
)
async def test_robust_ratio_overflow_never_creates_a_candidate(sessions, floor, scale, expected_z):
    # A1 excludes zero resting BPM; a positive low tail preserves the numeric stress test.
    await resting(sessions, [floor, scale] * 14, start=DAY - timedelta(days=28))
    await resting(sessions, [1e308 if expected_z is None else scale])
    await store(
        sessions, "daily-oxygen-saturation", summary("daily-oxygen-saturation", averagePercentage=0)
    )
    async with sessions() as session:
        before = await snapshot(session)
    result = await call(sessions, "analyze")
    row = next(r for r in result["summaries"] if r["metric"] == "resting_bpm")
    assert row["statistics"]["count"] == 28 and row["statistics"]["mad"] == scale / 2
    if expected_z is None:
        assert row["robust_z"] is row["percentile"] is None and not row["eligible"]
        assert "numeric_overflow:robust_z" in row["reason_codes"]
    else:
        assert row["robust_z"] == pytest.approx(expected_z) and row["eligible"]
    assert not result["candidates"]
    [oxygen] = [r for r in result["summaries"] if r["metric"] == "spo2"]
    assert oxygen["value"] is None and not oxygen["eligible"]
    Interpretation.model_validate(result)
    json.dumps(result, allow_nan=False)
    async with sessions() as session:
        assert await snapshot(session) == before


async def test_intraday_unrepresentable_rate_is_a_gap_with_sound_zero_retained(sessions):
    await store(
        sessions,
        "steps",
        steps("bad", count=1e308, end=T0 + timedelta(microseconds=1)),
        steps("zero", count=0, start=T0 + timedelta(hours=1)),
    )
    async with sessions() as session:
        before = await snapshot(session)
    result = await call(sessions, "intraday", data_type="steps")
    row = result["summaries"][0]
    assert row["supported_seconds"] == 3600 and row["time_weighted_mean"] == 0
    assert row["gap_seconds"] == 86400 - 3600
    assert "numeric_overflow:interval_rate" in row["reason_codes"]
    assert row["cells"][0]["state"] == "gap" and row["cells"][0]["value"] is None
    # The count itself is representable even though its per-second rate is not.
    assert {e["value"] for e in row["evidence"]} == {1e308, 0}
    Interpretation.model_validate(result)
    json.dumps(result, allow_nan=False)
    async with sessions() as session:
        assert await snapshot(session) == before


RESPIRATORY_FIELDS = ("breathsPerMinute", "fullSleepStats.breathsPerMinute")


@pytest.mark.parametrize(
    "kind,fields",
    [
        ("active-energy-burned", ("kcal", "kcalSum")),
        ("total-calories", ("kcal", "kcalSum")),
        ("daily-respiratory-rate", RESPIRATORY_FIELDS),
        ("respiratory-rate-sleep-summary", RESPIRATORY_FIELDS),
    ],
)
@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("negative", [-1, "-1e-999999", "-1e999999"])
async def test_quantity_and_respiratory_rejection_keeps_other_definition_available(
    sessions, kind, fields, index, negative
):
    field = fields[index]
    respiratory = "respiratory" in kind
    values = dict(zip(fields, (100, 200), strict=True))
    values[field] = negative
    record = point(
        kind,
        "separate",
        {
            "interval": {
                "startTime": T0.isoformat(),
                "endTime": (T0 + timedelta(hours=1)).isoformat(),
            },
            "date": str(DAY),
            **{key: value for key, value in values.items() if "." not in key},
            **(
                {"fullSleepStats": {"breathsPerMinute": values["fullSleepStats.breathsPerMinute"]}}
                if respiratory
                else {}
            ),
        },
    )
    await store(sessions, kind, record)
    async with sessions() as session:
        before = await snapshot(session)
    result = await call(sessions, "physiology" if respiratory else "longitudinal", data_type=kind)
    Interpretation.model_validate(result)
    json.dumps(result, allow_nan=False)
    rows = result["summaries"]
    assert len(rows) == 2 and len({r["definition"] for r in rows}) == 2
    for row in rows:
        [evidence] = row["evidence"]
        rejected = evidence["field"] == field
        assert row["state"] == ("unsupported" if rejected else "available")
        assert row["statistics"]["count"] == int(not rejected)
        assert evidence["value"] == (None if rejected else values[evidence["field"]])
        assert evidence["reason_codes"] == ([f"negative_measurement:{field}"] if rejected else [])
        if not respiratory:
            assert row["time_basis"] == "interval_amount" and row["interval_seconds"] == 3600
    async with sessions() as session:
        assert await snapshot(session) == before


async def test_unit_conversion_underflow_does_not_invent_a_measured_zero(sessions):
    for name, value, offset in [("tiny", "5e-324", 0), ("zero", 0, 1)]:
        await store(
            sessions,
            "distance",
            point(
                "distance",
                name,
                {
                    "interval": {
                        "startTime": (T0 + timedelta(hours=offset)).isoformat(),
                        "endTime": (T0 + timedelta(hours=offset + 1)).isoformat(),
                    },
                    "millimeters": value,
                },
            ),
        )
    async with sessions() as session:
        before = await snapshot(session)
    result = await call(sessions, "longitudinal", data_type="distance")
    row = result["summaries"][0]
    assert {e["value"] for e in row["evidence"]} == {None, 0}
    assert row["statistics"]["count"] == 1 and row["statistics"]["median"] == 0
    assert "numeric_overflow:unit_conversion" in row["reason_codes"]
    Interpretation.model_validate(result)
    json.dumps(result, allow_nan=False)
    async with sessions() as session:
        assert await snapshot(session) == before


@pytest.mark.parametrize(
    "values,mean", [([1.7e308, 1.7e308], 1.7e308), ([-1.7e308, 1.7e308], None)]
)
async def test_intraday_interpolation_and_weighted_mean_retry_intermediate_overflow(
    sessions, values, mean
):
    await store(
        sessions,
        "heart-rate",
        *[
            point(
                "heart-rate",
                str(i),
                {
                    "sampleTime": {"physicalTime": (T0 + timedelta(seconds=60 * i)).isoformat()},
                    "beatsPerMinute": value,
                },
            )
            for i, value in enumerate(values)
        ],
    )
    result = await call(sessions, "intraday", data_type="heart-rate")
    row = result["summaries"][0]
    assert row["supported_seconds"] == (60 if mean is not None else 0)
    assert row["time_weighted_mean"] == mean
    supported = [c["value"] for c in row["cells"] if c["state"] == "supported"]
    assert supported == ([mean] if mean is not None else [])
    assert row["statistics"]["count"] == (2 if mean is not None else 1)
    Interpretation.model_validate(result)
    json.dumps(result, allow_nan=False)
