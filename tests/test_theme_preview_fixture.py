"""The browser checks' stand-in theme server answers as the real routes do.

``frontend/preview/theme-routes.cjs`` serves the page in every browser check. Here it and the
application get the same list, the same installed themes and the same requests, one after another;
status, headers and body have to be equal at every step.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest
from support.theme_packages import BUILT, ROOT
from test_themes_api import INDEX, JOB, MARK, application, client, remote, state_dir, store

from app import main
from app.api import themes as routes
from app.core.auth import COOKIE_NAME
from app.core.theme_package import read_theme
from app.services.operations.themes import ThemeRegistry

__all__ = ["application", "remote", "state_dir", "store"]  # Fixtures of the route tests.

PREVIEW = ROOT / "frontend" / "preview"
ORIGIN = "http://localhost"
WRITE = MARK | {"Origin": ORIGIN}
PROGRAM = """
const [folder] = process.argv.slice(1), input = JSON.parse(require("node:fs").readFileSync(0));
const stand = require(folder + "/theme-routes.cjs");
const own = require(folder + "/installed-themes.cjs");
const { INCOMPATIBLE, LIST_REFUSED, RULE, STATUS, THREE, broken, invented, pack } = stand;
const { sha256, css, id, ...fields } = invented("orman");
const present = [invented("kagit"), invented("orman", "2.0.0")];
const listed = [invented("deniz"), invented("kagit", "1.1.0"), invented("orman"),
  invented("constructor"),
  pack("bir", fields, broken(1)), pack("iki", fields, broken(2)),
  pack("eski", { ...fields, healthos_max_exclusive: "0.3.1.1", healthos_min: "0.3.1" }, css)];
const known = { ...THREE, refusals: THREE.refusals.slice(0, 2) };  // The third is a later server's.
const out = { listed, present, STATUS, LIST_REFUSED,
  project: own.installed().map(name => own.projectTheme(name)),
  answered: own.installed().map(name => own.themeAnswer("/api/themes/" + name + ".css")),
  all: own.themeAnswer("/api/themes"), elsewhere: own.themeAnswer("/api/themes-x") };
