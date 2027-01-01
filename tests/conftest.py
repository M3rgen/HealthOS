from __future__ import annotations

import asyncio
import logging
import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import aclosing
from datetime import datetime
from decimal import getcontext, localcontext
from functools import wraps
from inspect import isasyncgenfunction, iscoroutinefunction
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.logging import RedactSecrets

# Helpers in tests/support/ assert too: rewrite them like test modules, before any imports them.
pytest.register_assert_rewrite("support")

from support.sqlite_database import install  # noqa: E402
from support.sqlite_schema import schema_image  # noqa: E402

install()


def pytest_configure(config):
    from support import pg_backend, shards, sqlite_engine

    # Before anything runs: a SQLite the suite cannot use would fail ~100 tests for the engine's
    # reason (support/sqlite_engine.py). The PostgreSQL backend does not run those statements.
    if pg_backend.BACKEND != "postgres" and (problem := sqlite_engine.problem()) is not None:
        raise pytest.UsageError(problem)
    # CI's shards: inactive unless HEALTHOS_TEST_SHARD asks for one (support/shards.py).
    shards.register(config)
    # The daily determinism reporter registers for every run, so the release gate and CI run
    # its items for real with no option; it acts on its own items only. An explicit
    # `-p test_daily_determinism_site_map` has registered the same module already.
    name = "test_daily_determinism_site_map"
    if not config.pluginmanager.has_plugin(name) and not config.pluginmanager.is_blocked(name):
        import test_daily_determinism_site_map

        config.pluginmanager.register(test_daily_determinism_site_map, name)


def pytest_collection_modifyitems(config, items):
    from support import pg_backend

    if pg_backend.BACKEND == "postgres":
        items[:], shaped = pg_backend.split_sqlite_shaped(items)
        config.hook.pytest_deselected(items=shaped)


# A developer .env with APP_UI_TOKEN must not put the shared test app behind the login;
# auth tests pass the token explicitly.
os.environ["APP_UI_TOKEN"] = ""
# A test app built with APP_ENV=production or development must not start the Overview warm-up's
# background reads; tests of the warm-up pass the interval explicitly.
os.environ["OVERVIEW_WARM_INTERVAL_MINUTES"] = "0"


# Production's default level (Settings.log_level). Importing app.main runs create_app(),
# whose configure_logging() would otherwise set the root level only when that module is
# collected: the same test would see INFO in the full suite and WARNING when run alone.
ROOT_TEST_LEVEL = logging.INFO
QUIET_TRANSPORT_LOGGERS = ("httpx", "httpcore")
DECIMAL_VALIDITY_FAMILIES = (
    "daily_validity",
    "daily_replay_determinism",
    "apple_archive_normalize",
    "apple_normalize",
    "apple_precedence",
    "apple_projection",
    "apple_readers",
    "apple_record_row_edges",
    "apple_sleep",
    "apple_step",
    "apple_timed_steps",
    "garmin_adjacent_streaming",
    "garmin_bounded",
    "garmin_daily",
    "garmin_day_bounds",
    "garmin_heart",
    "garmin_normalize",
    "garmin_projection",
    "garmin_scalar",
    "garmin_sleep",
    "garmin_step",
    "garmin_workout_validity",
    "garmin_workout_values",
    "google_daily",
    "google_heart",
    "google_platform_daily",
    "google_sleep",
    "google_step",
    "google_summary_streaming",
    "normalize",
    "step_read_order",
)


_DECIMAL_TEST = pytest.StashKey[str]()


def _decimal_file(item):
    family = item.path.stem.removeprefix("test_").removeprefix("pg_")
    return family.startswith(DECIMAL_VALIDITY_FAMILIES)


def _check_decimal_state(started, baseline, where):
    current = getcontext()
    changes = [
        signal.__name__
        for signal, active in current.flags.items()
        if active and not baseline.flags[signal]
    ]
    changes.extend(
        name
        for name in ("prec", "rounding", "traps", "Emin", "Emax", "clamp", "capitals")
        if getattr(current, name) != getattr(baseline, name)
    )
    if current is not started:
        changes.append("context replaced")
    if changes:
        pytest.fail(f"{where} leaked Decimal state: {', '.join(changes)}", pytrace=False)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item):
    if not _decimal_file(item):
        return (yield)
    with localcontext() as started:
        started.clear_flags()
        item.config.stash[_DECIMAL_TEST] = item.nodeid
        try:
            return (yield)
        finally:
            del item.config.stash[_DECIMAL_TEST]


