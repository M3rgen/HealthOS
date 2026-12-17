"""Main sleep choices append events while leaving the archive byte for byte."""

import importlib.util
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from apple_norm_records import sleep as apple_sleep
from derived_records import DAY, PHONE, sleep, snapshot, store
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from support import sqlite_guards
from support.migration_chain import PENDING_MISSES, SLEEP_CHOICES
from support.selection_oracle import KeyedOracle
from test_apple_readers import BAND as APPLE_BAND
from test_apple_readers import DAY as APPLE_DAY
from test_apple_readers import ZONE as APPLE_ZONE
from test_apple_readers import at as apple_at
from test_apple_readers import ingest
from test_apple_sleep_revisions import _deliver, _summary
from test_host_health_read import settings
from test_manual_flags import client as client
from test_manual_flags import refused
from test_sleep_view import at

from app.core.config import get_settings
from app.core.providers import GOOGLE, HEALTH_KIT
from app.db.guards import definitions
from app.models import sleep_choices
from app.models.sleep_choices import AUTO, CHOICE_TABLE, MAIN, SleepMainChoiceEvent
from app.services.archive import SleepChoice, record_choice
from app.services.archive.raw_history_verification import verify_guards
from app.services.dashboard_views import sleep_sessions
from app.services.dashboard_views.sleep_sessions import (
    LatestChoice,
    Roles,
    SleepItem,
    assign_roles,
    session_key,
    unchoosable_reason,
)
from app.services.readers import DashboardQuery

GET = "/api/dashboard/sleep"
POST = "/api/dashboard/sleep/main"
DATE = DAY.isoformat()


async def wake_day(client):
    response = await client.get(GET, params={"end_date": DATE, "days": 1})
    assert response.status_code == 200
    [day] = response.json()["days"]
    return day


@pytest.fixture
async def choice_body(sessions, client):
    await store(
        sessions, "sleep", sleep("early", at(0, 30), at(4, 30)), sleep("late", at(13), at(20))
    )
    day = await wake_day(client)
    main, early = day["sessions"]
    assert day["main_by"] == "rule"
    assert main["start_local"][11:16] == "13:00"
    assert early["start_local"][11:16] == "00:30"
    return {"date": DATE, "timezone": "UTC", "key": early["key"], "choice": MAIN}


async def event_actions(sessions):
    async with sessions() as session:
        event = SleepMainChoiceEvent
        return (await session.scalars(select(event.action).order_by(event.id))).all()


async def test_main_sleep_correction_is_an_appended_event_and_changes_no_raw_record(
    sessions, client, choice_body
):
    async with sessions() as session:
        before = await snapshot(session, newer={CHOICE_TABLE})

    response = await client.post(POST, json=choice_body)
    assert response.status_code == 201
    day = await wake_day(client)
    assert response.json() == {"changed": True, "day": day}
    assert day["main_by"] == "user"
    assert day["sessions"][0]["key"] == choice_body["key"]
    assert day["sessions"][0]["role"] == "main"

    response = await client.post(POST, json={**choice_body, "choice": AUTO})
    assert response.status_code == 201
    day = await wake_day(client)
    assert response.json() == {"changed": True, "day": day}
    assert day["main_by"] == "rule"
    assert day["sessions"][0]["start_local"][11:16] == "13:00"
    assert await event_actions(sessions) == [MAIN, AUTO]
    async with sessions() as session:
        assert await snapshot(session, newer={CHOICE_TABLE}) == before


async def test_main_sleep_choice_api_is_idempotent_and_checks_the_session(
    sessions, client, choice_body
):
    assert (await client.post(POST, json=choice_body)).status_code == 201
    response = await client.post(POST, json=choice_body)
    assert response.status_code == 200
    assert response.json()["changed"] is False
    for fields, status in (
        ({"key": "sleep." + "0" * 32}, 404),
        ({"key": "bad-key"}, 422),
        ({"date": "invalid"}, 422),
        ({"date": "9999-12-31"}, 422),
        ({"timezone": "Invalid/Zone"}, 422),
    ):
        response = await client.post(POST, json={**choice_body, **fields})
        assert response.status_code == status
    del client.headers["X-HealthOS-Request"]
    assert (await client.post(POST, json=choice_body)).status_code == 403
    client.headers["X-HealthOS-Request"] = "1"
    auto = {**choice_body, "choice": AUTO}
    assert (await client.post(POST, json=auto)).status_code == 201
    response = await client.post(POST, json=auto)
    assert response.status_code == 200
    assert response.json()["changed"] is False
    assert await event_actions(sessions) == [MAIN, AUTO]


