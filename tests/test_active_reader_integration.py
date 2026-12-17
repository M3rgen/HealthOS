"""Exercise published SDK source readers through the actual dashboard, devices and Umay reads."""

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from history_cache_archive import counted_reads, stable_history_snapshot, step_packet_gate
from identity_records import HEART, STEPS, heart, steps, store
from sqlalchemy import func, select, text
from support.archive_evidence import opaque_label
from support.postgres_reads import read_statements
from test_garmin_normalize import DAY, archive_day, normalize_window
from test_plugin_precedence import SOURCE, relayed_policy
from test_plugin_registry import LABEL, builder

from app.api import dashboard, devices
from app.core.config import Settings
from app.core.plugin_types import (
    ArchiveBounds,
    CandidateKey,
    DailyRead,
    DailyValue,
    DeviceCandidate,
    HeartRead,
    LegacySourceBinding,
    SourceAvailability,
)
from app.db.session import get_session
from app.google_health.data_types import REGISTRY
from app.models.health import Steps
from app.models.identity_tables import RawSourceSighting
from app.services.dashboard_views.active_readers import (
    ActiveReaderHost,
    ReadSnapshotMiddleware,
    _ReadBudget,
    current_readers,
)
from app.services.dashboard_views.plugin_devices import match_relayed_devices
from app.services.operations.plugin_registry import PluginRegistry
from app.services.synchronization.plugin_runtime import PluginRuntime, PluginRuntimeError
from app.services.umay.codex_health import read_health
from tests.test_plugin_composition import serving_sessions as serving_sessions

OWNER = "example.daily"
DEADLINE_CONTROL = re.compile(r"SET LOCAL (?:statement|lock)_timeout = (\d+)")
BINDING = LegacySourceBinding(OWNER, "DIRECT", "direct:", SOURCE)
START = datetime.combine(DAY, datetime.min.time(), UTC)
WATCH = {"platform": SOURCE, "device": {"displayName": "Test Watch", "formFactor": "WATCH"}}


def publish(registry, sessions):
    """A normalized-only SDK reader, with a Google-relay preference for the same watch."""

    async def daily(call, window):
        async with sessions() as session:
            rows = (
                await session.execute(
                    select(Steps.start_time, Steps.count).where(
                        Steps.provider == BINDING.provider,
                        Steps.start_time >= window.start,
                        Steps.start_time < window.stop,
                    )
                )
            ).all()
        return [
            DailyRead(
                {
                    row.start_time.date(): {"steps": DailyValue(float(row.count), SOURCE, "DIRECT")}
                    for row in rows
                }
            )
        ]

    async def bounds(call, window):
        async with sessions() as session:
            first, last = (
                await session.execute(
                    select(func.min(Steps.start_time), func.max(Steps.start_time)).where(
                        Steps.provider == BINDING.provider, Steps.start_time < window.stop
                    )
                )
            ).one()
        return ArchiveBounds(first.date() if first else None, last.date() if last else None)

    async def samples(call, window):
        return HeartRead(
            [
                (START + timedelta(seconds=12), 200.0, SOURCE),
                (START + timedelta(minutes=3), 80.0, SOURCE),
            ],
            SOURCE,
        )

    async def workouts(call, window):
        return [
            dict(
                id="direct-walk",
                exercise_type="WALKING",
                start_time=START + timedelta(hours=17, minutes=10),
                end_time=START + timedelta(hours=17, minutes=30),
                duration_seconds=1200,
                distance_meters=None,
                calories_kcal=None,
                provider="DIRECT",
                source_code=SOURCE,
            )
        ]

    async def devices(call, window):
        return [
            DeviceCandidate(
                CandidateKey(SOURCE, "DIRECT", "direct-watch"),
                "Test Watch",
                form_factor="watch",
                last_data=START + timedelta(days=1),
                record_counts={"steps": 1},
            )
        ]

    async def status(call, window):
        return SourceAvailability(SOURCE, "DIRECT", True, ArchiveBounds(DAY, DAY))

    pending = builder(["sources"], legacy_bindings={"direct": BINDING})
    pending.context.readers.add(
        "archive",
        source_code=SOURCE,
        label=LABEL,
        legacy_alias="direct",
        daily=daily,
        heart_rate=samples,
        workouts=workouts,
        archive_bounds=bounds,
        devices=devices,
        duplicate_policy=relayed_policy,
        availability=status,
        merge_devices=partial(
            match_relayed_devices, source=SOURCE, direct="DIRECT", relay="GOOGLE"
        ),
    )
    registry.publish(pending.seal())


