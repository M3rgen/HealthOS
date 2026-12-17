"""Private canonical encoding for identities built from retained JSON."""

import json
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

MAX_SPELLING = 20_000
_MAX_INTEGER_DIGITS = 4_300
_DIGEST_CHUNK = 4_096
# Match normalization.canonical_json without importing the operand helpers it uses.
_ENCODER = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class IntegerToken:
    length: int
    ascii_digits: bytes | None
    digest: bytes | None


def retained_integer(spelling: str) -> int | IntegerToken:
    limit = min(sys.get_int_max_str_digits() or _MAX_INTEGER_DIGITS, _MAX_INTEGER_DIGITS)
    length = len(spelling)
    if length - spelling.startswith("-") <= limit:
        return int(spelling)
    if length <= MAX_SPELLING:
        return IntegerToken(length, spelling.encode("ascii"), None)
    digest = sha256()
    for start in range(0, length, _DIGEST_CHUNK):
        digest.update(spelling[start : start + _DIGEST_CHUNK].encode("ascii"))
    return IntegerToken(length, None, digest.digest())


def _identity_parts(value: Any) -> Iterator[bytes | IntegerToken]:
    if isinstance(value, IntegerToken):
        yield value
    elif isinstance(value, dict):
        yield b"{"
        for index, key in enumerate(sorted(value)):
            if index:
                yield b","
            yield _ENCODER.encode(key).encode()
            yield b":"
            yield from _identity_parts(value[key])
        yield b"}"
    elif isinstance(value, (list, tuple)):
        yield b"["
        for index, item in enumerate(value):
            if index:
                yield b","
            yield from _identity_parts(item)
        yield b"]"
    else:
        yield _ENCODER.encode(value).encode()


def identity_chunks(value: Any) -> Iterator[bytes]:
    for part in _identity_parts(value):
        if isinstance(part, bytes):
            yield part
        elif part.ascii_digits is not None:
            yield part.ascii_digits
        elif part.digest is not None:
            yield b"\x00I" + part.length.to_bytes(8, "big") + part.digest
        else:
            raise ValueError("Integer token has no spelling or digest")


def identity_size(value: Any) -> int:
    return sum(
        len(part) if isinstance(part, bytes) else part.length for part in _identity_parts(value)
    )


def identity_hash(value: Any) -> str:
    digest = sha256()
    for chunk in identity_chunks(value):
        digest.update(chunk)
    return digest.hexdigest()


def public_metadata(value: Any) -> Any:
    """Copy JSON metadata for transport, replacing each private token with null."""
    if isinstance(value, IntegerToken):
        return None
    if isinstance(value, dict):
        return {key: public_metadata(item) for key, item in value.items()}
    if isinstance(value, list):
        return [public_metadata(item) for item in value]
    return value