def two_items():
    long = SleepItem("long", GOOGLE, "FITBIT", at(0), at(7), 25200, (), "synthetic/1")
    short = replace(long, key="short", start=at(13), end=at(14), asleep=3600)
    return long, short


def test_the_latest_event_of_a_group_decides():
    long, short = items = two_items()
    assert assign_roles(items, LatestChoice(short.key, MAIN)) == Roles(short, "user", False)
    assert assign_roles(items, LatestChoice(short.key, AUTO)) == Roles(long, "rule", False)
    assert assign_roles(items, None) == Roles(long, "rule", False)


def test_a_main_choice_for_a_changed_session_is_stale_and_no_older_choice_returns():
    long, short = two_items()
    changed = replace(short, key="shifted", end=at(14, 30))
    assert assign_roles((long, changed), LatestChoice(short.key, MAIN)) == Roles(long, "rule", True)
    assert assign_roles((long, changed), LatestChoice(short.key, AUTO)) == Roles(
        long, "rule", False
    )
    twin = replace(changed, asleep=1800)
    assert assign_roles((long, changed, twin), LatestChoice("shifted", MAIN)) == Roles(
        long, "rule", True
    )


async def test_nap_then_night_then_automatic_survives_a_shifted_night(sessions, client):
    await store(sessions, "sleep", sleep("night", at(-1), at(7)), sleep("nap", at(13), at(14, 30)))
    night, nap = (await wake_day(client))["sessions"]
    body = {"date": DATE, "timezone": "UTC", "key": nap["key"], "choice": MAIN}
    assert (await client.post(POST, json=body)).status_code == 201
    body["key"] = night["key"]
    assert (await client.post(POST, json=body)).status_code == 201
    assert (await client.post(POST, json={**body, "choice": AUTO})).status_code == 201

    await store(sessions, "sleep", sleep("night", at(-1), at(7, 5)))
    day = await wake_day(client)
    night, additional = day["sessions"]
    assert night["end_local"].endswith("07:05:00+00:00")
    assert day["main_by"] == "rule"
    assert day["choice_stale"] is False
    assert night["role"] == "main"
    assert (additional["key"], additional["role"]) == (nap["key"], "additional")
    assert await event_actions(sessions) == [MAIN, MAIN, AUTO]


async def test_a_main_choice_whose_session_shifted_is_stale(sessions, client):
    await store(sessions, "sleep", sleep("night", at(-1), at(7)), sleep("nap", at(13), at(14, 30)))
    night, nap = (await wake_day(client))["sessions"]
    body = {"date": DATE, "timezone": "UTC", "key": nap["key"], "choice": MAIN}
    assert (await client.post(POST, json=body)).status_code == 201
    body["key"] = night["key"]
    assert (await client.post(POST, json=body)).status_code == 201

    await store(sessions, "sleep", sleep("night", at(-1), at(7, 5)))
    day = await wake_day(client)
    shifted, additional = day["sessions"]
    assert shifted["end_local"].endswith("07:05:00+00:00")
    assert day["main_by"] == "rule"
    assert day["choice_stale"] is True
    assert (additional["key"], additional["role"]) == (nap["key"], "additional")
    auto = {**body, "key": shifted["key"], "choice": AUTO}
    response = await client.post(POST, json=auto)
    assert response.status_code == 201
    assert response.json()["changed"] is True
    assert (await wake_day(client))["choice_stale"] is False
    assert (await client.post(POST, json=auto)).status_code == 200
    assert await event_actions(sessions) == [MAIN, MAIN, AUTO]


