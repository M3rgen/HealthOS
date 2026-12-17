"""Cutover controls for daily cache generations."""

from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest
from alembic import command
from derived_records import DAY, T0, steps, store, summary
from garmin_records import daily_summary
from sqlalchemy import insert, select, text, update

from app.apple.records import body_digest
from app.core.config import Settings
from app.core.providers import APPLE, GARMIN, apple_record_key
from app.models.apple import AppleRawRecord
from app.models.derived import DerivedDay
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import RestingHeartRate, SleepSession, Steps
from app.models.raw_seen import RawHealthDataSeen
from app.models.state import RawHealthData
from app.services.dashboard_views import selected_build_context
from app.services.interpretation import SelectedBuildContext, derived
from support.migration_chain import HEAD, PLUGIN_NO_REPLACE

OLD_METHODS = ("source-daily/12", "source-daily/13:0123456789abcdef")
NEW_METHODS = ("source-daily/14", "source-daily/15:0123456789abcdef")
ALL_METHODS = (*OLD_METHODS, *NEW_METHODS, "unrelated/1")
WRONG = {"steps": 999999}


def seed_generations(connection):
    connection.execute(
        insert(DerivedDay),
        [
            {
                "day": DAY,
                "timezone": "UTC",
                "method": method,
                "window_start": T0,
                "window_stop": T0 + timedelta(days=1),
                "civil_start": T0,
                "civil_stop": T0 + timedelta(days=1),
                "revision": 7,
                "built_revision": 7,
                "result": WRONG,
            }
            for method in ALL_METHODS
        ],
    )


def cache_revisions(engine):
    with engine.connect() as connection:
        rows = connection.execute(
            select(
                DerivedDay.method, DerivedDay.revision, DerivedDay.built_revision, DerivedDay.result
            )
        ).all()
    assert all(result == WRONG for _, _, _, result in rows)
    return {method: (revision, built) for method, revision, built, _ in rows}


def pending_entry(engine, *, add):
    pg = engine.dialect.name == "postgresql"
    with engine.begin() as connection:
        if not add:
            connection.exec_driver_sql("DELETE FROM derived_day_pending WHERE xact = 1")
            return
        if pg:
            connection.exec_driver_sql(
                "ALTER TABLE derived_day_pending DISABLE TRIGGER derived_day_pending_drain"
            )
        connection.execute(
            text(
                "INSERT INTO derived_day_pending (xact, day, timezone, method) "
                "VALUES (1, :day, 'UTC', :method)"
            ),
            {"day": DAY, "method": OLD_METHODS[1]},
        )
        if pg:
            connection.exec_driver_sql(
                "ALTER TABLE derived_day_pending ENABLE ALWAYS TRIGGER derived_day_pending_drain"
            )


def check_daily_migration(config, engine, catalog, check_catalog):
    command.upgrade(config, PLUGIN_NO_REPLACE)
    prior = catalog()
    check_catalog(prior, head=False)
    command.upgrade(config, HEAD)
    fresh = catalog()
    check_catalog(fresh, head=True)
    command.downgrade(config, PLUGIN_NO_REPLACE)
    assert catalog() == prior
    assert prior != fresh
    with engine.begin() as connection:
        seed_generations(connection)
    for operation, target, definitions in (
        (command.upgrade, HEAD, prior),
        (command.downgrade, PLUGIN_NO_REPLACE, fresh),
        (command.upgrade, HEAD, prior),
    ):
        before = cache_revisions(engine)
        pending_entry(engine, add=True)
        with pytest.raises(
            RuntimeError,
            match=r"^derived_day_pending holds 1 row\(s\); stop writers, investigate the drain, "
            r"and reconcile pending keys under maintenance before retrying\.$",
        ):
            operation(config, target)
        assert catalog() == definitions
        assert cache_revisions(engine) == before
        with engine.connect() as connection:
            current = PLUGIN_NO_REPLACE if target == HEAD else HEAD
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == current
            assert connection.scalar(text("SELECT count(*) FROM derived_day_pending")) == 1
        pending_entry(engine, add=False)
        operation(config, target)
        returning = NEW_METHODS if target == HEAD else OLD_METHODS
        assert cache_revisions(engine) == {
            method: (revision + (method in returning), built)
            for method, (revision, built) in before.items()
        }
        assert catalog() == (fresh if target == HEAD else prior)
        # Simulate this generation being rebuilt before leaving it again.
        with engine.begin() as connection:
            connection.execute(
                update(DerivedDay)
                .where(DerivedDay.method.in_(returning))
                .values(built_revision=DerivedDay.revision)
            )


