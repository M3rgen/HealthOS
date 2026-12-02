"""Operator-staged webhook deployment, including both native proxy parsers."""

from __future__ import annotations

import http.client
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import uvicorn
import yaml
from starlette.responses import Response

from app.core.host_validation import HostValidationMiddleware, PublicWebhookPolicy
from app.core.receiver_endpoints import APPLE_RECEIVER_PATH
from scripts.compose_apple_receiver_probe import check_public_auth
from scripts.render_receiver_ingress import (
    approved_routes,
    check_caddy_routes,
    check_tunnel_routes,
    render_caddy,
    tunnel_config,
)

GOOGLE_HOST = "google.example"
GOOGLE_PATH = "/webhooks/google-health"
GOOGLE = "https://" + GOOGLE_HOST + GOOGLE_PATH
APPLE = "https://phone.example" + APPLE_RECEIVER_PATH
RECEIVER = {
    "plugin_id": "example.hook",
    "handler": "ingest",
    "path": "/webhooks/example-hook",
    "endpoint": "https://phone.example:8443/webhooks/example-hook",
}
TUNNEL = "00000000-0000-4000-8000-000000000001"


@pytest.mark.parametrize(
    "record",
    [
        {"endpoint": "https://localhost/webhooks/example-hook"},
        {"endpoint": "https://phone.example/webhooks/example-hook?x"},
        {"endpoint": "https://phone.example/webhooks/stale"},
        {"path": "/webhooks/google-health", "endpoint": GOOGLE},
        {"path": "/webhooks/*", "endpoint": "https://phone.example/webhooks/*"},
        {"plugin_id": "m3rgen.apple"},
        {"method": "GET"},
    ],
)
def test_staging_requires_an_exact_operator_approved_tuple(record):
    with pytest.raises(ValueError):
        approved_routes(GOOGLE, [RECEIVER | record])


def test_staging_rejects_collisions_and_keeps_shared_host_routes_separate():
    with pytest.raises(ValueError):
        approved_routes(GOOGLE, [RECEIVER, RECEIVER])
    routes = approved_routes(
        GOOGLE, [RECEIVER | {"endpoint": GOOGLE.replace("google-health", "example-hook")}]
    )
    assert routes[0].hostname == routes[1].hostname
    assert render_caddy(routes).count("reverse_proxy app:8000") == 2


def test_core_apple_ingress_is_opt_in_and_plugin_cannot_claim_it():
    path = "/webhooks/apple-health"
    endpoint = "https://phone.example:8443" + path
    assert path not in render_caddy(approved_routes(GOOGLE, []))
    apple_only = approved_routes(None, [], apple_endpoint=endpoint)
    assert len(apple_only) == 1 and apple_only[0].path == path
    assert "google-health" not in render_caddy(apple_only)
    with pytest.raises(ValueError):
        approved_routes(None, [])
    routes = approved_routes(GOOGLE, [RECEIVER], apple_endpoint=endpoint)
    assert render_caddy(routes).count("method POST") == 3
    assert f"path {path}" in render_caddy(routes)
    assert {
        "hostname": "phone.example",
        "path": f"^{path}$",
        "service": "http://127.0.0.1:8000",
    } in (tunnel_config(routes, TUNNEL, "/example/credentials", 8000)["ingress"])
    with pytest.raises(ValueError):
        approved_routes(GOOGLE, [RECEIVER | {"path": path, "endpoint": endpoint}])