def test_an_invalid_interval_is_never_ranked_or_chosen():
    bad = SleepItem(
        session_key(GOOGLE, "FITBIT", "synthetic/1", at(5), at(4)),
        GOOGLE,
        "FITBIT",
        at(5),
        at(4),
        36000,
        (),
        "synthetic/1",
    )
    assert assign_roles([bad], None) == Roles(None, None, False)
    assert assign_roles([bad], LatestChoice(bad.key, MAIN)) == Roles(None, None, True)
    assert unchoosable_reason(bad, [bad]) == "invalid_interval"


async def test_two_sessions_with_one_key_are_listed_but_cannot_be_chosen(sessions, client):
    await store(sessions, "sleep", sleep("first", at(-1), at(7)), sleep("second", at(-1), at(7)))
    day = await wake_day(client)
    first, second = day["sessions"]
    assert first["key"] == second["key"]
    for row in (first, second):
        assert row["choosable"] is False
        assert row["unchoosable_reason"] == "duplicate_key"
    assert day["main_by"] == "rule"
    assert first["role"] == "main"
    body = {"date": DATE, "timezone": "UTC", "key": first["key"], "choice": MAIN}
    assert (await client.post(POST, json=body)).status_code == 409
    assert (await client.post(POST, json={**body, "choice": AUTO})).status_code == 409
    assert await event_actions(sessions) == []


async def test_an_apple_summary_and_its_stage_group_get_different_keys(sessions):
    start = apple_at(23, day=APPLE_DAY - timedelta(days=1))
    end = apple_at(4, day=APPLE_DAY)
    await _deliver(sessions, _summary(start, end, 5))
    await ingest(sessions, apple_sleep("AsleepCore", start, end, source=APPLE_BAND))

    async with sessions() as session:
        view = await sleep_sessions.sleep_view(
            session,
            query=DashboardQuery(APPLE_DAY, 1, APPLE_ZONE.key),
            settings=settings(apple=True),
        )
    rows = view["days"][0]["sessions"]
    first, second = rows
    assert {row["method_version"] for row in rows} == {
        "apple/sleep/summary/1",
        "apple/sleep/stages/1",
    }
    assert first["key"] != second["key"]
    assert all(row["choosable"] is True for row in rows)
    summary = next(row for row in rows if row["method_version"] == "apple/sleep/summary/1")

    async with sessions.begin() as session:
        result = await sleep_sessions.choose_main_sleep(
            session,
            query=sleep_sessions.SleepChoiceQuery(APPLE_DAY, APPLE_ZONE.key, summary["key"], MAIN),
            settings=settings(apple=True),
        )
    assert result["changed"] is True
    main = result["day"]["sessions"][0]
    assert (main["key"], main["role"]) == (summary["key"], "main")


async def test_a_key_of_an_unselected_source_is_not_found(sessions, client):
    await store(
        sessions,
        "sleep",
        sleep("night", at(-1), at(7)),
        sleep("phone", at(-2), at(6), source=PHONE),
    )
    key = session_key(GOOGLE, HEALTH_KIT, "google/sleep/estimate/1", at(-2), at(6))
    body = {"date": DATE, "timezone": "UTC", "key": key, "choice": MAIN}
    assert (await client.post(POST, json=body)).status_code == 404
    assert await event_actions(sessions) == []


async def test_a_real_key_on_another_wake_day_is_not_found(sessions, client):
    await store(sessions, "sleep", sleep("late", at(-3), at(1)))
    [row] = (await wake_day(client))["sessions"]
    body = {"date": "2026-09-28", "timezone": "UTC", "key": row["key"], "choice": MAIN}
    assert (await client.post(POST, json=body)).status_code == 404
    body["timezone"] = "America/New_York"
    assert (await client.post(POST, json={**body, "date": DATE})).status_code == 404
    assert (await client.post(POST, json=body)).status_code == 201
    assert await event_actions(sessions) == [MAIN]


async def test_an_overlong_source_cannot_be_chosen(sessions, client):
    source = "S" * 129
    await store(sessions, "sleep", sleep("night", at(-1), at(7), source={"platform": source}))
    day = await wake_day(client)
    assert day["source"]["source"] == source
    [row] = day["sessions"]
    assert row["choosable"] is False
    assert row["unchoosable_reason"] == "source_too_long"
    body = {"date": DATE, "timezone": "UTC", "key": row["key"], "choice": MAIN}
    assert (await client.post(POST, json=body)).status_code == 422
    assert await event_actions(sessions) == []


