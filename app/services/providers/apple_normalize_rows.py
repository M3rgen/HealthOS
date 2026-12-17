"""Map Apple record shapes to candidate rows in the core health tables."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from functools import cache, cached_property
from typing import Any

from sqlalchemy.orm import DeclarativeBase

from app.apple.records import (
    ACTIVITY_SUMMARY,
    CATEGORY,
    HAE_METRIC,
    HAE_WORKOUT,
    QUANTITY,
    RECORD,
    WORKOUT,
    AppleRecord,
    parse_apple_date,
)
from app.core.daily_operands import (
    OperandIssue,
    export_quantity_operand,
    round_microseconds,
    wire_operand,
)
from app.core.daily_validity import eligible_daily
from app.core.normalization import civil_bounds, terminating_decimal
from app.core.providers import APPLE, apple_record_key
from app.core.timeutil import microseconds
from app.models.health import (
    Distance,
    EnergyExpenditure,
    ExerciseSession,
    HeartRate,
    HeartRateVariability,
    OxygenSaturation,
    RespiratoryRate,
    RestingHeartRate,
    ScalarMetric,
    SleepSession,
    Steps,
    Temperature,
    Vo2Max,
    Weight,
)
from app.services.shared import finite_number

from .apple_normalize_validation import RejectedRow, prepare_measurements
from .apple_normalize_values import (
    ACTIVITY_UNITS,
    HAE_END_FIELDS,
    KCAL,
    KILOGRAMS,
    METERS,
    NIGHT,
    SECONDS,
    SLEEP_STAGES,
    STAGE_COLUMN,
    SleepPart,
    celsius,
    convert,
    interval,
    millisecond_exponent,
    night_total,
    number,
    percent,
    point_of,
    record_timezone,
    shift_quantity,
    sleep_part,
    sleep_seconds,
    validate_interval,
)
from .apple_step_buckets import step_interval

Model = type[DeclarativeBase]
Row = tuple[Model, dict[str, Any]]

HK_QUANTITY = "HKQuantityTypeIdentifier"
HK_CATEGORY = "HKCategoryTypeIdentifier"
HK_WORKOUT = "HKWorkoutActivityType"
SCALAR_PREFIX = "apple:"
# The released percent multiplication rounded this negative midpoint to signed
# zero in the default Decimal context. Preserve the projection without admitting a day.
_EXPORT_OXYGEN_ZERO_TIE = Decimal("-5e-1000027")

# Target of each record type (export identifiers without the prefix, and HAE names).
STEPS, DISTANCE, ENERGY, HEART, RESTING, HRV, SPO2 = (
    "steps",
    "distance",
    "energy",
    "heart",
    "resting",
    "hrv",
    "spo2",
)
RESPIRATORY, VO2, WEIGHT, TEMPERATURE, SLEEP = (
    "respiratory",
    "vo2",
    "weight",
    "temperature",
    "sleep",
)
TARGETS: dict[str, str] = {
    "StepCount": STEPS,
    "step_count": STEPS,
    "DistanceWalkingRunning": DISTANCE,
    "DistanceCycling": DISTANCE,
    "DistanceSwimming": DISTANCE,
    "DistanceWheelchair": DISTANCE,
    "DistanceDownhillSnowSports": DISTANCE,
    "walking_running_distance": DISTANCE,
    "cycling_distance": DISTANCE,
    "swimming_distance": DISTANCE,
    "wheelchair_distance": DISTANCE,
    "distance_wheelchair": DISTANCE,
    "downhill_snow_sports_distance": DISTANCE,
    "ActiveEnergyBurned": ENERGY,
    "BasalEnergyBurned": ENERGY,
    "active_energy": ENERGY,
    "basal_energy_burned": ENERGY,
    "HeartRate": HEART,
    "heart_rate": HEART,
    "RestingHeartRate": RESTING,
    "resting_heart_rate": RESTING,
    "HeartRateVariabilitySDNN": HRV,
    "heart_rate_variability": HRV,
    "OxygenSaturation": SPO2,
    "blood_oxygen_saturation": SPO2,
    "RespiratoryRate": RESPIRATORY,
    "respiratory_rate": RESPIRATORY,
    "VO2Max": VO2,
    "vo2_max": VO2,
    "BodyMass": WEIGHT,
    "weight_body_mass": WEIGHT,
    "BodyTemperature": TEMPERATURE,
    "AppleSleepingWristTemperature": TEMPERATURE,
    "body_temperature": TEMPERATURE,
    "apple_sleeping_wrist_temperature": TEMPERATURE,
    "SleepAnalysis": SLEEP,
    "sleep_analysis": SLEEP,
}

# Fields of a HAE metric point that are not values.
_POINT_TIME_FIELDS = {
    "date",
    "start",
    "end",
    "startDate",
    "endDate",
    "source",
    "sleepStart",
    "sleepEnd",
    "inBedStart",
    "inBedEnd",
}


def short_type(record_type: str) -> str:
    """The record type without the HealthKit prefix (``StepCount``, ``SleepAnalysis``)."""
    for prefix in (HK_QUANTITY, HK_CATEGORY, HK_WORKOUT):
        if record_type.startswith(prefix):
            return record_type[len(prefix) :]
    return record_type


def target_of(record_type: str) -> str | None:
    return TARGETS.get(short_type(record_type))


@dataclass(frozen=True)
class _Context:
    """What every row of one record shares."""

    record: AppleRecord

    def common(self, *parts: str, detail: str | None = None) -> dict[str, Any]:
        record = self.record
        suffix = [*parts] + ([detail] if detail else [])
        return {
            "google_data_point_id": apple_record_key(
                record.channel, record.kind, record.key, *parts
            ),
            "provider": APPLE,
            "source_record_id": ":".join((record.channel, record.type, record.key, *suffix)),
            "device": record.source_name or record.device,
            "source_timezone": self._timezone
            if detail != NIGHT
            else record_timezone(record, summarized_sleep=True),
        }

    @cached_property
    def _timezone(self) -> str | None:
        return record_timezone(self.record)


def _value_and_unit(record: AppleRecord) -> tuple[Decimal | None, str | None]:
    """The record's number and unit (export ``value``/``unit``; HAE ``Avg`` or ``qty`` and
    the metric's ``units``)."""
    if record.kind == HAE_METRIC:
        point = point_of(record)
        value = number(point.get("Avg"))
        if value is None:
            value = number(point.get("qty"))
        units = record.body.get("units")
        return value, units if isinstance(units, str) else None
    unit = record.body.get("unit")
    return number(record.body.get("value")), unit if isinstance(unit, str) else None


