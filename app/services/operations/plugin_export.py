"""Guarded plugin selections and lifecycle-owned attachment streams."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.plugin_dispatch_errors import WorkerCapacity, WorkerUnavailable
from app.core.plugin_dispatch_port import dispatch_for, is_worker_dispatch
from app.core.plugin_http import OfflineTransport, PluginHttpClient
from app.core.plugin_sdk import CallContext, Download, HttpClient, JsonValue

from .plugin_catalog import await_worker

if TYPE_CHECKING:
    from app.services.synchronization.plugin_runtime import PluginRuntime

ContextFactory = Callable[[str, HttpClient], CallContext]
FILTER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,126}")
MEDIA = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}")


class ExportError(ValueError):
    """Value-free selection, download or stream failure."""


class DispatchExportError(ExportError):
    """A fixed download failure decoded by the worker dispatch adapter."""


def filters(value: object) -> tuple[str, ...]:
    if not isinstance(value, (tuple, list)) or len(value) > 128:
        raise ExportError("invalid_selection")
    if any(not isinstance(v, str) or not FILTER.fullmatch(v) for v in value):
        raise ExportError("invalid_selection")
    if len(set(value)) != len(value):
        raise ExportError("invalid_selection")
    return tuple(value)


def selection(value: object) -> dict[str, JsonValue | tuple[str, ...]]:
    if not isinstance(value, Mapping) or value.keys() - {
        "start_date",
        "end_date",
        "timezone",
        "metrics",
        "sources",
    }:
        raise ExportError("invalid_selection")
    try:
        start, end, timezone = (value[k] for k in ("start_date", "end_date", "timezone"))
        if not all(isinstance(v, str) and len(v) <= 128 for v in (start, end, timezone)):
            raise ValueError
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if first.isoformat() != start or last.isoformat() != end or last < first:
            raise ValueError
        ZoneInfo(timezone)
        return {
            "start_date": start,
            "end_date": end,
            "timezone": timezone,
            "metrics": filters(value.get("metrics", ())),
            "sources": filters(value.get("sources", ())),
        }
    except (ValueError, TypeError, KeyError, ZoneInfoNotFoundError):
        raise ExportError("invalid_selection") from None


@dataclass(frozen=True)
class ExportLimits:
    total_bytes: int = 128 * 1024 * 1024
    chunk_bytes: int = 64 * 1024

    def __post_init__(self) -> None:
        if not 0 < self.chunk_bytes <= self.total_bytes:
            raise ValueError("invalid_export_limits")


@dataclass(frozen=True)
class ExportAttachment:
    media_type: str
    filename: str
    body: AsyncIterator[bytes]
    worker: bool = False

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="{self.filename}"',
        }


async def bounded_chunks(
    body: bytes | AsyncIterator[bytes], limits: ExportLimits, current: Callable[[], bool]
) -> AsyncGenerator[bytes, None]:
    async def items() -> AsyncIterator[bytes]:
        if isinstance(body, bytes):
            yield body
        else:
            async for chunk in body:
                yield chunk

    size = 0
    async for chunk in items():
        if (
            not current()
            or not isinstance(chunk, bytes)
            or (not chunk and not isinstance(body, bytes))
        ):
            raise ExportError("invalid_download")
        size += len(chunk)
        if size > limits.total_bytes:
            raise ExportError("export_limit")
        for offset in range(0, len(chunk), limits.chunk_bytes):
            if not current():
                raise ExportError("export_unavailable")
            yield chunk[offset : offset + limits.chunk_bytes]


DEFAULT_EXPORT_LIMITS = ExportLimits()


class ExportStream:
    """One pending read; an exiting owner joins it before closing the underlying iterator."""

    def __init__(
        self,
        body: bytes | AsyncIterator[bytes],
        limits: ExportLimits,
        current: Callable[[], bool],
        *,
        worker: bool = False,
    ):
        self._body = body
        self._worker = worker
        self._chunks = bounded_chunks(body, limits, current)
        self._pending: asyncio.Task[bytes] | None = None
        self._closed = False

    def __aiter__(self) -> ExportStream:
        return self

    async def __anext__(self) -> bytes:
        if self._closed:
            raise StopAsyncIteration
        if self._pending is not None:
            raise ExportError("export_busy")
        task = asyncio.create_task(self._read())
        self._pending = task
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            self._cancel_read(task)
            await await_worker(self._join_read(task))
            raise
        finally:
            self._pending = None

    @staticmethod
    def _cancel_read(task: asyncio.Task[bytes]) -> None:
        if not task.done() and not task.cancelling():
            task.cancel()

    @staticmethod
    async def _join_read(task: asyncio.Task[bytes]) -> None:
        await asyncio.gather(task, return_exceptions=True)

    async def _read(self) -> bytes:
        try:
            return await anext(self._chunks)
        except StopAsyncIteration:
            raise
        except (WorkerUnavailable, WorkerCapacity):
            if self._worker:
                raise
            raise ExportError("export_failed") from None
        except ExportError as error:
            if str(error) in {"invalid_download", "export_limit", "export_unavailable"}:
                raise ExportError(str(error)) from None
            raise ExportError("export_failed") from None
        except Exception:
            raise ExportError("export_failed") from None

    async def close(self) -> None:
        self._closed = True
        pending = self._pending
        if pending is not None:
            self._cancel_read(pending)
        await await_worker(self._finish(pending))

    async def _finish(self, pending: asyncio.Task[bytes] | None) -> None:
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        try:
            await self._chunks.aclose()
        finally:
            close = getattr(self._body, "aclose", None)
            if close is not None:
                try:
                    await close()
                except (WorkerUnavailable, WorkerCapacity):
                    if self._worker:
                        raise
                    raise ExportError("export_failed") from None
                except Exception:
                    raise ExportError("export_failed") from None


@asynccontextmanager
async def open_attachment(
    result: Download, limits: ExportLimits, current: Callable[[], bool], *, worker: bool = False
) -> AsyncIterator[ExportAttachment]:
    chunks = ExportStream(result.body, limits, current, worker=worker)
    try:
        if (
            not isinstance(result.media_type, str)
            or not MEDIA.fullmatch(result.media_type)
            or not isinstance(result.filename, str)
            or not FILENAME.fullmatch(result.filename)
            or not isinstance(result.body, (bytes, AsyncIterator))
        ):
            raise ExportError("invalid_download")
        yield ExportAttachment(result.media_type, result.filename, chunks, worker=worker)
    finally:
        await chunks.close()


class PluginExport:
    def __init__(
        self,
        runtime: PluginRuntime,
        context_factory: ContextFactory,
        *,
        limits: ExportLimits = DEFAULT_EXPORT_LIMITS,
    ):
        self.runtime, self.context_factory, self.limits = runtime, context_factory, limits

    @asynccontextmanager
    async def open(
        self, plugin_id: str, exporter: str, selected: Mapping
    ) -> AsyncIterator[ExportAttachment]:
        query = MappingProxyType(selection(selected))
        snapshot, entry = self.runtime.descriptor(plugin_id, "exporters", exporter)
        seconds = self.runtime.budgets.job_seconds
        async with (
            self.runtime.admit(plugin_id, expected=snapshot, timeout_seconds=seconds) as admission,
            AsyncExitStack() as stack,
        ):
            context = self.context_factory(
                plugin_id, PluginHttpClient((), transport=OfflineTransport())
            )
            try:
                result = await stack.enter_async_context(
                    dispatch_for(snapshot).export(
                        entry.registration.callback, context, query, deadline=admission.deadline
                    )
                )
            except (WorkerUnavailable, WorkerCapacity, DispatchExportError):
                if is_worker_dispatch(snapshot.dispatch):
                    raise
                raise ExportError("export_failed") from None
            except Exception:
                raise ExportError("export_failed") from None
            if not isinstance(result, Download):
                raise ExportError("invalid_download")
            async with open_attachment(
                result,
                self.limits,
                lambda: self.runtime.snapshot().get(plugin_id) is snapshot,
                worker=is_worker_dispatch(snapshot.dispatch),
            ) as attachment:
                yield attachment