async def test_sleep_choice_events_refuse_update_and_delete(sessions):
    async with sessions.begin() as session:
        await record_choice(
            session,
            choice=SleepChoice(GOOGLE, "FITBIT", "google/sleep/estimate/1", at(0), at(7), MAIN),
        )
    await refused(sessions, f"UPDATE {CHOICE_TABLE} SET action = 'auto'")
    await refused(sessions, f"DELETE FROM {CHOICE_TABLE}")
    with pytest.raises(IntegrityError):
        async with sessions.begin() as session:
            await record_choice(
                session,
                choice=SleepChoice(
                    GOOGLE, "FITBIT", "google/sleep/estimate/1", at(0), at(7), "invalid"
                ),
            )
    assert await event_actions(sessions) == [MAIN]


async def test_verify_checks_the_sleep_choice_guards(sessions):
    names = {f"{CHOICE_TABLE}_no_update", f"{CHOICE_TABLE}_no_delete"}
    assert names <= sqlite_guards.SQLITE_TRIGGER_SQL.keys()
    assert {
        (CHOICE_TABLE, f"{CHOICE_TABLE}_append_only"),
        (CHOICE_TABLE, f"{CHOICE_TABLE}_no_truncate"),
    } <= {(table, trigger) for table, trigger, _ in definitions()[2]}
    async with sessions() as session:
        assert await verify_guards(session) == []
    async with sessions.begin() as session:
        await session.execute(text(f"DROP TRIGGER {CHOICE_TABLE}_no_delete"))
    async with sessions() as session:
        assert await verify_guards(session) == [
            f"protective trigger missing: {CHOICE_TABLE}.{CHOICE_TABLE}_no_delete"
        ]


