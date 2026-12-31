"""Private context journal API, append-only tables and migration contracts."""

import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.exception_handlers import http_exception_handler
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.exceptions import HTTPException
from support import sqlite_guards
from support.apple_import import chunks, run, xml
from support.apple_package_downgrade import package_guards
from support.migration_chain import (
    APPLE_PACKAGES,
    CONTEXT_JOURNAL,
    NO_REPLACE_MIGRATION,
    PLUGIN_NO_REPLACE_MIGRATION,
    SLEEP_CHOICES,
)

from app.api import context_journal
from app.api.read_limits import TIMEOUT_DETAIL
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db import session as database
from app.db.session import get_session
from app.main import create_app
from app.models import context_journal as model
from app.services.archive import context_journal as service
from app.services.archive.raw_history_verification import verify_guards
from app.services.umay.codex_health import read_health

ROOT = "/api/context-journal"
ENTRIES = f"{ROOT}/entries"
LABELS = f"{ROOT}/labels"
HEADERS = {"X-HealthOS-Request": "1"}
NOW = datetime(2026, 12, 3, 10, 5, 41, 293000, tzinfo=UTC)
AT = NOW - timedelta(hours=1)
BEGIN = NOW - timedelta(days=1)
SELF = uuid4()
READS = [(ENTRIES, "journal_entries"), (LABELS, "journal_labels")]


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


@pytest.fixture
def sqlite_database_path(tmp_path):
    return tmp_path / "journal.db"


@pytest.fixture
async def application(sessions, monkeypatch):
    monkeypatch.setattr(service, "datetime", FixedDateTime)
    application = create_app()

    async def override_session():
        async with sessions() as session:
            yield session

    application.dependency_overrides[get_session] = override_session
    try:
        yield application
    finally:
        await application.state.runtime.shutdown()


@pytest.fixture
async def client(application):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application),
        base_url="http://localhost",
        headers=HEADERS,
    ) as http:
        yield http


def statement(**changes):
    return {
        "id": str(uuid4()),
        "kind": "caffeine",
        "answer": "value",
        "event_at": AT.isoformat(),
        "precision": "exact",
        "timezone": "UTC",
        **changes,
    }


def window(**changes):
    return statement(
        **{
            "event_at": None,
            "precision": None,
            "window_start": BEGIN.isoformat(),
            "window_end": AT.isoformat(),
            **changes,
        }
    )


async def post(client, route, body, status=201):
    response = await client.post(route, json=body)
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


