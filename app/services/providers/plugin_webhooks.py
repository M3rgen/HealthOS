"""Authenticate webhook bodies, keep raw evidence and atomically acknowledge delivery."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugin_dispatch_errors import OutcomeUnknown, WorkerCapacity, WorkerUnavailable
from app.core.plugin_dispatch_port import dispatch_for, is_worker_dispatch
from app.core.plugin_sdk_protocol import CheckoutUnavailable
from app.core.plugin_types import ImportSummary, PayloadReceipt
from app.core.request_limits import RequestBudget
from app.db.dialect import database, dialect_insert
from app.db.plugin_connection_credits import checkout_wait, connection_credits
from app.db.plugin_sql import close_plugin_session, commit_plugin_result, plugin_unit
from app.models.plugin_archive import PluginImportOperation, PluginWebhookDelivery
from app.services.archive import BYTE_LIMIT, PayloadMetadata, store_payload

if TYPE_CHECKING:
    from app.services.operations import plugin_registry, plugin_settings
    from app.services.synchronization.plugin_runtime import CallbackAdmission

from .plugin_ingress import (
    BodyStream,
    DeliveryArchiveAccess,
    Headers,
    IngressArchive,
    IngressCall,
    IngressError,
    IngressHost,
    length,
    private_headers,
    protected_ingress,
    summary,
    values,
)


@dataclass(frozen=True)
class SourceReplay:
    delivery_header: bytes | None = None
    timestamp_header: bytes | None = None
    nonce_header: bytes | None = None
    skew_seconds: int = 300

    def __post_init__(self):
        if (self.timestamp_header is None) != (self.nonce_header is None) or self.skew_seconds <= 0:
            raise ValueError("invalid_replay_policy")

    def keys(self, headers: Headers, now: float) -> tuple[str | None, str | None]:
        def field(name: bytes) -> bytes:
            parts = values(headers, name.lower())
            if len(parts) != 1 or not 0 < len(parts[0]) <= 256:
                raise IngressError(400, "invalid_delivery_metadata")
            return parts[0]

        key = None
        if self.delivery_header:
            key = "id:" + hashlib.sha256(field(self.delivery_header)).hexdigest()
        if self.timestamp_header and self.nonce_header:
            recorded = field(self.timestamp_header)
            if (
                not recorded.isdigit()
                or len(recorded) > 12
                or abs(now - int(recorded)) > self.skew_seconds
            ):
                raise IngressError(400, "delivery_expired")
            return key, "nonce:" + hashlib.sha256(field(self.nonce_header)).hexdigest()
        return key, None


@dataclass(frozen=True)
class ReceiverPolicy:
    enabled: bool = True
    max_body_bytes: int | None = None
    authorized_per_minute: int | None = None
    unauthorized_per_minute: int | None = None
    media_types: tuple[str, ...] | None = None
    allow_missing_media: bool = True
    replay: SourceReplay = SourceReplay()
    check_public_endpoint: bool = False
    endpoint: str | None = None


@dataclass(frozen=True)
class Delivery:
    plugin: str
    handler: str
    key: str
    nonce: str | None
    body: bytes
    media: str
    headers: dict[str, str]


class PluginWebhooks:
    def __init__(
        self,
        host: IngressHost,
        *,
        secret: Callable[[str, str], Awaitable[str | None]],
        policy: Callable[[str, str], Awaitable[ReceiverPolicy]],
        grants: plugin_settings.ReceiverGrants | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.host, self.secret, self.policy, self.grants, self.clock = (
            host,
            secret,
            policy,
            grants,
            clock,
        )
        self._budgets: dict[tuple[str, str, bool], RequestBudget] = {}

    def charge(self, plugin: str, handler: str, good: bool, rate: int) -> None:
        key = plugin, handler, good
        bucket = self._budgets.get(key)
        if bucket is None:
            for old in tuple(self._budgets):
                published = self.host.registry.snapshot().get(old[0])
                if published is None or not any(
                    d.interface == "webhooks" and d.registration.local_id == old[1]
                    for d in published.descriptors
                ):
                    self._budgets.pop(old, None)
            bucket = self._budgets[key] = RequestBudget(rate)
        bucket.capacity = rate
        if bucket.retry_after() is not None:
            raise IngressError(429, "receiver_rate_limit")

    async def credentials(
        self,
        plugin: str,
        descriptor: plugin_registry.RegisteredDescriptor,
        headers: Headers,
        policy: ReceiverPolicy,
        *,
        public: bool,
    ) -> None:
        try:
            token = await self.secret(plugin, descriptor.options["secret"])
        except Exception:
            token = None
        if public:
            supplied = values(headers, b"authorization")
            candidate = supplied[0].split(b" ", 1) if len(supplied) == 1 else []
            actual = (
                candidate[1] if len(candidate) == 2 and candidate[0].lower() == b"bearer" else b""
            )
        else:
            supplied = values(headers, b"x-healthos-webhook-token")
            actual = supplied[0] if len(supplied) == 1 else b""
        if public and token and len(token) < 32:
            token = None
        good = bool(token) and hmac.compare_digest(actual, token.encode("utf-8") if token else b"")
        rate = policy.authorized_per_minute if good else policy.unauthorized_per_minute
        self.charge(
            plugin,
            descriptor.registration.local_id,
            good,
            min(descriptor.options["requests_per_minute"], rate if rate is not None else 1000),
        )
        if not token:
            raise IngressError(503, "receiver_unconfigured")
        if not good:
            raise IngressError(401, "invalid_credentials")

    @protected_ingress()
    async def receive(
        self,
        plugin_id: str,
        handler: str,
        headers: Headers,
        chunks: AsyncIterator[bytes],
        *,
        grant: plugin_settings.ReceiverGrant | None = None,
    ) -> ImportSummary:
        published, item = self.host.handler(plugin_id, handler, "webhooks")
        policy = await self.policy(plugin_id, handler)
        if not policy.enabled:
            raise IngressError(404, "handler_unavailable")
        if grant is not None and (
            self.grants is None
            or (policy.check_public_endpoint and policy.endpoint != grant.endpoint)
            or (grant.plugin_id, grant.handler) != (plugin_id, handler)
            or not any(receiver["handler"] == handler for receiver in published.receivers)
            or not await self.grants.allows(grant, handler_enabled=True)
        ):
            raise IngressError(404, "handler_unavailable")
        async with self.host.runtime.admit(plugin_id, expected=published) as admission:
            await self.credentials(plugin_id, item, headers, policy, public=grant is not None)
            maximum = min(BYTE_LIMIT, item.options["max_body_bytes"])
            if policy.max_body_bytes is not None:
                maximum = min(maximum, policy.max_body_bytes)
            declared = length(headers, maximum)
            media = check_media(headers, policy)
            delivery_id, nonce = policy.replay.keys(headers, self.clock())
            with self.host.admission.reserve(
                maximum if declared is None else declared
            ) as reservation:
                private = dict(private_headers(headers))
                stream = BodyStream(chunks, maximum, declared, self.host.idle_seconds)
                content = bytearray()
                async for chunk in stream.read():
                    content.extend(chunk)
                body = bytes(content)
                key = delivery_id or "body:" + hashlib.sha256(body).hexdigest()
                delivery = Delivery(plugin_id, handler, key, nonce, body, media, private)
                self.host.admission.begin_write(reservation)
                self.host.admission.charge(reservation, len(body))
                receipt = await self.capture(delivery, admission)
                return await self.process(delivery, receipt, item, admission)

    @asynccontextmanager
    async def delivery_session(self, admission: CallbackAdmission) -> AsyncIterator[AsyncSession]:
        if not is_worker_dispatch(admission.published.dispatch):
            async with self.host.sessions.begin() as session:
                yield session
            return
        async with AsyncExitStack() as stack:
            try:
                checkout = await stack.enter_async_context(
                    connection_credits(self.host.sessions).take(
                        admission.deadline, independent=True
                    )
                )
                session = await stack.enter_async_context(
                    close_plugin_session(self.host.sessions())
                )
                await stack.enter_async_context(plugin_unit(session))
                async with checkout_wait(checkout):
                    await session.connection()
            except CheckoutUnavailable:
                raise IngressError(503, "runtime_capacity") from None
            yield session

    async def capture(self, d: Delivery, admission: CallbackAdmission) -> PayloadReceipt:
        table = PluginWebhookDelivery
        async with self.delivery_session(admission) as session:
            receipt = await store_payload(
                session,
                d.plugin,
                self.host.binding(d.plugin).source_code,
                d.body,
                PayloadMetadata(d.media, d.handler, d.headers),
            )
            stmt = (
                dialect_insert(session, table).on_conflict_do_nothing().returning(table.delivery_id)
            )
            fields = dict(plugin_id=d.plugin, source=d.handler, payload_id=receipt.id)
            created = await session.scalar(
                stmt, fields | {"delivery_id": d.key, "status": "pending"}
            )
            row = await session.get(table, (d.plugin, d.handler, d.key))
            if row is None or row.payload_id != receipt.id:
                raise IngressError(409, "delivery_conflict")
            if created is not None:
                operation_id = str(uuid4())
                session.add(
                    PluginImportOperation(
                        id=operation_id,
                        plugin_id=d.plugin,
                        channel=d.handler,
                        status="incomplete",
                        progress={"stage": "processing", "completed": 0, "total": None},
                        bytes_read=len(d.body),
                    )
                )
                await session.flush()
                row.import_id = operation_id
            if d.nonce is not None:
                await session.scalar(
                    stmt,
                    fields
                    | {"delivery_id": d.nonce, "status": "nonce", "import_id": row.import_id},
                )
                nonce = await session.get(table, (d.plugin, d.handler, d.nonce))
                if (
                    nonce is None
                    or nonce.import_id != row.import_id
                    or nonce.payload_id != receipt.id
                ):
                    raise IngressError(409, "nonce_conflict")
            return receipt

    async def process(
        self,
        d: Delivery,
        receipt: PayloadReceipt,
        item: plugin_registry.RegisteredDescriptor,
        admission: CallbackAdmission,
    ) -> ImportSummary:
        try:
            return await self.process_delivery(d, receipt, item, admission)
        except OutcomeUnknown:
            return await self.reconcile(d, admission)

    async def process_delivery(
        self,
        d: Delivery,
        receipt: PayloadReceipt,
        item: plugin_registry.RegisteredDescriptor,
        admission: CallbackAdmission,
    ) -> ImportSummary:
        table = PluginWebhookDelivery
        result = None
        uncertain: OutcomeUnknown | None = None
        worker = is_worker_dispatch(admission.published.dispatch)
        async with self.delivery_session(admission) as session:
            row = (
                await session.scalars(
                    update(table)
                    .where(
                        table.plugin_id == d.plugin,
                        table.source == d.handler,
                        table.delivery_id == d.key,
                    )
                    .values(status=table.status)
                    .returning(table)
                )
            ).one()
            op = await session.get(PluginImportOperation, row.import_id)
            if op is None:
                raise IngressError(503, "receipt_unavailable")
            if row.status == "succeeded":
                return summary(op.progress["summary"])
            if row.status == "failed":
                raise IngressError(400, "invalid_delivery")
            if row.error_code == OutcomeUnknown.outcome:
                raise IngressError(503, OutcomeUnknown.outcome)
            archive = IngressArchive(
                self.host,
                self.host.binding(d.plugin),
                context=replace(self.host.archive_context(d.plugin), import_id=op.id),
                channel=d.handler,
                access=DeliveryArchiveAccess(session, receipt),
            )
            try:
                async with plugin_unit(session, nested=True) if worker else session.begin_nested():
                    call = self.host.make_call(
                        IngressCall(d.plugin, d.headers, d.body, None, archive, None)
                    )
                    result = summary(
                        await dispatch_for(admission.published).webhook(
                            item.registration.callback, call, d.body, deadline=admission.deadline
                        )
                    )
            except OutcomeUnknown as error:
                if not worker:
                    raise IngressError(503, "delivery_incomplete") from None
                # The savepoint rolled back. Fence this receipt while it is still locked.
                row.error_code = op.error_code = OutcomeUnknown.outcome
                uncertain = error
            except (WorkerUnavailable, WorkerCapacity):
                raise IngressError(503, "delivery_incomplete") from None
            except (ValueError, TypeError, UnicodeError):
                result = None
                row.status, row.error_code = "failed", "invalid_delivery"
                op.status, op.error_code = "failed", "invalid_delivery"
                op.progress = {"stage": "failed", "completed": 0, "total": None}
            except Exception:
                raise IngressError(503, "delivery_incomplete") from None
            else:
                row.status, op.status = "succeeded", "succeeded"
                op.records_read = result["records"]
                op.progress = {
                    "stage": "complete",
                    "completed": result["records"],
                    "total": result["records"],
                    "summary": result,
                }
            finally:
                archive.closed = True
            if uncertain is None:
                op.finished_at = await database(session).clock(session)
            if worker:
                await commit_plugin_result(session)
        if uncertain is not None:
            raise uncertain
        if result is None:
            raise IngressError(400, "invalid_delivery")
        return result

    async def reconcile(self, d: Delivery, admission: CallbackAdmission) -> ImportSummary:
        async with self.delivery_session(admission) as session:
            row = await session.get(PluginWebhookDelivery, (d.plugin, d.handler, d.key))
            if row is not None and row.status == "succeeded":
                op = await session.get(PluginImportOperation, row.import_id)
                if op is not None:
                    return summary(op.progress["summary"])
            if row is not None and row.status == "failed":
                raise IngressError(400, "invalid_delivery")
        raise IngressError(503, OutcomeUnknown.outcome)


def check_media(headers: Headers, policy: ReceiverPolicy) -> str:
    types = values(headers, b"content-type")
    if not types and policy.allow_missing_media:
        return "application/octet-stream"
    if len(types) != 1:
        raise IngressError(415, "unsupported_media")
    media = types[0].split(b";")[0].strip().lower().decode("latin1")
    if (
        not media
        or len(media) > 128
        or (policy.media_types is not None and media not in policy.media_types)
    ):
        raise IngressError(415, "unsupported_media")
    return media