def check_impossible_counters(config, engine):
    """0063's expiry leaves no returning day current whatever its stored counters say.

    A cache row damaged to ``built_revision = revision + 1`` (or ``+ 2``) must not become
    current after one transition (or after a second), and no row other than the returning
    generation's may move."""
    command.upgrade(config, PLUGIN_NO_REPLACE)
    gaps = (0, 1, 2)
    with engine.begin() as connection:
        connection.execute(
            insert(DerivedDay),
            [
                {
                    "day": DAY + timedelta(days=gap),
                    "timezone": "UTC",
                    "method": method,
                    "window_start": T0,
                    "window_stop": T0 + timedelta(days=1),
                    "civil_start": T0,
                    "civil_stop": T0 + timedelta(days=1),
                    "revision": 7,
                    "built_revision": 7 + gap,
                    "result": WRONG,
                }
                for method in ALL_METHODS
                for gap in gaps
            ],
        )

    def counters():
        with engine.connect() as connection:
            rows = connection.execute(
                select(
                    DerivedDay.method,
                    DerivedDay.day,
                    DerivedDay.revision,
                    DerivedDay.built_revision,
                )
            ).all()
        return {(method, day): (revision, built) for method, day, revision, built in rows}

    for operation, target in (
        (command.upgrade, HEAD),
        (command.downgrade, PLUGIN_NO_REPLACE),
        (command.upgrade, HEAD),
        (command.downgrade, PLUGIN_NO_REPLACE),
    ):
        before = counters()
        operation(config, target)
        after = counters()
        returning = NEW_METHODS if target == HEAD else OLD_METHODS
        for (method, day), (revision, built) in after.items():
            if method not in returning:
                assert (revision, built) == before[(method, day)], method
                continue
            assert built == before[(method, day)][1], method
            assert revision > built, (method, day, revision, built)
            assert revision > before[(method, day)][0], (method, day)
        # A sound row is expired by exactly one.
        sound = DAY
        for method in returning:
            if before[(method, sound)][0] == before[(method, sound)][1]:
                assert after[(method, sound)][0] == before[(method, sound)][0] + 1


CONTROL_DAY = DAY + timedelta(days=5)
RESTING = "daily-resting-heart-rate"


@dataclass(frozen=True)
class AppleInput:
    channel: str
    kind: str
    start: datetime
    stop: datetime
    identity: str = "synthetic-correction"
    stage: str = "core"

    def version(self, value):
        body = (
            {"value": str(value), "unit": "count"}
            if self.channel == "export"
            else {
                "point": {
                    "startDate": self.start.isoformat(),
                    "endDate": (self.stop if value > 0 else self.start).isoformat(),
                    "qty": abs(value),
                }
            }
        )
        return AppleRawRecord(
            channel=self.channel,
            kind=self.kind,
            type="HKQuantityTypeIdentifierStepCount" if self.channel == "export" else "sleep",
            key=self.identity,
            body=body,
            body_sha256=body_digest(body),
            first_seen_at=T0,
            start_time=self.start,
            end_time=self.stop if self.channel == "export" or value > 0 else self.start,
        )

    def normalized(self):
        namespaced = apple_record_key(self.channel, self.kind, self.identity)
        fields = dict(
            provider=APPLE,
            google_data_point_id=namespaced,
            start_time=self.start,
            end_time=self.stop,
        )
        if self.channel == "export":
            return Steps(**fields, count=0)
        return SleepSession(
            **fields,
            source_record_id=f"hae:synthetic:{self.stage}",
            # Whole seconds as an integer: a float bound to Numeric(14,3) sets FloatOperation.
            duration_seconds=(self.stop - self.start) // timedelta(seconds=1),
        )