async def page(client, *, start=BEGIN, end=NOW, history=False):
    response = await client.get(
        ENTRIES,
        params={"start": start.isoformat(), "end": end.isoformat(), "history": str(history)},
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


@pytest.mark.parametrize("kind", model.KINDS)
async def test_each_kind_round_trips_with_its_shape(client, kind):
    body = statement(kind=kind, precision="approximate")
    if kind == "restedness":
        body["score"] = 3
    if kind == "feeling_ill":
        body.update(event_at=None, window_start=AT.isoformat())
    created = await post(client, ENTRIES, body)
    assert created == (await page(client))["entries"][0]
    assert created["kind"] == kind and created["answer"] == "value"
    assert created["precision"] == "approximate"
    assert created["score"] == body.get("score")
    assert created["window_end"] is None
    assert created["supersedes_id"] is None and created["utc_offset_minutes"] == 0
    assert datetime.fromisoformat(created["entered_at"]).utcoffset() == timedelta(0)
    if kind == "feeling_ill":
        assert created["event_at"] is None
        assert datetime.fromisoformat(created["window_start"]) == AT
    else:
        assert created["window_start"] is None
        assert datetime.fromisoformat(created["event_at"]) == AT


@pytest.mark.parametrize(
    "check,changes",
    [
        ("value_shape", {"event_at": None}),
        ("statement_shape", {"answer": "absent", "event_at": None, "event_precision": None}),
        (
            "statement_shape",
            {
                "kind": "restedness",
                "answer": "absent",
                "event_at": None,
                "event_precision": None,
                "window_start": BEGIN,
                "window_end": AT,
            },
        ),
        ("score_range", {"kind": "restedness", "score": 0}),
        ("score_range", {"kind": "restedness", "score": 6}),
        ("score_range", {"kind": "restedness", "score": 2.5}),
        ("withdrawn_shape", {"answer": "withdrawn", "event_at": None, "event_precision": None}),
        (
            "window_order",
            {"kind": "feeling_ill", "event_at": None, "window_start": AT, "window_end": BEGIN},
        ),
        ("label_kind", {"label_id": uuid4()}),
        ("not_self", {"supersedes_id": SELF, "id": SELF}),
        ("offset_range", {"utc_offset_minutes": 1440}),
    ],
)
async def test_database_refuses_misshapen_statements(sessions, check, changes):
    values = {
        "id": uuid4(),
        "kind": "caffeine",
        "answer": "value",
        "event_at": AT,
        "event_precision": "exact",
        "timezone": "UTC",
        "utc_offset_minutes": 0,
        **changes,
    }
    with pytest.raises(IntegrityError, match=f"ck_{model.ENTRIES}_{check}"):
        async with sessions.begin() as session:
            session.add(model.ContextJournalEntry(**values))
            await session.flush()


async def test_absent_unknown_and_not_entered_stay_distinct(client):
    absent = await post(client, ENTRIES, window(answer="absent"))
    unknown = await post(client, ENTRIES, window(kind="meal", answer="unknown"))
    result = await page(client, history=True)
    assert {row["kind"]: row["answer"] for row in result["entries"]} == {
        "caffeine": "absent",
        "meal": "unknown",
    }
    assert {row["id"] for row in result["history"]} == {absent["id"], unknown["id"]}
    assert (await page(client, start=AT, end=NOW))["entries"] == []
    for end in (BEGIN, BEGIN + timedelta(days=93)):
        response = await client.get(
            ENTRIES, params={"start": BEGIN.isoformat(), "end": end.isoformat()}
        )
        assert response.status_code == 422
        assert response.json() == {"detail": {"code": "range_invalid"}}


async def test_correction_chain_and_withdrawal(client):
    original = await post(
        client, ENTRIES, statement(event_at=(BEGIN - timedelta(hours=1)).isoformat())
    )
    correct = f"{ENTRIES}/{original['id']}/correct"
    assert await post(client, correct, statement(kind="meal"), 422) == {
        "detail": {"code": "kind_mismatch"}
    }
    edited = await post(client, correct, statement())
    assert edited["supersedes_id"] == original["id"]
    result = await page(client, history=True)
    assert result["entries"] == [edited]
    assert {row["id"] for row in result["history"]} == {original["id"], edited["id"]}
    assert await post(client, correct, statement(), 409) == {
        "detail": {"code": "already_corrected"}
    }
    withdraw = f"{ENTRIES}/{edited['id']}/withdraw"
    body = {"id": str(uuid4()), "timezone": "UTC"}
    removed = await post(client, withdraw, body)
    assert removed["answer"] == "withdrawn" and removed["event_at"] is None
    assert await post(client, withdraw, body, 200) == removed
    withdrawn_head = f"{ENTRIES}/{removed['id']}"
    assert await post(
        client, f"{withdrawn_head}/withdraw", {"id": str(uuid4()), "timezone": "UTC"}, 409
    ) == {"detail": {"code": "already_withdrawn"}}
    assert (await page(client))["history"] == []
    result = await page(client, history=True)
    assert result["entries"] == []
    assert {row["id"] for row in result["history"]} == {original["id"], edited["id"], removed["id"]}
    restored = await post(client, f"{withdrawn_head}/correct", statement())
    assert (await page(client))["entries"] == [restored]
    moved = statement(event_at=(NOW + timedelta(minutes=5)).isoformat())
    await post(client, f"{ENTRIES}/{restored['id']}/correct", moved)
    result = await page(client, history=True)
    assert result["entries"] == result["history"] == []
    assert len((await page(client, end=NOW + timedelta(minutes=6), history=True))["history"]) == 5


async def test_repeated_id_is_idempotent_and_conflicting_reuse_is_refused(client):
    body = statement()
    first = await post(client, ENTRIES, body)
    assert await post(client, ENTRIES, body, 200) == first
    offset = timezone_offset(AT, 2)
    assert await post(client, ENTRIES, {**body, "event_at": offset}, 200) == first
    assert await post(client, ENTRIES, {**body, "kind": "meal"}, 409) == {
        "detail": {"code": "id_reused"}
    }
    correction = f"{ENTRIES}/{body['id']}/correct"
    replacement = statement()
    second = await post(client, correction, replacement)
    assert await post(client, correction, replacement, 200) == second
    assert await post(client, ENTRIES, replacement, 409) == {"detail": {"code": "id_reused"}}


def timezone_offset(at, hours):
    from datetime import timezone

    return at.astimezone(timezone(timedelta(hours=hours))).isoformat()


async def test_offsets_across_daylight_saving_transitions(client):
    times_and_offsets = (
        ("2026-03-29T00:30:00Z", 60),
        ("2026-03-29T01:30:00Z", 120),
        ("2026-10-25T00:30:00Z", 120),
        ("2026-10-25T01:30:00Z", 60),
    )
    for iso, offset in times_and_offsets:
        row = await post(client, ENTRIES, statement(event_at=iso, timezone="Europe/Brussels"))
        assert row["event_at"] == iso and row["utc_offset_minutes"] == offset
    for kind, answer, expected in (("feeling_ill", "value", 120), ("meal", "unknown", 60)):
        body = window(
            kind=kind,
            answer=answer,
            timezone="Europe/Brussels",
            window_start=times_and_offsets[2][0],
            window_end=times_and_offsets[3][0],
            precision="exact" if answer == "value" else None,
        )
        assert (await post(client, ENTRIES, body))["utc_offset_minutes"] == expected


@pytest.mark.parametrize(
    "code,changes",
    [
        ("future_time", {"event_at": (NOW + timedelta(minutes=11)).isoformat()}),
        ("too_old", {"event_at": (NOW - timedelta(days=367)).isoformat()}),
        (
            "window_too_long",
            {
                "kind": "feeling_ill",
                "event_at": None,
                "window_start": (AT - timedelta(days=93)).isoformat(),
                "window_end": AT.isoformat(),
            },
        ),
        ("invalid_timezone", {"timezone": "Synthetic/Zone"}),
        ("invalid_timezone", {"timezone": "Europe"}),
        ("invalid_timezone", {"timezone": "posixrules"}),
        ("invalid_timezone", {"timezone": "localtime"}),
        ("invalid_input", {"event_at": "2026-12-03T00:00:00"}),
        ("invalid_input", {"id": "00000000-0000-0000-0000-000000000001"}),
        ("answer_not_allowed", {"kind": "restedness", "answer": "absent"}),
        ("field_not_allowed", {"label_id": str(uuid4())}),
        ("time_required", {"event_at": None}),
        ("window_required", {"answer": "unknown", "event_at": None, "precision": None}),
        ("score_required", {"kind": "restedness"}),
        ("score_range", {"kind": "restedness", "score": 6}),
        ("precision_required", {"precision": None}),
    ],
)
async def test_time_limits_and_codes(client, code, changes):
    assert await post(client, ENTRIES, statement(**changes), 422) == {"detail": {"code": code}}


async def test_labels_are_deduplicated_and_only_medication_takes_them(client):
    label = await post(client, LABELS, {"kind": "medication", "name": "  Fixture-e\u0301-qz7  "})
    assert label["name"] == "Fixture-é-qz7"
    assert await post(client, LABELS, {"kind": "medication", "name": "fixture-é-qz7"}, 200) == label
    response = await client.get(LABELS)
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"labels": [label]}
    medication = await post(client, ENTRIES, statement(kind="medication", label_id=label["id"]))
    assert medication["label_id"] == label["id"]
    assert await post(
        client, ENTRIES, statement(kind="medication", label_id=str(uuid4())), 422
    ) == {"detail": {"code": "unknown_label"}}
    assert await post(client, ENTRIES, statement(label_id=label["id"]), 422) == {
        "detail": {"code": "field_not_allowed"}
    }
    for name in ("", " " * 3, "q" * 41, "fixture\u200b-label"):
        assert await post(client, LABELS, {"kind": "medication", "name": name}, 422) == {
            "detail": {"code": "invalid_label", "field": "name"}
        }


