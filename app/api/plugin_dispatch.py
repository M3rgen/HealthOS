"""Private HTTP extension dispatch through immutable, published registration snapshots."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qsl
from uuid import uuid4

from fastapi import APIRouter, Request
from starlette.responses import JSONResponse, Response
from starlette.types import Scope

from app.api.read_limits import read_seconds
from app.core.plugin_dispatch_errors import WorkerCapacity, WorkerUnavailable
from app.core.plugin_dispatch_port import BrokerContext, dispatch_for, is_worker_dispatch
from app.core.plugin_manifest import validate_settings
from app.core.plugin_paths import PLUGIN_ID
from app.core.plugin_sdk import CallContext, Database, Download, HealthMetrics
from app.core.plugin_types import DEFAULT_BUDGETS, LegacySourceBinding
from app.core.plugin_validation import bounded_value
from app.schemas.plugin_extensions import OperatorStatusFields, ReceiverSource
from app.services.operations.plugin_export import (
    DEFAULT_EXPORT_LIMITS,
    DispatchExportError,
    PluginExport,
    open_attachment,
)
from app.services.operations.plugin_read_sources import ApprovedReadHttp
from app.services.operations.plugin_registry import PluginRegistrations, RegisteredDescriptor
from app.services.operations.plugin_sending import PluginSending, SendReceipt, SendRequest
from app.services.operations.plugin_settings import ReceiverGrant
from app.services.providers.plugin_imports import PluginImports
from app.services.providers.plugin_ingress import private_headers
from app.services.providers.plugin_webhooks import PluginWebhooks
from app.services.synchronization.plugin_runtime import PluginRuntime

from .plugin_extension_http import (
    NO_STORE,
    ExtensionError,
    InvalidRouteResult,
    ScopedResponse,
    attachment,
    body,
    errors,
    parse_json,
    private_json,
    selection_request,
)

router = APIRouter()
RESERVED = frozenset(
    {
        "assets",
        "imports",
        "webhooks",
        "operations",
        "receiver-status",
        "exports",
        "send",
        "receivers",
        "releases",
        "senders",
        "settings",
        "secrets",
        "enable",
        "disable",
        "install",
        "update",
        "remove",
        "purge",
        "preflight",
    }
)


type SourceMetadata = Sequence[ReceiverSource | LegacySourceBinding]


@dataclass(frozen=True)
class PluginExtensions:
    runtime: PluginRuntime | None = None
    context: Callable[[str], CallContext] | None = None
    readonly_db: Callable[[str], Database] | None = None
    imports: PluginImports | None = None
    webhooks: PluginWebhooks | None = None
    exports: PluginExport | None = None
    sending: PluginSending | None = None
    public_lookup: (
        Callable[[str], ReceiverGrant | None | Awaitable[ReceiverGrant | None]] | None
    ) = None
    receiver_status: Callable[[str], Awaitable[OperatorStatusFields]] | None = None
    sources: Callable[[str], SourceMetadata | Awaitable[SourceMetadata]] | None = None
    read_source: (
        Callable[[PluginRegistrations, float], Awaitable[ApprovedReadHttp | None]] | None
    ) = None


def extensions(scope: Scope) -> PluginExtensions:
    owner = getattr(scope["app"].state, "plugin_api", None)
    result = getattr(owner, "extensions", None)
    if result is None:
        raise ExtensionError(503, "extension_unavailable")
    return result


def plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [plain(v) for v in value]
    return value


def parameters(route: str, path: str) -> tuple[tuple[bool, ...], dict[str, str]] | None:
    segments, supplied = route.split("/"), path.split("/")
    if len(segments) != len(supplied):
        return None
    captured = {}
    priority = []
    for segment, value in zip(segments, supplied, strict=True):
        literal = not segment.startswith("{")
        if literal and segment != value:
            return None
        if not literal:
            if not re.fullmatch(r"[A-Za-z0-9_~.-]{1,128}", value) or value in {".", ".."}:
                return None
            captured[segment[1:-1]] = value
        priority.append(literal)
    return tuple(priority), captured


@dataclass(frozen=True)
class RouteMatch:
    owner: PluginRegistrations
    entry: RegisteredDescriptor
    params: dict[str, str]


def route_match(runtime: PluginRuntime, plugin_id: str, path: str, method: str) -> RouteMatch:
    snapshot = runtime.snapshot().get(plugin_id)
    if not PLUGIN_ID.fullmatch(plugin_id) or path.split("/")[1] in RESERVED or snapshot is None:
        raise ExtensionError(404, "route_unavailable")
    matches = []
    for item in snapshot.descriptors:
        if item.interface != "routes" or item.options["method"] != method:
            continue
        match = parameters(item.options["path"], path)
        if match is not None:
            matches.append((match[0], RouteMatch(snapshot, item, match[1])))
    if not matches:
        raise ExtensionError(404, "route_unavailable")
    return max(matches, key=lambda result: result[0])[1]


def registered_body_limit(services: PluginExtensions | None, path: str, method: str) -> int | None:
    if services is None or services.runtime is None or not path.startswith("/api/plugins/"):
        return None
    owner, separator, relative = path.removeprefix("/api/plugins/").partition("/")
    if not separator:
        return None
    try:
        matched = route_match(services.runtime, owner, "/" + relative, method)
    except ExtensionError:
        return None
    return min(services.runtime.budgets.json_input_bytes, matched.entry.options["max_body_bytes"])


def query_fields(raw: bytes, schema: Mapping | None) -> dict[str, str]:
    try:
        if len(raw) > 8192 or re.search(b"%(?![a-fA-F0-9]{2})", raw):
            raise ValueError
        pairs = parse_qsl(
            raw.decode("ascii"),
            strict_parsing=True,
            keep_blank_values=True,
            max_num_fields=64,
            errors="strict",
        )
        query = dict(pairs)
        if len(query) != len(pairs) or (query and schema is None):
            raise ValueError
        if schema is not None:
            checked = {}
            for key, value in query.items():
                field = schema[key]
                checked[key] = value if field["type"] == "string" else json.loads(value)
            validate_settings(
                {"type": "object", "properties": plain(schema), "additionalProperties": False},
                checked,
            )
        return query
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ExtensionError(400, "invalid_query") from None


async def route_call(
    request: Request,
    services: PluginExtensions,
    match: RouteMatch,
    limit: int,
    *,
    deadline: float | None = None,
) -> SimpleNamespace:
    if services.context is None:
        raise ExtensionError(503, "extension_unavailable")
    opt = match.entry.options
    read = request.method in {"HEAD", "GET"}
    query = query_fields(request.scope["query_string"], opt["query_fields"])
    raw = await body(request, 0 if read else min(limit, opt["max_body_bytes"]))
    media = request.headers.getlist("content-type")
    if len(media) > 1:
        raise ExtensionError(415, "unsupported_media")
    kind = media[0].partition(";")[0].strip().lower() if media else ""
    is_json = kind == "application/json" or kind.endswith("+json")
    if raw and opt["input_schema"] is not None and not is_json:
        raise ExtensionError(415, "unsupported_media")
    document = parse_json(raw) if raw and is_json else None
    if opt["input_schema"] is not None:
        if not isinstance(document, dict):
            raise ExtensionError(400, "invalid_json")
        try:
            document = validate_settings(plain(opt["input_schema"]), document)
        except ValueError:
            raise ExtensionError(400, "invalid_json") from None
    base = services.context(match.owner.plugin_id)
    call = SimpleNamespace(
        plugin_id=match.owner.plugin_id,
        path=MappingProxyType(match.params),
        query=MappingProxyType(query),
        json=document,
        body=raw,
        headers=private_headers(request.scope["headers"]),
        filename=None,
        operation=None,
        settings=base.settings,
        work=base.work,
        secrets=base.secrets,
        download=base.download,
        archive=base.archive,
    )
    if read:
        call.archive = SimpleNamespace(daily=base.archive.daily, query=base.archive.query)
        if services.readonly_db is not None:
            call.db = services.readonly_db(match.owner.plugin_id)
        if deadline is not None and request.method == "GET" and services.read_source is not None:
            approved = await services.read_source(match.owner, deadline)
            if approved is not None:
                call.read_source_url = approved.binding.endpoint
                call.http = approved
    else:
        call.db, call.jobs, call.metrics, call.http = base.db, base.jobs, base.metrics, base.http
    if (health := getattr(base, "health", None)) is not None:
        call.health = health
        if read:
            call.metrics = SimpleNamespace(history=cast(HealthMetrics, base.metrics).history)
    return call


async def route_result(stack: AsyncExitStack, match: RouteMatch, call: SimpleNamespace, end: float):
    try:
        return await stack.enter_async_context(
            dispatch_for(match.owner).route(
                match.entry.registration.callback, cast(BrokerContext, call), deadline=end
            )
        )
    except (WorkerUnavailable, WorkerCapacity, InvalidRouteResult, DispatchExportError):
        if is_worker_dispatch(match.owner.dispatch):
            raise
        raise ExtensionError(500, "route_failed") from None
    except Exception:
        raise ExtensionError(500, "route_failed") from None


def json_result(value: object, limit: int, *, head: bool) -> Response:
    try:
        bounded_value(value)
        result = private_json(value)
        if len(result.body) > limit:
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise ExtensionError(502, "invalid_route_result") from None
    return Response(media_type="application/json", headers=NO_STORE) if head else result


@router.post("/api/plugins/{plugin_id}/exports/{exporter}")
async def export(request: Request, plugin_id: str, exporter: str) -> Response:
    @asynccontextmanager
    async def open_response() -> AsyncIterator[Response]:
        service = extensions(request.scope).exports
        if service is None:
            raise ExtensionError(503, "extension_unavailable")
        async with service.open(plugin_id, exporter, await selection_request(request)) as item:
            yield attachment(item)

    return ScopedResponse(open_response)


@router.post("/api/plugins/{plugin_id}/send/{sender}", response_model=SendReceipt)
async def send(request: Request, plugin_id: str, sender: str) -> JSONResponse:
    async with errors():
        service = extensions(request.scope).sending
        if service is None:
            raise ExtensionError(503, "extension_unavailable")
        keys = request.headers.getlist("idempotency-key")
        if len(keys) > 1 or keys and not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", keys[0]):
            raise ExtensionError(400, "invalid_delivery_key")
        retry = request.headers.getlist("x-healthos-retry")
        if retry not in ([], ["1"]) or (retry and not keys):
            raise ExtensionError(400, "invalid_delivery_key")
        identity = SendRequest(keys[0] if keys else str(uuid4()), retry=bool(retry))
        receipt = await service.send(
            plugin_id, sender, await selection_request(request), request=identity
        )
        return private_json(asdict(receipt))


@router.api_route(
    "/api/plugins/{plugin_id}/{local_path:path}",
    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
    include_in_schema=False,
)
async def dispatch(request: Request, plugin_id: str, local_path: str) -> Response:
    @asynccontextmanager
    async def open_response() -> AsyncIterator[Response]:
        services = extensions(request.scope)
        runtime = services.runtime
        if runtime is None:
            raise ExtensionError(503, "extension_unavailable")
        match = route_match(runtime, plugin_id, "/" + local_path, request.method)
        deployment = getattr(request.app.state.plugin_api, "budgets", DEFAULT_BUDGETS)
        timeout = min(
            DEFAULT_BUDGETS.callback_seconds,
            runtime.budgets.callback_seconds,
            deployment.callback_seconds,
        )
        read_deadline = read_seconds(request.app, request.method)
        if read_deadline:
            timeout = min(timeout, read_deadline)
        output_limit = min(
            DEFAULT_BUDGETS.json_output_bytes,
            runtime.budgets.json_output_bytes,
            deployment.json_output_bytes,
        )
        async with (
            runtime.admit(plugin_id, expected=match.owner, timeout_seconds=timeout) as admission,
            AsyncExitStack() as stack,
        ):
            call = await route_call(
                request,
                services,
                match,
                runtime.budgets.json_input_bytes,
                deadline=admission.deadline,
            )
            result = await route_result(stack, match, call, admission.deadline)
            head = request.method == "HEAD"
            if isinstance(result, Download):
                async with open_attachment(
                    result,
                    DEFAULT_EXPORT_LIMITS,
                    lambda: runtime.snapshot().get(plugin_id) is match.owner,
                    worker=is_worker_dispatch(match.owner.dispatch),
                ) as item:
                    yield attachment(item, head=head)
            else:
                yield json_result(result, output_limit, head=head)

    return ScopedResponse(open_response)
