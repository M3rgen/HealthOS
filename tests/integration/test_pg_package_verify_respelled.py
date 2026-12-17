"""The standalone verifier accepts records whose numbers PostgreSQL jsonb respelled.

The writers hash a record before jsonb stores it; jsonb then prints ``-0.0`` as ``0.0`` and
``1e+16`` as ``10000000000000000``, and the export keeps that stored text. The verifier passes
such a record only when a bounded writer spelling reproduces its digest, and counts it; a
record changed beside such a number is still refused as ``source``. All values are invented.
"""

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import Text, cast, insert, literal, select
from sqlalchemy.dialects.postgresql import JSONB
from support.raw_versions import SPEC, heart_rate, store
from test_package_export import CONFIGURED_DB, set_export_bind_password
from test_package_export import export_settings as export_settings
from test_package_verify_export import run_cli, snapshot, verified

from app.apple.records import body_digest
from app.core.normalization import payload_hash
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminRawRecord
from app.models.state import RawHealthData
from scripts import verify_package as verifier

pytestmark = pytest.mark.integration

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
ZERO = "users/1/dataTypes/heart-rate/dataPoints/synthetic-package-zero"
LARGE = "users/1/dataTypes/heart-rate/dataPoints/synthetic-package-large"
WRITTEN = {"nested": [-0.0, 1e16], "label": "synthetic"}


@pytest.fixture(autouse=True)
def fixed_export_bind_password(pg_sessions, monkeypatch):
    set_export_bind_password(pg_sessions, monkeypatch, CONFIGURED_DB)


@pytest.fixture
def script(tmp_path):
    copy = tmp_path / "verify_package.py"
    shutil.copyfile(Path(verifier.__file__), copy)
    return copy


async def _respelled_archive(sessions) -> None:
    # Google through its writer; the -0.0 record's first payload moves into history.
    await store(
        sessions,
        heart_rate(60, ZERO) | {"syntheticOffset": -0.0},
        heart_rate(70, LARGE) | {"syntheticScale": 1e16},
    )
    await store(sessions, heart_rate(61, ZERO) | {"syntheticOffset": -0.0})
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
                    key="synthetic-package",
                    first_seen_at=STAMP,
                    body=WRITTEN,
                    body_sha256=digest(WRITTEN),
                )
            )
    async with sessions() as session:
        kept = await session.scalar(
            select(cast(GarminRawRecord.body, Text)).where(
                GarminRawRecord.key == "synthetic-package"
            )
        )
    # jsonb really respelled both numbers.
    assert kept == '{"label": "synthetic", "nested": [0.0, 10000000000000000]}'


@pytest.mark.timeout(300)
async def test_respelled_records_verify_and_are_counted(pg_sessions, script, tmp_path):
    await _respelled_archive(pg_sessions)
    path = tmp_path / "respelled.zip"
    digest = await snapshot(pg_sessions, path)
    stdout = await verified(script, path, digest)
    # Google: both current rows and the earlier version; Garmin and Apple: one record each.
    assert "Records verified after respelling / Yeniden yazımla doğrulanan kayıtlar 5" in stdout


@pytest.mark.timeout(300)
async def test_changed_record_beside_a_respelled_number_is_refused(pg_sessions, script, tmp_path):
    await _respelled_archive(pg_sessions)
    changed = heart_rate(90, ZERO + "-changed") | {"syntheticOffset": 0.0}
    async with pg_sessions.begin() as session:
        await session.execute(
            insert(RawHealthData).values(
                google_data_point_id=ZERO + "-changed",
                data_type=SPEC.name,
                raw_json=cast(literal(json.dumps(changed), Text), JSONB),
                payload_hash=payload_hash(heart_rate(91, ZERO + "-changed")),
                first_seen_at=STAMP,
                last_seen_at=STAMP,
            )
        )
    path = tmp_path / "changed.zip"
    digest = await snapshot(pg_sessions, path)
    result = await run_cli(script, path, digest)
    assert result.returncode == 1 and not result.stdout
    assert result.stderr.startswith("source | "), result.stderr
