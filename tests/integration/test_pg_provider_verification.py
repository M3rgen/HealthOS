"""Measure the live digest passes on separate PostgreSQL archive sizes."""

import asyncio
import json
import random
import sys
from datetime import UTC, datetime

import pytest
from sqlalchemy import insert, text
from support import peak_rss

from app.apple.records import body_digest
from app.core.normalization import payload_hash
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminRawRecord
from app.services.archive.provider_verification import verify_providers

pytestmark = pytest.mark.integration

_SEED = """
    SELECT i, CAST(:body AS bytea) || int4send(i) AS data
    FROM generate_series(CAST(:low AS integer), CAST(:high AS integer)) AS i
"""
_GARMIN = """
    INSERT INTO garmin_api_responses
      (fetched_at, kind, method, path, request_sha256, attempt, status_code,
       headers, body, body_sha256, body_size, complete)
    SELECT now(), 'daily', 'GET', '/fixture', repeat('a',64), 0, 200,
           '{}', data, encode(sha256(data),'hex'), length(data), true
    FROM seed
"""
_APPLE = """
    INSERT INTO apple_payloads (received_at, channel, headers, body, body_sha256, body_size)
    SELECT now(), 'hae', '{}', data, encode(sha256(data),'hex'), length(data)
    FROM seed
"""
_CHUNKS = """
    INSERT INTO plugin_payload_chunks
      (stream_id, ordinal, plugin_id, channel, body, sha256, size_bytes)
    SELECT 'stream-' || i, ordinal, 'synthetic-plugin', 'synthetic', part,
           encode(sha256(part),'hex'), length(part)
    FROM seed CROSS JOIN generate_series(0,1) AS ordinal
    CROSS JOIN LATERAL (SELECT data || int4send(ordinal) AS part) AS chunk
"""
_RECEIPTS = """
    INSERT INTO plugin_payloads
      (id, stream_id, plugin_id, channel, source, media_type, headers,
       body_sha256, body_size, complete)
    SELECT 'stream-' || i, 'stream-' || i, 'synthetic-plugin', 'synthetic', 'fixture',
           'application/octet-stream', '{}',
           encode(sha256(data || int4send(0) || data || int4send(1)),'hex'),
           2 * (length(data) + 4), true
    FROM seed
"""
_PROBE = """
import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from time import perf_counter
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db.dialect import database
from app.services.archive.provider_verification import verify_providers


async def main():
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with AsyncSession(engine) as session:
            adapter = database(session)
            readonly = adapter.readonly

            @asynccontextmanager
            async def observe(session, *, repeatable):
                async with readonly(session, repeatable=repeatable):
                    options = (await session.execute(text(
                        "SELECT current_setting('transaction_read_only'), "
                        "current_setting('transaction_isolation')"
                    ))).one()
                    assert tuple(options) == ("on", "repeatable read")
                    yield

            with patch.object(adapter, "readonly", observe):
                start = perf_counter()
                counts = await verify_providers(session)
                seconds = perf_counter() - start
        print(json.dumps({
            "counts": {key: [item.checked, item.unavailable, item.mismatches]
                       for key, item in counts.items()},
            "rss_bytes": own_peak_rss(),
            "seconds": seconds,
        }))
    finally:
        await engine.dispose()


asyncio.run(main())
"""


async def _seed(pg_sessions, body, low, high):
    async with pg_sessions.begin() as session:
        for statement in (_GARMIN, _APPLE, _CHUNKS, _RECEIPTS):
            await session.execute(
                text(f"WITH seed AS ({_SEED}) {statement}"),
                {
                    "body": body,
                    "low": low,
                    "high": high,
                },
            )


async def _probe():
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        # The probe's own peak: on Linux ru_maxrss also carries the test worker's (peak_rss).
        peak_rss.SOURCE + _PROBE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=120)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, "Verifier probe failed against the disposable database"
    return json.loads(stdout)


async def test_large_archive_bounded_scan(pg_sessions):
    """Compare fresh processes so each peak measures only one archive size."""
    async with pg_sessions.begin() as session:
        await session.execute(
            text(
                "INSERT INTO installed_plugins (id, registry_identity, state) "
                "VALUES ('synthetic-plugin', 'fixture', 'disabled')"
            )
        )
    body = random.Random(42).randbytes(1024 * 1024 - 9)
    size = 8
    await _seed(pg_sessions, body, 1, size)
    small = await _probe()
    await _seed(pg_sessions, body, size + 1, 10 * size)
    large = await _probe()
    for stats, rows in ((small, size), (large, 10 * size)):
        assert stats["counts"] == {
            "Garmin": [rows, 0, 0],
            "Apple": [rows, 0, 0],
            "Plugin/Eklenti": [3 * rows, 0, 0],
        }
    print({"N": small, "10N": large})
    assert large["rss_bytes"] - small["rss_bytes"] <= 16 * 1024 * 1024
    assert large["seconds"] <= 15 * small["seconds"]


async def test_jsonb_number_formatting_and_real_record_mismatches(pg_sessions):
    respelled = [-0.0, 1e16, -1e16, 1.5e300, 1.7976931348623157e308]
    cases = [(value, value) for value in [*respelled, 0.0, 10**16]] + [
        (10**16 - 2, 10**16 - 1),
        ({"before": 0}, {"after": 0}),
        ("1.0", "0.0"),
    ]
    async with pg_sessions.begin() as session:
        for model, digest, fields in (
            (GarminRawRecord, payload_hash, {"kind": "synthetic"}),
            (
                AppleRawRecord,
                body_digest,
                {"channel": "hae", "kind": "hae-metric", "type": "synthetic"},
            ),
        ):
            await session.execute(
                insert(model),
                [
                    dict(
                        fields,
                        key=f"fixture-{idx}",
                        first_seen_at=datetime(2026, 1, 1, tzinfo=UTC),
                        body={"nested": [stored]},
                        body_sha256=digest({"nested": [original]}),
                    )
                    for idx, (original, stored) in enumerate(cases)
                ],
            )

    async with pg_sessions() as session:
        results = await verify_providers(session)
    for family in ("Garmin", "Apple"):
        checks = results[family]
        assert (checks.checked, checks.unavailable, checks.mismatches, checks.unreproducible) == (
            5,
            0,
            3,
            5,
        )
        assert checks.diagnostics == [f"{family} record-digest #{idx}" for idx in (3, 4, 5)]
