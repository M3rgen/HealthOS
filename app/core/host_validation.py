from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.receiver_endpoints import (
    APPLE_RECEIVER_PATH,
    RECEIVER_PATH,
    WEBHOOK_PATH,
    canonical_receiver_endpoint,
)

# healthos.localhost resolves to loopback in current browsers and gets its own cookie jar,
# apart from every other server on localhost (cookies are not isolated by port).
LOCAL_HOSTS = frozenset({"localhost", "healthos.localhost", "127.0.0.1", "[::1]"})
AUTHORITY = re.compile(r"(?P<host>\[[0-9a-fA-F:]+\]|[a-zA-Z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?")


def hostname(authority: str) -> str | None:
    match = AUTHORITY.fullmatch(authority)
    if match is None:
        return None
    port = match.group("port")
    if port is not None and not 1 <= int(port) <= 65535:
        return None
    return match.group("host").lower()


def _local_host(scope: Scope) -> bool:
    hosts = [value for name, value in scope["headers"] if name.lower() == b"host"]
    return len(hosts) == 1 and hostname(hosts[0].decode("latin-1")) in LOCAL_HOSTS


def is_private_request(scope: Scope) -> bool:
    # The core Google handler also supports local signed verification. Plugin
    # deliveries on loopback use the authenticated /api/plugins/... route.
    if scope["path"].startswith("/webhooks/") and scope["path"] != WEBHOOK_PATH:
        return False
    return _local_host(scope)


def public_request_endpoint(scope: Scope) -> str | None:
    """Only the preserved Host and a literal POST target establish a public route."""
    path = scope["path"]
    if (
        scope["type"] != "http"
        or scope["method"] != "POST"
        or scope.get("query_string", b"")
        or not RECEIVER_PATH.fullmatch(path)
        or scope.get("raw_path") != path.encode("ascii")
    ):
        return None
    hosts = []
    for name, value in scope["headers"]:
        name = name.lower()
        if name == b"host":
            hosts.append(value)
        if name == b"upgrade" or (
            name == b"connection"
            and any(token.strip().lower() == b"upgrade" for token in value.split(b","))
        ):
            return None
    if len(hosts) != 1:
        return None
    try:
        return canonical_receiver_endpoint("https://" + hosts[0].decode("ascii") + path, path=path)
    except ValueError:
        return None


class PublicGrant(Protocol):
    @property
    def endpoint(self) -> str: ...


@dataclass(frozen=True)
class WebhookAdmission:
    policy: PublicWebhookPolicy
    endpoint: str
    grant: PublicGrant | None


# Only the trusted ASGI stack can attach a decision to this request.
ADMISSION_KEY = "healthos.public_webhook"


class PublicWebhookPolicy:
    """Resolve the active operator grant once for this request, outside the UI session."""

    def __init__(
        self,
        google_endpoint: str | None = None,
        receiver_lookup: Callable[[Scope], Awaitable[PublicGrant | None]] | None = None,
        *,
        apple_endpoint: str | None = None,
    ) -> None:
        self.google_endpoint = None
        if google_endpoint:
            try:
                self.google_endpoint = canonical_receiver_endpoint(
                    google_endpoint, path=WEBHOOK_PATH
                )
            except ValueError:
                pass
        self.receiver_lookup = receiver_lookup
        self.apple_endpoint = apple_endpoint

    async def admit(self, scope: Scope) -> WebhookAdmission | None:
        endpoint = public_request_endpoint(scope)
        if endpoint is None:
            return None
        prior = scope.get(ADMISSION_KEY)
        if isinstance(prior, WebhookAdmission):
            return prior if prior.policy is self and prior.endpoint == endpoint else None
        grant = None
        if scope["path"] == WEBHOOK_PATH:
            if endpoint != self.google_endpoint:
                return None
        elif scope["path"] == APPLE_RECEIVER_PATH:
            if endpoint != self.apple_endpoint:
                return None
        elif self.receiver_lookup is not None:
            try:
                grant = await self.receiver_lookup(scope)
            except Exception:  # The deployment's grant store may be unavailable during a restart.
                return None
            if grant is None or grant.endpoint != endpoint:
                return None
        else:
            return None
        decision = scope[ADMISSION_KEY] = WebhookAdmission(self, endpoint, grant)
        return decision


async def deny_host(scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 1008, "reason": "Invalid host"})
    else:
        await PlainTextResponse("Invalid host", status_code=400)(scope, receive, send)


class HostValidationMiddleware:
    """Keep private routes local and admit only configured public webhook tuples."""

    def __init__(
        self,
        app: ASGIApp,
        webhook_endpoint_uri: str | None = None,
        *,
        policy: PublicWebhookPolicy | None = None,
    ) -> None:
        self.app = app
        self.policy = policy or PublicWebhookPolicy(webhook_endpoint_uri)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] not in {"http", "websocket"}
            or is_private_request(scope)
            or await self.policy.admit(scope)
        ):
            await self.app(scope, receive, send)
        elif (
            scope["type"] == "http"
            and scope["path"] == APPLE_RECEIVER_PATH
            and self.policy.apple_endpoint is None
            and _local_host(scope)
        ):
            # Keep an unmounted phone endpoint indistinguishable from a missing local route.
            await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)
        else:
            await deny_host(scope, receive, send)
