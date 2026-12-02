"""Read ordinary single-volume stored/deflated ZIPs sequentially, checking their directory."""

from __future__ import annotations

import re
import struct
import zlib
from collections.abc import Iterator
from dataclasses import dataclass

from .plugin_import_limits import CHUNK, ImportParseError, ParseLimits

LOCAL = b"PK\x03\x04"
CENTRAL = b"PK\x01\x02"
END = b"PK\x05\x06"
END64 = b"PK\x06\x06"
LOCATOR = b"PK\x06\x07"
DESCRIPTOR = b"PK\x07\x08"
NEXT_HEADER = re.compile(rb"PK(?:\x03\x04|\x01\x02)")
MAX32 = 0xFFFFFFFF


class Stream:
    def __init__(self, source: Iterator[bytes], limit: int):
        self.source, self.limit = source, limit
        self.buffer = bytearray()
        self.fragment = memoryview(b"")
        self.received = self.position = 0

    def peek(self, minimum: int) -> bytes:
        while len(self.buffer) < minimum:
            if not self.fragment:
                try:
                    block = next(self.source)
                except StopIteration:
                    break
                if not isinstance(block, bytes):
                    raise ImportParseError("invalid_import_stream")
                self.received += len(block)
                if self.received > self.limit:
                    raise ImportParseError("upload_limit")
                self.fragment = memoryview(block)
            length = min(
                len(self.fragment), max(CHUNK - len(self.buffer), minimum - len(self.buffer))
            )
            self.buffer.extend(self.fragment[:length])
            self.fragment = self.fragment[length:]
        return bytes(self.buffer)

    def discard(self, length: int) -> None:
        self.position += length
        del self.buffer[:length]

    def take(self, length: int) -> bytes:
        block = self.peek(length)
        if len(block) < length:
            raise ImportParseError("invalid_zip")
        self.discard(length)
        return block[:length]

    def fields(self, fmt: str) -> tuple:
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))


def extended(extra: bytes, values: tuple[int, ...]) -> tuple[int, ...]:
    """Expand ZIP64 size/offset placeholders in their prescribed order."""
    payload = None
    offset = 0
    while offset < len(extra):
        if offset + 4 > len(extra):
            raise ImportParseError("invalid_zip")
        kind, length = struct.unpack_from("<HH", extra, offset)
        offset += 4
        if offset + length > len(extra):
            raise ImportParseError("invalid_zip")
        if kind == 1:
            if payload is not None:
                raise ImportParseError("invalid_zip")
            payload = extra[offset : offset + length]
        offset += length
    result = []
    offset = 0
    for value in values:
        if value == MAX32:
            if payload is None or offset + 8 > len(payload):
                raise ImportParseError("invalid_zip")
            (value,) = struct.unpack_from("<Q", payload, offset)
            offset += 8
        result.append(value)
    return tuple(result)


def entry_name(raw: bytes, flags: int) -> str:
    try:
        name = raw.decode("utf-8" if flags & 0x800 else "cp437")
    except UnicodeError:
        raise ImportParseError("invalid_zip_entry") from None
    if (
        "\\" in name
        or "\0" in name
        or re.match(r"^[a-zA-Z]:", name)
        or any(part in ("", ".", "..") for part in name.removesuffix("/").split("/"))
    ):
        raise ImportParseError("invalid_zip_entry")
    return name


@dataclass
class Entry:
    name: str
    flags: int
    method: int
    offset: int
    crc: int = 0
    compressed: int = 0
    size: int = 0

    def count(self, data: bytes, compressed: int) -> None:
        self.crc = zlib.crc32(data, self.crc)
        self.size += len(data)
        self.compressed += compressed

    @property
    def summary(self) -> tuple[int, int, int]:
        return self.crc, self.compressed, self.size


