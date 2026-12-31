from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from app import main
from app.core.config import Settings
from app.db.session import get_session
from app.main import create_app
from app.models.settings import AppearanceSettings
from app.services.operations.settings import forget_theme

URL = "/api/settings/appearance"
JOB = {"X-HealthOS-Request": "1"}
TOKEN = "t" * 20 + "-test-ui-token-0123456789"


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


async def test_default_is_empty_selection(application):
    async with client(application) as http:
        response = await http.get(URL)
    assert response.status_code == 200
    assert response.json() == {"selection": {}, "updated_at": None}


async def test_put_then_get_roundtrip_last_write_wins(application, sessions):
    async with client(application, headers=JOB) as http:
        first = await http.put(URL, json={"logo": "dial", "umay": "umay-alt"})
        assert first.status_code == 200
        assert first.json()["selection"] == {"logo": "dial", "umay": "umay-alt"}
        second = await http.put(URL, json={"logo": "yurt", "background": "upload"})
        assert second.status_code == 200
        stored = (await http.get(URL)).json()
    # A full replace, not a merge: `umay` from the first write is gone.
    assert stored["selection"] == {"logo": "yurt", "background": "upload"}
    assert datetime.fromisoformat(stored["updated_at"]) == datetime.fromisoformat(
        second.json()["updated_at"]
    )
    assert datetime.fromisoformat(stored["updated_at"]).utcoffset() is not None
    async with sessions() as session:
        assert (await session.get(AppearanceSettings, 1)) is not None


@pytest.mark.parametrize(
    "body",
    [
        {"logo": "dial", "colour": "dark"},  # Unknown key.
        {"theme": "Nil"},  # Not the form of a theme id.
        {"theme": "../nil"},
        {"theme": "nil\n"},
        {"theme": "a" * 49},
        {"theme": ""},
        {"theme": None, "logo": 3},
        {"logo": "Dial"},  # Not a preset id.
        {"logo": "../x"},
        {"logo": "a" * 49},
        {"logo": 3},
        {"logo": "data:image/png;base64,AAAA"},  # Uploads are never synced.
        ["dial"],
    ],
)
async def test_invalid_payload_is_rejected(application, body):
    async with client(application, headers=JOB) as http:
        response = await http.put(URL, json=body)
        assert response.status_code == 422
        assert (await http.get(URL)).json()["selection"] == {}


async def test_non_json_is_rejected(application):
    async with client(application, headers=JOB) as http:
        response = await http.put(URL, content=b"logo=dial")
    assert response.status_code == 422


async def test_oversized_body_is_rejected(application):
    async with client(application, headers=JOB) as http:
        response = await http.put(URL, json={"logo": "dial", "pad": "x" * 10_000})
        assert response.status_code == 413

        async def chunks():  # No Content-Length: the limit applies while streaming.
            for chunk in (b'{"logo": "', b"x" * 5000, b'"}'):
                yield chunk

        streamed = await http.put(URL, content=chunks())
        assert streamed.status_code == 413


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-HealthOS-Request": "1", "Origin": "http://attacker.example"}],
)
async def test_put_requires_job_request_header(application, headers):
    async with client(application, headers=headers) as http:
        response = await http.put(URL, json={"logo": "dial"})
        assert response.status_code == 403
        assert (await http.get(URL)).json()["selection"] == {}


async def test_same_origin_browser_put_is_accepted(application):
    headers = {**JOB, "Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"}
    async with client(application, headers=headers) as http:
        assert (await http.put(URL, json={"umay": "umay"})).status_code == 200


async def test_token_is_required_when_configured(monkeypatch, sessions):
    settings = Settings(_env_file=None, app_env="test", app_ui_token=TOKEN, codex_bridge_token=None)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "build_runtime", lambda *_: SimpleNamespace())
    application = main.create_app()

    async def override_session():
        async with sessions() as session:
            yield session

    application.dependency_overrides[get_session] = override_session
    async with client(application, headers=JOB) as http:
        assert (await http.get(URL)).status_code == 401
        assert (await http.put(URL, json={"logo": "dial"})).status_code == 401
        authorized = {"Authorization": f"Bearer {TOKEN}"}
        assert (await http.get(URL, headers=authorized)).status_code == 200
        assert (await http.put(URL, json={"logo": "dial"}, headers=authorized)).status_code == 200


