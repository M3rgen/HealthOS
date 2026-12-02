"""Public Health Auto Export receiver. Host admission precedes this router."""

import asyncio
import logging

import anyio.to_thread
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.requests import ClientDisconnect

from app.api.apple import sessions_dep
from app.api.deps import bounded_body, require_budget, require_either_budget
from app.api.deps import settings as settings_dep
from app.core.apple_receiver_token import BEARER, read_receiver_token
from app.core.auth import token_matches
from app.core.config import Settings
from app.core.logging import event
from app.core.receiver_endpoints import APPLE_RECEIVER_PATH
from app.db.contracts import OwnershipLost
from app.services.providers import apple_receiver

logger = logging.getLogger(__name__)
router = APIRouter()
RETRY = {"Retry-After": "30"}
BODY_READ_TIMEOUT_SECONDS = 120


def _bearer(request: Request) -> str | None:
    values = request.headers.getlist("authorization")
    match = BEARER.fullmatch(values[0]) if len(values) == 1 else None
    return match[1] if match is not None else None


def _dedicated_token(settings: Settings, token: str) -> bool:
    google = settings.google_health_webhook_authorization.strip()
    scheme, _, credentials = google.partition(" ")
    google_token = credentials.strip() if scheme.lower() in {"basic", "bearer"} else None
    return not any(
        token_matches(token, other) for other in (settings.app_ui_token, google, google_token)
    )


async def _read_body(request: Request, limit: int) -> bytes:
    try:
        async with asyncio.timeout(BODY_READ_TIMEOUT_SECONDS):
            return await bounded_body(request, limit)
    except TimeoutError:
        raise HTTPException(408, "İstek gövdesi zamanında tamamlanmadı.") from None


@router.post(APPLE_RECEIVER_PATH, include_in_schema=False)
async def apple_health_receiver(
    request: Request,
    settings: Settings = Depends(settings_dep),
    sessions: async_sessionmaker = Depends(sessions_dep),
) -> dict[str, str]:
    path = settings.apple_receiver_token_file
    if path is None:
        raise HTTPException(404, "Not Found")
    limits = request.app.state.write_limits
    bearer = _bearer(request)
    if bearer is None:
        require_budget(limits.apple_unauthorized)
    else:
        require_either_budget(limits.apple_unauthorized, limits.apple_receiver)
    token = await anyio.to_thread.run_sync(read_receiver_token, path)
    if token is not None and not _dedicated_token(settings, token):
        token = None
    authorized = token is not None and token_matches(token, bearer)
    # A well-formed bearer needs the current file to select its budget, including after rotation.
    if bearer is not None:
        require_budget(limits.apple_receiver if authorized else limits.apple_unauthorized)
    if token is None:
        raise HTTPException(503, "Apple Sağlık alıcısının belirteci kullanılamıyor.")
    if not authorized:
        raise HTTPException(401, "Apple Sağlık alıcısının kimlik doğrulaması başarısız.")
    if not limits.apple_delivery.acquire(blocking=False):
        raise HTTPException(503, "Apple Sağlık alıcısı şu anda meşgul.", headers=RETRY)
    try:
        body = await _read_body(request, settings.apple_receiver_max_body_bytes)
        result = await apple_receiver.receive_hae(sessions, body, request.headers)
    except ClientDisconnect:
        raise HTTPException(400, "İstek gövdesi tamamlanmadı.") from None
    except (SQLAlchemyError, OwnershipLost) as exc:
        event(logger, "APPLE_RECEIVER_ARCHIVE_UNAVAILABLE", error_type=type(exc).__name__)
        raise HTTPException(503, "Apple Sağlık arşivi kullanılamıyor.", headers=RETRY) from None
    finally:
        limits.apple_delivery.release()
    if result == "busy":
        raise HTTPException(503, "Apple Sağlık arşivi şu anda meşgul.", headers=RETRY)
    if result == "invalid":
        raise HTTPException(400, "Health Auto Export gövdesi geçersiz.")
    return {"status": result}
