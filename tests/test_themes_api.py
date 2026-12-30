"""The theme routes: login, write header, the sheet, the list, installing and removing."""

import asyncio
import json
import logging
import os
import socket
import subprocess
import sys
import threading
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from support.theme_packages import (
    BUILT,
    ORDER,
    PLAIN,
    ROOT,
    entry,
    real_entry,
    theme,
    theme_list,
)
from typer.testing import CliRunner

from app import main
from app.api.themes import build_registry
from app.cli import main as cli
from app.core.auth import COOKIE_NAME
from app.core.config import Settings
from app.core.plugin_http import Address, PluginHttpClient
from app.core.theme_package import (
    LIST_BYTES,
    MAX_INSTALLED,
    MAX_THEMES,
    RuleBroken,
    ThemeError,
    read_theme,
    sheet_digest,
    sheet_problem_list,
)
from app.db.session import get_session
from app.models.settings import AppearanceSettings
from app.services.operations.themes import InstalledThemes, ThemeRegistry

TOKEN = "t" * 20 + "-test-ui-token-0123456789"
LOGIN = {"Authorization": f"Bearer {TOKEN}"}
MARK = {"X-HealthOS-Request": "1"}
JOB = LOGIN | MARK
INDEX = "https://registry.example/themes-test/main/index.json"
KUM = entry("kum", version="2.0.0")
CHANGED = PLAIN.replace("#102030", "#203040")


class Registry:
    """The remote end of the plugins' HTTP client: what it was asked, and what it answers."""

    def __init__(self, body: bytes = b"", status: int = 200):
        self.body, self.status, self.asked = body, status, []

    def open(self, request):
        self.asked.append((request.method, request.host, request.target))
        rest = [self.body]
        return SimpleNamespace(
            status_code=self.status,
            headers={"Content-Length": str(len(self.body))},
            read=lambda size: rest.pop() if rest else b"",
            close=lambda: None,
        )

    def themes(self, origin: str = INDEX) -> ThemeRegistry:
        client = PluginHttpClient(
            ["registry.example"],
            transport=self,
            resolver=lambda host: [Address(socket.AF_INET, "8.8.8.8")],
            response_limit=LIST_BYTES,
        )
        return ThemeRegistry(origin, http=client)


@pytest.fixture
def remote():
    return Registry(theme_list(entry(), KUM))


@pytest.fixture
def state_dir(tmp_path):
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def application(monkeypatch, sessions, state_dir, remote):
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_ui_token=TOKEN,
        codex_bridge_token=None,
        healthos_plugin_state_dir=state_dir,
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "build_runtime", lambda *_: SimpleNamespace())
    application = main.create_app()
    application.state.theme_registry = remote.themes()

    async def override_session():
        async with sessions() as session:
            yield session

    application.dependency_overrides[get_session] = override_session
    return application


@pytest.fixture
def store(state_dir):
    return InstalledThemes(state_dir)


def client(application, headers=JOB):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://localhost", headers=headers
    )


def digest(item: dict) -> dict:
    """The install request for a listed entry, as the page builds it from the store list."""
    return {"sha256": read_theme(item).digest}


# Reading


async def test_nothing_is_installed_at_first_and_no_folder_is_made(application, state_dir):
    async with client(application, LOGIN) as http:
        response = await http.get("/api/themes")
    assert response.json() == {"themes": []}
    assert response.headers["cache-control"] == "no-store"
    assert list(state_dir.iterdir()) == []


@pytest.mark.parametrize("name", BUILT)
async def test_an_installed_theme_is_listed_and_its_sheet_is_the_exact_text(
    application, store, name
):
    css = BUILT[name].read_text(encoding="utf-8")
    store.write(read_theme(real_entry(name)))
    async with client(application, LOGIN) as http:
        listed = (await http.get("/api/themes")).json()["themes"]
        sheet = await http.get(f"/api/themes/{name}.css")
    assert [item["id"] for item in listed] == [name]
    assert set(listed[0]) == set(entry()) - {"css"}
    assert sheet.status_code == 200
    assert sheet.content == css.encode()
    assert sheet.headers["content-type"] == "text/css; charset=utf-8"
    assert sheet.headers["cache-control"] == "no-store"
    assert sheet.headers["x-content-type-options"] == "nosniff"
    assert "style-src 'self'" in sheet.headers["content-security-policy"]
    assert not {"etag", "last-modified", "expires", "age"} & set(sheet.headers)
    assert listed[0]["sha256"] == read_theme(real_entry(name)).digest


