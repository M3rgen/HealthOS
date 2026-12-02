"""Worker channel frames: each payload kind round-trips and each malformed form is refused."""

import asyncio
import json
import socket

import pytest

from app.core import plugin_wire as wire
from app.core.plugin_wire import CallbackErrorFamily, CancelReason, Frame, Kind, ReplyCode
from app.core.plugin_wire_values import MAX_CHUNK, WireError, encode_bytes

EPOCH = "a" * 32
HEX = "b" * 64


def hello() -> dict:
    return {
        "schema": HEX,
        "sdk": 1,
        "build": "build-1",
        "generation": 3,
        "nonce": EPOCH,
        "archive": HEX,
        "manifest": HEX,
        "remaining_ms": 1000,
        "budget": wire.budget_payload(),
    }


DIAGNOSTIC = "oom_adjustment_unavailable"
TRANSFER = {"stream": 2, "encoding": "json", "length": 9}
LIMITS = {"address_space": 1024, "files": 8, "core": 0, "nice": 5, "diagnostic": None}


def call_payload(**overrides) -> dict:
    base = {
        "interface": "readers",
        "callback": 4,
        "slot": "daily",
        "args": [1, 2],
        "context": None,
        "remaining_ms": 50,
    }
    return {**base, **overrides}


VALID: list[tuple[Kind, dict]] = [
    (Kind.HELLO, hello()),
    (Kind.ACCEPT, {**hello(), "limits": LIMITS}),
    (
        Kind.ACCEPT,
        {**hello(), "limits": {**LIMITS, "address_space": None, "diagnostic": DIAGNOSTIC}},
    ),
    (Kind.LOAD, {"offset": 0}),
    (Kind.LOAD, {"offset": 4, "length": 9}),
    (Kind.REGISTERED, {"offset": 0, "length": 3, **encode_bytes(b"abc")}),
    (Kind.START, {}),
    (Kind.STOP, {}),
    (Kind.CALL, call_payload()),
    (Kind.CALL, call_payload(args=TRANSFER, context={"a": 1})),
    (Kind.SDK, {"op": "tx.open", "args": {}}),
    (Kind.SDK, {"op": "tx.open", "args": {}, "handle": 2}),
    (Kind.OK, {"value": {"any": ["json"]}}),
    (Kind.ERR, {"code": "callback_failed"}),
    (Kind.ERR, {"code": "invalid_ref", "family": "health"}),
    (Kind.NEXT, {"stream": 1, "offset": 0}),
    (Kind.DATA, {"offset": 0, **encode_bytes(b"xyz")}),
    (Kind.END, {"total": 3}),
    (Kind.CLOSE, {"stream": 1}),
    (Kind.CANCEL, {"target": 7, "reason": "shutdown"}),
    (Kind.CANCELLED, {}),
]


@pytest.mark.parametrize(
    ("kind", "payload"), VALID, ids=[f"{k}-{i}" for i, (k, _) in enumerate(VALID)]
)
def test_every_frame_kind_round_trips(kind, payload):
    original = Frame(kind, 9, 4, EPOCH, payload)
    encoded = wire.encode_frame(original)
    assert int.from_bytes(encoded[:4], "big") == len(encoded) - 4
    decoded = wire.decode_frame(encoded[4:])
    assert (decoded.kind, decoded.id, decoded.parent, decoded.epoch) == (kind, 9, 4, EPOCH)
    assert decoded.payload == payload


def test_frame_reply_keeps_the_envelope_identity():
    request = Frame(Kind.CALL, 5, 2, EPOCH, call_payload())
    reply = request.reply(Kind.OK, {"value": 1})
    assert (reply.kind, reply.id, reply.parent, reply.epoch) == (Kind.OK, 5, 2, EPOCH)


FRAME_PREFIX = b'{"v":1,"t":"START","id":1,"parent":null,"epoch":"' + EPOCH.encode() + b'","p":'


def envelope(**overrides) -> dict:
    base = {"v": 1, "t": "START", "id": 1, "parent": None, "epoch": EPOCH, "p": {}}
    return {**base, **overrides}


def decode(value) -> Frame:
    return wire.decode_frame(json.dumps(value).encode())


def test_envelope_baseline_decodes():
    assert decode(envelope()).kind is Kind.START


@pytest.mark.parametrize(
    "change",
    [
        {"v": 2},
        {"v": True},
        {"id": 0},
        {"id": 2**53},
        {"id": "1"},
        {"parent": 0},
        {"parent": "x"},
        {"epoch": "short"},
        {"epoch": "G" * 32},
        {"epoch": 5},
        {"t": "UNKNOWN"},
        {"t": 7},
        {"p": []},
        {"p": {"extra": 1}},
    ],
)
def test_envelope_rejections(change):
    with pytest.raises(WireError):
        decode(envelope(**change))


