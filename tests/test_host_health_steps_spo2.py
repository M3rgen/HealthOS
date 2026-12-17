"""The health SDK uses the same daily observations as the dashboard."""

import json
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from struct import pack
from zoneinfo import ZoneInfo

import pytest
from apple_norm_records import PHONE, hae_metric, quantity, stamp
from derived_records import point, steps, store, summary
from sqlalchemy import select, update
from test_apple_readers import ingest
from test_google_platform_daily import DST_DAYS
from test_host_health_read import DAY, NOW, apple_raw_id, at, google_raw_id, host_read, settings

from app.core import plugin_health_contract as health
from app.core.normalization import payload_hash
from app.core.providers import APPLE, DEMO, GARMIN, GOOGLE, HEALTH_KIT
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import OxygenSaturation, Steps
from app.models.identity_tables import RawHealthDataSupersession
from app.models.raw_versions import RawHealthDataVersion
from app.models.state import RawHealthData
from app.plugin_health_context import _issue
from app.services.dashboard_views import dashboard_data
from app.services.identities import Policy
from app.services.providers.apple_archive import write_records
from app.services.readers import DashboardQuery, digest

OXYGEN = "daily-oxygen-saturation"
DAY_AFTER = DAY + timedelta(days=1)
METRICS = (
    ("steps", "count", "daily_step_total", "totalSteps", Decimal("12.375")),
    ("spo2", "percent", "daily_average", "averageSpO2", Decimal("17.625")),
)


async def issued(sessions, metric, **kwargs):
    data, trace = await host_read(sessions, metric, **kwargs)
    window = health.CivilWindow(**data["window"])
    invocation = health.Invocation(
        "example.daily", 1, "synthetic", "metric", health.window_bounds(window, now=NOW)
    )
    ledger = health.ReceiptLedger(invocation)
    reply = _issue(ledger, data, trace)
    assert health.decode_health(health.encode_health(reply)) == reply
    read, _ = ledger.lookup(reply.ref, invocation=invocation)
    return reply, read


def projection(metric, provider, key, value, *, day=DAY):
    fields = {
        "provider": provider,
        "google_data_point_id": key,
        "source_record_id": f"{metric}:{day}",
    }
    begin = at(0) + (day - DAY)
    if metric == "steps":
        return Steps(**fields, count=value, start_time=begin, end_time=begin + timedelta(days=1))
    return OxygenSaturation(**fields, spo2=value, timestamp=begin)


async def published(
    session, metric, field, value, *, key="synthetic:published", day=DAY, source_value=None
):
    body = {field: float(value) if source_value is None else source_value}
    if metric == "spo2":
        body["lowestSpO2"] = 2
    raw = GarminRawRecord(
        kind=metric, key=str(day), body=body, body_sha256=payload_hash(body), first_seen_at=NOW
    )
    session.add(raw)
    await session.flush()
    session.add_all(
        [
            projection(metric, GARMIN, key, value, day=day),
            GarminDailyProjection(
                source_record_id=f"{metric}:{day}",
                normalized_key=key,
                raw_record_ids={metric: raw.id},
            ),
        ]
    )
    return f"raw.garmin.{raw.id}.{raw.body_sha256}"


async def assert_board(sessions, metric, row, *, policy=None, apple=True, day=DAY, zone="UTC"):
    async with sessions() as session:
        board = await dashboard_data(
            session,
            query=DashboardQuery(day, 1, zone),
            settings=settings(apple),
            policy=policy or Policy(),
        )
    [selected] = board["days"]
    assert row.date == day.isoformat()
    assert row.value == selected[metric]
    source = selected["sources"][metric]
    code = source["source"]
    if row.selected is None:
        assert code is None
        return
    provider = code if code in (GARMIN, DEMO) else GOOGLE
    assert (row.selected.source, row.selected.provider) == (code, source.get("provider", provider))


