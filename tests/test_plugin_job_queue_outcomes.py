"""Plugin job schedules and the durable enqueue queue: claims, outcomes and settling."""

import asyncio
from dataclasses import dataclass, field
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.plugin_dispatch_errors import OutcomeUnknown, WorkerCapacity
from app.models.plugin_capacity import IntakeLimits
from app.models.plugins import InstalledPlugin, PluginJobRun
from app.services.synchronization.plugin_jobs import JobLease, PluginJobs
from app.services.synchronization.plugin_runtime import PluginRuntime, PluginRuntimeError

OWNER = "example.jobs"
VERSION = "1.0.0"


def _options(**changes):
    return {
        "interval_seconds": 600,
        "cron": None,
        "max_instances": 1,
        "coalesce": True,
        "misfire_grace_seconds": 30,
        "timeout_seconds": 5,
    } | changes


@dataclass(frozen=True)
class Registration:
    local_id: str
    callback: object


@dataclass(frozen=True)
class Entry:
    interface: str
    registration: Registration
    options: dict = field(default_factory=_options)


@dataclass(eq=False)
class Published:
    plugin_id: str
    descriptors: tuple
    dispatch: object = None
    version: str = VERSION


class WorkerDispatch:
    def __init__(self, failure=None):
        self.failure = failure
        self.runs = 0

    async def job(self, proxy, call, *, deadline):
        self.runs += 1
        if self.failure is not None:
            raise self.failure


def _jobs(sessions, callbacks, *, dispatch=None, limits=None, options=None):
    descriptors = tuple(
        Entry("jobs", Registration(name, callback), _options(**(options or {})))
        for name, callback in callbacks.items()
    )
    snapshot = {OWNER: Published(OWNER, descriptors, dispatch)}
    runtime = PluginRuntime(lambda: snapshot)
    contexts = []

    def context(owner):
        contexts.append(owner)
        return object()

    jobs = PluginJobs(sessions, runtime, context, limits=limits or IntakeLimits())
    return jobs, snapshot, contexts


async def _install(sessions):
    async with sessions.begin() as session:
        session.add(
            InstalledPlugin(
                id=OWNER,
                state="active",
                enabled=True,
                current_version=VERSION,
                registry_identity="off",
            )
        )


async def _statuses(sessions):
    async with sessions() as session:
        return [row.status for row in (await session.scalars(select(PluginJobRun))).all()]


async def ok(call):
    return None


async def failing(call):
    raise LookupError("synthetic job failure")


# Scheduled runs.


async def test_scheduled_local_run_reports_complete_or_callback_failed():
    jobs, snapshot, contexts = _jobs(None, {"ok": ok, "bad": failing})
    published = snapshot[OWNER]
    assert await jobs.run_scheduled(OWNER, "ok", published) == "complete"
    assert await jobs.run_scheduled(OWNER, "bad", published) == "callback_failed"
    assert contexts == [OWNER, OWNER]
    # A schedule left over from an older publication no longer runs.
    assert await jobs.run_scheduled(OWNER, "ok", object()) == "callback_failed"


@pytest.mark.parametrize(
    ("failure", "status"),
    [(OutcomeUnknown(), "outcome_unknown"), (WorkerCapacity(), "job_unavailable")],
)
async def test_scheduled_worker_failures_have_fixed_statuses(sessions, failure, status):
    await _install(sessions)
    dispatch = WorkerDispatch(failure)
    jobs, snapshot, _ = _jobs(sessions, {"ok": ok}, dispatch=dispatch)
    assert await jobs.run_scheduled(OWNER, "ok", snapshot[OWNER]) == status
    assert dispatch.runs == 1


async def test_scheduled_worker_run_is_recorded_and_completed(sessions):
    await _install(sessions)
    dispatch = WorkerDispatch()
    jobs, snapshot, _ = _jobs(sessions, {"ok": ok}, dispatch=dispatch)
    assert await jobs.run_scheduled(OWNER, "ok", snapshot[OWNER]) == "complete"
    assert await _statuses(sessions) == ["complete"]