@pytest.fixture
def unhurried_read_budget(monkeypatch):
    """Open each reader budget at the runtime's callback budget instead of the 1 s cap.

    For tests that check what readers return, not how long they may take: one budget can
    span several reads and their DB work, which a loaded CI host can stall past a second.
    A runtime budget below one second and a health read's own deadline still apply.
    """
    capped = _ReadBudget.deadline

    def deadline(budget):
        if budget.end is None:
            budget.end = asyncio.get_running_loop().time() + (budget.callback_seconds or 1.0)
        return capped(budget)

    monkeypatch.setattr(_ReadBudget, "deadline", deadline)


@pytest.fixture
async def reads(sessions, monkeypatch):
    app = FastAPI()
    registry = PluginRegistry()
    app.state.plugin_readers = ActiveReaderHost(
        PluginRuntime(registry.snapshot), lambda owner: SimpleNamespace()
    )
    app.state.settings = Settings(
        _env_file=None,
        app_env="test",
        healthos_sources="none",
        source_precedence_health=f"{SOURCE},GARMIN",
        source_precedence_activity=f"GARMIN,{SOURCE}",
    )
    monkeypatch.setattr(
        "app.services.identities.source_precedence.get_settings", lambda: app.state.settings
    )
    app.state.runtime = SimpleNamespace()
    app.add_middleware(ReadSnapshotMiddleware)
    app.include_router(dashboard.router)
    app.include_router(devices.router)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return (START + timedelta(hours=23)).astimezone(tz)

    monkeypatch.setattr(dashboard, "datetime", Frozen)

    async def db_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = db_session

    @app.get("/umay/{action}")
    async def umay(action: str):
        query = {"action": action}
        if action == "daily":
            query.update(start_date=DAY.isoformat(), end_date=DAY.isoformat())
        return await read_health(sessions, query, settings=app.state.settings)

    @app.get("/withdraw")
    async def withdraw():
        before = current_readers()
        registry.withdraw(OWNER)
        assert before is current_readers()
        return list(before.aliases)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://localhost"
    ) as client:
        yield registry, client, app


async def seed_direct(sessions):
    async with sessions.begin() as session:
        session.add(
            Steps(
                google_data_point_id="direct:steps",
                source_record_id="steps",
                provider="DIRECT",
                start_time=START,
                end_time=START + timedelta(minutes=1),
                count=777,
            )
        )