@pytest.mark.parametrize("metric,unit,definition,field,value", METRICS)
@pytest.mark.parametrize("provider", [GARMIN, DEMO])
async def test_garmin_and_demo_keep_normalized_value_and_its_witness(
    sessions, metric, unit, definition, field, value, provider
):
    async with sessions.begin() as session:
        if provider == GARMIN:
            expected = await published(session, metric, field, value)
            pending = {field: -1}
            session.add(
                GarminRawRecord(
                    kind=metric,
                    key=str(DAY),
                    body=pending,
                    body_sha256=payload_hash(pending),
                    first_seen_at=NOW + timedelta(seconds=1),
                )
            )
        else:
            session.add(projection(metric, provider, "synthetic:demo", value))
            expected = None
    reply, read = await issued(sessions, metric)
    [row], [member] = reply.rows, read.members
    assert (row.value, row.unit, row.definition) == (float(value), unit, definition)
    assert row.selected.provider == provider
    await assert_board(sessions, metric, row)
    if expected is None:
        assert row.evidence.ids[0].startswith(f"projection.demo.{metric}.")
        assert member.validation_branch is None
    else:
        assert read.evidence_ids == ((expected,),)
        assert member.validation_branch == f"{metric}.{field}"
        assert row.method_version == f"garmin/{metric}/published_normalized/1"


async def test_google_step_midnight_overlap_zero_and_redaction(sessions):
    private = " zed Synthetic platform "
    earlier = "ZED SYNTHETIC PLATFORM"
    sources = ({"platform": private}, {"platform": earlier})
    await store(
        sessions,
        "steps",
        steps("shared", 10, at(23), at(23) + timedelta(hours=2), sources[0]),
        steps("overlap", 0.75, at(23), at(23) + timedelta(minutes=30), sources[1]),
        steps("zero", 0, at(23) + timedelta(hours=2), source=sources[1]),
        steps("other", 0, at(23), source={"platform": HEALTH_KIT}),
    )
    policy = Policy(health=(earlier, HEALTH_KIT))
    kwargs = {"policy": policy, "until": DAY_AFTER + timedelta(days=1)}
    reply, read = await issued(sessions, "steps", **kwargs)
    assert [row.value for row in reply.rows] == [6, 5]
    async with sessions() as session:
        ids = {
            record.google_data_point_id.rsplit("/", 1)[-1]: google_raw_id(record)
            for record in await session.scalars(select(RawHealthData))
        }
    assert tuple(map(set, read.evidence_ids)) == (
        {ids["shared"], ids["overlap"]},
        {ids["shared"], ids["zero"]},
    )
    assert reply.rows[0].selected.source == "OTHER." + digest("source", private)[:16]
    assert private.encode() not in health.encode_health(reply)
    for day in (DAY, DAY_AFTER):
        single, _ = await issued(sessions, "steps", first=day, policy=policy)
        corresponding = reply.rows[(day - DAY).days]
        assert replace(single.rows[0], ref=corresponding.ref) == corresponding
    coverage, _ = await issued(sessions, "steps", coverage=True, **kwargs)
    assert coverage.evidence.count == 3
    other, _ = await issued(sessions, "steps", policy=Policy(health=(HEALTH_KIT, earlier)))
    assert other.rows[0].value == 0


async def test_apple_steps_include_losing_devices_and_channels(sessions):
    first = quantity("StepCount", 21, "count", at(7), at(8))
    await ingest(sessions, first)
    before, _ = await issued(sessions, "steps")
    loser = quantity("StepCount", 0, "count", at(7), at(8), source=PHONE)
    other_channel = hae_metric("step_count", "count", {"qty": 1, "date": stamp(at(7))})
    await ingest(sessions, loser, other_channel)
    after, trace = await issued(sessions, "steps")
    [row] = after.rows
    assert row.selected.provider == APPLE
    assert row.value == before.rows[0].value == 21
    assert row.method_version == "apple/steps/device_channel_selection/1"
    async with sessions() as session:
        raw = (await session.scalars(select(AppleRawRecord))).all()
    assert set(trace.evidence_ids[0]) == {apple_raw_id(record) for record in raw}
    assert len(raw) == 3
    await assert_board(sessions, "steps", row)


