"""Private operator control plane. Browser and host guards precede this router."""

from __future__ import annotations

import re
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Annotated, Any, cast
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.core.plugin_paths import LOCAL_ID, PLUGIN_ID
from app.core.plugin_release_changes import ReleaseChanges
from app.core.plugin_types import (
    ConfigurationRequirements,
    Manifest,
    PublicReceiver,
    Publisher,
    RegistryEntry,
    SecurityNotice,
)
from app.schemas.plugins import (
    DevelopmentStatus,
    PluginOperationStatus,
    PluginSettingsResponse,
    PluginStatus,
)
from app.services.operations.plugin_activation_records import ActivationAction
from app.services.operations.plugin_management import PluginManagement
from app.services.synchronization.plugin_capacity import IntakeStatus, intake_status

NOT_FOUND = {
    "release_not_found",
    "operation_not_found",
    "plugin_not_installed",
    "receiver_not_found",
}
CONFLICT = {
    "activation_busy",
    "idempotency_conflict",
    "candidate_configuration_required",
    "candidate_claim_in_progress",
    "candidate_changed_refresh_consent",
    "confirmation_unavailable",
    "receiver_grant_target_changed",
    "candidate_expired_or_unbound",
    "invalid_activation_state",
    "candidate_unavailable",
    "safe_mode",
    "origin_reenrollment_required",
    "stale_catalog",
    "release_revoked",
    "release_withdrawn",
    "purge_confirmation_changed",
}
UNAVAILABLE = {
    "unsupported_runtime",
    "management_unavailable",
    "installed_manifest_unavailable",
    "registry_off",
    "registry_unavailable",
    "staging_unavailable",
    "receiver_grants_unavailable",
}


class ManagementRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        endpoint = super().get_route_handler()

        async def handle(request: Request) -> Response:
            query = request.query_params.multi_items()
            if query and not (
                request.method == "GET"
                and self.path == "/api/plugins"
                and query in ([("include_share", "true")], [("include_share", "false")])
            ):
                raise HTTPException(400, "invalid_management_request")
            if not getattr(request.state, "plugin_session", None):
                raise HTTPException(403, "browser_session_required")
            try:
                result = await endpoint(request)
            except RequestValidationError:
                raise HTTPException(422, "invalid_management_request") from None
            except ValueError as exc:
                code = str(exc)
                if code in NOT_FOUND:
                    raise HTTPException(404, code) from None
                if code in CONFLICT:
                    raise HTTPException(409, code) from None
                if code in UNAVAILABLE:
                    raise HTTPException(503, code) from None
                if code in {"preview_limit", "catalog_busy", "archive_busy", "intake_capacity"}:
                    raise HTTPException(429, "plugin_capacity") from None
                raise HTTPException(400, "invalid_management_request") from None
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(503, "management_unavailable") from None
            result.headers["Cache-Control"] = "no-store"
            return result

        return handle


router = APIRouter(prefix="/api/plugins", tags=["plugins"], route_class=ManagementRoute)
type Handle = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{43}$")]
type Key = Annotated[str, Field(min_length=1, max_length=128)]
type Plugin = Annotated[
    str,
    Field(
        pattern=re.compile(r"\A" + PLUGIN_ID.pattern + r"\Z"),
        json_schema_extra={"pattern": "^" + PLUGIN_ID.pattern + "$"},
    ),
]
type Extension = Annotated[
    str,
    Field(
        pattern=re.compile(r"\A" + LOCAL_ID.pattern + r"\Z"),
        json_schema_extra={"pattern": "^" + LOCAL_ID.pattern + "$"},
    ),
]
type Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")]


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Selection(StrictBody):
    version: Annotated[str, Field(min_length=1, max_length=127)]


class Click(StrictBody):
    handle: Handle
    idempotency_key: Key


class Repair(StrictBody):
    idempotency_key: Key


class Settings(StrictBody):
    values: dict[str, JsonValue]


class Secret(StrictBody):
    value: Annotated[str, Field(min_length=1, max_length=16 * 1024)]
    rotate: bool = False


class Generation(StrictBody):
    rotate: bool = False


class Confirmation(StrictBody):
    confirmation: Annotated[
        str, Field(min_length=1, max_length=90, pattern=r"^[0-9]{1,15}\.[0-9a-f]{64}$")
    ]


class SenderGrant(StrictBody):
    endpoint: Annotated[str, Field(min_length=1, max_length=2048)]
    triggers: Annotated[list[str], Field(min_length=1, max_length=64)] = ["manual"]
    local: bool = False


