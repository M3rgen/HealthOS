"""Prove concurrent appends cannot enter a PostgreSQL package between the passes."""

import io
import json
import shutil
from contextlib import aclosing
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from sqlalchemy import func, select, text
from test_package_export import (
    CANARY,
    CONFIGURED_DB,
    DAILY,
    assert_refused_export,
    assert_wide_replay,
    body_bytes,
    response,
    seed_split_chunks,
    set_export_bind_password,
    table_rows,
)
from test_package_export import export_settings as export_settings
from test_package_verify import rewrite, sha
from test_package_verify_export import SIGNED_ZERO_BODY, change_table, run_cli, snapshot, verified

from app.services.archive.package import encode, export, writer
from app.services.archive.package.privacy import ExportSecrets
from app.sync.webhook_processing import WebhookBatchProcessor
from scripts import verify_package

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def fixed_export_bind_password(pg_sessions, monkeypatch):
    set_export_bind_password(pg_sessions, monkeypatch, CONFIGURED_DB)


async def test_concurrent_append_is_outside_export_snapshot(pg_sessions, monkeypatch):
    async with pg_sessions.begin() as session:
        session.add(response(1, b"before repeatable read"))

    original = export._rows
    passes = 0

    async def append_between(read, projection):
        nonlocal passes
        if projection.schema.name == "raw_api_responses":
            passes += 1
            if passes == 2:
                async with pg_sessions.begin() as other:
                    other.add(response(2, b"after repeatable read"))
        async with aclosing(original(read, projection)) as rows:
            async for row in rows:
                yield row

    async def checks(session, snapshot):
        assert snapshot["isolation"] == "repeatable read, read only"
        assert await session.scalar(text("SHOW transaction_isolation")) == "repeatable read"
        assert await session.scalar(text("SHOW transaction_read_only")) == "on"
        assert (
            await session.scalar(select(func.count()).select_from(text("raw_api_responses"))) == 1
        )
        yield encode.encode_row(DAILY, {"proof": "same snapshot"})

    monkeypatch.setattr(export, "_rows", append_between)
    sink = io.BytesIO()
    async with pg_sessions() as session:
        await export.export_snapshot(session, sink, export.ExportOptions(), checks)
        assert not session.in_transaction()
        assert (
            await session.scalar(select(func.count()).select_from(text("raw_api_responses"))) == 2
        )
    assert passes == 2
    with ZipFile(sink) as archive:
        [row] = table_rows(archive, "raw_api_responses")
        assert row["id"] == 1 and body_bytes(archive, row["body"]) == b"before repeatable read"
        assert b"same snapshot" in archive.read("checks/daily.jsonl")


async def test_wide_replay_inputs_on_postgresql(pg_sessions):
    await assert_wide_replay(pg_sessions)


async def test_split_plugin_chunk_scan_on_postgresql(pg_sessions, monkeypatch):
    monkeypatch.setattr(writer, "_SEGMENT_BYTES", 7)
    raw = CANARY.encode()
    await seed_split_chunks(pg_sessions, (raw[:11], raw[11:]), one_stream=True)
    async with pg_sessions() as session:
        await assert_refused_export(session, export.ExportOptions(secrets=ExportSecrets((CANARY,))))


async def test_verifier_matches_signed_zero_to_postgresql_storage(pg_sessions, tmp_path):
    incremental = SimpleNamespace(specs={})
    processor = WebhookBatchProcessor(pg_sessions, incremental, set())
    result = await processor.ingest_verified(SIGNED_ZERO_BODY, json.loads(SIGNED_ZERO_BODY))
    assert result.element_count == 1
    script = tmp_path / "verify_package.py"
    shutil.copyfile(Path(verify_package.__file__), script)
    path = tmp_path / "signed-zero.zip"
    digest = await snapshot(pg_sessions, path)
    with ZipFile(path) as archive:
        [notification] = table_rows(archive, "webhook_notifications")
        observed = json.dumps(notification["raw_json"])
        assert "-0.0" not in observed
    await verified(script, path, digest)
    rewrite(
        path,
        lambda members, manifest: change_table(members, manifest, "webhook_batch_items", 0, None),
    )
    with ZipFile(path) as archive:
        damaged_digest = sha(archive.read("MANIFEST.json"))
    damaged = await run_cli(script, path, damaged_digest)
    assert damaged.returncode == 1 and damaged.stderr.startswith("source | ")