@pytest.mark.parametrize("apple_value,apple_expected", [(0, None), (0.97, 97)])
async def test_spo2_definitions_and_witnesses_follow_selected_archive(
    sessions, apple_value, apple_expected
):
    await store(
        sessions,
        OXYGEN,
        summary(
            OXYGEN, "alias", DAY, {"platform": HEALTH_KIT}, averagePercentage=101, percentage=7
        ),
    )
    await ingest(
        sessions,
        quantity("OxygenSaturation", 0.125, "%", at(7)),
        quantity("OxygenSaturation", 97, "%", at(7), source=PHONE),
        quantity("OxygenSaturation", 41, "%", at(8)),
        quantity("OxygenSaturation", 59, "%", at(9)),
        quantity("OxygenSaturation", apple_value, "%", at(7) + timedelta(days=1)),
    )
    reply, read = await issued(
        sessions, "spo2", until=DAY_AFTER + timedelta(days=1), cutoff=at(0) + timedelta(days=1)
    )
    google, apple = reply.rows
    assert (google.value, google.definition, google.selected.provider) == (
        101,
        "daily_average",
        GOOGLE,
    )
    assert google.method_version == "google/spo2/averagePercentage/1"
    if apple_expected is None:
        assert apple.value is apple.definition is apple.selected is None
    else:
        assert (apple.value, apple.definition, apple.selected.provider) == (
            apple_expected,
            "mean_distinct_timestamps",
            APPLE,
        )
    assert reply.coverage.partial_today
    assert reply.coverage.today_with_value is (apple_expected is not None)
    assert tuple(len(ids) for ids in read.evidence_ids) == (1, int(apple_expected is not None))
    await assert_board(sessions, "spo2", google)
    await assert_board(sessions, "spo2", apple, day=DAY_AFTER)


@pytest.mark.parametrize("metric,unit,definition,field,value", METRICS)
async def test_new_measurement_missing_day_and_disabled_apple(
    sessions, metric, unit, definition, field, value
):
    reply, read = await issued(sessions, metric, apple=False)
    [row] = reply.rows
    assert row.unit == unit and row.value is row.definition is row.selected is None
    assert row.missing_reason == "no_selected_measurement"
    assert read.evidence_ids == ((),)
    assert {entry.archive for entry in reply.scope.skipped} == {"apple", "fit"}


@pytest.mark.parametrize("zone,day,hours,_shares", DST_DAYS)
async def test_google_steps_civil_day_spans_offset_changes(sessions, zone, day, hours, _shares):
    clock = ZoneInfo(zone)
    begin = datetime.combine(day, time.min, clock).astimezone(UTC)
    end = begin + timedelta(hours=hours)
    await store(sessions, "steps", steps("local-day", 81, begin, end))
    reply, read = await issued(sessions, "steps", first=day, zone=zone, apple=False)
    [row] = reply.rows
    assert row.value == 81
    await assert_board(sessions, "steps", row, apple=False, day=day, zone=zone)
    async with sessions() as session:
        raw = (await session.scalars(select(RawHealthData))).one()
    assert read.evidence_ids == ((google_raw_id(raw),),)


@pytest.mark.parametrize(
    "excluded", ["deleted", "raw_quarantine", "normalized_quarantine", "superseded"]
)
async def test_google_step_correction_and_eligibility_select_current_raw(sessions, excluded):
    hidden = steps("hidden", 99, at(2))
    await store(sessions, "steps", hidden, steps("changing", 13, at(2)))
    before, read = await issued(sessions, "steps", apple=False)
    assert before.rows[0].value == 112
    await store(
        sessions,
        "steps",
        steps("changing", 19, at(2)),
        steps("bad-interval", 75, at(6), at(5)),
    )
    async with sessions.begin() as session:
        raws = {
            record.google_data_point_id.rsplit("/", 1)[-1]: record
            for record in (await session.scalars(select(RawHealthData))).all()
        }
        older, current = raws["hidden"], raws["changing"]
        if excluded == "deleted":
            older.source_deleted_at = NOW
        elif excluded == "raw_quarantine":
            older.is_quarantined = True
        elif excluded == "normalized_quarantine":
            await session.execute(
                update(Steps)
                .where(Steps.google_data_point_id == hidden["name"])
                .values(is_quarantined=True)
            )
        else:
            session.add(
                RawHealthDataSupersession(
                    old_raw_id=older.id,
                    new_raw_id=current.id,
                    data_type="steps",
                    old_google_data_point_id=older.google_data_point_id,
                    new_google_data_point_id=current.google_data_point_id,
                    reason="duplicate",
                    old_fingerprint="c" * 64,
                    new_fingerprint="c" * 64,
                    same_reading=True,
                    new_payload_hash=current.payload_hash,
                )
            )
        version = (await session.scalars(select(RawHealthDataVersion))).one()
        previous_id = f"raw.google.{current.id}.{version.payload_hash}"
        current_id = google_raw_id(current)
    assert previous_id in read.evidence_ids[0] and previous_id != current_id
    after, read = await issued(sessions, "steps", apple=False)
    assert after.rows[0].value == 19
    assert read.evidence_ids == ((current_id,),)