async def prepare_cutover_inputs(sessions, stage, *, tail: int = -3):
    apple = (
        AppleInput("hae", "hae-metric", T0 - timedelta(hours=26), T0 - timedelta(hours=25))
        if stage
        else AppleInput("export", "quantity", T0 + timedelta(hours=8), T0 + timedelta(hours=9))
    )
    await store(sessions, "steps", steps("canonical", 120, T0 + timedelta(hours=10)))
    await store(
        sessions,
        RESTING,
        summary(RESTING, "first", beatsPerMinute=57),
        summary(RESTING, "second", beatsPerMinute=62),
    )
    async with sessions.begin() as writer:
        writer.add_all([apple.version(1), apple.version(2), apple.normalized()])
        if stage:
            # The group reaches across the initial lower edge. Its final stage has a
            # stored interval beyond the window but can be rejected by latest raw evidence.
            writer.add(
                SleepSession(
                    provider=APPLE,
                    google_data_point_id="synthetic-connecting-stage",
                    source_record_id="hae:synthetic:core",
                    start_time=T0 - timedelta(hours=24, minutes=30),
                    end_time=T0 + timedelta(hours=23),
                    duration_seconds=171000,
                )
            )
            tail_input = AppleInput(
                "hae",
                "hae-metric",
                T0 + timedelta(hours=23, minutes=30),
                T0 + timedelta(hours=25),
                "synthetic-tail",
            )
            writer.add_all([tail_input.normalized(), tail_input.version(tail)])
        garmin = GarminRawRecord(
            kind="daily-summaries",
            key=str(DAY),
            body=daily_summary(DAY),
            body_sha256="b" * 64,
            first_seen_at=T0,
        )
        writer.add(garmin)
        writer.add(
            RestingHeartRate(
                provider=GARMIN,
                google_data_point_id="synthetic-unbound",
                source_record_id=f"resting-heart-rate:{DAY}",
                timestamp=T0,
                bpm=59,
            )
        )
        await writer.flush()
        target = await writer.scalar(
            select(RawHealthData).where(RawHealthData.google_data_point_id.endswith("/first"))
        )
        assert target is not None
        return apple, garmin.id, target.id, target.last_seen_at + timedelta(days=1)


@dataclass(frozen=True)
class CutoverCache:
    contexts: tuple[SelectedBuildContext, ...]

    async def build(self, sessions):
        for context in self.contexts:
            for day in (DAY, CONTROL_DAY):
                await derived.build_range(sessions, day, day, "UTC", context=context)

    async def state(self, sessions):
        async with sessions() as session:
            return {
                (day, method): (revision, built)
                for day, method, revision, built in (
                    await session.execute(
                        select(
                            DerivedDay.day,
                            DerivedDay.method,
                            DerivedDay.revision,
                            DerivedDay.built_revision,
                        )
                    )
                )
                if method.startswith("source-daily/15:")
            }

    async def assert_expired(self, sessions, before):
        after = await self.state(sessions)
        assert before.keys() == after.keys()
        for key, (revision, built) in before.items():
            assert revision == built
            assert after[key] == (revision + (key[0] == DAY), built)
        await self.build(sessions)


async def fresh_document(sessions, context, day):
    async with sessions() as session:
        result = await context.build(session, day, "UTC")
        document = result.model_dump(mode="json", exclude_unset=True)
        document["_scoped_input_members"] = [
            [table, identifier, size, list(scopes)]
            for table, identifier, size, scopes in result.input_members
        ]
        return document


async def apple_versions(sessions, apple):
    async with sessions() as session:
        rows = await session.scalars(
            select(AppleRawRecord.id)
            .where(
                AppleRawRecord.channel == apple.channel,
                AppleRawRecord.kind == apple.kind,
                AppleRawRecord.key == apple.identity,
            )
            .order_by(AppleRawRecord.id)
        )
        return [str(identifier) for identifier in rows]


