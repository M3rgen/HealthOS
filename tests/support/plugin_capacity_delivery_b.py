"""Connect the real webhook transaction owner to a saturated worker."""

import asyncio
from contextlib import ExitStack
from datetime import date
from types import SimpleNamespace

import pytest
from test_plugin_archive import seed_plugins

from app.core.plugin_wire import ROOT_CALL_LIMIT
from app.services.dashboard_views.dashboard import dashboard_data
from app.services.providers.plugin_ingress import IngressError
from app.services.providers.plugin_webhooks import PluginWebhooks, ReceiverPolicy
from app.services.readers.dashboard_queries import DashboardQuery
from support.plugin_dispatch_ingress import (
    BODY,
    CALLBACK,
    ENVELOPE,
    FIXTURE_TOKEN,
    OWNER,
    _stored,
    deadline,
    dispatcher,
    ingress_host,
    ready_pipe,
)
from support.plugin_dispatch_project import lookup, project

ROUTE = """
async def blocker(call):
    index = call.settings["index"]
    Path(PIPES[index]).write_bytes(b"x")
    while not Path(RELEASE).is_file():
        await asyncio.sleep(0.01)
    return True
"""


async def exercise_capacity(sessions, capacity, tmp_path, worker):
    await seed_plugins(sessions, OWNER)
    pipes = [tmp_path / f"ready-{index}" for index in range(ROOT_CALL_LIMIT)]
    release = tmp_path / "release-blockers"
    code = f"PIPES = {list(map(str, pipes))!r}\nRELEASE = {str(release)!r}\n"
    code += CALLBACK.replace(
        '    ctx.webhooks.add("fixture-hook"',
        '    ctx.routes.add("GET", "/busy", blocker)\n    ctx.webhooks.add("fixture-hook"',
    )
    await worker.load(
        project(
            tmp_path, code + ROUTE, extensions=("routes", "frontend", "webhooks"), receiver=True
        )
    )
    dispatch = dispatcher(worker)
    registrations = worker.loaded.registrations
    worker.registry.publish(registrations)
    ingress = ingress_host(worker, sessions, capacity(), settings={"pause": False})

    async def secret(*args):
        return FIXTURE_TOKEN

    async def policy(*args):
        return ReceiverPolicy()

    service = PluginWebhooks(ingress, secret=secret, policy=policy)

    async def receive():
        async def body():
            yield BODY

        return await service.receive(OWNER, "fixture-hook", ENVELOPE, body())

    await verify_capacity(
        ingress, dispatch, lookup(registrations, "routes"), (pipes, release), receive, sessions
    )


async def verify_capacity(ingress, dispatch, proxy, blockers, receive, sessions):
    pipes, release = blockers

    async def busy(index):
        call = SimpleNamespace(plugin_id=OWNER, settings={"index": index})
        async with dispatch.route(proxy, call, deadline=deadline()) as value:
            assert value is True

    with ExitStack() as stack:
        entered = [stack.enter_context(ready_pipe(pipe)) for pipe in pipes]
        tasks = [asyncio.create_task(busy(index)) for index in range(ROOT_CALL_LIMIT)]
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered)), 8)
            with pytest.raises(IngressError, match="^delivery_incomplete$") as rejected:
                await receive()
            assert rejected.value.status_code == 503
            [row], payloads, records = await _stored(sessions)
            assert (row.status, payloads, records) == ("pending", 1, 0)
            async with sessions() as session:
                end = date(2095, 2, 17)
                dashboard = await dashboard_data(session, query=DashboardQuery(end, 1, "UTC"))
                assert dashboard["end_date"] == end and len(dashboard["days"]) == 1
            assert all(not item.done() for item in tasks)
        finally:
            release.touch()
            await asyncio.gather(*tasks)

    assert ingress.runtime.in_use == 0
    assert (await receive())["records"] == 1
    [after], payloads, records = await _stored(sessions)
    assert (after.status, after.payload_id, payloads, records) == (
        "succeeded",
        row.payload_id,
        1,
        1,
    )
