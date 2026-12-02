"""Private extension routes: matching, query and body inputs, results and send headers."""

import json
from dataclasses import dataclass, field
from types import MappingProxyType, SimpleNamespace

import pytest
from starlette.requests import Request

from app.api import plugin_dispatch as dispatch
from app.api.plugin_extension_http import ExtensionError
from app.core.plugin_types import Budgets

OWNER = "example.routes"


def _route(method, path, **options):
    values = {
        "method": method,
        "path": path,
        "max_body_bytes": 1024,
        "query_fields": None,
        "input_schema": None,
    } | options
    return SimpleNamespace(
        interface="routes", options=values, registration=SimpleNamespace(callback=None)
    )


@dataclass(eq=False)
class Published:
    plugin_id: str = OWNER
    descriptors: tuple = ()
    dispatch: object = None


@dataclass
class Runtime:
    published: dict = field(default_factory=dict)
    budgets: Budgets = field(default_factory=lambda: Budgets(json_input_bytes=512))

    def snapshot(self):
        return self.published


def _runtime(*routes):
    return Runtime({OWNER: Published(descriptors=routes)})


def test_plain_converts_mappings_and_tuples_recursively():
    value = MappingProxyType({"a": (1, MappingProxyType({"b": (2,)})), "c": [3]})
    assert dispatch.plain(value) == {"a": [1, {"b": [2]}], "c": [3]}


@pytest.mark.parametrize(
    ("route", "path", "expected"),
    [
        ("/days/{day}", "/days/2097-03-10", ((True, True, False), {"day": "2097-03-10"})),
        ("/days/{day}", "/days/a/b", None),
        ("/days/{day}", "/weeks/1", None),
        ("/days/{day}", "/days/..", None),
        ("/days/{day}", "/days/a b", None),
        ("/days/{day}", "/days/" + "x" * 129, None),
    ],
)
def test_route_parameters_are_matched_segment_by_segment(route, path, expected):
    assert dispatch.parameters(route, path) == expected


def test_most_literal_route_wins():
    general = _route("GET", "/items/{item}")
    special = _route("GET", "/items/latest")
    match = dispatch.route_match(_runtime(general, special), OWNER, "/items/latest", "GET")
    assert match.entry is special
    assert match.params == {}
    match = dispatch.route_match(_runtime(general, special), OWNER, "/items/42", "GET")
    assert (match.entry, match.params) == (general, {"item": "42"})


@pytest.mark.parametrize(
    ("plugin_id", "path", "method"),
    [
        ("Not-An-Id", "/items/1", "GET"),
        (OWNER, "/assets/x", "GET"),
        ("example.absent", "/items/1", "GET"),
        (OWNER, "/items/1", "POST"),
        (OWNER, "/other", "GET"),
    ],
)
def test_unmatched_routes_are_unavailable(plugin_id, path, method):
    runtime = _runtime(_route("GET", "/items/{item}"), SimpleNamespace(interface="jobs"))
    with pytest.raises(ExtensionError) as raised:
        dispatch.route_match(runtime, plugin_id, path, method)
    assert (raised.value.status_code, raised.value.detail) == (404, "route_unavailable")


def test_registered_body_limit_is_the_smaller_of_route_and_runtime_budget():
    services = dispatch.PluginExtensions(runtime=_runtime(_route("POST", "/notes")))
    assert dispatch.registered_body_limit(services, f"/api/plugins/{OWNER}/notes", "POST") == 512
    services = dispatch.PluginExtensions(
        runtime=_runtime(_route("POST", "/notes", max_body_bytes=100))
    )
    assert dispatch.registered_body_limit(services, f"/api/plugins/{OWNER}/notes", "POST") == 100
    for path in ("/api/other", f"/api/plugins/{OWNER}", f"/api/plugins/{OWNER}/missing"):
        assert dispatch.registered_body_limit(services, path, "POST") is None
    assert dispatch.registered_body_limit(None, f"/api/plugins/{OWNER}/notes", "POST") is None
    assert (
        dispatch.registered_body_limit(
            dispatch.PluginExtensions(), f"/api/plugins/{OWNER}/notes", "POST"
        )
        is None
    )


SCHEMA = {"day": {"type": "string"}, "count": {"type": "integer", "minimum": 1}}


def test_query_fields_are_decoded_and_validated_against_the_schema():
    assert dispatch.query_fields(b"", None) == {}
    assert dispatch.query_fields(b"day=2097-03-10&count=3", SCHEMA) == {
        "day": "2097-03-10",
        "count": "3",
    }


@pytest.mark.parametrize(
    ("raw", "schema"),
    [
        (b"day=1", None),
        (b"day=1&day=2", SCHEMA),
        (b"other=1", SCHEMA),
        (b"count=0", SCHEMA),
        (b"count=x", SCHEMA),
        (b"day=%zz", SCHEMA),
        (b"day=\xff", SCHEMA),
        (b"day=" + b"x" * 8200, SCHEMA),
        (b"novalue", SCHEMA),
    ],
    ids=[
        "no-schema",
        "repeated",
        "unknown",
        "minimum",
        "not-json",
        "percent",
        "non-ascii",
        "long",
        "strict",
    ],
)
def test_invalid_queries_are_refused(raw, schema):
    with pytest.raises(ExtensionError) as raised:
        dispatch.query_fields(raw, schema)
    assert (raised.value.status_code, raised.value.detail) == (400, "invalid_query")


