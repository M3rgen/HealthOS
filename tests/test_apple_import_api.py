"""The real private router, authentication, and committed Apple upload status."""

import asyncio
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from support.apple_import import HEAD, TAIL, chunks, count, record, xml, zipped

from app import main
from app.apple.records import EXPORT
from app.core.config import Settings
from app.models.apple import AppleImport, AppleRawRecord, AppleSource
from app.models.health import Steps
from app.services.providers import apple_archive, apple_import, apple_normalize

UPLOAD = "/api/apple/import"
STATUS = "/api/apple/status"
JOB = {"X-HealthOS-Request": "1", "Content-Type": "application/octet-stream"}
TOKEN = "synthetic-apple-import-token-fixture"


@pytest.fixture
def make_client(sessions, monkeypatch):
    @asynccontextmanager
    async def build(selection="apple", **overrides):
        settings = Settings(
            _env_file=None,
            app_env="test",
            app_ui_token=TOKEN,
            healthos_sources=selection,
            **overrides,
        )
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        monkeypatch.setattr(main, "SessionLocal", sessions)
        application = main.create_app()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(application), base_url="http://localhost"
        ) as client:
            yield application, client

    return build


@pytest.fixture
async def http(make_client):
    async with make_client() as (_, client):
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        yield client


@pytest.mark.parametrize("method,path", [("POST", UPLOAD), ("GET", STATUS)])
async def test_routes_require_login_and_are_absent_for_an_unselected_source(
    make_client, method, path
):
    async with make_client() as (app, client):
        assert path in app.openapi()["paths"]
        assert (await client.request(method, path, headers=JOB)).status_code == 401
    async with make_client("none") as (app, client):
        assert path not in app.openapi()["paths"]
        headers = {**JOB, "Authorization": f"Bearer {TOKEN}"}
        assert (await client.request(method, path, headers=headers)).status_code == 404


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-HealthOS-Request": "0"},
        {"X-HealthOS-Request": "1", "Origin": "https://fixture.invalid"},
        {"X-HealthOS-Request": "1", "Sec-Fetch-Site": "cross-site"},
        [("X-HealthOS-Request", "1"), ("X-HealthOS-Request", "1")],
    ],
)
async def test_csrf_is_checked_before_the_upload_body(http, sessions, headers):
    async def unread():
        pytest.fail("body read before CSRF check")
        yield b""

    reply = await http.post(UPLOAD, content=unread(), headers=headers)
    assert reply.status_code == 403
    assert await count(sessions, AppleImport) == 0


@pytest.mark.parametrize("archive", [False, True])
async def test_import_archives_normalizes_and_is_idempotent(http, sessions, archive):
    body = zipped(xml(3)) if archive else xml(3)
    headers = {
        **JOB,
        "Origin": "http://localhost",
        "X-Apple-Export-Filename": quote("fixture-parent\\export.xml\x00"),
    }
    first = await http.post(UPLOAD, content=chunks(body[:4], body[4:]), headers=headers)
    assert first.status_code == 200, first.text
    row = first.json()
    assert first.headers["cache-control"] == "no-store"
    assert (row["status"], row["origin"], row["filename"]) == ("done", "upload", "export.xml")
    assert row["bytes_read"] == len(body)
    assert row["records_read"] == row["records_new"] == row["rows_written"] == 3
    assert row["summary"]["format"] == ("zip" if archive else "xml")
    if archive:
        assert row["summary"]["member"] == "export.xml"
    again = await http.post(UPLOAD, content=body, headers=JOB)
    assert again.status_code == 200
    assert again.json()["records_read"] == 3
    assert again.json()["records_new"] == again.json()["rows_written"] == 0
    assert await count(sessions, AppleRawRecord) == await count(sessions, Steps) == 3
    async with sessions() as session:
        (source,) = (await session.scalars(select(AppleSource))).all()
        assert source.records == 3
    status = await http.get(STATUS)
    assert status.headers["cache-control"] == "no-store"
    assert status.json() == {
        "running": None,
        "imports": [again.json(), row],
        "receiver": [],
        "pending_payloads": 0,
    }


@pytest.mark.parametrize(
    "headers,status",
    [
        ({"Content-Type": "application/json"}, 415),
        ({"Content-Length": "001q"}, 400),
        ([("Content-Length", "400"), ("Content-Length", "400")], 400),
        ({"Content-Length": str(8 * 1024**3 + 1)}, 413),
    ],
)
async def test_header_rejection_keeps_the_ledger_empty(http, sessions, headers, status):
    request_headers = httpx.Headers(JOB)
    request_headers.update(headers)
    assert (await http.post(UPLOAD, headers=request_headers, content=xml())).status_code == status
    assert await count(sessions, AppleImport) == 0


@pytest.mark.parametrize(
    "body", [b"fixture junk", b"<HealthData><FixtureConfidential></HealthData>"]
)
async def test_malformed_xml_is_redacted_and_releases_ownership(http, body):
    rejected = await http.post(UPLOAD, headers=JOB, content=body)
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "Apple Sağlık dışa aktarması okunamadı."}
    assert (await http.post(UPLOAD, headers=JOB, content=xml())).status_code == 200
    status = (await http.get(STATUS)).json()
    assert status["running"] is None
    assert [item["status"] for item in status["imports"]] == ["done", "failed"]


