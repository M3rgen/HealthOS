"""The worker-side SDK view: ports, host requests and handle lifetimes, driven in-process."""

import asyncio
import threading
from datetime import UTC, datetime

import pytest
from support.plugin_inprocess_worker_peer import Fail, FakeHost, Raw

from app.core import plugin_sdk as sdk
from app.core.plugin_evidence_codec import CivilWindow
from app.core.plugin_http_types import Response as HttpResponse
from app.core.plugin_operation_errors import IngressError
from app.core.plugin_sdk_protocol import SdkError
from app.core.plugin_sdk_schema import Op
from app.core.plugin_sql_result import SqlResult
from app.core.plugin_types import PayloadReceipt, ReadWindow, RecordReceipt
from app.core.plugin_wire import Kind
from app.core.plugin_wire_values import MAX_CHUNK, WireError
from app.plugin_sdk_remote import remote_call
from app.plugin_sdk_remote_archive import RemoteArchive, RemoteBatch, RemoteTransaction
from app.plugin_sdk_remote_transport import Remote

ALL_CAPS = [op.value for op in Op]
CIVIL = CivilWindow("2099-01-01", "2099-01-02", "UTC")
WINDOW = ReadWindow(datetime(2099, 1, 1, tzinfo=UTC), datetime(2099, 1, 2, tzinfo=UTC))
RECORD = {"key": "fixture-key", "kind": "fixture-kind", "body": {"sample": 1}}
RECEIPT = PayloadReceipt("fixture-payload", "0" * 64, 4, True)


def context(**extra):
    return {
        "plugin_id": "fixture.worker",
        "caps": [],
        "handles": {},
        "metrics_result": None,
        "metrics_window": None,
        **extra,
    }


def view(host, caps=(), **extra):
    """Build the callback view the way the worker does for a CALL frame."""
    scope = host.call_scope("routes", "callback", [], {})
    remote = Remote(scope)
    return remote_call(scope, context(caps=list(caps), **extra), transport=remote), remote


def answers(mapping):
    """Answer each op from a mapping; callables receive the request."""

    def responder(request):
        answer = mapping.get(request.op)
        return answer(request) if callable(answer) else answer

    return responder


# Call view construction -------------------------------------------------------------------


async def test_call_without_capabilities_exposes_no_ports():
    host = FakeHost()
    call, _ = view(host)
    assert vars(call) == {"plugin_id": "fixture.worker"}


async def test_every_capability_exposes_its_port():
    host = FakeHost()
    call, remote = view(host, ALL_CAPS, metrics_result="ready", archive_stream=True)
    for name in ("db", "secrets", "http", "jobs", "work", "health", "metrics", "archive"):
        assert hasattr(call, name), name
    archive = call.archive
    for name in ("append_payload", "append_records", "daily", "query", "replay", "batch"):
        assert getattr(archive, name).__self__.remote is remote
    assert archive.append_stream.__self__.remote is remote
    assert {"refresh", "history", "result"} <= vars(call.metrics).keys()


async def test_work_port_can_be_withheld_by_the_call_context():
    call, _ = view(FakeHost(), [Op.WORK_ACQUIRE.value], call_work=False)
    assert not hasattr(call, "work")


async def test_request_fields_are_frozen_and_json_stays_plain():
    call, _ = view(
        FakeHost(),
        settings={"mode": "fixture", "list": [1, 2]},
        query={"q": "x"},
        json={"a": [1]},
        path="/status",
    )
    assert call.settings["list"] == (1, 2)
    with pytest.raises(TypeError):
        call.settings["mode"] = "changed"
    assert call.json == {"a": [1]}
    assert call.path == "/status"


async def test_wire_body_is_decoded_to_bytes():
    from app.core.plugin_sdk_values import bytes_out

    call, _ = view(FakeHost(), body=bytes_out(b"synthetic"))
    assert call.body == b"synthetic"


async def test_operation_and_download_markers_are_exposed():
    call, remote = view(
        FakeHost(), operation={"id": "fixture-op", "cancelled": False}, download=True
    )
    assert call.operation.id == "fixture-op"
    assert call.operation.cancelled is False
    assert call.download is sdk.Download
    absent, _ = view(FakeHost(), operation=None)
    assert absent.operation is None


