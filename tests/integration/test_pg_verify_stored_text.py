"""`healthos verify` judges a stored jsonb body from its text, not from decoded floats.

PostgreSQL numeric keeps every decimal digit of a stored number; a decoder that reads it as a
Python float rounds it to the nearest double. A stored body changed in a digit past double
precision then decodes to the writer's value. Each row here is inserted as decimal TEXT cast to
jsonb (never a float fixture), so the database holds exactly the changed decimal. All values
are invented.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import Text, cast, insert, literal, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from support.raw_versions import SPEC, heart_rate, store
from typer.testing import CliRunner

from app.apple.records import body_digest
from app.core.normalization import payload_hash
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminRawRecord
from app.models.state import RawHealthData
from scripts import restore_archive as restore
from scripts.recovery_resources import RecoveryError

pytestmark = pytest.mark.integration

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
WRITTEN = "1.0000000000000002"
# Another decimal that rounds to the same double: only the text tells them apart.
CHANGED = "1.0000000000000003"
# A positive number below the smallest double: a float decoder reads it as 0.0.
TINY = "0." + "0" * 323 + "1"
POINT = "users/1/dataTypes/heart-rate/dataPoints/synthetic-text-{}"


def _point(label: str) -> str:
    return POINT.format(label)


def _body(label: str, **extra: object) -> dict:
    return heart_rate(70, _point(label)) | extra


def _text(body: dict, *replacements: tuple[str, str]) -> str:
    stored = json.dumps(body)
    for written, changed in replacements:
        assert stored.count(written) == 1
        stored = stored.replace(written, changed)
    return stored


def _jsonb(stored: str):
    return cast(cast(literal(stored, Text), Text), JSONB)


def _run(database_url: str, work) -> None:
    async def go():
        engine = create_async_engine(database_url, poolclass=NullPool)
        try:
            await work(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    asyncio.run(go())


async def _current(sessions, label: str, stored: str, written: dict) -> None:
    async with sessions.begin() as session:
        await session.execute(
            insert(RawHealthData).values(
                google_data_point_id=_point(label),
                data_type=SPEC.name,
                raw_json=_jsonb(stored),
                payload_hash=payload_hash(written),
                first_seen_at=STAMP,
                last_seen_at=STAMP,
            )
        )
    async with sessions() as session:
        kept = await session.scalar(
            text(
                "SELECT CAST(raw_json AS text) FROM raw_health_data "
                "WHERE google_data_point_id = :point"
            ),
            {"point": _point(label)},
        )
    # The database holds the inserted decimal, not a rounded double.
    assert json.loads(kept) == json.loads(stored)
    for number in (CHANGED, TINY):
        assert (number in kept) == (number in stored)


async def _history(sessions, label: str, stored: str, written: dict) -> None:
    """The row as inserted becomes version 1 when the writer stores a later payload."""
    await _current(sessions, label, stored, written)
    await store(sessions, heart_rate(99, _point(label)))


def _verify(database_url: str, monkeypatch):
    from app.cli import main as cli  # imports the app engine: after DATABASE_URL is set

    engine = create_async_engine(database_url, poolclass=NullPool)
    monkeypatch.setattr(cli, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    try:
        return CliRunner().invoke(cli.app, ["verify"])
    finally:
        asyncio.run(engine.dispose())


def _drill(database_url: str, monkeypatch) -> int | None:
    """The restore drill's core verification; its verify job runs ``healthos verify``."""

    def job(task, **kwargs):
        if task.role == "release":
            return b'[["rev_fixture"], ["raw_health_data"], []]'
        if task.role == "verify":
            result = _verify(database_url, monkeypatch)
            if result.exit_code:
                raise subprocess.CalledProcessError(result.exit_code, task.program)
            return result.stdout.encode()
        return b""

    def query(statement):
        if statement == restore.RELATIONS_SQL:
            return '[{"schema": "public", "name": "raw_health_data", "supported": true}]'
        return '["rev_fixture"]'

    credentials = restore.Credentials("drill-owner-fixture", "drill-runtime-fixture")
    target = SimpleNamespace(job=job, sql=query, resume_autovacuum=lambda: None)
    return restore.verify_core(target, ["rev_fixture"], credentials)


