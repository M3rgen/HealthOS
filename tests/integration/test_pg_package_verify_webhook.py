"""The standalone verifier accepts signed webhook batches exported from PostgreSQL."""

import shutil
from pathlib import Path

import pytest
from test_package_export import CONFIGURED_DB, set_export_bind_password
from test_package_export import export_settings as export_settings
from test_package_verify_export import (
    SIGNED_BATCH_BODIES,
    SIGNED_BATCH_SHAPES,
    seed_receipts,
    seed_signed_batch,
    seed_stored_webhook,
    snapshot,
    verified,
)

from scripts import verify_package as verifier

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def fixed_export_bind_password(pg_sessions, monkeypatch):
    set_export_bind_password(pg_sessions, monkeypatch, CONFIGURED_DB)


@pytest.fixture
def script(tmp_path):
    copy = tmp_path / "verify_package.py"
    shutil.copyfile(Path(verifier.__file__), copy)
    return copy


@pytest.mark.timeout(300)
@pytest.mark.parametrize("signed_zero", [False, True])
async def test_signed_batch_beside_the_receipt_rows_verifies(
    pg_sessions, script, tmp_path, signed_zero
):
    # The H2 source: the receipt seed's unsigned batch sorts after the signed batch, so the
    # batch walk still has a row pending while the signed batch's element is digested.
    seed = tmp_path / "seed"
    seed.mkdir()
    await seed_receipts(pg_sessions, seed)
    await seed_stored_webhook(pg_sessions, signed_zero=signed_zero)
    path = tmp_path / "webhook.zip"
    digest = await snapshot(pg_sessions, path)
    await verified(script, path, digest)


@pytest.mark.timeout(300)
@pytest.mark.parametrize(("shape", "unsigned_after"), SIGNED_BATCH_SHAPES)
async def test_signed_batch_shapes_verify(pg_sessions, script, tmp_path, shape, unsigned_after):
    await seed_signed_batch(pg_sessions, SIGNED_BATCH_BODIES[shape], unsigned_after=unsigned_after)
    path = tmp_path / "signed.zip"
    digest = await snapshot(pg_sessions, path)
    await verified(script, path, digest)