async def test_borrowed_handles_become_bound_proxies():
    call, remote = view(FakeHost(), handles={"batch": 3, "transaction": 4})
    assert isinstance(call.borrowed_batch, RemoteBatch)
    assert (call.borrowed_batch.remote, call.borrowed_batch.ident) == (remote, 3)
    assert isinstance(call.borrowed_transaction, RemoteTransaction)
    assert call.borrowed_transaction.ident == 4


@pytest.mark.parametrize(
    "bad",
    [
        {"caps": ["fixture.unknown"]},
        {"caps": "tx.open"},
        {"unexpected": 1},
        {"handles": {"other": 1}},
        {"handles": {"batch": "1"}},
        {"operation": {"id": "x"}},
    ],
)
async def test_malformed_call_context_is_a_protocol_error(bad):
    host = FakeHost()
    scope = host.call_scope("routes", "callback", [], {})
    with pytest.raises(WireError):
        remote_call(scope, context(**bad), transport=Remote(scope))


async def test_call_without_transport_builds_its_own_remote():
    host = FakeHost(lambda request: "synthetic-secret")
    scope = host.call_scope("routes", "callback", [], {})
    call = remote_call(scope, context(caps=[Op.SECRETS_READ.value]), active=lambda: True)
    assert await call.secrets.read("token") == "synthetic-secret"


# Simple ports ------------------------------------------------------------------------------


async def test_secret_and_job_ports_send_their_arguments():
    host = FakeHost(answers({Op.SECRETS_READ: None, Op.JOBS_ENQUEUE: "fixture-op"}))
    call, _ = view(host, [Op.SECRETS_READ.value, Op.JOBS_ENQUEUE.value])
    assert await call.secrets.read("token") is None
    assert await call.jobs.enqueue("fixture-job", dedupe_key="k1") == "fixture-op"
    assert [(item.op, item.args) for item in host.sent] == [
        (Op.SECRETS_READ, {"name": "token"}),
        (Op.JOBS_ENQUEUE, {"local_id": "fixture-job", "dedupe_key": "k1"}),
    ]


async def test_http_port_fills_every_option_and_decodes_the_response():
    host = FakeHost(lambda request: HttpResponse(201, {"x-fixture": "1"}, b"created"))
    call, _ = view(host, [Op.HTTP_REQUEST.value])
    response = await call.http.post("https://fixture.invalid/items", json={"a": 1})
    assert (response.status_code, dict(response.headers), response.body) == (
        201,
        {"x-fixture": "1"},
        b"created",
    )
    assert host.sent[0].args == {
        "method": "POST",
        "url": "https://fixture.invalid/items",
        "headers": None,
        "body": None,
        "json": {"a": 1},
        "idempotency_key": None,
    }
    with pytest.raises(TypeError, match="invalid_http_options"):
        await call.http.request("GET", "https://fixture.invalid", timeout=3)
    assert len(host.sent) == 1


@pytest.mark.parametrize(
    ("code", "family", "error"),
    [
        ("send_busy", "send", "SendError"),
        ("send_busy", None, "PluginHttpError"),
        ("response_deadline", None, "PluginHttpError"),
        ("sdk_unavailable", None, "SdkError"),
        ("sdk_payload_budget", None, "SdkError"),
    ],
)
async def test_http_refusals_raise_the_typed_http_errors(code, family, error):
    host = FakeHost(lambda request: Fail(code, family))
    call, _ = view(host, [Op.HTTP_REQUEST.value])
    with pytest.raises(Exception) as caught:
        await call.http.request("GET", "https://fixture.invalid")
    assert type(caught.value).__name__ == error
    assert caught.value.args == (code,)


