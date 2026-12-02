"""Namespaced private delivery and the exact public ASGI receiver exception."""

from __future__ import annotations

from collections.abc import Callable
from inspect import isawaitable
from typing import cast

from fastapi import APIRouter, Request
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from app.core.host_validation import (
    ADMISSION_KEY,
    WebhookAdmission,
    public_request_endpoint,
)
from app.core.plugin_types import ImportSummary, PublicReceiver
from app.core.receiver_endpoints import CORE_RECEIVER_PATHS
from app.services.operations.plugin_settings import (
    ReceiverGrant,
    receiver_grant,
)

from .plugin_dispatch import extensions
from .plugin_extension_http import NO_STORE, ExtensionError, errors, private_json

router = APIRouter()


def match_public_receiver(
    scope: Scope, lookup: Callable[[str], ReceiverGrant | None]
) -> ReceiverGrant | None:
    endpoint = public_request_endpoint(scope)
    if endpoint is None or scope["path"] in CORE_RECEIVER_PATHS:
        return None
    grant = lookup(endpoint)
    return grant if grant is not None and grant.endpoint == endpoint else None


async def public_receiver(scope: Scope) -> ReceiverGrant | None:
    prior = scope.get(ADMISSION_KEY)
    if isinstance(prior, WebhookAdmission):
        if prior.endpoint == public_request_endpoint(scope) and isinstance(
            prior.grant, ReceiverGrant
        ):
            return prior.grant
        return None
    return await lookup_public_receiver(scope)


async def lookup_public_receiver(scope: Scope) -> ReceiverGrant | None:
    try:
        services = extensions(scope)
        hooks = services.webhooks
        if hooks is None or hooks.grants is None or services.public_lookup is None:
            return None
        endpoint = public_request_endpoint(scope)
        if endpoint is None or scope["path"] in CORE_RECEIVER_PATHS:
            return None
        lookup = services.public_lookup(endpoint)
        grant = await lookup if isawaitable(lookup) else lookup
        if grant is None or grant.endpoint != endpoint:
            return None
        published, _ = hooks.host.handler(grant.plugin_id, grant.handler, "webhooks")
        for receiver in published.receivers:
            if receiver.get("handler") != grant.handler or receiver.get("path") != scope["path"]:
                continue
            expected = receiver_grant(
                grant.plugin_id, grant.owner, cast(PublicReceiver, dict(receiver)), grant.endpoint
            )
            if expected != grant:
                return None
            policy = await hooks.policy(grant.plugin_id, grant.handler)
            if policy.check_public_endpoint and policy.endpoint != endpoint:
                return None
            if await hooks.grants.allows(grant, handler_enabled=policy.enabled):
                return grant
    except Exception:
        return None
    return None


async def deliver_public(grant: ReceiverGrant, scope: Scope, receive: Receive, send: Send) -> None:
    request = Request(scope, receive)
    try:
        async with errors():
            hooks = extensions(scope).webhooks
            if hooks is None or match_public_receiver(scope, lambda _: grant) != grant:
                raise ExtensionError(404, "handler_unavailable")
            result = await hooks.receive(
                grant.plugin_id, grant.handler, scope["headers"], request.stream(), grant=grant
            )
            response = private_json(result)
    except ExtensionError as error:
        response = JSONResponse({"detail": error.detail}, error.status_code, headers=NO_STORE)
    await response(scope, receive, send)


@router.post("/api/plugins/{plugin_id}/webhooks/{handler}", response_model=ImportSummary)
async def private_webhook(request: Request, plugin_id: str, handler: str) -> JSONResponse:
    async with errors():
        hooks = extensions(request.scope).webhooks
        if hooks is None:
            raise ExtensionError(503, "extension_unavailable")
        return private_json(
            await hooks.receive(plugin_id, handler, request.scope["headers"], request.stream())
        )