@pytest.mark.parametrize("garmin", [False, True])
async def test_published_reader_in_host_resolvers(reads, sessions, garmin):
    registry, client, app = reads
    host = app.state.plugin_readers
    await seed_direct(sessions)
    await store(sessions, STEPS, steps(123, START, source=WATCH))
    await store(sessions, HEART, heart(60, START) | {"dataSource": WATCH})
    await store(
        sessions,
        REGISTRY["exercise"],
        {
            "dataSource": WATCH,
            "exercise": {
                "interval": {"startTime": f"{DAY}T17:10:00Z", "endTime": f"{DAY}T17:30:00Z"},
                "exerciseType": "WALKING",
            },
        },
    )
    if garmin:
        await archive_day(sessions)
        async with sessions.begin() as session:
            await normalize_window(session, DAY, DAY)
    path = f"/api/dashboard?end_date={DAY}&days=1"
    original = (await client.get(path)).content
    assert not host.snapshot().aliases
    publish(registry, sessions)
    snapshot = host.snapshot()
    assert snapshot.aliases == {"direct"}
    card = (await client.get(path)).json()
    day = card["days"][0]
    sources = day["sources"]["steps"]
    assert sources["source"] == SOURCE
    assert day["steps"] == 123
    assert any(
        item["source"] == SOURCE and item["value"] == 777 for item in sources["alternatives"]
    )
    # Google owns minute zero, the direct reader fills minute three. With Garmin,
    # its minute one also survives. The in-minute direct duplicate never enters the mean.
    assert card["charts"]["heart_rate"][0] == 70.0
    assert (await client.get("/umay/daily")).json()["charts"] == card["charts"]
    rows = (await client.get(f"/api/dashboard/workouts?month={DAY}")).json()
    by_provider = {row["provider"]: row for row in rows}
    holder = by_provider["GARMIN" if garmin else "GOOGLE"]
    assert by_provider["DIRECT"]["group"] == holder["id"]
    assert {item["provider"] for item in holder["alternatives"]} == (
        {"DIRECT", "GOOGLE"} if garmin else {"DIRECT"}
    )
    report = (await client.get("/api/devices")).json()
    watch = next(d for d in report["devices"] if d["name"] == "Test Watch")
    assert watch["providers"] == ["GOOGLE", "DIRECT"]
    assert watch["model"] is None and watch["reports"][-1]["record_counts"] == {"steps": 1}
    umay = (await client.get("/umay/devices")).json()["devices"]
    async with sessions() as session:
        # Round 8: the key is applied to the full fingerprint; the dashboard shows 12 characters.
        stored = await session.scalars(select(RawSourceSighting.fingerprint).distinct())
        full = {value[:12]: value for value in stored}

    def expected(row):
        # Independently computed: a source-chain row's fingerprints are 12 hex of the keyed
        # label of the dashboard values (finding 7); every other row and field, nested reports
        # included, is the dashboard's.
        def keyed(value):
            fingerprint = "fingerprint:" + full[value]
            label = opaque_label("device", fingerprint, settings=app.state.settings)
            return label.removeprefix("device-")[:12]

        if row["fingerprints"]:
            prints = sorted(keyed(value) for value in row["fingerprints"])
            # Round 7: the id is the smallest keyed fingerprint (chosen among keyed members).
            row = row | {"id": prints[0], "fingerprints": prints}
        if "reports" in row:
            row = row | {"reports": [expected(report) for report in row["reports"]]}
        return row

    assert umay == [expected(row) for row in report["devices"]]
    assert any(row["fingerprints"] for row in report["devices"])
    assert any(
        report_row["fingerprints"]
        for row in report["devices"]
        for report_row in row.get("reports", ())
    ), "the merged device must hold a nested source-chain copy"
    assert (await client.get("/withdraw")).json() == ["direct"]
    assert (await client.get(path)).content == original
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        from app.core.plugin_types import ReadWindow

        await snapshot.plugins.status(ReadWindow(START, START + timedelta(days=1)))


@pytest.mark.parametrize("relayed", [False, True])
async def test_google_pairing_requires_a_core_device_before_plugin_merge(
    reads, sessions, monkeypatch, relayed
):
    registry, client, app = reads
    paired = {"name": "Test Watch", "device_type": "WATCH", "last_sync_time": START.isoformat()}

    async def google_devices():
        return [paired]

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return START.astimezone(tz)

    monkeypatch.setattr("app.services.dashboard_views.devices.datetime", Frozen)
    app.state.settings.healthos_sources = ["google"]
    app.state.runtime.discovery = SimpleNamespace(devices=google_devices)
    if relayed:
        await store(sessions, STEPS, steps(123, START, source=WATCH))
    before = await client.get("/api/devices")
    assert before.status_code == 200
    publish(registry, sessions)
    response = await client.get("/api/devices")
    assert response.status_code == 200
    report = response.json()
    (watch,) = report["devices"]
    assert watch["name"] == paired["name"]
    if relayed:
        assert watch["providers"] == ["GOOGLE", "DIRECT"]
        assert watch["google_last_sync"] == paired["last_sync_time"]
        assert watch["reports"][0]["google_device_type"] == paired["device_type"]
        assert "google_last_sync" not in watch["reports"][1]
        assert report["google_unmatched"] == []
    else:
        assert watch["providers"] == ["DIRECT"] and "google_last_sync" not in watch
        assert report["google_unmatched"] == [paired]
    registry.withdraw(OWNER)
    assert (await client.get("/api/devices")).content == before.content


@asynccontextmanager
async def request_snapshot(app, stable, monkeypatch):
    # Use a fresh serving session for each request. Import the same PostgreSQL snapshot
    # before measuring, so unrelated writers on the cluster cannot force a cold cache.
    snapshot = stable.kw.get("info", {}).get("history_snapshot")
    if snapshot is None:
        yield
        return
    async with stable() as db:
        await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        await db.execute(text(f"SET TRANSACTION SNAPSHOT '{snapshot}'"))

        async def scoped_session():
            yield db

        with monkeypatch.context() as patch:
            patch.setitem(app.dependency_overrides, get_session, scoped_session)
            yield


