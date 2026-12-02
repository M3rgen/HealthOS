"""export.zip streaming, format detection, the shared import pipeline and a
constant-memory run over a generated ~50 MB export.

Archives are built in memory with ``zipfile`` (or generated on the fly) from synthetic
documents (tests/apple_fixtures.py).
"""

from __future__ import annotations

import struct
import tracemalloc
import zipfile
import zlib

import pytest
from apple_fixtures import (
    chunked,
    export_xml,
    export_zip,
    full_export,
    generated_export,
    record,
    streamed_zip,
    zip_bytes,
)

from app.apple.export_xml import ExportFormatError
from app.apple.export_zip import (
    DATA_DESCRIPTOR,
    DEFAULT_MAX_OUTPUT,
    MAX_RATIO,
    RATIO_GRACE,
    ExportTooLarge,
    OutputGuard,
    ZipExportReader,
)
from app.apple.records import QUANTITY
from app.apple.upload import ExportUpload, detect_format

MEMBER = "apple_health_export/export.xml"
CDA = b'<?xml version="1.0"?><ClinicalDocument/>'


def unzip(data: bytes, size: int = 7, **options) -> tuple[bytes, ZipExportReader]:
    reader = ZipExportReader(**options)
    out = b"".join(reader.feed(chunk) for chunk in chunked(data, size)) + reader.close()
    return out, reader


@pytest.mark.parametrize("size", [1, 7, 1000, 1 << 20])
@pytest.mark.parametrize(
    "options",
    [{}, {"streaming": True}, {"compression": zipfile.ZIP_STORED}],
    ids=["deflate", "data-descriptor", "stored"],
)
def test_the_export_member_is_found_and_decompressed(options, size):
    xml = full_export()
    out, reader = unzip(export_zip(xml, **options), size)
    assert out == xml
    assert reader.member_name == MEMBER


@pytest.mark.parametrize(
    "name", ["apple_health_export/exportar.xml", "apple_health_export/Dışa aktarılan.xml"]
)
def test_a_localized_member_name_is_recognised_by_content(name):
    xml = full_export()
    out, reader = unzip(export_zip(xml, name=name))
    assert out == xml and reader.member_name == name


def test_cda_and_other_xml_entries_before_the_export_are_passed_over():
    xml = full_export()
    data = zip_bytes(
        [
            ("apple_health_export/export_cda.xml", b"<HealthData>not this</HealthData>"),
            ("apple_health_export/notes.xml", b'<?xml version="1.0"?><Other/>' + b" " * 70000),
            ("apple_health_export/workout-routes/route_1.gpx", b"<gpx/>" * 1000),
            ("apple_health_export/electrocardiograms/ecg_1.csv", b"Name,Test\n" * 100),
            ("apple_health_export/", b""),
            (MEMBER, xml),
            ("apple_health_export/export2.xml", export_xml(record(value="9"))),
        ]
    )
    for size in (5, 4096):
        out, reader = unzip(data, size)
        assert out == xml and reader.member_name == MEMBER


def test_streaming_zip64_descriptors_are_read():
    xml = full_export()
    data = b"".join(streamed_zip(MEMBER, chunked(xml, 100)))
    out, reader = unzip(data, 3)
    assert out == xml and reader.member_name == MEMBER


def test_a_zip_without_an_export_is_refused():
    data = zip_bytes([("apple_health_export/export_cda.xml", CDA), ("readme.txt", b"hi")])
    with pytest.raises(ExportFormatError, match="no Apple Health export.xml in the zip"):
        unzip(data)