async def test_values_and_label_names_never_reach_logs_or_errors(client, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    # The test-only driver logs its bound parameters at DEBUG. Production uses asyncpg.
    caplog.set_level(logging.WARNING, logger="aiosqlite")
    name = "fixture-label-qz7"
    value = AT.isoformat()
    label = await post(client, LABELS, {"kind": "medication", "name": name})
    original = statement(kind="medication", label_id=label["id"])
    row = await post(client, ENTRIES, original)
    correct = f"{ENTRIES}/{row['id']}/correct"
    edited = await post(client, correct, statement(kind="medication"))
    await post(
        client, f"{ENTRIES}/{edited['id']}/withdraw", {"id": str(uuid4()), "timezone": "UTC"}
    )

    errors = [
        await post(client, ENTRIES, {**original, "note": name}, 422),
        await post(client, ENTRIES, {**original, "timezone": name}, 409),
        await post(client, ENTRIES, statement(timezone=name), 422),
        await post(client, LABELS, {"kind": "medication", "name": name * 4}, 422),
        await post(client, f"{ENTRIES}/{uuid4()}/correct", statement(), 404),
        await post(client, correct, statement(kind="medication"), 409),
    ]

    async def broken_flush(self, objects=None):
        raise IntegrityError("synthetic", {"value": value}, ValueError(name))

    with monkeypatch.context() as scoped:
        scoped.setattr(AsyncSession, "flush", broken_flush)
        failure = await post(client, ENTRIES, statement(), 500)
    assert failure == {"detail": {"code": "storage_error"}}
    assert all(set(error["detail"]) <= {"code", "field"} for error in errors)
    for secret in (name, value, value.replace("+00:00", "Z")):
        assert secret not in repr([*errors, failure])
        assert secret not in caplog.text
        assert all(secret not in repr((record.args, record.__dict__)) for record in caplog.records)


async def assert_umay_journal_read_is_private(client, sessions, caplog, label):
    previous, current, withdrawn = [
        AT.replace(microsecond=part).isoformat() for part in (631741, 631742, 631743)
    ]
    medication = {"kind": "medication", "label_id": label["id"]}
    original = await post(client, ENTRIES, statement(event_at=previous, **medication))
    await post(
        client, f"{ENTRIES}/{original['id']}/correct", statement(event_at=current, **medication)
    )
    removed = await post(client, ENTRIES, statement(kind="alcohol", event_at=withdrawn))
    await post(
        client, f"{ENTRIES}/{removed['id']}/withdraw", {"id": str(uuid4()), "timezone": "UTC"}
    )

    mark = len(caplog.records)
    day = AT.date().isoformat()
    reply = await read_health(
        sessions,
        {"action": "context_journal", "start_date": day, "end_date": day, "timezone": "UTC"},
    )
    assert any(
        row["event_at"] == current and row["label"] == label["name"] for row in reply["entries"]
    )
    assert all(row["event_at"] not in (previous, withdrawn) for row in reply["entries"])
    # A record's own clock, thread and task numbers are digits too and can spell a fixture's
    # microsecond by chance; they are logging's bookkeeping and hold nothing of the journal.
    own = {"created", "msecs", "relativeCreated", "thread", "process", "taskName", "asctime"}
    for record in caplog.records[mark:]:
        fields = {key: value for key, value in record.__dict__.items() if key not in own}
        rendered = repr((record.getMessage(), record.args, fields))
        assert all(secret not in rendered for secret in ("631741", "631742", "631743", "withdrawn"))


async def test_label_debug_logs_and_exceptions_keep_names_private(
    application, client, sessions, capsys, caplog, monkeypatch
):
    name = "fixture-secret-label-ax8"
    seen = []

    @application.exception_handler(HTTPException)
    async def observe(request, error):
        seen.append((str(error), error.__cause__, error.__context__))
        return await http_exception_handler(request, error)

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    configure_logging("DEBUG")
    root.addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG, logger="sqlalchemy.engine.Engine")
    caplog.set_level(logging.DEBUG, logger="aiosqlite")
    logging.getLogger("app.context_journal.capture").debug("synthetic application control")
    async with sessions() as session:
        await session.execute(text("SELECT 71 AS synthetic_database_control"))

    label = await post(client, LABELS, {"kind": "medication", "name": name})
    assert await post(client, LABELS, {"kind": "medication", "name": name.upper()}, 200) == label
    response = await client.get(LABELS)
    assert response.status_code == 200 and response.json() == {"labels": [label]}
    await post(client, ENTRIES, statement(kind="medication", label_id=label["id"]))
    for rejected in (name * 2, name * 12, name + "\n", [name]):
        assert await post(client, LABELS, {"kind": "medication", "name": rejected}, 422) == {
            "detail": {"code": "invalid_label", "field": "name"}
        }
    assert await post(client, LABELS, {"kind": name, "name": name}, 422) == {
        "detail": {"code": "invalid_input"}
    }

    async def broken_insert(self, statement, *args, **kwargs):
        assert statement.is_insert
        raise IntegrityError("synthetic SQL", {"name": name}, ValueError(name))

    async def broken_commit(self):
        raise RuntimeError(name)

    for method, failure in (("scalars", broken_insert), ("commit", broken_commit)):
        with monkeypatch.context() as scoped:
            scoped.setattr(AsyncSession, method, failure)
            assert await post(client, LABELS, {"kind": "medication", "name": name + "-x"}, 500) == {
                "detail": {"code": "storage_error"}
            }
    assert (await client.get(LABELS)).json() == {"labels": [label]}
    await assert_umay_journal_read_is_private(client, sessions, caplog, label)
    assert len(seen) == 7
    assert all(name not in message and cause is context is None for message, cause, context in seen)
    stream = capsys.readouterr()
    assert "synthetic application control" in stream.out
    assert "synthetic_database_control" in stream.out
    assert any("synthetic application control" in record.getMessage() for record in caplog.records)
    assert any(
        record.name.startswith("sqlalchemy.engine")
        and "synthetic_database_control" in record.getMessage()
        for record in caplog.records
    )
    if sessions.kw["bind"].dialect.name == "sqlite":
        assert '"name": "aiosqlite"' in stream.out
        assert any(
            record.name == "aiosqlite" and "synthetic_database_control" in record.getMessage()
            for record in caplog.records
        )
    assert name not in (stream.out + stream.err + caplog.text).casefold()
    assert all(
        name not in repr((record.args, record.__dict__)).casefold() for record in caplog.records
    )


