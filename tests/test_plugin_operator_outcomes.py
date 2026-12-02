"""Exercise the local operator over receipts produced by real plugin workers."""

import asyncio
import json
import os
import signal
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC
from functools import partial

import pytest
from sqlalchemy import select
from support.plugin_dispatch_background import (
    JOB,
    background,
    delivery,
    entered_at,
    job_row,
    marker_keys,
    seed_event,
)
from support.plugin_dispatch_ingress import OWNER, ingress_host
from support.plugin_http_consumers import BODY, request, rows, setup_consumers
from test_plugin_archive import archive_sessions as archive_sessions
from test_plugin_archive import capacity as capacity
from test_plugin_cli import invoke, unavailable
from test_plugin_dispatch import client
from test_plugin_dispatch_background import OWNER as BACKGROUND_OWNER
from test_plugin_dispatch_http_consumers import consumers as consumers
from test_plugin_dispatch_http_consumers import saturate
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.cli.plugin_operator import PluginOperator
from app.core.plugin_dispatch_errors import OutcomeUnknown
from app.models.plugin_archive import (
    PluginImportOperation,
    PluginPayload,
    PluginRecord,
    PluginWebhookDelivery,
)
from app.models.plugins import PluginAudit
from app.services.operations.plugin_operator_reads import operator_history
from app.services.providers.plugin_imports import PluginImports
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker


def operator(sessions, imports=None):
    return PluginOperator(sessions, None, imports, unavailable, unavailable)


async def command(sessions, *args):
    return await asyncio.to_thread(invoke, *args, operator=lambda: operator(sessions))


async def listing(sessions, owner):
    result = await command(sessions, "outcome-unknown", owner)
    assert result.exit_code == 0 and result.stderr == "", result.output
    return json.loads(result.stdout)


async def reopen(sessions, item):
    args = ()
    if item["scope"] is not None:
        args = ("--scope", item["scope"])
    return await command(
        sessions, "reopen-outcome", item["plugin_id"], item["kind"], item["receipt_id"], *args
    )


async def assert_reopened(sessions, item):
    result = await reopen(sessions, item)
    assert result.exit_code == 0, result.output
    assert result.stderr == "Yeniden işleme aynı yan etkiyi yineleyebilir.\n"
    assert json.loads(result.stdout)["status"] == "reopened"
    repeat = await reopen(sessions, item)
    assert (repeat.exit_code, repeat.stdout, repeat.stderr) == (1, "", "outcome_not_unknown\n")
    assert not await listing(sessions, item["plugin_id"])
    async with sessions() as session:
        audit = await session.scalar(select(PluginAudit).filter_by(action="reopen_outcome"))
    assert (audit.plugin_id, audit.actor_category, audit.result, audit.error_code) == (
        item["plugin_id"],
        "operator",
        "succeeded",
        "outcome_unknown",
    )
    keys = {f"kind={item['kind']}", f"receipt_id={item['receipt_id']}"}
    if item["scope"] is not None:
        keys.add(f"scope={item['scope']}")
    assert set(audit.changed_keys) == keys


def test_reopen_refuses_untrusted_identity_and_sending_before_loading_the_operator():
    for args in (("import", "synthetic private text"), ("sending", "synthetic private text")):
        result = invoke("reopen-outcome", OWNER, *args)
        assert (result.exit_code, result.stdout, result.stderr) == (
            2,
            "",
            "invalid_outcome_receipt\n",
        )


class LostWebhookResult:
    def __init__(self, dispatch):
        self.dispatch = dispatch
        self.calls = 0

    async def webhook(self, *args, **kwargs):
        self.calls += 1
        await self.dispatch.webhook(*args, **kwargs)
        raise OutcomeUnknown()


