"""Byte, record, cancellation and memory boundaries at the Apple import entry point."""

import asyncio
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from sqlalchemy import select
from support.apple_import import HEAD, TAIL, chunks, count, record, run, xml, zipped

from app.apple.export_xml import ExportParser
from app.models.apple import AppleImport, AppleRawRecord, AppleSource
from app.models.health import Steps
from app.services.providers import apple_import


@pytest.mark.parametrize(
    "limit, message",
    [
        ("upload", "yükleme boyutu"),
        ("xml", "Açılan dosya boyut"),
        ("records", "kayıt sayısı"),
    ],
)
async def test_late_limit_keeps_only_committed_batches_and_resume_is_idempotent(
    sessions, monkeypatch, limit, message
):
    monkeypatch.setattr(apple_import, "BATCH_RECORDS", 2)
    monkeypatch.setattr(apple_import, "MAX_RECORDS", 2 if limit == "records" else 100)
    accepted = HEAD + record(0) + record(1)
    kwargs = {
        "upload": {"max_bytes": len(accepted)},
        "xml": {"max_uncompressed": len(accepted)},
        "records": {},
    }[limit]
    with pytest.raises(apple_import.ImportTooLarge, match=message):
        await run(sessions, chunks(accepted, record(2) + TAIL), **kwargs)

    async with sessions() as session:
        (failed,) = (await session.scalars(select(AppleImport))).all()
        assert failed.finished_at is not None and failed.status == "failed"
        assert (failed.records_read, failed.records_new, failed.rows_written) == (2, 2, 2)
        assert await session.scalar(select(AppleSource.records)) == 2
    assert await count(sessions, AppleRawRecord) == await count(sessions, Steps) == 2

    monkeypatch.setattr(apple_import, "MAX_RECORDS", 100)
    row = await run(sessions, chunks(xml(3)))
    assert (row["records_read"], row["records_new"], row["rows_written"]) == (3, 1, 1)
    assert await count(sessions, AppleRawRecord) == await count(sessions, Steps) == 3
    async with sessions() as session:
        assert await session.scalar(select(AppleSource.records)) == 3


@pytest.mark.parametrize("archive", [False, True])
async def test_uploaded_xml_and_zip_obey_the_same_output_budget(sessions, archive):
    body = HEAD + b" " * 2**20 + TAIL
    with pytest.raises(apple_import.ImportTooLarge, match="Açılan dosya"):
        await run(sessions, chunks(zipped(body) if archive else body), max_uncompressed=2**20)
    assert await count(sessions, AppleRawRecord) == 0
    async with sessions() as session:
        assert await session.scalar(select(AppleImport.error)) == "output"


async def test_ratio_limit_refuses_a_zip_before_any_record(sessions):
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
        with archive.open("fixture-folder/export.xml", "w") as member:
            member.write(HEAD)
            block = b" " * 2**20
            for _ in range(66):
                member.write(block)
            member.write(record() + TAIL)
    with pytest.raises(apple_import.ImportTooLarge, match="zip bombası"):
        await run(sessions, chunks(stream.getvalue()))
    assert await count(sessions, AppleRawRecord) == 0
    async with sessions() as session:
        assert await session.scalar(select(AppleImport.error)) == "ratio"


async def test_deep_record_fails_after_a_committed_batch_and_accepts_a_corrected_retry(
    sessions, monkeypatch
):
    monkeypatch.setattr(apple_import, "BATCH_RECORDS", 1)
    first = HEAD + record()
    second = record(1).removesuffix(b"/>") + b">"
    deep = second + b"<f>" * 1200 + b"</f>" * 1200 + b"</Record>"
    with pytest.raises(apple_import.ImportRejected) as rejected:
        await run(sessions, chunks(first, deep + TAIL))
    assert rejected.value.status == 400
    async with sessions() as session:
        failed = await session.scalar(select(AppleImport))
        assert (failed.status, failed.error, failed.records_new) == ("failed", "format", 1)
        assert failed.finished_at is not None
    assert await count(sessions, AppleRawRecord) == await count(sessions, Steps) == 1

    normal = second + b'<MetadataEntry key="fixture" value="kept"/></Record>'
    retry = await run(sessions, chunks(first, normal + TAIL))
    assert (retry["status"], retry["records_read"], retry["records_new"]) == ("done", 2, 1)
    assert await count(sessions, AppleRawRecord) == await count(sessions, Steps) == 2


