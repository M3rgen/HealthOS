"""Synthetic ASGI agreement and privacy checks for opt-in dashboard explanations."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from time import perf_counter

import httpx
import pytest
from derived_records import DAY, T0, sleep, steps, store, summary
from fastapi import Request
from sqlalchemy import event, select, update

from app.api import dashboard
from app.api.read_limits import request_session
from app.core.config import Settings
from app.db.session import get_session
from app.main import HealthOSApplication
from app.models.state import RawHealthData

BOARD = "/api/dashboard"
DETAIL = BOARD + "/explanation"
OPT_IN = {"X-HealthOS-Explain": "1"}
END = {"end_date": DAY.isoformat(), "days": 1}


@asynccontextmanager
async def board_client(sessions, *, sources="google", configure=None):
    app = HealthOSApplication()
    app.state.settings = Settings(
        _env_file=None, app_env="test", healthos_sources=sources, codex_bridge_token=None
    )

    async def session_override(request: Request):
        async with request_session(sessions, request) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    app.include_router(dashboard.router)
    if configure is not None:
        configure(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        yield client


@pytest.fixture
async def client(sessions):
    async with board_client(sessions) as connection:
        yield connection


async def board(client, **params):
    response = await client.get(BOARD, params=END | params, headers=OPT_IN)
    assert response.status_code == 200
    assert "x-healthos-board" in response.headers
    return response


async def explanation(client, response, metric="steps", **params):
    data = response.json()
    return await client.get(
        DETAIL,
        params={
            "day": data["end_date"],
            "timezone": data["timezone"],
            "metric": metric,
            "selection_key": data["selection_key"],
        }
        | params,
        headers={"X-HealthOS-Board": response.headers["x-healthos-board"]},
    )


@pytest.mark.parametrize(
    "metric,kind,fields,value",
    [
        ("steps", "steps", None, 0),
        ("steps", None, None, None),
        ("sleep_seconds", "sleep", None, 7200),
        ("resting_bpm", "daily-resting-heart-rate", {"beatsPerMinute": 63}, 63),
        ("hrv_ms", "daily-heart-rate-variability", {"rmssd": 27}, 27),
        ("spo2", "daily-oxygen-saturation", {"averagePercentage": 97}, 97),
    ],
)
async def test_view_and_dashboard_agree(sessions, client, metric, kind, fields, value):
    if fields is not None:
        await store(sessions, kind, summary(kind, **fields))
    elif kind == "steps":
        await store(sessions, kind, steps(count=0))
    elif kind == "sleep":
        await store(sessions, kind, sleep())
    response = await board(client)
    detail = await explanation(client, response, metric)
    assert detail.status_code == 200, detail.text
    result = detail.json()
    row = response.json()["days"][0]
    assert (result["day"], result["timezone"], result["selection_key"]) == (
        DAY.isoformat(),
        "UTC",
        response.json()["selection_key"],
    )
    assert result["displayed"]["value"] == row[metric] == value
    assert result["state"] == ("empty" if value is None else "selected")
    if value is not None:
        selected = row["sources"][metric]["selected"]
        assert result["displayed"]["observation_id"] == selected["observation_id"]
        assert result["displayed"]["provider"] == "GOOGLE"
        assert result["evidence"]["digest"] == selected["evidence_digest"]
        assert all(witness.startswith("raw.google.") for witness in result["evidence"]["ids"])
    else:
        assert result["reason"] == "no_selected_measurement"
        assert result["evidence"]["count"] == 0


async def test_same_board_after_source_or_owner_change(sessions, client):
    await store(sessions, "steps", steps(count=120))
    first = await board(client)
    old = await explanation(client, first)
    await store(sessions, "steps", steps(count=180))
    fresh = await board(client)
    new = await explanation(client, fresh)
    retained = await explanation(client, first)
    assert old.status_code == new.status_code == retained.status_code == 200
    assert old.content == retained.content
    assert new.json()["displayed"]["value"] == 180
    assert old.json()["displayed"]["value"] == 120
    assert old.json()["evidence"]["digest"] != new.json()["evidence"]["digest"]
    assert new.json()["history"][0]["kind"] == "correction"


async def test_loser_only_change_and_two_tabs(sessions, client):
    await store(
        sessions, "steps", steps(count=85), steps("loser", 25, source={"platform": "HEALTH_KIT"})
    )
    first = await board(client)
    await store(sessions, "steps", steps("loser", 45, source={"platform": "HEALTH_KIT"}))
    second = await board(client)
    old, new, again = await asyncio.gather(
        explanation(client, first), explanation(client, second), explanation(client, first)
    )
    assert old.status_code == new.status_code == again.status_code == 200
    assert old.content == again.content
    previous, current = old.json(), new.json()
    assert previous["displayed"] == current["displayed"]
    assert previous["alternatives"][0]["value"] == 25
    assert current["alternatives"][0]["value"] == 45


async def test_empty_day_with_quarantined_input(sessions, client):
    await store(sessions, "steps", steps(count=20))
    async with sessions.begin() as session:
        await session.execute(update(RawHealthData).values(is_quarantined=True))
    response = await explanation(client, await board(client))
    assert response.status_code == 200
    result = response.json()
    assert result["displayed"]["value"] is None
    assert result["history"][0]["kind"] == "quarantine_raw"
    assert result["history"][0]["at"] is None
    assert result["history_coverage"]["quarantine"] == "partial"


async def test_versions_and_projection_only(sessions, client):
    await store(sessions, "steps", steps("cross", 40, T0 - timedelta(minutes=30)))
    await store(sessions, "steps", steps("cross", 30, T0))
    async with sessions() as session:
        row = (await session.execute(select(RawHealthData.id, RawHealthData.payload_hash))).one()
    response = await explanation(client, await board(client))
    assert response.status_code == 200
    facts = response.json()
    assert facts["evidence"]["ids"] == [f"raw.google.{row.id}.{row.payload_hash}"]
    (event,) = facts["history"]
    assert (event["kind"], event["version"], event["to_hash"]) == (
        "correction",
        1,
        row.payload_hash,
    )
    assert event["from_hash"] != event["to_hash"]


async def test_alternative_pages_and_evidence_history_sentinels(sessions, client):
    await store(
        sessions,
        "steps",
        *(steps(f"witness-{index}", 1) for index in range(65)),
        *(
            steps(f"alternative-{index}", index, source={"platform": f"SYNTHETIC_{index:02}"})
            for index in range(17)
        ),
    )
    response = await board(client)
    first = (await explanation(client, response)).json()
    last = (await explanation(client, response, offset=16)).json()
    assert first["alternatives_total"] == last["alternatives_total"] == 17
    assert first["next_offset"] == 16 and last["next_offset"] is None
    assert len(first["alternatives"]) == 16 and len(last["alternatives"]) == 1
    assert first["evidence"] == last["evidence"]
    assert (len(first["evidence"]["ids"]), first["evidence"]["count"]) == (64, 65)
    assert not first["evidence"]["complete"]

    for index in range(32):
        await store(sessions, "steps", steps("witness-0", index + 10))
    limit = (await explanation(client, await board(client))).json()
    assert len(limit["history"]) == 32
    assert not limit["history_more"]
    await store(sessions, "steps", steps("witness-0", 73))
    overflow = (await explanation(client, await board(client))).json()
    assert len(overflow["history"]) == 32 and overflow["history_more"]
    assert overflow["history"][0]["version"] == 33


async def test_refusal_order_and_expiry(client, time_machine):
    response = await board(client)
    bad = await explanation(client, response, timezone="Etc/Unknown", offset=-1)
    mismatch = await explanation(client, response, timezone="Etc/UTC", offset=1)
    page = await explanation(client, response, offset=1)
    assert bad.status_code == 422
    assert mismatch.status_code == 409 and mismatch.json() == {
        "detail": "displayed_selection_changed"
    }
    assert page.status_code == 422 and page.json() == {"detail": "invalid_page"}
    absent = await client.get(
        DETAIL,
        params={
            "day": DAY.isoformat(),
            "timezone": "UTC",
            "metric": "steps",
            "selection_key": response.json()["selection_key"],
            "offset": 1,
        },
        headers={"X-HealthOS-Board": format(0, "032x")},
    )
    assert absent.status_code == 410 and absent.json() == {"detail": "board_unavailable"}
    assert all(
        r.headers["cache-control"] == "private, no-store" for r in (bad, mismatch, page, absent)
    )


async def test_statement_budget(sessions, client):
    await store(sessions, "steps", steps(count=59))
    engine = sessions.kw["bind"].sync_engine
    sql = []

    def count(conn, cursor, statement, params, context, many):
        sql.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        for days in (1, 7, 31):
            for run in ("cold", "warm"):
                sql.clear()
                started = perf_counter()
                plain = await client.get(BOARD, params=END | {"days": days})
                base_ms = 1000 * (perf_counter() - started)
                base = sum(stmt.lstrip().startswith(("SELECT", "WITH")) for stmt in sql)
                sql.clear()
                started = perf_counter()
                opted = await board(client, days=days)
                opt_ms = 1000 * (perf_counter() - started)
                extra = sum(stmt.lstrip().startswith(("SELECT", "WITH")) for stmt in sql) - base
                controls = [stmt for stmt in sql if stmt.startswith(("BEGIN", "PRAGMA", "SET"))]
                assert plain.content == opted.content
                assert 0 <= extra <= 8
                sql.clear()
                detail = await explanation(client, opted)
                refused = await explanation(client, opted, offset=100)
                assert detail.status_code == 200 and refused.status_code == 422
                assert sql == []
                print(
                    f"{run} {days} days: {base}+{extra} SELECTs, zero detail, "
                    f"{base_ms:.2f}/{opt_ms:.2f} ms; controls {controls}"
                )
    finally:
        event.remove(engine, "before_cursor_execute", count)


async def test_no_umay_or_plugin_transfer(sessions, client):
    from source_change_surfaces import SurfaceContext, plugin_read

    from app.core.plugin_evidence_codec import encode_json
    from app.services.umay.codex_health import read_health
    from app.services.umay.health_transfer import describe_result

    settings = Settings(_env_file=None, app_env="test", healthos_sources="google")
    query = {
        "action": "daily",
        "start_date": DAY.isoformat(),
        "end_date": DAY.isoformat(),
        "timezone": "UTC",
    }
    await store(sessions, "steps", steps(count=87))

    async def replies():
        umay = await read_health(sessions, query, settings=settings)
        plugin = await plugin_read(sessions, "steps", DAY, DAY, SurfaceContext(settings))
        return encode_json([umay, describe_result(query, umay, True), plugin])

    before = await replies()
    response = await board(client)
    detail = await explanation(client, response)
    assert detail.status_code == 200
    after = await replies()
    assert after == before
    reference = response.headers["x-healthos-board"].encode()
    for data in (response.content, detail.content, after):
        assert reference not in data
    for name in (b"history_coverage", b"history_more", b"origin_kind"):
        assert name not in response.content and name not in after


async def test_budget_and_reader_uncertainty(sessions, monkeypatch):
    from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
    from app.services.dashboard_views import active_readers
    from app.services.readers import BoundReader, PluginReaders

    calls = []
    observed = None

    async def daily(_call, window):
        calls.append(window)
        return observed

    binding = LegacySourceBinding("example.synthetic", "EXAMPLE", "synthetic:", "EXAMPLE_SENSOR")
    await store(sessions, "steps", steps(count=55))

    def configure(app):
        app.state.settings.source_precedence_health = "EXAMPLE_SENSOR,FITBIT"

    async with board_client(sessions, configure=configure) as connection:
        for response, expected in (
            ([], "selected"),
            (
                [DailyRead({DAY: {"steps": DailyValue(913, "EXAMPLE_SENSOR", "EXAMPLE")}})],
                "displaced",
            ),
        ):
            observed = response
            reader = BoundReader(
                binding,
                object(),
                ArchiveReaders("synthetic", daily=daily),
                daily_metrics=("steps",),
            )
            state = active_readers.ReadSnapshot(PluginReaders([reader]), frozenset(), object())
            monkeypatch.setattr(active_readers, "current_readers", lambda state=state: state)
            plain = await connection.get(BOARD, params=END)
            opted = await board(connection)
            assert plain.content == opted.content
            assert calls[-2] == calls[-1]
            count = len(calls)
            steps_detail = (await explanation(connection, opted)).json()
            sleep_detail = (await explanation(connection, opted, "sleep_seconds")).json()
            assert steps_detail["state"] == expected
            assert len(calls) == count
            assert sleep_detail["state"] == "empty"
            if expected == "displaced":
                assert steps_detail["displayed"]["value"] == 913
                assert steps_detail["alternatives"][0]["value"] == 55
                assert steps_detail["evidence"]["ids"] == []


@pytest.mark.parametrize(
    "plugin_value, expected",
    [(None, ("selected", None)), (913, ("uncertain", "selected_evidence_unavailable"))],
    ids=["daily-empty", "daily-valued"],
)
async def test_remote_daily_outcome_survives_heart_failure(
    sessions, monkeypatch, plugin_value, expected
):
    from types import SimpleNamespace

    from app.core.plugin_dispatch_errors import WorkerUnavailable
    from app.core.plugin_dispatch_port import InProcessDispatch
    from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
    from app.core.plugin_wire import WorkerCode
    from app.services.dashboard_views import active_readers
    from app.services.readers import BoundReader, PluginReaders

    binding = LegacySourceBinding("example.synthetic", "EXAMPLE", "synthetic:", "EXAMPLE_SENSOR")
    calls = []

    async def daily(_call, window):
        calls.append(("daily", window))
        if plugin_value is None:
            return []
        return [DailyRead({DAY: {"steps": DailyValue(plugin_value, "EXAMPLE_SENSOR", "EXAMPLE")}})]

    async def heart(_call, window):
        calls.append(("heart", window))
        raise WorkerUnavailable(WorkerCode.CRASHED)

    @asynccontextmanager
    async def admit(owner, *, expected, readiness_scope):
        calls.append(("admit", owner))
        yield SimpleNamespace(deadline=asyncio.get_running_loop().time() + 10)

    class RemoteDispatch(InProcessDispatch):
        pass

    published = SimpleNamespace(plugin_id=binding.plugin_id, dispatch=RemoteDispatch())
    runtime = SimpleNamespace(admit=admit, snapshot=lambda: {binding.plugin_id: published})

    def snapshot():
        admission = active_readers._ReaderAdmission(
            runtime, published, active_readers._ReadBudget(10), None, None
        )
        reader = BoundReader(
            binding,
            object(),
            ArchiveReaders("synthetic", daily=daily, heart_rate=heart),
            admission=admission,
            daily_metrics=("steps",),
        )
        return active_readers.ReadSnapshot(PluginReaders([reader]), frozenset(), object())

    def configure(app):
        app.state.settings.source_precedence_health = "EXAMPLE_SENSOR,FITBIT"

    monkeypatch.setattr(active_readers, "current_readers", snapshot)
    await store(sessions, "steps", steps(count=55))
    async with board_client(sessions, configure=configure) as connection:
        plain = await connection.get(BOARD, params=END)
        opted = await board(connection)
        assert plain.content == opted.content
        assert plain.json()["days"][0]["steps"] == 55
        assert plain.json()["unavailable_readers"] == [
            {"plugin_id": binding.plugin_id, "reason": "unavailable"}
        ]
        reply = await explanation(connection, opted)
        assert reply.status_code == 200
        result = reply.json()
        assert calls[:3] == calls[3:]
        assert [slot for slot, _ in calls[:3]] == ["admit", "daily", "heart"]
        assert result["displayed"]["value"] == 55
        assert result["alternatives"] == []
        assert (result["state"], result["reason"]) == expected
        if plugin_value is None:
            assert result["evidence"]["ids"] and result["evidence"]["complete"]
        else:
            assert result["evidence"] == {
                "ids": [],
                "count": None,
                "digest": None,
                "complete": False,
                "unavailable": "selected_evidence_unavailable",
            }


async def test_main_auto_stale_and_wake_fold(sessions, client):
    from datetime import UTC, datetime

    from app.services.archive import SleepChoice, record_choice

    start = datetime(2026, 10, 24, 21, tzinfo=UTC)
    first_end, second_end = start + timedelta(hours=4), start + timedelta(hours=5)
    params = {"end_date": "2026-10-25", "timezone": "Europe/Paris"}
    await store(sessions, "sleep", sleep("night", start, first_end))
    initial = await board(client, **params)
    original = (await explanation(client, initial, "sleep_seconds")).json()
    method = original["displayed"]["method_version"]
    assert original["sleep"]["main_by"] == "rule"
    # The second instant is the other side of the folded local 02:00 hour.
    async with sessions.begin() as writer:
        await record_choice(
            writer,
            choice=SleepChoice("GOOGLE", "FITBIT", "google/sleep/1", start, second_end, "main"),
        )
    stale = (await explanation(client, await board(client, **params), "sleep_seconds")).json()
    assert stale["sleep"]["choice_stale"]
    assert stale["history"][0]["kind"] == "sleep_main"
    async with sessions.begin() as writer:
        await record_choice(
            writer,
            choice=SleepChoice("GOOGLE", "FITBIT", "google/sleep/1", start, second_end, "auto"),
        )
    reset = (await explanation(client, await board(client, **params), "sleep_seconds")).json()
    assert not reset["sleep"]["choice_stale"]
    assert {item["kind"] for item in reset["history"]} == {"sleep_main", "sleep_auto"}
    assert reset["displayed"]["method_version"] == method
    assert (await explanation(client, initial, "sleep_seconds")).json() == original


async def test_reference_ttl_lru_and_private_session(sessions, monkeypatch):
    from app.api import dashboard_explanation
    from app.core.auth import COOKIE_NAME, SessionStore, UITokenMiddleware
    from app.services.dashboard_views.explanation_cache import ExplanationCache

    ticks = [1.0]
    sequence = iter(range(1, 21))
    credentials = f"synthetic-{id(sessions):032x}"
    monkeypatch.setattr(
        dashboard_explanation,
        "_CACHE",
        ExplanationCache(lambda: ticks[0], lambda: format(next(sequence), "032x")),
    )

    login = SessionStore()

    def configure(app):
        app.state.settings.app_ui_token = credentials
        app.state.ui_sessions = login
        app.add_middleware(UITokenMiddleware, token=credentials, sessions=login)

    async with board_client(sessions, configure=configure) as browser:
        first, second = login.issue(), login.issue()
        browser.cookies.set(COOKIE_NAME, first)
        retained = await board(browser)
        spare = await board(browser)
        browser.cookies.set(COOKIE_NAME, second)
        assert (await explanation(browser, retained)).status_code == 410
        browser.cookies.set(COOKIE_NAME, first)
        for _ in range(14):
            await board(browser)
        assert (await explanation(browser, retained)).status_code == 200
        await board(browser)
        assert (await explanation(browser, spare)).status_code == 410
        ticks[0] += 299
        assert (await explanation(browser, retained)).status_code == 200
        ticks[0] += 1
        assert (await explanation(browser, retained)).status_code == 410


async def test_apple_relay_same_source_keeps_both_observations(sessions):
    from test_apple_readers import ingest, quantity

    await ingest(sessions, quantity("StepCount", 77, "count", T0, T0 + timedelta(hours=1)))
    await store(sessions, "steps", steps(count=34, source={"platform": "HEALTH_KIT"}))
    async with sessions() as session:
        raw = (await session.execute(select(RawHealthData.id, RawHealthData.payload_hash))).one()
    async with board_client(sessions, sources="google,apple") as connection:
        response = await board(connection)
        detail = (await explanation(connection, response)).json()
        assert detail["state"] == "selected"
        assert detail["rule"] == "stable_tie"
        display = detail["displayed"]
        assert (display["source"], display["provider"], display["value"]) == (
            "HEALTH_KIT",
            "GOOGLE",
            34,
        )
        (alt,) = detail["alternatives"]
        assert (alt["source"], alt["provider"], alt["value"], alt["rule"]) == (
            "HEALTH_KIT",
            "APPLE",
            77,
            "stable_tie",
        )
        assert detail["evidence"]["ids"] == [f"raw.google.{raw.id}.{raw.payload_hash}"]


async def test_apple_projection_family_correction_stays_related(sessions):
    from sqlalchemy import insert
    from test_apple_readers import ingest, quantity

    from app.models.apple import AppleRawRecord

    await ingest(sessions, quantity("StepCount", 77, "count", T0, T0 + timedelta(hours=1)))
    async with sessions.begin() as writer:
        version = (await writer.scalars(select(AppleRawRecord))).one()
        await writer.execute(
            insert(AppleRawRecord).values(
                channel=version.channel,
                kind=version.kind,
                type=version.type,
                key=version.key,
                body={"fixture": 92},
                body_sha256="b" * 64,
                first_seen_at=T0 + timedelta(days=1),
                start_time=version.start_time,
                end_time=version.end_time,
            )
        )
    async with board_client(sessions, sources="apple") as connection:
        response = await explanation(connection, await board(connection))
    assert response.status_code == 200
    detail = response.json()
    assert detail["displayed"]["value"] == 77
    assert all(witness.startswith("projection.apple.") for witness in detail["evidence"]["ids"])
    (entry,) = detail["history"]
    assert entry["kind"] == "correction" and entry["relation"] == "related_record"
    assert detail["history_coverage"]["corrections"] == "partial"


async def test_current_cache_budget_and_other_provider_quarantine(sessions):
    from test_apple_readers import ingest, quantity

    from app.models.derived import DerivedDay
    from app.models.health import Steps
    from app.services.interpretation import SELECTED_METHOD

    await ingest(sessions, quantity("StepCount", 77, "count", T0, T0 + timedelta(hours=1)))
    async with sessions.begin() as writer:
        await writer.execute(
            update(Steps).where(Steps.provider == "APPLE").values(is_quarantined=True)
        )
    async with board_client(sessions, sources="google,apple") as connection:
        reference = await board(connection)
        detail = (await explanation(connection, reference)).json()
        assert detail["state"] == "empty"
        (excluded,) = detail["history"]
        assert (excluded["kind"], excluded["provider"], excluded["at"]) == (
            "quarantine_normalized",
            "APPLE",
            None,
        )
        selection = reference.json()["selection_key"]
        async with sessions.begin() as writer:
            writer.add(
                DerivedDay(
                    day=DAY,
                    timezone="UTC",
                    method=f"{SELECTED_METHOD}:{selection}",
                    window_start=T0,
                    window_stop=T0 + timedelta(days=1),
                    civil_start=T0,
                    civil_stop=T0 + timedelta(days=1),
                    built_revision=1,
                    revision=1,
                    result={
                        "date": DAY.isoformat(),
                        "timezone": "UTC",
                        "selection_key": selection,
                        "method_version": SELECTED_METHOD,
                        "scope": {
                            "read_archives": ["apple"],
                            "skipped": [["google.steps", "input_budget_exceeded"]],
                        },
                    },
                )
            )
        current = (await explanation(connection, await board(connection))).json()
        assert current["state"] == "uncertain" and current["reason"] == "input_budget_exceeded"
        assert current["displayed"]["value"] is None
        assert current["evidence"]["digest"] is None
        assert any(item["kind"] == "budget_cached" for item in current["history"])
        assert (await explanation(connection, reference)).json() == detail


async def test_quarantine_keeps_interval_members_and_unpaired_daily_rows(sessions, client):
    from app.models.health import SleepSession, Steps

    kind = "daily-resting-heart-rate"
    await store(sessions, "steps", steps("early", 0, T0 - timedelta(minutes=5)))
    await store(sessions, "sleep", sleep("night"))
    await store(sessions, kind, summary(kind, beatsPerMinute="invalid"))
    async with sessions.begin() as writer:
        await writer.execute(update(Steps).values(is_quarantined=True))
        await writer.execute(update(SleepSession).values(is_quarantined=True))
        await writer.execute(
            update(RawHealthData)
            .where(RawHealthData.data_type.in_(("sleep", kind)))
            .values(is_quarantined=True)
        )
    response = await board(client)
    for metric, excluded in (
        ("steps", "quarantine_normalized"),
        ("sleep_seconds", "quarantine_both"),
        ("resting_bpm", "quarantine_raw"),
    ):
        detail = (await explanation(client, response, metric)).json()
        assert detail["displayed"]["value"] is None
        assert [event["kind"] for event in detail["history"]] == [excluded]