def _sleep_rows(record: AppleRecord, context: _Context) -> list[Row]:
    point = point_of(record) if record.kind == HAE_METRIC else {}
    if record.kind == HAE_METRIC and any(
        name in point for name in ("totalSleep", "sleepStart", "inBedStart")
    ):
        return _summarized_night(record, point, context)
    raw = point.get("value") if record.kind == HAE_METRIC else record.body.get("value")
    stage = SLEEP_STAGES.get(raw) if isinstance(raw, str) else None
    if stage is None and isinstance(raw, str):
        stage = SLEEP_STAGES.get(raw.strip().casefold())
    start, end = interval(record, infer_bucket=False)
    if stage is None or start is None or record.kind != HAE_METRIC and end == start:
        return []
    if end == start and record.kind == HAE_METRIC:
        if record.end is not None or any(name in point for name in HAE_END_FIELDS):
            return []
    start, end = interval(record)
    if start is None:
        return []
    if end is None or end <= start:
        quantity = sleep_seconds(point.get("qty"), record.body.get("units"))
        if quantity is None or quantity <= 0:
            return []
        inferred = round_microseconds(quantity)
        if not inferred:
            return []
        end = start + timedelta(microseconds=inferred)
    seconds = terminating_decimal(Fraction(microseconds(end - start), 1_000_000))
    values: dict[str, Any] = {
        **context.common(detail=stage),
        "start_time": start,
        "end_time": end,
        "duration_seconds": seconds,
        "deep_sleep_seconds": None,
        "light_sleep_seconds": None,
        "rem_sleep_seconds": None,
        "awake_seconds": None,
        "efficiency": None,
    }
    if stage in STAGE_COLUMN:
        values[STAGE_COLUMN[stage]] = seconds
    return [(SleepSession, values)]


