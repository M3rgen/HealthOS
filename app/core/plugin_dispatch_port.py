"""Host callback interface shared by in-process and worker registrations."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Literal, Protocol, cast

from app.core import plugin_sdk as sdk
from app.core.plugin_types import (
    ArchiveBounds,
    ArchivedRecord,
    DailyRead,
    DeviceCandidate,
    DeviceMerge,
    HeartRead,
    OperationId,
    ReadWindow,
    SourceAvailability,
    SourceCandidate,
    SourceSelection,
    WorkoutRecord,
)

type ReaderSlot = Literal[
    "daily", "heart_rate", "workouts", "archive_bounds", "devices", "availability"
]
type ReaderResult = (
    Sequence[DailyRead]
    | HeartRead
    | Sequence[WorkoutRecord]
    | ArchiveBounds
    | Sequence[DeviceCandidate]
    | SourceAvailability
)
type TransferSelection = Mapping[str, sdk.JsonValue | tuple[str, ...]]
type WorkoutPolicySlot = Literal["duplicate_policy", "source_match"]

import_receipt_observer: ContextVar[Callable[[OperationId], None] | None] = ContextVar(
    "import_receipt_observer", default=None
)


@dataclass(frozen=True)
class ReplayUnit:
    batch: sdk.ArchiveBatch
    transaction: sdk.Transaction | None = None


class BrokerContext(Protocol):
    @property
    def plugin_id(self) -> str: ...


class Dispatch(Protocol):
    """Invoke a callback captured from the same published registration set."""

    def route(
        self, proxy: object, call: BrokerContext, *, deadline: float
    ) -> AbstractAsyncContextManager[sdk.JsonValue | sdk.Download]: ...

    def export(
        self,
        proxy: object,
        call: BrokerContext,
        selection: TransferSelection,
        *,
        deadline: float,
    ) -> AbstractAsyncContextManager[sdk.Download]: ...

    async def source(
        self, proxy: object, call: BrokerContext, *, deadline: float
    ) -> sdk.JsonValue: ...

    async def normalize(
        self,
        proxy: object,
        call: BrokerContext,
        records: Sequence[ArchivedRecord],
        *,
        unit: ReplayUnit,
        deadline: float,
    ) -> int: ...

    async def read(
        self,
        proxy: object,
        slot: ReaderSlot,
        call: BrokerContext,
        window: ReadWindow,
        *,
        deadline: float,
    ) -> ReaderResult: ...

    async def workout_policy(
        self,
        proxy: object,
        slot: WorkoutPolicySlot,
        candidates: Sequence[SourceCandidate],
        *,
        deadline: float,
    ) -> SourceSelection: ...

    async def device_policy(
        self, proxy: object, candidates: Sequence[DeviceCandidate], *, deadline: float
    ) -> Sequence[DeviceMerge]: ...

    async def job(self, proxy: object, call: BrokerContext, *, deadline: float) -> None: ...

    async def event(
        self, proxy: object, call: BrokerContext, event: sdk.SyncEvent, *, deadline: float
    ) -> None: ...

    async def import_file(
        self,
        proxy: object,
        call: BrokerContext,
        chunks: AsyncIterator[bytes],
        *,
        deadline: float,
        input_limit: int,
    ) -> sdk.ImportSummary: ...

    async def webhook(
        self, proxy: object, call: BrokerContext, body: bytes, *, deadline: float
    ) -> sdk.ImportSummary: ...

    async def sender(
        self,
        proxy: object,
        call: BrokerContext,
        selection: TransferSelection,
        *,
        deadline: float,
    ) -> None: ...

    async def metric(
        self, proxy: object, call: BrokerContext, window: ReadWindow, *, deadline: float
    ) -> sdk.PreparedResult | sdk.MetricResult | dict: ...

    async def umay(
        self,
        proxy: object,
        call: BrokerContext,
        arguments: Mapping[str, sdk.JsonValue],
        *,
        deadline: float,
    ) -> sdk.JsonValue: ...


class _ImportContext(BrokerContext, Protocol):
    @property
    def operation(self) -> sdk.Operation | None: ...


@dataclass(frozen=True)
class _CallbackContext[T](AbstractAsyncContextManager[T]):
    callback: Callable[[], Awaitable[T]]

    async def __aenter__(self) -> T:
        return await self.callback()

    async def __aexit__(self, *exc: object) -> None:
        return None


class InProcessDispatch:
    """Call the registered Python functions with the consumer's existing arguments."""

    def route(
        self, proxy: object, call: BrokerContext, *, deadline: float
    ) -> AbstractAsyncContextManager[sdk.JsonValue | sdk.Download]:
        return _CallbackContext(partial(cast(sdk.Callback, proxy), call))

    def export(
        self,
        proxy: object,
        call: BrokerContext,
        selection: TransferSelection,
        *,
        deadline: float,
    ) -> AbstractAsyncContextManager[sdk.Download]:
        return _CallbackContext(partial(cast(sdk.Callback, proxy), call, selection))

    async def source(self, proxy: object, call: BrokerContext, *, deadline: float) -> sdk.JsonValue:
        return await cast(sdk.Callback, proxy)(call)

    async def normalize(
        self,
        proxy: object,
        call: BrokerContext,
        records: Sequence[ArchivedRecord],
        *,
        unit: ReplayUnit,
        deadline: float,
    ) -> int:
        return await cast(sdk.Callback, proxy)(call, unit.batch, records)

    async def read(
        self,
        proxy: object,
        slot: ReaderSlot,
        call: BrokerContext,
        window: ReadWindow,
        *,
        deadline: float,
    ) -> ReaderResult:
        return await cast(sdk.Callback, proxy)(call, window)

    async def workout_policy(
        self,
        proxy: object,
        slot: WorkoutPolicySlot,
        candidates: Sequence[SourceCandidate],
        *,
        deadline: float,
    ) -> SourceSelection:
        return cast(sdk.DuplicatePolicy, proxy)(candidates)

    async def device_policy(
        self, proxy: object, candidates: Sequence[DeviceCandidate], *, deadline: float
    ) -> Sequence[DeviceMerge]:
        return cast(Callable[[Sequence[DeviceCandidate]], Sequence[DeviceMerge]], proxy)(candidates)

    async def job(self, proxy: object, call: BrokerContext, *, deadline: float) -> None:
        return await cast(sdk.Callback, proxy)(call)

    async def event(
        self, proxy: object, call: BrokerContext, event: sdk.SyncEvent, *, deadline: float
    ) -> None:
        return await cast(sdk.Callback, proxy)(call, event)

    async def import_file(
        self,
        proxy: object,
        call: BrokerContext,
        chunks: AsyncIterator[bytes],
        *,
        deadline: float,
        input_limit: int,
    ) -> sdk.ImportSummary:
        return await cast(sdk.Callback, proxy)(call, chunks, cast(_ImportContext, call).operation)

    async def webhook(
        self, proxy: object, call: BrokerContext, body: bytes, *, deadline: float
    ) -> sdk.ImportSummary:
        return await cast(sdk.Callback, proxy)(call, body)

    async def sender(
        self,
        proxy: object,
        call: BrokerContext,
        selection: TransferSelection,
        *,
        deadline: float,
    ) -> None:
        return await cast(sdk.Callback, proxy)(call, selection)

    async def metric(
        self, proxy: object, call: BrokerContext, window: ReadWindow, *, deadline: float
    ) -> sdk.PreparedResult | sdk.MetricResult | dict:
        return await cast(sdk.Callback, proxy)(call, window)

    async def umay(
        self,
        proxy: object,
        call: BrokerContext,
        arguments: Mapping[str, sdk.JsonValue],
        *,
        deadline: float,
    ) -> sdk.JsonValue:
        return await cast(sdk.Callback, proxy)(call, arguments)


class _Published(Protocol):
    @property
    def dispatch(self) -> Dispatch | None: ...


_in_process: Dispatch = InProcessDispatch()


def dispatch_for(published: _Published) -> Dispatch:
    """Select the dispatcher bound to the captured registration, if present."""
    dispatch = published.dispatch
    return _in_process if dispatch is None else dispatch


def is_worker_dispatch(dispatch: Dispatch | None) -> bool:
    """Use local semantics for the default port and its explicit instance."""
    return dispatch is not None and type(dispatch) is not InProcessDispatch
