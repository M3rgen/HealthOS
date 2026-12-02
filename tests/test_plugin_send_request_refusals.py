"""Sender payloads, approved services and single-use delivery attempts refuse misuse."""

import asyncio
from types import SimpleNamespace

import pytest

from app.core.plugin_operation_errors import SendError
from app.services.operations.plugin_send_payload import DeliveryHttp, payload
from app.services.operations.plugin_sending import (
    ApprovedService,
    DeliveryAttempt,
    SendRequest,
)

ENDPOINT = "https://receiver.example/hooks/summary"


@pytest.mark.parametrize(
    "options",
    [
        {"unknown": 1},
        {"idempotency_key": "chosen-by-plugin"},
        {"headers": {"Idempotency-Key": "x"}},
        {"headers": {"bad header": "x"}},
        {"json": {"a": 1}, "body": b"{}"},
        {"body": "text, not bytes"},
        {"body": b"x" * (1024 * 1024 + 1)},
        {"json": {"a": float("nan")}},
    ],
    ids=[
        "unknown-option",
        "idempotency-option",
        "idempotency-header",
        "invalid-header",
        "json-and-body",
        "text-body",
        "oversized-body",
        "non-finite-json",
    ],
)
def test_sender_payload_refuses_ambiguous_or_unbounded_requests(options):
    with pytest.raises(SendError, match="^invalid_send_request$") as failure:
        payload(options)
    assert failure.value.__suppress_context__ or failure.value.__cause__ is None


def test_sender_payload_digests_headers_and_canonical_json():
    first = payload({"json": {"b": 1, "a": [True]}, "headers": {"X-Trace": "one"}})
    assert first.body == b'{"a":[true],"b":1}'
    assert first.headers == {"x-trace": "one", "content-type": "application/json"}
    same = payload({"json": {"a": [True], "b": 1}, "headers": {"x-trace": "one"}})
    assert same.sha256 == first.sha256
    empty = payload({})
    assert empty.body == b"" and empty.headers == {} and empty.sha256 != first.sha256
    raw = payload({"body": b"raw", "json": None})
    assert raw.body == b"raw"


async def test_delivery_http_exposes_post_and_scoped_request():
    calls = []

    async def issue(method, url, options):
        calls.append((method, url, options))
        return "response"

    http = DeliveryHttp(issue)
    assert await http.post(ENDPOINT, json={"a": 1}) == "response"
    assert await http.request("PUT", ENDPOINT, body=b"x") == "response"
    assert calls == [("POST", ENDPOINT, {"json": {"a": 1}}), ("PUT", ENDPOINT, {"body": b"x"})]
    assert not hasattr(http, "issue")


@pytest.mark.parametrize(
    "changes",
    [
        {"decision": ""},
        {"decision": "x" * 513},
        {"decision": 7},
        {"setting": "Bad-Setting"},
        {"setting": None},
        {"receiver_idempotent": 1},
        {"local": "yes"},
        {"endpoint": "http://receiver.example/hooks"},
        {"endpoint": "https://user:pw@receiver.example/hooks"},
        {"endpoint": None},
    ],
)
def test_approved_service_requires_explicit_valid_decision(changes):
    values = {"endpoint": ENDPOINT, "decision": "Approved by the maintainer.", **changes}
    with pytest.raises(SendError, match="^service_unapproved$"):
        ApprovedService(**values)


def test_approved_service_accepts_https_endpoint_with_reason():
    service = ApprovedService(ENDPOINT, "Approved by the maintainer.", receiver_idempotent=True)
    assert service.setting == "send_destination" and service.receiver_idempotent


@pytest.mark.parametrize(
    "values", [{"key": ""}, {"key": "k" * 257}, {"key": 7}, {"key": "k", "retry": "yes"}]
)
def test_delivery_keys_are_bounded_text(values):
    with pytest.raises(SendError, match="^invalid_delivery_key$"):
        SendRequest(**values)


class Sending:
    def __init__(self, response="response", hold=None):
        self.response, self.hold, self.calls = response, hold, []
        self.started = asyncio.Event()

    async def exchange(self, intent, prepared):
        self.calls.append(prepared)
        self.started.set()
        if self.hold is not None:
            await self.hold.wait()
        return SimpleNamespace(status="sent"), self.response


def attempt(sending):
    intent = SimpleNamespace(service=SimpleNamespace(endpoint=ENDPOINT))
    return DeliveryAttempt(sending, intent)


@pytest.mark.parametrize(
    ("method", "url"), [("GET", ENDPOINT), ("POST", "https://other.example/hooks/summary")]
)
async def test_delivery_attempt_allows_only_the_approved_post(method, url):
    sending = Sending()
    current = attempt(sending)
    with pytest.raises(SendError, match="^destination_refused$"):
        await current.issue(method, url, {"json": {}})
    assert current.failure == "destination_refused" and sending.calls == []


async def test_delivery_attempt_is_single_use_and_closed_attempts_refuse():
    sending = Sending()
    current = attempt(sending)
    assert await current.issue("POST", ENDPOINT, {"json": {"a": 1}}) == "response"
    assert current.outcome.status == "sent" and current.task is None
    with pytest.raises(SendError, match="^destination_refused$"):
        await current.issue("POST", ENDPOINT, {"json": {"a": 1}})
    closed = attempt(Sending())
    await closed.close()
    with pytest.raises(SendError, match="^destination_refused$"):
        await closed.issue("POST", ENDPOINT, {"json": {}})


async def test_delivery_without_response_is_unavailable():
    current = attempt(Sending(response=None))
    with pytest.raises(SendError, match="^delivery_unavailable$"):
        await current.issue("POST", ENDPOINT, {})
    assert current.failure == "delivery_unavailable"


async def test_invalid_payload_is_recorded_as_attempt_failure():
    current = attempt(Sending())
    with pytest.raises(SendError, match="^invalid_send_request$"):
        await current.issue("POST", ENDPOINT, {"unknown": True})
    assert current.failure == "invalid_send_request" and current.called


async def test_closing_attempt_cancels_and_awaits_in_flight_exchange():
    sending = Sending(hold=asyncio.Event())
    current = attempt(sending)
    task = asyncio.create_task(current.issue("POST", ENDPOINT, {"json": {}}))
    await asyncio.wait_for(sending.started.wait(), 5)
    assert current.task is task
    await current.close()
    assert task.done() and task.cancelled()
    assert not current.open