async def check_generation_isolation(sessions, stage):
    apple, garmin, google, later = await prepare_cutover_inputs(sessions, stage)
    cache = CutoverCache(
        tuple(
            selected_build_context(Settings(_env_file=None, healthos_sources=sources))
            for sources in ("google,apple,garmin", "google")
        )
    )
    first, second = cache.contexts
    assert first.selection_key != second.selection_key
    old_methods = (
        "source-daily/12",
        *(f"source-daily/13:{c.selection_key}" for c in cache.contexts),
    )
    async with sessions.begin() as session:
        for method in old_methods:
            session.add(
                DerivedDay(
                    day=DAY,
                    timezone="UTC",
                    method=method,
                    window_start=T0,
                    window_stop=T0 + timedelta(days=1),
                    civil_start=T0,
                    civil_stop=T0 + timedelta(days=1),
                    revision=1,
                    built_revision=1,
                    result=WRONG,
                )
            )
        await session.flush()
        for context in cache.contexts:
            cold = await derived.daily_cache_read(session, DAY, DAY, "UTC", context=context)
            assert cold.stale() and cold.method == f"source-daily/15:{context.selection_key}"
        canonical = await derived.rebuild_day(session, DAY, "UTC")
        assert canonical["result"]["method_version"] == "source-daily/14"
        assert canonical["result"] != WRONG
    await cache.build(sessions)
    before = await fresh_document(sessions, first, DAY)
    resting = before["selected"]["resting_bpm"]
    assert resting["value"] == 62
    assert resting["selected"]["provider"] == "GOOGLE"
    assert [
        row["value"]
        for row in before["streams"]
        if row["provider"] == GARMIN and row["metric"] == "resting_bpm"
    ] == [59.0]
    assert [(a["provider"], a["value"]) for a in resting["alternatives"]] == [("GARMIN", 59.0)]
    if stage:
        assert before["selected"]["sleep_seconds"]["value"] == 174600
    else:
        assert not any(
            row["provider"] == APPLE and row["metric"] == "steps" for row in before["streams"]
        )
        prior_versions = [
            identifier
            for table, identifier, _, scopes in before["_scoped_input_members"]
            if table == "apple_raw_records" and "apple.steps" in scopes
        ]
        assert prior_versions == [(await apple_versions(sessions, apple))[-1]]
    async with sessions() as session:
        for context in cache.contexts:
            warm = await derived.daily_cache_read(session, DAY, DAY, "UTC", context=context)
            assert not warm.stale()
            (item,) = [item async for item in warm.items(session)]
            assert item["result"]["selected"]["steps"]["value"] == 120
        for method in old_methods:
            old = await session.get(DerivedDay, (DAY, "UTC", method))
            assert (old.revision, old.built_revision, old.result) == (1, 1, WRONG)
    revisions = await cache.state(sessions)
    async with sessions() as writer:
        writer.add(apple.version(-1))
        await writer.flush()
        await writer.rollback()
    assert await cache.state(sessions) == revisions
    for new_input in (
        apple.version(-1),
        GarminDailyProjection(
            source_record_id=f"resting-heart-rate:{DAY}",
            normalized_key=None,
            raw_record_ids={"daily-summaries": garmin},
        ),
        RawHealthDataSeen(raw_id=google, last_seen_at=later),
    ):
        revisions = await cache.state(sessions)
        async with sessions.begin() as writer:
            writer.add(new_input)
        await cache.assert_expired(sessions, revisions)
    after = await fresh_document(sessions, first, DAY)
    resting = after["selected"]["resting_bpm"]
    assert resting["value"] == 57
    assert resting["selected"]["provider"] == "GOOGLE"
    assert not any(
        row["provider"] == GARMIN and row["metric"] == "resting_bpm" for row in after["streams"]
    )
    assert not any(a["provider"] == GARMIN for a in resting["alternatives"])
    if stage:
        assert after["selected"]["sleep_seconds"]["value"] == 171000
    else:
        assert not any(
            row["provider"] == APPLE and row["metric"] == "steps" for row in after["streams"]
        )
        current_versions = [
            identifier
            for table, identifier, _, scopes in after["_scoped_input_members"]
            if table == "apple_raw_records" and "apple.steps" in scopes
        ]
        assert current_versions == [(await apple_versions(sessions, apple))[-1]]
        assert current_versions != prior_versions
    return cache, apple


