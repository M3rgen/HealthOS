"""Multiset equivalence against independent pre-fix queries on both SQL backends."""

import json
import random
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from garmin_projection_archive import payload
from garmin_projection_reference import scalar_query, sleep_query, step_query
from sqlalchemy import insert

from app.db.dialect import database
from app.models.garmin import GarminApiResponse, GarminDailyProjection, GarminRawRecord
from app.models.garmin import GarminRecordObservation as Observation
from app.models.health import SleepSession, Steps
from app.services.providers import garmin_daily_values as scalars
from app.services.providers import garmin_sleep_values as sleep
from app.services.providers import garmin_steps as steps
from app.services.providers.garmin_normalize import build_rows

START, SEEN = date(2000, 1, 1), datetime(2026, 1, 1, tzinfo=UTC)
METRICS = ("steps", *scalars.SCALARS, "sleep")


def definition(metric):
    if metric == "sleep":
        return (
            SleepSession,
            SleepSession.duration_seconds,
            "sleep",
            (("sleep", ("sleepTimeSeconds",)),),
        )
    if metric == "steps":
        return Steps, Steps.count, "steps", (("steps", ("totalSteps",)),)
    return scalars.SCALARS[metric]


async def seed_archive(session, metric, days, seed=None):
    """Seed all legacy/publication cases; scale archives have one committed row per day."""
    model, column, prefix, inputs = definition(metric)
    raw_kind, path = inputs[0]
    rng = random.Random(seed)
    raw_rows, normalized, projections, observations = [], [], [], []
    session.add_all(
        GarminApiResponse(
            id=response,
            fetched_at=SEEN,
            kind=raw_kind,
            method="GET",
            path="/synthetic",
            request_sha256="0" * 64,
            status_code=200,
            body=b"[]",
            body_sha256="0" * 64,
            body_size=2,
        )
        for response in (1, 2, 3)
    )
    await session.flush()
    for offset in range(days):
        day = START + timedelta(days=offset)
        case = offset % 14
        if case == 0:  # Empty day.
            continue
        body = payload(raw_kind, path, day, 42)
        built, _ = build_rows({raw_kind: {str(day): body}}, day, day, "Synthetic")
        row = built[model][0]
        row[column.key] = (
            rng.choice((0, 42, Decimal.from_float(-0.0001))) if seed is not None else 42
        )
        row["is_quarantined"] = case == 9
        if case in (12, 13):  # Legacy rows with a foreign prefix or no daily identity.
            row["source_record_id"] = prefix.upper() + ":" + str(day) if case == 12 else None
        normalized.append(row)
        if case == 1:  # Normalized-only archive.
            continue
        ids = [2 * offset + 1, 2 * offset + 2]
        alternate_id = None
        if metric == "hrv_ms" and case in (4, 5, 6):
            alternate_id = 2 * days + offset + 1
            raw_rows.append(
                dict(
                    id=alternate_id,
                    kind="hrv",
                    key=str(day),
                    body={"hrvSummary": {"lastNightAvg": 41}},
                    body_sha256=f"{alternate_id:064x}",
                    first_seen_at=SEEN,
                )
            )
        for version, identifier in enumerate(ids if seed is not None else ids[:1]):
            value = rng.choice((-1, "-1e-10000", "broken", "NaN", None)) if version else 42
            if case == 12 and version:
                value = -1
            changed = payload(raw_kind, path, day, 42)
            target = changed
            for name in path[:-1]:
                target = target[name]
            target[path[-1]] = value
            raw_rows.append(
                dict(
                    id=identifier,
                    kind=raw_kind,
                    key=str(day),
                    body=(False, 0, "")[case - 4]
                    if alternate_id is not None and not version
                    else changed,
                    body_sha256=f"{identifier:064x}",
                    first_seen_at=SEEN,
                )
            )
        if case in (2, 12, 13):  # Legacy max-id fallback.
            continue
        # Equal timestamps: observation id breaks ties; A -> B -> A reuses raw A.
        observed = ids + ids[:1] if seed is not None else ids[:1]
        observations.extend(
            dict(raw_record_id=i, response_id=response, observed_at=SEEN)
            for response, i in enumerate(observed, 1)
        )
        if case == 3:  # Observed legacy without projection evidence.
            continue
        selected = {4: ids[:1], 5: ids, 6: ids + ids[:1]}.get(case, ids[:1])
        for identifier in selected:
            bindings = {} if case == 11 else {raw_kind: identifier}
            if alternate_id is not None:
                bindings["hrv"] = alternate_id
            projections.append(
                dict(
                    source_record_id=row["source_record_id"],
                    raw_record_ids=bindings,
                    normalized_key=None if case == 7 else row["google_data_point_id"],
                )
            )
        if case == 10:  # An old normalized version alongside v2.
            normalized.append(
                {**row, "google_data_point_id": row["google_data_point_id"].removesuffix(":v2")}
            )
    for table, rows in (
        (GarminRawRecord, raw_rows),
        (model, normalized),
        (Observation, observations),
        (GarminDailyProjection, projections),
    ):
        if rows:
            await session.execute(insert(table), rows)