async def test_health_port_forwards_civil_windows_and_maps_health_errors():
    host = FakeHost(lambda request: Fail("invalid_window"))
    call, _ = view(host, [Op.HEALTH_DAILY.value, Op.HEALTH_SLEEP.value, Op.HEALTH_COVERAGE.value])
    for read in (
        call.health.daily("steps", window=CIVIL),
        call.health.sleep_sessions(window=CIVIL),
        call.health.coverage("steps", window=CIVIL, contract_version=1),
    ):
        with pytest.raises(sdk.HealthReadError) as caught:
            await read
        assert caught.value.code == "invalid_window"
    assert host.ops == [Op.HEALTH_DAILY, Op.HEALTH_SLEEP, Op.HEALTH_COVERAGE]
    assert host.sent[0].args == {"metric": "steps", "window": CIVIL, "contract_version": 1}


async def test_health_port_outside_the_health_vocabulary_raises_sdk_error():
    host = FakeHost(lambda request: Fail("sdk_payload_budget"))
    call, _ = view(host, [Op.HEALTH_SLEEP.value])
    with pytest.raises(SdkError, match="sdk_payload_budget") as caught:
        await call.health.sleep_sessions(window=CIVIL)
    assert type(caught.value) is SdkError


async def test_metric_refresh_with_window_support_forwards_the_window():
    host = FakeHost()
    call, _ = view(host, [Op.METRICS_REFRESH.value], metrics_window=True)
    await call.metrics.refresh("fixture-metric", window=CIVIL)
    assert host.sent[0].args == {"local_id": "fixture-metric", "window": CIVIL}


async def test_basic_metric_refresh_takes_no_window():
    host = FakeHost()
    call, _ = view(host, [Op.METRICS_REFRESH.value])
    with pytest.raises(TypeError):
        await call.metrics.refresh("fixture-metric", window=CIVIL)
    await call.metrics.refresh("fixture-metric")
    assert host.sent[0].args == {"local_id": "fixture-metric", "window": None}


async def test_metric_history_errors_keep_the_history_code():
    host = FakeHost(lambda request: Fail("history_busy"))
    call, _ = view(host, [Op.METRICS_HISTORY.value])
    with pytest.raises(sdk.MetricHistoryError) as caught:
        await call.metrics.history("fixture-metric", limit=5, cursor="7", detail="summary")
    assert caught.value.code == "history_busy"
    assert host.sent[0].args == {
        "local_id": "fixture-metric",
        "window": None,
        "limit": 5,
        "cursor": "7",
        "detail": "summary",
    }


async def test_metric_result_is_prepared_while_the_call_is_active():
    call, _ = view(FakeHost(), metrics_result="ready")
    prepared = call.metrics.result(value=2.5, inputs=(), parameters={"window_days": 7})
    assert prepared.value == 2.5
    assert dict(prepared.parameters) == {"window_days": 7}


@pytest.mark.parametrize("state", ["read_context_unavailable", "health_declaration_required"])
async def test_metric_result_refuses_without_a_read_context(state):
    call, _ = view(FakeHost(), metrics_result=state)
    with pytest.raises(sdk.MetricHistoryError) as caught:
        call.metrics.result(value=1, inputs=(), parameters={})
    assert caught.value.code == state


async def test_metric_result_refuses_after_the_call_ended():
    host = FakeHost()
    call, _ = view(host, metrics_result="ready")
    host.channel.active = False
    with pytest.raises(sdk.MetricHistoryError) as caught:
        call.metrics.result(value=1, inputs=(), parameters={})
    assert caught.value.code == "read_context_unavailable"


# Transport --------------------------------------------------------------------------------


async def test_inactive_remote_refuses_requests_without_sending():
    host = FakeHost()
    scope = host.call_scope("routes", "callback", [], {})
    for remote in (
        Remote(scope, active=lambda: False),
        Remote(host.scope(Kind.CALL, {}, seconds=-1)),
        Remote(host.scope(Kind.CALL, {}, cancellation=host.frame(Kind.CANCEL, {}))),
    ):
        assert not remote.is_active()
        with pytest.raises(SdkError, match="sdk_unavailable"):
            await remote.request(Op.SECRETS_READ, name="token")
    host.channel.active = False
    assert not Remote(scope).is_active()
    assert host.sent == []


