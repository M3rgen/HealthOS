"""Streaming fingerprints and central directories of synthetic Apple exports."""

import hashlib
import io
import struct
import tracemalloc
import zipfile

import pytest
from apple_fixtures import (
    chunked,
    export_zip,
    full_export,
    generated_export,
    streamed_zip,
    streamed_zip_with_routes,
    zip_bytes,
)
from test_apple_export_zip import CHUNK, MEMBER, PEAK_LIMIT, RECORDS, _rechunk

from app.apple import package
from app.apple.export_xml import ExportFormatError
from app.apple.package import PackageReader
from app.apple.upload import ExportUpload


def _upload_summary(data: bytes, chunk_size: int = 64):
    upload = ExportUpload()
    for chunk in chunked(data, chunk_size):
        upload.feed(chunk)
    upload.close()
    summary = upload.package_summary()
    assert summary is not None
    return summary


@pytest.mark.parametrize("kind", ["xml", "zip"])
@pytest.mark.parametrize("chunk_size", [1, 7, 64 * 1024, 1024**2])
def test_digest_covers_every_byte_for_any_chunking(kind, chunk_size):
    xml = full_export()
    data = export_zip(xml) if kind == "zip" else xml
    summary = _upload_summary(data, chunk_size)
    assert summary.format == kind
    assert summary.sha256 == hashlib.sha256(data).hexdigest()
    assert summary.byte_size == len(data)


@pytest.mark.parametrize(
    "options",
    [{}, {"streaming": True}, {"compression": zipfile.ZIP_STORED}],
    ids=["deflate", "data-descriptor", "stored"],
)
def test_members_and_kinds_from_the_central_directory(options):
    stream = io.BytesIO(export_zip(full_export(), **options))
    compression = options.get("compression", zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(stream, "a", compression=compression) as archive:
        archive.writestr("ELECTROCARDIOGRAMS/ecg_2001-02-03.CSV", b"value\n3\n")
        expected = [
            (info.filename, info.compress_size, info.file_size) for info in archive.infolist()
        ]

    summary = _upload_summary(stream.getvalue(), 7)
    assert summary.member_list == "complete"
    assert summary.member_count == 4
    assert [member.kind for member in summary.members] == ["main", "other", "route", "ecg"]
    assert [(m.name, m.compressed_size, m.uncompressed_size) for m in summary.members] == expected
    assert summary.skipped_members == {"route": 1, "ecg": 1, "other": 1}


def test_members_after_the_export_are_listed():
    routes = [(f"workout-routes/route_{index}.GPX", b"<gpx/>") for index in range(3)]
    summary = _upload_summary(zip_bytes([(MEMBER, full_export()), *routes]))
    assert [member.name for member in summary.members] == [MEMBER, *(name for name, _ in routes)]
    assert summary.skipped_members == {"route": 3, "ecg": 0, "other": 0}


def test_directory_entries_are_not_members():
    data = zip_bytes([(MEMBER, full_export()), ("workout-routes/", b"")])
    summary = _upload_summary(data)
    assert summary.member_count == 1
    assert [member.name for member in summary.members] == [MEMBER]
    assert summary.skipped_members == {"route": 0, "ecg": 0, "other": 0}


@pytest.mark.parametrize("zip64_end", [False, True], ids=["entry-sizes", "zip64-end"])
def test_zip64_directory_records_are_read(zip64_end):
    xml = full_export()
    data = b"".join(streamed_zip(MEMBER, [xml]))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        info = archive.getinfo(MEMBER)
    if zip64_end:
        end = len(data) - 22
        _, _, _, _, count, size, offset, _ = struct.unpack_from("<4sHHHHIIH", data, end)
        # A ZIP may be prefixed, so the classic directory offset is relative to the ZIP.
        prefix = b"fixture-prefix"
        zip64 = struct.pack(
            "<4sQHHIIQQQQ", b"PK\x06\x06", 44, 45, 45, 0, 0, count, count, size, offset
        )
        locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, len(prefix) + end, 1)
        legacy = struct.pack(
            "<4sHHHHIIH", b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0
        )
        reader = PackageReader()
        reader.feed(memoryview(prefix + data[:end] + zip64 + locator + legacy))
        reader.close()
        summary = reader.summary("zip", MEMBER)
    else:
        summary = _upload_summary(data)
    assert summary.member_list == "complete"
    assert summary.member_count == 1
    (member,) = summary.members
    assert member.kind == "main"
    assert (member.uncompressed_size, member.compressed_size) == (len(xml), info.compress_size)


def test_capped_list_keeps_counts_and_the_main_member(monkeypatch):
    monkeypatch.setattr(package, "MAX_MEMBERS", 1)
    data = zip_bytes([("route.gpx", b"<gpx/>"), ("fixture.txt", b"notes"), (MEMBER, full_export())])
    summary = _upload_summary(data)
    assert summary.member_list == "capped"
    assert summary.member_count == 3
    assert [(m.position, m.kind) for m in summary.members] == [(0, "route"), (2, "main")]
    assert summary.skipped_members == {"route": 1, "ecg": 0, "other": 1}


