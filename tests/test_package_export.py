"""Full-period snapshot tests with invented values and captured SQL."""

import asyncio
import base64
import hashlib
import io
import json
import random
import re
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
import pytest_asyncio
from pydantic import SecretBytes, SecretStr
from sqlalchemy import event, inspect, text
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_ss_cursor
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.util.concurrency import greenlet_spawn
from support.migration_chain import HEAD
from support.plugin_read_source import TOKEN, prepare
from test_package_writer import Discard

from app.core.config import Settings
from app.db import dialect
from app.google_health.client import Page
from app.google_health.data_types import REGISTRY
from app.models.derived import DerivedDay
from app.models.garmin import GarminApiResponse
from app.models.garmin_tracks import GarminTrack
from app.models.plan import PlanVersion
from app.models.plugin_archive import PluginImportOperation, PluginPayloadChunk
from app.models.plugins import InstalledPlugin, PluginSettings, PluginVersion
from app.models.raw_rejections import RawHealthDataRejection
from app.models.raw_versions import RawApiResponse
from app.models.state import OAuthToken, WebhookEvent
from app.services.archive import store_page
from app.services.archive.package import catalog, encode, export, writer
from app.services.archive.package.privacy import _CONFIG_VALUES, CredentialMatch, ExportSecrets

CANARY = "fixture-Lék🔒-credential"
EARLY = datetime(1960, 1, 2, tzinfo=UTC)
LATE = datetime(2101, 7, 8, tzinfo=UTC)
DAILY = (encode.ColumnSchema("proof", "text", False),)
CONFIGURED_DB = "fixture-database-credential"


@pytest.fixture(autouse=True)
def export_settings(monkeypatch, tmp_path):
    settings = Settings.model_construct(
        database_url=f"postgresql://fixture:{CONFIGURED_DB}@test/db",
        healthos_plugin_secrets_dir=tmp_path / "plugin-secrets",
    )
    monkeypatch.setattr(export, "get_settings", lambda: settings)
    return settings


def set_export_bind_password(sessions, monkeypatch, password):
    engine = sessions.kw["bind"].sync_engine
    # The pool already has its connection settings. Change only the URL the scanner reads.
    monkeypatch.setattr(engine, "url", engine.url.set(password=password))


@pytest_asyncio.fixture
async def package_sessions(sessions, monkeypatch):
    set_export_bind_password(sessions, monkeypatch, CONFIGURED_DB)
    async with sessions.begin() as session:
        connection = await session.connection()
        exists = await connection.run_sync(lambda conn: inspect(conn).has_table("alembic_version"))
        if not exists:
            await session.execute(text("CREATE TABLE alembic_version (version_num varchar(64))"))
            await session.execute(
                text("INSERT INTO alembic_version (version_num) VALUES (:head)"), {"head": HEAD}
            )
    return sessions


async def empty_checks(_session, _snapshot):
    for row in ():
        yield row


@pytest.mark.parametrize("single_row", [False, True])
@pytest.mark.parametrize("stop", ["exhausted", "early", "exception", "cancelled"])
async def test_archive_cursor_releases_portal_when_result_closes(
    package_sessions, monkeypatch, single_row, stop
):
    portal = SimpleNamespace(_portal_name="fixture-portal", _close_portal=AsyncMock())

    def execute(cursor, _statement, _parameters):
        cursor._cursor = portal

    monkeypatch.setattr(AsyncAdapt_asyncpg_ss_cursor, "execute", execute)
    async with (
        package_sessions() as session,
        export._snapshot_read(session, export.ExportOptions()),
    ):
        connection = await session.connection()
        context = dialect._StreamingExecutionContext.__new__(dialect._StreamingExecutionContext)
        context.root_connection = connection.sync_connection
        context.execution_options = {"single_row_stream": single_row}
        context._dbapi_connection = SimpleNamespace(
            dbapi_connection=SimpleNamespace(_connection=None)
        )

        async def consume():
            cursor = context.create_server_side_cursor()
            cursor.execute("SELECT 1", ())
            result = SimpleNamespace(
                mappings=lambda: iter((1, 2)),
                close=lambda: greenlet_spawn(cursor.close),
            )
            monkeypatch.setattr(session, "stream", AsyncMock(return_value=result))
            async with export._cursor(session, text("SELECT 1")) as rows:
                if stop == "exception":
                    raise ValueError("synthetic read failure")
                if stop == "cancelled":
                    asyncio.current_task().cancel()
                    await asyncio.sleep(0)
                assert next(rows) == 1
                if stop == "exhausted":
                    assert list(rows) == [2]

        if stop == "exception":
            with pytest.raises(ValueError, match="synthetic read failure"):
                await consume()
        elif stop == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(consume())
        else:
            await consume()
        portal._close_portal.assert_awaited_once_with(1)