@pytest.mark.parametrize("read", READS)
async def test_journal_read_timeout_rolls_back_and_reports_the_existing_event(
    application, client, sessions, monkeypatch, caplog, read
):
    route, operation = read
    monkeypatch.delitem(application.dependency_overrides, get_session)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    rolled_back = []
    private = "synthetic-private-timeout-value"

    async def cancelled(session, *args):
        await session.execute(text("SELECT 1"))
        rollback = AsyncMock(wraps=session.rollback)
        monkeypatch.setattr(session, "rollback", rollback)
        rolled_back.append(rollback)
        raise DBAPIError("SELECT synthetic", {"value": private}, SimpleNamespace(sqlstate="57014"))

    monkeypatch.setattr(context_journal, operation, cancelled)
    with caplog.at_level(logging.INFO):
        response = await client.get(
            route, params={"start": BEGIN.isoformat(), "end": NOW.isoformat()}
        )
    assert response.status_code == 504
    assert response.json() == {"detail": TIMEOUT_DETAIL}
    assert response.headers["cache-control"] == "no-store"
    assert len(rolled_back) == 1
    rolled_back[0].assert_awaited_once()
    events = [row for row in caplog.records if getattr(row, "event", None) == "API_READ_TIMEOUT"]
    assert len(events) == 1
    assert (
        events[0].statement_timeout_seconds
        == application.state.settings.api_read_statement_timeout_seconds
    )
    assert private not in repr(events[0].__dict__)
    assert private not in caplog.text


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize("sql_failure", [False, True])
async def test_unexpected_journal_read_failure_has_no_value_or_exception_chain(
    application, client, monkeypatch, caplog, read, sql_failure
):
    route, operation = read
    private = "synthetic-private-row-value"
    seen = []

    @application.exception_handler(HTTPException)
    async def observe(request, error):
        seen.append((error.__cause__, error.__context__))
        return await http_exception_handler(request, error)

    async def fail(*args):
        if sql_failure:
            raise DBAPIError(
                "SELECT synthetic", {"value": private}, SimpleNamespace(sqlstate="40P01")
            )
        raise RuntimeError(private)

    monkeypatch.setattr(context_journal, operation, fail)
    response = await client.get(route, params={"start": BEGIN.isoformat(), "end": NOW.isoformat()})
    assert response.status_code == 500
    assert response.json() == {"detail": {"code": "storage_error"}}
    assert response.headers["cache-control"] == "no-store"
    assert seen == [(None, None)]
    assert private not in caplog.text
    (diagnostic,) = [row for row in caplog.records if row.name == context_journal.__name__]
    assert getattr(diagnostic, "sqlstate", None) == ("40P01" if sql_failure else None)
    assert private not in repr(diagnostic.__dict__)


