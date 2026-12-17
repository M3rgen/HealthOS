"""Imaginary Apple export bytes and import helpers shared by unit and database checks."""

from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

from sqlalchemy import func, select

from app.services.providers import apple_import
from app.services.providers.apple_import_status import CLI

HEAD = b'<?xml version="1.0" encoding="UTF-8"?><HealthData locale="en_US">'
TAIL = b"</HealthData>"
PRIVATE_ROUTE = "fixture-private-route.gpx"


def record(number: int = 0) -> bytes:
    return (
        '<Record type="HKQuantityTypeIdentifierStepCount" sourceName="Fixture Robot" '
        f'unit="count" value="{7700 + number}" startDate="2096-01-04 00:{number:02}:00 +0000" '
        f'endDate="2096-01-04 00:{number:02}:30 +0000"/>'
    ).encode()


def xml(size=1) -> bytes:
    return HEAD + b"".join(record(i) for i in range(size)) + TAIL


def zipped(body: bytes, member: str = "fixture-folder/export.xml") -> bytes:
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
        archive.writestr(member, body)
    return stream.getvalue()


def ratio_bomb() -> bytes:
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
        with archive.open("fixture-folder/export.xml", "w") as member:
            member.write(HEAD)
            block = b" " * 2**20
            for _ in range(66):
                member.write(block)
            member.write(record() + TAIL)
    return stream.getvalue()


async def chunks(*pieces: bytes):
    for piece in pieces:
        yield piece


async def run(sessions, stream, *, max_bytes=8 * 1024**3, max_uncompressed=16 * 1024**3):
    return await apple_import.import_stream(
        sessions,
        stream,
        origin=CLI,
        filename="fixture.xml",
        max_bytes=max_bytes,
        max_uncompressed=max_uncompressed,
    )


async def count(sessions, model) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(model))
