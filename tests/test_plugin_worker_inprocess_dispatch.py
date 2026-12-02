"""Callback argument decoding, result encoding and error mapping, driven in-process.

`dispatch` normally runs inside the plugin worker. Here it runs against an in-process host peer
that answers with the host codecs, so each test pins one rule of the CALL contract.
"""

from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from support.plugin_inprocess_worker_peer import FakeHost

from app.core import plugin_sdk as sdk
from app.core.plugin_byte_stream import StreamFailure
from app.core.plugin_callback_readers import (
    device_candidates_out,
    event_out,
    source_candidates_out,
)
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_operation_errors import IngressError, SendError
from app.core.plugin_sdk_protocol import CheckoutUnavailable, SdkError
from app.core.plugin_sdk_transfer import encode_value
from app.core.plugin_sdk_values import window_out
from app.core.plugin_types import (
    ArchiveBounds,
    CandidateKey,
    DeviceCandidate,
    ReadWindow,
    SourceCandidate,
    SourceSelection,
    SyncEvent,
)
from app.core.plugin_wire import Kind, ReplyCode
from app.core.plugin_wire_values import encode_bytes
from app.plugin_sdk_remote_transport import Remote
from app.plugin_worker_calls import dispatch
from app.services.operations.plugin_registry import CallbackAddress
from app.services.providers.plugin_import_limits import ImportParseError

WINDOW = ReadWindow(datetime(2099, 1, 1, tzinfo=UTC), datetime(2099, 1, 2, tzinfo=UTC))
ARCHIVED = {
    "key": "fixture-key",
    "kind": "fixture-kind",
    "body": {"sample": 1},
    "record_id": "fixture-record",
    "provider": "fixture",
    "source": "sample",
    "content_hash": "0" * 64,
}
KEY = CandidateKey("sample", "fixture", "synthetic-id")
SUMMARY = dict(status="complete", records=2, new=1, rows=1, skipped=0, invalid=0)


async def chunks(*parts):
    for part in parts:
        yield part


def record_page(host, *, extra):
    """Serve three archived records one line per chunk, as the host's replay producer does."""
    line = encode_value(ARCHIVED, 1 << 20) + b"\n"
    descriptor = host.byte_source(chunks(line, line, line), 3 * len(line) + extra)
    return {**descriptor, "encoding": "records"}


def stub_factory(scope, fields):
    return SimpleNamespace(**fields)


async def run(
    host,
    interface,
    callback,
    *,
    slot="callback",
    args=(),
    context=None,
    factory=stub_factory,
    remote=None,
):
    if context is None and slot not in ("merge_devices", "duplicate_policy", "source_match"):
        context = {}
    scope = host.call_scope(interface, slot, list(args), context)
    return await dispatch(scope, CallbackAddress(interface, slot, 1), callback, factory, remote)


def returning(value):
    seen = []

    async def callback(*args):
        seen.append(args)
        return value

    callback.seen = seen
    return callback


def raising(exc):
    async def callback(*args):
        raise exc

    return callback


def ok(response):
    assert response.kind is Kind.OK, response.payload
    return response.payload["value"]


def code(response):
    assert response.kind is Kind.ERR
    return response.payload["code"]


@pytest.mark.parametrize("interface", ["imports", "exporters"])
async def test_stream_interfaces_refuse_a_call_without_a_remote(interface):
    response = await run(FakeHost(), interface, returning(None))
    assert code(response) == ReplyCode.STREAM_UNSUPPORTED.value


async def test_route_without_arguments_passes_only_the_call_and_returns_public_json():
    callback = returning({"state": "fixture", "items": [1, 2.5, None, True]})
    value = ok(await run(FakeHost(), "routes", callback, context={"path": "/status"}))
    assert value == {"state": "fixture", "items": [1, 2.5, None, True]}
    ((call,),) = callback.seen
    assert call.path == "/status"