async def test_a_browser_copy_is_never_confirmed(application, store):
    """A copy kept under the earlier rules is replaced: the whole sheet, and never a 304."""
    store.write(theme())
    async with client(application, LOGIN) as http:
        for known in ("*", f'"{theme().sha256}"', f'W/"{theme().sha256}"'):
            answer = await http.get("/api/themes/deniz.css", headers={"If-None-Match": known})
            assert (answer.status_code, answer.text) == (200, PLAIN)
            assert answer.headers["cache-control"] == "no-store"


def refuse_on_read(store):
    """What an earlier HealthOS accepted and this one does not."""
    css = PLAIN.replace("--page: #102030", "opacity: 0")
    (store.folder / "deniz.json").write_bytes(json.dumps(entry(css=css)).encode())


def damage(store):
    (store.folder / "deniz.json").write_bytes(b"{")


def close_folder(store):
    store.folder.chmod(0o755)


@pytest.mark.parametrize(
    "withdraw", [lambda store: store.remove("deniz"), refuse_on_read, damage, close_folder]
)
async def test_a_withdrawn_sheet_is_404_at_once_and_nobody_may_keep_either_answer(
    application, store, withdraw
):
    store.write(theme())
    async with client(application, LOGIN) as http:
        shown = await http.get("/api/themes/deniz.css")
        withdraw(store)
        gone = await http.get("/api/themes/deniz.css")
        # Firefox asks again only for another address, so the page may add a query.
        elsewhere = await http.get("/api/themes/deniz.css?again=1")
        store.folder.chmod(0o700)
        store.write(theme(css=CHANGED))
        back = await http.get("/api/themes/deniz.css")
    assert [answer.status_code for answer in (shown, gone, back)] == [200, 404, 200]
    assert (elsewhere.status_code, elsewhere.json()) == (gone.status_code, gone.json())
    assert gone.json() == {"detail": "theme_not_installed"}
    assert back.text == CHANGED
    for answer in (shown, gone, back):
        assert answer.headers["cache-control"] == "no-store"
        assert "etag" not in answer.headers


async def test_a_refused_login_keeps_no_answer_either(application, store):
    store.write(theme())
    async with client(application, {}) as http:
        response = await http.get("/api/themes/deniz.css")
    assert (response.status_code, response.headers["cache-control"]) == (401, "no-store")


@pytest.mark.parametrize("name", ["deniz", "nil", "Deniz", "..%2Factive%2Fx", "deniz.json", "%00"])
async def test_a_theme_that_is_not_installed_is_404(application, name):
    async with client(application, LOGIN) as http:
        response = await http.get(f"/api/themes/{name}.css")
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"


CALLS = [
    ("GET", "/api/themes"),
    ("GET", "/api/themes/deniz.css"),
    ("POST", "/api/themes/store"),
    ("PUT", "/api/themes/kum"),
    ("DELETE", "/api/themes/deniz"),
]


async def test_every_route_needs_the_login(application, store, remote):
    store.write(theme())
    async with client(application, MARK) as http:
        for method, path in CALLS:
            response = await http.request(method, path)
            assert response.status_code == 401, (method, path)
            assert "--page" not in response.text
    assert remote.asked == []
    assert store.read("deniz") is not None


async def test_without_a_configured_login_the_same_computer_reads_but_never_writes(
    monkeypatch, application, store, remote
):
    store.write(theme())
    settings = application.state.settings.model_copy(update={"app_ui_token": None})
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    opened = main.create_app()
    opened.state.theme_registry = remote.themes()
    async with client(opened, MARK | {"Origin": "http://localhost"}) as http:
        for method, path in CALLS:
            response = await http.request(method, path)
            if method == "GET":
                assert response.status_code == 200
            else:
                assert response.status_code == 403
                assert response.json() == {"detail": "plugin_authentication_required"}
    assert remote.asked == []
    assert [item.id for item in store.list()] == ["deniz"]


