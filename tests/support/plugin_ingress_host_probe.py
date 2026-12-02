"""Live P19 ingress test. --integrated supplies disposable PostgreSQL and native Caddy."""

import asyncio
import socket

import httpx
import uvicorn

from scripts.plugin_migration_worker import unseal_directories
from scripts.render_receiver_ingress import approved_routes, render_caddy
from tests.test_plugin_composition import (
    GOOGLE,
    PATH,
    PLUGIN,
    TOKEN,
    UI_TOKEN,
    application,
    prepare,
)
from tests.test_plugin_composition import (
    serving_sessions as serving_sessions,
)
from tests.test_plugin_receiver_ingress import live_proxy, request


async def test_composed_receiver_grant_and_revocation_across_live_proxy(
    tmp_path, monkeypatch, serving_sessions
):
    assert serving_sessions.kw["bind"].dialect.name == "postgresql"
    name = "phone.example"
    endpoint = "https://" + name + PATH
    approved = {"plugin_id": PLUGIN, "handler": "daily", "endpoint": endpoint, "path": PATH}
    app = application(monkeypatch, serving_sessions, tmp_path, ui=UI_TOKEN)
    host = app.state.runtime.plugins
    try:
        await prepare(app, tmp_path, endpoint)
        async with app.router.lifespan_context(app):
            with socket.create_server(("127.0.0.1", 0)) as sock:
                server = uvicorn.Server(
                    uvicorn.Config(
                        app,
                        lifespan="off",
                        log_level="error",
                        proxy_headers=False,
                        access_log=False,
                    )
                )
                task = asyncio.create_task(server.serve(sockets=[sock]))
                try:
                    port = sock.getsockname()[1]
                    async with httpx.AsyncClient(trust_env=False) as http:
                        live = await http.get(f"http://127.0.0.1:{port}/health/live")
                        assert live.status_code == 200

                    async def deliver(proxy, credential):
                        return await asyncio.to_thread(
                            request,
                            proxy,
                            "POST",
                            name,
                            PATH,
                            sni="google.example",
                            headers={"Authorization": "Bearer " + credential},
                            body=b"daily",
                        )

                    # Stage the proxy separately from the application grant. Keep the enabled
                    # proxy running over revocation to exercise stale deployment configuration.
                    with live_proxy(
                        tmp_path,
                        render_caddy(approved_routes(GOOGLE, [])),
                        port,
                        sni="google.example",
                    ) as proxy:
                        assert await deliver(proxy, TOKEN) == 404
                    with live_proxy(
                        tmp_path,
                        render_caddy(approved_routes(GOOGLE, [approved])),
                        port,
                        sni="google.example",
                    ) as proxy:
                        assert await deliver(proxy, TOKEN) == 400
                        grant = await host.public_lookup(endpoint)
                        assert grant is not None
                        await host.grants.grant(grant, actor_category="operator")
                        assert await deliver(proxy, UI_TOKEN) == 401
                        assert await deliver(proxy, TOKEN) == 200
                        await host.grants.revoke(PLUGIN, "daily", actor_category="operator")
                        assert await deliver(proxy, TOKEN) == 400
                finally:
                    server.should_exit = True
                    await asyncio.wait_for(task, timeout=8)
    finally:
        unseal_directories(tmp_path / "code")