@pytest.mark.parametrize("metric,unit,definition,field,value", METRICS)
@pytest.mark.parametrize("end", ["zero", "negative"])
async def test_garmin_new_published_sign_replaces_old_winner(
    sessions, metric, unit, definition, field, value, end
):
    async with sessions.begin() as session:
        await published(session, metric, field, value)
        body = {"movement": {"totalSteps": 822}, "lowestSpO2": 91}
        session.add(
            GarminRawRecord(
                kind="daily-summaries",
                key=str(DAY),
                body=body,
                body_sha256=payload_hash(body),
                first_seen_at=NOW,
            )
        )
    assert (await issued(sessions, metric))[0].rows[0].value == float(value)
    async with sessions.begin() as session:
        zero_id = await published(
            session,
            metric,
            field,
            0,
            key="synthetic:revision",
            source_value="-1e-1000" if end == "negative" else 0,
        )
    reply, read = await issued(sessions, metric)
    [row] = reply.rows
    measured = end == "zero" and metric == "steps"
    assert row.value == (0 if measured else None)
    assert read.evidence_ids == ((zero_id,) if measured else (),)


@pytest.mark.parametrize("iana", [None, "UTC"])
async def test_apple_step_daily_coverage_retains_partial_but_excludes_masked_terms(sessions, iana):
    next_day = at(0) + timedelta(days=1)
    day_point = {"date": stamp(at(0)), "qty": 24, "source": "Synthetic A"}
    if iana:
        day_point["timeZone"] = iana
    daily = hae_metric("step_count", "count", day_point, aggregation="days")
    covered = hae_metric(
        "step_count",
        "count",
        {"date": stamp(at(14)), "qty": 300, "source": "Synthetic A"},
        aggregation="hours",
    )
    crossing = hae_metric(
        "step_count",
        "count",
        {
            "start": stamp(at(23)),
            "end": stamp(next_day + timedelta(hours=2)),
            "qty": 9,
            "source": "Synthetic A",
        },
        aggregation="hours",
    )
    await ingest(sessions, daily, covered, crossing)
    reply, read = await issued(sessions, "steps", until=DAY_AFTER + timedelta(days=1))
    assert [row.value for row in reply.rows] == [24, 6]
    async with sessions() as session:
        ids = {
            raw.key: apple_raw_id(raw)
            for raw in (await session.scalars(select(AppleRawRecord))).all()
        }
    assert read.evidence_ids == ((ids[daily.key],), (ids[crossing.key],))


async def test_apple_step_offset_mask_can_come_from_another_display_day(sessions):
    daily = hae_metric(
        "step_count",
        "count",
        {"date": stamp(at(0)), "qty": 500, "source": "Synthetic A"},
        aggregation="days",
    )
    masked = hae_metric(
        "step_count",
        "count",
        {"date": stamp(at(1)), "qty": 200, "source": "Synthetic A"},
        aggregation="hours",
    )
    visible = quantity("StepCount", 17, "count", at(1), at(2))
    await ingest(sessions, daily, masked, visible)
    preceding = DAY - timedelta(days=1)
    reply, read = await issued(
        sessions, "steps", first=preceding, until=DAY_AFTER, zone="US/Hawaii"
    )
    assert [row.value for row in reply.rows] == [17, 500]
    async with sessions() as session:
        ids = {
            raw.key: apple_raw_id(raw)
            for raw in (await session.scalars(select(AppleRawRecord))).all()
        }
    assert set(read.evidence_ids[0]) == {ids[daily.key], ids[visible.key]}
    assert read.evidence_ids[1] == (ids[daily.key],)


async def broken_step_metadata(sessions, *, offset_mask=False):
    point = {"date": stamp(at(0)), "qty": 24, "source": "Synthetic bucket"}
    latest = {**point, "qty": 38}
    if not offset_mask:
        point["timeZone"] = "UTC"
        latest["timeZone"] = "Etc/GMT-12"
    initial = hae_metric("step_count", "count", point, aggregation="days")
    newer = hae_metric("step_count", "count", latest, aggregation="days")
    assert newer.key == initial.key
    await ingest(sessions, initial)
    async with sessions.begin() as session:
        broken = replace(newer, digest="b" * 63)
        assert await write_records(session, [broken]) == [broken]
    if offset_mask:
        await ingest(
            sessions,
            hae_metric(
                "step_count",
                "count",
                {"date": stamp(at(1)), "qty": 200, "source": point["source"]},
                aggregation="hours",
            ),
            quantity("StepCount", 17, "count", at(1), at(2)),
        )


