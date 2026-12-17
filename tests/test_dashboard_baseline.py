"""The dashboard's baseline response through the API and the archive."""

import json
import subprocess
import sys
from datetime import UTC, date, datetime, time, timedelta
from itertools import permutations
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from derived_records import PHONE, steps, store, summary
from fastapi import FastAPI
from garmin_records import daily_steps, daily_summary, store_page
from garmin_records import sleep as garmin_sleep
from sqlalchemy import func, insert, select
from support.selection_oracle import KeyedOracle

from app.api import dashboard
from app.core.config import Settings, get_settings
from app.core.provider_scope import interpretation_scope
from app.models.derived import DerivedDay
from app.models.health import Steps
from app.models.state import RawHealthData
from app.parsers.common import payload_hash
from app.services.dashboard_views import dashboard_data
from app.services.dashboard_views.selected_read import traced_dashboard_cell
from app.services.interpretation import (
    ArchiveQuery,
    canonical_daily,
    health_interpretation,
    interpretation_inputs,
)
from app.services.providers.garmin_normalize import normalize_window
from app.services.readers import DashboardQuery

DAY = date(2042, 11, 14)
NOW = datetime(2042, 11, 14, 23, tzinfo=UTC)
ZONE = ZoneInfo("Etc/GMT-1")
PATH = "/api/dashboard/baseline"
PARAMS = {"end_date": DAY.isoformat(), "timezone": ZONE.key}


@pytest.fixture
async def baseline_client(sessions, time_machine):
    time_machine.move_to(NOW, tick=False)
    app = FastAPI()
    app.state.settings = Settings(_env_file=None, app_env="test", codex_bridge_token=None)
    app.include_router(dashboard.router)
    app.dependency_overrides[dashboard.baseline_sessions] = lambda: sessions

    async def test_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[dashboard.get_session] = test_session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def seed_google(sessions, prior_days):
    resting = []
    intervals = []
    kind = "daily-resting-heart-rate"
    for offset in range(prior_days, -1, -1):
        day = DAY - timedelta(days=offset)
        start = datetime.combine(day, time.min, ZONE)
        resting.append(summary(kind, str(day), day, beatsPerMinute=57 + offset % 9))
        intervals.append(steps(str(day), 4900 + 43 * offset, start, start + timedelta(days=1)))
    await store(sessions, kind, *resting)
    await store(sessions, "steps", *intervals)


