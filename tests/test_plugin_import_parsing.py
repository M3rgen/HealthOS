"""Bounded decoding and host acknowledgement of reviewed importer batches."""

import asyncio
import gzip
import io
import threading
import time
import zipfile
from dataclasses import replace

import pytest

from app.services.providers.plugin_import_limits import ImportParseError, ParseLimits
from app.services.providers.plugin_import_parsing import ImportStream, parse_import


class Work:
    async def run(self, function, *args):
        return await asyncio.to_thread(function, *args)


class Operation:
    def __init__(self):
        self.counts = []

    def check_cancelled(self):
        pass

    async def progress(self, *, stage, completed, total=None):
        assert stage == "processing" and total is None
        self.counts.append(completed)


LIMITS = ParseLimits(4096, 8192, batch_records=1)


async def chunks(body):
    for offset in range(0, len(body), 7):
        yield body[offset : offset + 7]


def archive(body, extra=False):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("dir/data.xml", body)
        if extra:
            z.writestr("dir/notes.txt", b"notes")
    return stream.getvalue()


@pytest.mark.parametrize(
    "encoding,pack",
    [("raw", bytes), ("xml", bytes), ("gzip-xml", gzip.compress), ("zip-xml", archive)],
)
async def test_worker_reads_and_awaits_each_host_batch(encoding, pack):
    body = b"<root>example</root>"
    operation = Operation()
    owner = threading.get_ident()
    stored = []

    def parse(blocks):
        assert threading.get_ident() != owner and b"".join(blocks) == body
        record = {"key": "a", "kind": "example", "body": 1}
        yield record
        record["body"] = 2
        yield record

    async def consume(batch):
        assert threading.get_ident() == owner
        stored.extend(batch)

    assert (
        await parse_import(
            ImportStream(chunks(pack(body)), encoding=encoding),
            operation,
            parse,
            consume,
            work=Work(),
            limits=LIMITS,
        )
        == 2
    )
    assert [record["body"] for record in stored] == [1, 2]
    assert operation.counts == [1, 2]


@pytest.mark.parametrize(
    "mode,value,limits,reason",
    [
        ("zip", archive(b"a", True), LIMITS, "archive_member_required"),
        ("zip", archive(b"a", True), replace(LIMITS, max_entries=1), "archive_directory_limit"),
        ("xml", b"<!DOCTYPE data><data/>", LIMITS, "xml_declaration_refused"),
        ("xml", b"<data>", LIMITS, "invalid_xml"),
        (
            "gzip",
            gzip.compress(b"abcdef"),
            replace(LIMITS, max_uncompressed_bytes=4),
            "decompression_limit",
        ),
        ("raw", b"abcdef", replace(LIMITS, max_input_bytes=4), "upload_limit"),
        ("gzip", b"not gzip", LIMITS, "invalid_import_stream"),
        ("pickle", b"ordinary bytes", LIMITS, "unsupported_encoding"),
    ],
    ids=[
        "zip-members",
        "zip-entry-limit",
        "xml-declaration",
        "xml-syntax",
        "gzip-output-limit",
        "raw-input-limit",
        "gzip-syntax",
        "unsupported-format",
    ],
)
async def test_format_and_capacity_refusals(mode, value, limits, reason):
    def parse(blocks):
        list(blocks)
        return []

    async def no_write(batch):
        pytest.fail("Unexpected batch")

    with pytest.raises(ImportParseError, match=reason):
        await parse_import(
            ImportStream(chunks(value), encoding=mode),
            Operation(),
            parse,
            no_write,
            work=Work(),
            limits=limits,
        )


async def test_cancelling_blocked_input_releases_worker_and_awaited_read():
    started, finished = asyncio.Event(), asyncio.Event()
    left = threading.Event()

    async def stalled():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()
        yield b"x"

    def parse(blocks):
        try:
            list(blocks)
        finally:
            left.set()
        return []

    async def no_write(batch):
        pytest.fail("unexpected commit")

    task = asyncio.create_task(
        parse_import(
            ImportStream(stalled()), Operation(), parse, no_write, work=Work(), limits=LIMITS
        )
    )
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    await asyncio.wait_for(finished.wait(), 2)
    assert left.is_set()


