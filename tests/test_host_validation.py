from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import main
from app.core.config import Settings
from app.core.receiver_endpoints import APPLE_RECEIVER_PATH
from app.google_health.webhook import WebhookVerificationError


@pytest.fixture
def application(monkeypatch, tmp_path):
    token_file = tmp_path / "receiver"
    token_file.write_text("fixture-host-policy-token-value-667")
    settings = Settings(
        _env_file=None,
        healthos_sources="google,apple",
        codex_bridge_token=None,
        google_health_webhook_endpoint_uri="https://hooks.example/webhooks/google-health",
        google_health_webhook_authorization="Bearer local-test",
        apple_receiver_enabled=True,
        apple_receiver_token_file=token_file,
        apple_receiver_endpoint_uri="https://phone.example:8443" + APPLE_RECEIVER_PATH,
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(
        main,
        "build_runtime",
        lambda *_: SimpleNamespace(webhook_status=SimpleNamespace(record=AsyncMock())),
    )
    application = main.create_app()

    @application.get("/host-probe")
    async def probe():
        return {"reached": True}

    return application


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "LOCALHOST:8000",
        "127.0.0.1:5174",
        "[::1]:8000",
        # Own cookie jar, apart from other localhost servers (see DEPLOYMENT.md).
        "healthos.localhost:8000",
        "HealthOS.localhost",
    ],
)
async def test_local_http_control(application, host):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://localhost"
    ) as client:
        response = await client.get("/host-probe", headers={"Host": host})
    assert response.status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "attacker.example:8000",
        "localhost.attacker.example",
        "healthos.localhost.attacker.example",
        "other.localhost:8000",
        "localhost@attacker.example",
        "localhost:8000@attacker.example",
        "localhost:8000:evil",
        "%6cocalhost",
        "localhost:65536",
        "localhost:",
        "[::1]evil",
        "0.0.0.0",
        "2130706433",
        "127.1",
        "0x7f000001",
        "attacker@localhost",
        "localhost,attacker.example",
        " localhost",
        "localhost/",
        "localhost\\attacker.example",
        "localhost?attacker.example",
        "localhost#attacker.example",
        "",
    ],
)
async def test_untrusted_http_host_rejected(application, host):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://localhost"
    ) as client:
        response = await client.get("/host-probe", headers={"Host": host})
    assert response.status_code == 400


async def test_duplicate_host_rejected(application):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://localhost"
    ) as client:
        response = await client.get(
            "/host-probe", headers=[("Host", "localhost"), ("Host", "attacker.example")]
        )
    assert response.status_code == 400


@pytest.mark.parametrize("host", ["attacker.example:8000", "hooks.example", "phone.example:8443"])
@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/api/apple/import"),
        ("GET", "/api/apple/status"),
        ("GET", "/api/apple/imports/1/package"),
        ("GET", "/api/dashboard"),
        ("GET", "/api/dashboard/export.csv"),
        ("POST", "/api/dashboard/measurements"),
        ("POST", "/api/context-journal/entries"),
        ("GET", "/api/context-journal/labels"),
        ("POST", "/sync/all"),
        ("POST", "/backfill/start"),
    ],
)
async def test_private_routes_reject_nonlocal_hosts_before_dependencies(
    application, host, method, path
):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://localhost"
    ) as client:
        response = await client.request(method, path, headers={"Host": host})
    assert response.status_code == 400


async def test_missing_host_and_forwarded_headers_do_not_grant_access(application):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://localhost"
    ) as client:
        request = client.build_request("GET", "/host-probe")
        del request.headers["host"]
        assert (await client.send(request)).status_code == 400
        response = await client.get(
            "/host-probe",
            headers={
                "Host": "attacker.example",
                "X-Forwarded-Host": "localhost",
                "Forwarded": "host=localhost",
            },
        )
        assert response.status_code == 400


async def websocket_messages(application, host, origin):
    messages = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        messages.append(message)

    await application(
        {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": "/api/codex/chat",
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", host.encode()), (b"origin", origin.encode())],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8000),
            "subprotocols": [],
        },
        receive,
        send,
    )
    return messages


@pytest.mark.parametrize("host", ["attacker.example:8000", "hooks.example"])
async def test_matching_attacker_origin_cannot_open_chat(application, host):
    messages = await websocket_messages(application, host, f"http://{host}")
    assert messages == [{"type": "websocket.close", "code": 1008, "reason": "Invalid host"}]