def response(identifier, body, *, request=None, when=EARLY, complete=True):
    return RawApiResponse(
        id=identifier,
        body=body,
        body_size=len(body),
        body_sha256=hashlib.sha256(body).hexdigest(),
        request_body=request,
        fetched_at=when,
        source="probe",
        method="GET",
        path="/synthetic",
        attempt=0,
        status_code=200,
        headers={},
        complete=complete,
        error=None if complete else "interrupted",
    )


def members(archive, table):
    info = json.loads(archive.read("MANIFEST.json"))
    return next(row["members"] for row in info["tables"] if row["name"] == table)


def table_rows(archive, table):
    return [
        json.loads(line)
        for name in members(archive, table)
        if name.endswith(".jsonl")
        for line in archive.read(name).splitlines()
    ]


def body_bytes(archive, token):
    parts = [token["$body"]] if "$body" in token else token["$body_parts"]
    result = []
    for part in parts:
        data = archive.read(part["segment"])[part["offset"] : part["offset"] + part["size"]]
        assert hashlib.sha256(data).hexdigest() == part["sha256"]
        result.append(data)
    return b"".join(result)


def capture_sql(session):
    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(session.get_bind(), "before_cursor_execute", capture)
    return statements


async def test_no_select_from_secret_classes_in_plan_or_export(package_sessions):
    options = export.ExportOptions()
    async with package_sessions.begin() as session:
        session.add(OAuthToken(subject="synthetic", encrypted_refresh_token=CANARY))
    async with package_sessions() as session:
        statements = capture_sql(session)
        plan = await export.plan_export(session, options)
        sink = io.BytesIO()
        await export.export_snapshot(session, sink, options, empty_checks)
    secret = {"oauth_tokens", "oauth_credential_versions", "google_account_rebind_events"}
    operational = {
        spec.name for spec in catalog.TABLE_CATALOG.values() if spec.category == "operational"
    }
    joined_sql = "\n".join(statements)
    for name in secret | (
        operational - {"alembic_version", "plugin_versions", "plugin_applied_revisions"}
    ):
        assert not re.search(rf"\b{re.escape(name)}\b", joined_sql), name
    assert {row["name"] for row in plan.excluded if row["class"] == "secret"} == secret
    assert all(
        "rows" not in row and "relation_bytes" not in row
        for row in plan.excluded
        if row["name"] in secret
    )
    with ZipFile(sink) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        assert manifest["application"]["alembic_heads"] == [HEAD]
        assert {row["name"] for row in manifest["tables"]}.isdisjoint(secret | operational)


@pytest.mark.parametrize("lane", ["json_key", "wide_text", "bytea", "daily", "manifest"])
async def test_escaped_and_split_canary_aborts_without_leak(
    package_sessions, monkeypatch, capsys, lane
):
    monkeypatch.setattr(encode, "READ_BYTES", 3)
    monkeypatch.setattr(encode, "_TEXT_BLOCK", 3)
    monkeypatch.setattr(writer, "_SEGMENT_BYTES", 11)
    escaped = json.dumps(CANARY, ensure_ascii=True)[1:-1]
    options = export.ExportOptions(secrets=ExportSecrets((CANARY,)))
    async with package_sessions.begin() as session:
        if lane == "json_key":
            session.add(
                PlanVersion(id=1, schema_version=1, content={CANARY: 1}, content_sha256="x")
            )
        elif lane == "wide_text":
            session.add(response(1, b"", request=b""))
            session.add(
                WebhookEvent(payload_hash="b" * 64, raw_json={}, last_error="x" * 4200 + CANARY)
            )
        elif lane == "bytea":
            session.add(response(1, b'{"a":"' + escaped.encode() + b'"}'))
    if lane == "manifest":
        options = export.ExportOptions(secrets=options.secrets, read_context={CANARY: True})

    async def checks(session, snapshot):
        if lane == "daily":
            yield encode.encode_row(DAILY, {"proof": CANARY})
        async for row in empty_checks(session, snapshot):
            yield row

    sink = io.BytesIO()
    async with package_sessions() as session:
        with pytest.raises(CredentialMatch, match=r"^credential_match.*count=1$") as caught:
            await export.export_snapshot(session, sink, options, checks)
        assert not session.in_transaction()
    assert CANARY not in str(caught.value) and not capsys.readouterr().err
    with ZipFile(sink) as archive:
        assert "MANIFEST.json" not in archive.namelist()
        for name in archive.namelist():
            assert CANARY.encode() not in archive.read(name)
            assert escaped.encode() not in archive.read(name)