async def test_webhook_lists_only_quarantined_delivery_and_reopens_the_same_payload(
    consumers, worker
):
    sessions = consumers.sessions
    published = worker.loaded.registrations
    dispatch = LostWebhookResult(published.dispatch)
    worker.registry.publish(replace(published, dispatch=dispatch))
    async with client(consumers.app) as api:
        for _ in range(2):
            response = await request(api, "webhook")
            assert (response.status_code, response.json()) == (503, {"detail": "outcome_unknown"})
        assert dispatch.calls == 1
        [before] = await rows(sessions, PluginWebhookDelivery)
        async with sessions.begin() as session:
            session.add(
                PluginWebhookDelivery(
                    plugin_id=OWNER,
                    source="same-id",
                    delivery_id=before.delivery_id,
                    status="pending",
                )
            )
        [item] = await listing(sessions, OWNER)
        assert item == {
            "kind": "webhook",
            "plugin_id": OWNER,
            "receipt_id": before.delivery_id,
            "scope": before.source,
            "recorded_at": before.received_at.replace(tzinfo=UTC).isoformat(),
            "status": "pending",
            "error_code": "outcome_unknown",
        }
        assert (await reopen(sessions, item | {"scope": "same-id"})).exit_code == 1
        assert (
            await reopen(
                sessions, item | {"kind": "import", "scope": None, "receipt_id": before.import_id}
            )
        ).exit_code == 1
        await assert_reopened(sessions, item)
        assert dispatch.calls == 1
        worker.registry.publish(published)
        assert (await request(api, "webhook")).status_code == 200
    [payload] = await rows(sessions, PluginPayload)
    deliveries = await rows(sessions, PluginWebhookDelivery)
    after = next(row for row in deliveries if row.source == before.source)
    assert (after.status, after.error_code, after.payload_id, after.import_id, payload.body) == (
        "succeeded",
        None,
        before.payload_id,
        before.import_id,
        BODY,
    )


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("after-import", "outcome_unknown"),
        ("hold", "worker_unavailable"),
        ("capacity", "runtime_capacity"),
        ("timeout", "callback_timeout"),
    ],
)
def test_import_cli_reports_the_exact_operation_with_worker_diagnosis(
    archive_sessions, capacity, tmp_path, mode, code
):
    # A synchronous test, so the command runs its own loop on the main thread as `healthos plugin
    # import` does: Linux refuses to start a worker from any other thread (PR_SET_PDEATHSIG belongs
    # to the thread that forks, plugin_process.PluginProcess.start).
    path = tmp_path / "invented-name.bin"
    path.write_bytes(BODY)

    @asynccontextmanager
    async def active_operator():
        worker = PluginWorker(tmp_path / "worker")
        killer = None
        try:
            services = await setup_consumers(archive_sessions, capacity, worker, tmp_path)
            imports = services.app.state.plugin_api.extensions.imports
            if mode == "capacity":
                async with client(services.app) as api:
                    held = await saturate(api, services.signals)
                    try:
                        yield operator(archive_sessions, imports)
                    finally:
                        services.signals.release.set()
                        await asyncio.gather(*held)
            elif mode == "timeout":
                services.settings["mode"] = mode
                services.runtime.budgets = replace(services.runtime.budgets, job_seconds=2)
                yield operator(archive_sessions, imports)
            else:
                services.settings["mode"] = mode

                async def kill():
                    await services.signals.wait("sample_token")
                    os.kill(worker.loaded.process.pid, signal.SIGKILL)
                    worker.registry.withdraw(OWNER)

                killer = asyncio.create_task(kill())
                yield operator(archive_sessions, imports)
                await asyncio.wait_for(killer, 8)
        finally:
            if killer is not None and not killer.done():
                killer.cancel()
                await asyncio.gather(killer, return_exceptions=True)
            await worker.close()

    result = invoke("import", OWNER, "upload", path, operator=active_operator)
    asyncio.run(
        assert_import_receipt(archive_sessions, capacity, tmp_path, path, mode, code, result)
    )