async def test_history_budget_and_generation_after_readers_change(reads, sessions, monkeypatch):
    registry, client, app = reads
    await seed_direct(sessions)
    path = "/api/dashboard/history?metric=steps"

    async def measured(cold, hot, expected):
        async with stable_history_snapshot(sessions) as stable:
            for count in (cold, hot):
                async with request_snapshot(app, stable, monkeypatch):
                    with counted_reads(sessions, monkeypatch) as (sql, _):
                        page = (await client.get(path)).json()
                assert page["earliest_date"] == (DAY.isoformat() if expected else None)
                assert page["days"][0]["value"] == expected
                assert len(read_statements(sql)) == count, sql
                assert all(
                    "plugin_records" not in statement
                    and "SELECT raw_health_data.raw_json" not in statement
                    for statement in sql
                )

    # Plus, on PostgreSQL, the Google step read asking the unfilled hour packets first.
    gate = step_packet_gate(sessions)
    await measured(7 + gate, 4 + gate, None)
    publish(registry, sessions)
    await measured(9 + gate, 5 + gate, 777)
    # No DB write: the activation change alone must fence a previously cached bound.
    registry.withdraw(OWNER)
    publish(registry, sessions)
    await measured(9 + gate, 5 + gate, 777)


async def test_installed_read_budget_includes_durable_release_checks(
    serving_sessions, tmp_path, monkeypatch
):
    from app.db import session as db_sessions
    from scripts.plugin_migration_worker import unseal_directories
    from tests.test_plugin_composition import SOURCE as RECEIVER
    from tests.test_plugin_composition import UI_TOKEN, application, prepare

    app = application(monkeypatch, serving_sessions, tmp_path, ui=UI_TOKEN)
    monkeypatch.setattr(db_sessions, "SessionLocal", serving_sessions)
    host = app.state.runtime.plugins
    # This synthetic reader has one known archive day. Both callbacks exercise the real
    # host projection reader. The general history budget above also covers multi-day bounds.
    source = (
        RECEIVER
        + """
    from app.core.plugin_sdk import ArchiveBounds, ReadWindow
    from datetime import timedelta
    async def daily(call, window):
        return await call.archive.daily("steps", window=window)
    async def bounds(call, window):
        yesterday = ReadWindow(window.stop - timedelta(days=1), window.stop, window.timezone)
        found = await call.archive.query("steps", window=yesterday, limit=1)
        day = yesterday.start.date() if found else None
        return ArchiveBounds(day, day)
    ctx.readers.add("daily-steps", source_code=ctx.plugin_id, label={"en": "Steps", "tr": "Adım"},
                    archive_bounds=bounds, daily=daily)
"""
    )
    await prepare(
        app,
        tmp_path,
        "https://sensor.example/webhooks/example-daily",
        source=source,
        additional_extensions=("sources",),
    )
    headers = {"Authorization": f"Bearer {UI_TOKEN}"}
    try:
        await host.boot()
        assert OWNER in host.registry.snapshot()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://localhost", headers=headers
        ) as client:
            async with stable_history_snapshot(serving_sessions) as stable:
                # A worker's bounds are freshly read for each request. Retain the cold
                # bounds/daily query budget while counting both reader admissions on hits.
                for _ in range(2):
                    async with request_snapshot(app, stable, monkeypatch):
                        with counted_reads(serving_sessions, monkeypatch) as (sql, rows):
                            response = await client.get("/api/dashboard/history?metric=steps")
                    assert response.status_code == 200, response.text
                    reads = read_statements(sql)
                    # PostgreSQL bounds each SDK read by the readers' shared second.
                    deadlines = [
                        int(limit[1])
                        for q in reads
                        if (limit := DEADLINE_CONTROL.fullmatch(q.strip()))
                    ]
                    assert len(deadlines) in (0, 4), reads
                    assert all(0 < limit <= 1000 for limit in deadlines), reads
                    reads = [q for q in reads if not DEADLINE_CONTROL.fullmatch(q.strip())]
                    admission = [q for q in reads if "JOIN plugin_versions" in q]
                    projection = [q for q in reads if "FROM plugin_projection_outputs" in q]
                    assert len(admission) == 2, reads
                    assert len(projection) == 2, reads
                    # Plus, on PostgreSQL, the Google step read asking the unfilled hour
                    # packets first: one statement streaming the gate's refusal row.
                    gate = step_packet_gate(serving_sessions)
                    assert len(reads) - len(admission) - len(projection) == 5 + gate, reads
                    # Empty projection means the identity-constrained evidence reader streams
                    # no raw body even on a cold request.
                    assert sum(rows) == gate
                    assert not any("SELECT raw_health_data.raw_json" in q for q in reads)
    finally:
        await host.shutdown()
        unseal_directories(tmp_path / "code")