async def test_local_chat_still_checks_origin(application):
    messages = await websocket_messages(application, "localhost:8000", "http://localhost:8000")
    assert messages[0]["type"] == "websocket.accept"
    rejected = await websocket_messages(application, "localhost:8000", "http://attacker.example")
    assert rejected[0]["type"] == "websocket.close"
    assert rejected[0]["code"] == 1008


async def test_public_host_only_allows_authenticated_webhook_post(application):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="https://hooks.example"
    ) as client:
        authorized = await client.post(
            "/webhooks/google-health",
            json={"type": "verification"},
            headers={"Authorization": "Bearer local-test"},
        )
        unauthorized = await client.post("/webhooks/google-health", json={"type": "verification"})
        private = await client.get("/host-probe")
        wrong_method = await client.get("/webhooks/google-health")
        redirect = await client.post("/webhooks/google-health/", json={"type": "verification"})
    assert authorized.status_code == 201
    assert unauthorized.status_code == 401
    assert private.status_code == wrong_method.status_code == redirect.status_code == 400


async def test_public_webhook_keeps_signature_validation(application):
    runtime = application.state.runtime
    runtime.webhook_verifier = SimpleNamespace(verify=AsyncMock())
    runtime.webhook_processor = SimpleNamespace(
        ingest_verified=AsyncMock(
            return_value=SimpleNamespace(
                batch_hash="test", element_count=1, inserted=True, should_process=False
            )
        )
    )
    headers = {
        "Authorization": "Bearer local-test",
        "GOOGLE-HEALTH-API-SIGNATURE": "signed",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="https://hooks.example"
    ) as client:
        response = await client.post("/webhooks/google-health", json={"data": {}}, headers=headers)
        assert response.status_code == 204
        runtime.webhook_verifier.verify.assert_awaited_once()
        runtime.webhook_processor.ingest_verified.assert_awaited_once()
        runtime.webhook_verifier.verify.side_effect = WebhookVerificationError("Invalid signature")
        invalid = await client.post("/webhooks/google-health", json={"data": {}}, headers=headers)
        assert invalid.status_code == 401
        assert runtime.webhook_processor.ingest_verified.await_count == 1


async def test_apple_has_only_its_own_literal_public_post(application):
    authority = "phone.example:8443"
    path = APPLE_RECEIVER_PATH
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url=f"https://{authority}"
    ) as client:
        matched = await client.post(path, headers={"Host": authority.upper()})
        assert matched.status_code == 401 and "set-cookie" not in matched.headers
        for method, url, headers in (
            ("GET", path, []),
            ("OPTIONS", path, []),
            ("POST", path, [("Host", "hooks.example")]),
            ("POST", path, [("Host", "localhost")]),
            ("POST", path, [("Host", "phone.example"), ("X-Forwarded-Host", authority)]),
            ("POST", path, [("Host", authority), ("Host", authority)]),
            ("POST", path, [("Connection", "keep-alive, Upgrade")]),
            ("POST", "/webhooks/%61pple-health", []),
            ("POST", path + "/", []),
            ("POST", path + "?fixture=1", []),
            ("POST", "/webhooks/google-health", []),
            ("GET", "/health/live", []),
            ("GET", "/login", []),
        ):
            response = await client.request(method, url, headers=headers)
            assert response.status_code == 400 and "location" not in response.headers


async def test_core_apple_path_never_uses_a_plugin_grant():
    from app.core.host_validation import PublicWebhookPolicy

    grant = SimpleNamespace(endpoint="https://phone.example" + APPLE_RECEIVER_PATH)
    lookup = AsyncMock(return_value=grant)
    scope = {
        "type": "http",
        "method": "POST",
        "path": APPLE_RECEIVER_PATH,
        "raw_path": APPLE_RECEIVER_PATH.encode(),
        "headers": [(b"host", b"phone.example")],
    }
    assert await PublicWebhookPolicy(receiver_lookup=lookup).admit(scope) is None
    policy = PublicWebhookPolicy(apple_endpoint=grant.endpoint, receiver_lookup=lookup)
    admitted = await policy.admit(scope)
    assert admitted is not None and admitted.grant is None
    lookup.assert_not_awaited()


