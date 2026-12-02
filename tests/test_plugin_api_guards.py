"""Real core middleware, normal login sessions, and a body that records when it is read."""

from dataclasses import replace
from secrets import token_urlsafe

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

import app.main as main
from app.api.plugin_api import PluginAPI
from app.core.auth import COOKIE_NAME
from app.core.config import Settings
from app.core.plugin_types import DEFAULT_BUDGETS

WRITE = ("POST", "PUT", "PATCH", "DELETE")
PREFIX = "/api/plugins"


@pytest.fixture
def host_factory(monkeypatch):
    def make(*, configured=True, limit=128, rate=30, global_rate=60, root_path=""):
        token = token_urlsafe(32) if configured else None
        config = Settings(
            _env_file=None, app_ui_token=token, manual_write_requests_per_minute=global_rate
        )
        monkeypatch.setattr(main, "get_settings", lambda: config)
        host = main.create_app(
            plugins=PluginAPI(
                budgets=replace(DEFAULT_BUDGETS, json_input_bytes=limit, writes_per_minute=rate)
            )
        )
        # Use a handler with an observable effect to verify exactly which requests reach it.
        calls = []

        async def record(request: Request):
            body = await request.body()
            calls.append((request.state.plugin_session, body))
            return JSONResponse({"length": len(body)})

        host.router.routes.insert(
            0, Route(PREFIX + "/{plugin}/guard-probe", record, methods=[*WRITE, "GET"])
        )
        transport = httpx.ASGITransport(app=host, client=("127.0.0.1", 2345), root_path=root_path)
        return host, transport, token, calls

    return make


async def call(
    transport, method, *, headers=(), chunks=(), path=PREFIX + "/example.test/guard-probe"
):
    reads = []

    async def produce():
        for chunk in chunks:
            reads.append(len(chunk))
            yield chunk

    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8000") as client:
        response = await client.request(method, path, headers=headers, content=produce())
    return response, reads


@pytest.mark.parametrize("method", WRITE)
async def test_private_verbs_admit_deliberate_local_requests_only(host_factory, method):
    host, transport, token, calls = host_factory()
    session = host.state.ui_sessions.issue()
    bearer = ("authorization", "Bearer " + token)
    marker = ("x-healthos-request", "1")
    origin = ("origin", "http://localhost:8000")
    cookie = ("cookie", f"{COOKIE_NAME}={session}")
    for status, headers in [
        (401, [marker, origin]),
        (403, [bearer, origin]),
        (403, [bearer, marker, marker]),
        (403, [cookie, marker]),
        (403, [bearer, marker, origin, origin]),
        (403, [bearer, marker, ("origin", "http://localhost:8001")]),
        (403, [bearer, marker, origin, ("sec-fetch-site", "cross-site")]),
        (400, [bearer, marker, origin, ("host", "ingress.example")]),
    ]:
        result, reads = await call(transport, method, headers=headers, chunks=[b"unread"])
        assert result.status_code == status and not reads and not calls
    for credential in (cookie, bearer):
        result, reads = await call(
            transport, method, headers=[credential, marker, origin], chunks=[b"12", b"3"]
        )
        assert result.status_code == 200 and result.json() == {"length": 3}
        assert reads == [2, 1]
    assert calls[0][0] != calls[1][0] and calls[0][0] != session and calls[1][0] != token
    assert [value for _, value in calls] == [b"123", b"123"]


@pytest.mark.parametrize(
    ("length", "chunks", "status", "read"),
    [
        ("5", [b"12345"], 413, []),
        ("four", [], 400, []),
        ("1", [b"ab"], 400, [2]),
        (None, [b"123", b"45", b"unread"], 413, [3, 2]),
        ("4", [b"12", b"34"], 200, [2, 2]),
    ],
)
async def test_private_bodies_are_bounded_before_handlers(
    host_factory, length, chunks, status, read
):
    _, transport, token, calls = host_factory(limit=4)
    headers = [("authorization", "Bearer " + token), ("x-healthos-request", "1")]
    if length is not None:
        headers.append(("content-length", length))
    result, reads = await call(transport, "PATCH", headers=headers, chunks=chunks)
    assert (result.status_code, reads) == (status, read)
    assert len(calls) == int(status == 200)