async def test_remote_without_a_channel_uses_its_own_stream_budget():
    host = FakeHost(lambda request: "value")
    remote = Remote(host.scope(Kind.CALL, {}, channel=False))
    assert remote.is_active()
    assert await remote.request(Op.SECRETS_READ, name="token") == "value"


async def test_unexpected_reply_kind_is_a_protocol_error():
    host = FakeHost(lambda request: Raw(Kind.END, {"total": 0}))
    remote = Remote(host.call_scope("routes", "callback", [], {}))
    with pytest.raises(WireError):
        await remote.request(Op.SECRETS_READ, name="token")


async def test_checkout_unavailable_reply_raises_checkout_unavailable():
    from app.core.plugin_sdk_protocol import CheckoutUnavailable

    host = FakeHost(lambda request: Fail("checkout_unavailable"))
    remote = Remote(host.call_scope("routes", "callback", [], {}))
    with pytest.raises(CheckoutUnavailable):
        await remote.request(Op.TX_OPEN)


async def test_large_request_arguments_are_offered_as_a_worker_transfer():
    records = [{**RECORD, "body": {"text": "x" * 1000}}] * 200
    receipts = [RecordReceipt(f"r{i}", "0" * 64) for i in range(200)]
    host = FakeHost(lambda request: receipts)
    remote = Remote(host.call_scope("routes", "callback", [], {}))
    assert await remote.request(Op.ARCHIVE_RECORDS, records=records) == receipts
    assert host.sent[0].args["records"] == records
    assert remote.streams.pending == {}
    assert remote.budget.open_count == 0
    assert remote.last_write_progress > 0


async def test_large_reply_is_pulled_from_a_host_transfer():
    rows = [{"text": "y" * 1000}] * 200
    host = FakeHost(lambda request: rows)
    remote = Remote(host.call_scope("routes", "callback", [], {}))
    assert await remote.request(Op.ARCHIVE_QUERY, kind="k", window=WINDOW, limit=10) == rows
    assert host.transfers.pending == {}


async def test_arguments_over_the_op_transfer_limit_are_refused_locally():
    host = FakeHost()
    remote = Remote(host.call_scope("routes", "callback", [], {}))
    with pytest.raises(SdkError, match="sdk_payload_budget"):
        await remote.request(Op.SECRETS_READ, name="x" * (300 * 1024))
    assert host.sent == []


async def test_exhausted_stream_budget_refuses_large_arguments():
    host = FakeHost()
    remote = Remote(host.call_scope("routes", "callback", [], {}))
    remote.budget.open_count = 4
    with pytest.raises(SdkError, match="sdk_payload_budget"):
        await remote.request(Op.ARCHIVE_RECORDS, records=[{**RECORD, "key": "k" * 200_000}])
    with pytest.raises(SdkError, match="runtime_capacity"):
        await remote.send_bytes(Op.ARCHIVE_STREAM, _chunks(b"x"), 8, media_type="a", channel="b")
    assert host.sent == []


async def test_nested_frames_other_than_streams_and_calls_are_refused():
    host = FakeHost()

    async def nested(scope):
        return "handled"

    remote = Remote(host.call_scope("routes", "callback", [], {}), nested_handler=nested)
    assert await remote._nested(host.scope(Kind.CALL, {})) == "handled"
    with pytest.raises(WireError):
        await remote._nested(host.scope(Kind.SDK, {}))
    with pytest.raises(WireError):
        await Remote(host.scope(Kind.CALL, {}))._nested(host.scope(Kind.CALL, {}))


async def test_nested_pull_for_an_unknown_stream_is_a_protocol_error():
    host = FakeHost()
    remote = Remote(host.call_scope("routes", "callback", [], {}))
    with pytest.raises(WireError):
        await remote._nested(host.scope(Kind.NEXT, {"stream": 9, "offset": 0}))


async def test_database_guard_refuses_overlapping_use():
    remote = Remote(FakeHost().call_scope("routes", "callback", [], {}))
    async with remote.database():
        with pytest.raises(SdkError, match="transaction_busy"):
            async with remote.database():
                pass
    async with remote.database():
        pass


# Transactions, batches and archive ---------------------------------------------------------