out.answers = input.runs.map(({ steps, versions, ...state }) => {
  const [installed, offered] = versions || [];
  const server = stand.themeServer(versions ? {
    installed: [invented("kagit", installed), present[1]], listed: [invented("kagit", offered)],
  } : { listed, installed: present });
  server.problems = new Map([["bir", RULE], ["iki", known], ["eski", INCOMPATIBLE]]);
  Object.assign(server, state);
  const lower = headers => Object.fromEntries(
    Object.entries(headers).map(([key, value]) => [key.toLowerCase(), value]));
  return steps.map(([method, path, headers, body]) => server.handle({
    request: () => ({
      postData: () => body, headers: () => lower(headers), url: () => input.origin + path,
    }),
    fulfill: response => response,
  }, path, method));
});
console.log(JSON.stringify(out));
"""


def stand_in(*runs: dict) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.fail("node is required: the fixture can only be read by evaluating it")
    return json.loads(
        subprocess.run(
            [node, "-e", PROGRAM, str(PREVIEW)],
            input=json.dumps({"origin": ORIGIN, "runs": runs}),
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    )


@pytest.fixture(scope="module")
def shared() -> dict:
    return stand_in()


def body(answer_body: str, headers: dict) -> object:
    return json.loads(answer_body) if "json" in headers["content-type"] else answer_body


async def compare(application, headers: dict, steps: list, answers: list) -> None:
    # The page's policy and the length belong to every response of HealthOS, not to these routes.
    unnamed = {"content-security-policy", "content-length"}
    async with client(application, headers) as http:
        for (method, path, extra, content), other in zip(steps, answers, strict=True):
            real = await http.request(method, path, headers=extra, content=content)
            kept = {key: value for key, value in real.headers.items() if key not in unnamed}
            seen = (real.status_code, kept, body(real.text, kept))
            assert (other["status"], other["headers"], body(other["body"], kept)) == seen, (
                method,
                path,
                content,
            )


def digests(shared: dict) -> dict[str, str]:
    return {item["id"]: read_theme(item).digest for item in shared["listed"]}


def install(theme_id: str, headers: dict = WRITE, **fields) -> tuple:
    return "PUT", f"/api/themes/{theme_id}", headers, json.dumps(fields)


@pytest.fixture
def prepared(application, remote, store, shared):
    """The application with the stand-in's list and installed themes, and a browser's login."""
    remote.body = json.dumps({"schema_version": 1, "themes": shared["listed"]}).encode()
    for item in shared["present"]:
        store.write(read_theme(item))
    cookie = f"{COOKIE_NAME}={application.state.ui_sessions.issue()}"
    return application, {"Cookie": cookie}


def ask(method: str, path: str = "", headers: dict | None = None) -> tuple:
    return method, "/api/themes" + path, WRITE if headers is None else headers, None


async def test_every_step_of_the_store_is_answered_alike(prepared, shared):
    application, login = prepared
    shown, zeros = digests(shared), "0" * 64
    steps = [
        ask("GET"),
        ask("GET", "/kagit.css"),
        ask("GET", "/kagit.css?0.5"),
        ask("POST", "/store"),
        install("deniz", sha256=shown["deniz"]),
        ask("GET", "/deniz.css"),
        install("kagit", sha256=shown["kagit"]),
        ask("GET", "/kagit.css"),
        install("orman", sha256=shown["orman"]),  # Older than the installed one.
        install("orman", sha256=shown["orman"], downgrade=False),
        install("orman", sha256=shown["orman"], downgrade=True),
        install("constructor", sha256=shown["constructor"]),
        *(install(theme_id, sha256=shown[theme_id]) for theme_id in ("bir", "iki", "eski")),
        install("deniz", sha256=zeros),
        install("yok", sha256=zeros),
        install("Deniz", sha256=zeros),
        install("deniz", sha256="x"),
        install("deniz"),
        install("deniz", sha256=zeros, extra=1),
        install("deniz", sha256=zeros, downgrade="yes"),
        ask("POST", "/store"),
        ask("GET"),
        ask("DELETE", "/deniz"),
        ask("DELETE", "/deniz"),
        ask("DELETE", "/Deniz"),
        ask("GET", "/deniz.css"),
        ask("GET"),
    ]
    await compare(application, login, steps, stand_in({"steps": steps})["answers"][0])


async def test_malformed_install_is_answered_and_the_next_install_can_succeed(prepared, shared):
    application, login = prepared
    digest = digests(shared)["deniz"]
    steps = [
        *(("PUT", "/api/themes/deniz", WRITE, content) for content in ("{", "null", "[]", None)),
        install("deniz", sha256=[digest]),
        install("deniz", sha256=digest + "\n"),
        install("deniz", sha256=digest),
        ask("GET", "/deniz.css"),
    ]
    answers = stand_in({"steps": steps})["answers"][0]
    assert [answer["status"] for answer in answers] == [422] * 6 + [200, 200]
    await compare(application, login, steps, answers)


@pytest.mark.parametrize(
    ("installed", "offered", "update", "status"),
    [
        ("1.0.0", "1.0.0-rc.1", False, 409),
        ("1.0.0-rc.1", "1.0.0", True, 200),
        ("1.0.0-rc.2", "1.0.0-rc.10", True, 200),
        ("1.0.0-rc.1", "1.0.0-rc.1.extra", True, 200),
        ("1.0.0-rc.a", "1.0.0-rc.Z", False, 409),
        ("1.0.0-0", "1.0.0-0a", True, 200),
        ("1.0.0+build.2", "1.0.0+build.1", False, 200),
        ("9007199254740992.0.0", "9007199254740993.0.0", True, 200),
    ],
)
async def test_semver_offer_and_downgrade_match_the_real_store(
    prepared, remote, store, shared, installed, offered, update, status
):
    application, login = prepared
    paper = next(item for item in shared["listed"] if item["id"] == "kagit")
    store.write(read_theme(paper | {"version": installed}), downgrade=True)
    entry = paper | {"version": offered}
    remote.body = json.dumps({"schema_version": 1, "themes": [entry]}).encode()
    digest = read_theme(entry).digest
    steps = [
        ask("POST", "/store"),
        install("kagit", sha256=digest),
        install("kagit", sha256=digest, downgrade=True),
        ask("GET"),
    ]
    answers = stand_in({"steps": steps, "versions": [installed, offered]})["answers"][0]
    assert json.loads(answers[0]["body"])["themes"][0]["update"] is update
    assert [answer["status"] for answer in answers] == [200, status, 200, 200]
    await compare(application, login, steps, answers)


async def test_what_is_no_route_and_who_is_not_admitted_is_answered_alike(prepared, shared):
    application, login = prepared
    foreign = WRITE | {"Origin": "http://elsewhere.example"}
    writes = [
        ("POST", "/api/themes/store", None),
        ("DELETE", "/api/themes/kagit", None),
        ("PUT", "/api/themes/deniz", json.dumps({"sha256": digests(shared)["deniz"]})),
    ]
    steps = [
        *(ask("GET", path, {}) for path in ("/kagit", "/store", "/a/b", "/nil.css", "/..%2Fx.css")),
        *(ask("GET", path, {}) for path in ("/constructor.css", "/Kagit.css")),
        ask("POST"),
        ask("PUT", "/store"),
        ask("DELETE", "/kagit.css"),
        *(
            (method, path, headers, content)
            for headers in ({}, {"Origin": ORIGIN}, foreign, MARK)
            for method, path, content in writes
        ),
    ]
    await compare(application, login, steps, stand_in({"steps": steps})["answers"][0])


async def test_without_a_configured_login_both_only_read(monkeypatch, prepared, remote):
    application, _ = prepared
    settings = application.state.settings.model_copy(update={"app_ui_token": None})
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    opened = main.create_app()
    opened.state.theme_registry = remote.themes()
    steps = [ask("GET"), ask("GET", "/kagit.css"), ask("POST", "/store"), ask("DELETE", "/kagit")]
    answers = stand_in({"steps": steps, "login": False})["answers"][0]
    await compare(opened, {}, steps, answers)


@pytest.mark.parametrize("error", ["registry_off", "registry_unavailable", "theme_list_refused"])
async def test_a_list_that_cannot_be_read_is_answered_alike(prepared, remote, shared, error):
    application, login = prepared
    if error == "registry_off":
        application.state.theme_registry = ThemeRegistry("off")
    elif error == "registry_unavailable":
        remote.status = 404
    else:
        wrong = shared["listed"][0] | {"sha256": "0" * 64}
        remote.body = json.dumps({"schema_version": 1, "themes": [wrong]}).encode()
    detail = shared["LIST_REFUSED"] if error == "theme_list_refused" else error
    steps = [
        ask("POST", "/store"),
        install("deniz", sha256=digests(shared)["deniz"]),
        ask("GET"),
        ask("DELETE", "/kagit"),
    ]
    answers = stand_in({"steps": steps, "storeError": detail})["answers"][0]
    await compare(application, login, steps, answers)


def test_the_other_refusals_have_the_status_of_the_real_ones(shared):
    status = shared["STATUS"]
    assert {code: status.get(code) for code in routes.STATUS} == routes.STATUS
    source = (ROOT / "app/api/themes.py").read_text(encoding="utf-8")
    assert f'HTTPException({status["theme_body_timeout"]}, "theme_body_timeout")' in source


async def test_the_runners_themes_are_the_projects_own_as_the_server_would_have_them(
    application, store, shared
):
    """What the runner's stand-in backend makes of ``themes/`` is what the server would."""
    assert [item["id"] for item in shared["project"]] == list(BUILT)
    for item in shared["project"]:
        store.write(read_theme(item))
    steps = [ask("GET"), *(ask("GET", f"/{name}.css") for name in BUILT)]
    await compare(application, JOB, steps, [shared["all"], *shared["answered"]])
    assert shared["elsewhere"] is None
    assert INDEX.endswith("/index.json")
