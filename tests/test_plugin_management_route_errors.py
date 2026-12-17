"""Operator control-plane envelopes: session guard, error classes and unavailable services."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.api.plugins import router

PLUGIN = "example.manage"
SESSION_HEADER = b"x-synthetic-session"


class Management:
    def __init__(self, failure=None):
        self.failure = failure
        self.grants = None
        self.sending = None
        self.lifecycle = SimpleNamespace(safe_mode=False)
        self.targets = []

    async def catalog(self, refresh=False):
        if self.failure is not None:
            raise self.failure
        return {"mode": "off", "registry_identity": None, "snapshot": None, "plugins": []}

    async def settings(self, target):
        raise AssertionError("an unknown plugin has no settings")

    async def target(self, plugin_id, session, candidate):
        self.targets.append(candidate)
        raise ValueError("plugin_not_installed")


class Sending:
    def __init__(self):
        self.calls = []

    async def enable(self, plugin_id, sender, **options):
        self.calls.append(("enable", plugin_id, sender, options))

    async def revoke(self, plugin_id, sender):
        self.calls.append(("revoke", plugin_id, sender))


def _app(management):
    app = FastAPI()
    app.include_router(router)
    app.state.plugin_api = SimpleNamespace(management=management)

    async def with_session(scope, receive, send):
        if scope["type"] == "http" and SESSION_HEADER in dict(scope["headers"]):
            scope.setdefault("state", {})["plugin_session"] = "synthetic-session"
        await app(scope, receive, send)

    return with_session


async def _call(management, method, path, *, session=True, **options):
    headers = {SESSION_HEADER.decode(): "1"} if session else {}
    headers |= options.pop("headers", {})
    transport = httpx.ASGITransport(app=_app(management))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        response = await client.request(method, path, headers=headers, **options)
    return response.status_code, response.json().get("detail"), response


async def test_catalog_needs_a_browser_session():
    status, detail, _ = await _call(Management(), "GET", "/api/plugins/catalog", session=False)
    assert (status, detail) == (403, "browser_session_required")


async def test_successful_responses_are_not_cached():
    status, _detail, response = await _call(Management(), "GET", "/api/plugins/catalog")
    assert status == 200
    assert response.headers["cache-control"] == "no-store"


async def test_queries_are_refused_outside_the_inventory():
    status, detail, _ = await _call(Management(), "GET", "/api/plugins/catalog?x=1")
    assert (status, detail) == (400, "invalid_management_request")


@pytest.mark.parametrize(
    ("failure", "status", "detail"),
    [
        (ValueError("release_not_found"), 404, "release_not_found"),
        (ValueError("safe_mode"), 409, "safe_mode"),
        (ValueError("registry_off"), 503, "registry_off"),
        (ValueError("catalog_busy"), 429, "plugin_capacity"),
        (ValueError("synthetic private detail"), 400, "invalid_management_request"),
        (LookupError("synthetic private detail"), 503, "management_unavailable"),
    ],
)
async def test_management_errors_become_fixed_codes(failure, status, detail):
    assert (await _call(Management(failure), "GET", "/api/plugins/catalog"))[:2] == (
        status,
        detail,
    )


@pytest.mark.parametrize(
    "code",
    [
        "changed_release_history",
        "lost_entry_history",
        "lost_security_history",
        "catalog_rollback",
        "future_catalog",
    ],
)
@pytest.mark.parametrize("path", ["/api/plugins/catalog", "/api/plugins/catalog/refresh"])
async def test_catalog_history_refusals_are_named(code, path):
    management = Management(ValueError(code))
    method = "POST" if path.endswith("/refresh") else "GET"
    assert (await _call(management, method, path))[:2] == (409, code)


@pytest.mark.parametrize("candidate", ["short", "x" * 43 + "!", None])
async def test_candidate_header_must_be_one_handle(candidate):
    management = Management()
    headers = {"x-healthos-candidate": candidate} if candidate else {}
    status, detail, _ = await _call(
        management, "GET", f"/api/plugins/{PLUGIN}/settings", headers=headers
    )
    if candidate is None:
        assert (status, detail) == (404, "plugin_not_installed")
        assert management.targets == [None]
    else:
        assert (status, detail) == (400, "invalid_candidate")
        assert management.targets == []


async def test_receiver_revocation_needs_receiver_grants():
    status, detail, _ = await _call(
        Management(), "POST", f"/api/plugins/{PLUGIN}/receivers/inbound/revoke"
    )
    assert (status, detail) == (503, "management_unavailable")


async def test_sender_grants_need_the_sending_service_outside_safe_mode():
    management = Management()
    enable = f"/api/plugins/{PLUGIN}/senders/outbound/enable"
    revoke = f"/api/plugins/{PLUGIN}/senders/outbound/revoke"
    body = {"endpoint": "https://receiver.invalid/hook"}
    assert (await _call(management, "POST", enable, json=body))[:2] == (503, "sender_unavailable")
    assert (await _call(management, "POST", revoke))[:2] == (503, "sender_unavailable")
    management.sending = Sending()
    management.lifecycle.safe_mode = True
    assert (await _call(management, "POST", enable, json=body))[:2] == (503, "sender_unavailable")
    management.lifecycle.safe_mode = False
    status, _detail, response = await _call(management, "POST", enable, json=body)
    assert (status, response.json()) == (200, {"enabled": True})
    status, _detail, response = await _call(management, "POST", revoke)
    assert (status, response.json()) == (200, {"enabled": False})
    assert management.sending.calls == [
        (
            "enable",
            PLUGIN,
            "outbound",
            {"endpoint": body["endpoint"], "triggers": ["manual"], "local": False},
        ),
        ("revoke", PLUGIN, "outbound"),
    ]
