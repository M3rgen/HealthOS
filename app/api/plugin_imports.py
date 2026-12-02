"""Private streaming import, owned progress and receiver status endpoints."""

from inspect import isawaitable
from uuid import UUID

from fastapi import APIRouter, Request
from starlette.responses import JSONResponse

from app.core.plugin_types import ImportSummary
from app.schemas.plugin_extensions import ProgressView, ReceiverSnapshot

from .plugin_dispatch import extensions
from .plugin_extension_http import ExtensionError, errors, private_json

router = APIRouter()


@router.post("/api/plugins/{plugin_id}/imports/{handler}", response_model=ImportSummary)
async def upload(request: Request, plugin_id: str, handler: str) -> JSONResponse:
    async with errors():
        imports = extensions(request.scope).imports
        if imports is None:
            raise ExtensionError(503, "extension_unavailable")
        result = await imports.upload(
            plugin_id, handler, request.scope["headers"], request.stream()
        )
        return private_json(result)


@router.get("/api/plugins/{plugin_id}/operations/{operation_id}", response_model=ProgressView)
async def operation(request: Request, plugin_id: str, operation_id: str) -> JSONResponse:
    async with errors():
        imports = extensions(request.scope).imports
        if imports is None:
            raise ExtensionError(503, "extension_unavailable")
        try:
            if str(UUID(operation_id)) != operation_id:
                raise ValueError
        except ValueError:
            raise ExtensionError(404, "operation_unavailable") from None
        progress = await imports.status(plugin_id, operation_id)
        if progress is None:
            raise ExtensionError(404, "operation_unavailable")
        return private_json(ProgressView.model_validate(progress).model_dump(mode="json"))


@router.get("/api/plugins/{plugin_id}/receiver-status", response_model=ReceiverSnapshot)
async def receiver_status(request: Request, plugin_id: str) -> JSONResponse:
    async with errors():
        service = extensions(request.scope)
        if service.receiver_status is None:
            raise ExtensionError(503, "extension_unavailable")
        metadata = service.sources(plugin_id) if service.sources is not None else ()
        if isawaitable(metadata):
            metadata = await metadata
        status = await service.receiver_status(plugin_id)
        current = await service.imports.current(plugin_id) if service.imports else None
        view = ReceiverSnapshot.model_validate(
            status
            | {
                "sources": [source for source in metadata if source.plugin_id == plugin_id],
                "current_import": current,
            }
        )
        return private_json(view.model_dump(mode="json"))