def _decimal_phase(item, phase):
    if not _decimal_file(item):
        return (yield)
    started = getcontext()
    baseline = started.copy()
    result = yield
    _check_decimal_state(started, baseline, f"{item.nodeid} ({phase})")
    return result


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item):
    return (yield from _decimal_phase(item, "setup"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item):
    if not _decimal_file(item) or not isinstance(item, pytest.Function):
        return (yield)
    original = item.obj
    if not iscoroutinefunction(original):
        return (yield from _decimal_phase(item, "call"))

    @wraps(original)
    async def guarded(*args, **kwargs):
        started = getcontext()
        baseline = started.copy()
        try:
            return await original(*args, **kwargs)
        finally:
            _check_decimal_state(started, baseline, f"{item.nodeid} (async call)")

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(item, "obj", guarded)
        return (yield)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item):
    return (yield from _decimal_phase(item, "teardown"))


def _guard_async_decimal_fixture(original, label):
    @wraps(original)
    async def guarded(*args, **kwargs):
        async with aclosing(original(*args, **kwargs)) as generator:
            phase = "setup"
            while True:
                started = getcontext()
                baseline = started.copy()
                try:
                    value = await anext(generator)
                except StopAsyncIteration:
                    return
                finally:
                    _check_decimal_state(started, baseline, f"{label} {phase})")
                yield value
                phase = "teardown"

    return guarded


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_fixture_setup(fixturedef, request):
    """Check broader fixtures started by scoped tests, including their later teardown.

    This guard sees only the current pytest worker's fixture and context lifetimes.
    """
    nodeid = request.config.stash.get(_DECIMAL_TEST, None)
    if nodeid is None:
        return (yield)
    label = f"{nodeid} ({fixturedef.scope} fixture {fixturedef.argname}"
    if isasyncgenfunction(fixturedef.func):
        guarded = _guard_async_decimal_fixture(fixturedef.func, label)
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(fixturedef, "func", guarded)
            return (yield)
    if fixturedef.scope == "function":
        return (yield)
    started = getcontext()
    baseline = started.copy()
    teardown_context = teardown_baseline = None

    def before_teardown():
        nonlocal teardown_context, teardown_baseline
        teardown_context = getcontext()
        teardown_baseline = teardown_context.copy()

    def after_teardown():
        _check_decimal_state(teardown_context, teardown_baseline, f"{label} teardown)")

    # Pytest runs finalizers in reverse registration order.
    fixturedef.addfinalizer(after_teardown)
    try:
        result = yield
    finally:
        fixturedef.addfinalizer(before_teardown)
    _check_decimal_state(started, baseline, f"{label} setup)")
    return result


@pytest.fixture(autouse=True)
def preserved_umask() -> Iterator[None]:
    """Keep process-wide permission changes from leaking into the next test."""
    previous = os.umask(0o022)
    os.umask(previous)
    try:
        yield
    finally:
        os.umask(previous)


def _fastapi_call_caches() -> list:
    """FastAPI's module-level lru_caches that hold dependency callables by strong reference.

    fastapi.dependencies.models classifies every dependency callable through caches keyed on
    the callable itself (4096 entries each in 0.141). Production's callables are a fixed set of
    module functions; tests build a new override closure per test, which keeps that test's
    session factory, engine and SQLAlchemy compiled cache alive until 4096 later closures push
    it out. One xdist worker grew past 2.5 GB that way (test_fastapi_cache_release.py)."""
    import functools

    from fastapi.dependencies import models

    return [
        value for value in vars(models).values() if isinstance(value, functools._lru_cache_wrapper)
    ]


@pytest.fixture(autouse=True)
def released_fastapi_dependencies() -> Iterator[None]:
    """Let a test's dependency overrides (and the engines they close over) be collected."""
    try:
        yield
    finally:
        for cache in _fastapi_call_caches():
            cache.cache_clear()


@pytest.fixture(autouse=True)
def emptied_history_bounds() -> Iterator[None]:
    """history_bounds' process LRU keys on the engine: production has one, every test a new
    one. A later test can never hit an earlier test's entry, but up to 32 disposed engines
    (with their compiled caches) stayed alive, about 300 MB per worker."""
    try:
        yield
    finally:
        # Not imported yet means nothing cached; importing it here would change sys.modules.
        history_bounds = sys.modules.get("app.services.dashboard_views.history_bounds")
        if history_bounds is not None:
            with history_bounds._CACHE.lock:
                history_bounds._CACHE.entries.clear()