async def test_rolled_back_journal_write_is_never_visible(sessions, monkeypatch):
    monkeypatch.setattr(service, "datetime", FixedDateTime)
    identity = uuid4()
    async with sessions() as writer, sessions() as observer:
        await observer.connection()  # Hold a different connection across the write.
        await service.record_statement(
            writer,
            identity,
            service.Statement(
                kind="meal", answer="value", event_at=AT, precision="exact", timezone="UTC"
            ),
        )
        assert await observer.get(model.ContextJournalEntry, identity) is None
        await writer.rollback()
    async with sessions() as observer:
        assert await observer.get(model.ContextJournalEntry, identity) is None


@pytest.mark.parametrize("days,end_days", [(92, 0), (93, 0), (366, 0), (367, 0), (400, 398)])
async def test_an_existing_open_illness_can_be_closed(client, monkeypatch, days, end_days):
    start = NOW - timedelta(days=days)
    end = NOW - timedelta(days=end_days) if end_days else AT

    class OpenClock(FixedDateTime):
        @classmethod
        def now(cls, tz=None):
            return (start + timedelta(hours=1)).astimezone(tz)

    opened = window(
        kind="feeling_ill", window_start=start.isoformat(), window_end=None, precision="exact"
    )
    monkeypatch.setattr(service, "datetime", OpenClock)
    first = await post(client, ENTRIES, opened)
    monkeypatch.setattr(service, "datetime", FixedDateTime)
    closure = {**opened, "id": str(uuid4()), "window_end": end.isoformat()}
    if end_days:
        for invalid_end, code in (
            (start, "window_required"),
            (NOW + timedelta(seconds=1), "future_time"),
        ):
            assert await post(
                client,
                f"{ENTRIES}/{first['id']}/correct",
                {**closure, "window_end": invalid_end.isoformat()},
                422,
            ) == {"detail": {"code": code}}
    corrected = await post(client, f"{ENTRIES}/{first['id']}/correct", closure)
    assert datetime.fromisoformat(corrected["window_start"]) == start
    assert datetime.fromisoformat(corrected["window_end"]) == end
    lower, upper = (end - timedelta(days=1), end) if end_days else (BEGIN, NOW)
    assert (await page(client, start=lower, end=upper, history=True))["entries"] == [corrected]
    if days > 92:
        code = "too_old" if days > 366 else "window_too_long"
        assert await post(client, ENTRIES, {**closure, "id": str(uuid4())}, 422) == {
            "detail": {"code": code}
        }