def test_directory_beyond_the_window_is_too_large_and_the_digest_stays():
    data = export_zip(full_export())
    reader = PackageReader(max_directory_bytes=128)
    for chunk in chunked(data, 7):
        reader.feed(chunk)
    reader.close()
    reader.close()
    summary = reader.summary("zip", MEMBER)
    assert summary.member_list == "too_large"
    assert summary.member_count is None and summary.members == () and summary.skipped_members == {}
    assert summary.sha256 == hashlib.sha256(data).hexdigest()
    assert summary.byte_size == len(data)
    assert reader.summary("zip", MEMBER) is summary
    assert not reader._tail


@pytest.mark.parametrize("damage", ["truncated-tail", "bad-signature", "count", "fake-eocd"])
def test_damaged_or_missing_directory_is_unreadable_never_an_error(damage):
    data = bytearray(zip_bytes([(MEMBER, full_export())]))
    end = len(data) - 22
    expected = "unreadable"
    if damage == "truncated-tail":
        del data[-1:]
    elif damage == "bad-signature":
        directory = data.index(b"PK\x01\x02")
        data[directory] = 0
    elif damage == "count":
        struct.pack_into("<HH", data, end + 8, 2, 2)
    else:
        comment = b"fixture" + b"PK\x05\x06" + bytes(18) + b"trailing comment"
        struct.pack_into("<H", data, end + 20, len(comment))
        data.extend(comment)
        expected = "complete"
    summary = _upload_summary(bytes(data))
    assert summary.sha256 == hashlib.sha256(data).hexdigest()
    assert summary.member_list == expected
    if expected == "unreadable":
        assert summary.member_count is None
        assert summary.members == () and summary.skipped_members == {}
    else:
        assert summary.member_count == 1 and summary.members[0].name == MEMBER


def test_xml_upload_keeps_no_tail_and_has_no_members():
    upload = ExportUpload()
    xml = full_export()
    upload.feed(xml[:7])
    assert upload.package._tail
    for chunk in chunked(xml[7:], 64):
        upload.feed(chunk)
    assert upload.format == "xml"
    assert not upload.package._tail
    upload.close()
    summary = upload.package_summary()
    assert summary is not None
    assert summary.member_list == "none"
    assert summary.member_count is None and summary.members == () and summary.skipped_members == {}


def test_no_summary_before_the_whole_upload_was_read():
    upload = ExportUpload()
    upload.feed(export_zip(full_export()))
    assert upload.package_summary() is None
    with pytest.raises(ValueError, match="not closed"):
        upload.package.summary("zip", MEMBER)
    upload.close()
    assert upload.package_summary() is not None

    upload = ExportUpload()
    data = zip_bytes([("fixture.txt", b"notes")])
    upload.feed(data)
    with pytest.raises(ExportFormatError, match="no Apple Health"):
        upload.close()
    summary = upload.package_summary()
    assert summary is not None and summary.sha256 == hashlib.sha256(data).hexdigest()


def test_names_are_cleaned_and_cut():
    data = zip_bytes([(MEMBER, full_export()), ("\t\n", b""), ("\x01" + "ç" * 2000, b"")])
    summary = _upload_summary(data)
    assert [member.name for member in summary.members] == [MEMBER, "(unnamed)", "ç" * 1024]


def _assert_unreadable(summary):
    assert summary.member_list == "unreadable"
    assert summary.member_count is None
    assert summary.members == () and summary.skipped_members == {}


@pytest.mark.parametrize("size_field", ["uncompressed", "compressed"])
@pytest.mark.parametrize("size", [2**63 - 1, 2**63])
def test_zip64_member_sizes_fit_a_signed_64_bit_integer(size_field, size):
    header, *body, directory, end = streamed_zip(MEMBER, [full_export()])
    directory = bytearray(directory)
    extra = 46 + len(MEMBER)
    struct.pack_into("<Q", directory, extra + (4 if size_field == "uncompressed" else 12), size)
    summary = _upload_summary(b"".join([header, *body, directory, end]))
    if size == 2**63:
        _assert_unreadable(summary)
    else:
        assert summary.member_list == "complete"
        (member,) = summary.members
        assert getattr(member, f"{size_field}_size") == size


