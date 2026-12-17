"""Private Apple Health export upload and import history."""

import re
from collections.abc import AsyncIterator
from typing import Annotated
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.requests import ClientDisconnect

from app.api.deps import require_job_request
from app.api.deps import settings as settings_dep
from app.api.read_limits import request_session
from app.core.config import Settings
from app.db.contracts import OwnershipLost
from app.schemas.apple import AppleImportRow, ApplePackagePage, AppleStatus
from app.services.providers import apple_import, apple_import_status, apple_packages


class AppleRoute(APIRoute):
    def get_route_handler(self):
        endpoint = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await endpoint(request)
            except RequestValidationError as exc:
                # FastAPI echoes the rejected input by default.
                return JSONResponse(
                    status_code=422,
                    content={
                        "detail": [
                            {key: error[key] for key in ("loc", "msg", "type")}
                            for error in exc.errors()
                        ]
                    },
                )

        return handle


router = APIRouter(prefix="/api/apple", tags=["apple"], route_class=AppleRoute)
IMPORT_TYPES = frozenset(
    {"application/zip", "application/xml", "text/xml", "application/octet-stream"}
)
FILENAME_HEADER = "x-apple-export-filename"


def sessions_dep(request: Request) -> async_sessionmaker:
    return request.app.state.apple_sessions


async def _chunks(request: Request) -> AsyncIterator[bytes]:
    try:
        async for chunk in request.stream():
            yield chunk
    except ClientDisconnect as exc:
        raise apple_import.ImportInterrupted(
            apple_import_status.IMPORT_ERRORS["interrupted"]
        ) from exc


def _check_upload(request: Request, limit: int) -> None:
    kind = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if kind not in IMPORT_TYPES:
        raise HTTPException(415, "Yalnız Apple Sağlık ZIP veya XML dosyası yüklenebilir.")
    lengths = request.headers.getlist("content-length")
    if lengths:
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0]):
            raise HTTPException(400, "Content-Length başlığı geçersiz.")
        if int(lengths[0]) > limit:
            raise HTTPException(413, "Dosya yükleme boyutu sınırını aşıyor.")


@router.post(
    "/import",
    dependencies=[Depends(require_job_request)],
    response_model=AppleImportRow,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                kind: {"schema": {"type": "string", "format": "binary"}}
                for kind in sorted(IMPORT_TYPES)
            },
        }
    },
)
async def apple_import_upload(
    request: Request,
    response: Response,
    settings: Settings = Depends(settings_dep),
    sessions: async_sessionmaker = Depends(sessions_dep),
) -> AppleImportRow:
    """Read the raw body without form parsing or buffering the full export."""
    response.headers["Cache-Control"] = "no-store"
    _check_upload(request, settings.apple_import_max_upload_bytes)
    filename = unquote(request.headers.get(FILENAME_HEADER, ""))
    try:
        return await apple_import.import_stream(
            sessions,
            _chunks(request),
            origin=apple_import_status.UPLOAD,
            filename=filename,
            max_bytes=settings.apple_import_max_upload_bytes,
            max_uncompressed=settings.apple_import_max_uncompressed,
        )
    except apple_import.AppleImportError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except (SQLAlchemyError, OwnershipLost) as exc:
        raise HTTPException(503, apple_import_status.IMPORT_ERRORS["archive_unavailable"]) from exc


@router.get("/status", response_model=AppleStatus)
async def apple_status(
    request: Request, response: Response, sessions: async_sessionmaker = Depends(sessions_dep)
) -> AppleStatus:
    """Current import progress and recent file and phone receipts."""
    response.headers["Cache-Control"] = "no-store"
    try:
        async with request_session(sessions, request) as session:
            return await apple_import_status.import_status(session)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Apple Sağlık içe aktarma durumu okunamadı.") from exc


@router.get("/imports/{import_id}/package", response_model=ApplePackagePage)
async def apple_package(
    request: Request,
    response: Response,
    import_id: Annotated[int, Path(ge=1, le=2**63 - 1)],
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    sessions: async_sessionmaker = Depends(sessions_dep),
) -> ApplePackagePage:
    """Return a page of ZIP directory metadata for a completed upload stream."""
    response.headers["Cache-Control"] = "no-store"
    try:
        async with request_session(sessions, request) as session:
            package = await apple_packages.package_page(session, import_id, offset, limit)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Apple Sağlık dosya özeti okunamadı.") from exc
    if package is None:
        raise HTTPException(404, "Bu içe aktarma için dosya özeti yok.")
    return package
