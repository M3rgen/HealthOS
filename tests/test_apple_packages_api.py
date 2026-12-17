"""Private file package receipts and paginated ZIP directory metadata."""

import hashlib
import logging
from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from apple_fixtures import zip_bytes
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from starlette.requests import ClientDisconnect
from support.apple_import import HEAD, PRIVATE_ROUTE, TAIL, chunks, count, ratio_bomb, record, xml
from test_apple_import_api import JOB, STATUS, TOKEN, UPLOAD
from test_apple_import_api import http as http
from test_apple_import_api import make_client as make_client

from app.apple.upload import ExportUpload
from app.models import AppleImport, AppleImportPackage, AppleImportPackageMember, AppleRawRecord
from app.services.providers import apple_import, apple_packages

PACKAGE_ROUTE = "/api/apple/imports/{import_id}/package"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
MAIN = "fixture-folder/export.xml"
ECG = "fixture-folder/electrocardiograms/ecg_2001-02-03.csv"
ROUTE = "fixture-folder/workout-routes/route_2001-02-03_4.05pm.gpx"
OTHER = "fixture-folder/export_cda.xml"


def export_file(body: bytes) -> bytes:
    return zip_bytes([(ROUTE, b"<gpx/>"), (OTHER, b"<doc/>"), (MAIN, body), (ECG, b"sample\n")])


async def test_upload_records_digest_and_members(http, sessions):
    body = export_file(HEAD + record() + b'<Me HKCharacteristicTypeIdentifier="fixture"/>' + TAIL)
    response = await http.post(UPLOAD, headers=JOB, content=chunks(body[:7], body[7:]))
    assert response.status_code == 200, response.text
    receipt = response.json()
    summary = {
        "sha256": hashlib.sha256(body).hexdigest(),
        "byte_size": len(body),
        "format": "zip",
        "member_list": "complete",
        "member_count": 4,
        "members_listed": 4,
        "skipped_members": {"route": 1, "ecg": 1, "other": 1},
        "previous": None,
    }
    assert receipt["package"] == summary
    async with sessions() as session:
        (package,) = (await session.scalars(select(AppleImportPackage))).all()
        assert package.import_id == receipt["id"]
        assert package.sha256 == summary["sha256"]
        assert package.skipped_elements == {"Me": 1}
        members = (
            await session.scalars(
                select(AppleImportPackageMember).order_by(AppleImportPackageMember.position)
            )
        ).all()
        assert {member.package_id for member in members} == {package.id}
        assert [member.kind for member in members] == ["route", "other", "main", "ecg"]
        with ZipFile(BytesIO(body)) as archive:
            expected = [
                (item.filename, item.compress_size, item.file_size) for item in archive.infolist()
            ]
        assert [
            (member.name, member.compressed_size, member.uncompressed_size) for member in members
        ] == expected


async def test_apple_package_tables_refuse_update_and_delete(http, sessions):
    response = await http.post(UPLOAD, headers=JOB, content=export_file(xml()))
    assert response.status_code == 200
    for model in (AppleImportPackage, AppleImportPackageMember):
        table = model.__tablename__
        for statement in (f"UPDATE {table} SET id = id", f"DELETE FROM {table}"):
            with pytest.raises(IntegrityError, match=f"{table} keeps every record"):
                async with sessions.begin() as session:
                    await session.execute(text(statement))
    assert await count(sessions, AppleImportPackage) == 1
    assert await count(sessions, AppleImportPackageMember) == 4


async def test_retrying_the_closing_reuses_the_original_receipt(sessions, monkeypatch):
    record_package = AsyncMock(wraps=apple_packages.record_package)
    monkeypatch.setattr(apple_packages, "record_package", record_package)
    source = ExportUpload(2**20)
    async with apple_import.apple_ownership(sessions) as owner:
        assert owner is not None
        progress = apple_import.Progress(await apple_import._start(owner, "upload", None))
        await apple_import._read_export(owner, chunks(export_file(xml())), source, progress, 2**20)
        first = await apple_import._finish(owner, progress, source)
        assert first["status"] == "done" and first["package"] is not None
        assert await apple_import._finish(owner, progress, source, "unexpected") == first
    record_package.assert_awaited_once()
    assert await count(sessions, AppleImportPackage) == 1
    assert await count(sessions, AppleImportPackageMember) == 4