async def test_a_login_cookie_writes_only_from_this_pages_own_origin(application, store, remote):
    cookie = {"Cookie": f"{COOKIE_NAME}={application.state.ui_sessions.issue()}"} | MARK
    store.write(theme())
    async with client(application, cookie) as http:
        assert (await http.get("/api/themes")).status_code == 200
        for origin in (
            {},
            {"Origin": "null"},
            {"Origin": "http://attacker.example"},
            {"Origin": "http://localhost:9999"},
            {"Sec-Fetch-Site": "same-site"},
        ):
            for method, path in CALLS[2:]:
                response = await http.request(method, path, headers=origin)
                assert response.status_code == 403, (origin, method)
        assert remote.asked == []
        assert store.read("deniz") is not None
        assert application.state.write_limits.manual._used == 0
        missing = await http.post("/api/themes/store")
        assert missing.json() == {"detail": "plugin_same_origin_required"}
        own = {"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"}
        assert (await http.post("/api/themes/store", headers=own)).status_code == 200
        put = await http.put("/api/themes/kum", headers=own, json=digest(KUM))
        assert put.status_code == 200
        assert (await http.delete("/api/themes/deniz", headers=own)).status_code == 200


@pytest.mark.parametrize("headers", [LOGIN, {**JOB, "Origin": "http://attacker.example"}])
async def test_asking_the_registry_and_writing_need_the_write_header(
    application, store, remote, headers
):
    store.write(theme())
    async with client(application, headers) as http:
        assert (await http.post("/api/themes/store")).status_code == 403
        assert (await http.put("/api/themes/kum", json=digest(entry("kum")))).status_code == 403
        assert (await http.delete("/api/themes/deniz")).status_code == 403
    assert remote.asked == []
    assert [item.id for item in store.list()] == ["deniz"]


async def test_the_three_calls_spend_the_manual_write_budget(application):
    application.state.write_limits.manual.capacity = 0
    async with client(application) as http:
        for method, path in (("POST", "store"), ("PUT", "deniz"), ("DELETE", "deniz")):
            response = await http.request(method, f"/api/themes/{path}")
            assert response.status_code == 429
            assert response.headers["retry-after"]


# The list


async def test_the_list_is_read_beside_the_index_and_compared_with_what_is_installed(
    application, store, remote
):
    store.write(theme(version="0.9.0", css=CHANGED))
    store.write(theme("kum", version="2.0.0"))
    async with client(application) as http:
        response = await http.post("/api/themes/store")
    assert remote.asked == [("GET", "registry.example", "/themes-test/main/themes.json")]
    listed = {item["id"]: item for item in response.json()["themes"]}
    assert (listed["deniz"]["installed_version"], listed["deniz"]["update"]) == ("0.9.0", True)
    assert (listed["kum"]["installed_version"], listed["kum"]["update"]) == ("2.0.0", False)
    assert all(item["problem"] is None and "css" not in item for item in listed.values())


async def test_the_list_says_why_a_theme_cannot_be_installed(application, remote):
    later = entry("later", healthos_min="8.0.0")
    broken = entry("broken", PLAIN.replace("--page: #102030", "display: none; color: red"))
    remote.body = theme_list(later, broken, entry())
    async with client(application) as http:
        listed = {
            item["id"]: item for item in (await http.post("/api/themes/store")).json()["themes"]
        }
        assert listed["deniz"]["problem"] is None
        assert listed["later"]["problem"] == {
            "code": "theme_incompatible",
            "rule": None,
            "message": None,
            "line": None,
            "field": None,
            "about": None,
            "allowed": None,
            "refusals": [],
        }
        refusal = {
            "rule": 15,
            "message": "Only the listed properties are set.",
            "line": 4,
            "field": None,
            "about": "display",
            "allowed": None,
        }
        second = refusal | {
            "rule": 22,
            "message": "The colour of text is solid.",
            "about": "color",
            "allowed": "Allowed: one solid colour or inherit",
        }
        rule = {"code": "theme_refused", **refusal, "refusals": [refusal, second]}
        assert listed["broken"]["problem"] == rule
        # Installing says the same.
        refused = await http.put("/api/themes/later", json=digest(later))
        assert (refused.status_code, refused.json()) == (409, {"detail": "theme_incompatible"})
        refused = await http.put("/api/themes/broken", json=digest(broken))
        assert (refused.status_code, refused.json()) == (422, {"detail": rule})


async def test_a_theme_under_the_default_themes_name_is_offered_to_nobody(
    application, remote, store
):
    item = entry("deniz", name={"tr": "Nil", "en": "Sea"})
    remote.body = theme_list(item, entry("kum"))
    async with client(application) as http:
        listed = (await http.post("/api/themes/store")).json()["themes"]
        refused = await http.put("/api/themes/deniz", json=digest(item))
    assert [offer["problem"] and offer["problem"]["field"] for offer in listed] == ["name", None]
    assert (refused.status_code, refused.json()) == (422, {"detail": listed[0]["problem"]})
    assert store.list() == ()