def _summarized_night(record: AppleRecord, point: dict[str, Any], context: _Context) -> list[Row]:
    start = parse_apple_date(point.get("sleepStart")) or parse_apple_date(point.get("inBedStart"))
    end = parse_apple_date(point.get("sleepEnd")) or parse_apple_date(point.get("inBedEnd"))
    validate_interval(start, end)
    if start is None or end is None or end == start:
        return []
    units = record.body.get("units")

    @cache
    def stage(name: str) -> SleepPart:
        return sleep_part(point.get(name), units)

    total = night_total(point, units, stage=stage)
    return [
        (
            SleepSession,
            {
                **context.common(detail=NIGHT),
                "start_time": start,
                "end_time": end,
                "duration_seconds": total,
                "deep_sleep_seconds": stage("deep").seconds,
                "light_sleep_seconds": stage("core").seconds,
                "rem_sleep_seconds": stage("rem").seconds,
                "awake_seconds": stage("awake").seconds,
                "efficiency": None,
            },
        )
    ]


_DAILY_QUANTITIES = {
    STEPS: ("steps", Steps, "count"),
    RESTING: ("resting_bpm", RestingHeartRate, "bpm"),
    HRV: ("hrv_ms", HeartRateVariability, "metrics"),
    SPO2: ("spo2", OxygenSaturation, "spo2"),
}


HAE_DAILY_TYPES = tuple(
    prefix + name
    for name, target in TARGETS.items()
    if target in _DAILY_QUANTITIES
    for prefix in ("", HK_QUANTITY, HK_CATEGORY, HK_WORKOUT)
)
HAE_SLEEP_TYPES = tuple(
    prefix + name
    for name, target in TARGETS.items()
    if target == SLEEP
    for prefix in ("", HK_QUANTITY, HK_CATEGORY, HK_WORKOUT)
)


def _quantity_in_target_unit(target: str, value: Decimal, hrv_places: int) -> Decimal | None:
    if target == HRV:
        return shift_quantity(value, hrv_places)
    if target == SPO2:
        return percent(value)
    return value


def _admitted_quantity(target: str, converted: Decimal) -> Decimal | None:
    metric, model, column = _DAILY_QUANTITIES[target]
    if target == HRV:
        sdnn_ms = float(converted)
        prepare_measurements(model, {column: {"sdnn_ms": sdnn_ms}})
        return converted if eligible_daily(metric, number(sdnn_ms)) else None
    values = {column: converted}
    with localcontext(Context()):
        prepare_measurements(model, values)
    if target == STEPS and finite_number(converted) is None:
        return None
    fitted = values[column]
    return fitted if eligible_daily(metric, fitted) else None


def hae_quantity_choice(
    target: str, avg: object, qty: object, unit: object = None, *, reject_overflow: bool = False
) -> tuple[str | None, Decimal | None]:
    """Return the eligible field and target-unit value, or the legacy projection alone."""
    places = millisecond_exponent(unit) if target == HRV else 0
    if places is None:
        raise RejectedRow("projection_unit")
    metric = _DAILY_QUANTITIES[target][0]
    legacy = None
    overflow = False
    for field, raw in (("Avg", avg), ("qty", qty)):
        value = wire_operand(raw)
        if value is OperandIssue.POSITIVE_OVERFLOW:
            overflow = True
            break
        if value is OperandIssue.POSITIVE_UNDERFLOW:
            continue  # Allow the other field without creating a legacy step zero.
        if not isinstance(value, Decimal):
            continue
        if legacy is None:
            legacy = value
        if not eligible_daily(metric, value):
            continue
        converted = _quantity_in_target_unit(target, value, places)
        if converted is None:
            continue
        try:
            admitted = _admitted_quantity(target, converted)
            if admitted is not None:
                return field, admitted
        except RejectedRow:
            # A positive primary rejected by storage keeps its original rejection.
            break
    evidence = _quantity_in_target_unit(target, legacy, places) if legacy is not None else None
    if overflow and evidence is None and reject_overflow:
        raise RejectedRow("projection_range")
    return None, evidence


def export_step_quantity(raw: object) -> tuple[Decimal | None, bool]:
    """Fit the archived quantity and decide day eligibility before storage rounding."""
    return _export_quantity_choice(STEPS, raw, None)