@pytest.mark.parametrize(
    ("interface", "result", "expected"),
    [
        ("jobs", "ignored", None),
        ("sources", {"cursor": "fixture"}, {"cursor": "fixture"}),
        ("umay", {"answer": "fixture"}, {"answer": "fixture"}),
        ("imports", SUMMARY, SUMMARY),
    ],
)
async def test_empty_argument_interfaces_encode_their_result_contract(interface, result, expected):
    host = FakeHost()
    remote = Remote(host.call_scope(interface, "callback", [], {}))
    callback = returning(result)
    if interface == "imports":
        # Imports always open their body through the remote; an unread body is closed after.
        host.responder = lambda request: host.byte_source(chunks(b"unread"), 64)
    value = ok(
        await run(
            host,
            interface,
            callback,
            args=[] if interface != "umay" else [{"q": 1}],
            remote=remote if interface == "imports" else None,
        )
    )
    assert value == expected


async def test_umay_argument_must_be_an_object():
    callback = returning({"answer": "fixture"})
    assert ok(await run(FakeHost(), "umay", callback, args=[{"q": "x"}])) == {"answer": "fixture"}
    assert callback.seen[0][1] == {"q": "x"}
    response = await run(FakeHost(), "umay", returning({}), args=["text"])
    assert code(response) == ReplyCode.CALLBACK_FAILED.value


async def test_webhook_without_arguments_receives_the_call_body_from_a_host_transfer():
    host = FakeHost()
    body = b"synthetic webhook body" * 4000
    callback = returning(SUMMARY)
    value = ok(await run(host, "webhooks", callback, context={"body": host.publish_bytes(body)}))
    assert value == SUMMARY
    call, received = callback.seen[0]
    assert received == body
    assert call.body == body
    assert host.transfers.pending == {}


async def test_webhook_argument_is_decoded_from_wire_bytes():
    callback = returning(SUMMARY)
    ok(await run(FakeHost(), "webhooks", callback, args=[encode_bytes(b"\x00raw")]))
    assert callback.seen[0][1] == b"\x00raw"


async def test_webhook_without_body_fails_as_a_callback_error():
    response = await run(FakeHost(), "webhooks", returning(SUMMARY))
    assert code(response) == ReplyCode.CALLBACK_FAILED.value


@pytest.mark.parametrize("interface", ["readers", "metrics"])
async def test_window_interfaces_decode_a_read_window(interface):
    result = ArchiveBounds(date(2099, 1, 1), None) if interface == "readers" else {"v": 1}
    callback = returning(result)
    slot = "archive_bounds" if interface == "readers" else "callback"
    value = ok(await run(FakeHost(), interface, callback, slot=slot, args=[window_out(WINDOW)]))
    assert callback.seen[0][1] == WINDOW
    if interface == "readers":
        assert value == {"earliest": "2099-01-01", "latest": None}
    else:
        assert value["kind"] == "dict"


async def test_event_argument_is_decoded_into_a_sync_event():
    event = SyncEvent("fixture-event", "sample", WINDOW, {"steps": 2})
    callback = returning("ignored")
    assert ok(await run(FakeHost(), "events", callback, args=[event_out(event)])) is None
    assert callback.seen[0][1] == event


@pytest.mark.parametrize("interface", ["senders", "exporters"])
async def test_selection_argument_freezes_metric_and_source_lists(interface):
    host = FakeHost()
    callback = returning(None)
    selection = {"metrics": ["steps"], "sources": ["sample"], "note": "fixture"}
    if interface == "exporters":
        remote = Remote(host.call_scope(interface, "callback", [], {}))
        response = await run(host, interface, callback, args=[selection], remote=remote)
        # An exporter must return a Download; anything else is not a valid export.
        assert code(response) == ReplyCode.INVALID_DOWNLOAD.value
    else:
        assert ok(await run(host, interface, callback, args=[selection])) is None
    received = callback.seen[0][1]
    assert dict(received) == {"metrics": ("steps",), "sources": ("sample",), "note": "fixture"}
    with pytest.raises(TypeError):
        received["note"] = "changed"


