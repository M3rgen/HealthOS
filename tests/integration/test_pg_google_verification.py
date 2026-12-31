"""`healthos verify` and the drill's verify stage on Google records after a real jsonb round trip.

The Google writer hashes each record before PostgreSQL stores it; jsonb then reads ``-0.0``
back as ``0.0`` and ``1e+16`` as ``10000000000000000``. A record that one of those respellings
reproduces is counted as verified after respelling; one with too many such numbers to try as
not tried; neither is an error. Any other difference, also beside or by adding such a
number, is a mismatch. All values are invented.
"""

from __future__ import annotations

import asyncio
import subprocess
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from support.raw_versions import SPEC, heart_rate, store
from typer.testing import CliRunner

from app.models.state import RawHealthData
from app.parsers.common import payload_hash
from scripts import restore_archive as restore
from scripts.recovery_resources import RecoveryError

pytestmark = pytest.mark.integration

ZERO = "users/1/dataTypes/heart-rate/dataPoints/synthetic-zero"
LARGE = "users/1/dataTypes/heart-rate/dataPoints/synthetic-large"
PLAIN = "users/1/dataTypes/heart-rate/dataPoints/synthetic-plain"
CHANGED = "users/1/dataTypes/heart-rate/dataPoints/synthetic-changed"
ADDED_ZERO = "users/1/dataTypes/heart-rate/dataPoints/synthetic-added-zero"
HELD_ZERO = "users/1/dataTypes/heart-rate/dataPoints/synthetic-held-zero"
UNTRIED = "users/1/dataTypes/heart-rate/dataPoints/synthetic-untried"
STAMP = datetime(2026, 1, 1, tzinfo=UTC)


def _with(bpm: int, name: str, **extra: object) -> dict:
    return heart_rate(bpm, name) | extra


def _run(database_url: str, work) -> None:
    async def go():
        engine = create_async_engine(database_url, poolclass=NullPool)
        try:
            await work(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    asyncio.run(go())


async def _sound_archive(sessions) -> None:
    # Through the Google writer: the digests are taken before jsonb stores the records.
    await store(
        sessions,
        _with(60, ZERO, syntheticOffset=-0.0),
        _with(70, LARGE, syntheticScale=1e16),
        _with(80, PLAIN, syntheticOffset=0.5),
    )
    # A later payload moves the -0.0 version into raw_health_data_versions (real trigger).
    await store(sessions, _with(61, ZERO, syntheticOffset=-0.0))
    async with sessions() as session:
        spelled = (
            await session.execute(
                text(
                    "SELECT v.raw_json ->> 'syntheticOffset', r.raw_json ->> 'syntheticScale' "
                    "FROM raw_health_data_versions v, raw_health_data r "
                    "WHERE v.google_data_point_id = :zero AND r.google_data_point_id = :large"
                ),
                {"zero": ZERO, "large": LARGE},
            )
        ).one()
    # The round trip really respelled both numbers.
    assert tuple(spelled) == ("0.0", "10000000000000000")


def _inserted(name: str, stored: dict, written: dict) -> RawHealthData:
    return RawHealthData(
        google_data_point_id=name,
        data_type=SPEC.name,
        raw_json=stored,
        payload_hash=payload_hash(written),
        first_seen_at=STAMP,
        last_seen_at=STAMP,
    )


async def _changed_records(sessions) -> None:
    # Inserting is what the archive allows; each digest belongs to another payload.
    async with sessions.begin() as session:
        session.add_all(
            [
                _inserted(CHANGED, _with(91, CHANGED), _with(90, CHANGED)),
                # The review's tamper: 72 changed to 180 and "x": 0.0 added.
                _inserted(ADDED_ZERO, _with(180, ADDED_ZERO, x=0.0), _with(72, ADDED_ZERO)),
                # A changed value beside a zero jsonb really respelled.
                _inserted(
                    HELD_ZERO,
                    _with(65, HELD_ZERO, syntheticOffset=-0.0),
                    _with(64, HELD_ZERO, syntheticOffset=-0.0),
                ),
            ]
        )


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


def _google_line(stdout: str) -> str:
    return next(line for line in stdout.splitlines() if line.startswith("Google: "))


def test_sound_google_archive_with_respelled_numbers_verifies(
    database_url, migrated, monkeypatch
) -> None:
    _run(database_url, _sound_archive)
    result = _verify(database_url, monkeypatch)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0].startswith("Verified 1 raw records, 0 earlier versions")
    # Each respelling reproduced its digest: proven, counted apart, nothing unprovable.
    assert _google_line(result.stdout) == (
        "Google: checked / denetlenen 1, unavailable / erişilemeyen 0, "
        "mismatches / uyuşmazlık 0, verified after respelling / yeniden yazımla doğrulanan 3"
    )
    assert "Veritabanı" not in result.stdout  # neither note
    assert "mismatch" not in result.stderr
    # The drill passes and has no count to print.
    assert _drill(database_url, monkeypatch) == 0


async def _untried_record(sessions) -> None:
    # Through the writer: more -0.0 than the respelling rule tries.
    await store(sessions, _with(75, UNTRIED, syntheticOffsets=[-0.0] * 9))


def test_record_with_too_many_respelled_numbers_is_not_tried(
    database_url, migrated, monkeypatch
) -> None:
    _run(database_url, _sound_archive)
    _run(database_url, _untried_record)
    result = _verify(database_url, monkeypatch)
    assert result.exit_code == 0, result.output
    assert _google_line(result.stdout) == (
        "Google: checked / denetlenen 1, unavailable / erişilemeyen 0, "
        "mismatches / uyuşmazlık 0, not tried, more than 8 respellable numbers / denenmedi, "
        "8'den çok yeniden yazılabilir sayı 1, "
        "verified after respelling / yeniden yazımla doğrulanan 3"
    )
    assert "böyle 8'den çok sayı taşıyan kayıtlar denenmedi" in result.stdout
    assert "cannot be reproduced" not in result.stdout
    # The drill passes and reads only the untried record.
    assert _drill(database_url, monkeypatch) == 1


def test_changed_google_records_fail_with_or_without_a_zero(
    database_url, migrated, monkeypatch
) -> None:
    _run(database_url, _sound_archive)
    _run(database_url, _changed_records)
    result = _verify(database_url, monkeypatch)
    assert result.exit_code == 1, result.output
    found = [line for line in result.stderr.splitlines() if "payload hash mismatch" in line]
    assert sorted(found) == sorted(
        f"payload hash mismatch: {SPEC.name}/{name}" for name in (CHANGED, ADDED_ZERO, HELD_ZERO)
    )
    assert _google_line(result.stdout) == (
        "Google: checked / denetlenen 4, unavailable / erişilemeyen 0, "
        "mismatches / uyuşmazlık 3, verified after respelling / yeniden yazımla doğrulanan 3"
    )
    with pytest.raises(RecoveryError) as raised:
        _drill(database_url, monkeypatch)
    assert raised.value.reason == "verify_failed"