async def test_scheduled_worker_run_for_a_replaced_publication_is_unavailable(sessions):
    await _install(sessions)
    jobs, _snapshot, _ = _jobs(sessions, {"ok": ok}, dispatch=WorkerDispatch())
    replaced = Published(OWNER, (), WorkerDispatch())
    assert await jobs.run_scheduled(OWNER, "ok", replaced) == "callback_failed"
    assert await _statuses(sessions) == []


async def test_scheduled_worker_run_without_intake_capacity_is_unavailable(sessions):
    await _install(sessions)
    jobs, snapshot, _ = _jobs(
        sessions, {"ok": ok}, dispatch=WorkerDispatch(), limits=IntakeLimits(rows=1)
    )
    published = snapshot[OWNER]
    assert await jobs.run_scheduled(OWNER, "ok", published) == "complete"
    assert await jobs.run_scheduled(OWNER, "ok", published) == "job_unavailable"


async def test_scheduled_worker_run_while_one_is_running_is_busy(sessions):
    await _install(sessions)
    jobs, snapshot, _ = _jobs(sessions, {"ok": ok}, dispatch=WorkerDispatch())
    published = snapshot[OWNER]
    lease = await jobs._claim(published, published.descriptors[0], scheduled=True)
    assert isinstance(lease, JobLease)
    assert await jobs.run_scheduled(OWNER, "ok", published) == "callback_failed"
    assert await jobs._settle(lease, "complete") == "complete"
    assert await jobs._settle(JobLease(lease.key, "other-token"), "failed") == "stale"


async def test_local_runs_beyond_max_instances_are_busy():
    jobs, snapshot, _ = _jobs(None, {"ok": ok})
    jobs._running[OWNER, "ok"] = 1
    with pytest.raises(PluginRuntimeError, match="job_busy"):
        await jobs.run(OWNER, "ok")
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        await jobs.run(OWNER, "ok", expected=object())


# The enqueue queue.


async def test_enqueue_is_idempotent_per_dedupe_key(sessions):
    await _install(sessions)
    jobs, _snapshot, _ = _jobs(sessions, {"ok": ok})
    queue = jobs.bind(OWNER)
    first = await queue.enqueue("ok", dedupe_key="daily-2097-03-10")
    assert await queue.enqueue("ok", dedupe_key="daily-2097-03-10") == first
    assert await queue.enqueue("ok", dedupe_key="daily-2097-03-11") != first
    for key in ("", "k" * 257, 7):
        with pytest.raises(PluginRuntimeError, match="invalid_dedupe_key"):
            await queue.enqueue("ok", dedupe_key=key)


async def test_enqueue_beyond_intake_capacity_is_refused(sessions):
    await _install(sessions)
    jobs, _snapshot, _ = _jobs(sessions, {"ok": ok}, limits=IntakeLimits(rows=1))
    await jobs.enqueue(OWNER, "ok", dedupe_key="first")
    with pytest.raises(PluginRuntimeError, match="intake_capacity"):
        await jobs.enqueue(OWNER, "ok", dedupe_key="second")


async def test_queued_runs_complete_or_fail_by_their_callback(sessions):
    await _install(sessions)
    jobs, _snapshot, _ = _jobs(sessions, {"ok": ok, "bad": failing})
    await jobs.enqueue(OWNER, "ok", dedupe_key="a")
    await jobs.enqueue(OWNER, "bad", dedupe_key="b")
    assert await jobs.dispatch_one(OWNER, "ok") == "complete"
    assert await jobs.dispatch_one(OWNER, "bad") == "failed"
    assert await jobs.dispatch_one(OWNER, "ok") == "idle"
    assert sorted(await _statuses(sessions)) == ["complete", "failed"]


