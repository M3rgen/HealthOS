"""Backpressured bridge from a reviewed streaming parser to host-owned async batches."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import struct
import threading
import time
import zlib
from collections.abc import (
    AsyncIterable,
    Awaitable,
    Callable,
    Coroutine,
    Generator,
    Iterable,
    Iterator,
    Sequence,
)
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from xml.parsers import expat

from app.core.plugin_sdk import ManagedWork, Operation, RawRecord
from app.core.plugin_validation import bounded_value

from .plugin_import_limits import CHUNK, ImportParseError, ParseLimits
from .plugin_import_zip import zip_contents


@dataclass(frozen=True)
class ImportStream:
    chunks: AsyncIterable[bytes]
    encoding: str = "raw"
    member: str | None = None


class WorkerBridge:
    """At most one read or write is outstanding. Cancellation wakes a blocked worker."""

    def __init__(self, loop: asyncio.AbstractEventLoop, seconds: float):
        self.loop, self.seconds = loop, seconds
        self.lock = threading.Lock()
        self.stopped = False
        self.pending: concurrent.futures.Future | None = None
        self.io_tasks: set[asyncio.Task] = set()

    @contextmanager
    def io(self):
        # Only the event loop touches this set. A cancelled thread-safe Future can settle
        # while the async archive write is still rolling its transaction back.
        owner = asyncio.current_task()
        if owner is None:
            raise ImportParseError("import_cancelled")
        self.io_tasks.add(owner)
        try:
            yield
        finally:
            self.io_tasks.discard(owner)

    def wait[T](
        self, call: Coroutine[Any, Any, T], progress: Callable[[], float] | None = None
    ) -> T:
        with self.lock:
            if self.stopped:
                call.close()
                raise ImportParseError("import_cancelled")
            pending = asyncio.run_coroutine_threadsafe(call, self.loop)
            self.pending = pending
        started, remaining = time.monotonic(), self.seconds
        try:
            while True:
                try:
                    return pending.result(timeout=remaining)
                except TimeoutError:
                    if pending.done():
                        return pending.result()
                    last = max(started, progress()) if progress is not None else started
                    remaining = self.seconds - (time.monotonic() - last)
                    if remaining <= 0 and pending.cancel():
                        raise ImportParseError("parser_idle_timeout") from None
        finally:
            with self.lock:
                self.pending = None

    def stop(self) -> None:
        with self.lock:
            self.stopped = True
            if self.pending is not None:
                self.pending.cancel()


def checked_xml(chunks: Iterator[bytes]) -> Iterator[bytes]:
    xml = expat.ParserCreate()
    depth = 0

    def start(tag: str, attrs: dict[str, str]) -> None:
        nonlocal depth
        depth += 1
        if depth > 128 or len(attrs) > 128:
            raise ImportParseError("xml_structure_limit")

    def end(tag: str) -> None:
        nonlocal depth
        depth -= 1

    def refuse(*args: object) -> None:
        raise ImportParseError("xml_declaration_refused")

    xml.StartElementHandler, xml.EndElementHandler = start, end
    xml.StartDoctypeDeclHandler = refuse
    xml.EntityDeclHandler = refuse
    try:
        for chunk in chunks:
            xml.Parse(chunk, False)
            yield chunk
        xml.Parse(b"", True)
    except expat.ExpatError:
        raise ImportParseError("invalid_xml") from None


def inflated(source: Iterator[bytes]) -> Iterator[bytes]:
    gzip = zlib.decompressobj(zlib.MAX_WBITS + 16)
    for block in source:
        if gzip.eof:
            raise ImportParseError("invalid_gzip")
        while block:
            data = gzip.decompress(block, CHUNK)
            if gzip.unused_data:
                raise ImportParseError("invalid_gzip")
            if data:
                yield data
            block = gzip.unconsumed_tail
    if not gzip.eof:
        raise ImportParseError("invalid_gzip")


def decoded(
    source: Iterator[bytes], limits: ParseLimits, encoding: str, member: str | None
) -> Generator[bytes, None, None]:
    compressed = 0

    def counted() -> Iterator[bytes]:
        nonlocal compressed
        for chunk in source:
            compressed += len(chunk)
            if compressed > limits.max_input_bytes:
                raise ImportParseError("upload_limit")
            yield chunk

    stream = counted()
    if encoding in {"zip", "zip-xml"}:
        stream = zip_contents(stream, limits, member)
    elif encoding in {"gzip", "gzip-xml"}:
        stream = inflated(stream)
    elif encoding not in {"xml", "raw"}:
        raise ImportParseError("unsupported_encoding")
    if encoding.endswith("xml"):
        stream = checked_xml(stream)
    length = 0
    try:
        for block in stream:
            length += len(block)
            if length > min(limits.max_uncompressed_bytes, compressed * limits.max_ratio):
                raise ImportParseError("decompression_limit")
            yield block
    except (
        OSError,
        zlib.error,
        struct.error,
        UnicodeError,
        NotImplementedError,
    ):
        raise ImportParseError("invalid_import_stream") from None


async def join_worker(task: asyncio.Task, bridge: WorkerBridge) -> None:
    """Even a repeated cancellation must wait for the parser to release its input."""
    if not task.done() or bridge.io_tasks:
        joined = asyncio.gather(task, *bridge.io_tasks, return_exceptions=True)
        interrupted = False
        while not joined.done():
            try:
                await asyncio.shield(joined)
            except asyncio.CancelledError:
                interrupted = True
        if interrupted:
            raise asyncio.CancelledError


async def parse_import(
    incoming: ImportStream,
    operation: Operation,
    parser: Callable[[Iterator[bytes]], Iterable[RawRecord]],
    consume: Callable[[Sequence[RawRecord]], Awaitable[None]],
    *,
    work: ManagedWork,
    limits: ParseLimits,
    write_progress: Callable[[], float] | None = None,
) -> int:
    """Run synchronous parsing off-loop; await each host write before admitting the next batch."""
    bridge = WorkerBridge(asyncio.get_running_loop(), limits.idle_seconds)
    source = aiter(incoming.chunks)

    async def read() -> bytes | None:
        with bridge.io():
            operation.check_cancelled()
            try:
                chunk = await anext(source)
            except StopAsyncIteration:
                return None
            if not isinstance(chunk, bytes):
                raise ImportParseError("invalid_import_stream")
            return chunk

    def blocks() -> Iterator[bytes]:
        while (block := bridge.wait(read())) is not None:
            if len(block) > limits.max_input_bytes:
                raise ImportParseError("upload_limit")
            for offset in range(0, len(block), CHUNK):
                yield block[offset : offset + CHUNK]

    async def commit(batch: list[RawRecord], total: int) -> None:
        with bridge.io():
            operation.check_cancelled()
            await consume(batch)
            await operation.progress(stage="processing", completed=total)

    def run() -> int:
        stream = decoded(blocks(), limits, incoming.encoding, incoming.member)
        batch: list[RawRecord] = []
        size = completed = 0
        try:
            for record in parser(stream):
                operation.check_cancelled()
                bounded_value(record, postgres=True)
                encoded = json.dumps(
                    record, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                ).encode()
                record_size = len(encoded)
                if record_size > limits.batch_bytes:
                    raise ImportParseError("record_limit")
                if batch and (
                    size + record_size > limits.batch_bytes or len(batch) == limits.batch_records
                ):
                    bridge.wait(commit(batch, completed), write_progress)
                    batch, size = [], 0
                batch.append(json.loads(encoded))
                size += record_size
                completed += 1
            if next(stream, None) is not None:
                raise ImportParseError("parser_left_input")
            if batch:
                bridge.wait(commit(batch, completed), write_progress)
            return completed
        finally:
            stream.close()

    task = asyncio.create_task(work.run(run))
    try:
        return await asyncio.shield(task)
    finally:
        bridge.stop()
        await join_worker(task, bridge)