def _baseline_root() -> None:
    root = logging.getLogger()
    root.setLevel(ROOT_TEST_LEVEL)
    # No logger starts a test disabled: a migration run outside a test's own scope (a module
    # or session fixture runs alembic, whose env.py fileConfig() disables every existing
    # logger) happens before this snapshot, so restoring the snapshot would keep them off.
    for item in logging.Logger.manager.loggerDict.values():
        if isinstance(item, logging.Logger):
            item.disabled = False
    # Drop configure_logging()'s stdout handler; pytest's capture handlers stay.
    root.handlers = [
        handler
        for handler in root.handlers
        if not any(isinstance(item, RedactSecrets) for item in handler.filters)
    ]
    for name in QUIET_TRANSPORT_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


@pytest.fixture(autouse=True)
def preserved_loggers() -> Iterator[None]:
    """Start every test from one logging baseline and undo its changes afterwards.

    migrations/env.py runs logging.config.fileConfig(), which disables every existing
    logger and replaces the root handlers; create_app() resets the root level and
    handlers. Later caplog tests would then see no records or a different level.
    Snapshotting costs microseconds, so every test (unit or integration) is covered.
    """
    _baseline_root()
    manager = logging.Logger.manager
    loggers = [logging.getLogger()] + [
        item for item in manager.loggerDict.values() if isinstance(item, logging.Logger)
    ]
    saved = [
        (item, item.disabled, item.level, list(item.handlers), item.propagate) for item in loggers
    ]
    try:
        yield
    finally:
        for item, disabled, level, handlers, propagate in saved:
            item.disabled, item.level, item.propagate = disabled, level, propagate
            item.handlers = handlers
        # Loggers first created during the migration (alembic.*) are re-enabled too.
        for item in list(manager.loggerDict.values()):
            if isinstance(item, logging.Logger) and item not in loggers:
                item.disabled = False


@pytest.fixture
def sqlite_database_path() -> Path | None:
    return None


@pytest_asyncio.fixture
async def sessions(sqlite_database_path: Path | None):
    from support import pg_backend

    if pg_backend.BACKEND == "postgres":
        async with pg_backend.postgres_sessions() as factory:
            yield factory
        return
    database = ":memory:"
    if sqlite_database_path is not None:
        await asyncio.to_thread(sqlite_database_path.write_bytes, schema_image())
        database = str(sqlite_database_path)
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=database))
    try:
        if sqlite_database_path is None:
            async with engine.connect() as connection:
                raw = (await connection.get_raw_connection()).driver_connection
                await raw._execute(raw._conn.deserialize, schema_image())
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
def unlocked_pull():
    """Opt in to Garmin ingestion without a run lock using the shared test factory."""
    from support.garmin import unlocked

    return unlocked


@pytest.fixture
def clock(monkeypatch):
    """store_records' wall clock and the database clock of the sightings (identity tests:
    sightings decide what was seen together)."""
    from identity_records import Clock

    from app.services.archive import storage
    from app.services.identities import source_chain_repository

    current = Clock()

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ARG003 - signature of datetime.now
            return current.now

    async def database_now(session):  # noqa: ARG001 - signature of the real one
        return current.now

    monkeypatch.setattr(storage, "datetime", Frozen)
    monkeypatch.setattr(source_chain_repository, "database_now", database_now)
    return current


class MovedClock:
    """How far ``moved_clock`` moves the sync path's clock ahead of the real one."""

    def __init__(self) -> None:
        from datetime import timedelta

        self.offset = timedelta(0)

    def advance(self, delta) -> None:
        self.offset += delta

    def now(self):
        from datetime import UTC

        return datetime.now(UTC) + self.offset


