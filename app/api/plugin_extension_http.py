"""Host-owned response envelopes for private plugin extensions and public receiver delivery."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Message, Receive, Scope, Send

from app.core.plugin_dispatch_errors import OutcomeUnknown, WorkerCapacity, WorkerUnavailable
from app.core.plugin_types import DEFAULT_BUDGETS
from app.core.plugin_validation import bounded_value
from app.core.plugin_wire import WorkerCode
from app.services.operations.plugin_export import ExportAttachment, ExportError
from app.services.operations.plugin_sending import SendError
from app.services.providers.plugin_ingress import IngressError, length
from app.services.synchronization.plugin_runtime import PluginRuntimeError

NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


class ExtensionError(HTTPException):
    def __init__(self, status: int, code: str):
        super().__init__(status, code, headers=NO_STORE)


class InvalidRouteResult(ExtensionError):
    def __init__(self):
        super().__init__(502, "invalid_route_result")


def private_json(content: object) -> JSONResponse:
    return JSONResponse(content, headers=NO_STORE)


@asynccontextmanager
async def errors() -> AsyncIterator[None]:
    try:
        yield
    except ExtensionError:
        raise
    except IngressError as error:
        known = {
            "handler_unavailable",
            "receiver_unconfigured",
            "invalid_credentials",
            "receiver_rate_limit",
            "invalid_length",
            "body_limit",
            "unsupported_media",
            "invalid_filename",
            "delivery_expired",
            "invalid_delivery_metadata",
            "invalid_delivery",
            "invalid_metadata",
            "delivery_conflict",
            "nonce_conflict",
            "import_busy",
            "import_failed",
            "runtime_capacity",
            "archive_capacity",
            "stream_timeout",
            "ingress_unavailable",
            "import_stalled",
            "incomplete_import",
            "callback_timeout",
            "import_lease_lost",
            "worker_unavailable",
            "outcome_unknown",
        }
        status = (
            error.status_code
            if error.status_code in {400, 401, 404, 408, 409, 413, 415, 429, 503}
            else 503
        )
        raise ExtensionError(
            status, str(error) if str(error) in known else "ingress_failed"
        ) from None
    except ExportError as error:
        if str(error) == "invalid_selection":
            raise ExtensionError(400, "invalid_selection") from None
        raise ExtensionError(502, "export_failed") from None
    except SendError as error:
        if str(error) in {"invalid_delivery_key", "invalid_selection"}:
            raise ExtensionError(400, "invalid_send") from None
        if str(error) in {"send_busy", "delivery_conflict", "retry_not_authorized"}:
            raise ExtensionError(409, "delivery_conflict") from None
        if str(error) in {
            "destination_not_enabled",
            "destination_refused",
            "destination_unavailable",
            "service_unapproved",
            "sender_origin_unavailable",
        }:
            raise ExtensionError(403, "send_refused") from None
        if str(error) == "intake_capacity":
            raise ExtensionError(503, "send_unavailable") from None
        raise ExtensionError(502, "send_failed") from None
    except (WorkerUnavailable, WorkerCapacity) as error:
        raise worker_error(error) from None
    except PluginRuntimeError as error:
        if str(error) == "callback_timeout":
            raise ExtensionError(504, "plugin_callback_timeout") from None
        if str(error) == "plugin_unavailable":
            raise ExtensionError(404, "plugin_unavailable") from None
        raise ExtensionError(503, "plugin_unavailable") from None
    except Exception:
        raise ExtensionError(503, "extension_unavailable") from None


def worker_error(error: WorkerUnavailable | WorkerCapacity) -> ExtensionError:
    if isinstance(error, OutcomeUnknown):
        return ExtensionError(503, error.outcome)
    if isinstance(error, WorkerCapacity):
        return ExtensionError(503, "runtime_capacity")
    if error.code is WorkerCode.TIMEOUT:
        return ExtensionError(504, "plugin_callback_timeout")
    return ExtensionError(503, "worker_unavailable")


def distinct(pairs: list[tuple[str, Any]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def parse_json(raw: bytes) -> Any:
    try:
        return bounded_value(json.loads(raw.decode("utf-8"), object_pairs_hook=distinct))
    except (RecursionError, ValueError, TypeError):
        raise ExtensionError(400, "invalid_json") from None


async def body(request: Request, limit: int) -> bytes:
    headers = request.scope["headers"]
    declared = length(headers, limit)
    result = bytearray()
    async for block in request.stream():
        if len(result) + len(block) > limit:
            raise ExtensionError(413, "body_limit")
        result.extend(block)
    if declared is not None and len(result) != declared:
        raise ExtensionError(400, "invalid_length")
    return bytes(result)


async def selection_request(request: Request) -> dict:
    types = request.headers.getlist("content-type")
    if len(types) != 1 or types[0].split(";")[0].strip().lower() != "application/json":
        raise ExtensionError(415, "unsupported_media")
    document = parse_json(await body(request, DEFAULT_BUDGETS.json_input_bytes))
    if not isinstance(document, dict):
        raise ExtensionError(400, "invalid_selection")
    return document


def attachment(item: ExportAttachment, *, head: bool = False) -> Response:
    headers = NO_STORE | item.headers
    if head:
        return Response(headers=headers, media_type=item.media_type)
    response = WorkerStreamingResponse if item.worker else StreamingResponse
    return response(item.body, media_type=item.media_type, headers=headers)


class ScopedResponse(Response):
    """Keep the runtime admission in the ASGI owner task until the response closes."""

    def __init__(self, open_response: Callable[[], AbstractAsyncContextManager[Response]]):
        super().__init__()
        self.open_response = open_response

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False

        async def publish(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            async with errors(), self.open_response() as result:
                await result(scope, receive, publish)
        except ExtensionError as error:
            if started:
                raise RuntimeError("plugin_stream_interrupted") from None
            await JSONResponse({"detail": error.detail}, error.status_code, headers=NO_STORE)(
                scope, receive, send
            )


class WorkerStreamingResponse(StreamingResponse):
    """Close a worker download even while its next chunk is pending."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        version = tuple(map(int, scope.get("asgi", {}).get("spec_version", "2.0").split(".")))
        if version < (2, 4):
            await super().__call__(scope, receive, send)
            return
        streaming = asyncio.create_task(self.stream_response(send))
        disconnect = asyncio.create_task(self.listen_for_disconnect(receive))
        try:
            done, _ = await asyncio.wait(
                (streaming, disconnect), return_when=asyncio.FIRST_COMPLETED
            )
            if streaming in done:
                streaming.result()
            if disconnect in done:
                disconnect.result()
                if streaming not in done:
                    raise ExtensionError(503, "extension_unavailable")
        finally:
            for task in (streaming, disconnect):
                if not task.done():
                    task.cancel()
            await asyncio.gather(streaming, disconnect, return_exceptions=True)