def test_envelope_must_have_exactly_the_documented_keys():
    value = envelope()
    del value["parent"]
    with pytest.raises(WireError):
        decode(value)
    with pytest.raises(WireError):
        decode({**envelope(), "extra": 1})
    with pytest.raises(WireError):
        decode([1])


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        (Kind.HELLO, {**hello(), "schema": "short"}),
        (Kind.HELLO, {**hello(), "archive": 5}),
        (Kind.HELLO, {**hello(), "nonce": "xyz"}),
        (Kind.HELLO, {**hello(), "build": ""}),
        (Kind.HELLO, {**hello(), "build": "x" * 129}),
        (Kind.HELLO, {**hello(), "sdk": 0}),
        (Kind.HELLO, {**hello(), "generation": 0}),
        (Kind.HELLO, {**hello(), "remaining_ms": 0}),
        (Kind.HELLO, {**hello(), "budget": {"queue": 8}}),
        (Kind.HELLO, {**hello(), "budget": {**wire.budget_payload(), "queue": 9}}),
        (Kind.HELLO, {**hello(), "limits": LIMITS}),
        (Kind.ACCEPT, hello()),
        (Kind.ACCEPT, {**hello(), "limits": []}),
        (Kind.ACCEPT, {**hello(), "limits": {**LIMITS, "files": 0}}),
        (Kind.ACCEPT, {**hello(), "limits": {**LIMITS, "files": 65}}),
        (Kind.ACCEPT, {**hello(), "limits": {**LIMITS, "core": 1}}),
        (Kind.ACCEPT, {**hello(), "limits": {**LIMITS, "nice": 21}}),
        (Kind.ACCEPT, {**hello(), "limits": {**LIMITS, "nice": -11}}),
        (Kind.ACCEPT, {**hello(), "limits": {**LIMITS, "address_space": 0}}),
        (Kind.ACCEPT, {**hello(), "limits": {**LIMITS, "address_space": 768 * 1024**2 + 1}}),
        (Kind.ACCEPT, {**hello(), "limits": {**LIMITS, "diagnostic": "other"}}),
        (Kind.ACCEPT, {**hello(), "limits": {"files": 8}}),
        (Kind.CALL, call_payload(interface="")),
        (Kind.CALL, call_payload(slot="s" * 129)),
        (Kind.CALL, call_payload(callback=0)),
        (Kind.CALL, call_payload(args="x")),
        (Kind.CALL, call_payload(args={"stream": 1, "encoding": "bytes", "length": 3})),
        (Kind.CALL, call_payload(args={"stream": 0, "encoding": "json", "length": 3})),
        (Kind.CALL, call_payload(args={"stream": 1, "encoding": "json", "length": 0})),
        (Kind.CALL, call_payload(args={"stream": 1, "encoding": "json"})),
        (Kind.CALL, call_payload(context=[])),
        (Kind.CALL, call_payload(remaining_ms=0)),
        (Kind.SDK, {"op": "", "args": {}}),
        (Kind.SDK, {"op": "x", "args": []}),
        (Kind.SDK, {"op": "x", "args": {}, "handle": 0}),
        (Kind.ERR, {"code": "not_a_code"}),
        (Kind.ERR, {"code": "invalid_ref", "family": "unknown"}),
        (Kind.CANCEL, {"target": 0, "reason": "shutdown"}),
        (Kind.CANCEL, {"target": 1, "reason": "boredom"}),
        (Kind.NEXT, {"stream": 0, "offset": 0}),
        (Kind.NEXT, {"stream": 1, "offset": -1}),
        (Kind.NEXT, {"stream": 1, "offset": True}),
        (Kind.CLOSE, {"stream": 2**53}),
        (Kind.END, {"total": -1}),
        (Kind.DATA, {"offset": 0, "raw_len": 3, "base64": "!!!!"}),
        (Kind.DATA, {"offset": 0, "raw_len": 2, "base64": "YWJj"}),
        (Kind.NEXT, {"stream": 1}),
        (Kind.OK, {}),
    ],
)
def test_payload_rejections(kind, payload):
    with pytest.raises(WireError):
        decode(envelope(t=kind.value, p=payload))


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"x" * (wire.MAX_FRAME + 1),
        b"\xff\xfe",
        b"{not json",
        b'{"v":1,"v":1}',
        b'{"v":NaN}',
        b'{"v":Infinity}',
        b'{"v":' + b"9" * 80 + b"}",
        b'{"a":' + b"[" * 33 + b"]" * 33 + b"}",
        b"]",
        FRAME_PREFIX + b'{"a":"\\u0000"}}',
        FRAME_PREFIX + b'{"a":1e999}}',
    ],
    ids=[
        "empty",
        "oversize",
        "bad-utf8",
        "syntax",
        "duplicate",
        "nan",
        "infinity",
        "huge-int",
        "deep",
        "stray-close",
        "nul",
        "float-overflow",
    ],
)
def test_decode_frame_rejects_malformed_bodies(body):
    with pytest.raises(WireError):
        wire.decode_frame(body)