def test_model_and_migration_ddl_are_the_same():
    path = Path(f"migrations/versions/{SLEEP_CHOICES}.py")
    spec = importlib.util.spec_from_file_location("migration_0054", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.POSTGRESQL_DDL == sleep_choices.POSTGRESQL_DDL
    assert migration.SQLITE_DDL == sqlite_guards.ddl(sleep_choices)
    assert migration.CHOICE_TABLES == sleep_choices.CHOICE_TABLES
    assert migration.PG_TRIGGER_SQL == definitions(sleep_choices.GUARDS)[0]
    assert migration.revision == SLEEP_CHOICES
    assert migration.down_revision == PENDING_MISSES


def test_the_migration_installs_guards_and_its_downgrade_keeps_choices(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'sleep-choices.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    config = Config("alembic.ini")
    engine = create_engine(url)
    try:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            stored = dict(
                connection.execute(
                    text("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'")
                ).all()
            )
            for name, (_, sql) in sqlite_guards.definitions(sleep_choices.GUARDS).items():
                assert stored[name] == sql
            assert connection.scalar(text(f"SELECT count(*) FROM {CHOICE_TABLE}")) == 0
            connection.execute(
                text(
                    f"INSERT INTO {CHOICE_TABLE} "
                    "(provider, source, method, start_time, end_time, action) "
                    "VALUES ('GOOGLE', 'FITBIT', 'google/sleep/estimate/1', :start, :end, 'main')"
                ),
                {"start": at(0).isoformat(sep=" "), "end": at(7).isoformat(sep=" ")},
            )
        with pytest.raises(RuntimeError, match=f"{CHOICE_TABLE} holds rows"):
            command.downgrade(config, PENDING_MISSES)
        with engine.connect() as connection:
            assert connection.scalar(text(f"SELECT count(*) FROM {CHOICE_TABLE}")) == 1
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == (
                SLEEP_CHOICES
            )
    finally:
        engine.dispose()
        get_settings.cache_clear()


def selected_sleep_args(day=DAY, **overrides):
    return {
        "action": "sleep",
        "basis": "selected",
        "start_date": str(day),
        "end_date": str(day),
        "timezone": "UTC",
        **overrides,
    }


async def test_sleep_action_tracks_override_reset_and_stale_choice(sessions, client):
    from app.services.umay.codex_health import read_health

    await store(sessions, "sleep", sleep("night", at(-1), at(7)), sleep("nap", at(13), at(14)))
    args = selected_sleep_args()
    pages = selected_sleep_args(end_date=str(DAY + timedelta(days=1)), limit=1)
    legacy_args = {key: value for key, value in args.items() if key != "basis"}
    legacy = await read_health(sessions, legacy_args)
    before = (await read_health(sessions, args))["summaries"][0]
    night, nap = before["sessions"]
    assert before["main_session_id"] == night["session_id"]
    assert (before["asleep_seconds"], before["total_seconds"]) == (28800, 32400)
    assert night["evidence"]["digest"] != nap["evidence"]["digest"]
    assert before["total_evidence"]["count"] == 2
    original = await read_health(sessions, pages)
    cursor = pages | {"cursor": original["next_cursor"]}
    assert (await read_health(sessions, cursor))["summaries"][0]["state"] == "empty"

    dashboard = (await wake_day(client))["sessions"]

    def local_key(interval):
        (row,) = [
            row
            for row in dashboard
            if (row["start"], row["end"]) == (interval["start"], interval["end"])
        ]
        return row["key"]

    body = {"date": DATE, "timezone": "UTC", "key": local_key(nap), "choice": MAIN}
    refused_label = await client.post(POST, json=body | {"key": nap["session_key"]})
    assert (refused_label.status_code, refused_label.json(), await event_actions(sessions)) == (
        404,
        {"detail": "Bu uyku oturumu bulunamadı."},
        [],
    )
    assert (await client.post(POST, json=body)).status_code == 201
    chosen = (await read_health(sessions, args))["summaries"][0]
    assert (chosen["main_by"], chosen["main_session_id"]) == ("user", nap["session_id"])
    assert chosen["main_session_key"] == nap["session_key"]
    assert chosen["asleep_seconds"] == 3600 and chosen["total_seconds"] == 32400
    assert chosen["total_evidence"] == before["total_evidence"]
    assert chosen["sessions"] == [night | {"role": "additional"}, nap | {"role": "main"}]
    assert json.dumps(await read_health(sessions, legacy_args)) == json.dumps(legacy)
    assert (await read_health(sessions, cursor))["code"] == "stale_cursor"

    assert (await client.post(POST, json=body | {"choice": AUTO})).status_code == 201
    assert (await read_health(sessions, args))["summaries"][0] == before
    assert (await read_health(sessions, cursor))["code"] == "stale_cursor"

    assert (await client.post(POST, json=body)).status_code == 201
    await store(sessions, "sleep", sleep("nap", at(13), at(14, 5)))
    shifted = (await read_health(sessions, args))["summaries"][0]
    assert shifted["choice_stale"] and shifted["main_by"] == "rule"
    assert shifted["main_session_id"] == night["session_id"]
    assert shifted["sessions"][1]["session_key"] != nap["session_key"]
    assert shifted["sessions"][1]["session_id"] != nap["session_id"]

    assert (await client.post(POST, json=body | {"key": local_key(night)})).status_code == 201
    await store(
        sessions, "sleep", sleep("night-twin", at(-1), at(7), summary={"minutesAsleep": 420})
    )
    ambiguous = (await read_health(sessions, args))["summaries"][0]
    assert ambiguous["choice_stale"] and ambiguous["main_by"] == "rule"
    twins = [row for row in ambiguous["sessions"] if row["session_key"] == night["session_key"]]
    assert len({row["session_id"] for row in twins}) == 2
    assert [row["role"] for row in twins].count("main") == 1


@pytest.mark.parametrize("day", ["2026-03-29", "2026-10-25"])
async def test_two_sleeps_keep_distinct_evidence_on_dst_day(sessions, client, day):
    from datetime import UTC, date, datetime, time
    from zoneinfo import ZoneInfo

    from source_change_surfaces import SurfaceContext, _sleep_sessions, plugin_read

    from app.core.plugin_evidence_codec import evidence_for
    from app.core.plugin_health_contract import Selection
    from app.services.dashboard_views.selected_read import traced_session_id
    from app.services.readers import instant
    from app.services.umay.codex_health import read_health

    zone = ZoneInfo("Europe/Paris")
    date_value = date.fromisoformat(day)
    following = date_value + timedelta(days=1)
    start = datetime.combine(date_value, time.min, zone).astimezone(UTC)
    stop = datetime.combine(following, time.min, zone).astimezone(UTC)
    spans = [
        (start - timedelta(hours=1), start + timedelta(hours=4)),
        (start + timedelta(hours=10), start + timedelta(hours=15)),
        (stop - timedelta(hours=1), stop),
    ]
    await store(
        sessions,
        "sleep",
        *(sleep(str(i), a.astimezone(zone), b.astimezone(zone)) for i, (a, b) in enumerate(spans)),
    )
    args = selected_sleep_args(date_value, end_date=str(following), timezone=zone.key)
    result = await read_health(sessions, args)
    action = result["summaries"]
    context = SurfaceContext(get_settings(), zone=zone.key)
    host = await plugin_read(sessions, "sleep_sessions", date_value, following, context)
    view = (
        await client.get(GET, params={"end_date": str(following), "days": 2, "timezone": zone.key})
    ).json()
    keyed = KeyedOracle(get_settings())  # P07/P08: the host keeps plain values
    dashboard = {keyed.choice(row["key"]): row for d in view["days"] for row in d["sessions"]}
    flat = [row for d in action for row in d["sessions"]]
    assert [len(d["sessions"]) for d in action] == [2, 1]
    assert (
        len({row["session_key"] for row in flat}) == len({row["session_id"] for row in flat}) == 3
    )
    assert [
        (date.fromisoformat(d["date"]), row["start"], row["end"], row["session_id"])
        for d in action
        for row in d["sessions"]
    ] == [(*row[:3], keyed.session(row[3])) for row in _sleep_sessions(host["rows"])]
    assert [row["role"] for row in flat] == ["additional", "main", "additional"]
    assert action[1]["main_session_id"] is None and action[1]["asleep_seconds"] is None
    for row, witness, (a, b) in zip(flat, host["rows"], spans, strict=True):
        expected = dashboard[row["session_key"]]
        assert row["role"] == expected["role"]
        plain = witness["evidence"]["digest"]
        assert row["evidence"]["digest"] == keyed.digest(plain)
        assert row["evidence"]["ids"] == keyed.members(list(witness["evidence"]["ids"]))
        assert plain == evidence_for(witness["evidence"]["ids"]).digest
        assert (datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["end"])) == (a, b)
        assert row["session_key"] == keyed.choice(
            session_key(
                GOOGLE, "FITBIT", row["method_version"], a.astimezone(zone), b.astimezone(zone)
            )
        )
        assert row["session_id"] == keyed.session(
            traced_session_id(
                Selection("FITBIT", GOOGLE),
                instant(a.astimezone(zone)),
                instant(b.astimezone(zone)),
                plain,
                row["method_version"],
            )
        )
        assert expected["elapsed_seconds"] == (b - a).total_seconds()


async def test_selected_sleep_identifies_direct_and_relay_intervals_independently(sessions):
    from source_change_surfaces import SurfaceContext, plugin_read

    from app.services.umay.codex_health import read_health

    args = selected_sleep_args()
    settings_ = settings()
    await ingest(sessions, apple_sleep("AsleepCore", at(0), at(4)))
    apple = await read_health(sessions, args, settings=settings_)
    (direct,) = apple["summaries"][0]["sessions"]
    assert direct["provider"] == "APPLE"
    await store(sessions, "sleep", sleep("relay", at(0), at(4), source=PHONE))
    selected = await read_health(sessions, args, settings=settings_)
    (relay,) = selected["summaries"][0]["sessions"]
    assert relay["provider"] == "GOOGLE" and relay["source"] == direct["source"] == HEALTH_KIT
    assert relay["asleep_seconds"] == direct["asleep_seconds"] == 14400
    assert relay["session_key"] != direct["session_key"]
    assert relay["session_id"] != direct["session_id"]
    host = await plugin_read(sessions, "sleep_sessions", DAY, DAY, SurfaceContext(settings_))
    keyed = KeyedOracle(settings_)  # P07/P08: the host keeps plain session ids
    assert [keyed.session(row["session_id"]) for row in host["rows"]] == [relay["session_id"]]