async def test_source_policy_is_synchronous_and_receives_only_candidates():
    candidate = SourceCandidate("synthetic-id", "fixture", "sample", {"steps": 1})
    seen = []

    def policy(candidates):
        seen.append(candidates)
        return SourceSelection((KEY,))

    response = await run(
        FakeHost(),
        "readers",
        policy,
        slot="duplicate_policy",
        args=[source_candidates_out([candidate])],
    )
    assert ok(response) == {
        "selected": [{"source": "sample", "provider": "fixture", "record_id": "synthetic-id"}],
        "secondary": [],
        "holders": [],
    }
    assert seen == [[candidate]]


async def test_device_merge_policy_decodes_device_candidates():
    device = DeviceCandidate(KEY, "Fixture watch", form_factor="watch")
    seen = []

    def merge(candidates):
        seen.append(candidates)
        return []

    response = await run(
        FakeHost(), "readers", merge, slot="merge_devices", args=[device_candidates_out([device])]
    )
    assert ok(response) == []
    assert seen == [[device]]


async def test_policy_with_a_call_context_is_a_protocol_error():
    response = await run(
        FakeHost(), "readers", lambda candidates: None, slot="source_match", args=[[]], context={}
    )
    assert code(response) == ReplyCode.CALLBACK_FAILED.value


async def test_callback_without_context_is_a_protocol_error():
    host = FakeHost()
    scope = host.call_scope("routes", "callback", [], None)
    response = await dispatch(
        scope, CallbackAddress("routes", "callback", 1), returning({}), stub_factory
    )
    assert code(response) == ReplyCode.CALLBACK_FAILED.value


async def test_callback_without_an_sdk_factory_reports_sdk_unavailable():
    response = await run(FakeHost(), "routes", returning({}), factory=None)
    assert code(response) == ReplyCode.SDK_UNAVAILABLE.value


async def test_json_text_becomes_the_request_json_value():
    callback = returning({})
    ok(await run(FakeHost(), "routes", callback, context={"json_text": '{"a": [1, "b"]}'}))
    assert callback.seen[0][0].json == {"a": [1, "b"]}


@pytest.mark.parametrize(
    "context", [{"json_text": "{}", "json": {}}, {"json_text": '{"a": 1, "a": 2}'}]
)
async def test_ambiguous_or_duplicate_json_text_is_refused(context):
    callback = returning({})
    assert code(await run(FakeHost(), "routes", callback, context=context)) == "callback_failed"
    assert callback.seen == []


async def test_arguments_and_context_arrive_through_host_transfers():
    host = FakeHost()
    callback = returning({"seen": True})
    args = host.publish([{"q": "x" * 200_000}])
    context = host.publish({"settings": {"mode": "y" * 200_000}})
    scope = host.call_scope("umay", "callback", args, context)
    response = await dispatch(scope, CallbackAddress("umay", "callback", 1), callback, stub_factory)
    assert ok(response) == {"seen": True}
    call, value = callback.seen[0]
    assert value == {"q": "x" * 200_000}
    assert call.settings == {"mode": "y" * 200_000}
    assert host.transfers.pending == {}


@pytest.mark.parametrize(
    ("interface", "args"),
    [
        ("readers", []),
        ("readers", [1, 2, 3]),
        ("fixture-unknown", [1]),
        ("metrics", [{"start": "not-a-window"}]),
    ],
)
async def test_malformed_arguments_fail_before_the_callback_runs(interface, args):
    callback = returning(None)
    response = await run(FakeHost(), interface, callback, args=args)
    assert code(response) == ReplyCode.CALLBACK_FAILED.value
    assert callback.seen == []


async def test_normalizer_with_explicit_batch_and_rows_counts_the_result():
    callback = returning(3)
    value = ok(await run(FakeHost(), "normalizers", callback, args=["batch-1", [ARCHIVED]]))
    assert value == 3
    assert callback.seen[0][1:] == ("batch-1", [ARCHIVED])


async def test_normalizer_with_a_borrowed_batch_decodes_archived_rows():
    batch = object()

    def factory(scope, fields):
        return SimpleNamespace(borrowed_batch=batch)

    callback = returning(1)
    ok(await run(FakeHost(), "normalizers", callback, args=[None, [ARCHIVED]], factory=factory))
    assert callback.seen[0][1] is batch
    assert callback.seen[0][2] == [ARCHIVED]