async def test_every_member_is_canary_free(package_sessions):
    async with package_sessions.begin() as session:
        session.add_all(
            [
                OAuthToken(subject="synthetic", encrypted_refresh_token=CANARY),
                InstalledPlugin(id="retained", registry_identity=CANARY),
                InstalledPlugin(id="unreferenced", registry_identity=CANARY),
                InstalledPlugin(id="without-release", registry_identity=CANARY),
                GarminApiResponse(
                    id=1,
                    fetched_at=EARLY,
                    kind="token",
                    method="POST",
                    path="/synthetic",
                    attempt=1,
                    status_code=200,
                    headers={"ignored": CANARY},
                    body=CANARY.encode(),
                    body_sha256="a" * 64,
                    body_size=len(CANARY.encode()),
                    complete=True,
                    request_sha256="b" * 64,
                ),
            ]
        )
        await session.flush()
        for owner in ("retained", "without-release"):
            session.add(
                PluginImportOperation(
                    id=owner,
                    plugin_id=owner,
                    channel="fixture",
                    status="incomplete",
                    lease_owner="fixture-lease",
                    progress={"observed": 4},
                )
            )
        for owner in ("retained", "unreferenced"):
            session.add(
                PluginVersion(
                    plugin_id=owner,
                    version="1",
                    repository=CANARY,
                    tag="test",
                    commit="f" * 40,
                    archive_sha256="a" * 64,
                    manifest_sha256="b" * 64,
                    manifest={"secret": CANARY},
                    migrations=[],
                    publisher={},
                    directory_generation=1,
                    checker_version="1",
                )
            )
        session.add(
            PluginSettings(
                plugin_id="retained", schema_version=1, values={"a": CANARY}, generation=1
            )
        )
    options = export.ExportOptions(secrets=ExportSecrets((CANARY,)))
    sink = io.BytesIO()
    async with package_sessions() as session:
        await export.export_snapshot(session, sink, options, empty_checks)
    with ZipFile(sink) as archive:
        owners = [
            json.loads(line) for line in archive.read("schema/plugin-owners.jsonl").splitlines()
        ]
        assert owners == [
            {
                "plugin_id": "retained",
                "version": "1",
                "archive_sha256": "a" * 64,
                "manifest_sha256": "b" * 64,
            },
            {
                "plugin_id": "without-release",
                "version": None,
                "archive_sha256": None,
                "manifest_sha256": None,
            },
        ]
        for row in table_rows(archive, "plugin_import_operations"):
            assert row["lease_owner"] == "fixture-lease"
            assert row["progress"] == {"observed": 4}
        [token] = table_rows(archive, "garmin_api_responses")
        assert token["body"] is token["kind"] is token["headers"] is None
        for name in archive.namelist():
            assert CANARY.encode() not in archive.read(name)


