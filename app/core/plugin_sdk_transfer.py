"""Bounded pull transfer for SDK JSON payloads that do not fit in one frame."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from math import isfinite
from typing import cast

from app.core.plugin_wire import MAX_DEPTH, Frame, Json, Kind, Payload, encode_frame, is_integer
from app.core.plugin_wire_values import MAX_CHUNK, WireError, decode_bytes, encode_bytes

type Pull = Callable[[Kind, Payload], Awaitable[Frame]]
_MAX_NODES = 2_000_000


def inline(kind: Kind, payload: Payload) -> bool:
    try:
        encode_frame(Frame(kind, 2**53 - 2, 2**53 - 1, "0" * 32, payload))
    except WireError:
        return False
    return True


def unique_object(pairs: list[tuple[str, Json]]) -> Payload:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise WireError()
    return result


def _constant(_value: str) -> None:
    raise WireError()


def _integer(value: str) -> int:
    if len(value) > 79:
        raise WireError()
    return int(value)


def _check(value: Json) -> None:
    remaining = _MAX_NODES
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        remaining -= 1
        if remaining < 0 or depth > MAX_DEPTH:
            raise WireError()
        if isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
        elif isinstance(item, dict):
            stack.extend((child, depth + 1) for pair in item.items() for child in pair)
        elif isinstance(item, str):
            if "\0" in item:
                raise WireError()
            item.encode("utf-8")
        elif type(item) is int and item.bit_length() > 256:
            raise WireError()
        elif isinstance(item, float) and not isfinite(item):
            raise WireError()


def encode_value(value: Json, limit: int) -> bytes:
    try:
        _check(value)
        encoded = json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
    except (UnicodeError, ValueError, RecursionError):
        raise WireError() from None
    if len(encoded) > limit:
        raise WireError()
    return encoded


def decode_value(encoded: bytes | bytearray) -> Json:
    try:
        result: Json = json.loads(
            encoded.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=_constant,
            parse_int=_integer,
        )
        _check(result)
        return result
    except (UnicodeError, ValueError, RecursionError):
        raise WireError() from None


@dataclass(slots=True)
class _Transfer:
    data: bytes = field(repr=False)
    offset: int = 0


class Transfers:
    def __init__(self) -> None:
        self.next_id = 1
        self.pending: dict[int, _Transfer] = {}

    def open(self, data: bytes, *, encoding: str = "json") -> Payload:
        if len(self.pending) >= 4:
            raise WireError()
        ident = self.next_id
        self.next_id += 1
        self.pending[ident] = _Transfer(data)
        return {"stream": ident, "encoding": encoding, "length": len(data)}

    def serve(self, frame: Frame) -> tuple[Kind, Payload]:
        ident = cast(int, frame.payload["stream"])
        entry = self.pending.get(ident)
        if entry is None:
            raise WireError()
        if frame.kind is Kind.CLOSE:
            del self.pending[ident]
            return Kind.OK, {"value": None}
        if frame.kind is not Kind.NEXT or frame.payload["offset"] != entry.offset:
            raise WireError()
        if entry.offset == len(entry.data):
            del self.pending[ident]
            return Kind.END, {"total": entry.offset}
        start = entry.offset
        part = entry.data[start : start + MAX_CHUNK]
        entry.offset += len(part)
        return Kind.DATA, {"offset": start, **encode_bytes(part)}

    def discard(self, ident: int) -> None:
        self.pending.pop(ident, None)

    def close(self) -> None:
        self.pending.clear()


def is_transfer(value: Json) -> bool:
    return isinstance(value, dict) and value.keys() == {"stream", "encoding", "length"}


async def _pull_data(descriptor: Json, limit: int, encoding: str, pull: Pull) -> bytearray:
    if not isinstance(descriptor, dict) or not is_transfer(descriptor):
        raise WireError()
    ident, length = descriptor["stream"], descriptor["length"]
    if (
        descriptor["encoding"] != encoding
        or not is_integer(ident, 1)
        or not is_integer(length, 1, limit)
    ):
        raise WireError()
    body = bytearray()
    while True:
        reply = await pull(Kind.NEXT, {"stream": ident, "offset": len(body)})
        if reply.kind is Kind.END and reply.payload["total"] == len(body) == length:
            return body
        if reply.kind is not Kind.DATA or reply.payload["offset"] != len(body):
            raise WireError()
        chunk = decode_bytes({key: reply.payload[key] for key in ("base64", "raw_len")})
        if not chunk or len(body) + len(chunk) > cast(int, length):
            raise WireError()
        body.extend(chunk)


async def pull_value(descriptor: Json, limit: int, pull: Pull) -> Json:
    return decode_value(await _pull_data(descriptor, limit, "json", pull))


async def pull_bytes(descriptor: Json, limit: int, pull: Pull) -> bytes:
    return bytes(await _pull_data(descriptor, limit, "bytes", pull))