@pytest.fixture
def moved_clock(monkeypatch) -> MovedClock:
    """The sync path's clock (a fetch's start, sightings, deletion marks), running but moved
    ahead on request: two complete fetches a day apart in one test (pending_misses.py)."""
    from app.services.archive import source_deletions, storage
    from app.services.identities import source_chain_repository
    from app.sync import incremental

    current = MovedClock()

    class Moved(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + current.offset

    async def database_now(session):  # noqa: ARG001 - signature of the real one
        return current.now()

    for module in (incremental, storage, source_deletions):
        monkeypatch.setattr(module, "datetime", Moved)
    monkeypatch.setattr(source_chain_repository, "database_now", database_now)
    return current


@pytest.fixture
def local_sockets() -> None:
    """A real loopback listener is needed: see support/sockets.py for when this skips."""
    from support.sockets import require_local_bind

    require_local_bind()


@pytest.fixture(scope="module")
def module_local_sockets() -> None:
    """The same bind requirement for module-scoped runtime probes."""
    from support.sockets import require_local_bind

    require_local_bind()


@pytest.fixture
def local_unix_sockets() -> None:
    """Unix transport tests may run even when TCP listeners are forbidden."""
    import socket

    from support.sockets import require_local_bind

    # Short path: macOS limits Unix socket paths to 104 bytes.
    with tempfile.TemporaryDirectory(prefix="bind-") as directory:
        require_local_bind(family=socket.AF_UNIX, address=os.path.join(directory, "s"))


@pytest.fixture(autouse=True)
def unhurried_plugin_checkout(request) -> Iterator[None]:
    """Let a plugin call wait for its database connection until the call's own deadline.

    Production refuses a checkout that takes over 250 ms (``transaction_busy``, or HTTP 503
    ``runtime_capacity``) and the caller retries. The limit is wall time: with every slot free, a
    slow first connection or a pause of the test worker uses it up, and a test about something
    else reports the refusal. Tests of the refusal itself keep the production limit with
    ``@pytest.mark.checkout_limit``. The slot count and the call's deadline are never changed.
    """
    if request.node.get_closest_marker("checkout_limit") is not None:
        yield
        return
    from app.db import plugin_connection_credits

    # Not the `monkeypatch` fixture: requested here, it would be undone last in every test.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(plugin_connection_credits, "CHECKOUT_SECONDS", 60.0)
        yield


@pytest.fixture
def expiring_streams(monkeypatch):
    """Google response streams run their budgets out when they stall (support/loop_clock.py).

    Budgets keep their production lengths: on a loaded machine a 20 ms budget also cut off
    the healthy reads around the stall and the test reported a timeout that never happened."""
    from raw_response_records import PausedBody

    monkeypatch.setattr(PausedBody, "expire_budgets", True)


@pytest.fixture
def frozen_now(monkeypatch):
    """The application's wall clock stands still at the test's start (support/clock.py)."""
    from datetime import UTC

    from support.clock import freeze_app_clock

    return freeze_app_clock(monkeypatch, datetime.now(UTC))


@pytest_asyncio.fixture
async def dashboard_dates(sessions, monkeypatch):
    """Production routes, boundary archive, SQL trace and a read-only snapshot."""
    from datetime import UTC, date, timedelta

    import httpx
    from derived_records import manual, sleep, snapshot, steps, store, summary
    from fastapi import FastAPI
    from sqlalchemy import event
    from support.workouts import exercise

    import app.api.dashboard as api
    import app.services.dashboard_views.dashboard as service
    from app.db.session import get_session
    from app.models.manual import ManualWorkout

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(9999, 12, 31, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(api, "datetime", Fixed)
    monkeypatch.setattr(service, "datetime", Fixed)
    start = datetime(1, 1, 1, tzinfo=UTC)
    await store(sessions, "steps", steps(start=start, count=120))
    await store(sessions, "steps", steps(start=start, count=240))
    await store(sessions, "sleep", sleep(start=start, end=start + timedelta(hours=1)))
    await store(
        sessions,
        "daily-resting-heart-rate",
        summary("daily-resting-heart-rate", day=date.min, beatsPerMinute=71),
    )
    await store(sessions, "exercise", exercise(start=start))
    await manual(sessions, 70)
    async with sessions.begin() as session:
        session.add(
            ManualWorkout(
                exercise_type="Yürüyüş", start_time=start, end_time=start + timedelta(hours=1)
            )
        )
    async with sessions() as session:
        before = await snapshot(session)

    application = FastAPI()
    application.include_router(api.router)

    async def override_session():
        async with sessions() as session:
            yield session

    application.dependency_overrides[get_session] = override_session
    statements = []

    def trace(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", trace)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(application), base_url="http://test"
    ) as client:
        yield client, statements
    event.remove(engine, "before_cursor_execute", trace)
    async with sessions() as session:
        assert await snapshot(session) == before