async def test_unbounded_dates_and_complete_responses(package_sessions):
    async with package_sessions.begin() as session:
        session.add_all(
            [
                response(1, b"complete synthetic body", request=b"synthetic request", when=EARLY),
                response(2, b"partial synthetic body", when=LATE, complete=False),
                RawHealthDataRejection(
                    id=1,
                    data_type="steps",
                    source="probe",
                    ordinal=0,
                    response_id=2,
                    element_sha256=hashlib.sha256(b'{"x":"\\u0000"}').hexdigest(),
                    element_json=b'{"x":"\\u0000"}',
                ),
                WebhookEvent(payload_hash="e" * 64, raw_json={}, raw_body=b"fixture webhook"),
                WebhookEvent(payload_hash="f" * 64, raw_json={}, raw_body=None),
                GarminTrack(
                    source_sha256="a" * 64,
                    method_version=1,
                    status="ready",
                    samples=b"data",
                    laps=b"",
                    events=b"events",
                    sample_count=1,
                    summary={},
                ),
            ]
        )
        for day in (date.min, date.max):
            session.add(
                DerivedDay(
                    day=day,
                    timezone="UTC",
                    method="fixture",
                    window_start=EARLY,
                    window_stop=LATE,
                    civil_start=EARLY,
                    civil_stop=LATE,
                )
            )
    sink = io.BytesIO()
    async with package_sessions() as session:
        statements = capture_sql(session)
        plan = await export.plan_export(session, export.ExportOptions(), empty_checks)
        await export.export_snapshot(session, sink, export.ExportOptions(), empty_checks)
    assert plan.google_body_bytes == len(
        b"complete synthetic bodypartial synthetic bodysynthetic request"
    )
    assert plan.upper_disk_bytes >= len(sink.getvalue())
    with ZipFile(sink) as archive:
        one, two = table_rows(archive, "raw_api_responses")
        assert [row["fetched_at"] for row in (one, two)] == [
            encode.utc_timestamp(EARLY),
            encode.utc_timestamp(LATE),
        ]
        assert one["complete"] is True and two["complete"] is False
        assert body_bytes(archive, one["request_body"]) == b"synthetic request"
        assert two["request_body"] is None
        assert body_bytes(archive, one["body"]) == b"complete synthetic body"
        assert body_bytes(archive, two["body"]) == b"partial synthetic body"
        [rejection] = table_rows(archive, "raw_health_data_rejections")
        assert body_bytes(archive, rejection["element_json"]) == b'{"x":"\\u0000"}'
        a, b = table_rows(archive, "webhook_events")
        assert body_bytes(archive, a["raw_body"]) == b"fixture webhook" and b["raw_body"] is None
        [track] = table_rows(archive, "garmin_tracks")
        assert [body_bytes(archive, track[key]) for key in ("samples", "laps", "events")] == [
            b"data",
            b"",
            b"events",
        ]
        assert {row["day"] for row in table_rows(archive, "derived_days")} == {
            date.min.isoformat(),
            date.max.isoformat(),
        }
    for table, field in (
        ("raw_api_responses", "body"),
        ("raw_api_responses", "request_body"),
        ("raw_health_data_rejections", "element_json"),
        ("webhook_events", "raw_body"),
        ("garmin_tracks", "samples"),
    ):
        qualified = f"{table}.{field}"
        assert any(f"substr({qualified}," in statement for statement in statements)
        assert not any(
            re.search(rf"(?:SELECT|,)\s*{re.escape(qualified)}\s*(?:AS |,|\n|FROM)", s)
            for s in statements
        )


async def test_broken_pipe_closes_cursor(package_sessions, monkeypatch):
    async with package_sessions.begin() as session:
        session.add(response(1, b"body before pipe failure"))

    active = set()
    original = export._cursor

    @asynccontextmanager
    async def track(*args, **kwargs):
        async with original(*args, **kwargs) as result:
            active.add(id(result))
            try:
                yield result
            finally:
                active.remove(id(result))

    class BrokenBodySink(io.BytesIO):
        def write(self, data):
            if b"body before pipe failure" in bytes(data):
                raise BrokenPipeError
            return super().write(data)

    monkeypatch.setattr(export, "_cursor", track)
    sink = BrokenBodySink()
    async with package_sessions() as session:
        with pytest.raises(BrokenPipeError):
            await export.export_snapshot(session, sink, export.ExportOptions(), empty_checks)
        assert not session.in_transaction()
    assert not active and not sink.closed
    with ZipFile(sink) as archive:
        assert "MANIFEST.json" not in archive.namelist()


def _can_hold_credential(annotation):
    return annotation in (str, bytes, SecretStr, SecretBytes, Path) or any(
        _can_hold_credential(item) for item in get_args(annotation)
    )


