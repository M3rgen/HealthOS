"""Google-relayed HealthKit data retains the pre-Apple public read contract."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
from derived_records import sleep, store
from identity_records import fitbit, phone, steps
from sqlalchemy import func, select
from support.selection_oracle import KeyedOracle

from app import main
from app.core.config import Settings, get_settings
from app.core.timeutil import as_utc
from app.db.session import get_session
from app.models.state import RawHealthData
from app.services.umay.codex_health import read_health

NOW = datetime(2042, 2, 23, 12, tzinfo=UTC)
DAY = NOW.date().isoformat()
RELAY = "Synthetic Orchard Relay"
BAND = "Synthetic Cedar Band"


async def disabled_outputs(sessions, monkeypatch, clock, time_machine):
    time_machine.move_to(NOW, tick=False)
    clock.now = NOW
    order = "HEALTH_KIT,FITBIT,GARMIN"
    settings = Settings(
        _env_file=None, app_env="test", healthos_sources="google", source_precedence_health=order
    )
    monkeypatch.setattr(get_settings(), "source_precedence_health", order)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    app = main.create_app()
    monkeypatch.setattr(app.state.runtime.discovery, "devices", AsyncMock(return_value=[]))

    async def session_dependency():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = session_dependency
    relay = phone("com.example.synthetic.orchard")
    relay["device"]["displayName"] = RELAY
    band = fitbit(BAND)
    await store(
        sessions,
        "steps",
        steps(317, NOW - timedelta(hours=3), source=relay),
        steps(193, NOW - timedelta(hours=3), source=band),
    )
    await store(
        sessions,
        "sleep",
        *(
            sleep(
                key,
                start=NOW - timedelta(hours=7),
                end=NOW - timedelta(hours=5),
                source=source,
                summary={"minutesAsleep": minutes},
            )
            for key, source, minutes in (("relay", relay, 0), ("band", band, 83))
        ),
    )

    transport = httpx.ASGITransport(app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            dashboard = await client.get("/api/dashboard", params={"end_date": DAY, "days": 1})
            devices = await client.get("/api/devices")
            health = await client.get("/health")
        for response in (dashboard, devices, health):
            assert response.status_code == 200, response.text
        daily = await read_health(
            sessions, {"action": "daily", "start_date": DAY, "end_date": DAY, "timezone": "UTC"}
        )
        return dashboard.json(), daily, devices.json(), health.json()
    finally:
        await app.state.runtime.shutdown()


async def test_apple_disabled_keeps_the_google_relay_and_existing_status(
    sessions, monkeypatch, clock, time_machine
):
    dashboard, daily, devices, health = await disabled_outputs(
        sessions, monkeypatch, clock, time_machine
    )
    [day] = dashboard["days"]
    [daily_day] = daily["days"]
    selection = daily_day.pop("selection")
    assert selection["steps"]["selected"] == {"source": "HEALTH_KIT", "provider": "GOOGLE"}
    assert selection["steps"]["value"] == day["steps"]
    assert selection["steps"]["evidence"]["count"] == 1
    for metric, details in day["sources"].items():
        if day[metric] is not None:
            selected = details.pop("selected")
            assert len(selected.pop("observation_id")) == 64
            # P07/P08 (D3-A): Umay receives the keyed tag of the dashboard's plain digest.
            plain = selected.pop("evidence_digest")
            assert selected == selection[metric]["selected"]
            tag = selection[metric]["evidence"]["digest"]
            assert KeyedOracle(get_settings()).digest(plain) == tag
    assert day == daily_day
    assert day["steps"] == dashboard["charts"]["steps"][9] == 317
    assert day["sleep_seconds"] == 0
    assert day["sleep_assumptions"] == []
    sleep_details = day["sources"]["sleep_seconds"]
    assert sleep_details["source"] == "HEALTH_KIT"
    assert "provider" not in sleep_details
    assert [(item["source"], item["value"]) for item in sleep_details["alternatives"]] == [
        ("FITBIT", 4980)
    ]
    assert devices["google"] == "ok"
    assert "apple" not in devices
    assert {(row["name"], row["source_code"], row["provider"]) for row in devices["devices"]} == {
        (RELAY, "HEALTH_KIT", "GOOGLE"),
        (BAND, "FITBIT", "GOOGLE"),
    }
    assert health["database"] == "healthy"
    assert health["active_sources"] == ["google"]
    assert health["service"] == "healthos"
    assert "apple" not in health
    assert "apple_importer_not_installed" not in health["reasons"]
    async with sessions() as session:
        written = await session.scalar(select(func.max(RawHealthData.updated_at)))
    assert written is not None
    assert health["latest_health_write"] == as_utc(written).isoformat().replace("+00:00", "Z")
