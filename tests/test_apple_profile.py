"""Apple weight through the dashboard's HTTP response contract."""

from datetime import timedelta

import httpx
import pytest
from apple_norm_records import quantity
from derived_records import manual, store
from fastapi import FastAPI
from sqlalchemy import update
from test_apple_precedence import DAY, at, config
from test_apple_readers import ingest
from weight_records import weight

from app.api.dashboard import dashboard_settings, router
from app.core.providers import APPLE
from app.db.session import get_session
from app.models.health import Weight


@pytest.fixture
async def profile_http(sessions, time_machine):
    time_machine.move_to(at(23), tick=False)
    app = FastAPI()
    app.include_router(router)

    async def override_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://localhost"
    ) as client:

        async def request(selection="apple,google"):
            app.dependency_overrides[dashboard_settings] = lambda: config(selection)
            response = await client.get("/api/dashboard", params={"end_date": DAY, "days": 1})
            assert response.status_code == 200, response.text
            return response

        yield request


@pytest.mark.parametrize(
    ("google_hour", "manual_hour", "hour", "value", "source"),
    [
        (None, None, 12, 12.34, "Apple Sağlık"),
        (11, None, 12, 12.34, "Apple Sağlık"),
        (12, None, 12, 23.45, "Google"),
        (13, None, 13, 23.45, "Google"),
        (None, 11, 12, 12.34, "Apple Sağlık"),
        (None, 12, 12, 34.56, "Manuel"),
        (None, 13, 13, 34.56, "Manuel"),
        (12, 12, 12, 34.56, "Manuel"),
    ],
)
async def test_apple_weight_fills_the_profile_by_recency(
    sessions, profile_http, google_hour, manual_hour, hour, value, source
):
    await ingest(sessions, quantity("BodyMass", "12.34", "kg", at(12)))
    if google_hour is not None:
        await store(sessions, "weight", weight(grams=23450, at=at(google_hour)))
    if manual_hour is not None:
        await manual(sessions, 34.56, at=at(manual_hour))
    response = await profile_http("apple" if google_hour is None else "apple,google")
    assert response.json()["profile"] == {
        "weight": {
            "metric": "weight",
            "value": value,
            "measured_at": f"{DAY}T{hour:02d}:00:00Z",
            "source": source,
            "origin": "manual" if source == "Manuel" else "device",
        },
    }


async def test_disabled_apple_weight_leaves_the_dashboard_bytes_identical(sessions, profile_http):
    await store(sessions, "weight", weight(grams=23450, at=at(11)))
    before = await profile_http("google")
    await ingest(sessions, quantity("BodyMass", "12.34", "kg", at(12)))
    after = await profile_http("google")
    assert after.content == before.content
    assert after.json()["profile"]["weight"]["source"] == "Google"


async def test_weight_quarantine_and_profile_window_bound(sessions, profile_http):
    await ingest(sessions, quantity("BodyMass", "12.34", "kg", at(12)))
    async with sessions.begin() as session:
        await session.execute(
            update(Weight).where(Weight.provider == APPLE).values(is_quarantined=True)
        )
    await ingest(sessions, quantity("BodyMass", "45.67", "kg", at(0) + timedelta(days=1)))
    assert (await profile_http("apple")).json()["profile"] == {}
    await ingest(sessions, quantity("BodyMass", "56.78", "kg", at(11)))
    profile = (await profile_http("apple")).json()["profile"]
    assert profile["weight"]["value"] == 56.78