def test_openapi_documents_body_and_job_header(application):
    put = application.openapi()["paths"][URL]["put"]
    schema = put["requestBody"]["content"]["application/json"]["schema"]
    assert set(schema["properties"]) == {"logo", "umay", "background", "theme"}
    assert schema["additionalProperties"] is False
    assert any(item["name"] == "X-HealthOS-Request" for item in put["parameters"])


@pytest.mark.parametrize("theme", ["nil", "kehribar", "not-installed-here"])
async def test_any_theme_id_is_accepted_and_stored(application, theme):
    # The page sends the stored theme along with every logo or background change, so a theme that
    # is not installed must not refuse those.
    async with client(application, headers=JOB) as http:
        put = await http.put(URL, json={"logo": "dial", "theme": theme})
        assert put.status_code == 200
        assert put.json()["selection"] == {"logo": "dial", "theme": theme}
        assert (await http.get(URL)).json()["selection"] == {"logo": "dial", "theme": theme}


async def stored_choice(sessions, selection):
    async with sessions() as session:
        session.add(AppearanceSettings(id=1, selection=selection))
        await session.commit()


@pytest.mark.parametrize(
    "stored, read",
    [
        ({"theme": "gone"}, {"theme": "gone"}),
        ({"theme": "Not An Id"}, {}),
        ({"theme": 3}, {}),
        ({"theme": None, "later-kind": "x"}, {}),
    ],
)
async def test_an_unknown_stored_theme_keeps_logo_umay_and_background(
    application, sessions, stored, read
):
    others = {"logo": "dial", "umay": "umay-alt", "background": "upload"}
    await stored_choice(sessions, others | stored)
    async with client(application) as http:
        assert (await http.get(URL)).json()["selection"] == others | read


async def test_one_unreadable_choice_costs_only_itself(application, sessions):
    await stored_choice(sessions, {"logo": "../x", "umay": ["a"], "background": "bozkir"})
    async with client(application) as http:
        assert (await http.get(URL)).json()["selection"] == {"background": "bozkir"}


async def test_a_row_that_is_no_selection_reads_as_the_default(application, sessions):
    await stored_choice(sessions, ["dial"])
    async with client(application) as http:
        assert (await http.get(URL)).json()["selection"] == {}


async def test_forgetting_a_theme_touches_only_that_choice(sessions):
    async with sessions() as session:
        assert await forget_theme(session, "deniz") is False
    await stored_choice(sessions, {"logo": "dial", "theme": "deniz"})
    async with sessions.begin() as session:
        assert await forget_theme(session, "kobalt") is False
        assert await forget_theme(session, "deniz") is True
    async with sessions() as session:
        row = await session.get(AppearanceSettings, 1)
        assert row is not None and row.selection == {"logo": "dial"}


async def test_missing_theme_stays_the_default(application):
    async with client(application, headers=JOB) as http:
        assert (await http.put(URL, json={"logo": "dial"})).json()["selection"] == {"logo": "dial"}
        assert (await http.put(URL, json={"theme": None})).json()["selection"] == {}
        assert (await http.get(URL)).json()["selection"] == {}


async def test_put_without_theme_drops_a_stored_theme(application):
    # PUT replaces the whole selection (last write wins): a tab that does not send `theme`,
    # such as one opened before this field existed, clears it.
    async with client(application, headers=JOB) as http:
        await http.put(URL, json={"logo": "dial", "theme": "kobalt"})
        await http.put(URL, json={"logo": "yurt"})
        assert (await http.get(URL)).json()["selection"] == {"logo": "yurt"}


async def test_selection_stored_before_theme_existed_still_reads(application, sessions):
    async with sessions() as session:
        session.add(AppearanceSettings(id=1, selection={"logo": "dial", "umay": "umay-alt"}))
        await session.commit()
    async with client(application) as http:
        stored = (await http.get(URL)).json()
    assert stored["selection"] == {"logo": "dial", "umay": "umay-alt"}