@pytest.mark.parametrize("scheme", ["", "color-scheme: light;"])
async def test_a_sheet_without_the_packages_scheme_is_refused_by_name(
    application, remote, store, scheme
):
    """In the list, when it is installed, and when it is served from an earlier installation."""
    item = entry("deniz", PLAIN.replace("color-scheme: dark;", scheme))
    remote.body = theme_list(item)
    store.write(theme())
    (store.folder / "deniz.json").write_bytes(json.dumps(item).encode())
    async with client(application) as http:
        problem = (await http.post("/api/themes/store")).json()["themes"][0]["problem"]
        refused = await http.put("/api/themes/deniz", json=digest(item))
        sheet = await http.get("/api/themes/deniz.css")
    assert (problem["rule"], problem["field"], problem["about"]) == (1, "light", "color-scheme")
    assert len(problem["refusals"]) == 1
    assert (refused.status_code, refused.json()) == (422, {"detail": problem})
    assert sheet.status_code == 404


@pytest.mark.parametrize(
    "status, body, answer, code",
    [
        (404, b"", 503, "registry_unavailable"),
        (302, b"", 503, "registry_unavailable"),
        (500, b"", 503, "registry_unavailable"),
        (200, b" " * (LIST_BYTES + 1), 503, "registry_unavailable"),
    ],
)
async def test_an_unusable_registry_is_one_clear_error(
    application, remote, status, body, answer, code
):
    remote.status, remote.body = status, body
    async with client(application) as http:
        for method, path in (("POST", "store"), ("PUT", "deniz")):
            response = await http.request(
                method, f"/api/themes/{path}", json=digest(entry()) if method == "PUT" else None
            )
            assert (response.status_code, response.json()) == (answer, {"detail": code})
    assert len(remote.asked) == 2


async def test_an_unreachable_host_and_a_damaged_list_are_told_apart(application, remote, store):
    def unreachable(request):
        raise OSError("no route to registry.example")

    remote.body = b'{"schema_version": 1, "themes": [], "more": 1}'
    async with client(application) as http:
        damaged = await http.post("/api/themes/store")
        remote.open = unreachable
        absent = await http.post("/api/themes/store")
    assert damaged.status_code == 502
    detail = damaged.json()["detail"]
    assert (detail["code"], detail["rule"], detail["field"]) == ("theme_list_refused", 1, "list")
    assert (absent.status_code, absent.json()) == (503, {"detail": "registry_unavailable"})


async def test_registry_off_asks_nobody_and_keeps_the_installed_themes(application, store, remote):
    store.write(theme())
    application.state.theme_registry = remote.themes("off")
    async with client(application) as http:
        response = await http.post("/api/themes/store")
        assert (response.status_code, response.json()) == (503, {"detail": "registry_off"})
        assert (await http.get("/api/themes/deniz.css")).status_code == 200
    assert remote.asked == []


def test_disabled_plugins_switch_the_registry_off_and_safe_mode_does_not():
    def origin(**changes):
        return build_registry(Settings(_env_file=None, app_env="test", **changes)).origin

    assert origin(healthos_plugin_registry=INDEX) == INDEX
    assert origin(healthos_plugin_registry=INDEX, healthos_plugins_safe_mode=True) == INDEX
    assert origin(healthos_plugin_registry=INDEX, healthos_plugins_enabled=False) == "off"


async def test_a_local_registry_directory_is_read_without_the_network(tmp_path, remote):
    folder = tmp_path.resolve() / "registry"
    folder.mkdir()
    registry = remote.themes(str(folder))
    with pytest.raises(ThemeError, match="registry_unavailable"):
        await registry.read()
    (folder / "themes.json").write_bytes(theme_list(entry()))
    assert [item.id for item in await registry.read()] == ["deniz"]
    (folder / "themes.json").rename(folder / "elsewhere.json")
    (folder / "themes.json").symlink_to(folder / "elsewhere.json")
    with pytest.raises(ThemeError, match="registry_unavailable"):
        await registry.read()
    assert remote.asked == []