async def test_same_file_again_reports_the_earlier_import(http):
    body = xml(2)
    receipts = []
    for upload in (body, xml(3), body, body):
        response = await http.post(UPLOAD, headers=JOB, content=upload)
        assert response.status_code == 200, response.text
        receipts.append(response.json())
    first, other, second, third = receipts
    assert first["package"] == {
        "sha256": hashlib.sha256(body).hexdigest(),
        "byte_size": len(body),
        "format": "xml",
        "member_list": "none",
        "member_count": None,
        "members_listed": 0,
        "skipped_members": {},
        "previous": None,
    }
    assert other["package"]["previous"] is None
    for current, copies in ((second, 1), (third, 2)):
        assert current["package"]["previous"] == {
            "import_id": first["id"],
            "started_at": first["started_at"],
            "count": copies,
        }
        assert current["records_new"] == 0
    assert (await http.get(STATUS)).json()["imports"] == receipts[::-1]


async def test_failed_after_full_read_keeps_a_package_and_mid_stream_failures_do_not(
    make_client, sessions
):
    body = zip_bytes([(ROUTE, b"<gpx/>")])

    async def interrupted():
        yield HEAD + record()
        raise ClientDisconnect

    async with make_client(apple_import_max_upload_bytes=2**20) as (_, client):
        client.headers.update(AUTH)
        ratio = await client.post(UPLOAD, headers=JOB, content=ratio_bomb())
        assert ratio.status_code == 413 and "zip bombası" in ratio.json()["detail"]
        for _ in range(2):
            assert (await client.post(UPLOAD, headers=JOB, content=body)).status_code == 400
        failed = (await client.get(STATUS)).json()["imports"][:2]
        assert all(row["status"] == "failed" for row in failed)
        recent, first = failed
        assert first["package"]["sha256"] == hashlib.sha256(body).hexdigest()
        assert recent["package"]["previous"] == {
            "import_id": first["id"],
            "started_at": first["started_at"],
            "count": 1,
        }
        size_limited = await client.post(
            UPLOAD, headers=JOB, content=chunks(HEAD + record(), b" " * 2**20)
        )
        assert size_limited.status_code == 413
        response = await client.post(UPLOAD, headers=JOB, content=interrupted())
        assert response.status_code == 400
        history = (await client.get(STATUS)).json()["imports"]
        assert len(history) == 5
        for row in (*history[:2], history[-1]):
            assert row["status"] == "failed" and row["package"] is None
    assert await count(sessions, AppleImportPackage) == 2


async def test_existing_import_rows_are_untouched(http, sessions):
    started_at = datetime(2001, 2, 3, tzinfo=UTC)
    async with sessions.begin() as session:
        previous = AppleImport(
            channel="export",
            origin="upload",
            status="done",
            started_at=started_at,
            finished_at=started_at,
            summary={"format": "xml", "counts": {"record": 1}},
        )
        session.add(previous)
        await session.flush()
        previous_id = previous.id
    statement = text("SELECT * FROM apple_imports WHERE id = :id")
    async with sessions() as session:
        before = (await session.execute(statement, {"id": previous_id})).one()
    assert (await http.post(UPLOAD, headers=JOB, content=xml())).status_code == 200
    async with sessions() as session:
        assert (await session.execute(statement, {"id": previous_id})).one() == before
    _, older = (await http.get(STATUS)).json()["imports"]
    assert older["id"] == previous_id and older["package"] is None
    assert (await http.get(PACKAGE_ROUTE.format(import_id=previous_id))).status_code == 404


