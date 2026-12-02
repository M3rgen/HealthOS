"""Sync summary intake for plugin event subscribers: validation, capacity and settling."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.plugin_dispatch_errors import WorkerCapacity
from app.core.plugin_types import ReadWindow, SyncEvent
from app.models.plugin_capacity import IntakeLimits
from app.models.plugins import (
    InstalledPlugin,
    PluginEventCursor,
    PluginEventDelivery,
    PluginEventOutbox,
    PluginRuntimeCapacity,
)
from app.services.synchronization import plugin_events as events
from app.services.synchronization.plugin_events import SUBSCRIBER, PluginEvents
from app.services.synchronization.plugin_runtime import PluginRuntime, PluginRuntimeError

OWNER = "example.listener"
SECOND = "example.second"
VERSION = "1.0.0"
START = datetime(2097, 3, 10, tzinfo=UTC)


@dataclass(frozen=True)
class Registration:
    local_id: str
    callback: object = None


@dataclass(frozen=True)
class Entry:
    interface: str
    registration: Registration


class Delivering:
    """A worker-style dispatcher that records deliveries or fails as configured."""

    def __init__(self, failure=None):
        self.failure = failure
        self.delivered = []

    async def event(self, callback, context, event, *, deadline):
        if self.failure is not None:
            raise self.failure
        self.delivered.append(event.id)


@dataclass(eq=False)
class Published:
    plugin_id: str
    dispatch: object = None
    version: str = VERSION
    descriptors: tuple = (Entry("events", Registration(SUBSCRIBER)),)


def _event(**changes):
    values = {
        "id": str(uuid4()),
        "source": "google",
        "window": ReadWindow(START, START + timedelta(days=1)),
        "counts": MappingProxyType({"records": 3, "new": 1}),
    }
    return SyncEvent(**(values | changes))


def _events(sessions, *owners, limits=None, dispatch=None):
    snapshot = {owner: Published(owner, dispatch) for owner in owners}
    runtime = PluginRuntime(lambda: snapshot)
    return PluginEvents(
        sessions, runtime, lambda owner: object(), limits=limits or IntakeLimits()
    ), snapshot


async def _install(sessions, *owners, enabled=True, state="active"):
    async with sessions.begin() as session:
        session.add_all(
            InstalledPlugin(
                id=owner,
                state=state,
                enabled=enabled,
                current_version=VERSION,
                registry_identity="off",
            )
            for owner in owners
        )


async def _record(sessions, intake, event):
    async with sessions.begin() as session:
        return await intake.record(session, event)


# Validation.


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "not-a-uuid"},
        {"id": str(uuid4()).upper()},
        {"source": "Google"},
        {"window": ReadWindow(datetime(2097, 3, 10), START + timedelta(days=1))},
        {"window": ReadWindow(START, START)},
        {"counts": {"heartbeats": 1}},
        {"counts": {"records": -1}},
        {"counts": {"records": True}},
    ],
    ids=["id", "upper-id", "source", "naive", "empty", "field", "negative", "bool"],
)
def test_invalid_sync_summaries_are_refused(changes):
    with pytest.raises(ValueError):
        events.validate(_event(**changes))


async def test_invalid_summary_is_declined_without_failing_the_sync(sessions, caplog):
    intake, _ = _events(sessions, OWNER)
    with caplog.at_level(logging.WARNING, logger=events.__name__):
        assert await _record(sessions, intake, _event(source="")) == "event_unavailable"
    assert [record.error_code for record in caplog.records] == ["event_unavailable"]


def test_utc_normalizes_naive_and_offset_times():
    naive = datetime(2097, 3, 10, 12)
    assert events.utc(naive) == datetime(2097, 3, 10, 12, tzinfo=UTC)
    offset = datetime.fromisoformat("2097-03-10T14:00:00+02:00")
    assert events.utc(offset) == datetime(2097, 3, 10, 12, tzinfo=UTC)


# Intake.


async def test_summary_without_any_subscription_is_not_stored(sessions):
    intake, _ = _events(sessions, OWNER)
    assert await _record(sessions, intake, _event()) == "no_subscribers"
    async with sessions() as session:
        assert await session.scalar(select(PluginEventOutbox.id)) is None


async def test_accepted_summary_is_delivered_once_and_identity_is_fixed(sessions):
    await _install(sessions, OWNER)
    intake, _ = _events(sessions, OWNER)
    await intake.subscribe(OWNER)
    # A second subscribe only refreshes the stored version.
    await intake.subscribe(OWNER)
    event = _event()
    assert await _record(sessions, intake, event) == "accepted"
    assert await _record(sessions, intake, event) == "duplicate"
    changed = _event(id=event.id, counts={"records": 4})
    assert await _record(sessions, intake, changed) == "identity_conflict"
    async with sessions() as session:
        deliveries = (await session.scalars(select(PluginEventDelivery))).all()
    assert [(row.plugin_id, row.status) for row in deliveries] == [(OWNER, "pending")]


async def test_disabled_subscriber_counts_the_skipped_summary(sessions):
    await _install(sessions, OWNER, enabled=False, state="disabled")
    intake, _ = _events(sessions, OWNER)
    await intake.subscribe(OWNER)
    event = _event()
    assert await _record(sessions, intake, event) == "accepted"
    async with sessions() as session:
        cursor = await session.get(PluginEventCursor, (OWNER, SUBSCRIBER))
        assert (cursor.skipped, cursor.last_skipped_id) == (1, event.id)
        assert await session.scalar(select(PluginEventDelivery.event_id)) is None


async def test_subscriber_limit_refuses_further_subscriptions(sessions):
    await _install(sessions, OWNER, SECOND)
    intake, _ = _events(sessions, OWNER, SECOND, limits=IntakeLimits(subscribers=1))
    await intake.subscribe(OWNER)
    with pytest.raises(PluginRuntimeError, match="intake_capacity"):
        await intake.subscribe(SECOND)
    async with sessions() as session:
        assert (await session.get(PluginRuntimeCapacity, 1)).status == "capacity"


async def test_more_subscribers_than_the_limit_decline_the_summary(sessions):
    await _install(sessions, OWNER, SECOND)
    intake, _ = _events(sessions, OWNER, SECOND)
    await intake.subscribe(OWNER)
    await intake.subscribe(SECOND)
    intake.limits = IntakeLimits(subscribers=1)
    assert await _record(sessions, intake, _event()) == "capacity"


async def test_summary_beyond_the_row_reservation_is_declined(sessions):
    await _install(sessions, OWNER)
    intake, _ = _events(sessions, OWNER, limits=IntakeLimits(rows=2))
    await intake.subscribe(OWNER)
    assert await _record(sessions, intake, _event()) == "capacity"


async def test_summary_for_a_superseded_subscription_has_no_subscribers(sessions):
    await _install(sessions, OWNER)
    intake, snapshot = _events(sessions, OWNER)
    snapshot[OWNER].version = "0.9.0"
    await intake.subscribe(OWNER)
    assert await _record(sessions, intake, _event()) == "no_subscribers"


# Scheduling and dispatch.


class Scheduler:
    def __init__(self):
        self.jobs = {}

    def get_job(self, key):
        return self.jobs.get(key)

    def add_job(self, function, trigger, *, id, **options):
        self.jobs[id] = (function, trigger, options)

    def remove_job(self, key):
        del self.jobs[key]


async def test_schedule_reports_each_subscription_and_keeps_one_pump(sessions, monkeypatch):
    await _install(sessions, OWNER, SECOND)
    intake, snapshot = _events(sessions, OWNER, SECOND, "example.broken")
    original = intake.subscribe

    async def subscribe(owner):
        if owner == "example.broken":
            raise LookupError("synthetic")
        if owner == SECOND:
            raise PluginRuntimeError("intake_capacity")
        await original(owner)

    monkeypatch.setattr(intake, "subscribe", subscribe)
    scheduler = Scheduler()
    assert await intake.schedule(scheduler) == {
        "example.broken": "event_unavailable",
        OWNER: "subscribed",
        SECOND: "intake_capacity",
    }
    assert list(scheduler.jobs) == ["plugin-core:event-deliveries"]
    assert await intake.has_retained_subscribers()
    snapshot.clear()
    assert await intake.schedule(scheduler) == {}
    assert scheduler.jobs == {}


async def test_dispatch_rotates_owners_and_reports_failures(sessions, monkeypatch):
    intake, _ = _events(sessions, OWNER, SECOND, "example.third")
    with pytest.raises(ValueError, match="invalid_dispatch_limit"):
        await intake.dispatch(0)
    seen = []

    async def dispatch_one(owner):
        seen.append(owner)
        if owner == SECOND:
            raise LookupError("synthetic")
        return "idle"

    monkeypatch.setattr(intake, "dispatch_one", dispatch_one)
    assert await intake.dispatch(2) == ("idle", "event_unavailable")
    # The next round starts after the last owner served.
    assert await intake.dispatch(2) == ("idle", "idle")
    assert seen == [OWNER, SECOND, "example.third", OWNER]


async def _accepted(sessions, intake):
    await intake.subscribe(OWNER)
    event = _event()
    assert await _record(sessions, intake, event) == "accepted"
    return event


async def test_worker_delivery_is_settled_as_delivered(sessions):
    await _install(sessions, OWNER)
    dispatch = Delivering()
    intake, _ = _events(sessions, OWNER, dispatch=dispatch)
    event = await _accepted(sessions, intake)
    assert await intake.dispatch_one(OWNER) == "delivered"
    assert dispatch.delivered == [event.id]
    assert await intake.dispatch_one(OWNER) == "idle"


async def test_worker_capacity_leaves_the_delivery_pending_with_backoff(sessions):
    await _install(sessions, OWNER)
    intake, _ = _events(sessions, OWNER, dispatch=Delivering(WorkerCapacity()))
    event = await _accepted(sessions, intake)
    assert await intake.dispatch_one(OWNER) == "runtime_capacity"
    async with sessions() as session:
        row = await session.get(PluginEventDelivery, (event.id, OWNER, SUBSCRIBER))
    assert (row.status, row.attempts, row.error_code) == ("pending", 1, "runtime_capacity")
    assert row.lease_expires_at is not None


async def test_settling_someone_elses_lease_is_stale(sessions):
    intake, _ = _events(sessions, OWNER)
    assert await intake._settle(OWNER, str(uuid4()), "token", None) == "stale"


async def test_reconcile_leaves_enabled_plugins_to_normal_dispatch(sessions):
    await _install(sessions, OWNER)
    intake, _ = _events(sessions, OWNER)
    event = await _accepted(sessions, intake)
    assert await intake._claim(OWNER, disabled_only=True) is None
    await intake.reconcile_disabled()
    async with sessions() as session:
        row = await session.get(PluginEventDelivery, (event.id, OWNER, SUBSCRIBER))
    assert row.status == "pending"


async def test_reconcile_skips_receipts_of_a_disabled_plugin(sessions):
    await _install(sessions, OWNER)
    intake, _ = _events(sessions, OWNER)
    first = await _accepted(sessions, intake)
    second = _event()
    assert await _record(sessions, intake, second) == "accepted"
    async with sessions.begin() as session:
        plugin = await session.get(InstalledPlugin, OWNER)
        plugin.enabled, plugin.state = False, "disabled"
    skipped = []
    for _ in range(2):
        # Each pass settles the oldest open receipt of each disabled owner.
        await intake.reconcile_disabled()
        async with sessions() as session:
            rows = (await session.scalars(select(PluginEventDelivery))).all()
            cursor = await session.get(PluginEventCursor, (OWNER, SUBSCRIBER))
        skipped.append(sorted(row.event_id for row in rows if row.status == "skipped"))
        assert cursor.skipped == len(skipped[-1])
    assert len(skipped[0]) == 1
    assert skipped[1] == sorted([first.id, second.id])
    assert cursor.last_skipped_id in {first.id, second.id}