@pytest.mark.parametrize("result", [-1, 1.5, "1", None])
async def test_normalizer_result_must_be_a_nonnegative_integer(result):
    response = await run(FakeHost(), "normalizers", returning(result), args=["b", []])
    assert code(response) == ReplyCode.INVALID_REPLAY_RESULT.value


async def test_normalizer_record_page_is_pulled_as_newline_delimited_records():
    host = FakeHost()
    batch = object()
    page = record_page(host, extra=3)

    def factory(scope, fields):
        return SimpleNamespace(borrowed_batch=batch)

    callback = returning(3)
    response = await run(host, "normalizers", callback, args=[None, page], factory=factory)
    assert ok(response) == 3
    _, received_batch, rows = callback.seen[0]
    assert received_batch is batch
    assert rows == [ARCHIVED, ARCHIVED, ARCHIVED]


async def test_normalizer_record_page_charges_each_record_beyond_its_bytes():
    host = FakeHost()
    page = record_page(host, extra=0)

    def factory(scope, fields):
        return SimpleNamespace(borrowed_batch=object())

    callback = returning(3)
    response = await run(host, "normalizers", callback, args=[None, page], factory=factory)
    assert code(response) == ReplyCode.SDK_PAYLOAD_BUDGET.value
    assert callback.seen == []


async def test_normalizer_record_page_without_a_borrowed_batch_is_refused():
    host = FakeHost()
    page = {"stream": 3, "encoding": "records", "limit": 10}
    callback = returning(0)
    response = await run(host, "normalizers", callback, args=[None, page])
    assert code(response) == ReplyCode.CALLBACK_FAILED.value
    assert callback.seen == []


@pytest.mark.parametrize(
    ("interface", "args", "result", "expected"),
    [
        ("routes", [], {1: "x"}, ReplyCode.INVALID_ROUTE_RESULT),
        ("umay", [{}], object(), ReplyCode.CALLBACK_FAILED),
        ("webhooks", [encode_bytes(b"x")], {"status": "lost"}, ReplyCode.INVALID_IMPORT_SUMMARY),
        ("metrics", [window_out(WINDOW)], "fixture", ReplyCode.INVALID_METRIC_RESULT),
        ("sources", [], {"x": float("nan")}, ReplyCode.CALLBACK_FAILED),
    ],
)
async def test_invalid_results_map_to_the_interface_result_code(interface, args, result, expected):
    response = await run(FakeHost(), interface, returning(result), args=args)
    assert code(response) == expected.value


async def test_reader_result_over_the_item_budget_reports_payload_budget(monkeypatch):
    from app.core import plugin_callback_readers

    monkeypatch.setitem(plugin_callback_readers.READER_RESULT_ITEMS, "devices", 1)
    device = DeviceCandidate(KEY, "Fixture watch")
    response = await run(
        FakeHost(),
        "readers",
        returning([device, device]),
        slot="devices",
        args=[window_out(WINDOW)],
    )
    assert code(response) == ReplyCode.SDK_PAYLOAD_BUDGET.value