async def query(metric, first, last, reference=False, *, adapter=None):
    if metric == "sleep":
        return (sleep_query if reference else sleep._query)(
            datetime.combine(first, datetime.min.time(), UTC),
            datetime.combine(last, datetime.min.time(), UTC),
            "GARMIN",
        )
    if metric != "steps":
        if reference:
            return scalar_query(metric, first, last, "GARMIN")
        return scalars._query(metric, first, last, "GARMIN", adapter=adapter)
    if reference:
        return step_query(first, last)
    return steps._query(first, last, "GARMIN", traced=False, adapter=adapter or database(None))


def shared_scalar_columns(metric, row):
    if metric == "hrv_ms":
        key, value, primary, root, alternate = row[:5]
        present = root is not None and bool(json.loads(root))
        return key, value, primary, present, alternate
    return tuple(row[:3])


@pytest.mark.parametrize("metric", METRICS)
@pytest.mark.parametrize("seed", (11, 732, 2026))
async def test_rows_match_independent_old_query(sessions, metric, seed):
    async with sessions.begin() as session:
        await seed_archive(session, metric, 72, seed)
    async with sessions() as session:
        for first, last in (
            (date.min, SEEN.date()),
            (START + timedelta(days=40), START + timedelta(days=69)),
        ):
            expected = (await session.execute(await query(metric, first, last, True))).all()
            actual_query = await query(metric, first, last, adapter=database(session))
            actual = (await session.execute(actual_query)).all()
            if metric == "steps":
                actual = [(*row[:3], row[3] is not None) for row in actual]
            elif metric in ("hrv_ms", "spo2"):
                shared = 5 if metric == "hrv_ms" else 3
                assert Counter((row[0], *row[shared:]) for row in actual) == Counter(
                    (row[0], *row[shared:]) for row in expected
                )
                actual = [shared_scalar_columns(metric, row) for row in actual]
                expected = [shared_scalar_columns(metric, row) for row in expected]
            elif metric == "resting_bpm":
                # Keep the entire old projection comparison. The new trailing
                # publication and resolved input IDs are covered by the binding vectors.
                assert all(len(row) == 7 for row in actual)
                actual = [tuple(row[:4]) for row in actual]
                expected = [tuple(row) for row in expected]
            elif metric == "sleep":
                # Preserve the old row and member comparison for resolved and legacy inputs.
                # The independent fixture publishes an empty map for case 11.
                empty_maps = {(START + timedelta(days=i)).isoformat() for i in range(11, 72, 14)}
                expected = [
                    tuple(row)
                    for row in expected
                    if (row[0].source_record_id or "").removeprefix("sleep:") not in empty_maps
                ]
                actual = [
                    (row[0], *source[:2])
                    for row in actual
                    if (source := sleep._sleep_source(row[1:])) is not None
                ]
            # ORM sleep rows stay in the identity map; every other selected field is scalar.
            # A multiset retains missing, extra and duplicated rows without imposing order.
            assert Counter(actual) == Counter(expected)
            assert actual
