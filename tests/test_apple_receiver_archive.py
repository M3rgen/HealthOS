"""Phone receipt durability, normalized writes, retry and redaction on SQLite."""

import asyncio
import json
from hashlib import sha256

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from support.apple_import import HEAD, TAIL, count, record, run
from support.apple_receiver import AUTH, PRIVATE_VALUE, TOKEN, UI_TOKEN, build, client, payload

from app.core.receiver_endpoints import APPLE_RECEIVER_PATH as PATH
from app.models.apple import AppleImport, ApplePayload, AppleRawRecord, AppleSource
from app.models.health import Steps
from app.services.providers import apple_archive, apple_import, apple_normalize, apple_receiver

HEADER_MARKER = "Synthetic-Header-Canary"


@pytest.fixture
def sqlite_database_path(tmp_path):
    return tmp_path / "receiver.sqlite3"


async def assert_receipt(sessions, body):
    async with sessions() as session:
        (stored,) = await session.scalars(select(ApplePayload))
        assert stored.body == body
        assert stored.body_sha256 == sha256(body).hexdigest()
        assert stored.body_size == len(body)
        assert "authorization" not in stored.headers


@pytest.mark.parametrize(
    "form, counts",
    [
        ("invalid-parts", (0, 2, 0, 0)),
        ("mixed", (2, 1, 1, 1)),
        ("unsupported", (0, 0, 2, 0)),
        ("format-error", (0, 1, 0, 0)),
    ],
)
async def test_private_receiver_status_preserves_safe_counts_after_duplicate(
    monkeypatch, sessions, tmp_path, form, counts
):
    app, _ = build(monkeypatch, sessions, tmp_path)
    if form == "invalid-parts":
        data = {"metrics": PRIVATE_VALUE, "workouts": [{}]}
    elif form == "mixed":
        data = json.loads(payload())["data"]
        data["metrics"][0]["data"].append(False)
        data["metrics"].append({"name": PRIVATE_VALUE, "units": "count", "data": [{}]})
        data[HEADER_MARKER] = {}
    elif form == "unsupported":
        data = {HEADER_MARKER: [{}, {}]}
    else:
        data = PRIVATE_VALUE
    body = json.dumps({"data": data}).encode()
    keys = ("accepted", "invalid", "skipped", "normalization_skipped")
    expected = dict(zip(keys, counts, strict=True))
    async with client(app) as phone, client(app, "http://localhost") as local:
        first = await phone.post(PATH, headers=AUTH, content=body)
        assert first.status_code == (400 if form == "format-error" else 200)
        if first.status_code == 200:
            assert first.json() == {"status": "ok"}
        local.headers["Authorization"] = f"Bearer {UI_TOKEN}"
        status = await local.get("/api/apple/status")
        assert status.status_code == 200
        assert status.json()["imports"] == []
        [delivery] = status.json()["receiver"]
        assert delivery["summary"] == expected
        assert delivery["error"] == ("format" if form == "format-error" else None)
        assert delivery["status"] == ("failed" if form == "format-error" else "done")
        assert all(value not in status.text for value in (PRIVATE_VALUE, HEADER_MARKER, "32107"))
        duplicate = await phone.post(PATH, headers=AUTH, content=body)
        assert duplicate.status_code == 200 and duplicate.json() == {"status": "duplicate"}
        assert (await local.get("/api/apple/status")).json() == status.json()
    await assert_receipt(sessions, body)
    async with sessions() as session:
        summary = await session.scalar(select(AppleImport.summary))
        assert set(summary) == {"payload_id", *expected}
        assert {name: summary[name] for name in expected} == expected


async def test_private_receiver_history_is_bounded_and_omits_legacy_details(
    monkeypatch, sessions, tmp_path
):
    app, _ = build(monkeypatch, sessions, tmp_path)
    async with sessions.begin() as session:
        for index in range(12):
            row = await apple_archive.start_import(session, channel="hae", origin="receiver")
            await apple_archive.finish_import(
                session,
                row,
                error=PRIVATE_VALUE,
                summary={HEADER_MARKER: 1, "accepted": index, "invalid": PRIVATE_VALUE},
            )
    async with client(app, "http://localhost") as local:
        report = await local.get(
            "/api/apple/status", headers={"Authorization": f"Bearer {UI_TOKEN}"}
        )
    assert report.status_code == 200
    assert PRIVATE_VALUE not in report.text and HEADER_MARKER not in report.text
    deliveries = report.json()["receiver"]
    assert [item["summary"] for item in deliveries] == [
        {"accepted": index} for index in range(11, 1, -1)
    ]
    assert {item["error"] for item in deliveries} == {"unknown"}