def management(request: Request) -> PluginManagement:
    configured = getattr(getattr(request.app.state, "plugin_api", None), "management", None)
    if configured is None:
        raise HTTPException(503, "management_unavailable")
    return configured


def candidate_header(request: Request) -> str | None:
    values = request.headers.getlist("x-healthos-candidate")
    if len(values) > 1 or (values and not re.fullmatch(r"[A-Za-z0-9_-]{43}", values[0])):
        raise HTTPException(400, "invalid_candidate")
    return values[0] if values else None


async def configuration_target(request: Request, plugin_id: str):
    return await management(request).target(
        plugin_id, request.state.plugin_session, candidate_header(request)
    )


class Inventory(BaseModel):
    safe_mode: bool
    plugins: list[PluginStatus]
    intake: IntakeStatus | None = None
    development: DevelopmentStatus | None = None


class Snapshot(BaseModel):
    generation: int
    digest: str
    generated_at: datetime
    verified_at: datetime
    age_seconds: int
    stale: bool


class Catalog(BaseModel):
    mode: str
    registry_identity: str | None
    snapshot: Snapshot | None
    plugins: list[RegistryEntry]


class Warnings(BaseModel):
    discovery_hidden: bool
    withdrawn: bool
    revoked: bool
    installed: bool
    notices: list[SecurityNotice]


class ReleaseView(BaseModel):
    version: str
    tag: str
    commit: str
    publisher: Publisher
    manifest: Manifest
    archive_sha256: str
    manifest_sha256: str
    generation: int
    security_notice: SecurityNotice | None


class CandidateView(BaseModel):
    registry_identity: str
    tag: str
    publisher: Publisher
    handle: str
    expires_at: datetime
    manifest: Manifest
    requested_receivers: list[PublicReceiver]
    requirements: ConfigurationRequirements
    ready: bool
    warnings: Warnings
    archive_sha256: str
    manifest_sha256: str
    commit: str
    snapshot_generation: int
    snapshot_digest: str
    changes: ReleaseChanges | None


class ReceiverView(BaseModel):
    granted: bool
    handler_enabled: bool
    token_present: bool
    endpoint: str | None
    ingress_verified: bool
    last_ingress_check: datetime | None
    effective_max_body_bytes: int | None
    effective_requests_per_minute: int | None
    confirmation: str | None


class PurgeView(BaseModel):
    setting_keys: list[str]
    secret_keys: list[str]
    cache_entries: int
    confirmation: str


@router.get("", response_model=Inventory, response_model_exclude_unset=True)
async def inventory(request: Request, include_share: bool = False):
    host = management(request)
    plugins = await host.installed()
    result = Inventory(safe_mode=host.lifecycle.safe_mode, plugins=plugins)
    if host.development_status is not None:
        development = await host.development_status(include_share)
        if development is not None:
            result.development = development
    if plugins:
        intake = await intake_status(host.state.sessions)
        if intake.status == "capacity" or intake.used_rows:
            result.intake = intake
    return result


@router.get("/{plugin_id}/releases/{version}", response_model=ReleaseView)
async def release(
    plugin_id: Plugin,
    version: Annotated[str, Field(min_length=1, max_length=127)],
    request: Request,
):
    return await management(request).release(plugin_id, version)


@router.get("/catalog", response_model=Catalog)
async def catalog(request: Request):
    return await management(request).catalog()


@router.post("/catalog/refresh", response_model=Catalog)
async def refresh_catalog(request: Request, body: StrictBody | None = None):
    return await management(request).catalog(refresh=True)


@router.post("/{plugin_id}/preflight", response_model=CandidateView)
async def preflight(plugin_id: Plugin, body: Selection, request: Request):
    return await management(request).details(plugin_id, body.version, request.state.plugin_session)


@router.delete("/{plugin_id}/preflight", response_model=dict[str, bool])
async def cancel_preflight(plugin_id: Plugin, request: Request):
    handle = candidate_header(request) or ""
    await management(request).cancel(plugin_id, request.state.plugin_session, handle)
    return {"cancelled": True}


@router.post("/{plugin_id}/install", response_model=PluginOperationStatus)
@router.post("/{plugin_id}/update", response_model=PluginOperationStatus)
@router.post("/{plugin_id}/enable", response_model=PluginOperationStatus)
async def activate(plugin_id: Plugin, body: Click, request: Request):
    action = cast(ActivationAction, request.scope["route"].path.rsplit("/", 1)[-1])
    return await management(request).activate(
        plugin_id, action, request.state.plugin_session, body.idempotency_key, body.handle
    )