@pytest.mark.parametrize("offset_mask", [False, True])
@pytest.mark.parametrize("coverage", [False, True])
async def test_apple_steps_require_used_metadata_only_when_selected(
    sessions, offset_mask, coverage
):
    await broken_step_metadata(sessions, offset_mask=offset_mask)
    day, zone = (DAY - timedelta(days=1), "US/Hawaii") if offset_mask else (DAY, "UTC")
    async with sessions() as session:
        board = await dashboard_data(
            session,
            query=DashboardQuery(day, 1, zone),
            settings=settings(),
            policy=Policy(),
        )
    assert board["days"][0]["steps"] == (17 if offset_mask else 12)
    options = {"first": day, "zone": zone, "coverage": coverage}
    with pytest.raises(ValueError, match="^read_context_unavailable$"):
        await issued(sessions, "steps", **options)

    await store(sessions, "steps", steps("synthetic-fallback", 57, at(1)))
    _, read = await issued(sessions, "steps", **options)
    [member] = read.members
    assert member.selected.provider == GOOGLE and member.value == 57


@pytest.mark.parametrize("metric", ["steps", "spo2"])
async def test_apple_ambiguous_raw_versions_keep_a_projection_witness(sessions, metric):
    name = "step_count" if metric == "steps" else "blood_oxygen_saturation"
    unit = "count" if metric == "steps" else "%"
    aggregation = "days" if metric == "steps" else None
    point = {"date": stamp(at(7)), "qty": 23, "source": "Synthetic watch"}
    initial = hae_metric(name, unit, point, aggregation=aggregation)
    await ingest(sessions, initial)
    original, initial_read = await issued(sessions, metric)
    newer = hae_metric(
        name,
        unit,
        {**point, "qty": 63, "device": "Synthetic changed device"},
        aggregation=aggregation,
    )
    assert newer.key == initial.key
    async with sessions.begin() as session:
        assert await write_records(session, [newer]) == [newer]
        raw = (
            await session.scalars(
                select(AppleRawRecord).where(AppleRawRecord.body_sha256 == newer.digest)
            )
        ).one()
        metadata = apple_raw_id(raw)
        if metric == "steps":
            row = (await session.scalars(select(Steps))).one()
            kind, field, value = "steps", "count", row.count
            times = (row.start_time, row.end_time)
        else:
            row = (await session.scalars(select(OxygenSaturation))).one()
            kind, field, value = "oxygen-saturation", "spo2", row.spo2
            times = (row.timestamp,)
        identifier = str(row.id)
    stamps = [
        moment.replace(tzinfo=UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
        for moment in times
    ]
    fields = [[field, ["f", pack(">d", float(value)).hex()]]]
    tree = ["projection", 1, ["apple", kind, identifier, fields, stamps]]
    version = sha256(json.dumps(tree, separators=(",", ":")).encode()).hexdigest()
    expected_ids = {f"projection.apple.{kind}.{identifier}.{version}"}
    if metric == "steps":
        expected_ids.add(metadata)

    after, read = await issued(sessions, metric)
    assert after.rows[0].value == original.rows[0].value == 23
    assert not set(read.evidence_ids[0]).intersection(initial_read.evidence_ids[0])
    assert set(read.evidence_ids[0]) == expected_ids


@pytest.mark.parametrize("field", ["averagePercentage", "percentage", "average"])
async def test_google_spo2_uses_first_eligible_daily_alias_and_ignores_samples(sessions, field):
    await store(
        sessions,
        OXYGEN,
        summary(OXYGEN, "first", DAY, **{field: 100}),
        summary(OXYGEN, "unresolved", DAY, minimumPercentage=1, sleepPercentage=2),
    )
    await store(
        sessions,
        "oxygen-saturation",
        point(
            "oxygen-saturation",
            "instant",
            {"sampleTime": {"physicalTime": at(7).isoformat()}, "percentage": 7},
        ),
    )
    before, _ = await issued(sessions, "spo2", apple=False)
    assert before.rows[0].value == 100
    assert before.rows[0].method_version == f"google/spo2/{field}/1"
    await store(
        sessions,
        OXYGEN,
        summary(OXYGEN, "first", DAY, averagePercentage=-1, percentage=11, average=13),
    )
    after, _ = await issued(sessions, "spo2", apple=False)
    assert after.rows[0].value == 11
    assert after.rows[0].method_version == "google/spo2/percentage/1"


async def test_apple_spo2_averages_only_first_finite_value_at_each_instant(sessions):
    first = quantity("OxygenSaturation", 0.121, "%", at(7))
    duplicate = quantity("OxygenSaturation", 71.4, "%", at(7), source=PHONE)
    second = quantity("OxygenSaturation", 49.103, "%", at(8))
    third = quantity("OxygenSaturation", 0.625, "%", at(9))
    await ingest(sessions, first, duplicate, second, third)
    winner = min(first, duplicate, key=lambda record: record.key)
    expected = round(((12.1 if winner is first else 71.4) + 49.103 + 62.5) / 3, 3)
    reply, read = await issued(sessions, "spo2")
    [row] = reply.rows
    assert row.value == expected
    await assert_board(sessions, "spo2", row)
    async with sessions() as session:
        ids = {
            raw.key: apple_raw_id(raw)
            for raw in (await session.scalars(select(AppleRawRecord))).all()
        }
    assert set(read.evidence_ids[0]) == {ids[record.key] for record in (winner, second, third)}


@pytest.mark.parametrize("wide", [19, 20])
async def test_apple_step_disjoint_devices_keep_every_candidate_even_on_ties(sessions, wide):
    intervals = [
        quantity("StepCount", 10, "count", at(7), at(7) + timedelta(minutes=20)),
        quantity("StepCount", 10, "count", at(7) + timedelta(minutes=20), at(8)),
        quantity("StepCount", wide, "count", at(7), at(8), source=PHONE),
        quantity("StepCount", -7, "count", at(9), at(10)),
    ]
    await ingest(sessions, *intervals)
    reply, read = await issued(sessions, "steps")
    [row] = reply.rows
    assert row.value == 20
    await assert_board(sessions, "steps", row)
    async with sessions() as session:
        origins = (await session.scalars(select(AppleRawRecord))).all()
    admitted = {record.key for record in intervals[:3]}
    assert set(read.evidence_ids[0]) == {
        apple_raw_id(raw) for raw in origins if raw.key in admitted
    }
    assert len(origins) == 4


async def test_apple_step_measured_zero_carries_an_accepted_candidate(sessions):
    await ingest(sessions, quantity("StepCount", 0, "count", at(8), at(9)))
    reply, read = await issued(sessions, "steps")
    [row] = reply.rows
    assert row.value == 0 and row.evidence.count == 1 and row.missing_reason is None
    assert read.evidence_ids == (row.evidence.ids,)


@pytest.mark.parametrize("metric,unit,definition,field,value", METRICS)
async def test_daily_relay_ties_and_source_priority_use_the_dashboard_winner(
    sessions, metric, unit, definition, field, value
):
    band, relay = {"platform": "FITBIT"}, {"platform": HEALTH_KIT}
    if metric == "steps":
        await store(
            sessions,
            "steps",
            steps("band", 11, at(6), source=band),
            steps("relay", 23, at(7), source=relay),
        )
        await ingest(sessions, quantity("StepCount", 79, "count", at(8), at(9)))
    else:
        await store(
            sessions,
            OXYGEN,
            summary(OXYGEN, "band", DAY, band, average=11),
            summary(OXYGEN, "relay", DAY, relay, average=23),
        )
        await ingest(sessions, quantity("OxygenSaturation", 79, "%", at(8)))
    async with sessions.begin() as session:
        await published(session, metric, field, value)
    for order, provider, expected in (
        (("FITBIT", HEALTH_KIT, GARMIN), GOOGLE, 11),
        ((HEALTH_KIT, "FITBIT", GARMIN), GOOGLE, 23),
        ((GARMIN, HEALTH_KIT, "FITBIT"), GARMIN, float(value)),
    ):
        policy = Policy(health=order)
        reply, _ = await issued(sessions, metric, policy=policy)
        [row] = reply.rows
        assert (row.value, row.unit, row.definition) == (expected, unit, definition)
        assert (row.selected.source, row.selected.provider) == (order[0], provider)
        await assert_board(sessions, metric, row, policy=policy)