@pytest.mark.parametrize("sources", ["apple", "apple,google"])
async def test_body_is_already_committed_during_parse_and_duplicate_writes_no_rows(
    monkeypatch, sessions, tmp_path, sources
):
    # The original bytes exceed Google's default 2 MiB limit in both source selections.
    body = payload() + b" " * (2 * 1024**2)
    app, _ = build(monkeypatch, sessions, tmp_path, healthos_sources=sources)
    original = apple_receiver._parse
    attempts = []

    # Observe the stored receipt at the parser boundary through another transaction.
    async def checked(raw, headers):
        await assert_receipt(sessions, body)
        attempts.append(True)
        return await original(raw, headers)

    monkeypatch.setattr(apple_receiver, "_parse", checked)
    async with client(app) as phone:
        headers = AUTH | {"Automation-Name": HEADER_MARKER, "Automation-Aggregation": "day"}
        first = await phone.post(PATH, headers=headers, content=body)
        duplicate = await phone.post(PATH, headers=AUTH, content=body)
    assert first.status_code == duplicate.status_code == 200
    assert first.json() == {"status": "ok"} and duplicate.json() == {"status": "duplicate"}
    assert attempts == [True]
    assert await count(sessions, ApplePayload) == await count(sessions, AppleImport) == 1
    assert await count(sessions, AppleRawRecord) == await count(sessions, Steps) == 1
    async with sessions() as session:
        assert (await session.scalar(select(AppleRawRecord.body)))["aggregation"] == "day"
        assert (await session.scalar(select(ApplePayload.headers)))[
            "automation-name"
        ] == HEADER_MARKER


@pytest.mark.parametrize(
    "body",
    [
        b'{"data": "Synthetic-Canary-2119"',
        payload(PRIVATE_VALUE + "\x00"),
        b'{"data":{"\\u0000":[]}}',
    ],
)
async def test_invalid_json_or_decoded_nul_stays_in_raw_receipt(
    monkeypatch, sessions, tmp_path, capsys, body
):
    app, _ = build(monkeypatch, sessions, tmp_path)
    async with client(app) as phone:
        reply = await phone.post(
            PATH, headers=AUTH | {"Automation-Name": HEADER_MARKER}, content=body
        )
        again = await phone.post(PATH, headers=AUTH, content=body)
    assert reply.status_code == 400 and again.json() == {"status": "duplicate"}
    assert reply.json() == {"detail": "Health Auto Export gövdesi geçersiz."}
    assert "no-store" == reply.headers["cache-control"]
    await assert_receipt(sessions, body)
    assert await count(sessions, AppleRawRecord) == await count(sessions, Steps) == 0
    async with sessions() as session:
        (item,) = await session.scalars(select(AppleImport))
        assert (item.status, item.error) == ("failed", "format")
    captured = capsys.readouterr()
    for value in (PRIVATE_VALUE, TOKEN, HEADER_MARKER, "32107"):
        assert value not in reply.text and value not in captured.out + captured.err


