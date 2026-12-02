"""Public Apple authorization and limits before the first receive or database write."""

import asyncio
import os
import tracemalloc
from unittest.mock import AsyncMock, Mock

import pytest
from support.apple_import import count
from support.apple_receiver import AUTH, GOOGLE_AUTH, PHONE, TOKEN, UI_TOKEN, build, client, payload

from app.api import apple_receiver
from app.core.auth import COOKIE_NAME
from app.core.receiver_endpoints import APPLE_RECEIVER_PATH as PATH
from app.models.apple import AppleImport, ApplePayload, AppleRawRecord
from app.services.providers import apple_receiver as receiver_service

MIB = 1024**2
OTHER_TOKEN = "fixture-apple-receiver-rotated-never-live-534"
OTHER_AUTH = {"Authorization": f"Bearer {OTHER_TOKEN}"}


async def unread():
    pytest.fail("the receiver read the body before rejecting the request")
    yield b""


@pytest.mark.parametrize(
    "change",
    [
        {"apple_receiver_enabled": False},
        {"healthos_sources": "none"},
        {"apple_receiver_token_file": None},
        {"apple_receiver_endpoint_uri": None},
    ],
)
async def test_route_absent_unless_all_activation_conditions_hold(
    monkeypatch, sessions, tmp_path, change
):
    app, _ = build(monkeypatch, sessions, tmp_path, **change)
    assert all(getattr(route, "path", None) != PATH for route in app.routes)
    async with client(app, "http://localhost") as local, client(app, PHONE) as public:
        assert (await local.post(PATH, headers=AUTH, content=unread())).status_code == 404
        assert (await public.post(PATH, headers=AUTH, content=unread())).status_code == 400
    assert await count(sessions, ApplePayload) == 0


@pytest.mark.parametrize(
    "contents", [None, b"short", b"x" * 2000, b"\xff", b" space is invalid ", "fifo", "link"]
)
async def test_configured_unusable_token_fails_closed(monkeypatch, sessions, tmp_path, contents):
    app, file = build(monkeypatch, sessions, tmp_path)
    file.unlink()
    if contents == "fifo":
        os.mkfifo(file)
    elif contents == "link":
        target = file.with_suffix(".target")
        target.write_text(TOKEN)
        file.symlink_to(target)
    elif isinstance(contents, bytes):
        file.write_bytes(contents)
    async with client(app) as phone:
        reply = await phone.post(PATH, headers=AUTH, content=unread())
    assert reply.status_code == 503 and TOKEN not in reply.text
    assert await count(sessions, ApplePayload) == 0


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [("Authorization", f"Bearer {UI_TOKEN}")],
        [("Authorization", GOOGLE_AUTH)],
        [("Authorization", f"Basic {TOKEN}")],
        [("Authorization", f"Bearer  {TOKEN}")],
        [("Authorization", f"Bearer {TOKEN} ")],
        [("Authorization", f"Bearer {TOKEN}, Bearer {TOKEN}")],
        [("Authorization", f"Bearer {TOKEN}"), ("Authorization", f"Bearer {TOKEN}")],
    ],
)
async def test_ui_session_and_malformed_credentials_do_not_authorize(
    monkeypatch, sessions, tmp_path, headers
):
    app, _ = build(monkeypatch, sessions, tmp_path)
    cookie = f"{COOKIE_NAME}={app.state.ui_sessions.issue()}"
    async with client(app) as phone:
        reply = await phone.post(PATH, headers=[*headers, ("Cookie", cookie)], content=unread())
    assert reply.status_code == 401
    assert await count(sessions, ApplePayload) == 0


@pytest.mark.parametrize("collision", [UI_TOKEN, GOOGLE_AUTH.split()[1], GOOGLE_AUTH])
async def test_configured_token_must_be_dedicated(monkeypatch, sessions, tmp_path, collision):
    app, file = build(monkeypatch, sessions, tmp_path)
    file.write_text(collision)
    async with client(app) as phone:
        assert (await phone.post(PATH, content=unread())).status_code == 503