def _charged(document, identifiers):
    return [
        identifier
        for table, identifier, _, _ in document["_scoped_input_members"]
        if table == "apple_raw_records" and identifier in identifiers
    ]


async def check_sleep_widening_scope(sessions, case):
    apple, _, _, _ = await prepare_cutover_inputs(
        sessions, True, tail=3 if case == "valid-tail" else -3
    )
    if case == "night-version":
        night = AppleInput(
            "hae",
            "hae-metric",
            T0 - timedelta(hours=30),
            T0 - timedelta(hours=29),
            "synthetic-night",
            stage="night",
        )
        async with sessions.begin() as writer:
            writer.add_all([night.normalized(), night.version(1), night.version(2)])
    cache = CutoverCache(
        tuple(
            selected_build_context(Settings(_env_file=None, healthos_sources=sources))
            for sources in ("google,apple,garmin", "google")
        )
    )
    await cache.build(sessions)
    state = await cache.state(sessions)
    context = cache.contexts[0]
    before = await fresh_document(sessions, context, DAY)
    async with sessions.begin() as writer:
        if case == "normalized-quarantine":
            await writer.execute(
                update(SleepSession)
                .where(SleepSession.google_data_point_id == apple.normalized().google_data_point_id)
                .values(is_quarantined=True)
            )
        elif case == "night-version":
            writer.add(night.version(4))
        else:
            writer.add(apple.version(3))
    if case != "valid-tail":
        await cache.assert_expired(sessions, state)
    after = await fresh_document(sessions, context, DAY)
    if case == "normalized-quarantine":
        assert before["selected"]["sleep_seconds"]["value"] == 174600
        assert after["selected"]["sleep_seconds"]["value"] == 171000
    elif case == "night-version":
        # Both versions have the same size: the widened read proves itself by charging the
        # newest night version instead of the one it replaced.
        versions = await apple_versions(sessions, night)
        assert [_charged(before, versions), _charged(after, versions)] == [
            [versions[1]],
            [versions[2]],
        ]
    else:
        assert before == after


async def check_awake_only_group_widening(sessions, write):
    """The reader widens for a stage group that touches the reach edge before it asks whether
    the group measured sleep; an Awake-only group in the initial reach opens a wider read, so
    a write to the Core stage beyond it changes the day (unit C's widening vector)."""
    from support.daily_validity_sleep import MIDNIGHT, ingest, point, records

    core = MIDNIGHT - timedelta(days=2) + timedelta(hours=19)
    awake = MIDNIGHT - timedelta(days=1)
    await ingest(
        sessions,
        *records(
            [
                point(core, core + timedelta(hours=4, minutes=30), value="Core"),
                point(awake, MIDNIGHT, value="Awake"),
            ]
        ),
    )
    cache = CutoverCache(
        (selected_build_context(Settings(_env_file=None, healthos_sources="google,apple,garmin")),)
    )
    await cache.build(sessions)
    state = await cache.state(sessions)
    before = await fresh_document(sessions, cache.contexts[0], DAY)
    assert before["selected"]["sleep_seconds"]["value"] == 16200
    async with sessions.begin() as writer:
        stage = update(SleepSession).where(SleepSession.start_time == core)
        if write == "quarantine":
            await writer.execute(stage.values(is_quarantined=True))
        else:
            # An equal-end correction of the Core stage's start.
            await writer.execute(stage.values(start_time=core + timedelta(minutes=30)))
    await cache.assert_expired(sessions, state)
    after = await fresh_document(sessions, cache.contexts[0], DAY)
    assert after["selected"]["sleep_seconds"]["value"] == (None if write == "quarantine" else 14400)