async def test_normalization_failure_keeps_only_receipt_then_resumes(
    monkeypatch, sessions, tmp_path, capsys
):
    app, _ = build(monkeypatch, sessions, tmp_path)
    original = apple_normalize.normalize_records

    async def fail(session, records):
        await original(session, records)
        raise OperationalError("internal-SQL", {"fixture": TOKEN}, ValueError(PRIVATE_VALUE))

    body = payload()
    monkeypatch.setattr(apple_normalize, "normalize_records", fail)
    async with client(app) as phone:
        headers = AUTH | {"Automation-Name": HEADER_MARKER, "Automation-Aggregation": "hour"}
        reply = await phone.post(PATH, headers=headers, content=body)
        assert reply.status_code == 503 and reply.headers["retry-after"] == "30"
        await assert_receipt(sessions, body)
        for table in (AppleRawRecord, AppleImport, Steps, AppleSource):
            assert await count(sessions, table) == 0
        captured = capsys.readouterr()
        logs = captured.out + captured.err
        for value in (PRIVATE_VALUE, TOKEN, HEADER_MARKER, "internal-SQL", "32107"):
            assert value not in reply.text and value not in logs
        assert "APPLE_RECEIVER_ARCHIVE_UNAVAILABLE" in logs
        monkeypatch.setattr(apple_normalize, "normalize_records", original)
        retry = await phone.post(PATH, headers=AUTH, content=body)
    assert retry.status_code == 200 and retry.json() == {"status": "ok"}
    async with sessions() as session:
        assert (await session.scalar(select(AppleRawRecord.body)))["aggregation"] == "hour"
    assert await count(sessions, ApplePayload) == await count(sessions, Steps) == 1


async def test_active_file_import_keeps_phone_receipt_and_phone_can_retry(
    monkeypatch, sessions, tmp_path
):
    app, _ = build(monkeypatch, sessions, tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    async def export():
        yield HEAD + record()
        started.set()
        await release.wait()
        yield TAIL

    body = payload()
    async with client(app) as phone:
        async with asyncio.TaskGroup() as group:
            imported = group.create_task(run(sessions, export()))
            try:
                await asyncio.wait_for(started.wait(), 5)
                busy = await phone.post(PATH, headers=AUTH, content=body)
                assert busy.status_code == 503 and busy.headers["retry-after"] == "30"
                await assert_receipt(sessions, body)
                assert await count(sessions, AppleImport) == 1
                assert await count(sessions, AppleRawRecord) == 0
            finally:
                release.set()
        assert imported.result()["status"] == "done"
        assert (await phone.post(PATH, headers=AUTH, content=body)).json() == {"status": "ok"}
    assert await count(sessions, ApplePayload) == 1
    assert await count(sessions, AppleImport) == await count(sessions, Steps) == 2


async def test_completed_duplicate_succeeds_while_file_owner_is_busy(
    monkeypatch, sessions, tmp_path
):
    app, _ = build(monkeypatch, sessions, tmp_path)
    body = payload()
    async with client(app) as phone:
        assert (await phone.post(PATH, headers=AUTH, content=body)).json() == {"status": "ok"}
        async with apple_import.apple_ownership(sessions) as owner:
            assert owner is not None
            reply = await phone.post(PATH, headers=AUTH, content=body)
    assert reply.status_code == 200 and reply.json() == {"status": "duplicate"}
    assert await count(sessions, ApplePayload) == await count(sessions, AppleImport) == 1


async def test_pending_count_and_replay_exclude_only_bodies_with_their_own_receipt(
    monkeypatch, sessions, tmp_path
):
    app, _ = build(monkeypatch, sessions, tmp_path)
    async with client(app) as phone, client(app, "http://localhost") as local:
        local.headers["Authorization"] = f"Bearer {UI_TOKEN}"
        accepted = await phone.post(PATH, headers=AUTH, content=payload())
        assert accepted.status_code == 200
        async with apple_import.apple_ownership(sessions) as owner:
            assert owner is not None
            waiting = await phone.post(PATH, headers=AUTH, content=b'{"data":')
            assert waiting.status_code == 503
            status = (await local.get("/api/apple/status")).json()
            assert status["pending_payloads"] == 1 and len(status["receiver"]) == 1
            with pytest.raises(apple_import.ImportBusy):
                await apple_receiver.replay_pending(sessions)
        assert await apple_receiver.replay_pending(sessions) == {"processed": 0, "invalid": 1}
        complete = (await local.get("/api/apple/status")).json()
        assert complete["pending_payloads"] == 0
        assert [row["status"] for row in complete["receiver"]] == ["failed", "done"]
    assert await count(sessions, ApplePayload) == await count(sessions, AppleImport) == 2
    assert await count(sessions, AppleRawRecord) == await count(sessions, Steps) == 1