def sql_answers(statement_result=None):
    handles = iter(range(11, 100))

    def responder(request):
        if request.op in (Op.TX_OPEN, Op.BATCH_OPEN, Op.REPLAY_OPEN):
            return next(handles)
        if request.op is Op.TX_EXECUTE:
            return statement_result or SqlResult(("n",), ((1,),), 1)
        return None

    return responder


async def test_transaction_commits_after_its_body_and_closes_its_handle():
    host = FakeHost(sql_answers())
    call, _ = view(host, [Op.TX_OPEN.value])
    async with call.db.transaction() as tx:
        result = await tx.execute("SELECT :n", {"n": 1})
    assert result.scalar_one() == 1
    assert [(item.op, item.handle) for item in host.sent] == [
        (Op.TX_OPEN, None),
        (Op.TX_EXECUTE, 11),
        (Op.TX_END, 11),
    ]
    assert host.sent[1].args == {"statement": "SELECT :n", "parameters": {"n": 1}}
    assert host.sent[2].args == {"ok": True}
    with pytest.raises(sdk.SqlError, match="transaction_closed"):
        await tx.execute("SELECT 1", {})


async def test_transaction_body_failure_rolls_back():
    host = FakeHost(sql_answers())
    call, _ = view(host, [Op.TX_OPEN.value])
    with pytest.raises(RuntimeError):
        async with call.db.transaction():
            raise RuntimeError("synthetic")
    assert host.sent[-1].args == {"ok": False}


async def test_transaction_is_not_ended_once_the_call_is_over():
    host = FakeHost(sql_answers())
    call, _ = view(host, [Op.TX_OPEN.value])
    async with call.db.transaction():
        host.channel.active = False
    assert host.ops == [Op.TX_OPEN]


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("sql_result_budget", sdk.SqlError),
        ("transaction_readonly", sdk.SqlError),
        ("invalid_plugin_statement", sdk.SqlError),
        ("transaction_busy", SdkError),
    ],
)
async def test_statement_refusals_raise_sql_errors(code, error):
    def responder(request):
        return 5 if request.op is Op.TX_OPEN else Fail(code)

    host = FakeHost(responder)
    call, _ = view(host, [Op.TX_OPEN.value])
    with pytest.raises(error) as caught:
        async with call.db.transaction() as tx:
            await tx.execute("SELECT 1", {})
    assert type(caught.value) is error
    assert caught.value.args == (code,)


async def test_batch_inside_a_transaction_appends_projects_and_ends():
    receipts = [RecordReceipt("fixture-record", "1" * 64, True)]

    def responder(request):
        if request.op is Op.BATCH_APPEND:
            return receipts
        return sql_answers_fn(request)

    sql_answers_fn = sql_answers()
    host = FakeHost(responder)
    call, remote = view(host, [Op.TX_OPEN.value, Op.BATCH_OPEN.value])
    async with call.db.transaction() as tx:
        async with call.archive.batch(transaction=tx) as batch:
            assert await batch.append_records([RECORD]) == receipts
            await batch.project(
                "steps",
                {"start_time": WINDOW.start, "end_time": WINDOW.stop, "value": 10.0},
                record_id="fixture-record",
                key="fixture-key",
            )
    assert [(item.op, item.handle) for item in host.sent] == [
        (Op.TX_OPEN, None),
        (Op.BATCH_OPEN, None),
        (Op.BATCH_APPEND, 12),
        (Op.BATCH_PROJECT, 12),
        (Op.BATCH_END, 12),
        (Op.TX_END, 11),
    ]
    assert host.sent[1].args == {"transaction": 11}
    assert host.sent[3].args["values"]["start_time"] == WINDOW.start
    assert remote.last_write_progress > 0
    with pytest.raises(SdkError, match="invalid_plugin_transaction"):
        await batch.append_records([RECORD])
    with pytest.raises(SdkError, match="invalid_plugin_transaction"):
        await batch.project("steps", {}, record_id="r", key="k")