async def test_package_route_pages_members_routes_last(make_client):
    async with make_client() as (app, client):
        assert PACKAGE_ROUTE in app.openapi()["paths"]
        assert (await client.get(PACKAGE_ROUTE.format(import_id=1))).status_code == 401
        client.headers.update(AUTH)
        response = await client.post(UPLOAD, headers=JOB, content=export_file(xml()))
        assert response.status_code == 200, response.text
        receipt = response.json()
        path = PACKAGE_ROUTE.format(import_id=receipt["id"])
        page = await client.get(path, params={"offset": 1, "limit": 2})
        assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
        data = page.json()
        assert (data["import_id"], data["status"], data["offset"], data["limit"]) == (
            receipt["id"],
            "done",
            1,
            2,
        )
        assert data["package"] == receipt["package"]
        assert [member["name"] for member in data["members"]] == [ECG, OTHER]
        all_members = (await client.get(path)).json()
        assert all_members["offset"] == 0 and all_members["limit"] == 200
        assert [member["name"] for member in all_members["members"]] == [MAIN, ECG, OTHER, ROUTE]
        for params in ({"offset": -1}, {"offset": 10_001}, {"limit": 0}, {"limit": 501}):
            assert (await client.get(path, params=params)).status_code == 422
        assert (await client.get(PACKAGE_ROUTE.format(import_id=0))).status_code == 422
        overflow = await client.get(PACKAGE_ROUTE.format(import_id=2**63))
        assert overflow.status_code == 422
        missing = await client.get(PACKAGE_ROUTE.format(import_id=2**63 - 1))
        assert missing.status_code == 404
        assert missing.json() == {"detail": "Bu içe aktarma için dosya özeti yok."}
    async with make_client("none") as (app, client):
        assert PACKAGE_ROUTE not in app.openapi()["paths"]
        assert (await client.get(path, headers=AUTH)).status_code == 404


@pytest.mark.parametrize("failure", [None, "format", "constraint", "write", "view"])
async def test_member_names_never_reach_logs_or_errors(
    http, sessions, caplog, monkeypatch, failure
):
    entries = [(PRIVATE_ROUTE, b"<gpx/>")]
    imported = failure not in ("format", "write")
    if imported:
        entries.append((MAIN, xml(3)))
    body = zip_bytes(entries)
    digest = hashlib.sha256(body).hexdigest()
    exception_text = "fixture-exception-detail"
    record_package = apple_packages.record_package

    async def broken_write(*args):
        await record_package(*args)
        if failure == "constraint":
            await record_package(*args)  # The second INSERT violates the receipt's unique key.
        raise RuntimeError(f"{exception_text}: {PRIVATE_ROUTE} {digest}")

    async def broken_view(*args):
        raise KeyError(f"{exception_text}: {PRIVATE_ROUTE} {digest}")

    with caplog.at_level(logging.INFO), monkeypatch.context() as scoped:
        if failure in ("constraint", "write"):
            scoped.setattr(apple_packages, "record_package", broken_write)
        if failure == "view":
            scoped.setattr(apple_packages, "package_views", broken_view)
        response = await http.post(UPLOAD, headers=JOB, content=body)
    expected_status = ("done", None) if imported else ("failed", "format")
    assert response.status_code == (200 if imported else 400)
    history = (await http.get(STATUS)).json()
    assert history["running"] is None
    (receipt,) = history["imports"]
    async with sessions() as session:
        row = await session.get_one(AppleImport, receipt["id"])
        assert (row.status, row.error) == expected_status
        assert row.finished_at is not None
    assert await count(sessions, AppleRawRecord) == (3 if imported else 0)
    path = PACKAGE_ROUTE.format(import_id=receipt["id"])
    events = [entry for entry in caplog.records if entry.msg == "APPLE_PACKAGE_NOT_RECORDED"]
    if failure in (None, "format"):
        members = await http.get(path)
        assert members.status_code == 200
        assert [item["name"] for item in members.json()["members"]] == (
            [MAIN, PRIVATE_ROUTE] if imported else [PRIVATE_ROUTE]
        )
        assert not events
        path = PACKAGE_ROUTE.format(import_id=2**63 - 1)
    else:
        assert receipt["package"] is None
        assert await count(sessions, AppleImportPackage) == 0
        assert await count(sessions, AppleImportPackageMember) == 0
        if response.status_code == 200:
            assert response.json() == receipt
        (event,) = events
        assert event.import_id == receipt["id"] and event.exc_info is None
    missing = await http.get(path)
    invalid = await http.get(path, params={"offset": PRIVATE_ROUTE, "limit": digest})
    assert missing.status_code == 404 and invalid.status_code == 422
    assert ("APPLE_IMPORT_FINISHED" if imported else "APPLE_IMPORT_FAILED") in caplog.text
    errors = [missing.text, invalid.text]
    if not imported or failure is not None:
        errors.append(response.text)
    output = "".join(errors) + caplog.text + repr([vars(entry) for entry in caplog.records])
    for private in (PRIVATE_ROUTE, digest, exception_text):
        assert private not in output
