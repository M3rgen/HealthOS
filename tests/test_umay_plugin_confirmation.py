"""Only the authenticated browser which requested the action can grant it."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from starlette.datastructures import Headers

from app.api.umay_confirmation import router
from app.core.auth import COOKIE_NAME, SessionStore, UITokenMiddleware, authenticated_session_digest
from app.core.config import Settings
from app.core.request_limits import RequestBudget
from app.services.umay.plugin_transfer import Binding, ToolGrants


@pytest.mark.parametrize(
    "variation,expected",
    [
        ("valid", 200),
        ("other", 409),
        ("revoke", 401),
        ("no_origin", 403),
        ("wrong_origin", 403),
        ("no_marker", 403),
        ("bearer_only", 403),
        ("duplicate", 403),
    ],
)
async def test_session_binds_pending_tool_confirmation(variation, expected):
    app = FastAPI()
    grants, sessions = ToolGrants(), SessionStore()
    app.state.settings = Settings(app_env="test", app_ui_token="synthetic" * 5)
    app.state.ui_sessions = sessions
    app.state.runtime = SimpleNamespace(umay_plugin_grants=grants)
    app.state.write_limits = SimpleNamespace(manual=RequestBudget(200))
    app.include_router(router)
    app.add_middleware(UITokenMiddleware, token=app.state.settings.app_ui_token, sessions=sessions)
    owned = sessions.issue()
    cookie = f"{COOKIE_NAME}={owned}"
    binding = Binding.for_call(
        authenticated_session_digest(Headers({"cookie": cookie}), sessions),
        "thread",
        "catalog",
        "plg_demo__sample_save",
        {"key": 1},
        "local",
    )
    operation, ready = grants.propose(binding)
    headers = {"origin": "http://localhost", "x-healthos-request": "1", "cookie": cookie}
    if variation == "other":
        headers["cookie"] = f"{COOKIE_NAME}={sessions.issue()}"
    if variation == "duplicate":
        headers["cookie"] += "; " + cookie
    if variation == "revoke":
        sessions.revoke(owned)
    if variation == "no_origin":
        del headers["origin"]
    if variation == "no_marker":
        del headers["x-healthos-request"]
    if variation == "wrong_origin":
        headers["origin"] = "https://different.example"
    if variation == "bearer_only":
        del headers["cookie"]
        headers["authorization"] = "Bearer " + app.state.settings.app_ui_token
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        path = "/api/umay/plugin-confirmations"
        response = await client.post(path, json={"operation_id": operation}, headers=headers)
        assert response.status_code == expected
        if expected == 200:
            assert response.json() == {"confirmed": True}
            assert (
                await client.post(path, json={"operation_id": operation}, headers=headers)
            ).status_code == 409
        await asyncio.sleep(0)
        assert ready.is_set() == (expected == 200)