def test_json_results_are_bounded_and_head_has_no_body():
    response = dispatch.json_result({"steps": 1}, 100, head=False)
    assert json.loads(response.body) == {"steps": 1}
    assert response.headers["cache-control"] == "no-store"
    assert dispatch.json_result({"steps": 1}, 100, head=True).body == b""
    for value, limit in (({"steps": 1}, 5), ({"x": float("nan")}, 100), ({1: "a"}, 100)):
        with pytest.raises(ExtensionError) as raised:
            dispatch.json_result(value, limit, head=False)
        assert (raised.value.status_code, raised.value.detail) == (502, "invalid_route_result")


def _request(method="POST", headers=(), body=b"", query=b"", state=None):
    sent = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return sent.pop(0) if sent else {"type": "http.disconnect"}

    app = SimpleNamespace(state=SimpleNamespace(plugin_api=state))
    scope = {
        "type": "http",
        "method": method,
        "path": "/",
        "headers": [(name.lower(), value) for name, value in headers],
        "query_string": query,
        "app": app,
    }
    return Request(scope, receive)


def test_extensions_must_be_configured():
    with pytest.raises(ExtensionError) as raised:
        dispatch.extensions(_request().scope)
    assert (raised.value.status_code, raised.value.detail) == (503, "extension_unavailable")
    services = dispatch.PluginExtensions()
    request = _request(state=SimpleNamespace(extensions=services))
    assert dispatch.extensions(request.scope) is services


def _context(owner):
    archive = SimpleNamespace(daily="daily", query="query", append_records="write")
    return SimpleNamespace(
        settings={},
        work="work",
        secrets="secrets",
        download="download",
        archive=archive,
        db="db",
        jobs="jobs",
        metrics=SimpleNamespace(history="history"),
        http="http",
        health="health",
    )


def _match(**options):
    route = _route("POST", "/notes", **options)
    return dispatch.RouteMatch(Published(descriptors=(route,)), route, {"id": "7"})


async def test_route_call_for_a_write_carries_writers_and_the_parsed_body():
    services = dispatch.PluginExtensions(context=_context)
    request = _request(
        headers=[(b"content-type", b"application/merge+json"), (b"authorization", b"x")],
        body=b'{"note": "synthetic"}',
    )
    call = await dispatch.route_call(request, services, _match(), 512)
    assert call.json == {"note": "synthetic"}
    assert (call.db, call.jobs, call.http, call.health) == ("db", "jobs", "http", "health")
    assert dict(call.path) == {"id": "7"}
    assert dict(call.headers) == {"content-type": "application/merge+json"}


async def test_route_call_for_a_read_gets_read_only_services():
    services = dispatch.PluginExtensions(context=_context, readonly_db=lambda owner: "readonly")
    call = await dispatch.route_call(_request("GET"), services, _match(), 512)
    assert call.db == "readonly"
    assert (call.archive.daily, call.archive.query) == ("daily", "query")
    assert not hasattr(call.archive, "append_records")
    assert call.metrics.history == "history"
    assert not hasattr(call, "jobs")


SETTINGS_SCHEMA = {
    "type": "object",
    "properties": {"note": {"type": "string"}},
    "required": ["note"],
    "additionalProperties": False,
}


@pytest.mark.parametrize(
    ("headers", "body", "status", "code"),
    [
        (
            [(b"content-type", b"application/json"), (b"content-type", b"text/plain")],
            b"",
            415,
            "unsupported_media",
        ),
        ([(b"content-type", b"text/plain")], b"note", 415, "unsupported_media"),
        ([(b"content-type", b"application/json")], b"[1]", 400, "invalid_json"),
        ([(b"content-type", b"application/json")], b'{"other": "x"}', 400, "invalid_json"),
    ],
    ids=["two-types", "not-json", "not-object", "schema"],
)
async def test_route_call_refuses_bodies_that_do_not_fit_the_input_schema(
    headers, body, status, code
):
    services = dispatch.PluginExtensions(context=_context)
    request = _request(headers=headers, body=body)
    with pytest.raises(ExtensionError) as raised:
        await dispatch.route_call(request, services, _match(input_schema=SETTINGS_SCHEMA), 512)
    assert (raised.value.status_code, raised.value.detail) == (status, code)


async def test_route_call_needs_a_call_context():
    with pytest.raises(ExtensionError, match="extension_unavailable"):
        await dispatch.route_call(_request(), dispatch.PluginExtensions(), _match(), 512)


class Sending:
    def __init__(self):
        self.requests = []


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        ([], 503, "extension_unavailable"),
        ([(b"idempotency-key", b"a"), (b"idempotency-key", b"b")], 400, "invalid_delivery_key"),
        ([(b"idempotency-key", b"not valid!")], 400, "invalid_delivery_key"),
        ([(b"x-healthos-retry", b"1")], 400, "invalid_delivery_key"),
        ([(b"idempotency-key", b"a"), (b"x-healthos-retry", b"yes")], 400, "invalid_delivery_key"),
    ],
    ids=["no-service", "two-keys", "bad-key", "retry-without-key", "bad-retry"],
)
async def test_send_refuses_ambiguous_delivery_headers(headers, status, code):
    sending = None if code == "extension_unavailable" else Sending()
    state = SimpleNamespace(extensions=dispatch.PluginExtensions(sending=sending))
    with pytest.raises(ExtensionError) as raised:
        await dispatch.send(_request(headers=headers, state=state), OWNER, "sender")
    assert (raised.value.status_code, raised.value.detail) == (status, code)