def test_credential_settings_are_scanned_or_explicitly_exempt():
    # These settings are selectors, endpoints, locations or other noncredential metadata.
    noncredentials = set(
        """
        healthos_sources healthos_plugin_registry healthos_plugin_code_dir
        healthos_plugin_state_dir healthos_plugin_migration_socket healthos_plugin_dev_dir
        app_env app_host log_level codex_bridge_url app_public_url backup_status_file map_tiles_file
        google_health_base_url google_redirect_uri google_cloud_project_number
        google_health_webhook_endpoint_uri google_health_webhook_subscriber_id
        google_health_webhook_public_key_url extra_data_types enabled_data_types
        reconciliation_weekly_day garmin_device_name apple_receiver_endpoint_uri
        source_precedence_activity source_precedence_health
    """.split()
    )
    # The read-source inventory holds protected service names and network ranges.
    noncredentials.add("healthos_plugin_read_source_inventory")
    # The read-source CA file holds public CA certificates, never a private key (it is refused).
    noncredentials.add("healthos_plugin_read_source_ca_file")
    # Callers can supply credential values they have already loaded from these locations.
    file_locators = {
        "healthos_plugin_secrets_dir",
        "garmin_api_key_file",
        "apple_receiver_token_file",
    }
    candidates = {
        name
        for name, field in Settings.model_fields.items()
        if _can_hold_credential(field.annotation)
    }
    assert candidates - noncredentials - file_locators == set(_CONFIG_VALUES)


@pytest.mark.parametrize("configured_name", _CONFIG_VALUES)
async def test_default_scan_includes_running_credentials(
    package_sessions, export_settings, capsys, configured_name
):
    credential = "invented-" + configured_name + "-value"
    setting = {
        "database_url": f"postgresql://fixture:{credential}@test/db",
        "google_health_webhook_authorization": f"Bearer {credential}",
        "google_token_encryption_keys_old": [credential],
    }.get(configured_name, credential)
    setattr(export_settings, configured_name, setting)
    async with package_sessions.begin() as session:
        session.add(response(1, credential.encode()))
    async with package_sessions() as session:
        await assert_refused_export(session, export.ExportOptions(secrets=ExportSecrets((CANARY,))))
    assert not capsys.readouterr().err


@pytest.mark.parametrize("prefix", ["", "Bearer "])
@pytest.mark.parametrize("encoded", [False, True])
async def test_read_source_bearer_aborts_export(
    package_sessions, export_settings, caplog, prefix, encoded
):
    await prepare(package_sessions, export_settings.healthos_plugin_secrets_dir, approve=False)
    value = (prefix + TOKEN).encode()
    body = base64.b64encode(value) if encoded else value
    async with package_sessions.begin() as session:
        session.add(response(1, body))
    async with package_sessions() as session:
        await assert_refused_export(session, export.ExportOptions())
    assert TOKEN not in caplog.text and body.decode() not in caplog.text


async def test_short_read_source_bearer_is_reported_without_blocking_export(
    package_sessions, export_settings, capsys
):
    root = export_settings.healthos_plugin_secrets_dir
    await prepare(package_sessions, root, approve=False)
    [stored] = (root / "read-sources").glob("*.bearer")
    owner, separator, _ = stored.read_bytes().partition(b"\n")
    token = b"short-token"
    stored.write_bytes(owner + separator + token)

    prefixed = b"Bearer " + token
    wire = b" ".join((token, prefixed, base64.b64encode(token), base64.b64encode(prefixed)))
    async with package_sessions.begin() as session:
        session.add(response(1, wire))
    sink = io.BytesIO()
    async with package_sessions() as session:
        digest = await export.export_snapshot(session, sink, export.ExportOptions(), empty_checks)
    with ZipFile(sink) as archive:
        [row] = table_rows(archive, "raw_api_responses")
        assert body_bytes(archive, row["body"]) == wire
    assert capsys.readouterr().err.splitlines() == [
        "Credential too short to scan / Kimlik bilgisi tarama için çok kısa | "
        "healthos_plugin_secrets_dir",
        f"MANIFEST.json SHA-256 {digest}",
    ]


