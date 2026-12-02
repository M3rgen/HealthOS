"""Sequential ZIP interoperability using real standard-library archive writers."""

import io
import warnings
import zipfile
from dataclasses import replace

import pytest

from app.services.providers.plugin_import_limits import CHUNK, ImportParseError, ParseLimits
from app.services.providers.plugin_import_zip import zip_contents

LIMITS = ParseLimits(max_uncompressed_bytes=8 * CHUNK, max_input_bytes=10 * CHUNK, max_ratio=300)


class NonSeekable(io.RawIOBase):
    def __init__(self, *, signed=True):
        self.parts = []
        self.length = 0
        self.signed = signed

    def tell(self):
        return self.length

    def write(self, data):
        chunk = bytes(data)
        if not self.signed and chunk.startswith(b"PK\x07\x08") and len(chunk) in (16, 24):
            chunk = chunk[4:]
        self.parts.append(chunk)
        self.length += len(chunk)
        return len(data)


def archive(entries, *, method, stream=False, signed=True, wide=False):
    output = NonSeekable(signed=signed) if stream else io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=method) as writer:
        for name, payload in entries:
            with writer.open(name, "w", force_zip64=wide) as member:
                member.write(payload)
    return b"".join(output.parts) if stream else output.getvalue()


def chunks(content, length=31):
    return (content[index : index + length] for index in range(0, len(content), length))


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
@pytest.mark.parametrize("wide", [False, True], ids=["zip32", "zip64"])
@pytest.mark.parametrize("layout", ["seekable", "signed", "unsigned"])
def test_exact_member_and_verified_directory_with_small_fragmented_input(method, wide, layout):
    # An ordinary nested ZIP contains local header and directory signatures in its stored body.
    nested = archive([("hello.txt", b"hello")], method=zipfile.ZIP_STORED)
    entries = [("source/", b""), ("source/first.txt", b"first"), ("source/data.zip", nested)]
    content = archive(
        entries, method=method, wide=wide, stream=layout != "seekable", signed=layout != "unsigned"
    )
    assert b"".join(zip_contents(chunks(content, 3), LIMITS, "source/data.zip")) == nested


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_first_data_is_available_before_source_reaches_directory(method):
    body = bytes(range(256)) * 128
    content = archive([("a", body)], method=method, stream=True)
    directory = content.index(b"PK\x01\x02")
    reached_directory = False

    def source():
        nonlocal reached_directory
        yield from chunks(content[:directory], 64)
        reached_directory = True
        yield content[directory:]

    parts = zip_contents(source(), LIMITS, None)
    first = next(parts)
    assert first and not reached_directory
    assert first + b"".join(parts) == body and reached_directory


def test_real_zip64_end_and_local_offsets(monkeypatch):
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 64)
    body = bytes(range(128))
    content = archive(
        [("one", body), ("two", b"end")], method=zipfile.ZIP_STORED, stream=True, wide=True
    )
    assert b"PK\x06\x07" in content
    assert b"".join(zip_contents(chunks(content, 11), LIMITS, "two")) == b"end"


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_integrity_of_ordinary_incomplete_or_damaged_backups(method):
    data = archive([("a", b"normal backup data")], method=method, stream=True)
    directory = data.index(b"PK\x01\x02")
    descriptor = data.index(b"PK\x07\x08")
    for offset in (
        descriptor + 4,
        descriptor + 8,
        descriptor + 12,
        directory + 16,
        directory + 20,
        directory + 24,
    ):
        damaged = bytearray(data)
        damaged[offset] ^= 1
        with pytest.raises(ImportParseError):
            list(zip_contents(chunks(bytes(damaged)), LIMITS, None))
    for content in [data[:-1], data[:directory], data + b"trailing bytes"]:
        with pytest.raises(ImportParseError):
            list(zip_contents(chunks(content), LIMITS, None))


def test_skipped_member_data_and_total_output_are_checked():
    entries = [("chosen", b"ok"), ("another", b"x" * 1024)]
    data = archive(entries, method=zipfile.ZIP_DEFLATED)
    with pytest.raises(ImportParseError, match="decompression_limit"):
        list(zip_contents(chunks(data), replace(LIMITS, max_uncompressed_bytes=1000), "chosen"))
    with pytest.raises(ImportParseError, match="decompression_limit"):
        list(zip_contents(chunks(data), replace(LIMITS, max_ratio=2), "chosen"))
    pos = data.index(b"PK\x03\x04", 4)
    damaged = bytearray(data)
    damaged[pos + 14] ^= 1  # local-header CRC for the skipped member
    with pytest.raises(ImportParseError, match="invalid_zip"):
        list(zip_contents(chunks(bytes(damaged)), LIMITS, "chosen"))


@pytest.mark.parametrize(
    "kind", ["ambiguous", "absent", "duplicate", "relative", "entries", "metadata"]
)
def test_names_and_metadata_budget(kind):
    limits = LIMITS
    rows = [("one", b"1"), ("two", b"2")]
    selected = "one"
    reason = "archive_member_required"
    if kind == "ambiguous":
        selected = None
    elif kind == "absent":
        selected = "missing"
    elif kind in ("duplicate", "relative"):
        rows[1] = ("one" if kind == "duplicate" else "../two", b"2")
        reason = "invalid_zip_entry"
    elif kind == "entries":
        limits = replace(limits, max_entries=1)
        reason = "archive_directory_limit"
    else:
        rows = [("a" * 4096, b"1")]
        limits = replace(limits, max_entries=1)
        reason = "archive_directory_limit"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        data = archive(rows, method=zipfile.ZIP_STORED)
    with pytest.raises(ImportParseError, match=reason):
        list(zip_contents(chunks(data), limits, selected))
