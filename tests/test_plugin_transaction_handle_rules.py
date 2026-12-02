"""CALL-owned handles refuse foreign tasks, mismatched origins and premature ends."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from app.core.plugin_sdk_protocol import SdkError
from app.services.operations import plugin_transaction_handles
from app.services.operations.plugin_transaction_handles import (
    HandleKind,
    HandleSequence,
    TransactionHandles,
)


def handles(**kwargs):
    expired = []
    return TransactionHandles(HandleSequence(), lambda: expired.append(True), **kwargs), expired


@asynccontextmanager
async def resource(events, name):
    events.append(("open", name))
    try:
        yield name
    finally:
        events.append(("close", name))


def test_sequence_refuses_identifiers_past_wire_limit(monkeypatch):
    monkeypatch.setattr(plugin_transaction_handles, "MAX_ID", 0)
    with pytest.raises(SdkError, match="^runtime_capacity$"):
        HandleSequence().issue()


async def test_handles_bind_to_one_call_origin():
    owner, _ = handles()
    ident = owner.adopt(HandleKind.WORK, "work")
    owner.bind("epoch", 1)
    owner.bind("epoch", 1)
    assert owner.get(ident, HandleKind.WORK).origin == ("epoch", 1)
    with pytest.raises(SdkError, match="^sdk_unavailable$"):
        owner.bind("epoch", 2)
    with pytest.raises(SdkError, match="^invalid_plugin_transaction$"):
        owner.get(ident, HandleKind.TRANSACTION)
    with pytest.raises(SdkError, match="^invalid_plugin_transaction$"):
        owner.get(ident + 1000, HandleKind.WORK)
    assert not owner.has_database


async def test_other_task_cannot_use_call_handles():
    owner, _ = handles()
    ident = owner.adopt(HandleKind.TRANSACTION, "tx")

    async def foreign():
        owner.get(ident, HandleKind.TRANSACTION)

    with pytest.raises(SdkError, match="^transaction_busy$"):
        await asyncio.create_task(foreign())


async def test_busy_handle_and_related_database_handles_refuse_reentry():
    events = []
    owner, _ = handles()
    parent = await owner.open(HandleKind.TRANSACTION, resource(events, "tx"))
    child = await owner.open(HandleKind.BATCH, resource(events, "batch"), parent=parent)
    work = owner.adopt(HandleKind.WORK, "work")
    assert owner.has_database
    async with owner.command(parent, HandleKind.TRANSACTION) as value:
        assert value == "tx"
        with pytest.raises(SdkError, match="^transaction_busy$"):
            owner.get(parent, HandleKind.TRANSACTION)
        with pytest.raises(SdkError, match="^transaction_busy$"):
            async with owner.command(child, HandleKind.BATCH):
                pytest.fail("related handle was reentered")
        async with owner.command(work, HandleKind.WORK) as item:
            assert item == "work"
    with pytest.raises(SdkError, match="^transaction_busy$"):
        await owner.end(parent, HandleKind.TRANSACTION, ok=True)
    await owner.end(child, HandleKind.BATCH, ok=False)
    await owner.end(parent, HandleKind.TRANSACTION, ok=True)
    assert events == [("open", "tx"), ("open", "batch"), ("close", "batch"), ("close", "tx")]


async def test_adopted_handles_cannot_be_ended_by_plugin():
    owner, _ = handles()
    ident = owner.adopt(HandleKind.TRANSACTION, "outer")
    with pytest.raises(SdkError, match="^invalid_plugin_transaction$"):
        await owner.end(ident, HandleKind.TRANSACTION, ok=True)
    assert await owner.finish() is False


async def test_finish_unwinds_replay_batch_transaction_then_work():
    events = []
    owner, _ = handles()
    work = await owner.open(HandleKind.WORK, resource(events, "work"))
    tx = await owner.open(HandleKind.TRANSACTION, resource(events, "tx"))
    await owner.open(HandleKind.BATCH, resource(events, "batch"), parent=tx)
    await owner.open(HandleKind.REPLAY, resource(events, "replay"), parent=tx)
    assert owner.unwind_order()[-1] == work
    assert await owner.finish() is True
    assert [name for action, name in events if action == "close"] == [
        "replay",
        "batch",
        "tx",
        "work",
    ]


async def test_idle_database_handles_expire_only_while_watched(monkeypatch):
    monkeypatch.setattr(plugin_transaction_handles, "IDLE_SECONDS", 0)
    owner, expired = handles()
    owner.adopt(HandleKind.TRANSACTION, "tx")
    await asyncio.sleep(0.01)
    assert expired == []
    owner.watch()
    await asyncio.sleep(0.01)
    assert expired == [True]
    await owner.finish()


async def test_borrowed_activity_postpones_expiry(monkeypatch):
    monkeypatch.setattr(plugin_transaction_handles, "IDLE_SECONDS", 0)
    owner, expired = handles(borrowed=True)
    owner.watch()
    with owner.borrowed_activity():
        await asyncio.sleep(0.01)
        assert expired == []
    await asyncio.sleep(0.01)
    assert expired == [True]
    plain, _ = handles()
    with plain.borrowed_activity():
        pass