async def test_standalone_batch_failure_ends_without_commit():
    host = FakeHost(sql_answers())
    call, _ = view(host, [Op.BATCH_OPEN.value])
    with pytest.raises(RuntimeError):
        async with call.archive.batch():
            raise RuntimeError("synthetic")
    assert host.sent[0].args == {"transaction": None}
    assert (host.sent[-1].op, host.sent[-1].args) == (Op.BATCH_END, {"ok": False})


async def test_archive_refuses_a_foreign_or_closed_transaction():
    host = FakeHost(sql_answers())
    call, remote = view(host, [Op.TX_OPEN.value, Op.BATCH_OPEN.value, Op.REPLAY_OPEN.value])
    other = RemoteTransaction(Remote(host.call_scope("routes", "callback", [], {})), 1)
    for transaction in (object(), other):
        with pytest.raises(SdkError, match="invalid_plugin_transaction"):
            async with call.archive.batch(transaction=transaction):
                pass
    async with call.db.transaction() as tx:
        pass
    with pytest.raises(SdkError, match="invalid_plugin_transaction"):
        async for _ in call.archive.replay("fixture-kind", since="", transaction=tx):
            pass
    assert host.ops == [Op.TX_OPEN, Op.TX_END]


async def test_replay_yields_pages_until_the_host_ends_and_closes_the_cursor():
    archived = {
        **RECORD,
        "record_id": "fixture-record",
        "provider": "fixture",
        "source": "sample",
        "content_hash": "0" * 64,
    }
    pages = iter([[archived], [archived, archived], None])

    def responder(request):
        if request.op is Op.REPLAY_NEXT:
            return next(pages)
        return sql_answers_fn(request)

    sql_answers_fn = sql_answers()
    host = FakeHost(responder)
    call, _ = view(host, [Op.TX_OPEN.value, Op.REPLAY_OPEN.value])
    async with call.db.transaction() as tx:
        seen = [
            len(page)
            async for page in call.archive.replay(
                "fixture-kind", since="2099-01-01", transaction=tx, page_size=2
            )
        ]
    assert seen == [1, 2]
    assert host.sent[1].args == {
        "kind": "fixture-kind",
        "since": "2099-01-01",
        "transaction": 11,
        "page_size": 2,
    }
    assert [item.op for item in host.sent].count(Op.REPLAY_CLOSE) == 1


async def test_append_payload_reuses_the_call_body_and_attaches_large_bodies():
    bodies = []

    async def responder(request):
        body = request.args["body"]
        if isinstance(body, dict):
            body = await request.read_bytes(body)
        bodies.append(body)
        return RECEIPT

    host = FakeHost(responder)
    call_body = b"synthetic call body"
    call, remote = view(host, [Op.ARCHIVE_PAYLOAD.value], body=[])
    archive = RemoteArchive(remote, call_body)
    large = b"z" * (MAX_CHUNK + 1)
    assert await archive.append_payload(call_body, media_type="text/plain") == RECEIPT
    assert await archive.append_payload(b"small", media_type="text/plain") == RECEIPT
    assert await archive.append_payload(large, media_type="text/plain", headers={"a": "b"}) == (
        RECEIPT
    )
    assert bodies == [None, b"small", large]
    assert host.sent[2].args["headers"] == {"a": "b"}
    assert remote.streams.pending == {}


async def test_archive_records_daily_and_query_forward_their_arguments():
    receipts = [RecordReceipt("fixture-record", "0" * 64)]
    host = FakeHost(
        answers({Op.ARCHIVE_RECORDS: receipts, Op.ARCHIVE_DAILY: [], Op.ARCHIVE_QUERY: [{"a": 1}]})
    )
    caps = [Op.ARCHIVE_RECORDS.value, Op.ARCHIVE_DAILY.value, Op.ARCHIVE_QUERY.value]
    call, remote = view(host, caps)
    assert await call.archive.append_records([RECORD]) == receipts
    assert await call.archive.daily("fixture-kind", window=WINDOW) == []
    assert await call.archive.query("fixture-kind", window=WINDOW, limit=3) == [{"a": 1}]
    assert host.sent[2].args == {"kind": "fixture-kind", "window": WINDOW, "limit": 3}
    assert remote.last_write_progress > 0