def _export_quantity_choice(target: str, raw: object, unit: object) -> tuple[Decimal | None, bool]:
    """Unreadable input can fall back to a generic row; failed conversion rejects the row."""
    places = millisecond_exponent(unit) if target == HRV else 0
    if places is None:
        raise RejectedRow("projection_unit")
    value = export_quantity_operand(raw)
    if value in (OperandIssue.UNREADABLE, OperandIssue.NONFINITE):
        return None, False
    if not isinstance(value, Decimal):
        raise RejectedRow("projection_range")
    converted = value if value.is_zero() else _quantity_in_target_unit(target, value, places)
    if converted is None:
        raise RejectedRow("unrepresentable_measurement")
    if target == SPO2 and _EXPORT_OXYGEN_ZERO_TIE <= converted < 0:
        return Decimal("-0"), False
    if target != STEPS:
        return converted, False
    values = {"count": value}
    with localcontext(Context()):
        prepare_measurements(Steps, values)
    admitted = eligible_daily("steps", value) and (float(value) != 0 or value.is_zero())
    return values["count"], admitted


def _measurement_value(record: AppleRecord, target: str) -> tuple[Decimal | None, object]:
    if record.kind == HAE_METRIC and target in _DAILY_QUANTITIES:
        point = point_of(record)
        unit = record.body.get("units")
        _, value = hae_quantity_choice(
            target, point.get("Avg"), point.get("qty"), unit, reject_overflow=True
        )
        return value, unit
    if target == STEPS:
        value, _ = export_step_quantity(record.body.get("value"))
        return value, record.body.get("unit")
    if target in (HRV, SPO2):
        unit = record.body.get("unit")
        value, _ = _export_quantity_choice(target, record.body.get("value"), unit)
        return value, unit
    return _value_and_unit(record)


def _measurement_rows(record: AppleRecord, target: str, context: _Context) -> list[Row]:
    value, unit = _measurement_value(record, target)
    start, end = step_interval(record) if target == STEPS else interval(record)
    if record.kind == QUANTITY and target in (STEPS, HRV, SPO2) and value is None:
        return _generic_export_rows(record, context, (start, end), value)
    if value is None or start is None or end is None:
        return []
    common = context.common()
    if target == STEPS:
        return [(Steps, {**common, "start_time": start, "end_time": end, "count": value})]
    if target == DISTANCE:
        meters = convert(value, unit, METERS, default="m")
        if meters is None:
            return []
        return [(Distance, {**common, "start_time": start, "end_time": end, "meters": meters})]
    if target == ENERGY:
        kcal = convert(value, unit, KCAL, default="kcal")
        if kcal is None:
            return []
        return [(EnergyExpenditure, {**common, "start_time": start, "end_time": end, "kcal": kcal})]
    if target == HEART:
        return [(HeartRate, {**common, "timestamp": start, "bpm": value, "motion_context": None})]
    if target == RESTING:
        return [
            (
                RestingHeartRate,
                {**common, "timestamp": start, "bpm": value, "calculation_method": None},
            )
        ]
    if target == HRV:
        return [
            (
                HeartRateVariability,
                {
                    **common,
                    "timestamp": start,
                    "rmssd": None,  # Apple measures SDNN; it is never stored as RMSSD
                    "metrics": {"sdnn_ms": float(value)},
                },
            )
        ]
    if target == SPO2:
        return [(OxygenSaturation, {**common, "timestamp": start, "spo2": value})]
    if target == RESPIRATORY:
        return [
            (
                RespiratoryRate,
                {
                    **common,
                    "timestamp": start,
                    "metric_type": record.type,
                    "breaths_per_minute": value,
                },
            )
        ]
    if target == VO2:
        return [
            (
                Vo2Max,
                {
                    **common,
                    "timestamp": start,
                    "metric_type": record.type,
                    "ml_per_kg_min": value,
                    "fitness_level": None,
                },
            )
        ]
    return _body_rows(record, target, value, unit, start, common)