@pytest.mark.parametrize(
    "origin",
    [
        "http://registry.example/index.json",
        "file:///srv/registry",
        "https://user:key" + chr(64) + "registry.example/index.json",
        "https://registry.example/index.json?x=1",
        "https://127.0.0.1/index.json",
    ],
)
async def test_an_origin_the_plugin_catalog_refuses_is_refused_here(origin, remote):
    with pytest.raises(ThemeError, match="registry_unavailable"):
        await remote.themes(origin).read()
    assert remote.asked == []


@pytest.fixture
def listing(tmp_path):
    """``themes.json`` of the project's own themes in a local registry directory."""
    path = tmp_path.resolve() / "registry" / "themes.json"
    path.parent.mkdir()
    command = [sys.executable, "scripts/build_theme_index.py", "themes", str(path)]
    subprocess.run(command, cwd=ROOT, check=True, capture_output=True, timeout=30)
    return path


async def test_the_projects_own_themes_install_from_a_local_registry_and_from_a_file(
    monkeypatch, application, listing, store
):
    """The way from ``themes/`` to a server without GitHub: the builder, a folder or a file."""
    application.state.theme_registry = ThemeRegistry(str(listing.parent))
    sheets = {name: (ROOT / f"themes/{name}/theme.css").read_text("utf-8") for name in BUILT}
    async with client(application) as http:
        offered = (await http.post("/api/themes/store")).json()["themes"]
        assert [(item["id"], item["problem"]) for item in offered] == [
            (name, None) for name in BUILT
        ]
        for item in offered:
            url = f"/api/themes/{item['id']}"
            assert (await http.put(url, json={"sha256": item["sha256"]})).status_code == 200
            assert (await http.get(url + ".css")).text == sheets[item["id"]]
    from_folder = store.list()
    store.remove_all(BUILT)
    monkeypatch.setattr(cli, "get_settings", lambda: application.state.settings)
    result = CliRunner().invoke(cli.app, ["theme", "add", str(listing)])
    assert result.exit_code == 0, result.output
    assert store.list() == from_folder


async def test_only_three_reads_of_the_list_wait_at_once(remote):
    registry = remote.themes()
    results = await asyncio.gather(*(registry.read() for _ in range(5)), return_exceptions=True)
    assert sum(isinstance(item, tuple) for item in results) == 3
    assert {str(item) for item in results if isinstance(item, ThemeError)} == {"theme_list_busy"}
    assert len(await registry.read()) == 2


# Installing and removing


async def test_a_listed_theme_is_installed_as_a_private_file(application, state_dir, remote):
    async with client(application) as http:
        response = await http.put("/api/themes/deniz", json=digest(entry()))
        assert (response.status_code, response.json()["version"]) == (200, "1.0.0")
        assert "css" not in response.json()
        assert (await http.get("/api/themes/deniz.css")).text == PLAIN
    folder = state_dir / "themes"
    assert [path.name for path in folder.iterdir()] == ["deniz.json"]
    assert folder.stat().st_mode & 0o777 == 0o700
    assert (folder / "deniz.json").stat().st_mode & 0o777 == 0o600
    assert json.loads((folder / "deniz.json").read_text()) == entry()


@pytest.mark.parametrize(
    "changes",
    [
        {"version": "1.0.1"},
        {"author": "Someone Else"},
        {"license": "Proprietary"},
        {"name": {"tr": "Başka", "en": "Other"}},
        {"style": {"tr": "Başka", "en": "Other"}},
        {"changes": {"tr": "Başka", "en": "Other"}},
        {"swatches": ["#000000", "#405060", "#708090"]},
        {"light": True, "css": (LIGHT := PLAIN.replace("scheme: dark", "scheme: light"))}
        | {"sha256": sheet_digest(LIGHT)},
        {"healthos_min": "0.2.0"},
        {"healthos_max_exclusive": "10.0.0"},
    ],
)
async def test_anything_shown_that_changed_since_then_stops_the_install(
    application, remote, store, changes
):
    async with client(application) as http:
        shown = (await http.post("/api/themes/store")).json()["themes"][0]
        remote.body = theme_list(entry(**changes))
        response = await http.put("/api/themes/deniz", json={"sha256": shown["sha256"]})
        assert (response.status_code, response.json()) == (409, {"detail": "theme_changed"})
        assert store.list() == ()
        again = (await http.post("/api/themes/store")).json()["themes"][0]
        response = await http.put("/api/themes/deniz", json={"sha256": again["sha256"]})
    assert response.status_code == 200
    assert store.read("deniz") == theme(**changes)