async def test_idle_source_fails_without_waiting_for_another_chunk():
    async def idle():
        await asyncio.Event().wait()
        yield b"x"

    def parse(blocks):
        list(blocks)
        return []

    async def no_write(batch):
        pytest.fail("unexpected commit")

    with pytest.raises(ImportParseError, match="parser_idle_timeout"):
        await asyncio.wait_for(
            parse_import(
                ImportStream(idle()),
                Operation(),
                parse,
                no_write,
                work=Work(),
                limits=replace(LIMITS, idle_seconds=0.05),
                write_progress=time.monotonic,
            ),
            2,
        )


@pytest.mark.parametrize("encoding,pack", [("zip", archive), ("gzip", gzip.compress)])
async def test_compression_ratio_is_enforced_below_the_output_ceiling(encoding, pack):
    def parse(stream):
        list(stream)
        return []

    async def no_write(batch):
        pytest.fail("unexpected commit")

    with pytest.raises(ImportParseError, match="decompression_limit"):
        await parse_import(
            ImportStream(chunks(pack(b"a" * 2000)), encoding=encoding),
            Operation(),
            parse,
            no_write,
            work=Work(),
            limits=replace(LIMITS, max_ratio=2),
        )


async def test_non_byte_chunk_cannot_terminate_a_stream():
    async def source():
        yield None

    with pytest.raises(ImportParseError, match="invalid_import_stream"):
        await parse_import(
            ImportStream(source()),
            Operation(),
            lambda stream: list(stream),
            None,
            work=Work(),
            limits=LIMITS,
        )


async def test_second_cancellation_waits_for_worker_cleanup():
    entered, release = threading.Event(), threading.Event()

    async def stalled():
        await asyncio.Event().wait()
        yield b""

    def parse(blocks):
        try:
            entered.set()
            list(blocks)
        finally:
            release.wait(3)
        return []

    task = asyncio.create_task(
        parse_import(ImportStream(stalled()), Operation(), parse, None, work=Work(), limits=LIMITS)
    )
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)


async def test_parser_waits_for_rollback_of_a_cancelled_batch():
    writing, rolling_back, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def parse(blocks):
        for block in blocks:
            yield {"key": "k", "kind": "sample", "body": len(block)}

    async def write(batch):
        writing.set()
        try:
            await asyncio.Future()
        finally:
            rolling_back.set()
            await release.wait()

    task = asyncio.create_task(
        parse_import(
            ImportStream(chunks(b"data")), Operation(), parse, write, work=Work(), limits=LIMITS
        )
    )
    try:
        await asyncio.wait_for(writing.wait(), 3)
        task.cancel()
        await asyncio.wait_for(rolling_back.wait(), 3)
        await asyncio.sleep(0.01)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)


@pytest.mark.parametrize("progressing", [True, False], ids=["progressing", "stalled"])
@pytest.mark.parametrize("record_count", [1, 2], ids=["final-batch", "full-and-final-batches"])
async def test_writer_times_out_only_while_its_batch_stops_making_progress(
    progressing, record_count
):
    # Each step leaves idle - step seconds for the rest of the process. Under coverage on Linux
    # a gen-2 collection stops a test worker for up to ~1.1 s (test_plugin_worker_import_lifecycle
    # has the measurement), so the slack is twice that; the ten steps still outlast the budget.
    idle, step = 2.5, 0.3
    last = time.monotonic()

    def parse(blocks):
        size = sum(map(len, blocks))
        for index in range(record_count):
            yield {"key": f"fixture-{index}", "kind": "test", "body": size}

    async def consume(batch):
        nonlocal last
        for _ in range(10):
            await asyncio.sleep(step)
            if progressing:
                last = time.monotonic()

    operation = Operation()
    job = parse_import(
        ImportStream(chunks(b"sample")),
        operation,
        parse,
        consume,
        work=Work(),
        limits=replace(LIMITS, idle_seconds=idle),
        write_progress=lambda: last,
    )
    if progressing:
        assert await job == record_count
        assert operation.counts == list(range(1, record_count + 1))
    else:
        with pytest.raises(ImportParseError, match="parser_idle_timeout"):
            await job
        assert operation.counts == []


async def test_writer_timeout_error_is_not_a_parser_idle_timeout():
    def parse(blocks):
        yield {"key": "fixture", "kind": "test", "body": sum(map(len, blocks))}

    async def consume(batch):
        raise TimeoutError("write timed out")

    with pytest.raises(TimeoutError, match="write timed out"):
        await parse_import(
            ImportStream(chunks(b"cube")), Operation(), parse, consume, work=Work(), limits=LIMITS
        )