@router.post("/{plugin_id}/disable", response_model=PluginOperationStatus)
@router.post("/{plugin_id}/remove", response_model=PluginOperationStatus)
async def repair(plugin_id: Plugin, body: Repair, request: Request):
    action = cast(ActivationAction, request.scope["route"].path.rsplit("/", 1)[-1])
    return await management(request).activate(
        plugin_id, action, request.state.plugin_session, body.idempotency_key, None
    )


@router.get("/operations/{operation_id}", response_model=PluginOperationStatus)
async def operation(operation_id: UUID, request: Request):
    return await management(request).operation(str(operation_id), request.state.plugin_session)


@router.get("/{plugin_id}/settings", response_model=PluginSettingsResponse)
async def settings(plugin_id: Plugin, request: Request):
    return await management(request).settings(await configuration_target(request, plugin_id))


@router.put("/{plugin_id}/settings", response_model=dict[str, int])
async def write_settings(plugin_id: Plugin, body: Settings, request: Request):
    generation = await management(request).write(
        await configuration_target(request, plugin_id), body.values
    )
    return {"generation": generation}


@router.put("/{plugin_id}/secrets/{name}", response_model=dict[str, bool])
async def write_secret(plugin_id: Plugin, name: Name, body: Secret, request: Request):
    await management(request).secret(
        await configuration_target(request, plugin_id),
        name,
        "set",
        value=body.value,
        rotate=body.rotate,
    )
    return {"present": True}


@router.post("/{plugin_id}/secrets/{name}/generate", response_model=dict[str, str])
async def generate_secret(plugin_id: Plugin, name: Name, body: Generation, request: Request):
    value = await management(request).secret(
        await configuration_target(request, plugin_id), name, "generate", rotate=body.rotate
    )
    return {"token": value}


@router.delete("/{plugin_id}/secrets/{name}", response_model=dict[str, bool])
async def remove_secret(
    plugin_id: Plugin, name: Name, request: Request, body: StrictBody | None = None
):
    host = management(request)
    target = await configuration_target(request, plugin_id)
    await host.secret(target, name, "remove")
    return {"present": (await host.settings(target))["secrets_present"][name]}


@router.get("/{plugin_id}/receivers/{handler}", response_model=ReceiverView)
async def receiver(plugin_id: Plugin, handler: Name, request: Request):
    return await management(request).receiver(plugin_id, handler, request.state.plugin_session)


@router.post("/{plugin_id}/receivers/{handler}/grant", response_model=ReceiverView)
async def grant_receiver(plugin_id: Plugin, handler: Name, body: Confirmation, request: Request):
    return await management(request).receiver(
        plugin_id, handler, request.state.plugin_session, confirm=body.confirmation
    )


@router.post("/{plugin_id}/receivers/{handler}/revoke", response_model=dict[str, bool])
async def revoke_receiver(
    plugin_id: Plugin, handler: Name, request: Request, body: StrictBody | None = None
):
    grants = management(request).grants
    if grants is None:
        raise HTTPException(503, "management_unavailable")
    await grants.revoke(plugin_id, handler, actor_category="operator")
    return {"granted": False}


@router.post("/{plugin_id}/senders/{sender}/enable", response_model=dict[str, bool])
async def enable_sender(plugin_id: Plugin, sender: Extension, body: SenderGrant, request: Request):
    host = management(request)
    if host.sending is None or host.lifecycle.safe_mode:
        raise HTTPException(503, "sender_unavailable")
    await host.sending.enable(
        plugin_id, sender, endpoint=body.endpoint, triggers=body.triggers, local=body.local
    )
    return {"enabled": True}


@router.post("/{plugin_id}/senders/{sender}/revoke", response_model=dict[str, bool])
async def revoke_sender(
    plugin_id: Plugin, sender: Extension, request: Request, body: StrictBody | None = None
):
    sending = management(request).sending
    if sending is None:
        raise HTTPException(503, "sender_unavailable")
    await sending.revoke(plugin_id, sender)
    return {"enabled": False}


@router.post("/{plugin_id}/purge/preview", response_model=PurgeView)
async def purge_preview(plugin_id: Plugin, request: Request, body: StrictBody | None = None):
    return await management(request).purge(plugin_id, request.state.plugin_session)


@router.delete("/{plugin_id}/purge", response_model=dict[str, bool])
async def purge(plugin_id: Plugin, body: Confirmation, request: Request):
    return await management(request).purge(
        plugin_id, request.state.plugin_session, confirm=body.confirmation
    )
