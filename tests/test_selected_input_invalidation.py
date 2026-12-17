"""Fresh v13 builds determine which selected keys must expire after a write."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from apple_norm_records import hae_metric, quantity, stamp
from apple_norm_records import sleep as stage
from derived_records import manual, sleep, steps, store, summary
from garmin_records import daily_summary, store_page
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from support.selection_oracle import KeyedOracle
from test_apple_readers import ingest
from test_apple_sleep_revisions import _deliver, _summary

from app.apple.records import body_digest
from app.core.config import Settings
from app.core.providers import APPLE, DEMO, GARMIN, apple_record_key
from app.models.apple import AppleRawRecord
from app.models.derived import DerivedDay
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import (
    HeartRateVariability,
    OxygenSaturation,
    RestingHeartRate,
    SleepSession,
    Steps,
)
from app.models.raw_seen import RawHealthDataSeen
from app.models.state import RawHealthData
from app.services.archive import record_flag
from app.services.dashboard_views import selected_build_context
from app.services.dashboard_views.sleep_sessions import SleepChoiceQuery, choose_main_sleep
from app.services.interpretation import SelectedBuildContext, derived
from app.services.interpretation.interpretation_inputs import BudgetError
from app.services.providers import apple_archive
from app.services.readers import DailyInputBudget, daily_window
from app.services.umay.codex_health import read_health

MICROSECOND = timedelta(microseconds=1)
ZONES = ("Europe/Paris", "Australia/Lord_Howe", "Europe/Paris")
DST_DAYS = (date(2026, 3, 29), date(2026, 10, 4), date(2026, 10, 25))
RESTING = "daily-resting-heart-rate"
GOOGLE_METRICS = (
    "steps",
    "sleep",
    RESTING,
    "daily-heart-rate-variability",
    "daily-oxygen-saturation",
)
DIRECT_MODELS = {
    "steps": Steps,
    "sleep": SleepSession,
    "resting-heart-rate": RestingHeartRate,
    "hrv": HeartRateVariability,
    "spo2": OxygenSaturation,
}
GARMIN_INPUTS = {
    "steps": {"steps": {"totalSteps": 92}},
    "sleep": {"sleep": {"sleepTimeSeconds": 7200}, "sleep-summaries": {"sleepTimeSeconds": 6900}},
    "resting-heart-rate": {
        "daily-summaries": {"heartRate": {"restingValue": 59}},
        "heart-rate": {"restingHeartRate": 58},
    },
    "hrv": {"hrv-summaries": {"lastNightAvg": 37}, "hrv": {"hrvSummary": {"lastNightAvg": 38}}},
    "spo2": {"spo2": {"averageSpO2": 94}},
}


@dataclass(frozen=True)
class FreshDays:
    sessions: async_sessionmaker
    context: SelectedBuildContext
    keys: tuple[tuple[date, str], ...]

    async def state(self):
        async with self.sessions() as session:
            return {
                (day, zone): await self.context.build(session, day, zone) for day, zone in self.keys
            }

    async def check(self, before, *, expect_change=True, exact=False):
        after = await self.state()
        changed = {key for key, result in after.items() if result != before[key]}
        async with self.sessions() as session:
            rows = (
                await session.scalars(select(DerivedDay).where(DerivedDay.method.in_(self.methods)))
            ).all()
            dirty = {
                (row.day, row.timezone, row.method)
                for row in rows
                if row.revision != row.built_revision
            }
        assert not expect_change or changed
        expected = {(day, zone, method) for day, zone in changed for method in self.methods}
        assert expected <= dirty
        if exact:
            assert dirty == expected
        async with self.sessions.begin() as writer:
            await writer.execute(update(DerivedDay).values(built_revision=DerivedDay.revision))
        return after

    @property
    def methods(self):
        return f"source-daily/15:{self.context.selection_key}", "source-daily/15:alternate"


async def _oracle(sessions, day, zones, sources):
    context = selected_build_context(Settings(_env_file=None, healthos_sources=sources))
    first, last = day - timedelta(days=1), day + timedelta(days=1)
    oracle = FreshDays(
        sessions,
        context,
        tuple((first + timedelta(days=i), zone) for i in range(3) for zone in zones),
    )
    async with sessions.begin() as session:
        for zone in zones:
            await derived.register_range(session, first, last, zone, context=context)
        rows = (await session.scalars(select(DerivedDay))).all()
        session.add_all(
            DerivedDay(
                day=row.day,
                timezone=row.timezone,
                method=oracle.methods[1],
                window_start=row.window_start,
                window_stop=row.window_stop,
                civil_start=row.civil_start,
                civil_stop=row.civil_stop,
            )
            for row in rows
        )
        await session.flush()
        await session.execute(update(DerivedDay).values(built_revision=DerivedDay.revision))
    return oracle


APPLE_QUANTITIES = (
    "StepCount",
    "RestingHeartRate",
    "HeartRateVariabilitySDNN",
    "OxygenSaturation",
)


def _apple_quantity(metric, moment, offset):
    if metric == "StepCount":
        return (
            quantity(metric, 77 + offset, "count", moment),
            Steps,
            {
                "start_time": moment,
                "end_time": moment,
                "count": 77,
                "is_quarantined": True,
            },
        )
    if metric == "RestingHeartRate":
        return (
            quantity(metric, 56 + offset, "count/min", moment),
            RestingHeartRate,
            {
                "timestamp": moment,
                "bpm": 60,
                "is_quarantined": True,
            },
        )
    if metric == "HeartRateVariabilitySDNN":
        return (
            quantity(metric, 34 + offset, "ms", moment),
            HeartRateVariability,
            {
                "timestamp": moment,
                "metrics": {"sdnn_ms": 37},
            },
        )
    return (
        quantity(metric, f"0.9{5 + offset}", "%", moment),
        OxygenSaturation,
        {
            "timestamp": moment,
            "spo2": 95,
        },
    )


async def check_apple_boundaries(sessions, day, zone, metric):
    window = daily_window(day, 1, ZoneInfo(zone))
    oracle = await _oracle(sessions, day, (zone, "America/St_Johns"), "apple")
    before = await oracle.state()
    stamps = (window.start - MICROSECOND, window.start, window.stop - MICROSECOND, window.stop)
    for index, moment in enumerate(stamps):
        # Projection SQL retains microseconds. Export fixtures have second precision.
        record, model, fields = _apple_quantity(metric, moment, index)
        key = apple_record_key(record.channel, record.kind, record.key)
        async with sessions.begin() as session:
            session.add(model(provider=APPLE, google_data_point_id=key, **fields))
        before = await oracle.check(before)
        async with sessions.begin() as session:
            await apple_archive.write_records(session, [record])
        before = await oracle.check(before)


async def check_apple_sleep_reach(sessions):
    day = DST_DAYS[-1]
    zone = "Europe/Paris"
    window = daily_window(day, 1, ZoneInfo(zone))
    oracle = await _oracle(sessions, day, (zone, "UTC"), "apple")
    lower, upper = window.start - timedelta(days=1), window.stop + timedelta(hours=1)
    before = await oracle.state()
    for edge in (
        lower - MICROSECOND,
        lower,
        lower + MICROSECOND,
        window.start,
        window.stop,
        upper - MICROSECOND,
        upper,
    ):
        async with sessions.begin() as session:
            session.add(
                SleepSession(
                    provider=APPLE,
                    google_data_point_id=f"synthetic-stage-{edge.isoformat()}",
                    source_record_id="export:synthetic:core",
                    start_time=edge,
                    end_time=edge,
                    duration_seconds=0,
                    is_quarantined=True,
                )
            )
        before = await oracle.check(before, expect_change=False)
    # A previous-day fragment counts even with no session selected for the target day.
    await ingest(
        sessions,
        stage("AsleepCore", window.start - timedelta(hours=20), window.start - timedelta(hours=18)),
    )
    before = await oracle.check(before)
    # A long measured group starts close to the lower edge and ends on the target day.
    await ingest(
        sessions,
        stage("AsleepREM", lower + timedelta(minutes=10), window.start + timedelta(hours=2)),
    )
    before = await oracle.check(before)
    assert before[day, zone].selected["sleep_seconds"].value is not None
    # The expanded attempt charges any candidate in its range, including another device.
    await ingest(
        sessions,
        stage(
            "AsleepCore",
            lower - timedelta(hours=4),
            lower - timedelta(hours=2),
            source="Synthetic other",
        ),
    )
    after = await oracle.check(before)
    assert after[day, zone].input_rows > before[day, zone].input_rows


async def check_apple_daily_step_margin(sessions):
    day = DST_DAYS[0]
    zone = "Europe/Paris"
    window = daily_window(day, 1, ZoneInfo(zone))
    oracle = await _oracle(sessions, day, (zone, "UTC"), "apple")
    before = await oracle.state()
    for offset, moment in enumerate(
        (
            window.start - timedelta(days=2) - MICROSECOND,
            window.start - timedelta(days=2),
            window.stop + timedelta(days=2) - MICROSECOND,
            window.stop + timedelta(days=2),
        )
    ):
        record = hae_metric(
            "step_count", "count", {"date": stamp(moment), "qty": 55 + offset}, aggregation="daily"
        )
        key = apple_record_key(record.channel, record.kind, record.key)
        async with sessions.begin() as session:
            await apple_archive.write_records(session, [record])
        before = await oracle.check(before, expect_change=False)
        async with sessions.begin() as session:
            session.add(
                Steps(
                    provider=APPLE,
                    google_data_point_id=key,
                    start_time=moment,
                    end_time=moment,
                    count=55,
                    is_quarantined=True,
                )
            )
        before = await oracle.check(before, expect_change=False)


def _direct_fields(kind, start, end):
    return {
        "steps": dict(start_time=start, end_time=end, count=80),
        "sleep": dict(start_time=start, end_time=end, duration_seconds=3600),
        "resting-heart-rate": dict(timestamp=end, bpm=59),
        "hrv": dict(timestamp=end, rmssd=36),
        "spo2": dict(timestamp=end, spo2=94),
    }[kind]


async def check_direct_boundaries(sessions, provider, kind):
    day = DST_DAYS[1]
    zone = "Australia/Lord_Howe"
    window = daily_window(day, 1, ZoneInfo(zone))
    oracle = await _oracle(sessions, day, (zone, "UTC"), "garmin")
    before = await oracle.state()
    model = DIRECT_MODELS[kind]
    source_id = f"{kind}:{day}"
    gid = f"synthetic-{provider}-{kind}"
    unique_daily = provider == GARMIN and kind != "sleep"
    for i, end in enumerate(
        (window.start - MICROSECOND, window.start, window.stop - MICROSECOND, window.stop)
    ):
        fields = _direct_fields(kind, end - timedelta(hours=1), end)
        async with sessions.begin() as session:
            session.add(
                model(
                    provider=provider,
                    google_data_point_id=f"{gid}-{i}",
                    source_record_id=source_id,
                    is_quarantined=unique_daily and i != 1,
                    **fields,
                )
            )
        before = await oracle.check(before)
        if unique_daily:
            # All four boundary rows still enter the daily input ledger.
            assert before[day, zone].input_rows == i + 1
    original = model.google_data_point_id == f"{gid}-1"
    async with sessions.begin() as session:
        await session.execute(update(model).where(original).values(is_quarantined=True))
    before = await oracle.check(before, expect_change=False)
    if provider == GARMIN:
        before = await _garmin_input_writes(oracle, before, day, kind, source_id)
    async with sessions.begin() as session:
        await session.execute(delete(model).where(original))
    await oracle.check(before)


async def _garmin_input_writes(oracle, before, day, kind, source_id):
    inputs = {}
    for raw_kind, body in GARMIN_INPUTS[kind].items():
        async with oracle.sessions.begin() as session:
            raw = GarminRawRecord(
                kind=raw_kind,
                key=str(day),
                body=body,
                body_sha256="b" * 64,
                first_seen_at=datetime.combine(day, time.min, UTC),
            )
            session.add(raw)
            await session.flush()
            inputs[raw_kind] = raw.id
        before = await oracle.check(before)
    # This outcome reads every candidate sharing the source key, including older,
    # quarantined normalized rows and their wake days.
    for raw_ids in (inputs, {}):
        async with oracle.sessions.begin() as session:
            session.add(
                GarminDailyProjection(
                    source_record_id=source_id, normalized_key=None, raw_record_ids=raw_ids
                )
            )
        before = await oracle.check(before, expect_change=not raw_ids)
    return before


async def check_late_garmin_published_input(sessions, publication=42, raw_id=42):
    day = DST_DAYS[-1]
    midnight = datetime.combine(day, time.min, UTC)
    source = f"resting-heart-rate:{day}"
    oracle = await _oracle(sessions, day, ("UTC", "Europe/Paris"), "garmin")
    before = await oracle.state()
    async with sessions.begin() as writer:
        writer.add(
            RestingHeartRate(
                provider=GARMIN,
                google_data_point_id="synthetic-held-published",
                source_record_id=source,
                timestamp=midnight,
                bpm=60,
                is_quarantined=True,
            )
        )
    before = await oracle.check(before)
    async with sessions.begin() as writer:
        writer.add(
            GarminDailyProjection(
                source_record_id=source,
                normalized_key=None,
                raw_record_ids={"daily-summaries": publication},
            )
        )
    before = await oracle.check(before, expect_change=False)
    async with sessions.begin() as writer:
        writer.add(
            GarminRawRecord(
                id=raw_id,
                kind="daily-summaries",
                key=str(day),
                body=daily_summary(day),
                body_sha256="b" * 64,
                first_seen_at=midnight,
            )
        )
    valid = type(publication) is int and publication == raw_id
    after = await oracle.check(before, expect_change=valid, exact=True)
    if valid:
        assert after[day, "UTC"].input_rows == before[day, "UTC"].input_rows + 1
    else:
        assert after == before


async def check_garmin_bulk_retirement(sessions):
    day = DST_DAYS[-1]
    source = f"resting-heart-rate:{day}"
    key = "synthetic-published"
    async with sessions.begin() as writer:
        writer.add(
            RestingHeartRate(
                provider=GARMIN,
                google_data_point_id=key,
                source_record_id=source,
                timestamp=datetime.combine(day, time.min, UTC),
                bpm=61,
            )
        )
        # A published value needs its bound input: a completion with an empty map publishes nothing.
        writer.add(
            GarminRawRecord(
                id=77,
                kind="daily-summaries",
                key=str(day),
                body={"calendarDate": str(day), "heartRate": {"restingValue": 61}},
                body_sha256="c" * 64,
                first_seen_at=datetime.combine(day, time.min, UTC),
            )
        )
        writer.add(
            GarminDailyProjection(
                source_record_id=source, normalized_key=key, raw_record_ids={"daily-summaries": 77}
            )
        )
    oracle = await _oracle(sessions, day, ("UTC", "Europe/Paris"), "garmin")
    before = await oracle.state()
    retired = {"source_record_id": source, "normalized_key": None, "raw_record_ids": {}}
    async with sessions.begin() as writer:
        await writer.execute(insert(GarminDailyProjection).values([retired, retired]))
    after = await oracle.check(before, exact=True)
    assert before[day, "UTC"].selected["resting_bpm"].value == 61
    assert after[day, "UTC"].selected["resting_bpm"].value is None


async def check_apple_night_historical_version(sessions):
    day = DST_DAYS[-1]
    end = datetime.combine(day, time(8), UTC)
    point = _summary(end - timedelta(hours=6), end, 6)
    parsed = await _deliver(sessions, point)
    oracle = await _oracle(sessions, day, ("UTC", "Europe/Paris"), "apple")
    before = await oracle.state()
    async with sessions.begin() as writer:
        raw = await writer.scalar(select(AppleRawRecord).where(AppleRawRecord.key == parsed.key))
        assert raw is not None
        body = {**raw.body, "point": {**raw.body["point"], "totalSleep": 5}}
        writer.add(
            AppleRawRecord(
                id=raw.id - 1,
                channel=raw.channel,
                kind=raw.kind,
                type=raw.type,
                key=raw.key,
                body=body,
                body_sha256=body_digest(body),
                first_seen_at=end - timedelta(days=1),
                start_time=raw.start_time,
                end_time=raw.end_time,
            )
        )
    after = await oracle.check(before)
    previous = before[day, "UTC"].selected["sleep_seconds"]
    current = after[day, "UTC"].selected["sleep_seconds"]
    assert current.value == previous.value == 21600
    assert current.evidence != previous.evidence


async def check_google_withdrawn_sighting(sessions, operation):
    day = DST_DAYS[-1]
    moment = datetime.combine(day, time(8), UTC)
    first, second = (_google_point(RESTING, name, day, moment) for name in ("first", "second"))
    await store(sessions, RESTING, first, second)
    async with sessions.begin() as writer:
        rows = (
            await writer.scalars(select(RawHealthData).order_by(RawHealthData.google_data_point_id))
        ).all()
        later = max(row.last_seen_at for row in rows) + timedelta(days=1)
        first_id = rows[0].id
        writer.add_all(
            [
                RawHealthDataSeen(raw_id=first_id, last_seen_at=later + timedelta(days=1)),
                RawHealthDataSeen(raw_id=rows[1].id, last_seen_at=later),
            ]
        )
    oracle = await _oracle(sessions, day, ("UTC", "Europe/Paris"), "google")
    before = await oracle.state()
    async with sessions.begin() as writer:
        table = RawHealthDataSeen
        change = (
            delete(table)
            if operation == "delete"
            else update(table).values(last_seen_at=later - timedelta(days=1))
        )
        await writer.execute(change.where(table.raw_id == first_id))
    after = await oracle.check(before, exact=True)
    previous = before[day, "UTC"].selected["resting_bpm"]
    current = after[day, "UTC"].selected["resting_bpm"]
    assert current.value == previous.value == 61
    assert current.evidence != previous.evidence


async def test_selected_garmin_bulk_retirement(sessions):
    await check_garmin_bulk_retirement(sessions)


async def test_selected_apple_night_historical_version(sessions):
    await check_apple_night_historical_version(sessions)


@pytest.mark.parametrize("operation", ["delete", "backward"])
async def test_selected_google_withdrawn_sighting(sessions, operation):
    await check_google_withdrawn_sighting(sessions, operation)


def _google_point(kind, name, day, moment):
    if kind == "steps":
        return steps(name, start=moment, end=moment + timedelta(hours=1))
    if kind == "sleep":
        return sleep(name, start=moment - timedelta(hours=4), end=moment, duration="14400s")
    values = {
        RESTING: {"beatsPerMinute": 61},
        "daily-heart-rate-variability": {"rmssd": 33},
        "daily-oxygen-saturation": {"average": 96},
    }
    return summary(kind, name, day, **values[kind])


async def check_google_boundaries(sessions, kind):
    day = DST_DAYS[-1]
    zone = "Europe/Paris"
    window = daily_window(day, 1, ZoneInfo(zone))
    oracle = await _oracle(sessions, day, (zone, "UTC"), "google")
    before = await oracle.state()
    for i, edge in enumerate(
        (window.start - MICROSECOND, window.start, window.stop - MICROSECOND, window.stop)
    ):
        record = _google_point(kind, f"edge-{i}", edge.date(), edge)
        await store(sessions, kind, record)
        before = await oracle.check(before)
        async with sessions.begin() as session:
            await session.execute(
                update(RawHealthData)
                .where(RawHealthData.google_data_point_id == record["name"])
                .values(payload_hash=f"{i + 1:x}" * 64)
            )
        before = await oracle.check(before, expect_change=False)
        async with sessions.begin() as session:
            await session.execute(
                update(RawHealthData)
                .where(RawHealthData.google_data_point_id == record["name"])
                .values(source_deleted_at=window.stop + timedelta(days=1))
            )
        before = await oracle.check(before, expect_change=False)


async def check_manual_and_choice(sessions, metric):
    day, zone = DST_DAYS[-1], "Europe/Paris"
    window = daily_window(day, 1, ZoneInfo(zone))
    oracle = await _oracle(sessions, day, (zone, "UTC"), "google")
    before = await oracle.state()
    identifiers = []
    for i, instant in enumerate(
        (window.start - MICROSECOND, window.start, window.stop - MICROSECOND, window.stop)
    ):
        identifier = await manual(sessions, 70 + i, instant, metric)
        identifiers.append(identifier)
        before = await oracle.check(before)
        async with sessions.begin() as session:
            await record_flag(session, identifier, "test", True)
        before = await oracle.check(before)
    async with sessions.begin() as session:
        await record_flag(session, identifiers[0], "test", False)
    before = await oracle.check(before)
    await manual(sessions, 68, window.start - timedelta(days=3), metric)
    assert await oracle.state() == before
    async with sessions() as session:
        assert not await session.scalar(
            select(DerivedDay.revision).where(DerivedDay.revision != DerivedDay.built_revision)
        )
    if metric != "weight":
        return
    await store(
        sessions,
        "sleep",
        *(
            sleep(
                f"choice-{hour}",
                start=window.start + timedelta(hours=hour),
                end=window.start + timedelta(hours=hour + 2),
                duration="7200s",
            )
            for hour in (4, 12)
        ),
    )
    before = await oracle.check(before)
    choice = before[day, zone].sleep
    extra = next(item.key for item in choice.sessions if item.role == "additional")
    async with sessions.begin() as session:
        await choose_main_sleep(
            session,
            query=SleepChoiceQuery(day, zone, extra, "main"),
            settings=Settings(_env_file=None, healthos_sources="google"),
        )
    await oracle.check(before)


async def check_ingestion_parity(sessions, provider):
    day = DST_DAYS[-1]
    start = datetime.combine(day, time.min, UTC)
    configured = Settings(_env_file=None, healthos_sources=f"google,{provider}")
    context = selected_build_context(configured)
    query = {"action": "daily", "start_date": str(day), "end_date": str(day), "timezone": "UTC"}

    async def compare():
        warm = (await read_health(sessions, query, settings=configured))["derived"]["days"][0]
        async with sessions() as session:
            cold = await context.build(session, day, "UTC")
        assert warm["state"] == "current"
        # P07/P08: Umay's copy of the cache is keyed; the cache itself stays plain.
        plain = {"result": cold.model_dump(mode="json", exclude_unset=True)}
        assert warm["result"] == KeyedOracle(configured).derived_day(plain)["result"]
        return cold

    if provider == "garmin":
        async with sessions.begin() as session:
            session.add(
                RestingHeartRate(
                    provider=GARMIN,
                    google_data_point_id="synthetic-held",
                    source_record_id=f"resting-heart-rate:{day}",
                    timestamp=start,
                    bpm=61,
                    is_quarantined=True,
                )
            )
    before = await compare()
    if provider == "apple":
        await ingest(
            sessions, stage("AsleepCore", start - timedelta(hours=20), start - timedelta(hours=18))
        )
        after = await compare()
        assert after.input_rows == before.input_rows + 2 and after.input_bytes > before.input_bytes
        await ingest(
            sessions, stage("AsleepREM", start + timedelta(hours=1), start + timedelta(hours=3))
        )
        assert (await compare()).selected["sleep_seconds"].value == 7200
    else:
        await store_page(sessions, "daily-summaries", [daily_summary(day)], start)
        after = await compare()
        assert after.input_rows == before.input_rows + 1 and after.input_bytes > before.input_bytes
        payload = daily_summary(day) | {"synthetic_padding": "x" * (16 * 1024 * 1024)}
        await store_page(sessions, "daily-summaries", [payload], start + timedelta(minutes=1))
        refused = await compare()
        assert ("garmin.resting_bpm", "input_budget_exceeded") in refused.scope.skipped
        async with sessions() as session:
            with pytest.raises(BudgetError, match="input_budget_exceeded"):
                await context.build(
                    session, day, "UTC", budget=DailyInputBudget(50000, 16 * 1024**2)
                )


@pytest.mark.parametrize("metric", APPLE_QUANTITIES)
@pytest.mark.parametrize(("day", "zone"), zip(DST_DAYS, ZONES, strict=True))
async def test_selected_apple_civil_boundaries(sessions, day, zone, metric):
    await check_apple_boundaries(sessions, day, zone, metric)


async def test_selected_apple_sleep_reach(sessions):
    await check_apple_sleep_reach(sessions)


async def test_selected_apple_daily_step_margin(sessions):
    await check_apple_daily_step_margin(sessions)


@pytest.mark.parametrize("provider", [GARMIN, DEMO])
@pytest.mark.parametrize("kind", DIRECT_MODELS)
async def test_selected_direct_input_boundaries(sessions, provider, kind):
    await check_direct_boundaries(sessions, provider, kind)


async def test_selected_late_garmin_published_input(sessions):
    await check_late_garmin_published_input(sessions)


@pytest.mark.parametrize(("publication", "raw_id"), [(42.0, 42), ("42", 42), (2**63, 2**63 - 1)])
async def test_selected_late_garmin_input_ignores_invalid_publication(
    sessions, publication, raw_id
):
    await check_late_garmin_published_input(sessions, publication, raw_id)


@pytest.mark.parametrize("kind", GOOGLE_METRICS)
async def test_selected_google_input_boundaries(sessions, kind):
    await check_google_boundaries(sessions, kind)


@pytest.mark.parametrize("metric", ("weight", "height", "body_fat", "muscle"))
async def test_selected_manual_flags_and_sleep_choice(sessions, metric):
    await check_manual_and_choice(sessions, metric)


@pytest.mark.parametrize("provider", ["apple", "garmin"])
async def test_selected_warm_matches_fresh_after_ingestion(sessions, provider):
    await check_ingestion_parity(sessions, provider)
