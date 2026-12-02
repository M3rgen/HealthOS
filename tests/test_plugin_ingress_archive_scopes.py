"""Archive scopes of plugin ingress: delivery receipts, file fences and closed scopes."""

from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.plugin_operation_errors import IngressError
from app.core.plugin_sdk import resolve_source_binding
from app.core.plugin_types import PayloadReceipt
from app.services.archive import RECORDS_PER_BATCH, ArchiveContext, PluginArchiveError
from app.services.providers.plugin_ingress import (
    DeliveryArchiveAccess,
    FileArchiveAccess,
    IngressArchive,
)

PLUGIN = "example.ingress"
BINDING = resolve_source_binding(PLUGIN)
BODY = b'{"steps": 12}'
RECEIPT = PayloadReceipt(str(uuid4()), sha256(BODY).hexdigest(), len(BODY))


class Unit:
    """A transaction stand-in; the scopes below never execute statements on it."""

    def in_transaction(self):
        return True


def _host():
    return SimpleNamespace(sessions=None, admission=None)


def _delivery(receipt=RECEIPT, *, context=None, unit=None):
    return IngressArchive(
        _host(),
        BINDING,
        context=context or ArchiveContext(),
        channel="inbound",
        access=DeliveryArchiveAccess(unit or Unit(), receipt),
    )


def _file(*, import_id=None):
    async def fence(session):
        raise AssertionError("refused before any fenced write")

    async def stream_open(identity):
        raise AssertionError("refused before opening a stream")

    return IngressArchive(
        _host(),
        BINDING,
        context=ArchiveContext(import_id=import_id),
        channel="upload",
        access=FileArchiveAccess(fence, stream_open, lambda: None, 10.0),
    )


def _code(raised):
    return raised.value.status_code, str(raised.value)


async def test_delivery_payload_is_the_already_archived_body():
    archive = _delivery()
    assert await archive.append_payload(BODY, media_type="application/json") is RECEIPT
    assert (
        await archive.append_payload(BODY, media_type="application/json", channel="inbound")
        is RECEIPT
    )


@pytest.mark.parametrize(
    ("body", "channel"), [(b"other", "default"), (BODY, "elsewhere")], ids=["body", "channel"]
)
async def test_delivery_payload_must_match_body_and_channel(body, channel):
    with pytest.raises(IngressError) as raised:
        await _delivery().append_payload(body, media_type="application/json", channel=channel)
    assert _code(raised) == (400, "delivery_payload_mismatch")


async def test_delivery_without_a_receipt_cannot_store_payloads():
    with pytest.raises(IngressError) as raised:
        await _delivery(None).append_payload(BODY, media_type="application/json")
    assert _code(raised) == (409, "import_closed")


async def test_deliveries_do_not_accept_streams():
    async def chunks():
        yield b""

    with pytest.raises(IngressError) as raised:
        await _delivery().append_stream(chunks(), operation=SimpleNamespace(id="op"))
    assert _code(raised) == (400, "webhook_stream_unsupported")


async def test_closed_scope_refuses_every_write():
    archive = _delivery()
    archive.closed = True
    with pytest.raises(IngressError) as raised:
        await archive.append_payload(BODY, media_type="application/json")
    assert _code(raised) == (409, "import_closed")
    with pytest.raises(IngressError) as raised:
        async with archive.batch():
            pass
    assert _code(raised) == (409, "import_closed")


async def test_delivery_batch_shares_the_delivery_transaction_only():
    unit, other = Unit(), Unit()
    context = ArchiveContext(transaction_session=lambda tx: unit if tx == "same" else other)
    archive = _delivery(context=context, unit=unit)
    async with archive.batch(transaction="same") as batch:
        assert batch.session is unit
        with pytest.raises(PluginArchiveError, match="archive_batch_limit"):
            await batch.append_records([{}] * (RECORDS_PER_BATCH + 1))
    with pytest.raises(IngressError) as raised:
        async with archive.batch(transaction="other"):
            pass
    assert _code(raised) == (409, "import_transaction")


async def test_batch_is_inactive_after_its_scope():
    archive = _delivery()
    async with archive.batch() as batch:
        pass
    with pytest.raises(IngressError) as raised:
        await batch.append_records([])
    assert _code(raised) == (409, "import_transaction")
    with pytest.raises(IngressError) as raised:
        await batch.project("steps", {}, record_id="r", key="k")
    assert _code(raised) == (409, "import_transaction")


async def test_file_payload_needs_a_reservation():
    with pytest.raises(IngressError) as raised:
        await _file().append_payload(BODY, media_type="application/json")
    assert _code(raised) == (503, "archive_capacity")


async def test_file_stream_must_belong_to_the_running_import():
    async def chunks():
        yield b""

    archive = _file(import_id=str(uuid4()))
    with pytest.raises(IngressError) as raised:
        await archive.append_stream(chunks(), operation=SimpleNamespace(id=str(uuid4())))
    assert _code(raised) == (409, "import_closed")
