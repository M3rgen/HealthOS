"""Resting value, publication identity, and witness vectors for both engines."""

from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from zoneinfo import ZoneInfo

from garmin_records import store_page
from sqlalchemy import JSON, Text, cast, insert, literal, select
from test_garmin_normalize import DAY, NOW

from app.core.config import Settings
from app.db.dialect import database
from app.models.garmin import (
    GarminDailyProjection,
    GarminDayTime,
    GarminRawRecord,
    GarminTimeEvidence,
)
from app.models.health import RestingHeartRate
from app.models.state import RawJSON
from app.services.dashboard_views import selected_build_context
from app.services.interpretation import derived
from app.services.providers import garmin_readers
from app.services.providers.garmin_bounded import recover_daily
from app.services.providers.garmin_current import pending_daily_days
from app.services.providers.garmin_daily_summary import daily_summaries, day_summary
from app.services.providers.garmin_daily_values import scalar_values
from app.services.providers.garmin_normalize import normalize_window
from app.services.providers.garmin_time import index_time_evidence
from app.services.readers import ArchiveTrace

MAIN = "daily-summaries"
BACKUP = "heart-rate"
KEY = f"resting-heart-rate:{DAY}"
NORMALIZED_KEY = f"garmin:{KEY}:v2"

RESTING_CHOICES = (
    (-2, 58, 58, 58),
    (0, 58, 58, 58),
    (0.0004, 58, 58, 0.0004),
    (0.0005, 58, 0.001, 0.0005),
    ("-1e-10000", 58, 58, 58),
    (None, 58, 58, 58),
    (False, 58, 58, 58),
    ("bad", 58, 58, 58),
    (61, 58, 61, 61),
    (61, None, 61, 61),
    (-2, 0, None, None),
    (0, -2, None, None),
    (0, 0.0004, None, 0.0004),
    (0, None, None, None),
    (10**7, 58, None, 10**7),
    (0, "58", 58, None),
)

RESTING_TOKENS = (
    ('"1e-999999999999999999"', "58", BACKUP),
    ('"1e-100000000000000000000"', "58", BACKUP),
    ("0.00049999999999999999999", "58", BACKUP),
    ("9999999.9994999999999999999999", "9999999.999", MAIN),
    ("61.123499999999999999999", "61.123", MAIN),
    ("1e400", None, None),
)

RESTING_BINDINGS = (
    ("exact", 58),
    ("wrong-day", None),
    ("wrong-kind", None),
    ("dangling", None),
    ("boolean", None),
    ("string", None),
    ("unbound-backup", None),
    ("completed-null", None),
    ("quarantined-v2", None),
    ("both-invalid", None),
    ("normalized-only", 51),
)


def _records(primary, backup):
    return {
        MAIN: {"calendarDate": str(DAY), "heartRate": {"restingValue": primary}},
        BACKUP: {"calendarDate": str(DAY), "restingHeartRate": backup},
    }


async def _read_resting(sessions, expected, raw_id=None, sha=None, method=None):
    async with sessions() as session:
        for trace in (None, {}):
            rows = [
                row async for row in scalar_values(session, "resting_bpm", DAY, DAY, evidence=trace)
            ]
            assert rows == ([] if expected is None else [(KEY, expected)])
        if expected is None:
            assert trace == {}
            return
        assert set(trace) == {KEY}
        witness = trace[KEY]
        assert witness.method_version == f"garmin/resting_bpm/{method}/1"
        if raw_id is not None:
            assert witness.ids == (f"raw.garmin.{raw_id}.{sha}",)
            assert witness.validation_branch == (
                "heart-rate.restingHeartRate"
                if method == "raw_backup"
                else "daily-summaries.heartRate.restingValue"
            )
        else:
            assert witness.ids[0].startswith("projection.garmin.resting-heart-rate.")