@dataclass
class Budget:
    limits: ParseLimits
    output: int = 0
    compressed: int = 0
    local_metadata: int = 0
    directory_metadata: int = 0

    def metadata(self, length: int, *, directory: bool) -> None:
        if directory:
            self.directory_metadata += length
        else:
            self.local_metadata += length
        if max(self.local_metadata, self.directory_metadata) > min(
            16 * 1024**2, self.limits.max_entries * 4096
        ):
            raise ImportParseError("archive_directory_limit")

    def charge(self, entry: Entry, data: bytes, compressed: int) -> None:
        entry.count(data, compressed)
        self.output += len(data)
        self.compressed += compressed
        if (
            self.output > self.limits.max_uncompressed_bytes
            or self.output > self.compressed * self.limits.max_ratio
            or entry.size > entry.compressed * self.limits.max_ratio
        ):
            raise ImportParseError("decompression_limit")


def descriptor(stream: Stream, entry: Entry, wide: bool) -> None:
    fmt = "<IQQ" if wide else "<III"
    length = struct.calcsize(fmt)
    block = stream.peek(length + 8)
    for prefix in (4, 0):
        if prefix and block[:4] != DESCRIPTOR:
            continue
        end = prefix + length
        if (
            block[end : end + 4] in (LOCAL, CENTRAL)
            and struct.unpack_from(fmt, block, prefix) == entry.summary
        ):
            stream.discard(end)
            return
    raise ImportParseError("invalid_zip")


def stored_boundary(block: bytes, entry: Entry, wide: bool) -> int | None:
    # Stored data has no end marker. Match a descriptor's actual sizes and CRC before
    # treating a following header signature as structure rather than ordinary file bytes.
    fmt = "<IQQ" if wide else "<III"
    length = struct.calcsize(fmt)
    for match in NEXT_HEADER.finditer(block):
        start = match.start() - length
        if start < 0:
            continue
        crc, compressed, size = struct.unpack_from(fmt, block, start)
        if compressed != size:
            continue
        for prefix in (4, 0):
            end = start - prefix
            if end < 0 or (prefix and block[end:start] != DESCRIPTOR):
                continue
            if size == entry.size + end and crc == zlib.crc32(block[:end], entry.crc):
                return end
    return None


def stored(
    stream: Stream, entry: Entry, budget: Budget, length: int | None, wide: bool
) -> Iterator[bytes]:
    # Keep the longest possible descriptor plus three bytes of a split next signature.
    tail = (24 if wide else 16) + 3
    while length is None or entry.size < length:
        need = tail + 1 if length is None else 1
        block = stream.peek(need)
        if len(block) < need:
            raise ImportParseError("invalid_zip")
        boundary = stored_boundary(block, entry, wide) if length is None else None
        if boundary is not None:
            take = boundary
        elif length is None:
            take = len(block) - tail
        else:
            take = min(len(block), length - entry.size)
        if take:
            piece = block[:take]
            budget.charge(entry, piece, take)
            stream.discard(take)
            yield piece
        if boundary is not None:
            break


def inflated(stream: Stream, entry: Entry, budget: Budget) -> Iterator[bytes]:
    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
    while not decoder.eof:
        block = stream.peek(1)
        if not block:
            raise ImportParseError("invalid_zip")
        try:
            piece = decoder.decompress(block, CHUNK)
        except zlib.error:
            raise ImportParseError("invalid_zip") from None
        consumed = len(block) - len(decoder.unused_data if decoder.eof else decoder.unconsumed_tail)
        if not consumed and not piece:
            raise ImportParseError("invalid_zip")
        stream.discard(consumed)
        budget.charge(entry, piece, consumed)
        if piece:
            yield piece


def local_header(stream: Stream, budget: Budget) -> tuple[Entry, tuple[int, int, int], bool]:
    offset = stream.position - 4
    _, flags, method, _, _, crc, compressed, size, name_length, extra_length = stream.fields(
        "<5H3I2H"
    )
    if method not in (0, 8) or flags & ~(0x0808 | (0x0006 if method == 8 else 0)):
        raise ImportParseError("invalid_zip_entry")
    budget.metadata(30 + name_length + extra_length, directory=False)
    name = entry_name(stream.take(name_length), flags)
    wide = MAX32 in (size, compressed)
    size, compressed = extended(stream.take(extra_length), (size, compressed))
    return Entry(name, flags, method, offset), (crc, compressed, size), wide