def test_a_truncated_zip_is_refused():
    data = export_zip(full_export())
    with pytest.raises(ExportFormatError, match="truncated"):
        unzip(data[: len(data) // 3])
    head = data.index(MEMBER.encode())
    with pytest.raises(ExportFormatError, match="truncated|header"):
        unzip(data[:head])


def test_encrypted_entries_are_refused():
    data = bytearray(zip_bytes([(MEMBER, full_export())]))
    flags = struct.unpack_from("<H", data, 6)[0]
    struct.pack_into("<H", data, 6, flags | 0x01)
    with pytest.raises(ExportFormatError, match="encrypted"):
        unzip(bytes(data))


def test_stored_with_data_descriptor_and_unknown_methods_are_refused():
    data = bytearray(zip_bytes([(MEMBER, full_export())], compression=zipfile.ZIP_STORED))
    struct.pack_into("<H", data, 6, 0x08)
    with pytest.raises(ExportFormatError, match="data descriptor"):
        unzip(bytes(data))
    data = bytearray(zip_bytes([(MEMBER, full_export())], compression=zipfile.ZIP_STORED))
    struct.pack_into("<H", data, 8, 12)  # bzip2
    with pytest.raises(ExportFormatError, match="method 12"):
        unzip(bytes(data))


def test_a_damaged_member_fails_its_crc_or_inflate():
    data = bytearray(zip_bytes([(MEMBER, full_export())], compression=zipfile.ZIP_STORED))
    at = data.index(b"HKQuantityTypeIdentifierStepCount")
    data[at] ^= 0x01
    with pytest.raises(ExportFormatError, match="CRC"):
        unzip(bytes(data))


def test_a_damaged_zip64_descriptor_fails_its_crc():
    data = bytearray(b"".join(streamed_zip(MEMBER, [full_export()])))
    crc_offset = data.index(DATA_DESCRIPTOR) + len(DATA_DESCRIPTOR)
    data[crc_offset] ^= 0x01
    with pytest.raises(ExportFormatError, match="CRC"):
        unzip(bytes(data))


@pytest.mark.parametrize(
    "route_data, limit",
    [(b"plain fixture data" * 150, 1024), (b"synthetic route " * (1 << 18), 1 << 20)],
    ids=["small", "large"],
)
def test_decompressed_output_is_limited(route_data, limit):
    data = zip_bytes([(MEMBER, export_xml(*(record(value=str(n)) for n in range(50))))])
    with pytest.raises(ExportFormatError, match="more than 4096 bytes"):
        unzip(data, max_output=4096)
    entries = [("apple_health_export/workout-routes/route.gpx", route_data)]
    # An entry that cannot be the export and states its size is skipped unread...
    with pytest.raises(ExportFormatError, match="no Apple Health"):
        unzip(zip_bytes(entries), 1000, max_output=limit)
    # ...one with a data descriptor has to be inflated to find its end: limited too.
    with pytest.raises(ExportFormatError, match="more than"):
        unzip(zip_bytes(entries, streaming=True), 1000, max_output=limit)


def test_not_a_zip():
    with pytest.raises(ExportFormatError, match="not a zip"):
        unzip(b"PK\x03\x05" + b"\0" * 40)


@pytest.mark.parametrize("first_chunk_size", [None, 2000])
def test_iter_feed_bounds_each_output_piece(first_chunk_size):
    xml = b"".join(generated_export(4000))
    data = zip_bytes([(MEMBER, xml)])
    reader = ZipExportReader()
    chunks = (
        (data,) if first_chunk_size is None else (data[:first_chunk_size], data[first_chunk_size:])
    )
    pieces = [piece for chunk in chunks for piece in reader.iter_feed(chunk)]
    pieces.extend(reader.iter_close())
    assert b"".join(pieces) == xml
    assert max(len(piece) for piece in pieces) <= 256 * 1024


# -- detection and the upload pipeline ------------------------------------------------------


@pytest.mark.parametrize(
    "head, expected",
    [
        (b"PK\x03\x04rest", "zip"),
        (b'<?xml version="1.0"?>', "xml"),
        (b"\xef\xbb\xbf\n  <?xml", "xml"),
        (b"<HealthData locale", "xml"),
        (b"<!DOCTYPE HealthData", "xml"),
        (b"PK\x05\x06", None),
        (b"%PDF-1.7", None),
        (b"", None),
    ],
)
def test_detect_format(head, expected):
    assert detect_format(head) == expected


def upload(data: bytes, size: int) -> tuple[ExportUpload, list]:
    target = ExportUpload()
    records = []
    for chunk in chunked(data, size):
        records += target.feed(chunk)
    records += target.close()
    return target, records


@pytest.mark.parametrize("size", [1, 50, 1 << 20])
@pytest.mark.parametrize("kind", ["zip", "xml"])
def test_upload_gives_the_same_records_from_a_zip_or_the_xml(kind, size):
    xml = full_export()
    data = export_zip(xml) if kind == "zip" else xml
    target, records = upload(data, size)
    _, direct = upload(xml, 1 << 20)
    assert records == direct and len(records) == 10
    assert target.format == kind
    assert target.member_name == (MEMBER if kind == "zip" else None)
    assert target.bytes_in == len(data) and target.xml_bytes == len(xml)
    assert target.export_date is not None and target.locale == "en_US"
    assert target.counts[QUANTITY] == 5 and target.skipped["Me"] == 1


def test_a_tiny_xml_upload_is_detected_at_close():
    with pytest.raises(ExportFormatError, match="empty|line"):
        upload(b"<?xml ?>", 1)
    target, records = upload(b"<HealthData/>", 2)
    assert records == [] and target.format == "xml"


@pytest.mark.parametrize(
    "data", [b"%PDF-1.7\n" + b"x" * 100, b"", b"   ", b"PK\x05\x06" + b"\0" * 18]
)
def test_upload_of_something_else_is_refused(data):
    with pytest.raises(ExportFormatError, match=r"not an Apple Health export \(.zip or .xml\)"):
        upload(data, 10)


def test_upload_errors_from_the_parser_and_the_zip_surface():
    with pytest.raises(ExportFormatError, match="root element"):
        upload(export_zip(b'<?xml version="1.0"?><HealthDataX/>'), 64)
    with pytest.raises(ExportFormatError, match="no Apple Health"):
        upload(zip_bytes([("a.txt", b"x")]), 64)


# -- constant memory ------------------------------------------------------------------------

# ~49 MB of export.xml (about 376 bytes per record).
RECORDS = 130_000
CHUNK = 1 << 20
PEAK_LIMIT = 32 * 1024 * 1024


def _rechunk(chunks, size):
    buffer = bytearray()
    for chunk in chunks:
        buffer += chunk
        while len(buffer) >= size:
            yield bytes(buffer[:size])
            del buffer[:size]
    if buffer:
        yield bytes(buffer)


# tracemalloc makes the 50 MB pass several times slower; on a slow shared runner it crossed the
# default 60 s. The claim is the memory peak, not the duration.
@pytest.mark.timeout(300)
@pytest.mark.parametrize("kind", ["xml", "zip"])
def test_a_50_mb_export_streams_in_constant_memory(kind, record_property):
    source = generated_export(RECORDS)
    if kind == "zip":
        source = streamed_zip(MEMBER, source)
    target = ExportUpload()
    seen = 0
    tracemalloc.start()
    try:
        for chunk in _rechunk(source, CHUNK):
            for batch in target.iter_feed(chunk):
                seen += len(batch)  # records discarded, as the importer writes and drops them
        for batch in target.iter_close():
            seen += len(batch)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert seen == RECORDS == target.counts[QUANTITY]
    assert target.xml_bytes > 45_000_000
    assert peak < PEAK_LIMIT, f"peak {peak / 1e6:.1f} MB"
    record_property("records", seen)
    record_property("xml_bytes", target.xml_bytes)
    record_property("peak_bytes", peak)


def test_zlib_raw_stream_matches_the_generator():
    # The on-the-fly zip writer itself: zipfile reads what it produces.
    xml = b"".join(generated_export(300))
    data = b"".join(streamed_zip(MEMBER, chunked(xml, 1000)))
    import io

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.read(MEMBER) == xml
        assert archive.getinfo(MEMBER).CRC == zlib.crc32(xml)


def test_ratio_and_grace_are_measured_against_the_same_compressed_count():
    assert DEFAULT_MAX_OUTPUT == 16 * 1024**3
    assert RATIO_GRACE == 64 * 1024**2 and MAX_RATIO == 100
    guard = OutputGuard(max_output=2000, max_ratio=2, grace=1000)
    guard.add(1000, 1)  # At the grace boundary the ratio is still ignored.
    guard.add(10, 505)  # Equality at 2:1 is allowed.
    with pytest.raises(ExportTooLarge) as error:
        guard.add(1, 505)
    assert (error.value.reason, error.value.limit) == ("ratio", 2)


def test_zip_reader_checks_the_decompressed_output_limit():
    with pytest.raises(ExportTooLarge) as error:
        unzip(export_zip(full_export()), max_output=200)
    assert (error.value.reason, error.value.limit) == ("output", 200)


def test_ratio_limit_applies_to_the_streaming_reader_after_grace():
    data = export_zip(full_export())
    reader = ZipExportReader(max_ratio=1, ratio_grace=32)
    with pytest.raises(ExportTooLarge) as error:
        for chunk in chunked(data, 512):
            list(reader.iter_feed(chunk))
        list(reader.iter_close())
    assert (error.value.reason, error.value.limit) == ("ratio", 1)


@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"])
def test_large_xml_preamble_stays_bounded_before_the_first_record(bom):
    target = ExportUpload()
    space = b" " * (64 * 1024)
    target.feed(bom)
    tracemalloc.start()
    try:
        for _ in range(64):
            assert not target.feed(space)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    records = target.feed(export_xml(record(), doctype=False).split(b"?>", 1)[1]) + target.close()
    assert peak < 2 * 1024**2
    assert len(records) == 1 and target.format == "xml"
    assert target.xml_bytes == target.bytes_in