@pytest.mark.parametrize(
    ("interface", "exc", "expected"),
    [
        ("metrics", sdk.HealthReadError("invalid_window"), "invalid_window"),
        ("metrics", sdk.MetricHistoryError("history_busy"), "history_busy"),
        ("metrics", sdk.SqlError("sql_result_budget"), "sql_result_budget"),
        ("metrics", sdk.SqlError("transaction_closed"), "transaction_closed"),
        ("metrics", sdk.SqlError("fixture text"), "callback_failed"),
        ("metrics", sdk.SqlError("sql_result_budget", "extra"), "callback_failed"),
        ("metrics", StreamFailure(ReplyCode.STREAM_LIMIT), "stream_limit"),
        ("metrics", sdk.ImportLimitExceeded("fixture"), "import_limit_exceeded"),
        ("metrics", ImportParseError("invalid_xml"), "invalid_xml"),
        ("metrics", ImportParseError("fixture text"), "import_parse_failed"),
        ("metrics", ImportParseError(), "import_parse_failed"),
        ("metrics", SdkError("sdk_payload_budget"), "sdk_payload_budget"),
        ("metrics", SdkError("fixture text"), "callback_failed"),
        ("metrics", CheckoutUnavailable(), "checkout_unavailable"),
        ("metrics", RuntimeError("secret detail"), "callback_failed"),
        ("routes", sdk.HealthReadError("invalid_window"), "route_failed"),
        ("routes", CheckoutUnavailable(), "checkout_unavailable"),
        ("routes", StreamFailure(ReplyCode.STREAM_LIMIT), "stream_limit"),
        ("webhooks", ValueError("bad body"), "invalid_delivery"),
        ("webhooks", TypeError("bad body"), "invalid_delivery"),
        ("webhooks", KeyError("bad body"), "callback_failed"),
    ],
)
async def test_callback_exceptions_leave_only_the_closed_code_vocabulary(interface, exc, expected):
    args = {"metrics": [window_out(WINDOW)], "webhooks": [encode_bytes(b"x")]}.get(interface, [])
    response = await run(FakeHost(), interface, raising(exc), args=args)
    assert response.payload == {"code": expected}


async def test_exporter_exceptions_report_export_failed():
    host = FakeHost()
    remote = Remote(host.call_scope("exporters", "callback", [], {}))
    response = await run(host, "exporters", raising(RuntimeError("x")), args=[{}], remote=remote)
    assert response.payload == {"code": "export_failed"}


async def test_route_download_without_a_remote_is_unsupported():
    download = sdk.Download(b"data", "text/plain", "fixture.txt")
    response = await run(FakeHost(), "routes", returning(download))
    assert code(response) == ReplyCode.STREAM_UNSUPPORTED.value


async def test_prepared_metric_with_invalid_inputs_maps_the_history_code():
    from app.core.plugin_metric_contract import prepare_result

    prepared = prepare_result(value=1, inputs=(), parameters={})
    # Author code can bypass the frozen dataclass; the encoder re-checks every reference.
    object.__setattr__(prepared, "inputs", ("not a ref",))
    response = await run(FakeHost(), "metrics", returning(prepared), args=[window_out(WINDOW)])
    assert response.payload == {"code": "invalid_ref"}


@pytest.mark.parametrize(
    ("exc", "family"),
    [
        (sdk.HealthReadError("invalid_window"), "health"),
        (sdk.MetricHistoryError("history_busy"), "history"),
        (PluginHttpError("response_deadline"), "http"),
        (SendError("send_busy"), "send"),
        (IngressError(409, "import_cancelled"), "ingress"),
    ],
)
async def test_remote_callbacks_keep_the_typed_error_family(exc, family):
    host = FakeHost()
    remote = Remote(host.call_scope("metrics", "callback", [], {}))
    response = await run(host, "metrics", raising(exc), args=[window_out(WINDOW)], remote=remote)
    assert response.payload == {"code": exc.args[0], "family": family}


@pytest.mark.parametrize(
    ("interface", "exc", "expected"),
    [
        ("routes", PluginHttpError("response_deadline"), {"code": "route_failed"}),
        ("webhooks", IngressError(409, "import_cancelled"), {"code": "invalid_delivery"}),
        ("metrics", PluginHttpError("fixture unknown"), {"code": "callback_failed"}),
        ("metrics", PluginHttpError(), {"code": "callback_failed"}),
        ("metrics", RuntimeError("response_deadline"), {"code": "callback_failed"}),
    ],
)
async def test_remote_typed_family_is_withheld_outside_its_contract(interface, exc, expected):
    host = FakeHost()
    remote = Remote(host.call_scope(interface, "callback", [], {}))
    args = {"metrics": [window_out(WINDOW)], "webhooks": [encode_bytes(b"x")]}.get(interface, [])
    response = await run(host, interface, raising(exc), args=args, remote=remote)
    assert response.payload == expected
