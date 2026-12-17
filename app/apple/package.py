"""Fingerprint an Apple upload and read its ZIP directory from a bounded tail."""

from __future__ import annotations

import hashlib
import struct
from collections import deque
from dataclasses import dataclass
from itertools import chain, islice

from .export_xml import ExportFormatError

MAIN, ROUTE, ECG, OTHER = "main", "route", "ecg", "other"
MEMBER_KINDS = (MAIN, ROUTE, ECG, OTHER)
SKIPPED_KINDS = (ROUTE, ECG, OTHER)
COMPLETE, CAPPED, TOO_LARGE, UNREADABLE, NONE = (
    "complete",
    "capped",
    "too_large",
    "unreadable",
    "none",
)
MAX_DIRECTORY_BYTES = 4 * 1024**2
MAX_MEMBERS = 10_000
MAX_NAME_CHARS = 1024
MAX_MEMBER_SIZE = 2**63 - 1
_MAX_TAIL_PIECES = 64

_END = struct.Struct("<4sHHHHIIH")
_ZIP64_LOCATOR = struct.Struct("<4sIQI")
_ZIP64_END = struct.Struct("<4sQHHIIQQQQ")
_ENTRY = struct.Struct("<4sHHHHHHIIIHHHHHII")
_END_SIGNATURE = b"PK\x05\x06"
_UINT16_MAX = 0xFFFF
_UINT32_MAX = 0xFFFFFFFF


@dataclass(frozen=True, slots=True)
class Member:
    position: int
    name: str
    kind: str
    compressed_size: int
    uncompressed_size: int


@dataclass(frozen=True, slots=True)
class PackageSummary:
    sha256: str
    byte_size: int
    format: str
    member_list: str
    member_count: int | None
    members: tuple[Member, ...]
    skipped_members: dict[str, int]


def member_kind(name: str, main_name: str | None) -> str:
    if name == main_name:
        return MAIN
    *folders, basename = name.casefold().split("/")
    if basename.endswith(".gpx"):
        return ROUTE
    if basename.endswith(".csv") and "electrocardiograms" in folders:
        return ECG
    return OTHER


def clean_name(name: str) -> str:
    printable = (char for char in name if char.isprintable())
    return "".join(islice(printable, MAX_NAME_CHARS)) or "(unnamed)"


def _end_position(tail: bytes) -> int:
    first = max(0, len(tail) - _END.size - _UINT16_MAX)
    stop = len(tail) - _END.size + len(_END_SIGNATURE)
    while (position := tail.rfind(_END_SIGNATURE, first, stop)) >= 0:
        comment_length = _END.unpack_from(tail, position)[-1]
        if position + _END.size + comment_length == len(tail):
            return position
        stop = position + len(_END_SIGNATURE) - 1
    raise ValueError("missing ZIP directory end")


def _zip64_end(tail: bytes, tail_start: int, end: int) -> tuple[int, int, int]:
    locator = end - _ZIP64_LOCATOR.size
    if locator < 0:
        raise ValueError("missing zip64 locator")
    signature, disk, absolute_position, disks = _ZIP64_LOCATOR.unpack_from(tail, locator)
    position = absolute_position - tail_start
    if signature != b"PK\x06\x07" or disk != 0 or disks != 1:
        raise ValueError("invalid zip64 locator")
    if position < 0 or position + _ZIP64_END.size > locator:
        raise ValueError("invalid zip64 end position")
    signature, length, _, _, disk, directory_disk, disk_count, count, size, _ = (
        _ZIP64_END.unpack_from(tail, position)
    )
    if signature != b"PK\x06\x06" or position + 12 + length != locator:
        raise ValueError("invalid zip64 end")
    if disk != 0 or directory_disk != 0 or disk_count != count:
        raise ValueError("split ZIP directory")
    return position, count, size


def _directory_end(tail: bytes, tail_start: int) -> tuple[int, int, int]:
    position = _end_position(tail)
    _, disk, directory_disk, disk_count, count, size, offset, _ = _END.unpack_from(tail, position)
    if disk != 0 or directory_disk != 0:
        raise ValueError("split ZIP directory")
    if _UINT16_MAX in (disk_count, count) or _UINT32_MAX in (size, offset):
        return _zip64_end(tail, tail_start, position)
    if disk_count != count:
        raise ValueError("inconsistent ZIP entry count")
    return position, count, size


def _zip64_sizes(extra: bytes, usize: int, csize: int) -> tuple[int, int]:
    offset = 0
    while offset + 4 <= len(extra):
        tag, length = struct.unpack_from("<HH", extra, offset)
        end = offset + 4 + length
        if end > len(extra):
            break
        if tag == 0x0001:
            body = extra[offset + 4 : end]
            position = 0
            if usize == _UINT32_MAX:
                (usize,) = struct.unpack_from("<Q", body)
                position += 8
            if csize == _UINT32_MAX:
                (csize,) = struct.unpack_from("<Q", body, position)
            return usize, csize
        offset = end
    raise ExportFormatError("missing zip64 sizes")


