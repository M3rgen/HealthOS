"""Device inventory is archive-backed even with Apple and Garmin deselected."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from apple_norm_records import activity_summary, quantity
from identity_records import STEPS, fitbit, steps, store
from sqlalchemy import func, select
from test_apple_readers import BAND, PHONE, ingest

from app import main
from app.apple.records import EXPORT, HAE
from app.core.config import Settings
from app.core.providers import APPLE, GARMIN, GOOGLE, HEALTH_KIT
from app.db.session import get_session
from app.models.apple import AppleSource
from app.models.garmin import GarminRawRecord
from app.services.providers import apple_archive

NOW = datetime(2042, 11, 15, 12, tzinfo=UTC)
TYPE = "HKQuantityTypeIdentifierStepCount"


@pytest.fixture
def application(sessions, monkeypatch, tmp_path):
    def build(selection):
        settings = Settings(
            _env_file=None,
            app_env="test",
            healthos_sources=selection,
            backup_status_file=tmp_path / "absent-backup-status",
        )
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        monkeypatch.setattr(main, "SessionLocal", sessions)
        app = main.create_app()

        async def session_dependency():
            async with sessions() as session:
                yield session

        app.dependency_overrides[get_session] = session_dependency
        return app

    return build


@pytest.mark.parametrize("selection", ["none", "apple"])
async def test_device_inventory_uses_apple_and_garmin_archive_even_if_deselected(
    sessions, application, clock, time_machine, selection
):
    time_machine.move_to(NOW, tick=False)
    clock.now = NOW
    await store(sessions, STEPS, steps(107, NOW - timedelta(hours=5), source=fitbit("Fixture Air")))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(application(selection)),
        base_url="http://localhost",
    ) as client:
        empty = (await client.get("/api/devices")).json()
        assert empty["garmin"] == "off" and "apple" not in empty
        assert [row["name"] for row in empty["devices"]] == ["Fixture Air"]
        async with sessions.begin() as session:
            session.add_all(
                [
                    AppleSource(
                        source_name=name,
                        device=model,
                        first_seen_at=NOW - timedelta(days=21),
                        last_seen_at=NOW - timedelta(minutes=17),
                        last_data_at=NOW - offset,
                        data_types=[TYPE],
                        channels=channels,
                        records=count,
                    )
                    for name, model, offset, channels, count in (
                        (BAND, "Apple Watch", timedelta(hours=2), ["export"], 7),
                        (PHONE, "iPhone", timedelta(days=3), ["export", "hae"], 11),
                        ("Synthetic Sleep Application", None, timedelta(days=19), ["hae"], 5),
                    )
                ]
            )
            session.add(
                GarminRawRecord(
                    kind="steps",
                    key="2042-11-13",
                    body=[],
                    body_sha256="0" * 64,
                    first_seen_at=NOW - timedelta(hours=10),
                )
            )
        response = await client.get("/api/devices")
        assert response.status_code == 200
        report = response.json()
    assert report["apple"] == report["garmin"] == "ok"
    devices = {row["name"]: row for row in report["devices"]}
    assert devices["Garmin"]["provider"] == GARMIN
    apple = [row for row in report["devices"] if row["provider"] == APPLE]
    assert [row["name"] for row in apple] == [BAND, PHONE, "Synthetic Sleep Application"]
    assert [row["status"] for row in apple] == ["bagli", "gecikmeli", "kopuk"]
    assert [row["form_factor"] for row in apple] == ["WATCH", "PHONE", None]
    assert [row["manufacturer"] for row in apple] == ["Apple", "Apple", None]
    assert len({row["id"] for row in apple}) == 3
    assert all(row["providers"] == [APPLE] and row["source_code"] == HEALTH_KIT for row in apple)
    assert devices[PHONE]["channels"] == ["export", "hae"] and devices[PHONE]["records"] == 11
    assert devices[BAND]["first_seen"] == (NOW - timedelta(days=21)).isoformat()
    assert devices[BAND]["last_seen"] == (NOW - timedelta(minutes=17)).isoformat()
    assert devices[BAND]["data_types"] == [TYPE]
    assert devices[BAND]["precedence"] == {"activity": "secondary", "health": "secondary"}


@pytest.mark.parametrize(
    "source_code,match_name,merged",
    [
        (HEALTH_KIT, "  fixture orchard WATCH ", True),
        (HEALTH_KIT, "Different Fixture Watch", False),
        ("FITBIT", BAND, False),
    ],
)
async def test_only_matching_relayed_healthkit_names_merge(
    sessions, application, clock, time_machine, source_code, match_name, merged
):
    time_machine.move_to(NOW, tick=False)
    clock.now = NOW
    old = NOW - timedelta(days=4)
    source = {"platform": source_code, "device": {"displayName": match_name}}
    await store(sessions, STEPS, steps(211, old, source=source))
    newest = NOW - timedelta(hours=3)
    await ingest(sessions, quantity("StepCount", 317, "count", newest, source=BAND))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(application("none")),
        base_url="http://localhost",
    ) as client:
        response = await client.get("/api/devices")
        assert response.status_code == 200
    rows = response.json()["devices"]
    assert len(rows) == (1 if merged else 2)
    relayed = next(row for row in rows if row["provider"] == GOOGLE)
    groups = response.json()["groups"]
    assert sorted(member for group in groups for member in group["members"]) == sorted(
        row["id"] for row in rows
    )
    if merged:
        assert relayed["providers"] == [GOOGLE, APPLE]
        # The card is built after the merge: the merged row is one Apple import card.
        assert [(g["members"], g["connection"]) for g in groups] == [
            ([relayed["id"]], "apple_import")
        ]
        assert relayed["last_data"] == newest.isoformat() and relayed["status"] == "bagli"
        assert relayed["data_types"] == ["steps"]
        original = relayed["reports"][1]
        assert original["provider"] == APPLE and original["data_types"] == [TYPE]
        assert original["last_seen"] == NOW.isoformat() and original["channels"] == ["export"]
    else:
        assert "providers" not in relayed
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(AppleSource)) == 1


@pytest.mark.parametrize("selection", ["none", "apple"])
async def test_connection_and_dashboard_wire_contract(
    sessions, application, clock, time_machine, selection
):
    time_machine.move_to(NOW, tick=False)
    clock.now = NOW
    measured = NOW - timedelta(hours=4)
    await ingest(
        sessions,
        quantity("StepCount", 367, "count", measured, source=BAND),
        activity_summary("2042-11-15", activeEnergyBurned="21", activeEnergyBurnedUnit="kcal"),
    )
    success = NOW - timedelta(hours=2)
    async with sessions.begin() as session:
        for channel, origin, end, error in (
            (EXPORT, "cli", success, None),
            (EXPORT, "upload", NOW - timedelta(hours=1), "interrupted"),
            (HAE, "receiver", NOW, None),
        ):
            key = await apple_archive.start_import(
                session,
                channel=channel,
                origin=origin,
                now=end - timedelta(minutes=7),
            )
            await apple_archive.finish_import(session, key, now=end, error=error)
    app = application(selection)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url="http://localhost",
        ) as client:
            for path in ("/health", "/api/status"):
                response = await client.get(path)
                assert response.status_code == 200
                body = response.json()
                assert ("apple" in body["active_sources"]) == (selection == "apple")
                if selection == "apple":
                    assert body["apple"] == {
                        "enabled": True,
                        "last_import_at": success.isoformat(),
                        "raw_records": 2,
                    }
                else:
                    assert "apple" not in body
            board = await client.get(
                "/api/dashboard", params={"days": 1, "end_date": str(NOW.date())}
            )
            assert board.status_code == 200
            assert board.json()["days"][0]["steps"] == (367 if selection == "apple" else None)