@pytest.mark.parametrize("opt_in", [False, True])
def test_verifier_checks_the_complete_approved_program(opt_in):
    routes = approved_routes(GOOGLE, [RECEIVER] if opt_in else [])
    caddy = render_caddy(routes)
    assert not check_caddy_routes(caddy, routes)
    for before, after in [
        ("method POST", "method GET"),
        ("host google.example", "host *.example"),
        ("http.request.orig_uri", "http.request.uri.path"),
        ("reverse_proxy app:8000", "reverse_proxy wrong:8000"),
        ("respond 404", "reverse_proxy app:8000"),
        ("handle @google_health_webhook", "handle"),
    ]:
        assert check_caddy_routes(caddy.replace(before, after), routes)
    cfg = tunnel_config(routes, TUNNEL, "/example/credentials", 8000)
    text = yaml.safe_dump(cfg, sort_keys=False)
    assert not check_tunnel_routes(text, cfg)
    for changed in [
        text.replace("^/webhooks/google-health$", "^/webhooks/"),
        text.replace("google.example", "*.example"),
        text.replace("http_status:404", "http://127.0.0.1:8000"),
        text.replace("127.0.0.1:8000", "elsewhere.example"),
        text + "originRequest: {httpHostHeader: localhost}\n",
        "ingress: []\n" + text,
    ]:
        assert check_tunnel_routes(changed, cfg)
    if opt_in:
        assert check_caddy_routes(caddy, routes[:1])
        assert check_tunnel_routes(
            text, tunnel_config(routes[:1], TUNNEL, "/example/credentials", 8000)
        )


def binary(name):
    executable = shutil.which(name)
    if executable:
        return executable
    if os.environ.get("HEALTHOS_REQUIRE_INGRESS_TOOLS") == "1":
        pytest.fail(f"{name} is required for ingress acceptance")
    pytest.skip(f"{name} is required for native ingress validation")


def run(*cmd, env=None):
    return subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=10, env=env)


@pytest.mark.parametrize("opt_in", [False, True])
def test_cloudflared_real_parser_and_rule_selection(tmp_path, opt_in):
    cloudflared = binary("cloudflared")
    routes = approved_routes(GOOGLE, [RECEIVER] if opt_in else [])
    origin = "http://127.0.0.1:8000"
    config = tunnel_config(routes, TUNNEL, str(tmp_path / "unused.json"), 8000)
    staged = tmp_path / "cloudflared.yml"
    staged.write_text(yaml.safe_dump(config, sort_keys=False))
    cmd = (cloudflared, "tunnel", "--config", staged, "ingress")
    run(*cmd, "validate")
    for url, forwarded in (
        (GOOGLE, True),
        (RECEIVER["endpoint"], opt_in),
        (GOOGLE + "/", False),
        ("https://other.example" + GOOGLE_PATH, False),
        (GOOGLE.replace(GOOGLE_PATH, "/webhooks/example-hook"), False),
        (GOOGLE.replace(GOOGLE_PATH, "/webhooks/other"), False),
        (GOOGLE.replace(GOOGLE_PATH, "/login"), False),
        (GOOGLE.replace(GOOGLE_PATH, "/api/status"), False),
        (GOOGLE.replace(GOOGLE_PATH, "/"), False),
    ):
        result = run(*cmd, "rule", url)
        assert "service: " + (origin if forwarded else "http_status:404") in result.stdout