def _read_entry(tail: bytes, start: int, end: int) -> tuple[int, str, int, int]:
    if start + _ENTRY.size > end:
        raise ValueError("truncated ZIP directory entry")
    (
        signature,
        _,
        _,
        flags,
        _,
        _,
        _,
        _,
        csize,
        usize,
        name_length,
        extra_length,
        comment_length,
        disk,
        _,
        _,
        _,
    ) = _ENTRY.unpack_from(tail, start)
    name_start = start + _ENTRY.size
    extra_start = name_start + name_length
    extra_end = extra_start + extra_length
    next_entry = extra_end + comment_length
    if signature != b"PK\x01\x02" or next_entry > end or disk not in (0, _UINT16_MAX):
        raise ValueError("invalid ZIP directory entry")
    encoding = "utf-8" if flags & 0x800 else "cp437"
    name = tail[name_start:extra_start].decode(encoding, errors="replace")
    if _UINT32_MAX in (usize, csize):
        usize, csize = _zip64_sizes(tail[extra_start:extra_end], usize, csize)
    if max(usize, csize) > MAX_MEMBER_SIZE:
        raise ValueError("ZIP member size out of range")
    return next_entry, name, csize, usize


def _read_members(
    tail: bytes, start: int, end: int, count: int, main_name: str | None, max_members: int
) -> tuple[int, tuple[Member, ...], dict[str, int]]:
    skipped: dict[str, int] = dict.fromkeys(SKIPPED_KINDS, 0)
    members: list[Member] = []
    position = 0
    main_listed = False
    for _ in range(count):
        start, name, csize, usize = _read_entry(tail, start, end)
        if name.endswith("/"):
            continue
        kind = OTHER if main_listed and name == main_name else member_kind(name, main_name)
        if kind != MAIN:
            skipped[kind] += 1
        if position < max_members or kind == MAIN:
            members.append(Member(position, clean_name(name), kind, csize, usize))
        main_listed |= kind == MAIN
        position += 1
    if start != end:
        raise ValueError("inconsistent ZIP directory length")
    return position, tuple(members), skipped


class PackageReader:
    def __init__(self, max_directory_bytes: int = MAX_DIRECTORY_BYTES) -> None:
        self.byte_size = 0
        self._hash = hashlib.sha256()
        self._sha256: str | None = None
        self._max_directory_bytes = max_directory_bytes
        self._tail: deque[bytes] = deque()
        self._tail_size = 0
        self._summary: PackageSummary | None = None

    def feed(self, chunk: bytes | bytearray | memoryview) -> None:
        if self.closed:
            raise ExportFormatError("package reader is already closed")
        if not isinstance(chunk, bytes):
            chunk = bytes(chunk)
        self._hash.update(chunk)
        self.byte_size += len(chunk)
        limit = self._max_directory_bytes
        if limit <= 0 or not chunk:
            return
        if len(chunk) > limit:
            chunk = chunk[-limit:]
        size = len(chunk)
        # Evict before appending so only the first block can extend beyond the window.
        while self._tail and self._tail_size + size - len(self._tail[0]) >= limit:
            self._tail_size -= len(self._tail.popleft())
        self._tail.append(chunk)
        self._tail_size += size
        if len(self._tail) > _MAX_TAIL_PIECES:
            tail = self._join_tail()
            self._tail.clear()
            self._tail.append(tail)
            self._tail_size = len(tail)

    def drop_tail(self) -> None:
        self._tail.clear()
        self._tail_size = 0
        self._max_directory_bytes = 0

    def close(self) -> None:
        if self._sha256 is None:
            self._sha256 = self._hash.hexdigest()

    @property
    def closed(self) -> bool:
        return self._sha256 is not None

    def _join_tail(self) -> bytes:
        excess = max(0, self._tail_size - self._max_directory_bytes)
        first = memoryview(self._tail[0])[excess:]
        return b"".join(chain((first,), islice(self._tail, 1, None)))

    def _take_tail(self) -> bytes:
        if not self._tail:
            return b""
        tail = self._join_tail()
        self.drop_tail()
        return tail

    def _zip_summary(self, sha256: str, main_name: str | None, max_members: int) -> PackageSummary:
        tail = self._take_tail()
        if len(tail) < _END.size:
            return PackageSummary(sha256, self.byte_size, "zip", UNREADABLE, None, (), {})
        tail_start = self.byte_size - len(tail)
        try:
            end, count, size = _directory_end(tail, tail_start)
            start = end - size
            if start + tail_start < 0 or count * _ENTRY.size > size or (count == 0 and size != 0):
                raise ValueError("inconsistent ZIP directory size")
            if start < 0:
                return PackageSummary(sha256, self.byte_size, "zip", TOO_LARGE, None, (), {})
            total, members, skipped = _read_members(tail, start, end, count, main_name, max_members)
        except (struct.error, ValueError, ExportFormatError, UnicodeError):
            return PackageSummary(sha256, self.byte_size, "zip", UNREADABLE, None, (), {})
        state = CAPPED if total > max_members else COMPLETE
        return PackageSummary(sha256, self.byte_size, "zip", state, total, members, skipped)

    def summary(
        self, format: str, main_name: str | None, max_members: int = MAX_MEMBERS
    ) -> PackageSummary:
        sha256 = self._sha256
        if sha256 is None:
            raise ValueError("package reader is not closed")
        if self._summary is None:
            if format == "xml":
                self.drop_tail()
                self._summary = PackageSummary(sha256, self.byte_size, format, NONE, None, (), {})
            else:
                self._summary = self._zip_summary(sha256, main_name, min(max_members, MAX_MEMBERS))
        return self._summary