@pytest.mark.parametrize("score", [True, False, "3", 2.5, 3.0])
async def test_restedness_does_not_coerce_json_scores(client, score):
    assert await post(client, ENTRIES, statement(kind="restedness", score=score), 422) == {
        "detail": {"code": "invalid_input"}
    }
    valid = await post(client, ENTRIES, statement(kind="restedness", score=3))
    assert (await page(client))["entries"] == [valid]


async def test_casefolded_label_race_reuses_the_committed_winner(sessions, monkeypatch):
    barrier = asyncio.Barrier(2)
    lookup = service._label_by_key
    misses = 0

    async def look_up_together(session, key):
        nonlocal misses
        existing = await lookup(session, key)
        if misses < 2:
            assert existing is None
            misses += 1
            await barrier.wait()
        return existing

    async def add(name):
        async with sessions.begin() as session:
            return await service.add_label(session, "medication", name)

    monkeypatch.setattr(service, "_label_by_key", look_up_together)
    first, second = await asyncio.wait_for(
        asyncio.gather(add("Fixture-Straße-QZ7"), add("fixture-strasse-qz7")), timeout=10
    )
    assert first[0] == second[0]
    assert sorted([first[1], second[1]]) == [False, True]
    async with sessions() as session:
        assert await service.journal_labels(session) == [first[0]]


async def test_correction_races_return_one_winner_and_one_real_conflict(client):
    original = await post(client, ENTRIES, statement())
    route = f"{ENTRIES}/{original['id']}/correct"
    first, second = await asyncio.gather(
        client.post(route, json=statement()), client.post(route, json=statement())
    )
    assert sorted([first.status_code, second.status_code]) == [201, 409]
    assert next(reply for reply in (first, second) if reply.status_code == 409).json() == {
        "detail": {"code": "already_corrected"}
    }
    assert len((await page(client, history=True))["history"]) == 2


async def test_missing_and_self_referencing_targets_append_nothing(client):
    original = await post(client, ENTRIES, statement())
    missing = f"{ENTRIES}/{uuid4()}"
    existing = f"{ENTRIES}/{original['id']}"
    withdrawal = {"id": str(uuid4()), "timezone": "UTC"}
    for action, body in (("correct", statement()), ("withdraw", withdrawal)):
        assert await post(client, f"{missing}/{action}", body, 404) == {
            "detail": {"code": "not_found"}
        }
        assert await post(client, f"{existing}/{action}", {**body, "id": original["id"]}, 409) == {
            "detail": {"code": "id_reused"}
        }
    assert (await page(client, history=True))["history"] == [original]