async def test_empty_record_append_does_not_count_as_write_progress():
    host = FakeHost(lambda request: [])
    call, remote = view(host, [Op.ARCHIVE_RECORDS.value])
    assert await call.archive.append_records([]) == []
    assert remote.last_write_progress == 0


async def _chunks(*parts):
    for part in parts:
        yield part


async def test_archive_stream_sends_bytes_owned_by_the_call_operation():
    received = []

    async def responder(request):
        received.append((request.args["media_type"], await request.read_stream()))
        return RECEIPT

    host = FakeHost(responder)
    call, remote = view(
        host, archive_stream=True, operation={"id": "fixture-op", "cancelled": False}
    )
    receipt = await call.archive.append_stream(
        _chunks(b"part one, ", b"part two"), operation=call.operation, media_type="text/csv"
    )
    assert receipt == RECEIPT
    assert received == [("text/csv", b"part one, part two")]
    assert remote.last_write_progress > 0
    assert remote.source is None


async def test_archive_stream_refuses_an_operation_from_another_call():
    host = FakeHost()
    call, _ = view(host, archive_stream=True, operation={"id": "fixture-op", "cancelled": False})
    other, _ = view(host, operation={"id": "fixture-op", "cancelled": False})
    with pytest.raises(SdkError, match="archive_stream_owner"):
        await call.archive.append_stream(_chunks(b"x"), operation=other.operation)
    assert host.sent == []


async def test_second_live_stream_is_refused_while_one_is_open():
    host = FakeHost()
    remote = Remote(host.call_scope("routes", "callback", [], {}))

    async def responder(request):
        with pytest.raises(SdkError, match="runtime_capacity"):
            await remote.send_bytes(
                Op.ARCHIVE_STREAM, _chunks(b"y"), 8, media_type="a", channel="b"
            )
        await request.read_stream()
        return RECEIPT

    host.responder = responder
    await remote.send_bytes(Op.ARCHIVE_STREAM, _chunks(b"x"), 8, media_type="a", channel="b")
    assert remote.budget.open_count == 0


async def test_stream_chunk_over_the_limit_is_reported_to_the_host():
    refused = []

    async def responder(request):
        reply = await request.host.pull_worker(
            request.handler, Kind.NEXT, {"stream": request.raw["stream"]["stream"], "offset": 0}
        )
        refused.append(reply.payload)
        return Fail("stream_limit")

    host = FakeHost(responder)
    remote = Remote(host.call_scope("routes", "callback", [], {}))
    with pytest.raises(SdkError, match="stream_limit"):
        await remote.send_bytes(
            Op.ARCHIVE_STREAM, _chunks(b"123456789"), 4, media_type="a", channel="b"
        )
    assert refused == [{"code": "stream_limit"}]


# Operations and managed work ---------------------------------------------------------------


async def test_operation_progress_is_sent_and_cancellation_is_remembered():
    responses = iter([None, Fail("import_cancelled", "ingress")])
    host = FakeHost(lambda request: next(responses))
    call, _ = view(host, operation={"id": "fixture-op", "cancelled": False})
    operation = call.operation
    await operation.progress(stage="reading", completed=1, total=4)
    assert host.sent[0].args == {"stage": "reading", "completed": 1, "total": 4}
    with pytest.raises(IngressError) as caught:
        await operation.progress(stage="reading", completed=2)
    assert caught.value.status_code == 409
    assert operation.cancelled
    with pytest.raises(SdkError, match="operation_cancelled"):
        operation.check_cancelled()
    with pytest.raises(SdkError, match="operation_cancelled"):
        await operation.progress(stage="reading", completed=3)
    assert len(host.sent) == 2


async def test_operation_progress_failure_outside_cancellation_keeps_the_operation():
    host = FakeHost(lambda request: Fail("runtime_capacity"))
    call, _ = view(host, operation={"id": "fixture-op", "cancelled": False})
    with pytest.raises(SdkError, match="runtime_capacity"):
        await call.operation.progress(stage="reading", completed=1)
    assert not call.operation.cancelled