async def test_an_older_version_needs_an_explicit_request(application, remote, store):
    store.write(theme(version="2.0.0", css=CHANGED))
    async with client(application) as http:
        listed = (await http.post("/api/themes/store")).json()["themes"][0]
        assert (listed["installed_version"], listed["update"]) == ("2.0.0", False)
        refused = await http.put("/api/themes/deniz", json=digest(entry()))
        assert (refused.status_code, refused.json()) == (409, {"detail": "theme_older"})
        assert store.read("deniz").version == "2.0.0"
        asked = await http.put("/api/themes/deniz", json=digest(entry()) | {"downgrade": True})
        assert asked.status_code == 200
    assert store.read("deniz").version == "1.0.0"


@pytest.mark.parametrize("first", ["1.0.0", "1.1.0"])
async def test_two_racing_installs_end_with_the_list_that_was_read_last(
    application, remote, store, monkeypatch, first
):
    """The first install is held inside its write while the list changes and a second one starts."""
    old, new = entry(version=first), entry(version="1.1.0", css=CHANGED)
    remote.body = theme_list(old)
    entered, gate = threading.Event(), threading.Event()
    write = InstalledThemes.write

    def held(self, item, **options):
        if item.sha256 == old["sha256"]:
            entered.set()
            assert gate.wait(20)
        write(self, item, **options)

    monkeypatch.setattr(InstalledThemes, "write", held)
    async with client(application) as http:
        slow = asyncio.create_task(http.put("/api/themes/deniz", json=digest(old)))
        assert await asyncio.to_thread(entered.wait, 20)
        remote.body = theme_list(new)
        quick = asyncio.create_task(http.put("/api/themes/deniz", json=digest(new)))
        await asyncio.sleep(0.1)
        assert not quick.done()
        gate.set()
        assert [(await slow).status_code, (await quick).status_code] == [200, 200]
    assert store.read("deniz") == theme(version="1.1.0", css=CHANGED)


def test_writers_in_other_processes_wait_and_the_newer_version_stays(state_dir, store):
    """The command and the server share one lock, so neither replaces what it has not seen."""
    source = """
import sys
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/tests"]
from support.theme_packages import theme
from app.core.theme_package import ThemeError
from app.services.operations.themes import InstalledThemes
for _ in range(20):
    try:
        InstalledThemes(Path(sys.argv[2])).write(theme(version=sys.argv[3]))
    except ThemeError as error:
        assert str(error) == "theme_older"
"""
    running = [
        subprocess.Popen(
            [sys.executable, "-c", source, str(ROOT), str(state_dir), version],
            stdin=subprocess.DEVNULL,
        )
        for version in ("1.0.0", "1.2.0", "1.1.0")
    ]
    assert [process.wait(50) for process in running] == [0, 0, 0]
    assert store.read("deniz").version == "1.2.0"
    assert os.listdir(store.folder) == ["deniz.json"]


async def test_a_list_that_changed_since_it_was_shown_installs_nothing(application, remote, store):
    remote.body = theme_list(entry(css=CHANGED))
    async with client(application) as http:
        response = await http.put("/api/themes/deniz", json=digest(entry()))
        assert (response.status_code, response.json()) == (409, {"detail": "theme_changed"})
        gone = await http.put("/api/themes/kum", json=digest(entry("kum")))
        assert (gone.status_code, gone.json()) == (404, {"detail": "theme_not_listed"})
        odd = await http.put("/api/themes/Kum", json=digest(entry("kum")))
        assert odd.status_code == 404
    assert store.list() == ()


@pytest.mark.parametrize(
    "body",
    [
        b'{"sha256": "%s", "downgrade": 1}' % (b"0" * 64),
        b"",
        b"[]",
        b"{}",
        b'{"sha256": "x"}',
        b'{"sha256": 1}',
        b'{"sha256": null, "url": 1}',
    ],
)
async def test_a_request_that_is_not_a_digest_never_reaches_the_registry(application, remote, body):
    async with client(application) as http:
        assert (await http.put("/api/themes/deniz", content=body)).status_code == 422
        assert (await http.put("/api/themes/deniz", content=b" " * 2000)).status_code == 413
    assert remote.asked == []


