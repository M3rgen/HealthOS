"""Damaged ZIP structure: extra fields, names, compressed data and directory records."""

import io
import struct
import zipfile

import pytest

from app.services.providers import plugin_import_zip as zips
from app.services.providers.plugin_import_limits import CHUNK, ImportParseError, ParseLimits

LIMITS = ParseLimits(max_uncompressed_bytes=8 * CHUNK, max_input_bytes=10 * CHUNK, max_ratio=300)


def _zip(entries, *, method=zipfile.ZIP_STORED):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=method) as writer:
        for name, payload in entries:
            writer.writestr(name, payload)
    return output.getvalue()


class _Unseekable(io.RawIOBase):
    def __init__(self):
        self.parts = []

    def tell(self):
        return sum(map(len, self.parts))

    def write(self, data):
        self.parts.append(bytes(data))
        return len(data)


def _streamed(entries, *, wide=False):
    output = _Unseekable()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as writer:
        for name, payload in entries:
            with writer.open(name, "w", force_zip64=wide) as member:
                member.write(payload)
    return b"".join(output.parts)


def _read(content, member=None, limits=LIMITS):
    return b"".join(zips.zip_contents(iter([content]), limits, member))


def _patched(content, offset, fmt, value):
    damaged = bytearray(content)
    struct.pack_into(fmt, damaged, offset, value)
    return bytes(damaged)


def test_ordinary_archive_reads_its_only_member():
    assert _read(_zip([("a.txt", b"hello")])) == b"hello"


def test_non_byte_source_blocks_are_refused():
    with pytest.raises(ImportParseError, match="invalid_import_stream"):
        list(zips.zip_contents(iter(["PK"]), LIMITS, None))


def test_input_beyond_the_upload_limit_is_refused():
    content = _zip([("a.txt", b"x" * 200)])
    limits = ParseLimits(max_uncompressed_bytes=1024, max_input_bytes=100)
    with pytest.raises(ImportParseError, match="upload_limit"):
        _read(content, limits=limits)


# ZIP64 extra fields.


def test_extended_values_replace_only_placeholders_in_order():
    extra = struct.pack("<HH", 9, 2) + b"zz" + struct.pack("<HHQQ", 1, 16, 70_000, 80_000)
    assert zips.extended(extra, (5, zips.MAX32, zips.MAX32)) == (5, 70_000, 80_000)
    assert zips.extended(b"", (1, 2)) == (1, 2)


@pytest.mark.parametrize(
    ("extra", "values"),
    [
        (b"\x01\x00", (1,)),
        (struct.pack("<HH", 1, 8) + b"\x00" * 4, (1,)),
        (struct.pack("<HHQ", 1, 8, 1) * 2, (1,)),
        (b"", (zips.MAX32,)),
        (struct.pack("<HHQ", 1, 8, 1), (zips.MAX32, zips.MAX32)),
    ],
    ids=["short-header", "overlong", "duplicate", "missing", "too-few"],
)
def test_malformed_zip64_extra_fields_are_refused(extra, values):
    with pytest.raises(ImportParseError, match="invalid_zip"):
        zips.extended(extra, values)


# Entry names and headers.


def test_utf8_flagged_names_must_decode():
    assert zips.entry_name("caf\u00e9".encode(), 0x800) == "caf\u00e9"
    assert zips.entry_name(b"caf\x82", 0) == "caf\u00e9"
    with pytest.raises(ImportParseError, match="invalid_zip_entry"):
        zips.entry_name(b"caf\xff", 0x800)


@pytest.mark.parametrize("name", ["a\\b", "C:/x", "a//b", "./a", "a/../b", "a\x00"])
def test_unsafe_entry_names_are_refused(name):
    with pytest.raises(ImportParseError, match="invalid_zip_entry"):
        zips.entry_name(name.encode(), 0x800)


def test_unsupported_compression_method_is_refused():
    content = _patched(_zip([("a.txt", b"hello")]), 8, "<H", 12)
    with pytest.raises(ImportParseError, match="invalid_zip_entry"):
        _read(content)


def test_unknown_general_purpose_flags_are_refused():
    content = _patched(_zip([("a.txt", b"hello")]), 6, "<H", 0x0001)
    with pytest.raises(ImportParseError, match="invalid_zip_entry"):
        _read(content)


def test_directory_entry_with_data_is_refused():
    content = _zip([("folder/", b"data"), ("a.txt", b"x")])
    with pytest.raises(ImportParseError, match="invalid_zip_entry"):
        _read(content, "a.txt")


# Compressed data.


def test_truncated_deflate_data_is_refused():
    content = _zip([("a.txt", bytes(range(256)) * 64)], method=zipfile.ZIP_DEFLATED)
    start = 30 + len("a.txt")
    with pytest.raises(ImportParseError, match="invalid_zip"):
        _read(content[: start + 20])


def test_corrupt_deflate_data_is_refused():
    content = bytearray(_zip([("a.txt", b"hello " * 50)], method=zipfile.ZIP_DEFLATED))
    start = 30 + len("a.txt")
    content[start] = 0xFF  # reserved block type 3
    with pytest.raises(ImportParseError, match="invalid_zip"):
        _read(bytes(content))


def test_descriptor_entry_with_wrong_stated_crc_is_refused():
    content = _streamed([("a.txt", b"hello")])
    flags = struct.unpack_from("<H", content, 6)[0]
    assert flags & 8
    with pytest.raises(ImportParseError, match="invalid_zip"):
        _read(_patched(content, 14, "<I", 0x12345678))


# The central directory and its end records.


def _end_offset(content):
    return content.rindex(zips.END)


def test_local_entry_missing_from_the_directory_is_refused():
    content = _zip([("a.txt", b"hello")])
    start = content.index(zips.CENTRAL)
    end = zips.END + struct.pack("<4H2IH", 0, 0, 0, 0, 0, start, 0)
    with pytest.raises(ImportParseError, match="invalid_zip"):
        _read(content[:start] + end)


def test_unknown_record_after_the_directory_is_refused():
    content = _zip([("a.txt", b"hello")])
    with pytest.raises(ImportParseError, match="invalid_zip"):
        _read(_patched(content, _end_offset(content), "<I", 0x09094B50))


def test_end_record_on_another_disk_is_refused():
    content = _zip([("a.txt", b"hello")])
    with pytest.raises(ImportParseError, match="invalid_zip"):
        _read(_patched(content, _end_offset(content) + 4, "<H", 1))


def test_end_record_comment_is_skipped():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as writer:
        writer.writestr("a.txt", b"hello")
        writer.comment = b"synthetic comment"
    assert _read(output.getvalue()) == b"hello"


@pytest.fixture
def zip64(monkeypatch):
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 64)
    content = _streamed([("one", bytes(range(128))), ("two", b"end")], wide=True)
    assert zips.END64 in content
    return content


def test_real_zip64_archive_reads_its_member(zip64):
    assert _read(zip64, "two") == b"end"


def test_zip64_end_record_with_a_wrong_size_is_refused(zip64):
    offset = zip64.rindex(zips.END64)
    with pytest.raises(ImportParseError, match="invalid_zip"):
        _read(_patched(zip64, offset + 4, "<Q", 45), "two")


def test_zip64_locator_pointing_elsewhere_is_refused(zip64):
    offset = zip64.rindex(zips.LOCATOR)
    with pytest.raises(ImportParseError, match="invalid_zip"):
        _read(_patched(zip64, offset + 8, "<Q", 1), "two")
