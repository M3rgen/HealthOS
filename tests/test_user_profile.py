"""`/api/profile`: the profile's sex, not set until answered, and the deployment seed."""

import logging
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select
from support.auth import build

from app import main
from app.core.config import Settings
from app.db.session import get_session
from app.main import create_app
from app.models.profile import UserProfile
from app.models.settings import DisplayPreferences
from app.services.operations import profile

URL = "/api/profile"
JOB = {"X-HealthOS-Request": "1"}
NOT_SET = {"sex": None, "updated_at": None}


@pytest.fixture
def application(sessions):
    application = create_app()

    async def override_session():
        async with sessions() as session:
            yield session

    application.dependency_overrides[get_session] = override_session
    return application


def client(application, **kwargs):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://localhost", **kwargs
    )


async def stored(sessions):
    async with sessions() as session:
        return [(row.id, row.sex) for row in (await session.scalars(select(UserProfile))).all()]


async def test_a_fresh_installation_has_no_answer_and_nothing_guesses_one(application, sessions):
    async with client(application) as http:
        response = await http.get(URL)
    assert response.status_code == 200
    assert response.json() == NOT_SET
    # Reading writes nothing: "never answered" stays distinguishable from "cleared".
    assert await stored(sessions) == []


async def test_put_get_roundtrip_and_clearing(application, sessions):
    async with client(application, headers=JOB) as http:
        first = await http.put(URL, json={"sex": "female"})
        assert first.status_code == 200
        assert first.json()["sex"] == "female"
        read = (await http.get(URL)).json()
        assert read["sex"] == "female"
        assert datetime.fromisoformat(read["updated_at"]) == datetime.fromisoformat(
            first.json()["updated_at"]
        )
        assert (await http.put(URL, json={"sex": "male"})).json()["sex"] == "male"
        cleared = await http.put(URL, json={"sex": None})
        assert cleared.status_code == 200
        assert (await http.get(URL)).json()["sex"] is None
    # Cleared on purpose: the row stays, with no value, and nothing else was touched.
    assert await stored(sessions) == [(1, None)]
    async with sessions() as session:
        assert await session.get(DisplayPreferences, 1) is None


@pytest.mark.parametrize(
    "payload",
    [
        {},  # `sex` must be present; null is the way to clear it.
        {"sex": "Female"},
        {"sex": "other"},
        {"sex": ""},
        {"sex": 1},
        {"sex": True},
        {"sex": "female", "age": 30},
        ["female"],
        "female",
    ],
)
async def test_invalid_payload_is_rejected(application, sessions, payload):
    async with client(application, headers=JOB) as http:
        response = await http.put(URL, json=payload)
        assert response.status_code == 422
        assert (await http.get(URL)).json() == NOT_SET
    assert await stored(sessions) == []


async def test_oversized_body_is_rejected(application):
    async with client(application, headers=JOB) as http:
        response = await http.put(URL, json={"sex": "male", "pad": "x" * 2_000})
    assert response.status_code == 413


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-HealthOS-Request": "1", "Origin": "http://attacker.example"}],
)
async def test_put_requires_job_request_header(application, headers):
    async with client(application, headers=headers) as http:
        response = await http.put(URL, json={"sex": "male"})
        assert response.status_code == 403
        assert (await http.get(URL)).json() == NOT_SET


async def test_a_value_outside_the_constraint_reads_as_not_set(sessions):
    row = UserProfile(id=1, sex=None)
    row.sex = "x"  # What a hand edit past the check would leave; the reader must not trust it.
    assert profile._response(row)["sex"] is None


async def test_seed_writes_only_while_the_profile_was_never_answered(sessions):
    async with sessions.begin() as session:
        assert await profile.seed_sex(session, "female") is True
    assert await stored(sessions) == [(1, "female")]
    async with sessions.begin() as session:
        # A second start with a different value changes nothing.
        assert await profile.seed_sex(session, "male") is False
    assert await stored(sessions) == [(1, "female")]


@pytest.mark.parametrize("chosen", ["male", None])
async def test_a_choice_made_in_the_interface_is_never_replaced_by_the_seed(
    application, sessions, chosen
):
    async with client(application, headers=JOB) as http:
        assert (await http.put(URL, json={"sex": chosen})).status_code == 200
    await profile.seed_from_deployment(sessions, "female")
    assert await stored(sessions) == [(1, chosen)]


async def test_no_seed_value_writes_nothing(sessions):
    await profile.seed_from_deployment(sessions, None)
    assert await stored(sessions) == []


@pytest.mark.parametrize("answered", [False, True])
async def test_startup_applies_the_seed_without_logging_the_value(
    monkeypatch, sessions, caplog, answered
):
    if answered:
        async with sessions.begin() as session:
            session.add(UserProfile(id=1, sex=None))
    monkeypatch.setattr(main, "configure_logging", lambda *_: None)
    application = build(monkeypatch, healthos_sources=["none"], healthos_profile_sex="female")
    monkeypatch.setattr(main, "SessionLocal", sessions)
    application.state.runtime.scheduler_needed = lambda _settings: False
    application.state.runtime.shutdown = AsyncMock()
    with caplog.at_level(logging.INFO):
        async with application.router.lifespan_context(application):
            pass
    events = {getattr(record, "event", None) for record in caplog.records}
    assert ("PROFILE_SEX_SEED_SKIPPED" if answered else "PROFILE_SEX_SEEDED") in events
    assert await stored(sessions) == [(1, None if answered else "female")]
    assert "female" not in caplog.text


@pytest.mark.parametrize(
    "value, expected",
    [("male", "male"), (" Female ", "female"), ("", None), ("  ", None)],
)
def test_setting_accepts_male_female_or_nothing(monkeypatch, value, expected):
    monkeypatch.setenv("HEALTHOS_PROFILE_SEX", value)
    assert Settings(_env_file=None).healthos_profile_sex == expected


@pytest.mark.parametrize("value", ["other", "m", "kadın"])
def test_setting_refuses_any_other_value(monkeypatch, value):
    monkeypatch.setenv("HEALTHOS_PROFILE_SEX", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_openapi_documents_body_and_job_header(application):
    put = application.openapi()["paths"][URL]["put"]
    schema = put["requestBody"]["content"]["application/json"]["schema"]
    assert schema["required"] == ["sex"]
    assert schema["additionalProperties"] is False
    assert any(item["name"] == "X-HealthOS-Request" for item in put["parameters"])