async def test_unexpected_parser_failure_finalizes_receipt_and_propagates(sessions, monkeypatch):
    monkeypatch.setattr(apple_import, "BATCH_RECORDS", 1)
    first, second = HEAD + record(), record(1) + TAIL
    original = ExportParser.feed

    def fail_on_second_piece(parser, data):
        if bytes(data) == second:
            raise RecursionError("fixture parser detail")
        return original(parser, data)

    with monkeypatch.context() as scoped:
        scoped.setattr(ExportParser, "feed", fail_on_second_piece)
        with pytest.raises(RecursionError, match="fixture parser detail"):
            await run(sessions, chunks(first, second))

    async with sessions() as session:
        failed = await session.scalar(select(AppleImport))
        assert (failed.status, failed.error, failed.records_new) == ("failed", "unexpected", 1)
        assert failed.finished_at is not None
    assert await count(sessions, AppleRawRecord) == await count(sessions, Steps) == 1
    retry = await run(sessions, chunks(first, second))
    assert (retry["status"], retry["records_new"]) == ("done", 1)


async def test_cancelled_owner_finalizes_before_next_import(sessions, monkeypatch):
    monkeypatch.setattr(apple_import, "BATCH_RECORDS", 1)
    committed = asyncio.Event()

    async def upload():
        yield HEAD + record()
        committed.set()
        await asyncio.Future()

    task = asyncio.create_task(run(sessions, upload()))
    try:
        await asyncio.wait_for(committed.wait(), 5)
        await apple_import.recover_interrupted(sessions)
        async with sessions() as session:
            assert await session.scalar(select(AppleImport.status)) == "running"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async with sessions() as session:
        failed = await session.scalar(select(AppleImport).where(AppleImport.status == "failed"))
        assert failed.error == "interrupted" and failed.finished_at is not None
        assert (failed.records_read, failed.records_new, failed.rows_written) == (1, 1, 1)
    row = await run(sessions, chunks(xml(2)))
    assert (row["records_read"], row["records_new"], row["rows_written"]) == (2, 1, 1)
    async with sessions() as session:
        assert await session.scalar(select(AppleSource.records)) == 2


async def test_large_zip_parses_off_loop_and_archives_with_bounded_batches(sessions, monkeypatch):
    import threading

    from app.apple.upload import ExportUpload

    repetitions = 50_000
    body = zipped(HEAD + record() * repetitions + TAIL)
    loop_thread = threading.get_ident()
    batch_sizes = []
    parse_sizes = []
    write_records = apple_import.apple_archive.write_records
    xml_piece = ExportUpload._xml

    def observe_parse(reader, data):
        assert threading.get_ident() != loop_thread
        parsed = xml_piece(reader, data)
        parse_sizes.append(len(parsed))
        return parsed

    async def observe_write(session, records, **kwargs):
        batch_sizes.append(len(records))
        return await write_records(session, records, **kwargs)

    monkeypatch.setattr(apple_import.apple_archive, "write_records", observe_write)
    monkeypatch.setattr(ExportUpload, "_xml", observe_parse)
    outcome = await run(sessions, chunks(body))
    assert outcome["records_read"] == sum(batch_sizes) == repetitions
    assert 0 < max(parse_sizes) < 5000
    assert max(batch_sizes) == apple_import.BATCH_RECORDS
    assert outcome["records_new"] == outcome["rows_written"] == 1
    assert await count(sessions, AppleRawRecord) == 1