async def check_garmin_resting_choice(sessions, primary, backup, expected, api_expected):
    records = _records(primary, backup)
    for kind, body in records.items():
        await store_page(sessions, kind, [body], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
        row = await session.scalar(select(RestingHeartRate))
        bodies = {r.kind: r for r in await session.scalars(select(GarminRawRecord))}
    if expected is None:
        await _read_resting(sessions, expected)
        if primary in (-2, 0):
            assert row.bpm == primary
        elif primary == 10**7:
            assert row is None
    else:
        replacement = expected == 58
        source = bodies[BACKUP if replacement else MAIN]
        assert row.bpm == Decimal(str(expected))
        await _read_resting(
            sessions,
            expected,
            source.id,
            source.body_sha256,
            "raw_backup" if replacement else "published_normalized",
        )
    api = day_summary(
        str(DAY),
        {
            **records,
            "hrv-summaries": {"lastNightAvg": 0},
            "hrv": {"hrvSummary": {"lastNightAvg": 37}},
            "sleep": {"awakeSleepSeconds": 0},
            "sleep-summaries": {"sleepTimeSeconds": 900},
        },
    )
    assert api["resting_heart_rate"] == api_expected
    assert type(api["resting_heart_rate"]) is type(api_expected)
    assert api["hrv_last_night_average"] is api["sleep_seconds"] is None
    assert api["sleep_stages_seconds"]["awake"] == 0


async def check_garmin_resting_token(sessions, spelling, expected, winner):
    raw = f'{{"calendarDate": "{DAY}", "heartRate": {{"restingValue": {spelling}}}}}'
    await store_page(sessions, BACKUP, [_records(None, 58)[BACKUP]], NOW)
    async with sessions.begin() as session:
        await session.execute(
            insert(GarminRawRecord).values(
                kind=MAIN,
                key=str(DAY),
                body=cast(literal(raw), RawJSON)
                if database(session).raw_json_respells_numbers
                else literal(raw),
                body_sha256=sha256(raw.encode()).hexdigest(),
                first_seen_at=NOW,
            )
        )
        await normalize_window(session, DAY, DAY)
        row = await session.scalar(select(RestingHeartRate))
        ids = await session.execute(
            select(GarminRawRecord.kind, GarminRawRecord.id, GarminRawRecord.body_sha256)
        )
        bodies = {kind: (identifier, sha) for kind, identifier, sha in ids}
    if expected is None:
        assert row is None
        await _read_resting(sessions, None)
    else:
        assert row.bpm == Decimal(expected)
        method = "raw_backup" if winner == BACKUP else "published_normalized"
        await _read_resting(sessions, float(expected), *bodies[winner], method)


async def _seed_resting_binding(sessions, binding, stored):
    records = _records(-2, 0 if binding == "both-invalid" else 58)
    if binding != "normalized-only":
        for kind, body in records.items():
            await store_page(sessions, kind, [body], NOW)
        if binding == "wrong-day":
            await store_page(
                sessions,
                BACKUP,
                [{**records[BACKUP], "calendarDate": str(DAY - timedelta(days=1))}],
                NOW,
            )
    async with sessions.begin() as session:
        session.add(
            RestingHeartRate(
                provider="GARMIN",
                source_record_id=KEY,
                google_data_point_id=NORMALIZED_KEY,
                timestamp=NOW,
                bpm=Decimal(stored),
                is_quarantined=binding == "quarantined-v2",
            )
        )
        if binding == "normalized-only":
            return None
        raw = {
            (record.kind, record.key): record
            for record in await session.scalars(select(GarminRawRecord))
        }
        main, backup = raw[MAIN, str(DAY)], raw[BACKUP, str(DAY)]
        identifier = {
            "wrong-kind": main.id,
            "dangling": 2**31 - 1,
            "boolean": True,
            "string": str(backup.id),
        }.get(binding, backup.id)
        if binding == "wrong-day":
            identifier = raw[BACKUP, str(DAY - timedelta(days=1))].id
        if binding == "quarantined-v2":
            session.add(
                RestingHeartRate(
                    provider="GARMIN",
                    source_record_id=KEY,
                    google_data_point_id=NORMALIZED_KEY.removesuffix(":v2"),
                    timestamp=NOW,
                    bpm=61,
                )
            )
        if binding != "legacy":
            inputs = {MAIN: main.id}
            if binding != "unbound-backup":
                inputs[BACKUP] = identifier
            session.add(
                GarminDailyProjection(
                    source_record_id=KEY,
                    raw_record_ids=inputs,
                    normalized_key=None if binding == "completed-null" else NORMALIZED_KEY,
                )
            )
        return backup


async def check_garmin_publication_expires_warm_day(sessions, change, *, writers=None):
    """``writers`` may run with other session settings (DateStyle) than the reader."""
    await _seed_resting_binding(sessions, "exact", 51)
    context = selected_build_context(Settings(_env_file=None, healthos_sources="garmin"))
    async with sessions() as reader:
        original = await reader.scalar(select(GarminDailyProjection.raw_record_ids))
    invalid = (
        original
        | {
            "extra": {"other": 123},
            "decimal": {BACKUP: float(original[BACKUP])},
            "boolean": {MAIN: True},
            "string": {BACKUP: str(original[BACKUP])},
        }[change]
    )

    async def warm_value():
        await derived.build_range(sessions, DAY, DAY, "UTC", context=context)
        async with sessions() as reader:
            cache = await derived.daily_cache_read(reader, DAY, DAY, "UTC", context=context)
            assert not cache.stale()
            (item,) = [item async for item in cache.items(reader)]
            return item["result"]["selected"]["resting_bpm"]["value"]

    assert await warm_value() == 58
    for publication, expected in ((invalid, None), (original, 58)):
        async with (writers or sessions).begin() as writer:
            writer.add(
                GarminDailyProjection(
                    source_record_id=KEY,
                    raw_record_ids=publication,
                    normalized_key=NORMALIZED_KEY,
                )
            )
        async with sessions() as reader:
            fresh = await context.build(reader, DAY, "UTC")
            assert fresh.selected["resting_bpm"].value == expected
            cache = await derived.daily_cache_read(reader, DAY, DAY, "UTC", context=context)
            assert cache.stale()
        assert await warm_value() == expected


async def check_garmin_resting_binding(sessions, binding, stored, expected):
    backup = await _seed_resting_binding(sessions, binding, stored)
    if binding == "normalized-only":
        await _read_resting(sessions, 51 if stored == 51 else None, method="legacy_normalized")
        return
    await _read_resting(sessions, expected, backup.id, backup.body_sha256, "raw_backup")
    if binding != "exact":
        return
    await store_page(sessions, BACKUP, [_records(-2, 70)[BACKUP]], NOW + timedelta(minutes=1))
    await _read_resting(sessions, 58, backup.id, backup.body_sha256, "raw_backup")
    async with sessions() as session:
        assert await session.scalar(select(RestingHeartRate.bpm)) == Decimal(stored)


async def check_garmin_resting_legacy_reversion(sessions):
    backup = await _seed_resting_binding(sessions, "legacy", 51)
    for index, value in enumerate((58, 70, 58, 0)):
        await store_page(
            sessions, BACKUP, [_records(-2, value)[BACKUP]], NOW + timedelta(minutes=index)
        )
        async with sessions() as session:
            bound = (
                backup
                if value == 58
                else await session.scalar(
                    select(GarminRawRecord)
                    .where(GarminRawRecord.kind == BACKUP)
                    .order_by(GarminRawRecord.id.desc())
                    .limit(1)
                )
            )
        await _read_resting(sessions, value or None, bound.id, bound.body_sha256, "raw_backup")


async def check_garmin_oversized_heart(sessions, path):
    neighbor = DAY + timedelta(days=1)
    await store_page(
        sessions, MAIN, [{"calendarDate": str(neighbor), "heartRate": {"restingValue": 61}}], NOW
    )
    huge = "9" * 4301
    body = (
        f'{{"calendarDate": "{DAY}", "restingHeartRate": {huge}, '
        f'"startTimestampGMT": "{DAY - timedelta(days=1)}T22:00:00Z", '
        f'"endTimestampGMT": "{DAY}T21:59:59Z"}}'
    )
    async with sessions.begin() as session:
        document = literal(body, Text)
        raw_id = await session.scalar(
            insert(GarminRawRecord)
            .values(
                kind=BACKUP,
                key=str(DAY),
                first_seen_at=NOW,
                body=cast(document, RawJSON)
                if database(session).raw_json_respells_numbers
                else document,
                body_sha256=sha256(body.encode()).hexdigest(),
            )
            .returning(GarminRawRecord.id)
        )
    if path == "adjacent":
        async with sessions.begin() as session:
            await normalize_window(session, neighbor, neighbor)
            assert await session.scalar(select(RestingHeartRate.bpm)) == 61
            assert (
                await session.scalar(
                    select(GarminDayTime.raw_record_id).where(GarminDayTime.day == str(neighbor))
                )
                == raw_id
            )
    else:
        async with sessions.begin() as session:
            assert await index_time_evidence(session, 1)
            evidence = await session.get(GarminTimeEvidence, raw_id)
            assert (evidence.day_ordinal, evidence.offset_minutes) == (DAY.toordinal(), 120)
            assert not await index_time_evidence(session, 1)


async def check_garmin_oversized_api(sessions):
    await store_page(sessions, BACKUP, [_records(None, 58)[BACKUP]], NOW)
    neighbor = DAY + timedelta(days=1)
    async with sessions.begin() as session:
        for day, digits in ((DAY, 4301), (neighbor, 4300)):
            body = f'{{"calendarDate": "{day}", "heartRate": {{"restingValue": {"9" * digits}}}}}'
            document = literal(body, Text)
            await session.execute(
                insert(GarminRawRecord).values(
                    kind=MAIN,
                    key=str(day),
                    first_seen_at=NOW,
                    body=cast(document, RawJSON)
                    if database(session).raw_json_respells_numbers
                    else document,
                    body_sha256=sha256(body.encode()).hexdigest(),
                )
            )
        result, control = await daily_summaries(session, DAY, neighbor)
        assert result["resting_heart_rate"] == 58
        assert type(result["resting_heart_rate"]) is int
        assert control["resting_heart_rate"] == 10**4300 - 1
        assert type(control["resting_heart_rate"]) is int


async def check_garmin_overflow_keeps_primary(sessions, primary, backup, stored):
    for kind, body in _records(primary, backup).items():
        await store_page(sessions, kind, [body], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
        row = await session.scalar(select(RestingHeartRate))
        assert (row.bpm, row.google_data_point_id) == (Decimal(stored), NORMALIZED_KEY)
    await _read_resting(sessions, None)


async def check_garmin_invalid_map_recovery(sessions, extra):
    neighbor = DAY + timedelta(days=1)
    await store_page(sessions, BACKUP, [_records(None, 58)[BACKUP]], NOW)
    await store_page(
        sessions, BACKUP, [{"calendarDate": str(neighbor), "restingHeartRate": 61}], NOW
    )
    async with sessions.begin() as session:
        await normalize_window(session, DAY, neighbor)
        state = await session.scalar(
            select(GarminDailyProjection).where(GarminDailyProjection.source_record_id == KEY)
        )
        good = state.raw_record_ids[BACKUP]
        pending = pending_daily_days(adapter=database(session))
        session.add(
            GarminDailyProjection(
                source_record_id=KEY,
                normalized_key=NORMALIZED_KEY,
                raw_record_ids={BACKUP: good, "extra": -(2**63)},
            )
        )
        await session.flush()
        # A map member that cannot bind its kind and day makes the outcome pending.
        assert list(await session.scalars(pending)) == [str(DAY)]
        document = literal(f'{{"{BACKUP}": {good}, "extra": {extra}}}', Text)
        await session.execute(
            insert(GarminDailyProjection).values(
                source_record_id=KEY,
                normalized_key=NORMALIZED_KEY,
                raw_record_ids=cast(document, JSON)
                if database(session).raw_json_respells_numbers
                else document,
            )
        )
        assert list(await session.scalars(pending)) == [str(DAY)]
    await _read_resting(sessions, None)
    await recover_daily(sessions, neighbor, neighbor, device="Garmin")
    await recover_daily(sessions, neighbor, neighbor, device="Garmin")
    async with sessions() as session:
        assert list(await session.scalars(pending_daily_days(adapter=database(session)))) == []
        assert await garmin_readers.daily_values(
            session, DAY, neighbor, ZoneInfo("UTC"), metrics=("resting_bpm",)
        ) == {DAY: {"resting_bpm": 58}, neighbor: {"resting_bpm": 61}}
        states = (
            await session.scalars(
                select(GarminDailyProjection.id).where(
                    GarminDailyProjection.source_record_id == KEY
                )
            )
        ).all()
        assert len(states) == 4


OVERSIZED_PUBLICATIONS = (
    ("steps", "steps", "totalSteps", "steps", 0),
    ("resting_bpm", BACKUP, "restingHeartRate", "resting-heart-rate", 61),
    ("spo2", "spo2", "averageSpO2", "spo2", 97),
)


async def check_garmin_oversized_publication(sessions, vector, extra):
    metric, kind, field, prefix, value = vector
    neighbor = DAY + timedelta(days=1)
    for day in (DAY, neighbor):
        await store_page(sessions, kind, [{"calendarDate": str(day), field: value}], NOW)
    zone = ZoneInfo("UTC")
    async with sessions.begin() as session:
        await normalize_window(session, DAY, neighbor)
        assert await garmin_readers.daily_values(
            session, DAY, neighbor, zone, metrics=(metric,)
        ) == {DAY: {metric: value}, neighbor: {metric: value}}
        state = await session.scalar(
            select(GarminDailyProjection).where(
                GarminDailyProjection.source_record_id == f"{prefix}:{DAY}"
            )
        )
        oversized = "9" * 4301
        good = state.raw_record_ids[kind]
        raw_map = (
            f'{{"{kind}": {good}, "extra": {oversized}}}'
            if extra
            else (f'{{"{kind}": {oversized}}}')
        )
        document = literal(raw_map, Text)
        await session.execute(
            insert(GarminDailyProjection).values(
                source_record_id=state.source_record_id,
                normalized_key=state.normalized_key,
                raw_record_ids=cast(document, JSON)
                if database(session).raw_json_respells_numbers
                else document,
            )
        )
    trace = ArchiveTrace()
    async with sessions() as session:
        reading = garmin_readers.DailyReading((metric,), "GARMIN", trace)
        days = await garmin_readers.read_daily_values(session, DAY, neighbor, zone, reading)
        witness = await session.scalar(
            select(GarminRawRecord).where(
                GarminRawRecord.kind == kind, GarminRawRecord.key == str(neighbor)
            )
        )
    assert days == {neighbor: {metric: value}}
    assert set(trace.scalars) == {(neighbor, metric, "GARMIN")}
    assert trace.scalars[neighbor, metric, "GARMIN"].ids == (
        f"raw.garmin.{witness.id}.{witness.body_sha256}",
    )
    async with sessions.begin() as session:
        await normalize_window(session, DAY, neighbor)
        await normalize_window(session, DAY, neighbor)
        repaired = await garmin_readers.daily_values(
            session, DAY, neighbor, zone, metrics=(metric,)
        )
        publications = (
            (
                await session.execute(
                    select(GarminDailyProjection.normalized_key)
                    .where(GarminDailyProjection.source_record_id == f"{prefix}:{DAY}")
                    .order_by(GarminDailyProjection.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(publications) == 3 and publications[-1] == publications[0]
    assert repaired == {DAY: {metric: value}, neighbor: {metric: value}}


SLEEP_BINDINGS = (
    "absent",
    "empty",
    "wrong-kind",
    "wrong-day",
    "string",
    "oversized",
    "incomplete",
    "valid",
    "legacy",
)


async def _seed_sleep_binding(sessions, binding):
    from test_garmin_normalize import garmin_sleep

    from app.models.health import SleepSession
    from app.services.providers.garmin_normalize import build_rows, write_rows

    neighbor = DAY + timedelta(days=1)
    first, second = garmin_sleep(DAY), garmin_sleep(neighbor)
    for field in ("sleepStartTimestampGMT", "sleepEndTimestampGMT"):
        second[field] += 86_400_000
    if binding != "legacy":
        await store_page(sessions, "sleep", [first], NOW)
    await store_page(sessions, "sleep", [second], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, neighbor)
        if binding == "legacy":
            rows, _ = build_rows({"sleep": {str(DAY): first}}, DAY, DAY, "Synthetic")
            await write_rows(session, SleepSession, rows[SleepSession])
        if binding in ("valid", "legacy"):
            return neighbor
        completion = await session.scalar(
            select(GarminDailyProjection).where(
                GarminDailyProjection.source_record_id == f"sleep:{DAY}"
            )
        )
        good = completion.raw_record_ids["sleep"]
        if binding in ("wrong-kind", "wrong-day"):
            session.add(
                GarminRawRecord(
                    id=99,
                    kind="hrv" if binding == "wrong-kind" else "sleep",
                    key=str(DAY if binding == "wrong-kind" else DAY - timedelta(days=1)),
                    body=first,
                    body_sha256="b" * 64,
                    first_seen_at=NOW,
                )
            )
        identifier = {
            "absent": 98,
            "wrong-kind": 99,
            "wrong-day": 99,
            "string": str(good),
            "oversized": 9223372036854775808,
            "incomplete": good,
        }.get(binding)
        requested = {} if binding == "empty" else {"sleep": identifier}
        if binding == "incomplete":
            requested["sleep-summaries"] = 98
        session.add(
            GarminDailyProjection(
                source_record_id=completion.source_record_id,
                normalized_key=completion.normalized_key,
                raw_record_ids=requested,
            )
        )
    return neighbor


async def check_garmin_sleep_binding(sessions, binding):
    from app.services.readers import DailyInputBudget

    neighbor = await _seed_sleep_binding(sessions, binding)
    zone = ZoneInfo("UTC")
    expected = {neighbor: {"sleep_seconds": 27600}}
    accepted = binding in ("valid", "legacy")
    if accepted:
        expected[DAY] = {"sleep_seconds": 27600}
    trace = ArchiveTrace()
    async with sessions() as session:
        for lane in (None, trace):
            reading = garmin_readers.DailyReading(("sleep_seconds",), "GARMIN", lane)
            await garmin_readers.preflight_daily(
                session, DAY, neighbor, zone, reading, DailyInputBudget(30, 50_000)
            )
            assert (
                await garmin_readers.read_daily_values(session, DAY, neighbor, zone, reading)
                == expected
            )
        bounds = await garmin_readers.archive_bounds(session, "sleep", neighbor, zone)
        assert (bounds.earliest, bounds.latest) == (DAY if accepted else neighbor, neighbor)
        witnesses = {
            row.key: f"raw.garmin.{row.id}.{row.body_sha256}"
            for row in await session.scalars(
                select(GarminRawRecord).where(GarminRawRecord.kind == "sleep")
            )
        }
    assert set(trace.sleeps) == {(day, "GARMIN") for day in expected}
    for day in expected:
        [item] = trace.sleeps[day, "GARMIN"]
        assert item.value == 27600
        if day == DAY and binding == "legacy":
            assert item.evidence.ids[0].startswith("projection.garmin.")
        else:
            assert item.evidence.ids == (witnesses[str(day)],)