async def test_operation_reported_cancelled_by_the_host_refuses_progress():
    host = FakeHost()
    call, _ = view(host, operation={"id": "fixture-op", "cancelled": True})
    assert call.operation.cancelled
    with pytest.raises(SdkError, match="operation_cancelled"):
        await call.operation.progress(stage="x", completed=0)
    assert host.sent == []


async def test_operation_parse_runs_the_parser_off_loop_and_reports_progress():
    progress = iter([1.0, 2.0, 3.0, 4.0])

    def responder(request):
        if request.op is Op.OPERATION_PARSE:
            return {
                "max_uncompressed_bytes": 1 << 20,
                "max_input_bytes": 1 << 20,
                "idle_seconds": 5.0,
                "progress": next(progress),
            }
        if request.op is Op.WORK_ACQUIRE:
            return 21
        return None

    host = FakeHost(responder)
    call, remote = view(host, operation={"id": "fixture-op", "cancelled": False})
    consumed = []

    def parser(blocks):
        text = b"".join(blocks).decode()
        for line in text.splitlines():
            yield {"key": line, "kind": "fixture-kind", "body": {"line": line}}

    async def consume(batch):
        consumed.extend(record["key"] for record in batch)

    total = await call.operation.parse(_chunks(b"a\nb\n", b"c\n"), parser, consume)
    assert total == 3
    assert consumed == ["a", "b", "c"]
    ops = host.ops
    assert ops[0] is Op.OPERATION_PARSE
    assert Op.WORK_ACQUIRE in ops and ops.count(Op.WORK_ACQUIRE) == ops.count(Op.WORK_RELEASE)
    assert Op.OPERATION_PROGRESS in ops
    assert call.operation._parsing == 0
    assert remote.last_write_progress > 0


async def test_operation_parse_rejects_a_non_numeric_progress_stamp():
    host = FakeHost(
        lambda request: {
            "max_uncompressed_bytes": 1,
            "max_input_bytes": 1,
            "idle_seconds": 1.0,
            "progress": "soon",
        }
    )
    call, _ = view(host, operation={"id": "fixture-op", "cancelled": False})
    with pytest.raises(WireError):
        await call.operation.parse(_chunks(), lambda blocks: [], None)


async def test_managed_work_runs_in_a_thread_under_a_host_lease():
    host = FakeHost(answers({Op.WORK_ACQUIRE: 31}))
    call, _ = view(host, [Op.WORK_ACQUIRE.value])
    main = threading.get_ident()
    assert await call.work.run(lambda a, b: (a + b, threading.get_ident() != main), 2, 3) == (
        5,
        True,
    )
    assert [(item.op, item.handle) for item in host.sent] == [
        (Op.WORK_ACQUIRE, None),
        (Op.WORK_RELEASE, 31),
    ]


async def test_managed_work_releases_its_lease_after_a_failure():
    host = FakeHost(answers({Op.WORK_ACQUIRE: 31}))
    call, _ = view(host, [Op.WORK_ACQUIRE.value])

    def fail():
        raise ValueError("synthetic")

    with pytest.raises(ValueError, match="synthetic"):
        await call.work.run(fail)
    assert host.ops == [Op.WORK_ACQUIRE, Op.WORK_RELEASE]


async def test_cancelled_managed_work_keeps_its_lease_until_the_thread_returns():
    host = FakeHost(answers({Op.WORK_ACQUIRE: 31}))
    call, _ = view(host, [Op.WORK_ACQUIRE.value])
    started, release = threading.Event(), threading.Event()
    finished = []

    def blocking():
        started.set()
        release.wait(5)
        finished.append(True)
        return "late"

    task = asyncio.create_task(call.work.run(blocking))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done()
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished == [True]
    assert host.ops == [Op.WORK_ACQUIRE, Op.WORK_RELEASE]


async def test_managed_work_lease_is_not_released_after_the_call_ended():
    host = FakeHost(answers({Op.WORK_ACQUIRE: 31}))
    call, _ = view(host, [Op.WORK_ACQUIRE.value])

    def end_call():
        host.channel.active = False

    await call.work.run(end_call)
    assert host.ops == [Op.WORK_ACQUIRE]
