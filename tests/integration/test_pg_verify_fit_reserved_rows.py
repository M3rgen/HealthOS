"""`healthos verify`'s FIT-name diagnosis on PostgreSQL: bodies read back from real jsonb.

A real FIT import stores its file and records under the reserved names; rows inserted under the
same names without that shape (as, for example, an extra data type would store them) are
counted, and nothing else changes. All values are invented.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from fit_factory import activity
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from typer.testing import CliRunner

from app.core.fit import FIT_EXERCISE, FIT_FILE, FIT_HEART_RATE
from app.core.normalization import payload_hash
from app.models.state import RawHealthData
from app.services.providers.fit_import import import_fit
from app.services.providers.fit_records import parse_fit

pytestmark = pytest.mark.integration

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
NOT_FIT = {"dataSource": {"platform": "GOOGLE"}, "value": {"synthetic": -0.0}}
SECRET = "synthetic-private-marker"


def _row(data_type: str, idx: int) -> RawHealthData:
    return RawHealthData(
        google_data_point_id=f"{SECRET}-{idx}",
        data_type=data_type,
        raw_json=NOT_FIT,
        payload_hash=payload_hash(NOT_FIT),
        first_seen_at=STAMP,
        last_seen_at=STAMP,
    )


def _seed(database_url: str) -> None:
    async def go():
        engine = create_async_engine(database_url, poolclass=NullPool)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with sessions.begin() as session:
                await import_fit(session, parse_fit(activity()))
            async with sessions.begin() as session:
                session.add_all(
                    [
                        _row(FIT_FILE.name, 0),
                        _row(FIT_EXERCISE.name, 1),
                        _row(FIT_HEART_RATE.name, 2),
                        _row(FIT_HEART_RATE.name, 3),
                        _row("garmin-fit-synthetic", 4),
                    ]
                )
        finally:
            await engine.dispose()

    asyncio.run(go())


def _verify(database_url: str, monkeypatch):
    from app.cli import main as cli  # imports the app engine: after DATABASE_URL is set

    engine = create_async_engine(database_url, poolclass=NullPool)
    monkeypatch.setattr(cli, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    try:
        return CliRunner().invoke(cli.app, ["verify"])
    finally:
        asyncio.run(engine.dispose())


def test_verify_counts_reserved_rows_without_a_fit_body(database_url, migrated, monkeypatch):
    _seed(database_url)
    result = _verify(database_url, monkeypatch)
    assert result.exit_code == 0, result.output
    counted = [
        line.split(" without the expected FIT structure: ")[0].removeprefix("note: raw records ")
        + ": "
        + line.split(" without the expected FIT structure: ")[1].split(";")[0]
        for line in result.stderr.splitlines()
        if line.startswith("note: raw records under")
    ]
    # The import's own rows are shaped; only the inserted ones are counted, per reserved name.
    assert counted == [
        "under the FIT-reserved type garmin-fit-file: 1",
        "under the FIT-reserved type garmin-fit-exercise: 1",
        "under the FIT-reserved type garmin-fit-heart-rate: 2",
        "under another name of the FIT namespace (garmin-fit, garmin-fit-*): 1",
    ]
    assert SECRET not in result.output
    assert "garmin-fit-synthetic" not in result.output