async def test_history_has_a_limit_and_redacts_inherited_payload_text(http, sessions):
    async with sessions.begin() as session:
        for _ in range(12):
            row_id = await apple_archive.start_import(
                session, channel=EXPORT, origin="cli", filename="fixture-private/report.xml"
            )
            await apple_archive.finish_import(
                session,
                row_id,
                error="fixture-private raw details",
                summary={"member": "fixture-private/export.xml", "skipped": {"fixture-private": 1}},
            )
    response = await http.get(STATUS)
    assert response.status_code == 200
    assert "fixture-private" not in response.text
    data = response.json()
    assert data["running"] is None
    assert len(data["imports"]) == 10
    assert data["imports"][0]["filename"] == "report.xml"
    assert data["imports"][0]["summary"] == {"member": "export.xml"}
    assert data["imports"][0]["error"] == "İçe aktarma tamamlanamadı."


async def test_concurrent_upload_is_refused_and_reports_committed_progress(
    http, sessions, monkeypatch
):
    monkeypatch.setattr(apple_import, "BATCH_RECORDS", 2)
    checkpoint, release = asyncio.Event(), asyncio.Event()

    async def upload():
        yield HEAD + record(0) + record(1)
        checkpoint.set()
        await release.wait()
        yield record(2) + TAIL

    async with asyncio.TaskGroup() as workers:
        first = workers.create_task(http.post(UPLOAD, headers=JOB, content=upload()))
        try:
            await asyncio.wait_for(checkpoint.wait(), 5)
            current = (await http.get(STATUS)).json()["running"]
            assert current["records_read"] == current["records_new"] == current["rows_written"] == 2
            assert current["format"] == "xml"
            assert (await http.post(UPLOAD, headers=JOB, content=xml())).status_code == 409
            assert await count(sessions, AppleImport) == 1
        finally:
            release.set()
    assert first.result().json()["records_new"] == 3
    assert (await http.get(STATUS)).json()["running"] is None


async def test_public_host_rejects_apple_routes_even_with_the_ui_token(make_client):
    async with make_client(
        "google,apple",
        google_health_webhook_endpoint_uri="https://hooks.fixture.invalid/webhooks/google-health",
    ) as (_, client):
        headers = {**JOB, "Host": "hooks.fixture.invalid", "Authorization": f"Bearer {TOKEN}"}
        assert (await client.get(STATUS, headers=headers)).status_code == 400
        assert (await client.post(UPLOAD, headers=headers, content=xml())).status_code == 400


@pytest.mark.parametrize("kind", ["upload", "expanded-zip"])
async def test_streaming_limit_returns_413_without_raw_content(make_client, sessions, kind):
    async with make_client(
        apple_import_max_upload_bytes=2**20, apple_import_max_uncompressed=2**20
    ) as (_, client):
        body = HEAD + b" " * 2**20 + TAIL
        if kind == "expanded-zip":
            body = zipped(body)
        headers = {**JOB, "Authorization": f"Bearer {TOKEN}"}
        response = await client.post(
            UPLOAD, headers=headers, content=chunks(body[:256], body[256:])
        )
        assert response.status_code == 413
        history = (await client.get(STATUS, headers=headers)).json()
    assert history["running"] is None
    assert history["imports"][0]["status"] == "failed"
    assert await count(sessions, AppleRawRecord) == 0


async def test_disconnect_marks_failed_and_retains_the_committed_prefix(
    make_client, sessions, monkeypatch
):
    monkeypatch.setattr(apple_import, "BATCH_RECORDS", 1)
    async with make_client() as (app, client):

        async def broken_stream(scope, receive, send):
            first = True

            async def disconnect():
                nonlocal first
                if first:
                    first = False
                    return {"type": "http.request", "body": HEAD + record(), "more_body": True}
                return {"type": "http.disconnect"}

            await app(scope, disconnect if scope["path"] == UPLOAD else receive, send)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(broken_stream), base_url=client.base_url
        ) as interrupted:
            headers = {**JOB, "Authorization": f"Bearer {TOKEN}"}
            response = await interrupted.post(UPLOAD, headers=headers)
        assert response.status_code == 400
        status = (await client.get(STATUS, headers=headers)).json()
        assert status["running"] is None and status["imports"][0]["status"] == "failed"
    assert status["imports"][0]["records_new"] == await count(sessions, AppleRawRecord) == 1


async def test_database_errors_are_private_and_roll_the_batch_back(http, sessions, monkeypatch):
    async def fail(*args):
        raise OperationalError(
            "fixture-private-query", {"value": "fixture-private-value"}, OSError("fixture-path")
        )

    monkeypatch.setattr(apple_normalize, "normalize_records", fail)
    response = await http.post(UPLOAD, content=xml(), headers=JOB)
    assert response.status_code == 503
    assert response.json() == {"detail": "Arşive yazılamadı. Biraz sonra yeniden dene."}
    status = (await http.get(STATUS)).json()
    assert status["imports"][0]["error"] == response.json()["detail"]
    assert status["imports"][0]["records_new"] == await count(sessions, AppleRawRecord) == 0