def _google_line(stdout: str) -> str | None:
    return next((line for line in stdout.splitlines() if line.startswith("Google: ")), None)


def _refused(database_url: str, monkeypatch) -> None:
    with pytest.raises(RecoveryError) as raised:
        _drill(database_url, monkeypatch)
    assert raised.value.reason == "verify_failed"


def _no_value(result) -> None:
    for number in (WRITTEN, CHANGED, TINY):
        assert number not in result.output


def test_changed_current_google_body_is_a_mismatch(database_url, migrated, monkeypatch) -> None:
    written = {
        "direct": _body("direct", syntheticScale=float(WRITTEN)),
        "zero": _body("zero", syntheticOffset=-0.0, syntheticScale=float(WRITTEN)),
        "tiny": _body("tiny", syntheticOffset=-0.0),
    }

    async def seed(sessions):
        # One digit changed, nothing respelled: a float decoder hashes the writer's body.
        await _current(
            sessions, "direct", _text(written["direct"], (WRITTEN, CHANGED)), written["direct"]
        )
        # The same change beside the zero jsonb respells: only flipping the zero is left.
        await _current(
            sessions,
            "zero",
            _text(written["zero"], ("-0.0", "0.0"), (WRITTEN, CHANGED)),
            written["zero"],
        )
        # A positive number in decimal form where the writer had -0.0.
        await _current(sessions, "tiny", _text(written["tiny"], ("-0.0", TINY)), written["tiny"])

    _run(database_url, seed)
    result = _verify(database_url, monkeypatch)
    assert result.exit_code == 1, result.output
    found = sorted(line for line in result.stderr.splitlines() if "payload hash mismatch" in line)
    assert found == sorted(
        f"payload hash mismatch: {SPEC.name}/{_point(label)}"
        for label in ("direct", "tiny", "zero")
    )
    assert "verified after respelling" not in result.stdout
    _no_value(result)
    _refused(database_url, monkeypatch)


def test_changed_earlier_google_version_is_a_mismatch(database_url, migrated, monkeypatch) -> None:
    written = {
        "old-direct": _body("old-direct", syntheticScale=float(WRITTEN)),
        "old-zero": _body("old-zero", syntheticOffset=-0.0, syntheticScale=float(WRITTEN)),
        "old-tiny": _body("old-tiny", syntheticOffset=-0.0),
    }

    async def seed(sessions):
        await _history(
            sessions,
            "old-direct",
            _text(written["old-direct"], (WRITTEN, CHANGED)),
            written["old-direct"],
        )
        await _history(
            sessions,
            "old-zero",
            _text(written["old-zero"], ("-0.0", "0.0"), (WRITTEN, CHANGED)),
            written["old-zero"],
        )
        await _history(
            sessions, "old-tiny", _text(written["old-tiny"], ("-0.0", TINY)), written["old-tiny"]
        )
        async with sessions() as session:
            moved = await session.scalar(text("SELECT count(*) FROM raw_health_data_versions"))
        assert moved == 3

    _run(database_url, seed)
    result = _verify(database_url, monkeypatch)
    assert result.exit_code == 1, result.output
    found = sorted(
        line.split(" (history id")[0]
        for line in result.stderr.splitlines()
        if "version payload hash mismatch" in line
    )
    assert found == sorted(
        f"version payload hash mismatch: {SPEC.name}/{_point(label)} version 1"
        for label in ("old-direct", "old-tiny", "old-zero")
    )
    assert "verified after respelling" not in result.stdout
    _no_value(result)
    _refused(database_url, monkeypatch)


