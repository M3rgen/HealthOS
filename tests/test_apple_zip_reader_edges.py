"""export.zip streaming at its edges: handcrafted local headers, extras and damage.

Archives are assembled byte by byte from synthetic documents (tests/apple_fixtures.py), so
each test controls one header field the ``zipfile`` writer would never produce.
"""

import struct
import zlib

import pytest
from apple_fixtures import chunked, full_export, zip_bytes

from app.apple.export_xml import ExportFormatError
from app.apple.export_zip import DATA_DESCRIPTOR, ZipExportReader

MEMBER = "apple_health_export/export.xml"
END = b"PK\x05\x06" + bytes(18)


def local(name, data, *, method=0, flags=0, csize=None, usize=None, extra=b"", crc=None):
    """One local file header and its (already compressed) data."""
    raw = name.encode()
    header = struct.pack(
        "<4sHHHHHIIIHH",
        b"PK\x03\x04",
        20,
        flags,
        method,
        0,
        0x21,
        zlib.crc32(data) if crc is None else crc,
        len(data) if csize is None else csize,
        len(data) if usize is None else usize,
        len(raw),
        len(extra),
    )
    return header + raw + extra + data


def unzip(data, size=5):
    reader = ZipExportReader()
    out = b"".join(reader.feed(chunk) for chunk in chunked(data, size)) + reader.close()
    return out, reader


def test_a_closed_reader_refuses_input_and_closes_once():
    xml = full_export()
    out, reader = unzip(local(MEMBER, xml) + END)
    assert out == xml and reader.output_bytes == len(xml)
    assert reader.close() == b""  # a second close yields nothing
    with pytest.raises(ExportFormatError, match="already closed"):
        reader.feed(b"PK")


@pytest.mark.parametrize(
    "data",
    [b"PK\x03", b"PK\x03\x04" + bytes(10), local(MEMBER, b"<HealthData/>")[:34]],
    ids=["signature", "fixed-fields", "name"],
)
def test_a_zip_that_ends_inside_a_header_is_refused(data):
    with pytest.raises(ExportFormatError, match="ends inside a file header"):
        unzip(data)


def test_a_zip_that_ends_inside_the_export_member_is_refused():
    # Longer than the reader's probe: the member is recognised before the zip ends.
    xml = full_export().replace(b"</HealthData>", b" " * 70_000 + b"</HealthData>")
    with pytest.raises(ExportFormatError, match="ends inside the export.xml member"):
        unzip(local(MEMBER, xml)[:-1000])


def test_zip64_extras_are_found_among_other_extras():
    xml = full_export()
    timestamp = struct.pack("<HHB4s", 0x5455, 5, 1, bytes(4))
    sized = struct.pack("<HHQQ", 0x0001, 16, len(xml), len(xml))
    # Sizes in the zip64 extra only (both fields 0xFFFFFFFF), after an unrelated extra.
    data = local(MEMBER, xml, csize=0xFFFFFFFF, usize=0xFFFFFFFF, extra=timestamp + sized)
    assert unzip(data + END)[0] == xml
    # Real sizes in the header, a zip64 extra present all the same.
    data = local(MEMBER, xml, extra=timestamp + sized)
    assert unzip(data + END)[0] == xml


def test_a_zip64_size_without_its_extra_is_refused():
    timestamp = struct.pack("<HHB4s", 0x5455, 5, 1, bytes(4))
    data = local(MEMBER, b"<HealthData/>", usize=0xFFFFFFFF, extra=timestamp)
    with pytest.raises(ExportFormatError, match="zip64 entry without its zip64 extra"):
        unzip(data + END)


def test_an_entry_in_an_unknown_method_that_cannot_be_the_export_is_skipped():
    xml = full_export()
    other = local("apple_health_export/route.gpx", b"\x00compressed\x00" * 50, method=12)
    out, reader = unzip(other + local(MEMBER, xml) + END)
    assert out == xml and reader.member_name == MEMBER


def test_a_short_xml_that_is_not_the_export_is_passed_over():
    xml = full_export()
    notes = local("apple_health_export/notes.xml", b'<?xml version="1.0"?><Other/>')
    out, reader = unzip(notes + local(MEMBER, xml) + END)
    assert out == xml and reader.member_name == MEMBER


def test_a_damaged_deflate_stream_is_refused():
    xml = full_export()
    deflated = b"\x07" * 100  # a final block of the reserved type 3
    data = local(MEMBER, deflated, method=8, usize=len(xml), crc=zlib.crc32(xml))
    with pytest.raises(ExportFormatError, match="is damaged"):
        unzip(data + END, size=1 << 20)


def test_a_damaged_data_descriptor_is_refused():
    xml = full_export()
    data = bytearray(zip_bytes([(MEMBER, xml)], streaming=True))
    at = data.index(DATA_DESCRIPTOR)
    # The descriptor's compressed size no longer matches what was read; the zip ends there.
    struct.pack_into("<I", data, at + 8, 1)
    with pytest.raises(ExportFormatError, match="damaged data descriptor"):
        unzip(bytes(data[: at + 16]))
