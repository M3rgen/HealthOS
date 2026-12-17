"""Private HTTP lookup of an already-rendered dashboard selection."""

from dataclasses import dataclass
from datetime import date, datetime
from re import fullmatch
from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Query, Request, Response
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.auth import authenticated_ui_binding, same_origin_form
from app.core.config import Settings
from app.core.timeutil import iana_zone
from app.schemas.dashboard_explanation import DashboardExplanation, DashboardExplanationError
from app.services.dashboard_views import explanation_cache
from app.services.interpretation import Metric

BOARD_HEADER = "X-HealthOS-Board"
OPT_IN_HEADER = "X-HealthOS-Explain"
MALFORMED_DETAIL = "Girdi geçersiz. Lütfen değerleri kontrol edin."
PRIVATE_NO_STORE = {"Cache-Control": "private, no-store"}
EXPLANATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    code: {"model": DashboardExplanationError} for code in (409, 410, 422)
}
_CACHE = explanation_cache.ExplanationCache()


def opted_in(headers: Headers) -> bool:
    return headers.getlist(OPT_IN_HEADER) == ["1"]


def _private_read(scope: Scope) -> bool:
    if scope["type"] != "http" or scope["method"] != "GET":
        return False
    path = scope["path"]
    return path == "/api/dashboard/explanation" or (
        path == "/api/dashboard" and opted_in(Headers(raw=scope["headers"]))
    )


def private_cache_boundary(app: ASGIApp) -> ASGIApp:
    async def application(scope: Scope, receive: Receive, send: Send) -> None:
        if not _private_read(scope):
            await app(scope, receive, send)
            return

        async def send_private(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(PRIVATE_NO_STORE)
            await send(message)

        await app(scope, receive, send_private)

    return application


def owner(request: Request, settings: Settings | None) -> str | None:
    if not same_origin_form(request.headers, request.url.scheme):
        return None
    return authenticated_ui_binding(
        settings.app_ui_token if settings is not None else None,
        request.headers,
        getattr(request.app.state, "ui_sessions", None),
        request.scope,
    )


def publish(owner_id: str | None, snapshot: explanation_cache.FrozenBoard | None) -> str:
    if snapshot is None or owner_id is None:
        return explanation_cache.CAPTURE_UNAVAILABLE
    return _CACHE.publish(owner_id, snapshot)


def _malformed() -> HTTPException:
    return HTTPException(422, MALFORMED_DETAIL, headers=PRIVATE_NO_STORE)


def _parse_lookup(request: Request, day: str, timezone: str) -> date:
    for name in request.query_params:
        if (
            name not in {"day", "timezone", "metric", "selection_key", "offset"}
            or len(request.query_params.getlist(name)) != 1
        ):
            raise _malformed()
    if len(request.headers.getlist(BOARD_HEADER)) != 1:
        raise _malformed()
    raw_offset = request.query_params.get("offset")
    if raw_offset is not None and fullmatch(r"[0-9]+", raw_offset) is None:
        raise _malformed()
    try:
        civil = date.fromisoformat(day)
        zone = iana_zone(timezone)
        if civil.isoformat() != day or civil > datetime.now(zone).date():
            raise ValueError
    except ValueError:
        raise _malformed() from None
    return civil


@dataclass(frozen=True)
class ExplanationParameters:
    day: Annotated[str, Query(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
    timezone: Annotated[str, Query(min_length=1, max_length=128)]
    metric: Metric
    selection_key: Annotated[str, Query(pattern=r"^[0-9a-f]{16}$")]
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0


async def explanation(
    request: Request,
    response: Response,
    params: Annotated[ExplanationParameters, Depends()],
    reference: Annotated[str, Header(alias=BOARD_HEADER, pattern=r"^[0-9a-f]{32}$")],
) -> DashboardExplanation:
    civil = _parse_lookup(request, params.day, params.timezone)
    response.headers.update(PRIVATE_NO_STORE)
    query = explanation_cache.CellLookup(
        civil, params.timezone, params.metric, params.selection_key, params.offset
    )
    try:
        return _CACHE.read(
            owner(request, getattr(request.app.state, "settings", None)), reference, query
        )
    except explanation_cache.ExplanationRefusal as exc:
        raise HTTPException(exc.status, exc.code, headers=PRIVATE_NO_STORE) from None