def test_honest_negative_zero_is_still_verified_after_respelling(
    database_url, migrated, monkeypatch
) -> None:
    current = _body("honest", syntheticOffset=-0.0, syntheticScale=float(WRITTEN))
    earlier = _body("honest-old", syntheticOffset=-0.0, syntheticScale=float(WRITTEN))

    async def seed(sessions):
        # What the writer sent: its text, the zero as jsonb keeps it, every other digit as is.
        await _current(sessions, "honest", _text(current, ("-0.0", "0.0")), current)
        await _history(sessions, "honest-old", _text(earlier, ("-0.0", "0.0")), earlier)

    _run(database_url, seed)
    result = _verify(database_url, monkeypatch)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0].startswith("Verified 1 raw records, 0 earlier versions")
    assert _google_line(result.stdout) == (
        "Google: checked / denetlenen 1, unavailable / erişilemeyen 0, "
        "mismatches / uyuşmazlık 0, verified after respelling / yeniden yazımla doğrulanan 2"
    )
    assert _drill(database_url, monkeypatch) == 0


def test_changed_garmin_and_apple_bodies_are_mismatches(
    database_url, migrated, monkeypatch
) -> None:
    written = {"nested": [float(WRITTEN)]}
    stored = _text(written, (WRITTEN, CHANGED))

    async def seed(sessions):
        async with sessions.begin() as session:
            for model, digest, fields in (
                (GarminRawRecord, payload_hash, {"kind": "synthetic"}),
                (
                    AppleRawRecord,
                    body_digest,
                    {"channel": "hae", "kind": "hae-metric", "type": "synthetic"},
                ),
            ):
                await session.execute(
                    insert(model).values(
                        **fields,
                        key="synthetic-text",
                        first_seen_at=STAMP,
                        body=_jsonb(stored),
                        body_sha256=digest(written),
                    )
                )

    _run(database_url, seed)
    result = _verify(database_url, monkeypatch)
    assert result.exit_code == 1, result.output
    for family in ("Garmin", "Apple"):
        assert (
            f"{family}: checked / denetlenen 1, unavailable / erişilemeyen 0, "
            "mismatches / uyuşmazlık 1"
        ) in result.stdout.splitlines()
        assert f"{family} record-digest #1" in result.stderr
    _no_value(result)
    _refused(database_url, monkeypatch)


async def _adopted_zero(sessions) -> None:
    from app.models.plugin_archive import PluginLegacyArchive
    from app.models.plugins import InstalledPlugin

    written = _body("adopted", syntheticOffset=-0.0)
    await store(sessions, written)
    async with sessions.begin() as session:
        await session.execute(
            insert(InstalledPlugin), {"id": "synthetic-plugin", "registry_identity": "fixture"}
        )
        raw_id = await session.scalar(
            text("SELECT id FROM raw_health_data WHERE google_data_point_id = :point"),
            {"point": _point("adopted")},
        )
        session.add(
            PluginLegacyArchive(
                id="synthetic-mapping",
                plugin_id="synthetic-plugin",
                evidence_type="record",
                legacy_table="raw_health_data",
                legacy_pk=str(raw_id),
                channel="synthetic",
                kind="synthetic",
                source_key="synthetic-adopted",
                content_hash=payload_hash(written),
                canonical_record_id="legacy:synthetic-adopted",
                verified_count=1,
                verified_sha256=payload_hash(written),
            )
        )


def test_adopted_evidence_over_a_respelled_record_verifies(
    database_url, migrated, monkeypatch
) -> None:
    # The record check reproduces the digest only after respelling the zero; adopted evidence
    # over the same row takes the same bounded writer spellings and counts it the same way.
    _run(database_url, _adopted_zero)
    result = _verify(database_url, monkeypatch)
    assert result.exit_code == 0, result.output
    assert (
        "Plugin/Eklenti: checked / denetlenen 0, unavailable / erişilemeyen 0, "
        "mismatches / uyuşmazlık 0, verified after respelling / yeniden yazımla doğrulanan 1"
    ) in result.stdout.splitlines()