async def test_source_inventory_uses_full_archive_and_survives_callback_failure(
    serving_sessions, sessions, tmp_path, monkeypatch
):
    from app.models.plugins import InstalledPlugin
    from scripts.plugin_migration_worker import unseal_directories
    from tests.test_plugin_composition import SOURCE as RECEIVER
    from tests.test_plugin_composition import UI_TOKEN, application, prepare

    app = application(monkeypatch, serving_sessions, tmp_path, ui=UI_TOKEN)
    host = app.state.runtime.plugins
    source = (
        RECEIVER
        + """
    from datetime import UTC, datetime
    from app.core.plugin_sdk import ArchiveBounds, CandidateKey, DeviceCandidate, SourceAvailability
    observed = datetime(2001, 1, 1, tzinfo=UTC)
    checks = 0
    async def inventory(call, window):
        if window.start <= observed < window.stop:
            key = CandidateKey(ctx.plugin_id, "PLUGIN:" + ctx.plugin_id, "retired")
            return [DeviceCandidate(key, "Retired", first_import=observed, last_import=observed,
                                    last_data=observed, channels=("file",),
                                    record_counts={"steps": 3})]
        return []
    async def status(call, window):
        nonlocal checks
        checks += 1
        if checks > 1:
            raise RuntimeError("private-plugin-exception")
        available = window.start <= observed < window.stop
        return SourceAvailability(ctx.plugin_id, "PLUGIN:" + ctx.plugin_id, available,
                                  ArchiveBounds(observed.date(), observed.date()),
                                  None if available else "empty")
    ctx.readers.add("older-watch", source_code=ctx.plugin_id, label={"en":"Watch","tr":"Saat"},
                    availability=status, devices=inventory)
"""
    )
    await prepare(
        app,
        tmp_path,
        "https://sensor.example/webhooks/example-daily",
        source=source,
        additional_extensions=("sources",),
    )
    try:
        await host.boot()
        # The durable inventory can contain an independent active release. Its status reader
        # succeeds while the sealed fixture above raises. Only the latter result is omitted.
        other = "zeta.healthy"
        async with sessions.begin() as db:
            db.add(
                InstalledPlugin(
                    id=other,
                    enabled=True,
                    state="active",
                    current_version="1.0.0",
                    registry_identity="https://example.org/index",
                    generation=1,
                )
            )
        delegated = host.management.source_status

        async def availability(owner):
            return "ok" if owner == other else await delegated(owner)

        monkeypatch.setattr(host.management, "source_status", availability)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {UI_TOKEN}"},
        ) as client:
            initial = await client.get("/api/plugins")
            assert initial.status_code == 200, initial.text
            assert [p["source_status"] for p in initial.json()["plugins"]] == ["ok", "ok"]
            status = await client.get(f"/api/plugins/{OWNER}/receiver-status")
            assert status.status_code == 200, status.text
            (archived,) = status.json()["sources"]
            assert archived["last_data"].startswith("2001-01-01")
            assert archived["record_counts"] == {"steps": 3} and archived["channels"] == ["file"]
            failed = await client.get("/api/plugins")
            assert failed.status_code == 200 and "private-plugin-exception" not in failed.text
            broken, healthy = failed.json()["plugins"]
            assert (
                broken["id"] == OWNER
                and broken["state"] == "active"
                and "source_status" not in broken
            )
            assert healthy["id"] == other and healthy["source_status"] == "ok"
    finally:
        await host.shutdown()
        unseal_directories(tmp_path / "code")
