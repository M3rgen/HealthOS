"""Host entry points for invoking a worker's registered callbacks."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from math import isfinite
from typing import Any

from app.core import plugin_sdk as sdk
from app.core.plugin_byte_stream import BODY_LIMIT, StreamFailure
from app.core.plugin_callback_readers import device_candidates_out, event_out, source_candidates_out
from app.core.plugin_callback_records import record_chunks
from app.core.plugin_callback_values import http_json_needs_escape, http_json_out
from app.core.plugin_dispatch_errors import RequiredReaderFailed
from app.core.plugin_dispatch_port import (
    Dispatch,
    ReaderResult,
    ReaderSlot,
    ReplayUnit,
    TransferSelection,
    WorkoutPolicySlot,
    import_receipt_observer,
)
from app.core.plugin_evidence_codec import WireError as EvidenceWireError
from app.core.plugin_sdk_values import plain, window_out
from app.core.plugin_types import (
    ArchivedRecord,
    DailyReaderMetric,
    DeviceCandidate,
    DeviceMerge,
    LegacySourceBinding,
    ReadWindow,
    SourceCandidate,
    SourceSelection,
)
from app.core.plugin_wire import (
    CallbackErrorFamily,
    Frame,
    Json,
    Kind,
    Payload,
    ReplyCode,
    WorkerCode,
)
from app.core.plugin_wire_values import WireError
from app.plugin_dispatch_results import (
    callback_error,
    device_policy_result,
    reader_result,
    result_in,
    workout_policy_result,
)
from app.plugin_dispatch_streams import CallbackExchange, DownloadOutput
from app.plugin_sdk_broker import BrokerContext, SdkBroker, SdkBrokerResources
from app.services.archive.plugin_records import BATCH_BYTES
from app.services.dashboard_views.active_readers import requires_daily_observation
from app.services.operations.plugin_loader import PluginLoadError
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.operations.plugin_registry import CallbackAddress
from app.services.operations.plugin_worker_loader import WorkerPlugin
from app.services.synchronization.plugin_runtime import PluginRuntimeError, start_callback_owner


@dataclass(frozen=True)
class _PureContext:
    plugin_id: str


@dataclass(frozen=True)
class _Invocation:
    address: CallbackAddress
    call: BrokerContext | None
    args: list[Json]
    deadline: float
    exchange: CallbackExchange
    resources: SdkBrokerResources | None = None


_current: ContextVar[tuple[WorkerPlugin, SdkBroker] | None] = ContextVar(
    "worker_dispatch", default=None
)


def _callback_failure(
    interface: str, code: ReplyCode, *, family: CallbackErrorFamily | None = None
) -> Exception:
    if interface == "readers" and requires_daily_observation():
        return RequiredReaderFailed(ReplyCode.CALLBACK_FAILED.value)
    return callback_error(interface, code, family=family)


class _HttpContext:
    def __init__(self, call: BrokerContext, document: object):
        self._call = call
        self.json = http_json_out(document, request=True)

    @property
    def plugin_id(self) -> str:
        return self._call.plugin_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._call, name)


class _CallbackBroker(SdkBroker):
    def context(self) -> Payload:
        document = super().context()
        if isinstance(self.call, _HttpContext):
            document["json_text"] = document.pop("json")
        return document


@dataclass(frozen=True)
class WorkerDispatcher:
    """An immutable worker/generation binding. Callers hold their existing runtime admission."""

    worker: WorkerPlugin
    generation: int

    def _invocation(
        self,
        interface: str,
        proxy: object,
        call: BrokerContext | None,
        args: list[Json],
        deadline: float,
    ) -> _Invocation:
        address = self.worker.address(proxy, self.generation)
        if address.interface != interface:
            raise PluginLoadError(ReplyCode.INVALID_CALLBACK_OWNER.value)
        if not isfinite(deadline):
            raise ValueError("invalid worker deadline")
        if call is not None and call.plugin_id != self.worker.registrations.plugin_id:
            raise PluginLoadError(ReplyCode.INVALID_CALLBACK_OWNER.value)
        return _Invocation(address, call, args, deadline, CallbackExchange(interface))

    async def _invoke(self, invocation: _Invocation) -> Any:
        parent = _current.get()
        ancestor = None
        request = self.worker.process.request
        deadline = invocation.deadline
        if parent is not None and parent[0] is self.worker:
            ancestor = parent[1]
            scope = ancestor.sdk_scope
            if scope is None or ancestor.owner is not asyncio.current_task():
                raise PluginRuntimeError("recursive_call")
            request = scope.request
            deadline = min(deadline, scope.deadline)
        resources = invocation.resources
        if invocation.call is not None and self.worker.work_lease is not None:
            resources = replace(
                resources or SdkBrokerResources(),
                setup_work_lease=self.worker.work_lease,
            )
        call = invocation.call
        document = getattr(call, "json", None)
        if call is not None and http_json_needs_escape(document):
            call = _HttpContext(call, document)
        broker = _CallbackBroker(
            call or _PureContext(self.worker.registrations.plugin_id),
            deadline=deadline,
            resources=resources,
            exchange=invocation.exchange,
        )
        broker.outgoing = invocation.exchange.transfers(
            ancestor.exchange if ancestor is not None else None
        )
        token = _current.set((self.worker, broker))
        try:
            address = invocation.address
            payload: Payload = dict(
                interface=address.interface,
                slot=address.slot,
                callback=address.id,
                args=invocation.args,
                remaining_ms=2**53 - 1,
            )
            return await broker.invoke(
                request,
                payload,
                policy=invocation.call is None,
                decode=lambda frame: self._decode(invocation, frame),
            )
        finally:
            if ancestor is not None:
                ancestor.commits.confirmed |= broker.commits.confirmed
                ancestor.commits.possible |= broker.commits.possible
                ancestor.commits.unknown |= broker.commits.unknown
            _current.reset(token)

    def _decode(self, invocation: _Invocation, frame: Frame) -> Any:
        interface, slot = invocation.address.interface, invocation.address.slot
        if invocation.exchange.input_error is not None:
            raise invocation.exchange.input_error
        if frame.kind is Kind.ERR:
            raw_family = frame.payload.get("family")
            family = None if raw_family is None else CallbackErrorFamily(raw_family)
            raise _callback_failure(interface, ReplyCode(frame.payload["code"]), family=family)
        if frame.kind is not Kind.OK:
            raise WorkerUnavailable(WorkerCode.PROTOCOL)
        try:
            return result_in(interface, slot, invocation.exchange.value(frame.payload["value"]))
        except StreamFailure as error:
            raise _callback_failure(interface, error.code) from None
        except (WireError, EvidenceWireError):
            raise _callback_failure(
                interface,
                ReplyCode.INVALID_ROUTE_RESULT
                if interface == "routes"
                else ReplyCode.CALLBACK_FAILED,
            ) from None

    @asynccontextmanager
    async def route(
        self,
        proxy: object,
        call: BrokerContext,
        *,
        deadline: float,
    ) -> AsyncIterator[sdk.JsonValue | sdk.Download]:
        async with self._open("routes", proxy, call, [], deadline) as value:
            yield value

    @asynccontextmanager
    async def export(
        self,
        proxy: object,
        call: BrokerContext,
        selection: TransferSelection,
        *,
        deadline: float,
    ) -> AsyncIterator[sdk.Download]:
        async with self._open("exporters", proxy, call, [plain(selection)], deadline) as item:
            yield item

    @asynccontextmanager
    async def _open(
        self,
        interface: str,
        proxy: object,
        call: BrokerContext,
        args: list[Json],
        deadline: float,
    ) -> AsyncIterator[Any]:
        output = DownloadOutput()
        exchange = CallbackExchange(interface, output=output)
        invocation = replace(
            self._invocation(interface, proxy, call, args, deadline), exchange=exchange
        )
        try:
            yield await output.first(
                start_callback_owner(call.plugin_id, lambda: self._invoke(invocation))
            )
        finally:
            await output.aclose()

    async def source(self, proxy: object, call: BrokerContext, *, deadline: float) -> sdk.JsonValue:
        return await self._invoke(self._invocation("sources", proxy, call, [], deadline))

    async def normalize(
        self,
        proxy: object,
        call: BrokerContext,
        records: Sequence[ArchivedRecord],
        *,
        unit: ReplayUnit,
        deadline: float,
    ) -> int:
        resources = SdkBrokerResources(
            borrowed_batch=unit.batch, borrowed_transaction=unit.transaction
        )
        exchange = CallbackExchange(
            "normalizers", chunks=record_chunks(records, BATCH_BYTES), input_limit=BATCH_BYTES
        )
        invocation = self._invocation(
            "normalizers", proxy, call, [None, exchange.replay_page()], deadline
        )
        return await self._invoke(replace(invocation, exchange=exchange, resources=resources))

    def _reader_invocation(
        self,
        proxy: object,
        slot: str,
        call: BrokerContext | None,
        args: list[Json],
        deadline: float,
    ) -> tuple[_Invocation, LegacySourceBinding, tuple[DailyReaderMetric, ...] | None]:
        invocation = self._invocation("readers", proxy, call, args, deadline)
        for entry in self.worker.registrations.descriptors:
            if (
                invocation.address.slot == slot
                and entry.interface == "readers"
                and entry.options.get(slot) is proxy
                and entry.binding is not None
            ):
                return invocation, entry.binding, entry.options.get("daily_metrics")
        raise PluginLoadError(ReplyCode.INVALID_CALLBACK_OWNER.value)

    async def read(
        self,
        proxy: object,
        slot: ReaderSlot,
        call: BrokerContext,
        window: ReadWindow,
        *,
        deadline: float,
    ) -> ReaderResult:
        invocation, binding, daily_metrics = self._reader_invocation(
            proxy, slot, call, [window_out(window)], deadline
        )
        return reader_result(
            slot, await self._invoke(invocation), binding, daily_metrics=daily_metrics
        )

    async def workout_policy(
        self,
        proxy: object,
        slot: WorkoutPolicySlot,
        candidates: Sequence[SourceCandidate],
        *,
        deadline: float,
    ) -> SourceSelection:
        invocation, binding, _ = self._reader_invocation(
            proxy, slot, None, [source_candidates_out(candidates)], deadline
        )
        return workout_policy_result(await self._invoke(invocation), candidates, binding)

    async def device_policy(
        self,
        proxy: object,
        candidates: Sequence[DeviceCandidate],
        *,
        deadline: float,
    ) -> Sequence[DeviceMerge]:
        invocation, binding, _ = self._reader_invocation(
            proxy, "merge_devices", None, [device_candidates_out(candidates)], deadline
        )
        return device_policy_result(await self._invoke(invocation), candidates, binding)

    async def job(self, proxy: object, call: BrokerContext, *, deadline: float) -> None:
        await self._invoke(self._invocation("jobs", proxy, call, [], deadline))

    async def event(
        self,
        proxy: object,
        call: BrokerContext,
        event: sdk.SyncEvent,
        *,
        deadline: float,
    ) -> None:
        await self._invoke(self._invocation("events", proxy, call, [event_out(event)], deadline))

    async def import_file(
        self,
        proxy: object,
        call: BrokerContext,
        chunks: AsyncIterator[bytes],
        *,
        deadline: float,
        input_limit: int,
    ) -> sdk.ImportSummary:
        # A root CALL can be refused before it pulls any bytes or reports progress.
        observer = import_receipt_observer.get()
        if observer is not None and (operation := getattr(call, "operation", None)) is not None:
            observer(operation.id)
        exchange = CallbackExchange("imports", chunks=chunks, input_limit=input_limit)
        invocation = self._invocation("imports", proxy, call, [], deadline)
        return await self._invoke(replace(invocation, exchange=exchange))

    async def webhook(
        self,
        proxy: object,
        call: BrokerContext,
        body: bytes,
        *,
        deadline: float,
    ) -> sdk.ImportSummary:
        if body is not getattr(call, "body", None) or len(body) > BODY_LIMIT:
            raise ValueError("invalid_delivery")
        return await self._invoke(self._invocation("webhooks", proxy, call, [], deadline))

    async def sender(
        self,
        proxy: object,
        call: BrokerContext,
        selection: TransferSelection,
        *,
        deadline: float,
    ) -> None:
        await self._invoke(self._invocation("senders", proxy, call, [plain(selection)], deadline))

    async def metric(
        self,
        proxy: object,
        call: BrokerContext,
        window: ReadWindow,
        *,
        deadline: float,
    ) -> sdk.PreparedResult | sdk.MetricResult | dict:
        return await self._invoke(
            self._invocation("metrics", proxy, call, [window_out(window)], deadline)
        )

    async def umay(
        self,
        proxy: object,
        call: BrokerContext,
        arguments: Mapping[str, sdk.JsonValue],
        *,
        deadline: float,
    ) -> sdk.JsonValue:
        return await self._invoke(
            self._invocation("umay", proxy, call, [plain(arguments)], deadline)
        )


def worker_dispatch(worker: WorkerPlugin, generation: int) -> Dispatch:
    """Bind the host adapter when constructing a worker loader."""
    return WorkerDispatcher(worker, generation)