async def read_baseline(client, params=PARAMS):
    response = await client.get(PATH, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def displayed_params(board, *metrics):
    sources = board["days"][0]["sources"]
    return PARAMS | {
        "selection_key": board["selection_key"],
        "displayed_sources": json.dumps(
            {metric: sources[metric]["selected"] for metric in metrics}
        ),
    }


async def test_checked_baseline_preserves_legacy_history_across_source_changes(
    sessions, baseline_client
):
    kind = "daily-resting-heart-rate"
    await store(
        sessions,
        kind,
        *(
            summary(
                kind,
                str(offset),
                DAY - timedelta(days=offset),
                source={"platform": "GARMIN" if offset == 5 else "FITBIT"},
                beatsPerMinute=53 + offset % 7,
            )
            for offset in range(33)
            if offset != 2
        ),
    )
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    plain = await baseline_client.get(PATH, params=PARAMS)
    checked = await baseline_client.get(PATH, params=displayed_params(board, "resting_bpm"))
    assert checked.content == plain.content
    (row,) = checked.json()["rows"]
    assert row["support_days"] == 30 and row["state"] == "available"


async def test_checked_hrv_uses_deep_sleep_history_with_equal_daily_value(
    sessions, baseline_client
):
    kind = "daily-heart-rate-variability"
    await store(
        sessions,
        kind,
        *(
            summary(
                kind,
                str(offset),
                DAY - timedelta(days=offset),
                rmssd=50 if offset == 0 else 76 + offset % 7,
                deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds=(
                    50 if offset == 0 else 32 + offset % 7
                ),
            )
            for offset in range(32)
        ),
    )
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    plain = await baseline_client.get(PATH, params=PARAMS)
    checked = await baseline_client.get(PATH, params=displayed_params(board, "hrv_ms"))
    assert checked.content == plain.content
    assert {row["percentile"] for row in checked.json()["rows"]} == {0, 100}
    index = json.loads(checked.headers["X-HealthOS-Baseline-Rows"])["hrv_ms"]
    winner = checked.json()["rows"][index]
    assert winner["definition"].startswith("deep_sleep_rmssd:")
    assert (winner["value"], winner["statistics"]["median"], winner["percentile"]) == (50, 35, 100)


def test_observation_identity_distinguishes_decoded_fields_and_metrics():
    from app.core.plugin_evidence_codec import evidence_for
    from app.services.readers import displayed_observation

    members = ("raw.google.a." + "a" * 64, "raw.google.b." + "b" * 64)
    cell = {
        "selected": {"source": "FITBIT", "provider": "GOOGLE"},
        "value": 50,
        "method_version": "google/hrv_ms/rmssd/1",
        "evidence": {"digest": evidence_for(members).digest},
    }
    identity = displayed_observation(DAY, ZONE.key, "hrv_ms", cell)
    other_field = cell | {"method_version": "google/hrv_ms/deepSleepRMSSD/1"}
    assert displayed_observation(DAY, ZONE.key, "hrv_ms", other_field) != identity
    assert displayed_observation(DAY, ZONE.key, "resting_bpm", cell) != identity
    assert displayed_observation(DAY + timedelta(days=1), ZONE.key, "hrv_ms", cell) != identity
    assert displayed_observation(DAY, "UTC", "hrv_ms", cell) != identity
    assert displayed_observation(DAY, ZONE.key, "hrv_ms", cell | {"value": 50.0}) == identity
    same_evidence = {"digest": evidence_for((*reversed(members), members[0])).digest}
    assert (
        displayed_observation(DAY, ZONE.key, "hrv_ms", cell | {"evidence": same_evidence})
        == identity
    )


async def test_repaired_projection_changes_observation_id_without_changing_digest(
    sessions, baseline_client
):
    from sqlalchemy import update

    from app.models.health import Steps

    oldest = DAY - timedelta(days=31)
    await store_page(
        sessions,
        "steps",
        [
            daily_steps(DAY - timedelta(days=i), steps=913 if not i else 825 + i % 11)
            for i in range(32)
        ],
        NOW,
    )
    async with sessions.begin() as session:
        await normalize_window(session, oldest, DAY)
        await session.execute(
            update(Steps)
            .where(Steps.provider == "GARMIN", Steps.source_record_id == f"steps:{DAY}")
            .values(count=731)
        )
    before = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    params = displayed_params(before, "steps")
    initial = await read_baseline(baseline_client, params)
    assert [(row["value"], row["percentile"]) for row in initial["rows"]] == [(731, 0)]
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    after = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    assert after["days"][0]["steps"] == 913
    old_source = before["days"][0]["sources"]["steps"]["selected"]
    new_source = after["days"][0]["sources"]["steps"]["selected"]
    assert old_source["evidence_digest"] == new_source["evidence_digest"]
    stale = await read_baseline(baseline_client, params)
    assert stale["rows"] == []
    assert stale["not_comparable"] == {"steps": "displayed_selection_changed"}
    assert old_source["observation_id"] != new_source["observation_id"]


async def test_matching_multimethod_spo2_keeps_legacy_response_bytes(sessions, baseline_client):
    kind = "daily-oxygen-saturation"
    await store(
        sessions,
        kind,
        *(
            summary(
                kind,
                method + str(offset),
                DAY - timedelta(days=offset),
                averagePercentage=value - offset % 2,
                measurementMethod=method,
            )
            for offset in (3, 1, 0)
            for method, value in (("A", 94), ("B", 96))
        ),
    )
    await store(sessions, "steps", steps("morning", 101, datetime.combine(DAY, time(10), ZONE)))
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    plain = await baseline_client.get(PATH, params=PARAMS)
    checked = await baseline_client.get(PATH, params=displayed_params(board, "spo2", "steps"))
    assert {row["value"] for row in plain.json()["rows"]} == {94, 96, 101}
    assert checked.content == plain.content
    index = json.loads(checked.headers["X-HealthOS-Baseline-Rows"])["spo2"]
    assert checked.json()["rows"][index]["value"] == board["days"][0]["spo2"] == 96


@pytest.mark.parametrize("current_spo2", [-1, 96])
async def test_checked_board_only_returns_claimed_metrics(sessions, baseline_client, current_spo2):
    kind = "daily-oxygen-saturation"
    await store(
        sessions,
        kind,
        *(
            summary(
                kind,
                str(i),
                DAY - timedelta(days=i),
                averagePercentage=94 if i else current_spo2,
            )
            for i in range(32)
        ),
    )
    await store(sessions, "steps", steps("morning", 101, datetime.combine(DAY, time(10), ZONE)))
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    plain = await baseline_client.get(PATH, params=PARAMS)
    assert [(row["metric"], row["value"]) for row in plain.json()["rows"]] == [
        ("spo2", None if current_spo2 < 0 else current_spo2),
        ("steps", 101),
    ]
    checked = await baseline_client.get(PATH, params=displayed_params(board, "steps"))
    assert checked.json()["basis"] == "streams"
    assert checked.json()["not_comparable"] == {}
    assert checked.json()["rows"] == plain.json()["rows"][1:]
    assert json.loads(checked.headers["X-HealthOS-Baseline-Rows"]) == {"steps": 0}


@pytest.mark.parametrize("board_kind", ["spo2", "equal_hrv", "losing_google", "null", "two_direct"])
async def test_full_mixed_board_keeps_every_plain_row(sessions, baseline_client, board_kind):
    kind = "daily-oxygen-saturation"
    await store(
        sessions,
        kind,
        *(
            summary(
                kind,
                method + str(offset),
                DAY - timedelta(days=offset),
                averagePercentage=value - offset % 2,
                measurementMethod=method,
            )
            for offset in (3, 1, 0)
            for method, value in (("A", 94), ("B", 96))
        ),
    )
    claims = ["spo2", "steps"]
    expected_legacy = {"spo2": ("value", 96)}
    if board_kind == "equal_hrv":
        kind = "daily-heart-rate-variability"
        await store(
            sessions,
            kind,
            summary(
                kind,
                "equal",
                DAY,
                rmssd=50,
                deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds=50,
            ),
        )
        claims.append("hrv_ms")
        expected_legacy["hrv_ms"] = ("definition", "deep_sleep_rmssd")
    elif board_kind == "losing_google":
        baseline_client._transport.app.state.settings.source_precedence_health = "GARMIN,FITBIT"
        kind = "daily-resting-heart-rate"
        await store(sessions, kind, summary(kind, "loser", DAY, beatsPerMinute=61))
        await store_page(sessions, "daily-summaries", [daily_summary(DAY, resting=71)], NOW)
        claims.append("resting_bpm")
    elif board_kind == "null":
        kind = "daily-resting-heart-rate"
        await store(sessions, kind, summary(kind, "invalid", DAY, beatsPerMinute=-1))
    elif board_kind == "two_direct":
        await store_page(sessions, "daily-summaries", [daily_summary(DAY, resting=71)], NOW)
        claims.append("resting_bpm")
    await store_page(sessions, "steps", [daily_steps(DAY, steps=731)], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    plain = (await read_baseline(baseline_client))["rows"]
    if board_kind == "null":
        assert any(row["metric"] == "resting_bpm" and row["value"] is None for row in plain)
    if board_kind == "losing_google":
        assert board["days"][0]["sources"]["resting_bpm"]["selected"]["provider"] == "GARMIN"
        assert any(row["metric"] == "resting_bpm" and row["value"] == 61 for row in plain)
    named_legacy = [row for row in plain if row["metric"] in claims]
    for order in permutations(claims):
        response = await baseline_client.get(PATH, params=displayed_params(board, *order))
        checked = response.json()
        assert checked["not_comparable"] == {}
        assert json.dumps(checked["rows"][: len(named_legacy)]) == json.dumps(named_legacy)
        indices = json.loads(response.headers["X-HealthOS-Baseline-Rows"])
        assert indices.keys() == set(claims)
        for metric, index in indices.items():
            row = checked["rows"][index]
            assert row["metric"] == metric
            if metric in expected_legacy:
                field, match = expected_legacy[metric]
                assert index < len(named_legacy)
                assert (
                    row[field].split(":")[0] == match
                    if field == "definition"
                    else row[field] == match
                )
            else:
                assert index >= len(named_legacy)
                assert row["provider"] == "GARMIN" and row["value"] == board["days"][0][metric]


async def test_direct_provider_band_is_its_own_history(sessions, baseline_client):
    from app.services.umay.codex_health import read_health

    settings = baseline_client._transport.app.state.settings
    settings.source_precedence_health = "FITBIT,GARMIN"
    kind = "daily-resting-heart-rate"
    await store(
        sessions,
        kind,
        *(
            summary(kind, str(i), DAY - timedelta(days=i), beatsPerMinute=60 + i % 5)
            for i in range(1, 32)
        ),
    )
    days = [DAY - timedelta(days=i) for i in range(32)]
    await store_page(
        sessions,
        "daily-summaries",
        [daily_summary(day, resting=71 + i % 9) for i, day in enumerate(days)],
        NOW,
    )
    async with sessions.begin() as session:
        await normalize_window(session, days[-1], DAY)
    board = (await baseline_client.get("/api/dashboard", params=PARAMS | {"days": 2})).json()
    metric = "resting_bpm"
    assert board["days"][1]["sources"][metric]["selected"]["source"] == "FITBIT"
    shown = board["days"][0]["sources"][metric]["selected"]
    assert shown["source"] == shown["provider"] == "GARMIN"
    response = await baseline_client.get(PATH, params=displayed_params(board, metric))
    checked = response.json()
    index = json.loads(response.headers["X-HealthOS-Baseline-Rows"])[metric]
    row = checked["rows"][index]
    assert (row["state"], row["support_days"]) == ("available", 31)
    streams = await read_health(
        sessions,
        PARAMS
        | {"action": "baseline", "basis": "streams", "start_date": str(DAY), "metric": metric},
        settings=settings,
    )
    (direct,) = (item for item in streams["summaries"] if item.get("provider") == "GARMIN")
    for key in ("support_days", "statistics", "percentile"):
        assert row[key] == direct[key]
    # P07/P08 (D3-A): Umay receives the keyed tag of the dashboard's plain digest.
    assert KeyedOracle(settings).digest(row["evidence_digest"]) == direct["evidence_digest"]
    assert row["evidence_digest"] == shown["evidence_digest"]
    assert checked["basis"] == "streams"


async def test_mismatched_claim_removes_only_its_metric(sessions, baseline_client):
    await seed_google(sessions, 31)
    kind = "daily-oxygen-saturation"
    await store(sessions, kind, summary(kind, "unclaimed", DAY, averagePercentage=96))
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    plain = await baseline_client.get(PATH, params=PARAMS)
    full = await baseline_client.get(
        PATH, params=displayed_params(board, "steps", "resting_bpm", "spo2")
    )
    assert full.content == plain.content
    assert all(row["support_days"] == 31 for row in full.json()["rows"] if row["metric"] != "spo2")
    claims = json.loads(displayed_params(board, "steps", "resting_bpm")["displayed_sources"])
    claims["steps"]["observation_id"] = "0" * 64
    response = await baseline_client.get(
        PATH, params=displayed_params(board, "steps") | {"displayed_sources": json.dumps(claims)}
    )
    assert response.json()["not_comparable"] == {"steps": "displayed_selection_changed"}
    # A checked answer covers the metrics the request names: SpO2 was not claimed, so its row is
    # not loaded; the mismatched steps claim removes only the steps rows.
    assert response.json()["rows"] == [
        row for row in plain.json()["rows"] if row["metric"] == "resting_bpm"
    ]
    assert json.loads(response.headers["X-HealthOS-Baseline-Rows"]) == {"resting_bpm": 0}


@pytest.mark.parametrize("provider", ["GARMIN", "GOOGLE"])
async def test_checked_band_omits_a_metric_with_budget_cut_history(
    sessions, baseline_client, provider
):
    days = [DAY - timedelta(days=i) for i in range(50)]
    resting = [65, *([76] * 31), *([49] * 18)]
    if provider == "GARMIN":
        await store_page(
            sessions,
            "daily-summaries",
            [
                daily_summary(day, resting=value) | {"pad": "x" * 241_000}
                for day, value in zip(days, resting, strict=True)
            ],
            NOW,
        )
    else:
        kind = "daily-resting-heart-rate"
        await store(
            sessions,
            kind,
            *(
                summary(kind, str(day), day, beatsPerMinute=value) | {"pad": "x" * 241_000}
                for day, value in zip(days, resting, strict=True)
            ),
        )
    await store_page(
        sessions,
        "steps",
        [daily_steps(day, steps=960 + i) | {"pad": "x" * 128_000} for i, day in enumerate(days)],
        NOW,
    )
    async with sessions.begin() as session:
        await normalize_window(session, days[-1], DAY)
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    metric = "resting_bpm"
    alone = await read_baseline(baseline_client, displayed_params(board, metric))
    (band,) = alone["rows"]
    assert band["support_days"] == 49 and band["percentile"] == pytest.approx(36.73, abs=0.01)
    response = await baseline_client.get(PATH, params=displayed_params(board, "steps", metric))
    together = response.json()
    assert together["not_comparable"] == {metric: "input_budget_exceeded"}
    assert [(row["metric"], row["support_days"]) for row in together["rows"]] == [("steps", 49)]
    assert json.loads(response.headers["X-HealthOS-Baseline-Rows"]) == {"steps": 0}


async def test_checked_garmin_band_omits_budget_cut_google_resting_history(
    sessions, baseline_client
):
    baseline_client._transport.app.state.settings = Settings(
        _env_file=None, app_env="test", source_precedence_health="GARMIN,FITBIT"
    )
    days = [DAY - timedelta(days=i) for i in range(50)]
    kind = "daily-resting-heart-rate"
    await store(
        sessions,
        kind,
        *(
            summary(kind, str(day), day, beatsPerMinute=73 + i % 5) | {"pad": "x" * 241_000}
            for i, day in enumerate(days)
        ),
    )
    await store_page(
        sessions,
        "daily-summaries",
        [daily_summary(day, resting=63 + i % 7) for i, day in enumerate(days)],
        NOW,
    )
    await store_page(
        sessions,
        "steps",
        [daily_steps(day, steps=741 + i) | {"pad": "x" * 128_000} for i, day in enumerate(days)],
        NOW,
    )
    async with sessions.begin() as session:
        await normalize_window(session, days[-1], DAY)
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    assert board["days"][0]["sources"]["resting_bpm"]["selected"]["provider"] == "GARMIN"
    alone = await read_baseline(baseline_client, displayed_params(board, "resting_bpm"))
    (garmin,) = [row for row in alone["rows"] if row.get("provider") == "GARMIN"]
    assert garmin["support_days"] == 49
    response = await baseline_client.get(
        PATH, params=displayed_params(board, "steps", "resting_bpm")
    )
    checked = response.json()
    assert checked["not_comparable"] == {}
    assert checked["rows"][0] == garmin
    assert [row["metric"] for row in checked["rows"]] == ["resting_bpm", "steps"]
    assert json.loads(response.headers["X-HealthOS-Baseline-Rows"]) == {
        "resting_bpm": 0,
        "steps": 1,
    }


# 34,200 one-minute step intervals: about 11 s on the test engine; on PostgreSQL about 40 s, 100 s
# with coverage, and more than 300 s in a hosted CI shard that shares four cores.
@pytest.mark.timeout(600)
async def test_checked_garmin_steps_band_survives_dense_google_history(sessions, baseline_client):
    baseline_client._transport.app.state.settings = Settings(
        _env_file=None,
        app_env="test",
        source_precedence_activity="GARMIN,FITBIT",
        source_precedence_health="GARMIN,FITBIT",
    )
    days = [DAY - timedelta(days=i) for i in range(57)]
    await store_page(
        sessions, "steps", [daily_steps(day, steps=7200 + i % 9) for i, day in enumerate(days)], NOW
    )
    async with sessions.begin() as session:
        await normalize_window(session, days[-1], DAY)
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    params = displayed_params(board, "steps")
    assert board["days"][0]["sources"]["steps"]["selected"]["provider"] == "GARMIN"
    direct = await read_baseline(baseline_client, params)
    assert direct["rows"][0]["support_days"] == 56

    source = {
        "platform": "FITBIT",
        "recordingMethod": "PASSIVELY_MEASURED",
        "device": {
            "displayName": "Synthetic activity tracker",
            "manufacturer": "Example Instruments",
            "formFactor": "WATCH",
            "model": "Reference activity tracker",
        },
        "application": {
            "packageName": "org.example.synthetic.activity",
            "displayName": "Synthetic wearable companion",
        },
    }
    for offset, day in enumerate(days):
        instant = datetime.combine(day, time(hour=6), UTC)
        raw, normalized = [], []
        for i in range(600):
            start = instant + timedelta(minutes=i)
            end = start + timedelta(minutes=1)
            count = 8 + i % 8
            record = steps(f"{day}-{i}", count, start, end, source)
            record["steps"]["interval"].update(startTimeOffset="+00:00", endTimeOffset="+00:00")
            sample = UUID(int=offset * 1000 + i)
            identity = f"users/{UUID(int=314)}/dataTypes/steps/dataPoints/{sample}"
            record["name"] = identity
            raw.append(
                dict(
                    id=uuid4(),
                    data_type="steps",
                    google_data_point_id=identity,
                    raw_json=record,
                    source_start_time=start,
                    source_end_time=end,
                    payload_hash=payload_hash(record),
                    first_seen_at=NOW,
                    last_seen_at=NOW,
                )
            )
            normalized.append(
                dict(
                    id=uuid4(),
                    google_data_point_id=identity,
                    start_time=start,
                    end_time=end,
                    count=count,
                )
            )
        async with sessions.begin() as session:
            await session.execute(insert(RawHealthData.__table__), raw)
            await session.execute(insert(Steps.__table__), normalized)
        # Invalidate the cached step projection through the regular ingest path.
        await store(sessions, "steps", steps(str(day), 3, end, end + timedelta(minutes=1)))

    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    assert displayed_params(board, "steps") == params
    response = await baseline_client.get(PATH, params=params)
    assert response.status_code == 200
    assert response.json() == direct
    assert json.loads(response.headers["X-HealthOS-Baseline-Rows"]) == {"steps": 0}


async def test_older_overbudget_steps_preserve_the_independent_heart_rate_band(
    sessions, baseline_client
):
    from app.services.umay.codex_health import read_health

    kind = "daily-resting-heart-rate"
    await store(
        sessions,
        kind,
        *(
            summary(kind, str(i), DAY - timedelta(days=i), beatsPerMinute=52 + i % 6)
            for i in range(32)
        ),
    )
    oldest = DAY - timedelta(days=10)
    await store_page(
        sessions,
        "steps",
        [
            daily_steps(day, steps=7100) | {"fixture_padding": "x" * (9 * 1024 * 1024)}
            for day in (oldest, DAY - timedelta(days=5))
        ],
        NOW,
    )
    async with sessions.begin() as session:
        await normalize_window(session, oldest, DAY)
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    assert board["days"][0]["steps"] is None
    checked = await read_baseline(baseline_client, displayed_params(board, "resting_bpm"))
    assert [(row["value"], row["support_days"]) for row in checked["rows"]] == [(52, 31)]
    args = {"action": "baseline", "start_date": str(DAY), "metric": "resting_bpm", **PARAMS}
    for basis in ("selected", "streams"):
        result = await read_health(sessions, args | {"basis": basis})
        assert [(row["value"], row["support_days"]) for row in result["summaries"]] == [(52, 31)]

    await store_page(sessions, "steps", [daily_steps(DAY, steps=913)], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    checked = await read_baseline(baseline_client, displayed_params(board, "resting_bpm", "steps"))
    assert checked["not_comparable"] == {"steps": "input_budget_exceeded"}
    assert [(row["metric"], row["support_days"]) for row in checked["rows"]] == [
        ("resting_bpm", 31),
    ]
    selected = await read_health(
        sessions, args | {"basis": "selected", "start_date": str(oldest), "metric": "steps"}
    )
    assert selected["code"] == "input_budget_exceeded"
    assert "summaries" not in selected
    assert selected["selected_interpretation"]["cells"] == [
        {
            "date": str(oldest + timedelta(days=offset)),
            "metric": "steps",
            "missing_reason": "input_budget_exceeded",
        }
        for offset in range((DAY - oldest).days + 1)
    ]


@pytest.mark.parametrize("replacement", [53, 92])
async def test_same_provider_correction_invalidates_shown_evidence(
    sessions, baseline_client, replacement
):
    kind = "daily-resting-heart-rate"
    await store(sessions, kind, summary(kind, "original", DAY, beatsPerMinute=53))
    before = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    await store(sessions, kind, summary(kind, "replacement", DAY, beatsPerMinute=replacement))
    after = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    assert before["days"][0]["resting_bpm"] == 53
    assert after["days"][0]["resting_bpm"] == replacement
    before_source = before["days"][0]["sources"]["resting_bpm"]["selected"]
    after_source = after["days"][0]["sources"]["resting_bpm"]["selected"]
    assert (before_source["source"], before_source["provider"]) == (
        after_source["source"],
        after_source["provider"],
    )
    assert before_source["evidence_digest"] != after_source["evidence_digest"]
    stale = await read_baseline(baseline_client, displayed_params(before, "resting_bpm"))
    assert stale["rows"] == []
    assert stale["not_comparable"] == {"resting_bpm": "displayed_selection_changed"}


async def test_dense_steps_do_not_break_heart_rate_or_lose_the_winning_step_members(
    sessions, baseline_client
):
    from app.services.umay.codex_health import read_health

    await seed_google(sessions, 31)
    start = datetime.combine(DAY, time.min, ZONE)
    await store(
        sessions,
        "steps",
        *(
            steps(
                f"dense-{index}",
                9,
                start + timedelta(minutes=10 * index),
                start + timedelta(minutes=10 * (index + 1)),
            )
            for index in range(144)
        ),
        steps("phone", 3, start, start + timedelta(minutes=10), PHONE),
    )
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    answer = await read_baseline(baseline_client, displayed_params(board, "resting_bpm"))
    (row,) = answer["rows"]
    assert row["support_days"] == 31 and row["state"] == "available"
    args = {"action": "baseline", "start_date": str(DAY), "basis": "selected", **PARAMS}
    for metric in ("steps", "resting_bpm"):
        selected = await read_health(sessions, args | {"metric": metric})
        (row,) = selected["summaries"]
        assert row["value"] == board["days"][0][metric]
        plain = board["days"][0]["sources"][metric]["selected"]["evidence_digest"]
        assert KeyedOracle(get_settings()).digest(plain) == row["evidence_digest"]


async def test_endpoint_works_with_umay_disabled(sessions, baseline_client, monkeypatch):
    await seed_google(sessions, 40)
    blocked = AsyncMock(side_effect=AssertionError("Dashboard called Umay or interpret"))
    monkeypatch.setattr("app.services.umay.codex_health.read_health", blocked)
    monkeypatch.setattr(health_interpretation, "interpret", blocked)

    answer = await read_baseline(baseline_client)
    assert answer["state"] == "ready"
    resting = next(item for item in answer["rows"] if item["metric"] == "resting_bpm")
    assert resting["state"] == "available"
    assert resting["eligible"]
    assert resting["percentile"] is not None
    blocked.assert_not_called()


def test_baseline_path_imports_no_umay():
    script = """
import importlib
import sys
importlib.import_module('app.services.interpretation.dashboard_baseline')
assert not any(name.startswith('app.services.umay.') for name in sys.modules)
assert 'app.services.dashboard_views.dashboard' not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parents[1],
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def test_numbers_equal_the_interpretation_baseline(sessions, baseline_client):
    await seed_google(sessions, 40)
    kind = "daily-oxygen-saturation"
    await store(
        sessions,
        kind,
        summary(kind, "missing", DAY, averagePercentage=None),
        *(
            summary(kind, str(i), DAY - timedelta(days=i), averagePercentage=94 + i % 5)
            for i in range(1, 41)
        ),
    )
    answer = await read_baseline(baseline_client)
    query = ArchiveQuery(action="baseline", start_date=DAY, end_date=DAY, timezone=ZONE.key)
    async with sessions() as session:
        interpretation = await health_interpretation.interpret(session, query)
    assert len(answer["rows"]) == len(interpretation["summaries"]) == 3
    omitted = {"evidence", "comparison_dates", "kind", "reference_method", "cold_start_support"}
    for row, summary_row in zip(answer["rows"], interpretation["summaries"], strict=True):
        assert {key: value for key, value in row.items() if key != "state"} == {
            key: value for key, value in summary_row.items() if key not in omitted
        }
    spo2 = next(item for item in answer["rows"] if item["metric"] == "spo2")
    assert spo2["state"] == "available" and not spo2["eligible"]
    assert spo2["value"] is spo2["percentile"] is spo2["robust_z"] is None
    assert "evaluated_value_unavailable" in spo2["reason_codes"]


@pytest.mark.parametrize("days", [20, 6])
async def test_below_minimum_support_reports_counts(sessions, baseline_client, days):
    await seed_google(sessions, days)
    answer = await read_baseline(baseline_client)
    assert answer["required_days"] == 28
    assert answer["rows"]
    for row in answer["rows"]:
        assert row["state"] == "insufficient"
        assert row["support_days"] == days
        assert not row["eligible"]
        if days == 6:
            assert "cold_start" in row["reason_codes"]


async def test_garmin_only_days_join_the_source_checked_band(sessions, baseline_client):
    days = [DAY - timedelta(days=offset) for offset in range(40, -1, -1)]
    await store_page(sessions, "steps", [daily_steps(day, steps=731) for day in days], NOW)
    await store_page(sessions, "daily-summaries", [daily_summary(day) for day in days], NOW)
    sleeps = []
    for day in days:
        end = datetime.combine(day, time(9), ZONE)
        start = end - timedelta(hours=8)
        sleeps.append(
            garmin_sleep(day)
            | {
                "sleepStartTimestampGMT": int(start.timestamp() * 1000),
                "sleepEndTimestampGMT": int(end.timestamp() * 1000),
            }
        )
    await store_page(sessions, "sleep", sleeps, NOW)
    async with sessions.begin() as session:
        await normalize_window(session, days[0], DAY)

    answer = await read_baseline(baseline_client)
    assert answer["rows"] == []
    assert answer["provider_scope"] == interpretation_scope("baseline").model_dump(mode="json")
    (part,) = answer["provider_scope"]["parts"]
    assert part["surface"] == "interpretation_daily"
    assert {"provider": "garmin", "reason": "not_read_by_surface"} in part["excluded"]

    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    sources = board["days"][0]["sources"]
    displayed = {metric: sources[metric]["selected"] for metric in ("steps", "sleep_seconds")}
    assert all(winner["source"] == winner["provider"] == "GARMIN" for winner in displayed.values())
    params = PARAMS | {
        "selection_key": board["selection_key"],
        "displayed_sources": json.dumps(displayed),
    }
    checked = await read_baseline(baseline_client, params)
    assert checked["basis"] == "streams"
    assert checked["not_comparable"] == {}
    assert {row["metric"] for row in checked["rows"]} == {"steps", "sleep_seconds"}
    assert all(row["provider"] == "GARMIN" for row in checked["rows"])
    steps_band = next(row for row in checked["rows"] if row["metric"] == "steps")
    assert steps_band["state"] == "available" and steps_band["support_days"] == 40
    displayed["steps"] = {"source": "GARMIN", "provider": "GOOGLE"}
    relay = await read_baseline(
        baseline_client, params | {"displayed_sources": json.dumps(displayed)}
    )
    assert relay["not_comparable"] == {"steps": "displayed_selection_changed"}
    assert [row["metric"] for row in relay["rows"]] == ["sleep_seconds"]


async def test_card_and_baseline_match_winner_and_digest(sessions, baseline_client):
    await seed_google(sessions, 30)
    args = {"action": "baseline", "start_date": str(DAY), **PARAMS}
    from app.services.umay.codex_health import read_health

    result = await read_health(sessions, args)
    selection = result["selected_interpretation"]
    cell = next(cell for cell in selection["cells"] if cell["metric"] == "steps")
    board = await baseline_client.get("/api/dashboard", params=PARAMS)
    assert board.status_code == 200
    shown = board.json()
    assert shown["selection_key"] == selection["selection_key"]
    assert shown["days"][0]["steps"] == cell["value"]
    assert shown["days"][0]["sources"]["steps"]["source"] == cell["selected"]["source"]
    displayed = shown["days"][0]["sources"]["steps"]["selected"]
    assert len(displayed["observation_id"]) == 64
    assert {
        k: v for k, v in displayed.items() if k not in {"observation_id", "evidence_digest"}
    } == cell["selected"]
    assert (
        KeyedOracle(get_settings()).digest(displayed["evidence_digest"]) == cell["evidence_digest"]
    )
    params = PARAMS | {
        "selection_key": shown["selection_key"],
        "displayed_sources": json.dumps({"steps": displayed}),
    }
    band = await read_baseline(baseline_client, params)
    (row,) = band["rows"]
    assert row["state"] == "available"
    assert row["value"] == cell["value"]
    plain = await read_baseline(baseline_client)
    assert row == next(item for item in plain["rows"] if item["metric"] == "steps")
    async with sessions() as session:
        traced = await traced_dashboard_cell(
            session, DashboardQuery(DAY, 7, ZONE.key), DAY, "steps"
        )
    assert traced.evidence and traced.evidence.digest == displayed["evidence_digest"]
    assert traced.selected and {k: v for k, v in displayed.items() if k != "observation_id"} == {
        "source": traced.selected.source,
        "provider": traced.selected.provider,
        "evidence_digest": traced.evidence.digest,
    }
    stale = await read_baseline(baseline_client, params | {"selection_key": "0" * 16})
    assert stale["rows"] == [] and stale["not_comparable"] == {
        "steps": "displayed_selection_changed"
    }


async def test_baseline_plugin_winner_reports_unavailable(sessions, baseline_client, monkeypatch):
    from test_provider_scope import enable_plugin

    await store(sessions, "steps", steps("prior", start=NOW - timedelta(days=1, hours=12)))
    enable_plugin(monkeypatch)
    board = (await baseline_client.get("/api/dashboard", params=PARAMS)).json()
    assert board["days"][0]["steps"] == 913
    answer = await read_baseline(
        baseline_client,
        PARAMS
        | {
            "selection_key": board["selection_key"],
            "displayed_sources": json.dumps(
                {"steps": board["days"][0]["sources"]["steps"]["selected"]}
            ),
        },
    )
    assert answer["rows"] == []
    assert answer["not_comparable"] == {"steps": "plugin_reader_not_cached"}


@pytest.mark.parametrize("fallback", [False, True])
async def test_default_interpretations_never_report_a_cached_runner_up_as_selected(
    sessions, baseline_client, monkeypatch, fallback
):
    from test_provider_scope import enable_plugin

    from app.services.umay.codex_health import read_health

    settings = Settings(
        _env_file=None, app_env="test", source_precedence_health="EXAMPLE_SENSOR,FITBIT"
    )
    if fallback:
        await store(sessions, "steps", steps("band", 73, datetime.combine(DAY, time(10), ZONE)))
    enable_plugin(monkeypatch)
    async with sessions() as session:
        board = await dashboard_data(
            session, settings=settings, query=DashboardQuery(DAY, 1, ZONE.key)
        )
    assert board["days"][0]["steps"] == 913
    for action in ("baseline", "analyze", "relationship"):
        args = {"action": action, "start_date": str(DAY), "metric": "steps", **PARAMS}
        if action == "relationship":
            args["other_metric"] = "steps"
        result = await read_health(sessions, args, settings=settings)
        assert result["selected_interpretation"]["cells"] == [
            {
                "date": str(DAY),
                "metric": "steps",
                "missing_reason": "plugin_reader_not_cached",
            }
        ]
        assert bool(result["summaries"]) == fallback


@pytest.mark.parametrize("garmin_first", [False, True])
async def test_default_interpretation_keeps_the_dashboard_winner_when_a_provider_is_refused(
    sessions, baseline_client, monkeypatch, garmin_first
):
    from app.services.umay.codex_health import read_health

    monkeypatch.setattr(canonical_daily, "MAX_INPUT_BYTES", 1024)
    settings = Settings(
        _env_file=None,
        app_env="test",
        source_precedence_health="GARMIN,FITBIT" if garmin_first else "FITBIT,GARMIN",
    )
    kind = "daily-resting-heart-rate"
    await store(sessions, kind, summary(kind, "fallback", DAY, beatsPerMinute=72))
    await store_page(
        sessions,
        "daily-summaries",
        [
            daily_summary(DAY, resting=51) | {"padding": "x" * 2048},
        ],
        NOW,
    )
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
        board = await dashboard_data(
            session, settings=settings, query=DashboardQuery(DAY, 1, ZONE.key)
        )
    assert board["days"][0]["resting_bpm"] == (51 if garmin_first else 72)
    args = {"action": "baseline", "start_date": str(DAY), "metric": "resting_bpm", **PARAMS}
    result = await read_health(sessions, args, settings=settings)
    assert [row["value"] for row in result["summaries"]] == [72]
    (cell,) = result["selected_interpretation"]["cells"]
    if garmin_first:
        assert cell == {
            "date": str(DAY),
            "metric": "resting_bpm",
            "missing_reason": "input_budget_exceeded",
        }
    else:
        assert cell["selected"] == {"source": "FITBIT", "provider": "GOOGLE"}
        assert cell["value"] == 72


async def test_shown_day_today_has_a_band_but_no_deviation(sessions, baseline_client, time_machine):
    time_machine.move_to(datetime.combine(DAY, time(12), ZONE), tick=False)
    await seed_google(sessions, 40)
    answer = await read_baseline(baseline_client, {"timezone": ZONE.key})
    assert answer["date"] == DAY.isoformat()
    assert answer["rows"]
    for row in answer["rows"]:
        assert row["state"] == "available"
        assert not row["eligible"]
        assert row["percentile"] is row["robust_z"] is None
        assert "partial_day" in row["reason_codes"]


async def test_budget_refusal_is_an_explicit_answer(sessions, baseline_client, monkeypatch):
    await seed_google(sessions, 1)
    monkeypatch.setattr(interpretation_inputs, "MAX_INPUT_RECORDS", 0)
    answer = await read_baseline(baseline_client)
    assert answer["state"] == "refused"
    assert answer["refusal"] == "input_budget_exceeded"
    assert answer["rows"] == []


async def test_answer_has_no_evidence_and_stays_small(sessions, baseline_client):
    await seed_google(sessions, 40)
    response = await baseline_client.get(PATH, params=PARAMS)
    assert response.status_code == 200, response.text
    assert response.json()["rows"]
    assert b'"evidence"' not in response.content
    assert b'"comparison_dates"' not in response.content
    assert len(response.content) <= 16 * 1024


async def test_warm_call_builds_nothing(sessions, baseline_client):
    await seed_google(sessions, 2)
    answer = await read_baseline(baseline_client)
    builds = select(func.sum(DerivedDay.build_count))
    async with sessions() as session:
        count = await session.scalar(builds)
    assert count == 57
    assert await read_baseline(baseline_client) == answer
    async with sessions() as session:
        assert await session.scalar(builds) == count


async def test_bad_zone_future_date_and_overflow_are_422(baseline_client):
    for params in (
        PARAMS | {"timezone": "Invalid/Synthetic"},
        PARAMS | {"end_date": (DAY + timedelta(days=2)).isoformat()},
        PARAMS | {"end_date": date.min.isoformat()},
    ):
        response = await baseline_client.get(PATH, params=params)
        assert response.status_code == 422, response.text


async def test_timed_out_daily_plugin_does_not_promote_a_cached_winner(
    sessions, baseline_client, monkeypatch
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from app.core.plugin_dispatch_errors import WorkerUnavailable
    from app.core.plugin_dispatch_port import InProcessDispatch
    from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
    from app.core.plugin_wire import WorkerCode
    from app.services.dashboard_views import active_readers
    from app.services.readers import BoundReader, PluginReaders
    from app.services.umay.codex_health import read_health

    published = SimpleNamespace(plugin_id="example.synthetic")
    settings = Settings(
        _env_file=None, app_env="test", source_precedence_health="EXAMPLE_SENSOR,FITBIT"
    )
    await store(sessions, "steps", steps("band", 73, datetime.combine(DAY, time(10), ZONE)))
    transient = False
    empty = False

    async def daily(_call, window):
        nonlocal transient
        if (window.stop - window.start).days > 7 or transient:
            transient = False
            raise WorkerUnavailable(WorkerCode.TIMEOUT)
        return (
            []
            if empty
            else [DailyRead({DAY: {"steps": DailyValue(913, "EXAMPLE_SENSOR", "EXAMPLE")}})]
        )

    class Runtime:
        def snapshot(self):
            return {published.plugin_id: published}

        @asynccontextmanager
        async def admit(self, *_args, **_kwargs):
            from asyncio import get_running_loop

            yield SimpleNamespace(deadline=get_running_loop().time() + 5)

    class Admission(active_readers._ReaderAdmission):
        @property
        def remote(self):
            return True

        @property
        def dispatch(self):
            return InProcessDispatch()

    def snapshot():
        admission = Admission(Runtime(), published, active_readers._ReadBudget(1), None, None)
        binding = LegacySourceBinding(
            published.plugin_id, "EXAMPLE", "synthetic:", "EXAMPLE_SENSOR"
        )
        reader = BoundReader(
            binding,
            object(),
            ArchiveReaders("synthetic", daily=daily),
            admission=admission,
            daily_metrics=("steps",),
        )
        return active_readers.ReadSnapshot(PluginReaders([reader]), frozenset(), object())

    monkeypatch.setattr(active_readers, "current_readers", snapshot)

    async def board_value():
        async with sessions() as session:
            board = await dashboard_data(
                session, settings=settings, query=DashboardQuery(DAY, 7, ZONE.key)
            )
            return board["days"][0]["steps"]

    assert await board_value() == 913
    for action in ("baseline", "analyze", "relationship"):
        args = {
            "action": action,
            "metric": "steps",
            "start_date": str(DAY - timedelta(days=13)),
            **PARAMS,
        }
        if action == "relationship":
            args["other_metric"] = "steps"
        for days in (14, 7):
            transient = days == 7
            args["start_date"] = str(DAY - timedelta(days=days - 1))
            answer = await read_health(sessions, args, settings=settings)
            cell = next(
                cell
                for cell in answer["selected_interpretation"]["cells"]
                if cell["date"] == str(DAY)
            )
            assert cell == {
                "date": str(DAY),
                "metric": "steps",
                "missing_reason": "plugin_reader_not_cached",
            }
            assert answer["summaries"]
    assert await board_value() == 913
    empty = True
    args = {"action": "baseline", "metric": "steps", "start_date": str(DAY), **PARAMS}
    answer = await read_health(sessions, args, settings=settings)
    assert answer["selected_interpretation"]["cells"][0]["value"] == 73


async def test_explicit_selected_excludes_a_refused_winner_from_rows_and_pairs(
    sessions, baseline_client
):
    from app.services.umay.codex_health import read_health

    settings = Settings(_env_file=None, app_env="test", source_precedence_health="GARMIN,FITBIT")
    kind = "daily-resting-heart-rate"
    previous = DAY - timedelta(days=1)
    await store(
        sessions,
        kind,
        summary(kind, "previous", previous, beatsPerMinute=69),
        summary(kind, "fallback", DAY, beatsPerMinute=72),
    )
    await store_page(
        sessions,
        "daily-summaries",
        [daily_summary(DAY, resting=51) | {"fixture_padding": "x" * (17 * 1024 * 1024)}],
        NOW,
    )
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
        board = await dashboard_data(
            session, settings=settings, query=DashboardQuery(DAY, 1, ZONE.key)
        )
    assert board["days"][0]["resting_bpm"] == 51

    args = {"start_date": str(previous), "metric": "resting_bpm", "basis": "selected", **PARAMS}
    reason = {"date": str(DAY), "metric": "resting_bpm", "missing_reason": "input_budget_exceeded"}
    for action in ("baseline", "analyze", "relationship"):
        query = args | {"action": action}
        if action == "relationship":
            query.update(other_metric="resting_bpm", lags=[0])
        answer = await read_health(sessions, query, settings=settings)
        if action == "relationship":
            assert {pair["x_date"] for row in answer["summaries"] for pair in row["pairs"]} == {
                str(previous)
            }
        else:
            assert [(row["date"], row["value"]) for row in answer["summaries"]] == [
                (str(previous), 69)
            ]
        assert answer["selected_interpretation"]["cells"] == [reason]

    only_refusal = await read_health(
        sessions, args | {"action": "baseline", "start_date": str(DAY)}, settings=settings
    )
    assert only_refusal["code"] == "input_budget_exceeded"
    assert only_refusal["selected_interpretation"]["cells"] == [reason]

    streams = await read_health(
        sessions, args | {"action": "baseline", "basis": "streams"}, settings=settings
    )
    assert [(row["date"], row["value"]) for row in streams["summaries"]] == [
        (str(previous), 69),
        (str(DAY), 72),
    ]
