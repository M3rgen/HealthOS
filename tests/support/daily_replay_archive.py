"""One invented daily archive, loaded through the provider writers with controlled identities."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import batched
from typing import Any
from unittest.mock import patch
from uuid import UUID
from xml.etree.ElementTree import Element, SubElement, tostring

from apple_fixtures import hae_body, hae_metric
from apple_norm_records import quantity
from derived_records import DAY, PHONE, T0, sleep, steps, summary
from garmin_records import daily_steps, daily_summary, hrv_summary, store_page
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.apple.export_xml import ExportParser
from app.apple.hae import parse_hae
from app.apple.records import AppleRecord
from app.core.config import Settings
from app.core.providers import APPLE, GARMIN, GOOGLE
from app.db.base import Base
from app.google_health.data_types import REGISTRY
from app.models.apple import AppleRawRecord
from app.models.garmin import (
    GarminApiResponse,
    GarminDailyProjection,
    GarminRawRecord,
    GarminRecordObservation,
)
from app.models.manual import ManualMeasurement
from app.models.manual_flags import ManualMeasurementFlagEvent
from app.models.sleep_choices import SleepMainChoiceEvent
from app.models.state import RawHealthData
from app.services.archive import SleepChoice, record_choice, storage
from app.services.archive.manual_flags import TEST_FLAG, record_flag
from app.services.archive.normalization import normalize
from app.services.providers import apple_archive, apple_normalize, garmin_normalize
from support.daily_determinism import ranked
from support.daily_validity_sleep import TAILS, clock, night, point, records

SNAPSHOT = T0 + timedelta(days=15)
NORMAL_BATCH = 5000
REST = "daily-resting-heart-rate"
HRV = "daily-heart-rate-variability"
OXYGEN = "daily-oxygen-saturation"
DEVICE = "Synthetic tracker"

Logical = tuple[str, str, str]
RankMap = dict[Logical, UUID]


@dataclass(frozen=True)
class Replay:
    fixture: str
    reverse_rank: bool = False
    reverse_load: bool = False
    batch: int = NORMAL_BATCH


@dataclass(frozen=True)
class Archive:
    google: dict[str, list[dict]]
    apple: list[AppleRecord]
    garmin: dict[str, list[dict]]
    days: tuple[date, ...]


def day(offset: int) -> date:
    return DAY + timedelta(days=offset)


def at(offset: int, hour: int = 0) -> datetime:
    return T0 + timedelta(days=offset, hours=hour)


def settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="test",
        healthos_sources="google,apple,garmin",
        source_precedence_activity="FITBIT,GARMIN,HEALTH_KIT",
        source_precedence_health="FITBIT,GARMIN,HEALTH_KIT",
        garmin_device_name=DEVICE,
    )


def _add_google(target: dict[str, list[dict]], offset: int, values: tuple) -> None:
    count, asleep, resting, hrv, oxygen = values
    mark, morning = str(day(offset)), at(offset, 8)
    target["steps"].append(steps(mark, count, morning))
    target["sleep"].append(
        sleep(mark, at(offset, 1), at(offset, 5), summary={"minutesAsleep": asleep})
    )
    for kind, field, value in (
        (REST, "beatsPerMinute", resting),
        (HRV, "rmssd", hrv),
        (OXYGEN, "averagePercentage", oxygen),
    ):
        target[kind].append(summary(kind, mark, day(offset), **{field: value}))


def _tails(index: int, offset: int = 0) -> list[AppleRecord]:
    ends, _, _ = TAILS[index]
    fragments = [
        point(at(offset, 1), clock(end) + timedelta(days=offset), value=stage)
        for end, stage in zip(ends, ("Core", "Deep", "REM"), strict=False)
    ]
    if index == 0:
        for fragment in fragments:
            fragment["end"] = fragment["end"].replace("+00:00", " +0000")
    return list(records(fragments, "hr"))


def _hae(kind: str, unit: str, *points: dict, aggregation: str | None = None) -> list[AppleRecord]:
    headers = {"automation-aggregation": aggregation} if aggregation else {}
    return list(parse_hae(hae_body(metrics=[hae_metric(kind, unit, *points)]), headers).records)


def _night(offset: int) -> list[AppleRecord]:
    return list(records([night(at(offset, 1), at(offset, 5), totalSleep=12600)]))


def _copy_export(*raw_records: AppleRecord) -> list[AppleRecord]:
    root = Element("HealthData", locale="en_US")
    for record in raw_records:
        SubElement(root, "Record", record.body)
    parser = ExportParser()
    return [*parser.feed(tostring(root)), *parser.close()]


def _apple_scalars(offset: int, values: tuple) -> list[AppleRecord]:
    count, resting, hrv, oxygen = values
    now = at(offset, 8)
    return _copy_export(
        quantity("StepCount", count, "count", now, now + timedelta(hours=1)),
        quantity("RestingHeartRate", resting, "count/min", now),
        quantity("HeartRateVariabilitySDNN", hrv, "ms", now),
        quantity("OxygenSaturation", oxygen, "%", now),
    )


def _projection_fragments() -> list[AppleRecord]:
    start = at(5, 1)
    fragments = [
        point(
            start + timedelta(minutes=3 * i),
            start + timedelta(minutes=3 * (i + 1)),
            value="Core",
        )
        for i in range(65)
    ]
    # Each corrected stage retains its identity but has two archived bodies. The
    # sleep reader therefore has to use all 65 generated projection witnesses.
    old = [p | {"qty": 180} for p in fragments]
    new = [p | {"qty": 181} for p in fragments]
    midnight = at(5)
    nap = [
        point(midnight - timedelta(minutes=10), midnight, value="Core", source="Nap"),
        point(midnight, midnight + timedelta(minutes=5), value="Deep", source="Nap"),
    ]
    return [*records(old), *records(new), *records(nap)]


def _ties() -> list[AppleRecord]:
    start, middle, end = at(6, 1), at(6, 3), at(6, 4)
    tied = [
        point(start, end, value="Core", source="Alpha"),
        point(start, middle, value="Core", source="Beta"),
        point(middle, end, value="Deep", source="Beta"),
    ]
    return [*records(tied), *records([p | {"qty": 1} for p in tied])]


def _step_literal(name: str, value: float, when: datetime, aggregation: str) -> list[AppleRecord]:
    return _hae(
        "step_count",
        "count",
        {"date": when.isoformat(), "qty": value, "source": name},
        aggregation=aggregation,
    )


def _apple_literals() -> list[AppleRecord]:
    midnight = at(9)
    timed = _copy_export(
        quantity(
            "StepCount",
            147,
            "count",
            midnight - timedelta(seconds=1),
            midnight + timedelta(seconds=97),
        ),
        quantity("StepCount", 0.3, "count", at(11, 11)),
    )
    untimed = [
        record
        for i, count in enumerate((0.048, 0.171, 0.281))
        for record in _step_literal("Band2", count, at(10, i), "days")
    ]
    tie = [
        *_step_literal("Band", 0.3, at(11), "days"),
        *_step_literal("Phone", 0.1, at(11, 8), "hours"),
        *_step_literal("Phone", 0.2, at(11, 9), "hours"),
    ]
    return [*timed, *untimed, *tie]


def _garmin(offset: int) -> dict[str, dict]:
    civil = day(offset)
    begin, stop = at(offset, 1), at(offset, 1) + timedelta(seconds=16601)
    return {
        "steps": daily_steps(civil, steps=380),
        "daily-summaries": daily_summary(civil, resting=57),
        "hrv-summaries": hrv_summary(civil),
        "spo2": {"calendarDate": str(civil), "averageSpO2": 98},
        "sleep": {
            "calendarDate": str(civil),
            "sleepStartTimestampGMT": int(begin.timestamp()) * 1000,
            "sleepEndTimestampGMT": int(stop.timestamp()) * 1000,
            "sleepTimeSeconds": 10800,
            "awakeSleepSeconds": 0,
        },
    }


def _mixture_google(google: dict[str, list[dict]]) -> None:
    _add_google(google, 0, (45, 180, 61, 31, 97))
    _add_google(google, 1, (123, 180, 62, 33, 98))
    _add_google(google, 4, (-1, -1, -1, -1, -1))
    google["sleep"][1]["sleep"]["interval"]["endTime"] = (
        at(1, 1) + timedelta(seconds=16601)
    ).isoformat()
    google["sleep"].append(
        sleep(
            "same-wake-loser",
            at(1, 2),
            at(1, 1) + timedelta(seconds=16601),
            source=PHONE,
            summary={"minutesAsleep": 120},
        )
    )
    google["sleep"].extend(
        sleep(f"wake-tie-{hour}", at(9, hour), at(9, 5), summary={"minutesAsleep": minutes})
        for hour, minutes in ((1, 180), (2, 120))
    )
    for kind, field in ((REST, "beatsPerMinute"), (HRV, "rmssd"), (OXYGEN, "averagePercentage")):
        google[kind].append(summary(kind, "zero", day(4), **{field: 0}))
    google["steps"].extend(
        [
            steps("loser", 23, at(0, 8), source=PHONE),
            steps("zero", 0, at(7, 8)),
            steps(
                "half-shares",
                3,
                at(13) - timedelta(milliseconds=3),
                at(13) + timedelta(milliseconds=15),
            ),
        ]
    )


def invented(fixture: str) -> Archive:
    google: dict[str, list[dict]] = {kind: [] for kind in ("steps", "sleep", REST, HRV, OXYGEN)}
    if fixture == "single":
        _add_google(google, 0, (45, 180, 61, 31, 97))
        return Archive(google, [], {}, (DAY,))
    if fixture in {"tail1", "tail2"}:
        google["steps"].append(steps("literal", 45, at(0, 8)))
        return Archive(google, _tails(int(fixture[-1]) - 1), {}, (DAY,))
    assert fixture == "mixture"
    _mixture_google(google)
    mean = _copy_export(
        quantity("HeartRateVariabilitySDNN", 0.0004, "ms", at(8, 8)),
        quantity("HeartRateVariabilitySDNN", 0.0006, "ms", at(8, 9)),
        quantity("OxygenSaturation", 97.0004, "%", at(8, 8)),
        quantity("OxygenSaturation", 97.0006, "%", at(8, 9)),
    )
    precision = records(
        [
            night(
                at(7, 1), at(7, 4) + timedelta(seconds=1200), core="10799.9994999999999999999999999"
            )
        ]
    )
    apple = [
        *_tails(0),
        *_tails(1, offset=14),
        *_apple_scalars(0, (19, 63, 31, 96)),
        *_apple_scalars(3, (85, 58, 21, 99)),
        *_night(3),
        *_projection_fragments(),
        *_ties(),
        *precision,
        *mean,
        *_apple_literals(),
    ]
    garmin = {kind: [value, _garmin(2)[kind]] for kind, value in _garmin(0).items()}
    return Archive(google, apple, garmin, tuple(day(i) for i in range(15)))


def _logical(model: Any, row: dict, default: str) -> Logical:
    return model.__tablename__, row.get("provider", default), row["google_data_point_id"]


def _prepared_keys(archive: Archive) -> set[Logical]:
    identities = {
        _logical(projected.model, projected.values, GOOGLE)
        for kind, bodies in archive.google.items()
        for body in bodies
        if (projected := normalize(REGISTRY[kind], body)) is not None
    }
    for record in archive.apple:
        rows, _ = apple_normalize.prepare_record(record)
        identities.update(_logical(model, row, APPLE) for model, row in rows)
    garmin_rows, _ = garmin_normalize.build_rows(
        {
            kind: {body["calendarDate"]: body for body in rows}
            for kind, rows in archive.garmin.items()
        },
        archive.days[0],
        archive.days[-1],
        DEVICE,
    )
    identities.update(
        _logical(model, row, GARMIN) for model, rows in garmin_rows.items() for row in rows
    )
    return identities


def _order[T](items: Sequence[T], reverse: bool) -> Sequence[T]:
    return items[::-1] if reverse else items


def _batches[T](items: Sequence[T], options: Replay) -> Iterator[tuple[T, ...]]:
    return batched(_order(items, options.reverse_load), options.batch)


def _google_raw_ids(archive: Archive) -> dict[str, UUID]:
    return {
        name: UUID(int=2000 + i)
        for i, name in enumerate(
            sorted(row["name"] for rows in archive.google.values() for row in rows)
        )
    }


async def _load_google(sessions, archive: Archive, options: Replay) -> None:
    raw_ids, writer = _google_raw_ids(archive), storage._raw_row

    def assign(spec, item, *args):
        return {**writer(spec, item, *args), "id": raw_ids[item.google_id]}

    with patch.object(storage, "_raw_row", assign):
        for kind, rows in archive.google.items():
            for batch in _batches(rows, options):
                async with sessions.begin() as session:
                    await storage.store_records(session, REGISTRY[kind], batch)


async def write_apple_history(sessions, archive: Archive, options: Replay) -> None:
    writer = apple_archive._archive_values
    raw_ids = {record.digest: i for i, record in enumerate(archive.apple, 1)}
    assert len(raw_ids) == len(archive.apple)

    def assign(record, *args):
        return {**writer(record, *args), "id": raw_ids[record.digest]}

    with patch.object(apple_archive, "_archive_values", assign):
        for batch in _batches(archive.apple, options):
            async with sessions.begin() as session:
                await apple_archive.write_records(session, batch, now=SNAPSHOT)


def apple_step_revisions() -> list[AppleRecord]:
    versions = [
        record
        for count in (12, 37)
        for record in _step_literal("Revised band", count, at(3), "days")
    ]
    assert len(versions) == 2 and versions[0].key == versions[1].key
    return versions


def primary_flips() -> list[AppleRecord]:
    """Day 7: two Band step points at 01:00 and 02:00, each revised (11 then 12, 11 then 13),
    and two HRV and two SpO2 samples from sources a and b at 01:00 and 01:10. Every sealed
    primary of these has two candidates that differ only in logical provenance."""
    steps = [
        record
        for hour, counts in ((1, (11, 12)), (2, (11, 13)))
        for count in counts
        for record in _step_literal("Band", count, at(7, hour), "hours")
    ]
    first, second = at(7, 1), at(7, 1) + timedelta(minutes=10)
    scalars = [
        *_hae(
            "heart_rate_variability",
            "ms",
            {"date": first.isoformat(), "qty": 20, "source": "a"},
            {"date": second.isoformat(), "qty": 21, "source": "b"},
        ),
        *_hae(
            "blood_oxygen_saturation",
            "%",
            {"date": first.isoformat(), "qty": 97, "source": "a"},
            {"date": second.isoformat(), "qty": 98, "source": "b"},
        ),
    ]
    return [*steps, *scalars]


async def _load_apple(sessions, archive: Archive, options: Replay) -> None:
    await write_apple_history(sessions, archive, options)
    newest = {(r.channel, r.kind, r.key): r for r in archive.apple}
    for batch in _batches(list(newest.values()), options):
        async with sessions.begin() as session:
            await apple_normalize.normalize_records(session, batch)
    recovered = await apple_normalize.rebuild_values(sessions, batch=options.batch)
    assert recovered.inserted == recovered.updated == 0


async def _garmin_page(sessions, identifier: int, kind: str, row: dict, when: datetime) -> None:
    """Give each one-record HTTP page and its immutable history the same IDs in both loads."""
    write = AsyncSession.execute
    retained = {
        GarminApiResponse.__tablename__,
        GarminRawRecord.__tablename__,
        GarminRecordObservation.__tablename__,
    }

    async def fixed(session, statement, params=None, **kwargs):
        table = getattr(statement, "table", None)
        if table is not None and table.name in retained and statement.is_insert:
            assert isinstance(params, list) and len(params) == 1
            params = [{**params[0], "id": identifier}]
        return await write(session, statement, params, **kwargs)

    with patch.object(AsyncSession, "execute", fixed):
        await store_page(sessions, kind, [row], when)


async def _load_garmin(sessions, archive: Archive, options: Replay) -> None:
    pages = [(kind, row) for kind, rows in archive.garmin.items() for row in rows]
    if not pages:
        return
    initial = list(enumerate(pages, 1))
    for identifier, (kind, row) in _order(initial, options.reverse_load):
        await _garmin_page(sessions, identifier, kind, row, SNAPSHOT - timedelta(days=1))
    async with sessions.begin() as session:
        await garmin_normalize.normalize_window(
            session, archive.days[0], archive.days[-1], device=DEVICE
        )
    # A new raw observation belongs after the publication in both physical loads.
    await _garmin_page(sessions, len(pages) + 1, "steps", daily_steps(day(2), steps=1234), SNAPSHOT)


def _freeze_decision_time(session: Session, _flush, _instances):
    for row in session.new:
        if isinstance(row, (ManualMeasurementFlagEvent, SleepMainChoiceEvent)):
            row.created_at = SNAPSHOT


async def _decisions(sessions, options: Replay) -> None:
    if options.fixture != "mixture":
        return
    async with sessions.begin() as session:
        event.listen(session.sync_session, "before_flush", _freeze_decision_time)
        for i, value in enumerate((70, 99), 1):
            session.add(
                ManualMeasurement(
                    id=UUID(int=3000 + i), metric="weight", value=value, measured_at=at(0, 8)
                )
            )
        await session.flush()
        assert await record_flag(session, UUID(int=3002), TEST_FLAG, True)


async def write_sleep_choices(sessions) -> None:
    async with sessions.begin() as session:
        event.listen(session.sync_session, "before_flush", _freeze_decision_time)
        await record_choice(
            session,
            choice=SleepChoice(
                APPLE,
                "HEALTH_KIT",
                "apple/sleep/stages/1",
                at(6, 1),
                at(6, 4),
                "main",
            ),
        )
        await record_choice(
            session,
            choice=SleepChoice(
                APPLE,
                "HEALTH_KIT",
                "apple/sleep/stages/1",
                at(5) - timedelta(minutes=10),
                at(5) + timedelta(minutes=5),
                "main",
            ),
        )


async def load_archive(sessions, archive: Archive, options: Replay, *, choices=True) -> RankMap:
    """Assign the UUID before INSERT, and verify all logical identities afterwards."""
    logical = sorted(_prepared_keys(archive))
    ranks = {key: ranked(i, options.reverse_rank) for i, key in enumerate(logical)}
    google_writer, apple_writer, garmin_writer = (
        storage._upsert_normalized_many,
        apple_normalize.write_rows,
        garmin_normalize.write_rows,
    )

    def assigned(model, rows, default):
        return [{**row, "id": ranks[_logical(model, row, default)]} for row in rows]

    async def google(session, model, rows):
        await google_writer(session, model, assigned(model, rows, GOOGLE))

    async def apple(session, model, rows):
        return await apple_writer(session, model, assigned(model, rows, APPLE))

    async def garmin(session, model, rows):
        return await garmin_writer(session, model, assigned(model, rows, GARMIN))

    execute = AsyncSession.execute
    tables = {name for name, _, _ in logical}

    async def ordered(session, statement, params=None, **kwargs):
        table = getattr(statement, "table", None)
        if table is not None and statement.is_insert and isinstance(params, list):
            if table.name in tables or table.name == RawHealthData.__tablename__:
                assert all("id" in row for row in params)
                params = sorted(
                    params,
                    key=lambda row: row["google_data_point_id"],
                    reverse=options.reverse_load,
                )
        return await execute(session, statement, params, **kwargs)

    with (
        patch.object(storage, "_upsert_normalized_many", google),
        patch.object(apple_normalize, "write_rows", apple),
        patch.object(garmin_normalize, "write_rows", garmin),
        patch.object(AsyncSession, "execute", ordered),
    ):
        await _load_google(sessions, archive, options)
        await _load_apple(sessions, archive, options)
        await _load_garmin(sessions, archive, options)
    await _decisions(sessions, options)
    if choices and options.fixture == "mixture":
        await write_sleep_choices(sessions)
    async with sessions() as session:
        actual = {}
        for name in sorted(tables):
            table = Base.metadata.tables[name]
            for provider, key, identifier in await session.execute(
                select(table.c.provider, table.c.google_data_point_id, table.c.id)
            ):
                actual[name, provider, key] = identifier
        assert actual == ranks, (actual.keys() - ranks.keys(), ranks.keys() - actual.keys())
        assert sorted(actual, key=actual.__getitem__) == list(_order(logical, options.reverse_rank))
    return ranks


async def retained_history(sessions) -> dict[str, list]:
    """Identity, body, hash and event order from the newly written archives."""
    columns = {
        RawHealthData: (
            "id",
            "data_type",
            "google_data_point_id",
            "raw_json",
            "payload_hash",
            "source_start_time",
            "source_end_time",
            "first_seen_at",
            "last_seen_at",
        ),
        AppleRawRecord: ("id", "channel", "kind", "key", "body", "body_sha256", "first_seen_at"),
        GarminApiResponse: ("id", "kind", "fetched_at", "body_sha256", "body_size"),
        GarminRawRecord: (
            "id",
            "kind",
            "key",
            "body",
            "body_sha256",
            "first_seen_at",
            "response_id",
        ),
        GarminRecordObservation: ("id", "raw_record_id", "response_id", "observed_at"),
        GarminDailyProjection: ("id", "source_record_id", "normalized_key", "raw_record_ids"),
        SleepMainChoiceEvent: (
            "id",
            "provider",
            "source",
            "method",
            "start_time",
            "end_time",
            "action",
            "created_at",
        ),
        ManualMeasurementFlagEvent: ("id", "measurement_id", "flag", "action", "created_at"),
    }
    async with sessions() as session:
        return {
            model.__tablename__: [
                [str(value) if isinstance(value, (UUID, datetime)) else value for value in row]
                for row in await session.execute(
                    select(*(getattr(model, attr) for attr in names)).order_by(model.id)
                )
            ]
            for model, names in columns.items()
        }