def test_brackets_inside_strings_do_not_count_toward_depth():
    quoted = json.dumps({"p": "[" * 40 + '\\"' + "]" * 3})
    wire._scan_depth(quoted)
    with pytest.raises(WireError):
        wire._scan_depth("]")
    with pytest.raises(WireError):
        wire._scan_depth("[" * 33)


def test_validate_value_enforces_node_string_and_type_bounds():
    wire._validate_value({"a": [1, 2.5, "x", None, True]})
    for bad in (
        {"a": b"bytes"},
        {1: 2},
        [object()],
        2**300,
        float("inf"),
        "a\0",
        "x" * (wire.MAX_FRAME + 1),
        ["é" * (wire.MAX_FRAME // 2 + 1)],
        [0] * (wire.MAX_NODES + 1),
        {str(n): 0 for n in range(wire.MAX_NODES // 2 + 1)},
    ):
        with pytest.raises(WireError):
            wire._validate_value(bad)
    deep: object = 1
    for _ in range(wire.MAX_DEPTH + 1):
        deep = [deep]
    with pytest.raises(WireError):
        wire._validate_value(deep)
    # containers whose declared children would push the count over the cap are rejected early
    with pytest.raises(WireError):
        wire._validate_value([[0] * (wire.MAX_NODES - 1), [0] * 5])


def test_encode_frame_refuses_invalid_and_oversize_frames():
    with pytest.raises(WireError):
        wire.encode_frame(Frame(Kind.START, 0, None, EPOCH, {}))
    with pytest.raises(WireError):
        wire.encode_frame(Frame(Kind.OK, 1, None, EPOCH, {"value": "x" * (wire.MAX_FRAME)}))
    with pytest.raises(WireError):
        wire.encode_frame(Frame(Kind.OK, 1, None, EPOCH, {"value": "lone\ud800"}))


def test_integer_helper_is_strict_about_type_and_bounds():
    assert wire.is_integer(0) and wire.is_integer(wire.MAX_ID)
    assert not wire.is_integer(True)
    assert not wire.is_integer(1.0)
    assert not wire.is_integer(wire.MAX_ID + 1)
    assert not wire.is_integer(0, 1)
    assert wire.is_integer(5, 5, 5)


def test_contract_digest_is_stable_for_an_unchanged_contract():
    assert wire.contract_digest() == wire.SCHEMA_DIGEST
    assert len(wire.SCHEMA_DIGEST) == 64


def test_reply_codes_and_families_are_unique_strings():
    values = [code.value for code in ReplyCode]
    assert len(values) == len(set(values))
    assert {family.value for family in CallbackErrorFamily} >= {"health", "history", "http"}
    assert {reason.value for reason in CancelReason} == {"client_cancelled", "shutdown"}


# ---- socket reads ---------------------------------------------------------------------------


async def read_from(raw: bytes, *, close: bool = True) -> Frame:
    left, right = socket.socketpair()
    left.setblocking(False)
    right.setblocking(False)
    try:
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(right, raw)
        if close:
            right.close()
        return await asyncio.wait_for(wire.read_frame(left), 2)
    finally:
        left.close()
        right.close()


async def test_read_frame_decodes_a_full_frame():
    encoded = wire.encode_frame(Frame(Kind.NEXT, 2, 1, EPOCH, {"stream": 1, "offset": 0}))
    frame = await read_from(encoded)
    assert frame.kind is Kind.NEXT and frame.payload == {"stream": 1, "offset": 0}


async def test_read_frame_distinguishes_clean_eof_from_truncation():
    with pytest.raises(EOFError):
        await read_from(b"")
    with pytest.raises(WireError):
        await read_from(b"\x00\x00")
    with pytest.raises(WireError):
        await read_from((10).to_bytes(4, "big") + b"abc")


@pytest.mark.parametrize("length", [0, wire.MAX_FRAME + 1])
async def test_read_frame_rejects_out_of_range_lengths(length):
    with pytest.raises(WireError):
        await read_from(length.to_bytes(4, "big"), close=False)


def test_chunk_limit_matches_the_byte_codec():
    assert MAX_CHUNK == 64 * 1024