async def test_short_credentials_are_reported_without_blocking_export(
    package_sessions, export_settings, monkeypatch, capsys
):
    password = "fake"
    token = "fixture-é!"
    assert len(token.encode()) == 11
    set_export_bind_password(package_sessions, monkeypatch, password)
    export_settings.google_health_webhook_authorization = f"Bearer {token}"
    raw = f"{password} Bearer {token}".encode()
    wire = b" ".join((raw, base64.b64encode(raw), raw.hex().encode()))
    async with package_sessions.begin() as session:
        session.add(response(1, wire))
    sink = io.BytesIO()
    async with package_sessions() as session:
        digest = await export.export_snapshot(session, sink, export.ExportOptions(), empty_checks)
    with ZipFile(sink) as archive:
        [row] = table_rows(archive, "raw_api_responses")
        assert body_bytes(archive, row["body"]) == wire
    assert capsys.readouterr().err.splitlines() == [
        "Credential too short to scan / Kimlik bilgisi tarama için çok kısa | database_url",
        "Credential too short to scan / Kimlik bilgisi tarama için çok kısa | "
        "google_health_webhook_authorization",
        f"MANIFEST.json SHA-256 {digest}",
    ]


@pytest.mark.parametrize("encoded", [False, True])
async def test_twelve_byte_credential_blocks_export(package_sessions, export_settings, encoded):
    credential = "fixture-é!!"
    raw = credential.encode()
    assert len(raw) == 12
    export_settings.app_ui_token = credential
    async with package_sessions.begin() as session:
        session.add(response(1, base64.b64encode(raw) if encoded else raw))
    async with package_sessions() as session:
        await assert_refused_export(session, export.ExportOptions())


async def assert_refused_export(session, options, checks=empty_checks):
    sink = io.BytesIO()
    with pytest.raises(CredentialMatch, match=r"^credential_match.*count=1$"):
        await export.export_snapshot(session, sink, options, checks)
    assert not session.in_transaction()
    with ZipFile(sink) as archive:
        assert "MANIFEST.json" not in archive.namelist()


@pytest.mark.parametrize("alphabet", [None, b"-_"])
@pytest.mark.parametrize("alignment", range(3))
@pytest.mark.parametrize("padded", [False, True])
async def test_scan_base64_at_all_alignments(
    package_sessions, monkeypatch, alphabet, alignment, padded
):
    monkeypatch.setattr(encode, "READ_BYTES", 7)
    raw = b"\xfb\xff"[:alignment] + CANARY.encode() + b"\xff"
    encoded = base64.b64encode(raw, altchars=alphabet)
    if not padded:
        encoded = encoded.rstrip(b"=")
    assert CANARY.encode() in base64.b64decode(encoded + b"===", altchars=alphabet)
    async with package_sessions.begin() as session:
        session.add(response(1, b'prefix["' + encoded + b'"]suffix'))
    async with package_sessions() as session:
        await assert_refused_export(session, export.ExportOptions(secrets=ExportSecrets((CANARY,))))


@pytest.mark.parametrize("kind", ["lower_hex", "upper_hex", "nested_json", "utf16", "utf32"])
async def test_scan_encoded_values_across_slices(package_sessions, monkeypatch, kind):
    monkeypatch.setattr(encode, "READ_BYTES", 7)
    hex_value = CANARY.encode().hex()
    # Escape an ASCII character too, so no standard JSON wire spelling is a substring.
    inner = json.dumps({CANARY: 1}, ensure_ascii=True).replace("fixture", r"\u0066ixture")
    wire = {
        "lower_hex": hex_value.encode(),
        "upper_hex": hex_value.upper().encode(),
        "nested_json": json.dumps({"serialized": inner}).encode(),
        "utf16": inner.encode("utf-16"),
        "utf32": inner.encode("utf-32"),
    }[kind]
    assert CANARY.encode() not in wire
    async with package_sessions.begin() as session:
        session.add(response(1, wire))
    async with package_sessions() as session:
        await assert_refused_export(session, export.ExportOptions(secrets=ExportSecrets((CANARY,))))


async def seed_split_chunks(sessions, parts, *, one_stream):
    async with sessions.begin() as session:
        session.add(InstalledPlugin(id="fixture-plugin", registry_identity="fixture-registry"))
        await session.flush()
        for ordinal, piece in enumerate(parts):
            session.add(
                PluginPayloadChunk(
                    stream_id="fixture-stream" if one_stream else f"fixture-stream-{ordinal}",
                    ordinal=ordinal if one_stream else 0,
                    plugin_id="fixture-plugin",
                    channel="fixture",
                    body=piece,
                    sha256=hashlib.sha256(piece).hexdigest(),
                    size_bytes=len(piece),
                )
            )


