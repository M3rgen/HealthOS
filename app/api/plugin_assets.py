"""Authenticated API-1 asset responses and the host-wide service-worker guard."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.plugin_code import DIGEST
from app.core.plugin_paths import MIME_TYPES, PLUGIN_ID
from app.core.plugin_validation import PluginValidationError
from app.services.operations.plugin_loader import PluginLoadError
from app.services.operations.plugin_worker_loader import WorkerPlugin
from app.services.synchronization.plugin_runtime import PluginRuntime, PluginRuntimeError

router = APIRouter(tags=["plugins"])


class SlotFiles(BaseModel):
    module: str
    styles: list[str]
    slots: list[str]


class ActiveFrontend(BaseModel):
    id: str
    version: str
    generation: int
    state: Literal["active"] = "active"
    enabled: Literal[True] = True
    archive_sha256: str
    frontend: SlotFiles
    strings: dict[str, dict[str, str]]


@dataclass(frozen=True)
class PluginAssets:
    runtime: PluginRuntime
    active: Callable[[str], Awaitable[WorkerPlugin | None]]

    @asynccontextmanager
    async def serving(self, plugin_id: str) -> AsyncIterator[WorkerPlugin]:
        published = self.runtime.snapshot().get(plugin_id)
        if not PLUGIN_ID.fullmatch(plugin_id) or published is None:
            raise HTTPException(404, "asset_unavailable")
        try:
            async with self.runtime.admit(plugin_id, expected=published):
                release = await self.active(plugin_id)
                if release is None or release.registrations is not published:
                    raise PluginLoadError("asset_unavailable")
                yield release
                if await self.active(plugin_id) is not release:
                    raise PluginLoadError("asset_unavailable")
        except SQLAlchemyError:
            raise HTTPException(503, "assets_unavailable") from None
        except PluginRuntimeError as error:
            if str(error) in {"runtime_capacity", "callback_timeout"}:
                raise HTTPException(503, "asset_busy") from None
            raise HTTPException(404, "asset_unavailable") from None
        except (PluginLoadError, PluginValidationError, OSError):
            raise HTTPException(404, "asset_unavailable") from None

    async def read(self, plugin_id: str, digest: str, name: str) -> tuple[bytes, str]:
        mime = MIME_TYPES.get(PurePosixPath(name).suffix)
        if not DIGEST.fullmatch(digest) or mime is None:
            raise HTTPException(404, "asset_unavailable")
        async with self.serving(plugin_id) as release:
            if release.record.archive_sha256 != digest:
                raise PluginLoadError("asset_unavailable")
            return await release.read_asset(name), mime


@router.get("/api/plugins/{plugin_id}/assets", response_model=ActiveFrontend)
async def frontend(request: Request, plugin_id: str) -> ActiveFrontend:
    assets: PluginAssets | None = request.app.state.plugin_api.assets
    if assets is None:
        raise HTTPException(404, "asset_unavailable")
    async with assets.serving(plugin_id) as release:
        descriptor = release.registrations.frontend
        if descriptor is None:
            raise HTTPException(404, "asset_unavailable")
        record = release.record
        return ActiveFrontend(
            id=record.plugin_id,
            version=record.version,
            generation=record.generation,
            archive_sha256=record.archive_sha256,
            strings=release.strings,
            frontend=SlotFiles(
                module=descriptor["module"],
                styles=descriptor.get("styles", []),
                slots=descriptor["slots"],
            ),
        )


@router.api_route(
    "/api/plugins/{plugin_id}/assets/{digest}/{name:path}",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def plugin_asset(request: Request, plugin_id: str, digest: str, name: str) -> Response:
    assets: PluginAssets | None = request.app.state.plugin_api.assets
    if assets is None:
        raise HTTPException(404, "asset_unavailable")
    body, mime = await assets.read(plugin_id, digest, name)
    return Response(
        body if request.method == "GET" else b"",
        headers={
            "Content-Type": mime,
            "Content-Length": str(len(body)),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


class PluginWorkerGuard:
    """Core has no service-worker script endpoints. Ordinary workers keep the dashboard CSP."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if any(
            key.lower() == b"service-worker"
            or (
                key.lower() == b"sec-fetch-dest"
                and b"serviceworker" in (part.strip().lower() for part in value.split(b","))
            )
            for key, value in scope["headers"]
        ):
            await Response(status_code=403, headers={"Cache-Control": "no-store"})(
                scope, receive, send
            )
            return

        async def send_without_scope_override(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if "Service-Worker-Allowed" in headers:
                    del headers["Service-Worker-Allowed"]
            await send(message)

        await self.app(scope, receive, send_without_scope_override)
