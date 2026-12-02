"""The single POST and bounded request payload exposed to sender callbacks."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TypedDict, Unpack

from app.core.plugin_http import request_headers
from app.core.plugin_http_types import Response
from app.core.plugin_operation_errors import SendError
from app.core.plugin_types import DEFAULT_BUDGETS, JsonValue
from app.core.plugin_validation import bounded_value

from .plugin_state_storage import canonical_json, digest


class HttpOptions(TypedDict, total=False):
    headers: Mapping[str, str] | None
    body: bytes | None
    json: JsonValue
    idempotency_key: str | None


@dataclass(frozen=True)
class Payload:
    headers: Mapping[str, str]
    body: bytes
    sha256: str


def payload(options: HttpOptions) -> Payload:
    if (
        options.keys() - {"headers", "json", "body", "idempotency_key"}
        or options.get("idempotency_key") is not None
    ):
        raise SendError("invalid_send_request")
    try:
        fields = {k.lower(): v for k, v in request_headers(options.get("headers")).items()}
        if "idempotency-key" in fields:
            raise SendError("invalid_send_request")
        raw = options.get("body")
        value = options.get("json")
        if value is not None:
            if raw is not None:
                raise SendError("invalid_send_request")
            bounded_value(value, postgres=True)
            raw = canonical_json(value)
            fields["content-type"] = "application/json"
        if raw is None:
            raw = b""
        if not isinstance(raw, bytes) or len(raw) > DEFAULT_BUDGETS.json_input_bytes:
            raise SendError("invalid_send_request")
        return Payload(fields, raw, digest(canonical_json([fields, digest(raw)])))
    except Exception:
        raise SendError("invalid_send_request") from None


class DeliveryHttp:
    """The callback receives only HTTP operations scoped to its current delivery."""

    def __init__(self, issue: Callable[[str, str, HttpOptions], Awaitable[Response]]):
        self.__issue = issue

    async def post(self, url: str, *, json: JsonValue) -> Response:
        return await self.__issue("POST", url, {"json": json})

    async def request(self, method: str, url: str, **options: Unpack[HttpOptions]) -> Response:
        return await self.__issue(method, url, options)