async def test_database_refuses_broken_references_and_cycles(sessions):
    table = model.ContextJournalEntry.__table__
    original, first, second = uuid4(), uuid4(), uuid4()
    shape = {
        "kind": "caffeine",
        "answer": "value",
        "event_at": AT,
        "event_precision": "exact",
        "timezone": "UTC",
        "utc_offset_minutes": 0,
    }
    async with sessions.begin() as writer:
        await writer.execute(table.insert().values(**shape, id=original))
    for changes, error in (
        ([{"id": first, "supersedes_id": uuid4()}], "predecessor must already exist"),
        ([{"id": first, "supersedes_id": original, "kind": "meal"}], "same kind"),
        ([{"id": first, "kind": "medication", "label_id": uuid4()}], "label must already exist"),
        (
            [{"id": first, "supersedes_id": second}, {"id": second, "supersedes_id": first}],
            "predecessor must already exist",
        ),
    ):
        with pytest.raises(IntegrityError, match=error):
            async with sessions.begin() as writer:
                await writer.execute(table.insert().values([{**shape, **row} for row in changes]))
    async with sessions() as reader:
        assert (await reader.scalars(select(table.c.id))).all() == [original]


async def test_independent_connection_cannot_replace_journal_rows(sqlite_database_path, client):
    label = await post(client, LABELS, {"kind": "medication", "name": "fixture-label-qz7"})
    first = await post(client, ENTRIES, statement())
    second = await post(client, f"{ENTRIES}/{first['id']}/correct", statement())
    with closing(sqlite3.connect(sqlite_database_path)) as conn:
        assert conn.execute("PRAGMA recursive_triggers").fetchone() == (0,)
        for table, row, columns, selected in (
            (model.LABELS, label, "kind, name, name_key", "kind, 'fixture-changed', name_key"),
            (
                model.ENTRIES,
                second,
                "kind, answer, event_at, event_precision, timezone, "
                "utc_offset_minutes, supersedes_id",
                "kind, answer, event_at, event_precision, 'Etc/UTC', "
                "utc_offset_minutes, supersedes_id",
            ),
        ):
            original = conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            stored_id = row["id"].replace("-", "")
            new_id = uuid4().hex
            for insertion, suffix, identity in (
                ("INSERT OR REPLACE", "", stored_id),
                ("REPLACE", "", new_id),
                ("INSERT", " ON CONFLICT(id) DO UPDATE SET kind = excluded.kind", stored_id),
            ):
                with pytest.raises(sqlite3.IntegrityError, match="conflicting insert refused"):
                    conn.execute(
                        f"{insertion} INTO {table} (id, {columns}) "
                        f"SELECT ?, {selected} FROM {table} WHERE id = ?{suffix}",
                        (identity, stored_id),
                    )
                assert conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall() == original


async def test_database_refuses_fractional_offset_minutes(sessions):
    with pytest.raises(IntegrityError, match="offset_range"):
        async with sessions.begin() as session:
            session.add(
                model.ContextJournalEntry(
                    id=uuid4(),
                    kind="restedness",
                    score=3,
                    answer="value",
                    event_at=AT,
                    event_precision="exact",
                    timezone="UTC",
                    utc_offset_minutes=30.5,
                )
            )


async def test_csrf_cross_site_and_login_are_required(client, monkeypatch):
    response = await client.post(ENTRIES, headers={"X-HealthOS-Request": ""}, json=statement())
    assert response.status_code == 403
    response = await client.post(
        ENTRIES, headers={"Sec-Fetch-Site": "cross-site"}, json=statement()
    )
    assert response.status_code == 403
    response = await client.post(
        LABELS,
        headers={"Origin": "http://external.example"},
        json={"kind": "medication", "name": "fixture-label-qz7"},
    )
    assert response.status_code == 403

    monkeypatch.setattr(
        "app.main.get_settings", lambda: Settings(app_ui_token="fixture-token-" + "x" * 32)
    )
    application = create_app()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application),
            base_url="http://localhost",
            headers=HEADERS,
        ) as unauthed:
            assert (await unauthed.post(ENTRIES, json=statement())).status_code == 401
            assert (await unauthed.get(LABELS)).status_code == 401
    finally:
        await application.state.runtime.shutdown()


async def test_context_journal_tables_refuse_update_and_delete(sessions, client):
    await post(client, ENTRIES, statement())
    await post(client, LABELS, {"kind": "medication", "name": "fixture-label-qz7"})
    for table in model.TABLES:
        for sql in (f"UPDATE {table} SET kind = kind", f"DELETE FROM {table}"):
            with pytest.raises(DBAPIError, match=f"{table} keeps every record"):
                async with sessions.begin() as session:
                    await session.execute(text(sql))


