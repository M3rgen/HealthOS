"""Keep required reader failures inside their own worker boundary."""

from unittest.mock import AsyncMock, Mock

import pytest
from support.metric_runtime import history, make_host, record_measurement
from test_plugin_worker_readers import (
    OTHER_READER,
    OWNER,
    SCOPED_WORKER,
    compute_scope,
    publish_scoped_worker,
)
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core import plugin_sdk as sdk
from app.core.plugin_health_contract import ReceiptLedger
from app.core.plugin_sdk_protocol import SdkError
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker


@pytest.mark.parametrize(
    "exception",
    [
        'RuntimeError("fixture-reader-error-not-for-log")',
        'HealthReadError("reader_scope_unsupported")',
        'HealthReadError("recursive_call")',
        'HealthReadError("metric_output_budget")',
        "ImportLimitExceeded()",
    ],
    ids=["runtime", "reader-scope", "recursive", "budget", "import-limit"],
)
async def test_required_reader_error_keeps_both_workers_alive(
    sessions, tmp_path, worker, monkeypatch, caplog, exception
):
    host = make_host(sessions, tmp_path)
    peer = PluginWorker(tmp_path / "peer-worker")
    source = SCOPED_WORKER.replace(
        "DailyRead, DailyValue", "DailyRead, DailyValue, HealthReadError, ImportLimitExceeded"
    )
    source = source.replace(
        "    return [DailyRead", f"    raise {exception}\n    return [DailyRead"
    )
    try:
        caller = await publish_scoped_worker(
            host, worker, tmp_path / "caller", OWNER, reads="resting_bpm", offers="steps"
        )
        reader = await publish_scoped_worker(
            host,
            peer,
            tmp_path / "reader",
            OTHER_READER,
            reads="steps",
            offers="resting_bpm",
            source=source,
        )
        await record_measurement(sessions)
        issued = Mock(wraps=ReceiptLedger.issue)
        monkeypatch.setattr(ReceiptLedger, "issue", issued)
        pids = (caller.process.pid, reader.process.pid)
        # A second invocation must be processed by the same live workers.
        for _ in range(2):
            with pytest.raises(sdk.HealthReadError, match="^read_context_unavailable$"):
                await compute_scope(host, OWNER)
            assert (caller.process.pid, reader.process.pid) == pids
            assert caller.process.available and reader.process.available
            assert host.runtime.in_use == 0
        assert not (await history(host, owner=OWNER)).items
        issued.assert_not_called()
        assert "fixture-reader-error-not-for-log" not in caplog.text
    finally:
        await peer.close()


async def test_open_metric_transaction_rejects_health_before_reader_ipc(
    sessions, tmp_path, worker, monkeypatch
):
    host = make_host(sessions, tmp_path)
    peer = PluginWorker(tmp_path / "peer-worker")
    source = SCOPED_WORKER.replace(
        "    page = await call.health.daily",
        "    async with call.db.transaction():\n        page = await call.health.daily",
    )
    try:
        await publish_scoped_worker(
            host,
            worker,
            tmp_path / "caller",
            OWNER,
            reads="resting_bpm",
            offers="steps",
            source=source,
        )
        reader = await publish_scoped_worker(
            host, peer, tmp_path / "reader", OTHER_READER, reads="steps", offers="resting_bpm"
        )
        dispatch = AsyncMock(wraps=reader.process.request)
        monkeypatch.setattr(reader.process, "request", dispatch)
        with pytest.raises(SdkError, match="^transaction_busy$"):
            await compute_scope(host, OWNER)
        dispatch.assert_not_awaited()
        assert host.runtime.in_use == 0
        assert not (await history(host, owner=OWNER)).items
    finally:
        await peer.close()