@pytest.mark.parametrize("token", [None, "synthetic-ui"])
@pytest.mark.parametrize("layers", ["host", "auth", "both"])
@pytest.mark.parametrize("receiver_host", ["Google.Example:443", "Phone.Example:8443"])
async def test_public_grant_is_scoped_to_one_request(token, layers, receiver_host):
    from starlette.responses import Response

    from app.core.auth import COOKIE_NAME, SessionStore, UITokenMiddleware
    from app.core.host_validation import (
        ADMISSION_KEY,
        HostValidationMiddleware,
        PublicWebhookPolicy,
    )
    from app.core.security_headers import SecurityHeadersMiddleware, app_policy

    path = "/webhooks/phone"
    google = "/webhooks/google-health"
    authority = receiver_host.lower().removesuffix(":443")
    endpoint = f"https://{authority}{path}"
    grant = SimpleNamespace(endpoint=endpoint)
    lookup = AsyncMock(return_value=grant)
    policy = PublicWebhookPolicy("https://google.example" + google, lookup)
    sessions = SessionStore()
    ui_cookie = sessions.issue()

    async def handler(scope, receive, send):
        # Dispatch sees the same grant and still performs the handler's own auth.
        admission = scope[ADMISSION_KEY]
        assert admission.endpoint.endswith(scope["path"])
        if scope["path"] == path:
            assert admission.grant is grant
        else:
            assert admission.grant is None
        authorized = (b"authorization", b"Bearer synthetic-handler") in scope["headers"]
        await Response(status_code=204 if authorized else 401)(scope, receive, send)

    app = handler
    if layers in {"auth", "both"}:
        app = UITokenMiddleware(app, token, sessions, policy=policy)
    if layers in {"host", "both"}:
        app = HostValidationMiddleware(app, policy=policy)
    transport = httpx.ASGITransport(app=SecurityHeadersMiddleware(app), client=("192.0.2.27", 5040))
    async with httpx.AsyncClient(transport=transport, base_url="http://origin.example") as client:

        async def request(url, *, host=receiver_host, method="POST", extra=()):
            headers = [("host", host), ("cookie", f"{COOKIE_NAME}={ui_cookie}"), *extra]
            response = await client.request(method, url, headers=headers)
            assert "location" not in response.headers and "set-cookie" not in response.headers
            if response.request.url.path.startswith("/webhooks/"):
                assert response.headers["cache-control"] == "no-store"
                assert response.headers["content-security-policy"] == app_policy(host)
                assert response.headers["x-content-type-options"] == "nosniff"
            return response.status_code

        assert await request(path, extra=[("authorization", "Bearer synthetic-handler")]) == 204
        lookup.assert_awaited_once()
        assert await request(path, extra=[("authorization", "Bearer synthetic-ui")]) == 401
        assert await request(path) == 401
        assert (
            await request(
                google,
                host="Google.Example:443",
                extra=[("authorization", "Bearer synthetic-handler")],
            )
            == 204
        )
        assert lookup.await_count == 3
        for url, host, method, extra in [
            (path, authority + ".invalid", "POST", []),
            (path, "phone.example:443", "POST", []),
            (path, "localhost", "POST", [("x-forwarded-host", authority)]),
            (path, receiver_host, "GET", []),
            (path, receiver_host, "POST", [("host", receiver_host)]),
            (path, receiver_host, "POST", [("upgrade", "websocket")]),
            (path, receiver_host, "POST", [("connection", "keep-alive, Upgrade")]),
            (path + "?a=1", receiver_host, "POST", []),
            ("/webhooks/%70hone", receiver_host, "POST", []),
            (path + "/", receiver_host, "POST", []),
            ("/api/webhooks/status", receiver_host, "GET", []),
            ("/login", receiver_host, "GET", []),
            ("/health/live", receiver_host, "GET", []),
            (google, "phone.example:8443", "POST", []),
            (google, "google.example:8443", "POST", []),
        ]:
            assert (
                await request(
                    url,
                    host=host,
                    method=method,
                    extra=[*extra, ("authorization", "Bearer synthetic-ui")],
                )
                == 400
            )
        no_host = client.build_request("POST", path)
        del no_host.headers["host"]
        assert (await client.send(no_host)).status_code == 400
        lookup.return_value = None
        assert await request(path, extra=[("authorization", "Bearer synthetic-handler")]) == 400
        lookup.side_effect = OSError("grant store unavailable")
        assert await request(path, extra=[("authorization", "Bearer synthetic-handler")]) == 400
    assert await websocket_messages(app, receiver_host, f"https://{authority}") == [
        {"type": "websocket.close", "code": 1008, "reason": "Invalid host"}
    ]