def test_one_byte_chunks_keep_the_tail_in_bounded_memory(capsys):
    window = 1024**2
    data = bytes(range(256)) * (window // 256)
    reader = PackageReader(max_directory_bytes=window)
    tracemalloc.start()
    try:
        for value in data:
            # A fresh bytes object each time, as with separate reads from an upload.
            reader.feed(value.to_bytes(1, "little"))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    with capsys.disabled():
        print(f"One-byte Apple chunks peak: {peak:,} bytes ({peak / 1024**2:.2f} MiB)")
    assert peak < 8 * 1024**2
    assert len(reader._tail) <= 64
    reader.close()
    assert reader._sha256 == hashlib.sha256(data).hexdigest()
    assert reader._take_tail() == data


def test_chunk_larger_than_window_keeps_only_its_suffix():
    window = 256
    reader = PackageReader(max_directory_bytes=window)
    oversized = bytes(range(256)) * 2 + b"fixture-end"
    reader.feed(b"fixture-prefix")
    reader.feed(oversized)
    assert list(reader._tail) == [oversized[-window:]]

    suffix = bytes(range(64))
    for value in suffix:
        reader.feed(bytes([value]))
    assert len(reader._tail) == 1
    reader.close()
    assert reader._sha256 == hashlib.sha256(b"fixture-prefix" + oversized + suffix).hexdigest()
    assert reader._take_tail() == (oversized + suffix)[-window:]


def test_mutable_chunks_are_copied_before_retention():
    reader = PackageReader(max_directory_bytes=32)
    buffer = bytearray(b"original")
    reader.feed(buffer)
    buffer[:] = b"snapshot"
    reader.feed(memoryview(buffer))
    buffer[:] = b"replaced"
    reader.close()
    want = b"originalsnapshot"
    assert reader._sha256 == hashlib.sha256(want).hexdigest()
    assert reader._take_tail() == want


def test_only_first_entry_matching_the_selected_member_is_main():
    with pytest.warns(UserWarning, match="Duplicate name"):
        data = zip_bytes([(MEMBER, full_export()), (MEMBER, b"unused")])
    summary = _upload_summary(data)
    assert [member.kind for member in summary.members] == ["main", "other"]
    assert summary.skipped_members == {"route": 0, "ecg": 0, "other": 1}


def test_tail_shorter_than_directory_end_is_not_parsed(monkeypatch):
    def unexpected_parse(*_):
        pytest.fail("an incomplete directory end reached the parser")

    monkeypatch.setattr(package, "_directory_end", unexpected_parse)
    reader = PackageReader()
    reader.feed(b"PK\x03\x04PK\x05\x06" + bytes(13))
    reader.close()
    _assert_unreadable(reader.summary("zip", MEMBER))


def test_directory_with_more_entries_than_declared_is_unreadable():
    data = bytearray(zip_bytes([(MEMBER, full_export()), ("fixture.txt", b"notes")]))
    end = len(data) - 22
    # Keep the actual directory size and both entries, but declare only one entry.
    struct.pack_into("<HH", data, end + 8, 1, 1)
    _assert_unreadable(_upload_summary(bytes(data)))


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "outside-window"])
def test_zip64_locator_without_an_available_end_record_is_unreadable(missing):
    data = zip_bytes([(MEMBER, full_export())])
    end = len(data) - 22
    _, _, _, _, count, size, offset, _ = struct.unpack_from("<4sHHHHIIH", data, end)
    zip64 = struct.pack("<4sQHHIIQQQQ", b"PK\x06\x06", 44, 45, 45, 0, 0, count, count, size, offset)
    locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, end, 1)
    legacy = struct.pack(
        "<4sHHHHIIH", b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0
    )
    if missing:
        reader = PackageReader()
        reader.feed(data[:end] + locator + legacy)
    else:
        reader = PackageReader(max_directory_bytes=len(locator + legacy))
        reader.feed(data[:end] + zip64 + locator + legacy)
    reader.close()
    _assert_unreadable(reader.summary("zip", MEMBER))


def test_zip64_extra_field_shorter_than_required_sizes_is_unreadable():
    header, *body, directory, end = streamed_zip(MEMBER, [full_export()])
    directory = bytearray(directory)
    # The ZIP64 field declares one 8-byte value, but both size fields need one.
    struct.pack_into("<H", directory, 46 + len(MEMBER) + 2, 8)
    _assert_unreadable(_upload_summary(b"".join([header, *body, directory, end])))


@pytest.mark.timeout(300)
def test_large_archive_with_many_members_streams_in_bounded_memory(capsys):
    source = streamed_zip_with_routes(MEMBER, generated_export(RECORDS), 12_000)
    upload = ExportUpload()
    seen = 0
    tracemalloc.start()
    try:
        for chunk in _rechunk(source, CHUNK):
            for batch in upload.iter_feed(chunk):
                seen += len(batch)
        for batch in upload.iter_close():
            seen += len(batch)
        summary = upload.package_summary()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    with capsys.disabled():
        print(f"Large Apple archive peak: {peak:,} bytes ({peak / 1024**2:.2f} MiB)")
    assert seen == RECORDS
    assert upload.xml_bytes > 45_000_000
    assert peak < PEAK_LIMIT
    assert summary is not None
    assert summary.member_list == "capped"
    assert summary.member_count == 12_001
    assert len(summary.members) == 10_000
    assert summary.skipped_members == {"route": 12_000, "ecg": 0, "other": 0}