async def assert_import_receipt(archive_sessions, capacity, tmp_path, path, mode, code, result):
    [row] = await rows(archive_sessions, PluginImportOperation)
    assert (row.status, row.error_code) == ("incomplete", code)
    assert (result.exit_code, result.stdout, result.stderr.splitlines()[-1]) == (
        1,
        "",
        f"{code} operation_id={row.id}",
    )
    assert path.name not in result.output and BODY.decode() not in result.output
    if mode != "after-import":
        assert result.stderr.splitlines() == [f"{code} operation_id={row.id}"]
    [receipt] = (await operator_history(archive_sessions, OWNER)).imports
    assert (receipt["operation_id"], receipt["error_code"]) == (row.id, code)
    if mode == "after-import":
        [item] = await listing(archive_sessions, OWNER)
        assert (item["kind"], item["receipt_id"], item["status"]) == (
            "import",
            row.id,
            "incomplete",
        )
        [evidence] = await rows(archive_sessions, PluginRecord)
        await assert_reopened(archive_sessions, item)
        [retained] = await rows(archive_sessions, PluginRecord)
        [reopened] = await rows(archive_sessions, PluginImportOperation)
        assert (retained.id, retained.import_id, retained.body) == (
            evidence.id,
            row.id,
            evidence.body,
        )
        assert (reopened.id, reopened.status, reopened.error_code, reopened.progress) == (
            row.id,
            "incomplete",
            "operator_reopened",
            row.progress,
        )
        worker = PluginWorker(tmp_path / "retry-worker")
        try:
            await worker.load(tmp_path / "source")
            worker.registry.publish(worker.loaded.registrations)
            imports = PluginImports(
                ingress_host(worker, archive_sessions, capacity(), settings={"mode": "normal"})
            )
            assert (await imports.file(OWNER, "upload", path))["records"] == len(BODY)
        finally:
            await worker.close()
        receipts = await rows(archive_sessions, PluginImportOperation)
        assert {(receipt.status, receipt.error_code) for receipt in receipts} == {
            ("incomplete", "operator_reopened"),
            ("succeeded", None),
        }
    else:
        assert not await listing(archive_sessions, OWNER)


@pytest.mark.parametrize("kind", ["job", "event"])
async def test_background_receipt_rejoins_the_existing_queue_only_after_operator_action(
    archive_sessions, tmp_path, kind
):
    async with background(archive_sessions, tmp_path, mode="durable") as (host, worker, phase):
        if kind == "job":
            identity = await host.contexts.jobs.enqueue(BACKGROUND_OWNER, JOB, dedupe_key="queued")
            action = partial(host.contexts.jobs.dispatch_one, BACKGROUND_OWNER, JOB)
            read = partial(job_row, host, identity)
        else:
            event = await seed_event(host)
            identity = event.id
            action = partial(host.contexts.events.dispatch_one, BACKGROUND_OWNER)
            read = partial(delivery, host, event)
        with entered_at(phase) as wait:
            task = asyncio.create_task(action())
            try:
                await wait()
                os.kill(worker.loaded.process.pid, signal.SIGKILL)
                assert await asyncio.wait_for(task, 8) == "outcome_unknown"
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        assert await action() == "idle"
        assert len(await marker_keys(host)) == 1
        [item] = await listing(archive_sessions, BACKGROUND_OWNER)
        assert (item["kind"], item["receipt_id"], item["status"], item["error_code"]) == (
            kind,
            identity,
            "outcome_unknown",
            "outcome_unknown",
        )
        await assert_reopened(archive_sessions, item)
        receipt = await read()
        assert (receipt.status, receipt.lease_owner, receipt.lease_expires_at) == (
            "pending",
            None,
            None,
        )
        await worker.load(tmp_path / "source")
        host.contexts.builder(worker.loaded.record, {"mode": "ok"})
        host.registry.publish(worker.loaded.registrations)
        expected = "complete" if kind == "job" else "delivered"
        assert await action() == expected
        assert (await read()).status == expected
        assert len(await marker_keys(host)) == 1