async def test_queued_run_of_an_older_version_is_superseded(sessions):
    await _install(sessions)
    jobs, snapshot, _ = _jobs(sessions, {"ok": ok})
    await jobs.enqueue(OWNER, "ok", dedupe_key="a")
    snapshot[OWNER].version = "2.0.0"
    assert await jobs.dispatch_one(OWNER, "ok") == "superseded"
    assert await _statuses(sessions) == ["superseded"]


async def test_queued_run_that_times_out_fails(sessions):
    await _install(sessions)

    async def slow(call):
        await asyncio.sleep(1)

    jobs, _snapshot, _ = _jobs(sessions, {"slow": slow}, options={"timeout_seconds": 0.01})
    await jobs.enqueue(OWNER, "slow", dedupe_key="a")
    assert await jobs.dispatch_one(OWNER, "slow") == "failed"


async def test_queued_run_that_is_temporarily_unavailable_stays_pending(sessions):
    await _install(sessions)
    jobs, _snapshot, _ = _jobs(sessions, {"ok": ok}, dispatch=WorkerDispatch(WorkerCapacity()))
    await jobs.enqueue(OWNER, "ok", dedupe_key="a")
    assert await jobs.dispatch_one(OWNER, "ok") == "pending"


async def test_dispatch_rotates_jobs_and_reports_failures(sessions, monkeypatch):
    jobs, _snapshot, _ = _jobs(sessions, {"a": ok, "b": ok, "c": ok})
    with pytest.raises(ValueError, match="invalid_dispatch_limit"):
        await jobs.dispatch(33)
    seen = []

    async def dispatch_one(owner, local_id):
        seen.append(local_id)
        if local_id == "b":
            raise LookupError("synthetic")
        return "idle"

    monkeypatch.setattr(jobs, "dispatch_one", dispatch_one)
    assert await jobs.dispatch(2) == ("idle", "job_unavailable")
    assert await jobs.dispatch(2) == ("idle", "idle")
    assert seen == ["a", "b", "c", "a"]


class Scheduler:
    def __init__(self):
        self.jobs = {}

    def get_job(self, key):
        return self.jobs.get(key)

    def add_job(self, function, trigger, *, id, **options):
        self.jobs[id] = (trigger, options)

    def remove_job(self, key):
        del self.jobs[key]


def test_schedule_follows_publications_with_interval_or_cron_triggers():
    jobs, snapshot, _ = _jobs(None, {"every": ok})
    scheduler = Scheduler()
    jobs.schedule(scheduler)
    assert sorted(scheduler.jobs) == ["plugin-core:job-queue", f"plugin:{OWNER}:every"]
    trigger, options = scheduler.jobs[f"plugin:{OWNER}:every"]
    assert type(trigger).__name__ == "IntervalTrigger"
    assert options["max_instances"] == 1
    # Unchanged publications are not rescheduled.
    scheduler.jobs[f"plugin:{OWNER}:every"] = "kept"
    jobs.schedule(scheduler)
    assert scheduler.jobs[f"plugin:{OWNER}:every"] == "kept"
    cron = Entry(
        "jobs",
        Registration("nightly", ok),
        _options(interval_seconds=None, cron={"hour": "3", "minute": "0"}),
    )
    snapshot[OWNER] = Published(OWNER, (cron, Entry("routes", Registration("r", ok))))
    jobs.schedule(scheduler)
    assert sorted(scheduler.jobs) == ["plugin-core:job-queue", f"plugin:{OWNER}:nightly"]
    assert type(scheduler.jobs[f"plugin:{OWNER}:nightly"][0]).__name__ == "CronTrigger"
    snapshot.clear()
    jobs.schedule(scheduler)
    assert scheduler.jobs == {}


async def test_enqueue_for_an_unknown_job_is_unavailable(sessions):
    jobs, _snapshot, _ = _jobs(sessions, {"ok": ok})
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        await jobs.enqueue(OWNER, "missing", dedupe_key=str(uuid4()))