async def choose(sessions, theme_id):
    async with sessions() as session:
        session.add(
            AppearanceSettings(
                id=1,
                selection={"logo": "dial", "background": "upload", "theme": theme_id},
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
        await session.commit()


async def test_removing_the_theme_in_use_clears_that_choice_alone(application, sessions, store):
    store.write(theme())
    store.write(theme("kum"))
    await choose(sessions, "deniz")
    async with client(application) as http:
        assert (await http.delete("/api/themes/kum")).json() == {"removed": "kum"}
        kept = (await http.get("/api/settings/appearance")).json()["selection"]
        assert kept["theme"] == "deniz"
        assert (await http.delete("/api/themes/deniz")).status_code == 200
        left = (await http.get("/api/settings/appearance")).json()["selection"]
        assert left == {"logo": "dial", "background": "upload"}
        assert (await http.get("/api/themes/deniz.css")).status_code == 404
    assert store.list() == ()


async def test_removing_what_is_not_installed_changes_nothing(application, sessions):
    await choose(sessions, "deniz")
    async with client(application) as http:
        for name in ("deniz", "Deniz", "nil"):
            response = await http.delete(f"/api/themes/{name}")
            assert (response.status_code, response.json()) == (
                404,
                {"detail": "theme_not_installed"},
            )
        stored = (await http.get("/api/settings/appearance")).json()["selection"]
    assert stored["theme"] == "deniz"


async def test_a_stored_theme_that_is_not_installed_keeps_every_choice(application, sessions):
    await choose(sessions, "deniz")
    async with client(application) as http:
        assert (await http.get("/api/themes/deniz.css")).status_code == 404
        stored = (await http.get("/api/settings/appearance")).json()["selection"]
    assert stored == {"logo": "dial", "background": "upload", "theme": "deniz"}


# Storage


def missing(state_dir):
    state_dir.rmdir()


def read_only(state_dir):
    state_dir.chmod(0o500)


def open_folder(state_dir):
    (state_dir / "themes").mkdir(mode=0o755)
    (state_dir / "themes").chmod(0o755)


def linked_folder(state_dir):
    (state_dir / "real").mkdir(mode=0o700)
    (state_dir / "themes").symlink_to(state_dir / "real")


@pytest.mark.parametrize("damage", [missing, read_only, open_folder, linked_folder])
async def test_without_usable_storage_the_list_is_empty_and_installing_says_so(
    application, state_dir, damage
):
    if damage is read_only and os.geteuid() == 0:
        pytest.skip("root writes everywhere")
    damage(state_dir)
    try:
        async with client(application) as http:
            assert (await http.get("/api/themes")).json() == {"themes": []}
            response = await http.put("/api/themes/deniz", json=digest(entry()))
        assert response.status_code == 503
        assert response.json() == {"detail": "theme_storage_unavailable"}
    finally:
        if state_dir.exists():
            state_dir.chmod(0o700)


def test_another_accounts_state_directory_gets_no_folder(monkeypatch, state_dir, store):
    owner = os.geteuid()
    monkeypatch.setattr("app.services.operations.themes.os.geteuid", lambda: owner + 1)
    with pytest.raises(ThemeError, match="theme_storage_unavailable"):
        store.write(theme())
    assert list(state_dir.iterdir()) == []


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        json.dumps(entry("other")).encode(),
        json.dumps(entry() | {"css": PLAIN + "body{color:red}"}).encode(),
        json.dumps(entry(css=PLAIN + "body{color:red}")).encode(),
        json.dumps(entry()).encode() + b" " * 70_000,
    ],
)
def test_a_stored_file_is_checked_again_and_a_damaged_one_can_be_replaced_or_removed(
    store, caplog, content
):
    store.write(theme("kum"))
    path = store.folder / "deniz.json"
    path.write_bytes(content)
    path.chmod(0o600)
    with caplog.at_level(logging.WARNING):
        assert store.read("deniz") is None
        assert [item.id for item in store.list()] == ["kum"]
    assert {record.event for record in caplog.records} == {"THEME_UNUSABLE"}
    store.write(theme())
    assert store.read("deniz") == theme()
    path.write_bytes(content)
    assert store.remove("deniz") is True
    assert store.remove("deniz") is False


def test_an_installed_theme_outside_its_version_range_is_still_served(store):
    old = theme(healthos_min="0.1.0", healthos_max_exclusive="0.2.0")
    store.write(old)
    assert store.read("deniz") == old


def test_a_refused_sheet_is_never_written(store):
    with pytest.raises(RuleBroken):
        store.write(theme(css="body{color:red}"))
    assert not store.folder.exists()


# Several themes at once