async def test_ambiguous_message_length_is_refused_before_receiving_bytes(host_factory):
    _, transport, token, calls = host_factory()
    result, reads = await call(
        transport,
        "PUT",
        headers=[
            ("authorization", "Bearer " + token),
            ("x-healthos-request", "1"),
            ("content-length", "4"),
            ("transfer-encoding", "chunked"),
        ],
        chunks=[b"1234"],
    )
    assert result.status_code == 400 and not reads and not calls


async def test_readers_do_not_spend_writes_and_owners_have_independent_windows(host_factory):
    _, transport, token, calls = host_factory(rate=1, global_rate=2)
    headers = [("authorization", "Bearer " + token), ("x-healthos-request", "1")]
    for method in ("GET", "HEAD", "PUT"):
        assert (await call(transport, method, headers=headers))[0].status_code == 200
    result, reads = await call(transport, "POST", headers=headers, chunks=[b"unread"])
    assert result.status_code == 429 and not reads
    result, _ = await call(
        transport, "POST", headers=headers, path=PREFIX + "/example.other/guard-probe"
    )
    assert result.status_code == 200 and len(calls) == 4
    result, reads = await call(
        transport, "POST", headers=headers, path=PREFIX + "/example.third/guard-probe"
    )
    assert result.status_code == 429 and result.headers["retry-after"] and not reads


async def test_login_disabled_only_exposes_local_setup_status(host_factory):
    host, transport, _, calls = host_factory(configured=False)
    result, _ = await call(transport, "GET", path=PREFIX + "/setup")
    assert result.status_code == 200 and result.json() == {"authentication_configured": False}
    result, reads = await call(
        transport, "POST", headers=[("x-healthos-request", "1")], chunks=[b"unread"]
    )
    assert result.status_code == 403 and not reads and not calls
    remote = httpx.ASGITransport(app=host, client=("203.0.113.1", 2345))
    assert (await call(remote, "GET", path=PREFIX + "/setup"))[0].status_code == 403


async def test_asgi_root_path_retains_plugin_guards(host_factory):
    _, transport, token, calls = host_factory(root_path="/mount")
    result, reads = await call(
        transport,
        "PATCH",
        headers=[("authorization", "Bearer " + token)],
        path="/mount" + PREFIX + "/example.test/guard-probe",
        chunks=[b"unread"],
    )
    assert result.status_code == 403 and not reads and not calls


async def test_all_hosted_write_routes_reject_unmarked_and_public_requests_before_read(
    host_factory,
):
    from app.api import plugin_dispatch, plugin_imports, plugin_webhooks, plugins

    _, transport, token, _ = host_factory()
    params = dict(
        plugin_id="example.test",
        handler="inbox",
        local_path="chosen",
        exporter="summary",
        sender="summary",
        name="receiver_token",
        operation_id="fixture",
    )
    routes = {
        (method, route.path_format.format_map(params))
        for router in (
            plugins.router,
            plugin_imports.router,
            plugin_webhooks.router,
            plugin_dispatch.router,
        )
        for route in router.routes
        for method in route.methods
        if method in WRITE
    }
    assert {method for method, _ in routes} == set(WRITE)
    assert not any(path.startswith("/webhooks/") for _, path in routes)
    local_auth = [("authorization", "Bearer " + token)]
    public_auth = local_auth + [("host", "phone.example"), ("x-healthos-request", "1")]
    for method, path in sorted(routes):
        denied, reads = await call(
            transport, method, headers=local_auth, path=path, chunks=[b"unread"]
        )
        assert (denied.status_code, reads) == (403, []), (method, path)
        tunneled, reads = await call(
            transport, method, headers=public_auth, path=path, chunks=[b"unread"]
        )
        assert (tunneled.status_code, reads) == (400, []), (method, path)
