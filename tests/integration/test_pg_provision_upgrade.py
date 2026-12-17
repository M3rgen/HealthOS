"""provision-app-role tells an empty earlier install from a new one, on real PostgreSQL."""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from alembic import command
from sqlalchemy import create_engine, pool
from support.apple_migration import CORE_0041, upgrade_snapshot
from support.migration_chain import HEAD

from app.models.apple import ApplePayload
from app.models.plugin_archive import PluginPayloadChunk
from app.models.plugins import InstalledPlugin
from app.models.webhook_status import WebhookStatusEvent
from scripts import provision_app_role as provisioner

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_a_database_an_application_already_ran_on_is_not_a_new_install(
    pg_sessions, migrated, database_url, monkeypatch, capsys
):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.delenv("POSTGRES_APP_USER", raising=False)
    monkeypatch.delenv("POSTGRES_APP_PASSWORD", raising=False)
    monkeypatch.delenv("POSTGRES_ALLOW_OWNER_RUNTIME", raising=False)
    # The guard still holds on a database no application has started on.
    assert provisioner.main() == 2
    assert "new install" in capsys.readouterr().err
    async with pg_sessions() as session:
        session.add(WebhookStatusEvent(reason="monitoring_started", occurred_at=datetime.now(UTC)))
        await session.commit()
    assert provisioner.main() == 0
    assert "existing install" in capsys.readouterr().out


@pytest.mark.parametrize("archive", ["apple", "plugin"])
async def test_archive_without_a_startup_marker_is_an_existing_install(
    pg_sessions, database_url, monkeypatch, capsys, archive
):
    for name in ("POSTGRES_APP_USER", "POSTGRES_APP_PASSWORD", "POSTGRES_ALLOW_OWNER_RUNTIME"):
        monkeypatch.delenv(name, raising=False)
    body = b"synthetic archive evidence"
    digest = sha256(body).hexdigest()
    async with pg_sessions() as session:
        if archive == "apple":
            record = ApplePayload(
                channel="shortcuts",
                received_at=datetime(2026, 1, 1, tzinfo=UTC),
                body=body,
                body_sha256=digest,
                body_size=len(body),
            )
        else:
            session.add(
                InstalledPlugin(id="fixture.archive", registry_identity="fixture", state="disabled")
            )
            await session.commit()
            record = PluginPayloadChunk(
                stream_id="fixture-stream",
                ordinal=0,
                plugin_id="fixture.archive",
                channel="fixture",
                body=body,
                sha256=digest,
                size_bytes=len(body),
            )
        assert provisioner.main() == 2
        assert "new install" in capsys.readouterr().err
        session.add(record)
        await session.commit()

    url = database_url.replace("+asyncpg", "")
    with provisioner.psycopg.connect(url, autocommit=True) as conn:
        assert provisioner.application_has_run(conn) is False
    assert provisioner.main() == 0
    assert "existing install" in capsys.readouterr().out


def test_managed_migration_checks_role_settings_before_changing_database(
    database_url, alembic_config, monkeypatch
):
    command.upgrade(alembic_config, CORE_0041)
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"), poolclass=pool.NullPool)
    with engine.connect() as connection:
        before = upgrade_snapshot(connection)
        assert before[0] == [(CORE_0041,)]

    compose = yaml.safe_load(Path("docker-compose.yml").read_text(encoding="utf-8"))
    argv = compose["services"]["migrate"]["command"]
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent), prepend=os.pathsep)
    monkeypatch.delenv("POSTGRES_APP_USER", raising=False)
    monkeypatch.delenv("POSTGRES_APP_PASSWORD", raising=False)
    result = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    assert result.returncode == 2
    assert result.stderr.strip() == (
        "provision-app-role: managed deployments require a separate application role and password"
    )
    with engine.connect() as connection:
        assert upgrade_snapshot(connection) == before

    role, password = "fixture_runtime_role", secrets.token_hex(32)
    monkeypatch.setenv("POSTGRES_APP_USER", role)
    monkeypatch.setenv("POSTGRES_APP_PASSWORD", password)
    result = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0
    assert role not in result.stdout + result.stderr
    assert password not in result.stdout + result.stderr
    with engine.connect() as connection:
        assert upgrade_snapshot(connection)[0] == [(HEAD,)]