@pytest.mark.parametrize("encoded", [False, True])
async def test_scan_spans_ordered_chunks_and_zip_segments(package_sessions, monkeypatch, encoded):
    monkeypatch.setattr(writer, "_SEGMENT_BYTES", 7)
    raw = CANARY.encode()
    wire = base64.urlsafe_b64encode(b"a" + raw + b"z") if encoded else raw
    # The stream has no final receipt and the credential crosses both boundaries.
    await seed_split_chunks(package_sessions, (wire[:11], wire[11:]), one_stream=True)
    async with package_sessions() as session:
        await assert_refused_export(session, export.ExportOptions(secrets=ExportSecrets((CANARY,))))


async def test_chunk_scan_resets_at_a_different_stream(package_sessions):
    raw = CANARY.encode()
    await seed_split_chunks(package_sessions, (raw[:11], raw[11:]), one_stream=False)
    sink = io.BytesIO()
    async with package_sessions() as session:
        options = export.ExportOptions(secrets=ExportSecrets((CANARY,)))
        await export.export_snapshot(session, sink, options, empty_checks)
    with ZipFile(sink) as archive:
        rows = table_rows(archive, "plugin_payload_chunks")
        assert [body_bytes(archive, row["body"]) for row in rows] == [raw[:11], raw[11:]]


async def assert_wide_replay(sessions):
    spec = REGISTRY["heart-rate"]
    points = [
        {
            "name": f"fixture-heart/{i}",
            spec.json_key: {
                "sampleTime": {"physicalTime": "2026-01-02T03:04:05Z"},
                "beatsPerMinute": 60 + i,
            },
            "padding": "x" * width,
        }
        for i, width in enumerate((0, 6000))
    ]
    async with sessions.begin() as session:
        stats = await store_page(session, spec, Page(points, None))
        assert stats.normalized == 2
    options = export.ExportOptions(derived=False)
    sink = io.BytesIO()
    async with sessions() as session:
        plan = await export.plan_export(session, options, empty_checks)
        await export.export_snapshot(session, sink, options, empty_checks)
    assert next(item.rows for item in plan.tables if item.name == "heart_rate") == 0
    with ZipFile(sink) as archive:
        assert table_rows(archive, "heart_rate") == []
        assert len(table_rows(archive, "raw_health_data")) == 2


async def test_replay_is_independent_of_unrelated_raw_field_size(package_sessions):
    await assert_wide_replay(package_sessions)


async def test_disk_upper_bound_includes_large_checks_stream(package_sessions):
    async def checks(session, snapshot):
        assert session.in_transaction() and "began_at" in snapshot
        random_bytes = random.Random(72)
        for _ in range(576):
            proof = base64.b64encode(random_bytes.randbytes(64 * 1024)).decode()
            yield encode.encode_row(DAILY, {"proof": proof})

    options = export.ExportOptions()
    sink = Discard()
    async with package_sessions() as session:
        unknown = await export.plan_export(session, options)
        empty = await export.plan_export(session, options, empty_checks)
        plan = await export.plan_export(session, options, checks)
        await export.export_snapshot(session, sink, options, checks)
    assert unknown.upper_disk_bytes is None
    assert empty.upper_disk_bytes < sink.size <= plan.upper_disk_bytes


@pytest.mark.parametrize("failure", ["late_read", "completion", "completion_io"])
async def test_failed_snapshot_never_writes_manifest_or_digest(package_sessions, capsys, failure):
    async def checks(session, snapshot):
        yield encode.encode_row(DAILY, {"proof": "synthetic evidence"})
        if failure == "late_read":
            await session.execute(text("SELECT * FROM nonexistent_fixture_table"))

    def fail_completion(_session):
        if failure == "completion_io":
            raise OSError("transaction completion failed")
        raise SQLAlchemyError("transaction completion failed")

    sink = io.BytesIO()
    async with package_sessions() as session:
        if failure != "late_read":
            event.listen(session.sync_session, "before_commit", fail_completion)
        if failure == "completion_io":
            expected = pytest.raises(OSError, match="transaction completion")
        else:
            expected = pytest.raises(export.SnapshotExportError, match="^Export snapshot failed /")
        with expected:
            await export.export_snapshot(session, sink, export.ExportOptions(), checks)
        assert not session.in_transaction()
    assert not capsys.readouterr().err
    with ZipFile(sink) as archive:
        assert "MANIFEST.json" not in archive.namelist()
