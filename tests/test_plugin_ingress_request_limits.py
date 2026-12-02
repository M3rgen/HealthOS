"""Value-free error mapping, request framing and body streaming for plugin ingress."""

import asyncio

import pytest

from app.core.plugin_dispatch_errors import OutcomeUnknown, WorkerCapacity, WorkerUnavailable
from app.core.plugin_operation_errors import IngressError
from app.core.plugin_wire import WorkerCode
from app.services.archive import CHUNK_BYTES, PluginArchiveError
from app.services.providers import plugin_ingress as ingress


async def _mapped(error):
    with pytest.raises(IngressError) as raised:
        async with ingress.protected_ingress():
            raise error
    return raised.value.status_code, str(raised.value)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (IngressError(418, "own_code"), (418, "own_code")),
        (WorkerUnavailable(WorkerCode.TIMEOUT), (503, "callback_timeout")),
        (WorkerUnavailable(WorkerCode.CRASHED), (503, "worker_unavailable")),
        (OutcomeUnknown(), (503, "outcome_unknown")),
        (WorkerCapacity(), (503, "runtime_capacity")),
        (PluginArchiveError("archive_capacity"), (503, "archive_capacity")),
        (PluginArchiveError("archive_record_conflict"), (503, "ingress_unavailable")),
        (ValueError("plugin_unavailable"), (404, "handler_unavailable")),
        (ValueError("runtime_capacity"), (503, "runtime_capacity")),
        (ValueError("callback_timeout"), (503, "callback_timeout")),
        (ValueError("synthetic detail 72 bpm"), (503, "ingress_unavailable")),
        (OSError("/private/synthetic/path"), (503, "ingress_unavailable")),
    ],
)
async def test_ingress_errors_become_value_free_codes(error, expected):
    assert await _mapped(error) == expected


async def test_protected_ingress_passes_successful_work_through():
    async with ingress.protected_ingress():
        result = "stored"
    assert result == "stored"


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([], None),
        ([(b"Content-Length", b"12")], 12),
        ([(b"content-length", b"0")], 0),
    ],
)
def test_declared_length_is_read_from_one_plain_header(headers, expected):
    assert ingress.length(headers, 100) == expected


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        ([(b"content-length", b"5"), (b"transfer-encoding", b"chunked")], 400, "invalid_length"),
        ([(b"content-length", b"5"), (b"Content-Length", b"5")], 400, "invalid_length"),
        ([(b"content-length", b"-5")], 400, "invalid_length"),
        ([(b"content-length", b"1" * 21)], 400, "invalid_length"),
        ([(b"content-length", b"101")], 413, "body_limit"),
    ],
    ids=["chunked", "repeated", "signed", "long", "over-limit"],
)
def test_ambiguous_or_oversized_lengths_are_refused(headers, status, code):
    with pytest.raises(IngressError) as raised:
        ingress.length(headers, 100)
    assert (raised.value.status_code, str(raised.value)) == (status, code)


def test_private_headers_keep_only_allowlisted_clipped_values():
    kept = ingress.private_headers(
        [
            (b"Content-Type", b"application/json"),
            (b"Authorization", b"Bearer synthetic"),
            (b"User-Agent", b"u" * 300),
        ]
    )
    assert dict(kept) == {"content-type": "application/json", "user-agent": "u" * 255}
    with pytest.raises(TypeError):
        kept["cookie"] = "x"


def test_private_headers_with_a_nul_value_are_invalid_metadata():
    with pytest.raises(IngressError) as raised:
        ingress.private_headers([(b"content-type", b"text/plain\x00")])
    assert (raised.value.status_code, str(raised.value)) == (400, "invalid_metadata")


VALID_SUMMARY = {
    "status": "complete",
    "records": 3,
    "new": 2,
    "rows": 3,
    "skipped": 1,
    "invalid": 0,
}


def test_import_summary_is_copied_when_valid():
    result = ingress.summary(VALID_SUMMARY)
    assert result == VALID_SUMMARY
    assert result is not VALID_SUMMARY


@pytest.mark.parametrize(
    "value",
    [
        [],
        {**VALID_SUMMARY, "status": "done"},
        {**VALID_SUMMARY, "extra": 1},
        {key: value for key, value in VALID_SUMMARY.items() if key != "rows"},
        {**VALID_SUMMARY, "new": True},
        {**VALID_SUMMARY, "new": -1},
        {**VALID_SUMMARY, "records": 1 << 63},
    ],
    ids=["list", "status", "extra", "missing", "bool", "negative", "overflow"],
)
def test_malformed_import_summaries_are_refused(value):
    with pytest.raises(IngressError, match="invalid_import_summary"):
        ingress.summary(value)


def test_worker_failure_codes():
    assert ingress.worker_failure_code(OutcomeUnknown()) == "outcome_unknown"
    assert ingress.worker_failure_code(WorkerCapacity()) == "runtime_capacity"
    assert ingress.worker_failure_code(WorkerUnavailable(WorkerCode.TIMEOUT)) == "callback_timeout"
    assert (
        ingress.worker_failure_code(WorkerUnavailable(WorkerCode.PROTOCOL)) == "worker_unavailable"
    )


async def _chunks(*items):
    for item in items:
        yield item


async def _read(stream):
    return [chunk async for chunk in stream.read()]


async def test_body_stream_splits_large_chunks_and_skips_empty_ones():
    body = b"a" * (CHUNK_BYTES + 3)
    stream = ingress.BodyStream(_chunks(b"", body, b"xy"), 10 * CHUNK_BYTES, len(body) + 2, 5)
    parts = await _read(stream)
    assert [len(part) for part in parts] == [CHUNK_BYTES, 3, 2]
    assert stream.complete
    assert stream.count == len(body) + 2


@pytest.mark.parametrize(
    ("chunks", "limit", "declared", "status", "code"),
    [
        ((b"abc", "text"), 10, None, 400, "invalid_chunk"),
        ((b"abcdef",), 5, None, 413, "body_limit"),
        ((b"abcdef",), 10, 4, 400, "invalid_length"),
        ((b"abc",), 10, 4, 400, "invalid_length"),
    ],
    ids=["not-bytes", "over-limit", "longer-than-declared", "shorter-than-declared"],
)
async def test_body_stream_refuses_malformed_bodies(chunks, limit, declared, status, code):
    stream = ingress.BodyStream(_chunks(*chunks), limit, declared, 5)
    with pytest.raises(IngressError) as raised:
        await _read(stream)
    assert (raised.value.status_code, str(raised.value)) == (status, code)
    assert not stream.complete


async def test_idle_body_stream_times_out():
    async def stalled():
        yield b"a"
        await asyncio.sleep(1)
        yield b"b"

    stream = ingress.BodyStream(stalled(), 10, None, 0.02)
    with pytest.raises(IngressError) as raised:
        await _read(stream)
    assert (raised.value.status_code, str(raised.value)) == (408, "stream_timeout")


async def test_body_stream_of_only_empty_chunks_times_out():
    async def trickle():
        while True:
            await asyncio.sleep(0.005)
            yield b""

    stream = ingress.BodyStream(trickle(), 10, None, 0.02)
    with pytest.raises(IngressError) as raised:
        await _read(stream)
    assert (raised.value.status_code, str(raised.value)) == (408, "stream_timeout")