@contextmanager
def origin_server(*, apple_endpoint: str | None = None):
    grants = {RECEIVER["path"]: SimpleNamespace(endpoint=RECEIVER["endpoint"])}
    forwarded = []

    async def lookup(scope):
        return grants.get(scope["path"])

    async def endpoint(scope, receive, send):
        forwarded.append((scope["path"], dict(scope["headers"])[b"host"]))
        status = 401 if scope["path"] == APPLE_RECEIVER_PATH else 204
        await Response(status_code=status)(scope, receive, send)

    app = HostValidationMiddleware(
        endpoint, policy=PublicWebhookPolicy(GOOGLE, lookup, apple_endpoint=apple_endpoint)
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(
            uvicorn.Config(app, lifespan="off", log_level="error", proxy_headers=False)
        )
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            yield sock.getsockname()[1], grants, forwarded
        finally:
            server.should_exit = True
            worker.join(5)
            assert not worker.is_alive()


def test_compose_probe_requires_denial_when_disabled_and_authentication_when_enabled():
    with origin_server() as (port, grants, forwarded):
        grants.clear()
        check_public_auth(str(port))
        grants[APPLE_RECEIVER_PATH] = SimpleNamespace(endpoint=APPLE)
        check_public_auth(str(port))
        with pytest.raises(RuntimeError, match="unexpected response from the Apple receiver"):
            check_public_auth(str(port), enabled=True)
        assert not forwarded

    with origin_server(apple_endpoint=APPLE) as (port, _, forwarded):
        check_public_auth(str(port), enabled=True)
        assert forwarded == [(APPLE_RECEIVER_PATH, b"phone.example")]
        with pytest.raises(RuntimeError, match="unexpected response from the Apple receiver"):
            check_public_auth(str(port))


def request(port, method, host, path, *, sni=GOOGLE_HOST, headers=None, body=None):
    with socket.create_connection(("127.0.0.1", port), timeout=2) as raw:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # disposable local Caddy CA in the test directory
        with ctx.wrap_socket(raw, server_hostname=sni) as sock:
            conn = http.client.HTTPConnection("127.0.0.1")
            conn.sock = sock
            conn.request(method, path, body=body, headers={"Host": host, **(headers or {})})
            response = conn.getresponse()
            response.read()
            return response.status


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def live_proxy(tmp_path, production, origin_port, sni=GOOGLE_HOST):
    caddy = binary("caddy")
    env = os.environ | {
        "HOME": str(tmp_path),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }
    staged = tmp_path / "Caddyfile"
    staged.write_text(production)
    run(caddy, "validate", "--adapter", "caddyfile", "--config", staged, env=env)
    port = free_port()
    # The matcher/handler program stays identical. Local bindings, a local CA
    # and a loopback upstream replace the Compose network for this live probe.
    local = production.replace(
        "{\n",
        "{\n"
        + "\n".join(
            [
                "admin off",
                "local_certs",
                "skip_install_trust",
                "default_bind 127.0.0.1",
                f"https_port {port}",
                f"http_port {free_port()}",
                "",
            ]
        ),
        1,
    ).replace("app:8000", f"127.0.0.1:{origin_port}")
    staged = tmp_path / "Caddyfile.local"
    staged.write_text(local)
    with subprocess.Popen(
        [caddy, "run", "--adapter", "caddyfile", "--config", staged],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    ) as proxy:
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                try:
                    request(port, "GET", sni, "/", sni=sni)
                    break
                except OSError:
                    if proxy.poll() is not None:
                        pytest.fail(proxy.stderr.read().decode())
                    time.sleep(0.05)
            yield port
        finally:
            proxy.terminate()
            proxy.wait(timeout=5)


@pytest.mark.parametrize("opt_in", [False, True])
def test_caddy_real_parser_and_live_proxy_to_origin_policy(tmp_path, opt_in):
    routes = approved_routes(GOOGLE, [RECEIVER] if opt_in else [])
    production = render_caddy(routes)
    with (
        origin_server() as (origin_port, grants, forwarded),
        live_proxy(tmp_path, production, origin_port) as port,
    ):
        assert request(port, "POST", GOOGLE_HOST, GOOGLE_PATH) == 204
        assert request(port, "POST", GOOGLE_HOST.upper() + ":443", GOOGLE_PATH) == 204
        for method, host, path in [
            ("GET", GOOGLE_HOST, GOOGLE_PATH),
            ("POST", "other.example", GOOGLE_PATH),
            ("POST", GOOGLE_HOST + ":8443", GOOGLE_PATH),
            ("POST", GOOGLE_HOST, "/webhooks/example-hook"),
            ("POST", GOOGLE_HOST, GOOGLE_PATH + "/"),
            ("POST", GOOGLE_HOST, GOOGLE_PATH + "?extra=1"),
            ("POST", GOOGLE_HOST, "/login"),
            ("POST", GOOGLE_HOST, "/"),
            ("POST", GOOGLE_HOST, "/api/status"),
            ("POST", "phone.example", RECEIVER["path"]),
            ("POST", GOOGLE_HOST, "/webhooks/%67oogle-health"),
        ]:
            assert request(port, method, host, path) == 404, (method, host, path)
        assert request(port, "POST", "phone.example:8443", RECEIVER["path"]) == (
            204 if opt_in else 404
        )
        if opt_in:
            assert forwarded[-1] == (RECEIVER["path"], b"phone.example:8443")
            grants.clear()
            accepted_count = len(forwarded)
            assert request(port, "POST", "phone.example:8443", RECEIVER["path"]) == 400
            assert len(forwarded) == accepted_count