def _body_rows(
    record: AppleRecord,
    target: str,
    value: Decimal,
    unit: object,
    start: datetime,
    common: dict[str, Any],
) -> list[Row]:
    """The body measurements of ``_measurement_rows`` (weight, temperature)."""
    if target == WEIGHT:
        kilograms = convert(value, unit, KILOGRAMS, default="kg")
        if kilograms is None:
            return []
        return [(Weight, {**common, "timestamp": start, "kilograms": kilograms})]
    if target == TEMPERATURE:
        degrees = celsius(value, unit)
        if degrees is None:
            return []
        return [
            (
                Temperature,
                {
                    **common,
                    "timestamp": start,
                    "metric_type": record.type,
                    "celsius": degrees,
                    "baseline_celsius": None,
                },
            )
        ]
    return []


def scalar_data_type(record_type: str, part: str | None = None) -> str:
    name = record_type if part is None else f"{record_type}:{part}"
    return (SCALAR_PREFIX + name)[:128]


def _scalar(
    context: _Context,
    data_type: str,
    span: tuple[datetime, datetime | None],
    value: Decimal | None,
    unit: object,
    attributes: dict[str, Any],
    *parts: str,
) -> Row:
    start, end = span
    return (
        ScalarMetric,
        {
            **context.common(*parts),
            "data_type": scalar_data_type(data_type),
            "start_time": start,
            "end_time": end,
            "value": value,
            "unit": unit[:64] if isinstance(unit, str) and unit else None,
            "attributes": attributes,
        },
    )


def _plain(values: dict[str, Any], skip: Iterable[str] = ()) -> dict[str, Any]:
    """The text and number fields of a body (no nested values), for ``attributes``."""
    left = set(skip)
    return {
        name: value
        for name, value in values.items()
        if name not in left and isinstance(value, str | int | float) and not isinstance(value, bool)
    }


def _generic_rows(record: AppleRecord, context: _Context) -> list[Row]:
    """``scalar_metrics`` rows of a record no dedicated table takes."""
    start, end = interval(record)
    if record.kind == ACTIVITY_SUMMARY:
        return _activity_summary_rows(record, context)
    if start is None:
        return []
    if record.kind == HAE_METRIC:
        point = point_of(record)
        units = record.body.get("units")
        value = number(point.get("qty"))
        if value is None:
            value = number(point.get("Avg"))
        if value is not None:
            attributes = _plain(point, {"qty", *_POINT_TIME_FIELDS})
            return [_scalar(context, record.type, (start, end), value, units, attributes)]
        rows = []
        for name in sorted(point):
            if name in _POINT_TIME_FIELDS:
                continue
            value = number(point[name])
            if value is None:
                continue
            rows.append(
                _scalar(context, f"{record.type}:{name}", (start, end), value, units, {}, name)
            )
        return rows
    return _generic_export_rows(record, context, (start, end), number(record.body.get("value")))


def _generic_export_rows(
    record: AppleRecord,
    context: _Context,
    span: tuple[datetime | None, datetime | None],
    value: Decimal | None,
) -> list[Row]:
    start, end = span
    if start is None:
        return []
    body = record.body
    metadata = body.get("metadata")
    attributes: dict[str, Any] = {}
    if isinstance(metadata, dict) and metadata:
        attributes["metadata"] = metadata
    raw = body.get("value")
    has_text = isinstance(raw, str) and bool(raw) and not raw.isspace()
    if record.kind == CATEGORY or (value is None and has_text):
        if not has_text:
            return []
        attributes["value"] = raw
        return [_scalar(context, record.type, (start, end), value, body.get("unit"), attributes)]
    if value is None:
        return []
    return [_scalar(context, record.type, (start, end), value, body.get("unit"), attributes)]


def _activity_summary_rows(record: AppleRecord, context: _Context) -> list[Row]:
    body = record.body
    raw_day = body.get("dateComponents")
    try:
        day = date.fromisoformat(raw_day[:10]) if isinstance(raw_day, str) else None
    except ValueError:
        day = None
    if day is None:
        return []
    start, end = civil_bounds(day)
    rows = []
    for name in sorted(body):
        if name == "dateComponents" or name.endswith("Unit"):
            continue
        value = number(body[name])
        if value is None:
            continue
        unit = (
            body.get("activeEnergyBurnedUnit")
            if name.startswith("activeEnergyBurned")
            else ACTIVITY_UNITS.get(name)
        )
        rows.append(_scalar(context, f"{record.type}:{name}", (start, end), value, unit, {}, name))
    return rows