async def test_verify_checks_the_context_journal_guards(sessions):
    async with sessions() as session:
        assert await verify_guards(session) == []
    trigger = f"{model.ENTRIES}_no_update"
    async with sessions.begin() as session:
        await session.execute(text(f"DROP TRIGGER {trigger}"))
    async with sessions() as session:
        assert await verify_guards(session) == [
            f"protective trigger missing: {model.ENTRIES}.{trigger}"
        ]


def test_model_and_migration_ddl_and_checks_are_the_same():
    migration = import_module(f"migrations.versions.{CONTEXT_JOURNAL}")
    assert migration.POSTGRESQL_DDL == model.POSTGRESQL_DDL
    assert migration.SQLITE_DDL == sqlite_guards.ddl(model)
    assert migration.ENTRY_CHECKS == model.ENTRY_CHECKS
    assert migration.LABEL_CHECKS == model.LABEL_CHECKS
    assert migration.REFERENCE_CHECKS == model.REFERENCE_CHECKS


@pytest.mark.parametrize("occupied", [model.ENTRIES, model.LABELS, None])
def test_the_migration_installs_guards_and_its_downgrade_keeps_entries(
    tmp_path, monkeypatch, occupied
):
    url = f"sqlite:///{tmp_path / 'journal.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    config = Config("alembic.ini")
    engine = create_engine(url)
    try:
        command.upgrade(config, APPLE_PACKAGES)
        command.upgrade(config, "head")
        command.check(config)
        guard_sql = (
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'trigger' "
            "AND tbl_name IN ('context_journal_labels', 'context_journal_entries') ORDER BY name"
        )
        with engine.begin() as conn:
            installed = conn.exec_driver_sql(guard_sql).all()
            assert {name: (table, sql) for name, table, sql in installed} == (
                sqlite_guards.definitions(model.GUARDS)
            )
            if occupied == model.LABELS:
                conn.execute(
                    model.ContextJournalLabel.__table__.insert(),
                    {
                        "kind": "medication",
                        "name": "fixture-label-qz7",
                        "name_key": b"fixture-label-qz7",
                    },
                )
            if occupied == model.ENTRIES:
                conn.execute(
                    model.ContextJournalEntry.__table__.insert(),
                    {
                        "id": uuid4(),
                        "kind": "caffeine",
                        "answer": "value",
                        "event_at": AT,
                        "event_precision": "exact",
                        "timezone": "UTC",
                        "utc_offset_minutes": 0,
                    },
                )
        if occupied:
            with pytest.raises(RuntimeError, match=f"{occupied} holds rows; downgrade refused"):
                command.downgrade(config, APPLE_PACKAGES)
            with engine.connect() as conn:
                assert set(model.TABLES) <= set(inspect(conn).get_table_names())
                assert (
                    conn.scalar(text("SELECT version_num FROM alembic_version")) == CONTEXT_JOURNAL
                )
                assert conn.scalar(select(func.count()).select_from(text(occupied))) == 1
                assert conn.exec_driver_sql(guard_sql).all() == installed
        else:
            command.downgrade(config, APPLE_PACKAGES)
            assert not set(model.TABLES) & set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
        get_settings.cache_clear()


async def test_multistep_downgrade_can_stop_at_apple_packages(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'downgrade.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    config = Config("alembic.ini")
    engine = create_async_engine(url.replace("sqlite:", "sqlite+aiosqlite:"))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        command.upgrade(config, "head")
        await run(sessions, chunks(xml()))
        async with sessions() as session:
            guards = [
                row
                for row in await package_guards(session)
                if row.name not in NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL
                and row.name not in PLUGIN_NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL
            ]
        with pytest.raises(
            RuntimeError, match="apple_import_packages holds rows; downgrade refused"
        ):
            command.downgrade(config, SLEEP_CHOICES)
        async with sessions() as session:
            connection = await session.connection()
            tables = await connection.run_sync(lambda conn: inspect(conn).get_table_names())
            assert not set(model.TABLES).intersection(tables)
            stamp = await session.scalar(text("SELECT version_num FROM alembic_version"))
            assert stamp == APPLE_PACKAGES
            assert await session.scalar(text("SELECT count(*) FROM apple_import_packages")) == 1
            assert await package_guards(session) == guards
    finally:
        await engine.dispose()
        get_settings.cache_clear()