async def test_apple_bearer_cannot_open_private_api_or_google(monkeypatch, sessions, tmp_path):
    google = "https://google-fixture.example"
    app, _ = build(
        monkeypatch,
        sessions,
        tmp_path,
        healthos_sources="google,apple",
        google_health_webhook_endpoint_uri=google + "/webhooks/google-health",
    )
    monkeypatch.setattr(app.state.runtime.webhook_status, "record", AsyncMock())
    async with client(app, "http://localhost") as local, client(app, google) as external:
        assert (await local.get("/api/apple/status", headers=AUTH)).status_code == 401
        reply = await external.post("/webhooks/google-health", headers=AUTH, content=unread())
        assert reply.status_code == 401


@pytest.mark.parametrize("length", [None, "1", str(MIB)])
async def test_stream_enforces_apple_ceiling_even_underreported(
    monkeypatch, sessions, tmp_path, length
):
    app, _ = build(monkeypatch, sessions, tmp_path, apple_receiver_max_body_bytes=MIB)
    headers = AUTH | ({"Content-Length": length} if length else {})

    async def stream():
        yield b"x" * (MIB // 2)
        yield b"x" * (MIB // 2 + 1)
        pytest.fail("receiver kept consuming after crossing the body limit")

    async with client(app) as phone:
        assert (await phone.post(PATH, headers=headers, content=stream())).status_code == 413
    assert await count(sessions, ApplePayload) == 0


@pytest.mark.parametrize(("length", "status"), [(str(MIB + 1), 413), ("-1", 400), ("1, 1", 400)])
async def test_declared_length_is_screened_without_reading(
    monkeypatch, sessions, tmp_path, length, status
):
    app, _ = build(monkeypatch, sessions, tmp_path, apple_receiver_max_body_bytes=MIB)
    async with client(app) as phone:
        reply = await phone.post(PATH, headers=AUTH | {"Content-Length": length}, content=unread())
    assert reply.status_code == status


async def test_oversized_length_allocates_no_body_buffer_before_authentication(
    monkeypatch, sessions, tmp_path
):
    app, _ = build(monkeypatch, sessions, tmp_path)
    at_limit = {"Content-Length": str(32 * MIB)}
    over_limit = {"Content-Length": str(32 * MIB + 1)}
    async with client(app) as phone:
        tracemalloc.start()
        try:
            denied = await phone.post(PATH, headers=at_limit, content=unread())
            denied_oversized = await phone.post(PATH, headers=over_limit, content=unread())
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert denied.status_code == denied_oversized.status_code == 401
        assert peak < 2 * MIB
        accepted_auth = await phone.post(PATH, headers=over_limit | AUTH, content=unread())
        assert accepted_auth.status_code == 413
    assert await count(sessions, ApplePayload) == 0


@pytest.mark.parametrize("headers", [{}, OTHER_AUTH], ids=["no-credential", "wrong-bearer"])
async def test_unauthorized_burst_leaves_the_default_delivery_quota(
    monkeypatch, sessions, tmp_path, headers
):
    app, _ = build(monkeypatch, sessions, tmp_path)
    body = payload()
    async with client(app) as phone:
        for _ in range(30):
            assert (await phone.post(PATH, headers=headers, content=unread())).status_code == 401
        refused = await phone.post(PATH, headers=headers, content=unread())
        assert refused.status_code == 429
        accepted = await phone.post(PATH, headers=AUTH, content=body)
        assert accepted.status_code == 200 and accepted.json() == {"status": "ok"}
        for _ in range(29):
            duplicate = await phone.post(PATH, headers=AUTH, content=body)
            assert duplicate.status_code == 200 and duplicate.json() == {"status": "duplicate"}
        token_read = Mock(side_effect=AssertionError("both budgets are exhausted"))
        monkeypatch.setattr(apple_receiver, "read_receiver_token", token_read)
        refused = await phone.post(PATH, headers=AUTH, content=unread())
        assert refused.status_code == 429 and 1 <= int(refused.headers["retry-after"]) <= 60
        token_read.assert_not_called()
    assert await count(sessions, ApplePayload) == 1


async def test_token_rotation_is_immediate_and_does_not_reset_budgets(
    monkeypatch, sessions, tmp_path
):
    app, path = build(monkeypatch, sessions, tmp_path, apple_receiver_requests_per_minute=2)
    replacement = path.with_suffix(".next")
    replacement.write_text(OTHER_TOKEN + "\n")
    replacement.chmod(0o600)
    async with client(app) as phone:
        assert (await phone.post(PATH, headers=AUTH, content=payload())).status_code == 200
        assert (await phone.post(PATH, headers=OTHER_AUTH, content=unread())).status_code == 401
        assert (await phone.post(PATH, headers=OTHER_AUTH, content=unread())).status_code == 401
        replacement.replace(path)
        assert (await phone.post(PATH, headers=AUTH, content=unread())).status_code == 429
        assert (await phone.post(PATH, headers=OTHER_AUTH, content=payload())).json() == {
            "status": "duplicate"
        }
        assert (await phone.post(PATH, headers=OTHER_AUTH, content=unread())).status_code == 429
    assert await count(sessions, ApplePayload) == 1


@pytest.mark.parametrize("sources", ["apple", "apple,google"])
async def test_missing_bearer_budget_precedes_token_read_compare_and_body(
    monkeypatch, sessions, tmp_path, sources
):
    app, _ = build(
        monkeypatch,
        sessions,
        tmp_path,
        healthos_sources=sources,
        apple_receiver_requests_per_minute=3,
        webhook_requests_per_minute=1,
    )
    async with client(app) as phone:
        for _ in range(3):
            assert (await phone.post(PATH, content=unread())).status_code == 401
        token_read = Mock(side_effect=AssertionError("rate refusal accessed the token file"))
        compare = Mock(side_effect=AssertionError("rate refusal compared a token"))
        monkeypatch.setattr(apple_receiver, "read_receiver_token", token_read)
        monkeypatch.setattr(apple_receiver, "token_matches", compare)
        refused = await phone.post(PATH, content=unread())
        assert refused.status_code == 429
        assert 1 <= int(refused.headers["retry-after"]) <= 60
        token_read.assert_not_called()
        compare.assert_not_called()
    assert await count(sessions, ApplePayload) == 0


@pytest.mark.parametrize("hold_at", ["stream", "processing"])
async def test_single_delivery_rejects_overlap_before_reading_body(
    monkeypatch, sessions, tmp_path, hold_at
):
    app, _ = build(monkeypatch, sessions, tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    original = receiver_service.receive_hae
    body = payload()

    async def hold():
        entered.set()
        await release.wait()

    async def stream():
        yield body[:1]
        if hold_at == "stream":
            await hold()
        yield body[1:]

    async def receive(sessions, body, headers):
        if hold_at == "processing":
            await hold()
        return await original(sessions, body, headers)

    monkeypatch.setattr(receiver_service, "receive_hae", receive)
    async with client(app) as phone:
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            first = group.create_task(phone.post(PATH, headers=AUTH, content=stream()))
            await entered.wait()
            assert (await phone.post(PATH, content=unread())).status_code == 401
            busy = await phone.post(PATH, headers=AUTH, content=unread())
            assert busy.status_code == 503 and busy.headers["retry-after"] == "30"
            assert await count(sessions, ApplePayload) == 0
            release.set()
        assert first.result().json() == {"status": "ok"}
        retry = await phone.post(PATH, headers=AUTH, content=body)
        assert retry.status_code == 200 and retry.json() == {"status": "duplicate"}


async def test_incomplete_body_times_out_and_releases_the_delivery_slot(
    monkeypatch, sessions, tmp_path
):
    app, _ = build(monkeypatch, sessions, tmp_path)
    monkeypatch.setattr(apple_receiver, "BODY_READ_TIMEOUT_SECONDS", 0.05)
    body = payload()
    received_prefix = False
    cancelled = asyncio.Event()

    async def stalled_receive():
        nonlocal received_prefix
        if not received_prefix:
            received_prefix = True
            return {"type": "http.request", "body": body[:5], "more_body": True}
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    async def slow_app(scope, receive, send):
        await app(scope, stalled_receive, send)

    async with client(slow_app) as slow, client(app) as phone, asyncio.timeout(5):
        timed_out = await slow.post(PATH, headers=AUTH, content=body)
        assert timed_out.status_code == 408 and cancelled.is_set()
        assert timed_out.json() == {"detail": "İstek gövdesi zamanında tamamlanmadı."}
        assert timed_out.headers["cache-control"] == "no-store"
        for table in (ApplePayload, AppleRawRecord, AppleImport):
            assert await count(sessions, table) == 0
        accepted = await phone.post(PATH, headers=AUTH, content=body)
        assert accepted.status_code == 200 and accepted.json() == {"status": "ok"}
        for table in (ApplePayload, AppleRawRecord, AppleImport):
            assert await count(sessions, table) == 1
