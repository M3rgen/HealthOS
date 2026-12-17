"""Semantic JSON v1.

SHA-256 nodes have distinct object (o), array (a), number (n), string (s),
true (t), false (f), and null (0) prefixes. Objects append the fixed-width
key and value hashes in Unicode code-point order. Arrays append element
hashes in order. Decoded strings keep their code points and use ASCII JSON
escapes (no Unicode folding). Finite numbers use signed decimal coefficient
and exponent without trailing coefficient zeros, with one representation
for zero. JSON escapes, lexical number spellings and member order carry no
meaning. Duplicate object members use the last value. The SQL row encoder
separately marks SQL NULL and hashes binary fields by their bytes.
"""

import json
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from decimal import Decimal
from hashlib import sha256
from typing import Any

from .encode import ByteSource, JsonText

# Match complete strings and delimiters without decoding the surrounding document.
_TOKEN = re.compile(rb'"(?:[^"\\]|\\[\s\S])*"|[][{},:]|[^\s"\[\]{},:]+')
_SCALARS = {type(None): b"0", bool: b"f"}
_PROOF_BLOCK = 64 * 1024


def _decimal(value: Decimal) -> bytes:
    sign, digits, exponent = value.as_tuple()
    if not value.is_finite():
        raise ValueError("Invalid semantic number / Geçersiz anlamsal sayı")
    coefficient = "".join(map(str, digits)).rstrip("0")
    if not coefficient:
        return b"0"
    exponent = int(exponent) + len(digits) - len(coefficient)
    return f"{'-' if sign else ''}{coefficient}e{exponent}".encode()


def _leaf(value: Any) -> bytes:
    if isinstance(value, str):
        return sha256(b"s" + json.dumps(value, ensure_ascii=True).encode()).digest()
    if type(value) in (int, float, Decimal):
        return sha256(b"n" + _decimal(Decimal(str(value)))).digest()
    return sha256(b"t" if value is True else _SCALARS[type(value)]).digest()


def _object(members: dict[str, bytes]) -> bytes:
    digest = sha256(b"o")
    for key in sorted(members):
        digest.update(_leaf(key))
        digest.update(members[key])
    return digest.digest()


def value_digest(value: Any) -> bytes:
    if isinstance(value, dict):
        return _object({key: value_digest(child) for key, child in value.items()})
    if isinstance(value, list):
        digest = sha256(b"a")
        for child in value:
            digest.update(value_digest(child))
        return digest.digest()
    return _leaf(value)


async def _tokens(chunks: AsyncGenerator[bytes, None]) -> AsyncGenerator[bytes, None]:
    remaining = b""
    async for chunk in chunks:
        data = remaining + chunk
        offset = 0
        while match := _TOKEN.search(data, offset):
            if data[offset : match.start()].strip():
                break  # an incomplete quoted string
            token = match[0]
            if match.end() == len(data) and token[-1:] not in b'"]}{[,:':
                break  # a number or literal can continue in the next block
            yield token
            offset = match.end()
        remaining = data[offset:].lstrip()
    if remaining:
        yield remaining


async def _sequence(tokens: AsyncIterator[bytes], stop: bytes):
    token = await anext(tokens)
    while token != stop:
        yield token
        token = await anext(tokens)
        if token == stop:
            return
        if token != b",":
            raise ValueError("Invalid semantic JSON / Geçersiz anlamsal JSON")
        token = await anext(tokens)


async def _node(token: bytes, tokens: AsyncIterator[bytes]) -> bytes:
    if token == b"[":
        digest = sha256(b"a")
        async with aclosing(_sequence(tokens, b"]")) as children:
            async for child in children:
                digest.update(await _node(child, tokens))
        return digest.digest()
    if token == b"{":
        members = {}
        async with aclosing(_sequence(tokens, b"}")) as keys:
            async for key in keys:
                if await anext(tokens) != b":":
                    raise ValueError("Invalid semantic JSON / Geçersiz anlamsal JSON")
                members[json.loads(key)] = await _node(await anext(tokens), tokens)
        return _object(members)
    return _leaf(json.loads(token, parse_int=Decimal, parse_float=Decimal))


async def _chunks(value: JsonText | ByteSource):
    if isinstance(value, JsonText):
        yield value.data
    else:
        async for part in value.chunks(block_bytes=_PROOF_BLOCK):
            yield part


async def json_digest(value: JsonText | ByteSource) -> str:
    async with aclosing(_tokens(_chunks(value))) as tokens:
        result = await _node(await anext(tokens), tokens)
        if await anext(tokens, None) is not None:
            raise ValueError("Invalid semantic JSON / Geçersiz anlamsal JSON")
        return result.hex()


async def _item(first: bytes, tokens: AsyncIterator[bytes], *, exact: bool):
    content = bytearray(first)
    depth = int(first in (b"[", b"{"))
    while depth:
        token = await anext(tokens)
        content.extend(token)
        depth += int(token in (b"[", b"{")) - int(token in (b"]", b"}"))
    return json.loads(content, parse_float=Decimal) if exact else json.loads(content)


async def array_items(
    value: JsonText | ByteSource, *, exact: bool = True
) -> AsyncGenerator[Any, None]:
    async with aclosing(_tokens(_chunks(value))) as tokens:
        if await anext(tokens) != b"[":
            raise ValueError("Invalid semantic array / Geçersiz anlamsal dizi")
        async with aclosing(_sequence(tokens, b"]")) as items:
            async for token in items:
                yield await _item(token, tokens, exact=exact)
