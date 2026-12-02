"""Byte streams, finite transfers, SQL result cells and replay pages over the worker channel."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from types import MappingProxyType
from uuid import UUID

import pytest

from app.core import plugin_byte_stream as streams
from app.core import plugin_callback_records as records
from app.core import plugin_sdk_transfer as transfer
from app.core import plugin_sql_result as sql
from app.core.plugin_wire import Frame, Kind, ReplyCode
from app.core.plugin_wire_values import MAX_CHUNK, WireError, encode_bytes

EPOCH = "0" * 32


def frame(kind: Kind, payload: dict, ident: int = 1) -> Frame:
    return Frame(kind, ident, None, EPOCH, payload)


# ---- sdk transfer ---------------------------------------------------------------------------


def test_inline_reports_whether_a_payload_fits_one_frame():
    assert transfer.inline(Kind.OK, {"value": 1}) is True
    assert transfer.inline(Kind.OK, {"value": "x" * (128 * 1024)}) is False


def test_value_codec_round_trips_and_enforces_the_byte_limit():
    value = {"a": [1, 2.5, "é", None, True], "b": {"c": "d"}}
    encoded = transfer.encode_value(value, 1000)
    assert transfer.decode_value(encoded) == value
    with pytest.raises(WireError):
        transfer.encode_value("x" * 50, 10)


@pytest.mark.parametrize(
    "bad",
    [
        float("nan"),
        float("inf"),
        2**300,
        "a\0b",
        "lone\ud800",
        {"a\0": 1},
        [[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[1]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]],
    ],
)
def test_encode_value_rejects_unrepresentable_values(bad):
    with pytest.raises(WireError):
        transfer.encode_value(bad, 10_000)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"a":1,"a":2}',
        b"NaN",
        b"Infinity",
        b"\xff",
        b"{",
        b"1" * 80,
        b'"nul\\u0000"',
        b"[" * 40 + b"]" * 40,
        b"[" * 100000,
    ],
)
def test_decode_value_rejects_malformed_documents(raw):
    with pytest.raises(WireError):
        transfer.decode_value(raw)


def test_transfers_serve_chunks_then_end_and_free_the_slot():
    transfers = transfer.Transfers()
    data = b"a" * (MAX_CHUNK + 10)
    descriptor = transfers.open(data)
    assert descriptor == {"stream": 1, "encoding": "json", "length": len(data)}
    kind, first = transfers.serve(frame(Kind.NEXT, {"stream": 1, "offset": 0}))
    assert (kind, first["offset"], first["raw_len"]) == (Kind.DATA, 0, MAX_CHUNK)
    kind, second = transfers.serve(frame(Kind.NEXT, {"stream": 1, "offset": MAX_CHUNK}))
    assert second["raw_len"] == 10
    kind, end = transfers.serve(frame(Kind.NEXT, {"stream": 1, "offset": len(data)}))
    assert (kind, end) == (Kind.END, {"total": len(data)})
    assert transfers.pending == {}


def test_transfers_reject_wrong_offsets_unknown_streams_and_overflow():
    transfers = transfer.Transfers()
    for _ in range(4):
        transfers.open(b"x")
    with pytest.raises(WireError):
        transfers.open(b"x")
    with pytest.raises(WireError):
        transfers.serve(frame(Kind.NEXT, {"stream": 1, "offset": 5}))
    with pytest.raises(WireError):
        transfers.serve(frame(Kind.NEXT, {"stream": 99, "offset": 0}))
    with pytest.raises(WireError):
        transfers.serve(frame(Kind.CLOSE, {"stream": 99}))
    kind, ok = transfers.serve(frame(Kind.CLOSE, {"stream": 1}))
    assert (kind, ok) == (Kind.OK, {"value": None})
    assert 1 not in transfers.pending
    with pytest.raises(WireError):
        transfers.serve(frame(Kind.OK, {"stream": 2, "offset": 0}))


def test_transfers_discard_and_close_forget_pending_streams():
    transfers = transfer.Transfers()
    transfers.open(b"a")
    transfers.open(b"b")
    transfers.discard(1)
    transfers.discard(77)
    assert set(transfers.pending) == {2}
    transfers.close()
    assert transfers.pending == {}


def test_is_transfer_recognizes_only_the_exact_descriptor():
    assert transfer.is_transfer({"stream": 1, "encoding": "json", "length": 3})
    assert not transfer.is_transfer({"stream": 1, "encoding": "json"})
    assert not transfer.is_transfer([1])


def make_pull(transfers):
    async def pull(kind: Kind, payload: dict) -> Frame:
        reply_kind, reply = transfers.serve(frame(kind, payload))
        return frame(reply_kind, reply)

    return pull


async def test_pull_value_and_bytes_round_trip_across_several_chunks():
    transfers = transfer.Transfers()
    value = {"text": "é" * (MAX_CHUNK // 2 + 5)}
    encoded = transfer.encode_value(value, 10 * MAX_CHUNK)
    descriptor = transfers.open(encoded)
    assert await transfer.pull_value(descriptor, 10 * MAX_CHUNK, make_pull(transfers)) == value
    raw = bytes(range(256)) * 600
    descriptor = transfers.open(raw, encoding="bytes")
    assert await transfer.pull_bytes(descriptor, len(raw), make_pull(transfers)) == raw


@pytest.mark.parametrize(
    "descriptor",
    [
        None,
        [],
        {"stream": 1, "encoding": "json"},
        {"stream": 1, "encoding": "bytes", "length": 3},
        {"stream": 0, "encoding": "json", "length": 3},
        {"stream": True, "encoding": "json", "length": 3},
        {"stream": 1, "encoding": "json", "length": 0},
        {"stream": 1, "encoding": "json", "length": 11},
    ],
)
async def test_pull_value_rejects_bad_descriptors(descriptor):
    async def pull(kind, payload):
        raise AssertionError("must not pull")

    with pytest.raises(WireError):
        await transfer.pull_value(descriptor, 10, pull)


@pytest.mark.parametrize(
    "replies",
    [
        [(Kind.END, {"total": 0})],
        [(Kind.DATA, {"offset": 5, **encode_bytes(b"abc")})],
        [(Kind.DATA, {"offset": 0, **encode_bytes(b"")})],
        [(Kind.DATA, {"offset": 0, **encode_bytes(b"abcdef")})],
        [(Kind.OK, {"value": None})],
        [(Kind.DATA, {"offset": 0, **encode_bytes(b"ab")}), (Kind.END, {"total": 2})],
    ],
)
async def test_pull_bytes_rejects_protocol_violations(replies):
    script = iter(replies)

    async def pull(kind, payload):
        next_kind, body = next(script)
        return frame(next_kind, body)

    descriptor = {"stream": 1, "encoding": "bytes", "length": 3}
    with pytest.raises(WireError):
        await transfer.pull_bytes(descriptor, 10, pull)


# ---- byte streams ---------------------------------------------------------------------------


def test_stream_budget_allows_four_open_streams():
    budget = streams.StreamBudget()
    assert [budget.acquire() for _ in range(5)] == [True, True, True, True, False]
    budget.release()
    assert budget.acquire() is True


def test_root_transfers_charge_and_release_the_shared_budget():
    budget = streams.StreamBudget()
    root = streams.RootTransfers(budget)
    root.open(b"abc")
    assert budget.open_count == 1
    root.serve(frame(Kind.NEXT, {"stream": 1, "offset": 0}))
    assert budget.open_count == 1
    root.serve(frame(Kind.NEXT, {"stream": 1, "offset": 3}))
    assert budget.open_count == 0
    root.open(b"abc")
    root.serve(frame(Kind.CLOSE, {"stream": 2}))
    assert budget.open_count == 0
    root.open(b"abc")
    root.open(b"abc")
    root.discard(3)
    root.discard(3)
    assert budget.open_count == 1
    root.close()
    assert budget.open_count == 0


def test_root_transfers_refuse_when_the_budget_is_spent_and_release_on_failure(monkeypatch):
    budget = streams.StreamBudget()
    root = streams.RootTransfers(budget)
    budget.open_count = streams.OPEN_STREAM_LIMIT
    with pytest.raises(WireError):
        root.open(b"x")
    budget.open_count = 0

    def explode(self, data, *, encoding="json"):
        raise WireError()

    monkeypatch.setattr(transfer.Transfers, "open", explode)
    with pytest.raises(WireError):
        root.open(b"x")
    assert budget.open_count == 0


class Chunks:
    def __init__(self, chunks, *, close_error=None):
        self.chunks = list(chunks)
        self.closed = 0
        self.close_error = close_error

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.chunks:
            raise StopAsyncIteration
        item = self.chunks.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def aclose(self):
        self.closed += 1
        if self.close_error:
            raise self.close_error


async def drain(source: streams.ByteSource):
    out = bytearray()
    offset = 0
    while True:
        kind, payload = await source.serve(Kind.NEXT, {"stream": source.ident, "offset": offset})
        if kind is Kind.END:
            return bytes(out), payload
        out.extend(__import__("base64").b64decode(payload["base64"]))
        offset += payload["raw_len"]


async def test_byte_source_splits_large_blocks_and_ends_with_total_and_closes():
    big = b"x" * (MAX_CHUNK + 5)
    inner = Chunks([big, b"yz"])
    source = streams.ByteSource(3, inner, 10**6, length=len(big) + 2)
    assert source.descriptor() == {
        "stream": 3,
        "encoding": "bytes",
        "limit": 10**6,
        "length": len(big) + 2,
    }
    data, end = await drain(source)
    assert data == big + b"yz"
    assert end == {"total": len(data)}
    assert inner.closed == 1
    assert "length" not in streams.ByteSource(3, inner, 5).descriptor()


async def test_byte_source_download_mode_uses_aiter_and_rejects_empty_chunks():
    source = streams.ByteSource(1, Chunks([b"a", b""]), 100, download=True)
    await source.serve(Kind.NEXT, {"stream": 1, "offset": 0})
    with pytest.raises(streams.StreamFailure) as caught:
        await source.serve(Kind.NEXT, {"stream": 1, "offset": 1})
    assert caught.value.code is ReplyCode.INVALID_STREAM
    # Once failed, the source refuses every further pull.
    with pytest.raises(WireError):
        await source.serve(Kind.NEXT, {"stream": 1, "offset": 1})


@pytest.mark.parametrize(
    ("chunk", "code"),
    [
        (b"toolong", ReplyCode.STREAM_LIMIT),
        ("text", ReplyCode.INVALID_STREAM),
        (bytearray(b"a"), ReplyCode.INVALID_STREAM),
    ],
)
async def test_byte_source_validates_each_chunk(chunk, code):
    source = streams.ByteSource(1, Chunks([chunk]), 3)
    with pytest.raises(streams.StreamFailure) as caught:
        await source.serve(Kind.NEXT, {"stream": 1, "offset": 0})
    assert caught.value.code is code


async def test_byte_source_wraps_producer_errors_but_lets_stream_failures_through():
    source = streams.ByteSource(1, Chunks([RuntimeError("secret detail")]), 10)
    with pytest.raises(streams.ByteSourceFailure) as caught:
        await source.serve(Kind.NEXT, {"stream": 1, "offset": 0})
    assert "secret" not in str(caught.value)
    passthrough = streams.StreamFailure(ReplyCode.EXPORT_FAILED)
    source = streams.ByteSource(1, Chunks([passthrough]), 10)
    with pytest.raises(streams.StreamFailure) as caught:
        await source.serve(Kind.NEXT, {"stream": 1, "offset": 0})
    assert caught.value is passthrough
    source = streams.ByteSource(1, Chunks([MemoryError()]), 10)
    with pytest.raises(MemoryError):
        await source.serve(Kind.NEXT, {"stream": 1, "offset": 0})


async def test_byte_source_rejects_wrong_stream_offset_and_kind_and_finished_sources():
    source = streams.ByteSource(1, Chunks([b"abc"]), 10)
    for kind, payload in (
        (Kind.NEXT, {"stream": 2, "offset": 0}),
        (Kind.NEXT, {"stream": 1, "offset": 4}),
        (Kind.DATA, {"stream": 1, "offset": 0}),
    ):
        with pytest.raises(WireError):
            await source.serve(kind, payload)
    assert await source.serve(Kind.CLOSE, {"stream": 1}) == (Kind.OK, {"value": None})
    with pytest.raises(WireError):
        await source.serve(Kind.NEXT, {"stream": 1, "offset": 0})
    with pytest.raises(WireError):
        await source.serve(Kind.CLOSE, {"stream": 1})


async def test_close_bytes_wraps_closer_errors_and_ignores_sources_without_a_closer():
    await streams.close_bytes(object())
    await streams.close_bytes(Chunks([]))
    with pytest.raises(streams.ByteSourceFailure):
        await streams.close_bytes(Chunks([], close_error=RuntimeError("x")))
    with pytest.raises(WireError):
        await streams.close_bytes(Chunks([], close_error=WireError()))


async def test_byte_source_close_is_idempotent_and_drops_buffered_bytes():
    inner = Chunks([b"abcdef"])
    source = streams.ByteSource(1, inner, 100)
    await source.serve(Kind.NEXT, {"stream": 1, "offset": 0})
    await source.close()
    await source.close()
    assert inner.closed == 1
    assert source.fragment == b""


def reader_pull(source: streams.ByteSource):
    async def pull(kind, payload):
        try:
            reply_kind, reply = await source.serve(kind, payload)
        except streams.StreamFailure as failure:
            return frame(Kind.ERR, {"code": failure.code.value})
        return frame(reply_kind, reply)

    return pull


async def test_byte_reader_iterates_a_live_source_to_the_end():
    source = streams.ByteSource(1, Chunks([b"ab", b"cd"]), 100, length=4)
    reader = streams.ByteReader(source.descriptor(), 100, reader_pull(source))
    assert [chunk async for chunk in reader] == [b"ab", b"cd"]
    assert reader.closed and reader.length == 4
    await reader.aclose()  # already closed: nothing to send
    assert [chunk async for chunk in reader] == []


@pytest.mark.parametrize(
    "descriptor",
    [
        None,
        {"stream": 1, "encoding": "bytes"},
        {"stream": 1, "encoding": "json", "limit": 5},
        {"stream": 0, "encoding": "bytes", "limit": 5},
        {"stream": 1, "encoding": "bytes", "limit": 11},
        {"stream": 1, "encoding": "bytes", "limit": -1},
        {"stream": 1, "encoding": "bytes", "limit": 5, "length": 6},
        {"stream": 1, "encoding": "bytes", "limit": 5, "extra": 1},
    ],
)
def test_byte_reader_rejects_bad_descriptors(descriptor):
    with pytest.raises(streams.ByteStreamProtocolError):
        streams.ByteReader(descriptor, 10, None)  # type: ignore[arg-type]


def scripted(replies):
    iterator = iter(replies)

    async def pull(kind, payload):
        next_kind, body = next(iterator)
        return frame(next_kind, body)

    return pull


DESCRIPTOR = {"stream": 1, "encoding": "bytes", "limit": 4}


@pytest.mark.parametrize(
    "replies",
    [
        [(Kind.END, {"total": 9})],
        [(Kind.OK, {"value": None})],
        [(Kind.DATA, {"offset": 3, **encode_bytes(b"a")})],
        [(Kind.DATA, {"offset": 0, **encode_bytes(b"")})],
        [(Kind.DATA, {"offset": 0, **encode_bytes(b"abcde")})],
    ],
)
async def test_byte_reader_rejects_protocol_violations(replies):
    reader = streams.ByteReader(DESCRIPTOR, 10, scripted(replies))
    with pytest.raises(streams.ByteStreamProtocolError):
        await reader.__anext__()


async def test_byte_reader_enforces_the_declared_length_at_the_end():
    descriptor = {**DESCRIPTOR, "length": 3}
    reader = streams.ByteReader(
        descriptor,
        10,
        scripted([(Kind.DATA, {"offset": 0, **encode_bytes(b"ab")}), (Kind.END, {"total": 2})]),
    )
    assert await reader.__anext__() == b"ab"
    with pytest.raises(streams.ByteStreamProtocolError):
        await reader.__anext__()


async def test_byte_reader_surfaces_remote_errors_as_stream_failures():
    reader = streams.ByteReader(
        DESCRIPTOR, 10, scripted([(Kind.ERR, {"code": ReplyCode.STREAM_LIMIT.value})])
    )
    with pytest.raises(streams.StreamFailure) as caught:
        await reader.__anext__()
    assert caught.value.code is ReplyCode.STREAM_LIMIT


async def test_byte_reader_aclose_sends_close_and_checks_the_reply():
    reader = streams.ByteReader(DESCRIPTOR, 10, scripted([(Kind.OK, {"value": None})]))
    await reader.aclose()
    assert reader.closed
    reader = streams.ByteReader(
        DESCRIPTOR, 10, scripted([(Kind.ERR, {"code": ReplyCode.INVALID_STREAM.value})])
    )
    with pytest.raises(streams.StreamFailure):
        await reader.aclose()
    assert reader.closed
    reader = streams.ByteReader(DESCRIPTOR, 10, scripted([(Kind.END, {"total": 0})]))
    with pytest.raises(streams.ByteStreamProtocolError):
        await reader.aclose()
    assert not reader.closed


# ---- sql results ----------------------------------------------------------------------------

INSTANT = datetime(2026, 5, 6, 7, 8, 9, 123456, tzinfo=UTC)
CELLS = [
    None,
    True,
    7,
    2.5,
    "text",
    b"\x00\x01",
    INSTANT,
    date(2026, 5, 6),
    Decimal("12.340"),
    UUID("12345678-1234-5678-1234-567812345678"),
    (1, "a", None),
    {"k": [1, 2], "n": {"d": Decimal("1")}},
]


def test_cells_round_trip_through_json_with_their_types_preserved():
    for cell in CELLS:
        wire = json.loads(json.dumps(sql.cell_to_wire(cell)))
        decoded = sql.cell_from_wire(wire)
        if isinstance(cell, dict):
            assert isinstance(decoded, MappingProxyType)
            assert dict(decoded)["k"] == (1, 2)
        elif isinstance(cell, tuple):
            assert decoded == cell
        else:
            assert decoded == cell
            assert type(decoded) is type(cell)


def test_lists_decode_as_tuples():
    assert sql.cell_from_wire(sql.cell_to_wire([1, [2]])) == (1, (2,))


@pytest.mark.parametrize(
    "value",
    [
        float("nan"),
        2**300,
        object(),
        {1: "a"},
        {"a\0": 1},
        "a\0b",
        {"nested": {"x": object()}},
    ],
)
def test_cell_encoding_rejects_unsupported_values(value):
    with pytest.raises(sql.SqlError, match="sql_result_type"):
        sql.cell_to_wire(value)


@pytest.mark.parametrize(
    "value",
    [
        "x" * (MAX_CHUNK + 1),
        "é" * (MAX_CHUNK // 2 + 1),
        b"x" * (MAX_CHUNK + 1),
        [[[[[[[[[[[[[1]]]]]]]]]]]]],
        [b"x" * 40000, b"y" * 40000],
        {"k" * (MAX_CHUNK + 1): 1},
        {"a": "b" * 40000, "c": "d" * 40000},
    ],
)
def test_cell_encoding_enforces_size_and_depth_budgets(value):
    with pytest.raises(sql.SqlError, match="sql_result_budget"):
        sql.cell_to_wire(value)


@pytest.mark.parametrize(
    "wire",
    [
        ["bytes", {"base64": "!!", "raw_len": 2}],
        ["instant", "2026-05-06"],
        ["date", "05/06/2026"],
        ["decimal", "1e5"],
        ["uuid", "not-a-uuid"],
        ["uuid", "12345678123456781234567812345678"],
        ["uuid", 5],
        ["array", "x"],
        ["object", [1]],
        ["mystery", 1],
        [],
        {"a": 1},
    ],
)
def test_cell_decoding_rejections(wire):
    with pytest.raises(WireError):
        sql.cell_from_wire(wire)


def test_sql_result_helpers():
    result = sql.SqlResult(("n",), ((5,),), 1)
    assert result.scalar_one() == 5
    assert result.all() == [(5,)]
    for bad in (
        sql.SqlResult(("n",), (), 0),
        sql.SqlResult(("n",), ((1,), (2,)), 2),
        sql.SqlResult(("a", "b"), ((1, 2),), 1),
    ):
        with pytest.raises(sql.SqlError, match="sql_expected_one_scalar"):
            bad.scalar_one()


def test_sql_result_wire_round_trip():
    result = sql.SqlResult(("a", "b"), ((1, "x"), (None, b"z")), None)
    decoded = sql.sql_from_wire(json.loads(json.dumps(sql.sql_to_wire(result))))
    assert decoded == result


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"columns": [], "rows": []},
        {"columns": [], "rows": [], "rowcount": 0, "extra": 1},
        {"columns": [1], "rows": [], "rowcount": 0},
        {"columns": ["a"] * 33, "rows": [], "rowcount": 0},
        {"columns": ["a"], "rows": [[1]] * 501, "rowcount": 0},
        {"columns": ["a"], "rows": [[1, 2]], "rowcount": 0},
        {"columns": ["a"], "rows": ["x"], "rowcount": 0},
        {"columns": ["a"], "rows": [[1]], "rowcount": -1},
        {"columns": ["a"], "rows": [[1]], "rowcount": True},
        {"columns": ["a"], "rows": [[["bogus"]]], "rowcount": 0},
    ],
)
def test_sql_from_wire_rejections(payload):
    with pytest.raises(WireError):
        sql.sql_from_wire(payload)


def test_sql_from_wire_accepts_the_declared_limits():
    payload = {"columns": ["a"] * 32, "rows": [[1] * 32] * 500, "rowcount": 0}
    decoded = sql.sql_from_wire(payload)
    assert len(decoded.columns) == 32 and len(decoded.rows) == 500


# ---- replay pages ---------------------------------------------------------------------------


def record(n: int, **extra) -> dict:
    return {
        "key": f"k{n}",
        "kind": "heart_rate",
        "body": {"n": n},
        "record_id": f"r{n}",
        "provider": "prov",
        "source": "src",
        "content_hash": "ab" * 32,
        **extra,
    }


def test_record_page_detects_the_descriptor_encoding():
    assert records.record_page({"encoding": "records"})
    assert not records.record_page({"encoding": "json"})
    assert not records.record_page([1])


async def collect(source):
    return [chunk async for chunk in source]


async def test_record_chunks_emit_newline_terminated_documents():
    chunks = await collect(records.record_chunks([record(1), record(2)], 10_000))
    assert all(chunk.endswith(b"\n") for chunk in chunks)
    assert json.loads(chunks[0])["record_id"] == "r1"


async def test_record_chunks_enforce_page_and_byte_budgets():
    with pytest.raises(streams.StreamFailure) as caught:
        await collect(records.record_chunks([record(1)] * (records.REPLAY_PAGE_RECORDS + 1), 10**9))
    assert caught.value.code is ReplyCode.SDK_PAYLOAD_BUDGET
    size = len(json.dumps(record(1), separators=(",", ":")))
    with pytest.raises(streams.StreamFailure):
        await collect(records.record_chunks([record(1), record(2)], size + 4))
    with pytest.raises(streams.StreamFailure):
        await collect(records.record_chunks([{"key": object()}], 10_000))


class Producer:
    """A finite source that serves the chunks of a replay page, like the host does."""

    def __init__(self, chunks, limit):
        self.source = streams.ByteSource(1, aiter_of(chunks), limit)

    def descriptor(self):
        return {**self.source.descriptor(), "encoding": "records"}


def aiter_of(chunks):
    async def generator():
        for chunk in chunks:
            yield chunk

    return generator()


async def pull_page(chunks, limit=10_000):
    producer = Producer(chunks, limit)
    return await records.pull_records(producer.descriptor(), reader_pull(producer.source))


async def test_pull_records_rebuilds_the_page_in_order():
    chunks = await collect(records.record_chunks([record(1), record(2, channel="hr")], 10_000))
    page = await pull_page(chunks)
    assert [item["record_id"] for item in page] == ["r1", "r2"]
    assert page[1]["channel"] == "hr"


async def test_pull_records_rejects_trailing_bytes_without_a_terminator():
    with pytest.raises(WireError):
        await pull_page([b'{"a":1}'])


async def test_pull_records_rejects_non_record_descriptors_and_bad_records():
    async def pull(kind, payload):
        raise AssertionError

    with pytest.raises(WireError):
        await records.pull_records({"encoding": "json"}, pull)
    with pytest.raises(WireError):
        await pull_page([json.dumps({"key": "k"}).encode() + b"\n"])


async def test_pull_records_charge_the_newline_terminator_against_the_budget():
    line = json.dumps(record(1), separators=(",", ":")).encode() + b"\n"
    with pytest.raises(streams.StreamFailure) as caught:
        await pull_page([line], limit=len(line))
    assert caught.value.code is ReplyCode.SDK_PAYLOAD_BUDGET
    assert len(await pull_page([line], limit=len(line) + 1)) == 1


async def test_pull_records_stops_a_producer_that_exceeds_the_declared_limit():
    line = json.dumps(record(1), separators=(",", ":")).encode() + b"\n"
    with pytest.raises(streams.StreamFailure) as caught:
        await pull_page([line, line], limit=len(line) + 2)
    assert caught.value.code is ReplyCode.STREAM_LIMIT
