"""One explicitly approved destination and one durable identity per external POST."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.plugin_dispatch_errors import OutcomeUnknown, WorkerCapacity, WorkerUnavailable
from app.core.plugin_dispatch_port import dispatch_for, is_worker_dispatch
from app.core.plugin_http import (
    EXCHANGE_TIMEOUT_SECONDS,
    Address,
    HttpTransport,
    PluginHttpClient,
    resolve_addresses,
    validate_url,
)
from app.core.plugin_http_types import PluginHttpError, Response
from app.core.plugin_operation_errors import SendError
from app.core.plugin_types import JsonValue, SyncEvent
from app.db.dialect import database
from app.models.plugin_capacity import reserve_receipt
from app.models.plugins import (
    InstalledPlugin,
    PluginSendDelivery,
    PluginSendGrant,
    PluginSettings,
    PluginVersion,
)

from .plugin_catalog import await_worker
from .plugin_configuration_files import stored_settings
from .plugin_export import ContextFactory, selection
from .plugin_registry import PluginRegistrations, RegisteredDescriptor
from .plugin_send_payload import DeliveryHttp, HttpOptions, Payload, payload
from .plugin_state_storage import canonical_json, digest, state_transaction, utc

if TYPE_CHECKING:
    from app.services.synchronization.plugin_runtime import PluginRuntime


@dataclass(frozen=True)
class ApprovedService:
    """Host-owned maintainer decision. No service is approved by default."""

    endpoint: str
    decision: str
    setting: str = "send_destination"
    receiver_idempotent: bool = False
    local: bool = False

    def __post_init__(self) -> None:
        if (
            not isinstance(self.decision, str)
            or not self.decision.strip()
            or len(self.decision) > 512
            or not isinstance(self.setting, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", self.setting)
            or type(self.receiver_idempotent) is not bool
            or type(self.local) is not bool
        ):
            raise SendError("service_unapproved")
        try:
            host = urlsplit(self.endpoint).hostname or ""
            validate_url(self.endpoint, frozenset({host}))
        except (TypeError, RuntimeError, ValueError):
            raise SendError("service_unapproved") from None


@dataclass(frozen=True)
class ToolTransfer:
    endpoint: str
    tool: str
    args_sha256: str


@dataclass(frozen=True)
class SenderNetwork:
    transport: HttpTransport | None = None
    resolver: Callable[[str], Sequence[Address]] = resolve_addresses


NETWORK = SenderNetwork()


@dataclass(frozen=True)
class SendRequest:
    key: str
    trigger: str = "manual"
    retry: bool = False

    def __post_init__(self) -> None:
        if (
            not isinstance(self.key, str)
            or not (0 < len(self.key) <= 256)
            or type(self.retry) is not bool
        ):
            raise SendError("invalid_delivery_key")


@dataclass(frozen=True)
class SendReceipt:
    id: str
    status: str
    destination: str
    attempts: int
    request_bytes: int
    error_code: str | None


def receipt(row: PluginSendDelivery) -> SendReceipt:
    return SendReceipt(
        row.id, row.status, row.destination, row.attempts, row.request_bytes, row.error_code
    )


@dataclass(frozen=True)
class Intent:
    owner: PluginRegistrations
    descriptor: RegisteredDescriptor
    service: ApprovedService
    selected: dict[str, JsonValue | tuple[str, ...]]
    request: SendRequest
    epoch: str
    origin_live: Callable[[], bool]

    @property
    def selection_digest(self) -> str:
        return digest(canonical_json([self.request.trigger, self.selected]))


class DeliveryAttempt:
    def __init__(self, sending: PluginSending, intent: Intent):
        self.sending, self.intent = sending, intent
        self.open, self.called = True, False
        self.outcome: SendReceipt | None = None
        self.failure: str | None = None
        self.task: asyncio.Task | None = None

    async def issue(self, method: str, url: str, options: HttpOptions) -> Response:
        try:
            if (
                not self.open
                or self.called
                or method != "POST"
                or url != self.intent.service.endpoint
            ):
                raise SendError("destination_refused")
            self.called = True
            self.task = asyncio.current_task()
            self.outcome, response = await self.sending.exchange(self.intent, payload(options))
            if response is None:
                raise SendError("delivery_unavailable")
            return response
        except SendError as error:
            self.failure = str(error)
            raise
        finally:
            if self.task is asyncio.current_task():
                self.task = None

    async def close(self) -> None:
        self.open = False
        worker = self.task
        if worker is not None and worker is not asyncio.current_task():
            worker.cancel()
            await await_worker(self.finish_worker(worker))

    @staticmethod
    async def finish_worker(worker: asyncio.Task) -> None:
        await asyncio.gather(worker, return_exceptions=True)


class PluginSending:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        runtime: PluginRuntime,
        context_factory: ContextFactory,
        services: Mapping[tuple[str, str], ApprovedService] | None = None,
        *,
        network: SenderNetwork = NETWORK,
    ):
        self.sessions, self.runtime, self.context_factory = sessions, runtime, context_factory
        self.services = MappingProxyType(dict(services or {}))
        self.network = network
        self.eligible: Callable[[str], bool] | None = None

    def resolve(
        self, plugin_id: str, sender: str
    ) -> tuple[PluginRegistrations, RegisteredDescriptor, ApprovedService]:
        if self.eligible is not None and not self.eligible(plugin_id):
            raise SendError("service_unapproved")
        owner, descriptor = self.runtime.descriptor(plugin_id, "senders", sender)
        service = self.services.get((plugin_id, sender))
        if service is None or urlsplit(service.endpoint).hostname not in (
            descriptor.registration.hosts or ()
        ):
            raise SendError("service_unapproved")
        return owner, descriptor, service

    async def authority(
        self, session: AsyncSession, owner: PluginRegistrations, service: ApprovedService
    ) -> str:
        plugin = await session.get(InstalledPlugin, owner.plugin_id)
        config = await session.get(PluginSettings, owner.plugin_id)
        release = await session.get(PluginVersion, (owner.plugin_id, owner.version))
        if (
            self.runtime.snapshot().get(owner.plugin_id) is not owner
            or plugin is None
            or not plugin.enabled
            or plugin.state != "active"
            or plugin.current_version != owner.version
            or release is None
            or config is None
            or stored_settings(config.values, release.manifest).get(service.setting)
            != service.endpoint
        ):
            raise SendError("destination_unavailable")
        return digest(
            canonical_json(
                [
                    asdict(service),
                    plugin.registry_identity,
                    plugin.generation,
                    owner.version,
                    release.archive_sha256,
                    config.generation,
                ]
            )
        )

    async def enable(
        self,
        plugin_id: str,
        sender: str,
        *,
        endpoint: str,
        triggers: Sequence[str] = ("manual",),
        local: bool = False,
    ) -> None:
        owner, _, service = self.resolve(plugin_id, sender)
        eligible = {"manual"}
        for item in owner.descriptors:
            if item.interface == "jobs":
                eligible.add("job:" + item.registration.local_id)
            if item.interface == "events":
                eligible.add("event:sync.completed")
        if (
            endpoint != service.endpoint
            or type(local) is not bool
            or local != service.local
            or not triggers
            or len(triggers) > 128
            or not set(triggers) <= eligible
        ):
            raise SendError("destination_refused")
        async with state_transaction(self.sessions, plugin_id) as session:
            authority = await self.authority(session, owner, service)
            grant = await session.get(PluginSendGrant, (plugin_id, sender))
            if grant is None:
                grant = PluginSendGrant(plugin_id=plugin_id, sender=sender)
                session.add(grant)
            changed = sorted(set(triggers))
            if grant.enabled and (grant.authority_sha256, grant.triggers) == (authority, changed):
                return
            grant.enabled, grant.epoch, grant.authority_sha256, grant.triggers = (
                True,
                str(uuid4()),
                authority,
                changed,
            )

    async def revoke(self, plugin_id: str, sender: str) -> None:
        async with state_transaction(self.sessions, plugin_id) as session:
            grant = await session.get(PluginSendGrant, (plugin_id, sender))
            if grant is not None and grant.enabled:
                grant.enabled, grant.epoch = False, str(uuid4())

    async def check(self, session: AsyncSession, intent: Intent) -> PluginSendGrant:
        if not intent.origin_live():
            raise SendError("sender_origin_unavailable")
        authority = await self.authority(session, intent.owner, intent.service)
        grant = await session.get(
            PluginSendGrant, (intent.owner.plugin_id, intent.descriptor.registration.local_id)
        )
        if (
            grant is None
            or not grant.enabled
            or grant.authority_sha256 != authority
            or intent.request.trigger not in grant.triggers
            or intent.epoch
            and grant.epoch != intent.epoch
        ):
            raise SendError("destination_not_enabled")
        return grant

    async def find(self, session: AsyncSession, intent: Intent) -> PluginSendDelivery | None:
        return await session.scalar(
            select(PluginSendDelivery).filter_by(
                plugin_id=intent.owner.plugin_id,
                sender=intent.descriptor.registration.local_id,
                dedupe_sha256=digest(intent.request.key.encode()),
            )
        )

    async def previous(
        self, session: AsyncSession, intent: Intent, row: PluginSendDelivery
    ) -> SendReceipt | None:
        if row.grant_epoch != intent.epoch or row.selection_sha256 != intent.selection_digest:
            raise SendError("delivery_conflict")
        if row.status == "issuing":
            if utc(row.lease_expires_at) > utc(await database(session).clock(session)):
                raise SendError("send_busy")
            row.status, row.error_code = "ambiguous", "delivery_interrupted"
        if row.status != "ambiguous" or not intent.request.retry:
            return receipt(row)
        if not intent.service.receiver_idempotent:
            raise SendError("retry_not_authorized")
        return None

    @asynccontextmanager
    async def tool_http(
        self,
        plugin_id: str,
        sender: str,
        *,
        transfer: ToolTransfer,
        authorized: Callable[[], bool],
    ):
        """Reuse a manually approved sender for the confirmed tool's one exact transfer."""
        owner, descriptor, service = self.resolve(plugin_id, sender)
        if transfer.endpoint != service.endpoint:
            raise SendError("destination_refused")
        intent = Intent(
            owner,
            descriptor,
            service,
            {"tool": transfer.tool, "args_sha256": transfer.args_sha256},
            SendRequest(str(uuid4())),
            "",
            authorized,
        )
        async with state_transaction(self.sessions, plugin_id) as session:
            grant = await self.check(session, intent)
            intent = replace(intent, epoch=grant.epoch)
        attempt = DeliveryAttempt(self, intent)
        try:
            yield DeliveryHttp(attempt.issue)
            if attempt.failure:
                raise SendError(attempt.failure)
        finally:
            await attempt.close()

    async def send(
        self, plugin_id: str, sender: str, selected: Mapping, *, request: SendRequest
    ) -> SendReceipt:
        origin = self.runtime.sending_origin(plugin_id)
        if (
            origin is None
            and request.trigger != "manual"
            or origin is not None
            and (origin.trigger, origin.key) != (request.trigger, request.key)
        ):
            raise SendError("sender_origin_unavailable")
        owner, descriptor, service = self.resolve(plugin_id, sender)
        intent = Intent(
            owner,
            descriptor,
            service,
            selection(selected),
            request,
            "",
            lambda: origin is None or origin.open,
        )
        async with state_transaction(self.sessions, plugin_id) as session:
            grant = await self.check(session, intent)
            intent = replace(intent, epoch=grant.epoch)
            row = await self.find(session, intent)
            if (
                row is not None
                and (existing := await self.previous(session, intent, row)) is not None
            ):
                return existing
        seconds = self.runtime.budgets.job_seconds
        attempt = DeliveryAttempt(self, intent)
        try:
            async with self.runtime.admit(
                plugin_id, expected=owner, timeout_seconds=seconds
            ) as admission:
                await self.invoke_sender(attempt, admission.deadline)
        except OutcomeUnknown:
            if (existing := await self.reconcile(intent)) is not None:
                return existing
            raise
        except WorkerUnavailable:
            if attempt.called and (existing := await self.reconcile(intent)) is not None:
                return existing
            raise
        except ValueError as error:
            if (
                is_worker_dispatch(owner.dispatch)
                and attempt.called
                and str(error) == "callback_timeout"
                and (existing := await self.reconcile(intent)) is not None
            ):
                return existing
            raise
        if attempt.outcome is None:
            raise SendError(attempt.failure or "no_delivery")
        return attempt.outcome

    async def invoke_sender(self, attempt: DeliveryAttempt, deadline: float) -> None:
        intent = attempt.intent
        try:
            context = self.context_factory(intent.owner.plugin_id, DeliveryHttp(attempt.issue))
            await dispatch_for(intent.owner).sender(
                intent.descriptor.registration.callback,
                context,
                MappingProxyType(dict(intent.selected)),
                deadline=deadline,
            )
        except (WorkerUnavailable, WorkerCapacity):
            if is_worker_dispatch(intent.owner.dispatch):
                raise
            if attempt.outcome is None:
                raise SendError(attempt.failure or "sender_failed") from None
        except Exception:
            if attempt.outcome is None:
                raise SendError(attempt.failure or "sender_failed") from None
        finally:
            await attempt.close()

    async def reconcile(self, intent: Intent) -> SendReceipt | None:
        async with state_transaction(self.sessions, intent.owner.plugin_id) as session:
            row = await self.find(session, intent)
            if row is None:
                return None
            # The maximum possible action is reading the original attempt's receipt.
            return await self.previous(
                session, replace(intent, request=replace(intent.request, retry=False)), row
            )

    async def from_job(
        self, plugin_id: str, sender: str, selected: Mapping, *, retry: bool = False
    ) -> SendReceipt:
        origin = self.runtime.sending_origin(plugin_id)
        if origin is None or not origin.trigger.startswith("job:"):
            raise SendError("sender_origin_unavailable")
        return await self.send(
            plugin_id, sender, selected, request=SendRequest(origin.key, origin.trigger, retry)
        )

    async def after_sync(
        self,
        plugin_id: str,
        sender: str,
        event: SyncEvent,
        selected: Mapping,
        *,
        retry: bool = False,
    ) -> SendReceipt:
        return await self.send(
            plugin_id,
            sender,
            selected,
            request=SendRequest(event.id, "event:sync.completed", retry),
        )

    async def claim(self, intent: Intent, data: Payload) -> tuple[SendReceipt, str | None]:
        async with state_transaction(self.sessions, intent.owner.plugin_id) as session:
            accepted = await self.claim_locked(session, intent, data)
        if accepted is None:
            raise SendError("intake_capacity")
        return accepted

    async def claim_locked(
        self, session: AsyncSession, intent: Intent, data: Payload
    ) -> tuple[SendReceipt, str | None] | None:
        await self.check(session, intent)
        row = await self.find(session, intent)
        request_digest = digest(canonical_json([intent.service.endpoint, data.sha256]))
        if row is not None:
            if row.request_sha256 != request_digest:
                raise SendError("delivery_conflict")
            if (existing := await self.previous(session, intent, row)) is not None:
                return existing, None
            row.attempts += 1
        else:
            if not await reserve_receipt(session):
                return None
            row = PluginSendDelivery(
                id=str(uuid4()),
                plugin_id=intent.owner.plugin_id,
                sender=intent.descriptor.registration.local_id,
                dedupe_sha256=digest(intent.request.key.encode()),
                selection_sha256=intent.selection_digest,
                request_sha256=request_digest,
                grant_epoch=intent.epoch,
                destination=urlsplit(intent.service.endpoint).hostname,
                attempts=1,
                request_bytes=len(data.body),
            )
            session.add(row)
        token = str(uuid4())
        row.status, row.lease_owner, row.error_code = "issuing", token, None
        # The clock query must not flush the delivery before its lease is complete.
        with session.no_autoflush:
            now = utc(await database(session).clock(session))
        row.lease_expires_at = now + timedelta(seconds=EXCHANGE_TIMEOUT_SECONDS + 10)
        return receipt(row), token

    async def post(
        self, client: PluginHttpClient, intent: Intent, data: Payload, key: str
    ) -> Response:
        if (
            not intent.origin_live()
            or self.runtime.snapshot().get(intent.owner.plugin_id) is not intent.owner
        ):
            raise SendError("sender_origin_unavailable")
        return await client.request(
            "POST",
            intent.service.endpoint,
            headers=data.headers,
            body=data.body,
            idempotency_key=key,
        )

    async def exchange(self, intent: Intent, data: Payload) -> tuple[SendReceipt, Response | None]:
        accepted, token = await self.claim(intent, data)
        if token is None:
            return accepted, None
        service = intent.service
        client = PluginHttpClient(
            [accepted.destination],
            transport=self.network.transport,
            resolver=self.network.resolver,
            local_destinations=[service.endpoint] if service.local else [],
        )
        # The committed issuing marker precedes the wire. Coordinate the final check with
        # P04 configuration/revocation and keep the fence until the bounded P01 worker exits.
        async with state_transaction(self.sessions, intent.owner.plugin_id) as session:
            row = await session.get(PluginSendDelivery, accepted.id)
            if row is None or row.lease_owner != token or row.status != "issuing":
                raise SendError("delivery_conflict")
            try:
                await self.check(session, intent)
                if utc(row.lease_expires_at) < utc(
                    await database(session).clock(session)
                ) + timedelta(seconds=EXCHANGE_TIMEOUT_SECONDS):
                    raise SendError("delivery_lease_expired")
            except SendError as error:
                row.status, row.error_code = "refused", str(error)
                return receipt(row), None
            try:
                response = await await_worker(self.post(client, intent, data, row.id))
            except SendError as error:
                row.status, row.error_code = "refused", str(error)
                return receipt(row), None
            except asyncio.CancelledError:
                row.status, row.error_code = "ambiguous", "delivery_interrupted"
            except PluginHttpError as error:
                safe_codes = {
                    "redirect_or_not_modified_refused",
                    "network_disabled",
                    "forbidden_address",
                    "dns_resolution_failed",
                    "response_deadline",
                    "response_limit",
                    "peer_address_mismatch",
                }
                row.status = "ambiguous"
                row.error_code = str(error) if str(error) in safe_codes else "transport_failed"
                return receipt(row), None
            else:
                if 200 <= response.status_code < 300:
                    row.status, row.error_code = "delivered", None
                else:
                    row.status, row.error_code = "ambiguous", "destination_rejected"
                return receipt(row), response
        raise asyncio.CancelledError
