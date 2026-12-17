"""One uploaded Apple Health export, ``export.zip`` or a bare ``export.xml``, as a stream.

``ExportUpload`` recognises the format from the first bytes, unzips when needed
(``ZipExportReader``) and parses (``ExportParser``) chunk by chunk: nothing is kept in
memory or written to disk beyond the chunk at hand, the current zip header and the record
being built.
For a ZIP, the last 4 MiB are also held in memory to read its central directory, and
the SHA-256 covers every uploaded byte for either format.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime

from .export_xml import ExportFormatError, ExportParser
from .export_zip import DEFAULT_MAX_OUTPUT, LOCAL_HEADER, PIECE, ExportTooLarge, ZipExportReader
from .package import PackageReader, PackageSummary
from .records import AppleRecord

ZIP, XML = "zip", "xml"
_BOM = b"\xef\xbb\xbf"
_XML_STARTS = (b"<?xml", b"<HealthData", b"<!DOCTYPE")
# Enough leading bytes to tell the formats apart.
_DETECT_BYTES = 64


def detect_format(head: bytes) -> str | None:
    """``"zip"``, ``"xml"`` or None (neither) from a file's first bytes."""
    if head.startswith(LOCAL_HEADER):
        return ZIP
    text = head.removeprefix(_BOM)
    text = text.lstrip(b" \t\r\n")
    if text.startswith(_XML_STARTS):
        return XML
    return None


class ExportUpload:
    """Detection, unzipping and parsing of one upload stream.

    ``feed(chunk)`` returns the records completed by the chunk, ``close()`` the rest (and
    raises ``ExportFormatError`` if the export is incomplete or not one). ``iter_feed``
    yields them in batches, one per at most 256 KiB of export.xml, so that a well
    compressed chunk never holds more than a batch of records at once.
    """

    def __init__(self, max_output: int = DEFAULT_MAX_OUTPUT) -> None:
        self.package = PackageReader()
        self.bytes_in = 0
        self.xml_bytes = 0
        self._max_output = max_output
        self._head = bytearray()
        self._format: str | None = None
        self._zip: ZipExportReader | None = None
        self._parser = ExportParser()

    # -- properties ----------------------------------------------------------------------

    @property
    def format(self) -> str | None:
        return self._format

    @property
    def member_name(self) -> str | None:
        return self._zip.member_name if self._zip is not None else None

    @property
    def export_date(self) -> datetime | None:
        return self._parser.export_date

    @property
    def counts(self) -> dict[str, int]:
        return self._parser.counts

    @property
    def skipped(self) -> dict[str, int]:
        return self._parser.skipped

    @property
    def locale(self) -> str | None:
        return self._parser.locale

    def package_summary(self) -> PackageSummary | None:
        if not self.package.closed or self._format not in (ZIP, XML):
            return None
        return self.package.summary(self._format, self.member_name)

    # -- feeding -------------------------------------------------------------------------

    def feed(self, chunk: bytes) -> list[AppleRecord]:
        return [record for batch in self.iter_feed(chunk) for record in batch]

    def close(self) -> list[AppleRecord]:
        return [record for batch in self.iter_close() for record in batch]

    def iter_feed(self, chunk: bytes) -> Iterator[list[AppleRecord]]:
        self.package.feed(chunk)
        self.bytes_in += len(chunk)
        if self._format is not None:
            yield from self._pass(chunk)
            return
        view = memoryview(chunk)
        for offset in range(0, len(view), PIECE):
            self._head.extend(view[offset : offset + PIECE])
            if len(self._head) < _DETECT_BYTES:
                return
            # Only XML can have a BOM or leading whitespace. Give that prefix to Expat
            # as it arrives, keeping its line positions and a bounded detection buffer.
            head = bytes(self._head)
            token = head.removeprefix(_BOM) if not self.xml_bytes else head
            token = token.lstrip(b" \t\r\n")
            prefix_length = len(head) - len(token)
            if prefix_length:
                self._xml(head[:prefix_length])
                self._head = bytearray(token)
            if len(self._head) >= _DETECT_BYTES:
                yield from self._pass(self._start())
                yield from self._pass(view[offset + PIECE :])
                return

    def iter_close(self) -> Iterator[list[AppleRecord]]:
        self.package.close()
        if self._format is None:
            yield from self._pass(self._start())
        if self._zip is not None:
            for piece in self._zip.iter_close():
                yield self._xml(piece)
        yield self._parser.close()

    def _start(self) -> bytes:
        head = bytes(self._head)
        self._head = bytearray()
        self._format = detect_format(head)
        if self._format == XML:
            self.package.drop_tail()
        if self._format is None or (self.xml_bytes and self._format != XML):
            raise ExportFormatError("not an Apple Health export (.zip or .xml)")
        if self._format == ZIP:
            self._zip = ZipExportReader(max_output=self._max_output)
        return head

    def _pass(self, chunk: bytes | memoryview) -> Iterator[list[AppleRecord]]:
        if not chunk:
            return
        if self._zip is not None:
            for piece in self._zip.iter_feed(chunk):
                yield self._xml(piece)
            return
        for offset in range(0, len(chunk), PIECE):
            yield self._xml(chunk[offset : offset + PIECE])

    def _xml(self, piece: bytes | memoryview) -> list[AppleRecord]:
        self.xml_bytes += len(piece)
        if self.xml_bytes > self._max_output:
            raise ExportTooLarge(
                "export.xml exceeds the output limit", reason="output", limit=self._max_output
            )
        return self._parser.feed(piece)