def _first_stat(statistics: object, wanted: Iterable[str]) -> tuple[Decimal | None, object]:
    names = tuple(wanted)
    for item in statistics if isinstance(statistics, list) else ():
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if isinstance(kind, str) and short_type(kind) in names:
            value = number(item.get("sum"))
            if value is not None:
                return value, item.get("unit")
    return None, None


def _quantity(value: object) -> tuple[Decimal | None, object]:
    """A HAE ``{qty, units}`` object, or a list of them (summed when the units agree)."""
    if isinstance(value, dict):
        return number(value.get("qty")), value.get("units")
    if isinstance(value, list):
        context = Context()
        total, units = Decimal(0, context=context), None
        found = False
        for item in value:
            if not isinstance(item, dict):
                continue
            amount = number(item.get("qty"))
            if amount is None:
                continue
            if units is not None and item.get("units") != units:
                return None, None
            units = item.get("units")
            total = context.add(total, amount)
            found = True
        return (total, units) if found else (None, None)
    return number(value), None


def _workout_row(record: AppleRecord, context: _Context) -> list[Row]:
    if record.kind == WORKOUT:
        body = record.body
        start = record.start or parse_apple_date(body.get("startDate"))
        end = record.end or parse_apple_date(body.get("endDate"))
        kind = short_type(body.get("workoutActivityType") or record.type)
        duration = convert(
            number(body.get("duration")), body.get("durationUnit"), SECONDS, default="min"
        )
        calories = convert(
            number(body.get("totalEnergyBurned")),
            body.get("totalEnergyBurnedUnit"),
            KCAL,
            default="kcal",
        )
        if calories is None:
            sum_, unit = _first_stat(body.get("statistics"), ("ActiveEnergyBurned",))
            calories = convert(sum_, unit, KCAL, default="kcal")
        meters = convert(
            number(body.get("totalDistance")), body.get("totalDistanceUnit"), METERS, default="km"
        )
        if meters is None:
            distances = (name for name, target in TARGETS.items() if target == DISTANCE)
            sum_, unit = _first_stat(body.get("statistics"), distances)
            meters = convert(sum_, unit, METERS, default="km")
    else:
        workout = record.body.get("workout")
        workout = workout if isinstance(workout, dict) else {}
        start = record.start or parse_apple_date(workout.get("start"))
        end = record.end or parse_apple_date(workout.get("end"))
        name = workout.get("name")
        kind = name.strip() if isinstance(name, str) and name.strip() else record.type
        duration = number(workout.get("duration"))
        energy = workout.get("activeEnergyBurned")
        if energy is None:
            energy = workout.get("activeEnergy")
        sum_, unit = _quantity(energy)
        calories = convert(sum_, unit, KCAL, default="kcal")
        sum_, unit = _quantity(workout.get("distance"))
        meters = convert(sum_, unit, METERS, default="km")
    validate_interval(start, end)
    if start is None:
        return []
    if end is None or end == start:
        if duration is None or duration.is_signed() or duration.is_zero():
            return []
        end = start + timedelta(seconds=float(duration))
    if duration is None:
        duration = Decimal(str((end - start).total_seconds()), context=Context())
    return [
        (
            ExerciseSession,
            {
                **context.common(),
                "start_time": start,
                "end_time": end,
                "exercise_type": kind[:128] if kind else None,
                "duration_seconds": duration,
                "calories_kcal": calories,
                "distance_meters": meters,
            },
        )
    ]


def candidate_rows(record: AppleRecord) -> list[Row]:
    """The normalized rows of one record (empty when it has none it can give)."""
    context = _Context(record)
    if record.kind in (WORKOUT, HAE_WORKOUT):
        return _workout_row(record, context)
    if record.kind == ACTIVITY_SUMMARY:
        return _activity_summary_rows(record, context)
    target = target_of(record.type)
    if target == SLEEP:
        return _sleep_rows(record, context)
    if target is not None and record.kind in (QUANTITY, HAE_METRIC):
        rows = _measurement_rows(record, target, context)
        if rows or (record.kind == QUANTITY and target in (STEPS, HRV, SPO2)):
            return rows
    if record.kind == RECORD and isinstance(record.body.get("records"), list):
        return []  # a Correlation: its child records are normalized on their own
    return _generic_rows(record, context)