def test_the_number_of_installed_themes_is_limited(store):
    store.write_all([theme(f"t{number}") for number in range(MAX_INSTALLED)])
    with pytest.raises(ThemeError, match="theme_limit"):
        store.write(theme())
    assert len(store.list()) == MAX_INSTALLED
    store.write(theme("t0", version="1.1.0"))  # Replacing one is still possible.
    assert store.remove("t1") is True
    store.write(theme())


async def test_a_full_folder_beside_a_full_list_is_checked_once(application, remote, store):
    def sheet(number):
        return ORDER + (
            f"@layer theme {{ :root {{ color-scheme: dark; --page: #{number:06x} }} }}\n"
        )

    sheet_problem_list.cache_clear()
    store.write_all([theme(f"i{n}", sheet(n)) for n in range(MAX_INSTALLED)])
    remote.body = theme_list(*[entry(f"l{n}", sheet(1000 + n)) for n in range(MAX_THEMES)])
    async with client(application) as http:
        assert (await http.post("/api/themes/store")).status_code == 200
        before = sheet_problem_list.cache_info().misses
        assert before == MAX_INSTALLED + MAX_THEMES
        assert (await http.post("/api/themes/store")).status_code == 200
        assert len((await http.get("/api/themes")).json()["themes"]) == MAX_INSTALLED
    assert sheet_problem_list.cache_info().misses == before


def failing(monkeypatch, name, fails):
    """Make one ``os`` call of the storage fail when ``fails(its first argument)`` says so."""
    real = getattr(os, name)

    def call(target, *arguments, **options):
        if fails(target):
            raise OSError(28, "No space left on device")
        return real(target, *arguments, **options)

    monkeypatch.setattr(f"app.services.operations.themes.os.{name}", call)


def contents(store):
    return {path.name: path.read_bytes() for path in store.folder.iterdir()}


@pytest.mark.parametrize(
    "name, fails",
    [
        ("open", lambda target: str(target).startswith("..kum")),
        ("link", lambda target: target == "kum.json"),
        ("replace", lambda target: target == ".kum.json.new.tmp"),
    ],
)
def test_a_write_that_fails_at_the_last_theme_undoes_the_others(store, monkeypatch, name, fails):
    store.write_all([theme(), theme("kum")])
    before = contents(store)
    failing(monkeypatch, name, fails)
    chosen = [theme(version="2.0.0"), theme("yeni"), theme("kum", version="2.0.0")]
    with pytest.raises(ThemeError, match="theme_storage_unavailable") as caught:
        store.write_all(chosen)
    assert caught.value.ids == ()
    assert contents(store) == before


def test_what_cannot_be_undone_is_named(store, monkeypatch):
    store.write(theme("kum"))
    failing(monkeypatch, "replace", lambda target: target == ".kum.json.new.tmp")
    failing(monkeypatch, "unlink", lambda target: target == "deniz.json")
    with pytest.raises(ThemeError) as caught:
        store.write_all([theme(), theme("kum", version="2.0.0")])
    assert caught.value.ids == ("deniz",)
    assert [(item.id, item.version) for item in store.list()] == [
        ("deniz", "1.0.0"),
        ("kum", "1.0.0"),
    ]


def test_the_next_change_clears_what_an_interrupted_write_left(store):
    store.write(theme())
    for name in ("..deniz.json.new.tmp.0123.tmp", ".deniz.json.new.tmp", ".deniz.json.old.tmp"):
        (store.folder / name).write_bytes(b"half")
    assert [item.id for item in store.list()] == ["deniz"]
    store.write(theme(version="1.0.1"))
    assert os.listdir(store.folder) == ["deniz.json"]


async def test_the_reason_for_an_unavailable_list_is_logged_without_the_address(
    application, remote, caplog
):
    remote.status = 404
    with caplog.at_level(logging.WARNING):
        async with client(application) as http:
            assert (await http.post("/api/themes/store")).status_code == 503
    (record,) = [item for item in caplog.records if "list of themes" in item.getMessage()]
    assert (record.event, record.reason) == ("THEME_LIST_UNAVAILABLE", "status_404")
    assert "registry.example" not in record.getMessage()


async def test_the_built_in_default_can_never_be_installed(application, remote, store):
    remote.body = theme_list(entry("nil"))
    async with client(application) as http:
        listed = await http.post("/api/themes/store")
        response = await http.put("/api/themes/nil", json={"sha256": "0" * 64})
    for answer in (listed, response):
        assert (answer.status_code, answer.json()["detail"]["field"]) == (502, "id")
    assert store.list() == ()
