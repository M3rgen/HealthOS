"""Built-in Apple source readiness and startup recovery with a synthetic ledger."""

import httpx
import pytest
from sqlalchemy import select

from app import main
from app.apple.records import EXPORT
from app.core.config import Settings
from app.models.apple import AppleImport
from app.services.providers.apple_archive import start_import
from app.services.providers.apple_import_status import UPLOAD


@pytest.mark.parametrize("selection", ["apple", "none"])
async def test_apple_startup_recovers_abandoned_exports_only_when_selected(
    selection, sessions, monkeypatch, tmp_path
):
    settings = Settings(
        _env_file=None,
        app_env="test",
        healthos_sources=selection,
        app_ui_token="synthetic-startup-token-for-apple",
        backup_status_file=tmp_path / "missing-backup-status",
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    async with sessions.begin() as session:
        abandoned = await start_import(session, channel=EXPORT, origin=UPLOAD)
    application = main.create_app()
    async with application.router.lifespan_context(application):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(application),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {settings.app_ui_token}"},
        ) as client:
            response = await client.get("/health")
            assert response.status_code == 200
            payload = response.json()
            assert payload["status"] == payload["configuration"] == "healthy"
            assert payload["active_sources"] == settings.healthos_sources
            assert "apple_importer_not_installed" not in payload["reasons"]
    async with sessions() as session:
        item = await session.get_one(AppleImport, abandoned)
        assert item.status == ("failed" if settings.apple_enabled else "running")
        assert (item.finished_at is not None) == settings.apple_enabled
        assert await session.scalar(select(AppleImport.id)) == abandoned
