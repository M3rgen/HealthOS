"""Compose the optional plugin HTTP surface around the core's authenticated local app."""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import APIRouter, FastAPI, HTTPException, Request
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.deps import bounded_body, require_job_request
from app.core.auth import authenticated_session_digest, request_authenticated, same_origin_form
from app.core.cookie_security import request_scheme
from app.core.host_validation import LOCAL_HOSTS, hostname
from app.core.plugin_paths import LOCAL_ID, PLUGIN_ID
from app.core.plugin_types import DEFAULT_BUDGETS, Budgets
from app.core.request_limits import PluginWriteBudget

if TYPE_CHECKING:
    from app.api.plugin_assets import PluginAssets
    from app.api.plugin_dispatch import PluginExtensions
    from app.services.operations.plugin_management import PluginManagement


@dataclass(frozen=True)
class PluginAPI:
    management: PluginManagement | None = None
    assets: PluginAssets | None = None
    extensions: PluginExtensions | None = None
    budgets: Budgets = DEFAULT_BUDGETS
    write_budget: PluginWriteBudget | None = None


PREFIX = "/api/plugins"
SETUP = PREFIX + "/setup"
setup_router = APIRouter()


@setup_router.api_route(
    SETUP, methods=["GET", "HEAD"], response_model=dict[str, bool], include_in_schema=False
)
async def setup_status(request: Request) -> dict[str, bool]:
    return {"authentication_configured": bool(request.app.state.settings.app_ui_token)}


def admit_operator(request: Request) -> tuple[str | None, bool]:
    """The browser session and whether the token itself was sent. Unlike the core routes this
    needs a configured login: being on the same computer is not enough to bring in outside code
    or styling."""
    state = request.app.state
    token = state.settings.app_ui_token
    if not token:
        raise HTTPException(403, "plugin_authentication_required")
    session = authenticated_session_digest(request.headers, state.ui_sessions)
    bearer = request_authenticated(token, request.headers, None)
    if not (bearer or session):
        raise HTTPException(401, "auth_required")
    return session, bearer


def require_own_origin(request: Request, *, bearer: bool) -> None:
    """The write header, and from a browser session also this page's own ``Origin``."""
    headers = request.headers
    require_job_request(request, headers.get("x-healthos-request"))
    if not same_origin_form(headers, request_scheme(request, request.app.state.settings)) or (
        not bearer and "origin" not in headers
    ):
        raise HTTPException(403, "plugin_same_origin_required")


def require_operator_write(request: Request) -> None:
    """The admission of plugin writes, for another route that stores outside content."""
    _, bearer = admit_operator(request)
    require_own_origin(request, bearer=bearer)


def route_owner(path: str) -> tuple[str, bool]:
    parts = path.removeprefix(PREFIX + "/").split("/", 3)
    owner = parts[0] if PLUGIN_ID.fullmatch(parts[0]) else ""
    streaming = (
        bool(owner)
        and len(parts) == 3
        and parts[1] in {"imports", "webhooks"}
        and LOCAL_ID.fullmatch(parts[2]) is not None
    )
    return owner, streaming


async def buffered_receive(request: Request, limit: int) -> Receive:
    declared = request.headers.get("content-length")
    if declared is not None and "transfer-encoding" in request.headers:
        raise HTTPException(400, "invalid_content_length")
    body = await bounded_body(request, limit, "plugin_body_limit")
    if declared is not None and len(body) != int(declared):
        raise HTTPException(400, "invalid_content_length")
    delivered = False

    async def replay() -> Message:
        nonlocal delivered
        if delivered:
            return await request.receive()
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    return replay


class PluginBoundary:
    def __init__(self, app: ASGIApp, bindings: PluginAPI) -> None:
        self.app, self.bindings = app, bindings
        self.writes = bindings.write_budget or PluginWriteBudget()
        self.bearer_actor = secrets.token_hex(32)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive=receive)
        hosts = request.headers.getlist("host")
        local = len(hosts) == 1 and hostname(hosts[0]) in LOCAL_HOSTS
        path = scope["path"]
        root = scope.get("root_path", "")
        if root and path.startswith(root + "/"):
            path = path[len(root) :]
        if not local:
            from app.api.plugin_webhooks import deliver_public, public_receiver

            grant = await public_receiver(scope)
            if grant is not None:
                await deliver_public(grant, scope, receive, send)
                return
        if local and (path == PREFIX or path.startswith(PREFIX + "/")):
            try:
                receive = await self.private(request, path)
            except HTTPException as error:
                await JSONResponse(
                    {"detail": error.detail},
                    status_code=error.status_code,
                    headers={"Cache-Control": "no-store", **(error.headers or {})},
                )(scope, receive, send)
                return
        await self.app(scope, receive, send)

    async def private(self, request: Request, path: str) -> Receive:
        state = request.app.state
        if not state.settings.app_ui_token and path == SETUP and request.method in {"GET", "HEAD"}:
            # The core still requires a loopback peer when login is disabled.
            return request.receive
        session, bearer = admit_operator(request)
        request.state.plugin_session = session or self.bearer_actor
        if request.method in {"GET", "HEAD"}:
            return request.receive
        if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
            raise HTTPException(405, "method_not_allowed")
        require_own_origin(request, bearer=bearer)
        owner, streaming = route_owner(path)
        error, retry = self.writes.reserve(
            owner, self.bindings.budgets.writes_per_minute, state.write_limits.manual
        )
        if error is not None:
            headers = {"Retry-After": str(retry)} if retry is not None else None
            raise HTTPException(429, error, headers=headers)
        if streaming and request.method == "POST":
            return request.receive  # P11 checks bearer, admission and byte limits before reading.
        from app.api.plugin_dispatch import registered_body_limit

        limit = min(DEFAULT_BUDGETS.json_input_bytes, self.bindings.budgets.json_input_bytes)
        registered = registered_body_limit(self.bindings.extensions, path, request.method)
        if registered is not None:
            limit = min(limit, registered)
        try:
            async with asyncio.timeout(DEFAULT_BUDGETS.callback_seconds):
                return await buffered_receive(request, limit)
        except TimeoutError:
            raise HTTPException(408, "plugin_body_timeout") from None
        except ClientDisconnect:
            raise HTTPException(400, "plugin_body_incomplete") from None


def install(application: FastAPI, bindings: PluginAPI) -> None:
    from app.api import plugin_assets, plugin_dispatch, plugin_imports, plugin_webhooks, plugins

    application.state.plugin_api = bindings
    application.add_middleware(PluginBoundary, bindings=bindings)
    for router in (
        setup_router,
        plugins.router,
        plugin_assets.router,
        plugin_imports.router,
        plugin_webhooks.router,
        plugin_dispatch.router,
    ):
        application.include_router(router)