def central_entry(stream: Stream, entries: dict[str, Entry], budget: Budget) -> None:
    (
        _,
        _,
        flags,
        method,
        _,
        _,
        crc,
        compressed,
        size,
        names,
        extras,
        comments,
        disk,
        _,
        _,
        offset,
    ) = stream.fields("<6H3I5H2I")
    budget.metadata(46 + names + extras + comments, directory=True)
    name = entry_name(stream.take(names), flags)
    size, compressed, offset = extended(stream.take(extras), (size, compressed, offset))
    stream.take(comments)
    local = entries.pop(name.removesuffix("/"), None)
    if (
        local is None
        or disk
        or (name, flags, method, offset, crc, compressed, size)
        != (local.name, local.flags, local.method, local.offset, *local.summary)
    ):
        raise ImportParseError("invalid_zip")


def directory_end(stream: Stream, signature: bytes, count: int, start: int, length: int) -> None:
    if signature == END64:
        offset = stream.position - 4
        size, _, _, disk, starting, local, total, nbytes, position = stream.fields("<Q2H2I4Q")
        if (size, disk, starting, local, total, nbytes, position) != (
            44,
            0,
            0,
            count,
            count,
            length,
            start,
        ):
            raise ImportParseError("invalid_zip")
        if stream.take(4) != LOCATOR or stream.fields("<IQI") != (0, offset, 1):
            raise ImportParseError("invalid_zip")
        signature = stream.take(4)
        wide = True
    else:
        wide = False
    if signature != END:
        raise ImportParseError("invalid_zip")
    disk, starting, local, total, nbytes, position, comment = stream.fields("<4H2IH")
    found = (local, total, nbytes, position)
    expected = (count, count, length, start)
    valid = all(
        v == e or (wide and v == sentinel)
        for v, e, sentinel in zip(found, expected, (65535, 65535, MAX32, MAX32), strict=True)
    )
    if disk or starting or not valid:
        raise ImportParseError("invalid_zip")
    stream.take(comment)
    if stream.peek(1):
        raise ImportParseError("invalid_zip")


def zip_contents(
    source: Iterator[bytes], limits: ParseLimits, member: str | None
) -> Iterator[bytes]:
    stream = Stream(source, limits.max_input_bytes)
    budget = Budget(limits)
    entries: dict[str, Entry] = {}
    selected = False
    signature = stream.take(4)
    while signature == LOCAL:
        if len(entries) >= limits.max_entries:
            raise ImportParseError("archive_directory_limit")
        entry, claims, wide = local_header(stream, budget)
        key = entry.name.removesuffix("/")
        if key in entries:
            raise ImportParseError("invalid_zip_entry")
        entries[key] = entry
        take = not entry.name.endswith("/") and (member is None or entry.name == member)
        if take and selected:
            raise ImportParseError("archive_member_required")
        selected |= take
        trailing = bool(entry.flags & 8)
        parts = (
            inflated(stream, entry, budget)
            if entry.method == 8
            else stored(
                stream, entry, budget, None if trailing and not claims[1] else claims[1], wide
            )
        )
        for piece in parts:
            if take:
                yield piece
        if entry.name.endswith("/") and entry.size:
            raise ImportParseError("invalid_zip_entry")
        if trailing:
            descriptor(stream, entry, wide)
            if any(
                stated and stated != actual
                for stated, actual in zip(claims, entry.summary, strict=True)
            ):
                raise ImportParseError("invalid_zip")
        elif claims != entry.summary:
            raise ImportParseError("invalid_zip")
        signature = stream.take(4)
    count = len(entries)
    start = stream.position - 4
    while signature == CENTRAL:
        central_entry(stream, entries, budget)
        signature = stream.take(4)
    if entries:
        raise ImportParseError("invalid_zip")
    directory_end(stream, signature, count, start, stream.position - 4 - start)
    if not selected:
        raise ImportParseError("archive_member_required")
