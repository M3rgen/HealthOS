from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

import pytest

from app.core.plugin_sdk import ArchiveReaders, resolve_source_binding
from app.core.plugin_types import (
    ArchiveBounds,
    CandidateKey,
    DailyRead,
    DailyValue,
    DeviceCandidate,
    HeartRead,
    LegacySourceBinding,
    ReadWindow,
    SourceAvailability,
    SourceSelection,
)
from app.services.dashboard_views.plugin_devices import (
    device_group,
    device_views,
    match_relayed_devices,
    merge_device_views,
)
from app.services.identities.source_precedence import Policy
from app.services.readers.plugin_reading import (
    BoundReader,
    PluginReaders,
    candidate_key,
    daily_choices,
    heart_choices,
    workout_choices,
)

START = datetime(2026, 10, 25, 0, tzinfo=UTC)
WINDOW = ReadWindow(START, START + timedelta(days=1), "Europe/Brussels")
SOURCE = "SYNTHETIC_SENSOR"
PLUGIN = "example.sensor"
BINDING = resolve_source_binding(
    PLUGIN, "legacy", {"legacy": LegacySourceBinding(PLUGIN, "DIRECT", "direct:", SOURCE)}
)
POLICY = Policy(activity=("GARMIN", SOURCE), health=(SOURCE, "GARMIN"))


def reading(minute, second, value, source=SOURCE):
    return START + timedelta(minutes=minute, seconds=second), value, source


def test_ordered_heart_minutes_keep_the_owners_samples_and_dst_folds():
    first = HeartRead([reading(0, 1, 65), reading(0, 1, 65), reading(0, 42, 67)], SOURCE, True)
    after = HeartRead([reading(0, 20, 68), reading(60, 1, 69)], SOURCE)
    other = HeartRead(
        [reading(0, 1, 99, "GARMIN"), reading(1, 1, 98, "GARMIN")],
        "GARMIN",
        activity_windows=[(START + timedelta(minutes=1), START + timedelta(minutes=2))],
    )
    result = heart_choices([first, after, other], POLICY)
    assert result.samples == [
        reading(0, 1, 65),
        reading(0, 1, 65),
        reading(0, 42, 67),
        reading(1, 1, 98, "GARMIN"),
        reading(60, 1, 69),
    ]
    assert (
        result.samples[0][0].astimezone(ZoneInfo(WINDOW.timezone)).hour
        == result.samples[-1][0].astimezone(ZoneInfo(WINDOW.timezone)).hour
    )
    assert len(first.samples) == 3 and len(after.samples) == 2


def test_two_default_readers_for_one_source_only_fill_missing_minutes():
    first = HeartRead([reading(0, 1, 61), reading(0, 20, 63)], SOURCE)
    second = HeartRead([reading(0, 40, 71), reading(1, 1, 72)], SOURCE)
    assert heart_choices([first, second], POLICY).samples == [
        reading(0, 1, 61),
        reading(0, 20, 63),
        reading(1, 1, 72),
    ]
    assert not heart_choices([first], POLICY).resolve_minutes


def workout(provider, source, key, start, stop, kind="walking"):
    return dict(
        id=key,
        source_code=source,
        provider=provider,
        exercise_type=kind,
        start_time=START + timedelta(minutes=start),
        end_time=START + timedelta(minutes=stop),
        duration_seconds=None,
        calories_kcal=None,
        distance_meters=None,
    )


def relayed_policy(items):
    # The source adapter supplies the matcher. P08 checks and composes its qualified claims.
    pairs = {}
    relayed = [i for i in items if i.provider == "GOOGLE" and i.source == SOURCE]
    for item in items:
        if item.provider != "DIRECT":
            continue
        for other in relayed:
            overlap = min(item.end_time, other.end_time) - max(item.start_time, other.start_time)
            shorter = min(item.end_time - item.start_time, other.end_time - other.start_time)
            if overlap > timedelta() and 2 * overlap >= shorter:
                pairs[candidate_key(item)] = candidate_key(other)
                break
    keys = [candidate_key(i) for i in items]
    return SourceSelection(
        tuple(k for k in keys if k not in pairs), tuple(pairs), tuple(pairs.items())
    )


@pytest.mark.parametrize("direct_start,fold", [(6, False), (5, True)])
def test_half_shorter_ignores_type_and_follows_actual_holder(direct_start, fold):
    direct = workout("DIRECT", SOURCE, "same", direct_start, direct_start + 10, "running")
    relayed = workout("GOOGLE", SOURCE, "same", 0, 10)
    g = workout("GARMIN", "GARMIN", "same", -2, 2)
    result = workout_choices([direct, g, relayed], POLICY, [relayed_policy])
    own, relay, garmin = (
        CandidateKey(x["source_code"], x["provider"], x["id"]) for x in (direct, relayed, g)
    )
    assert dict(result.holders).get(relay) == garmin
    assert (dict(result.holders).get(own) == garmin) == fold
    assert len(result.selected) + len(result.secondary) == 3


def test_equal_start_match_order_uses_record_id_before_provider():
    rows = [
        workout("DIRECT", SOURCE, "own", 2, 12),
        workout("GOOGLE", SOURCE, "z", 0, 10),
        workout("GOOGLE", SOURCE, "a", 0, 10),
    ]
    result = workout_choices(rows, POLICY, [relayed_policy])
    assert result.holders == (
        (CandidateKey(SOURCE, "DIRECT", "own"), CandidateKey(SOURCE, "GOOGLE", "a")),
    )
    assert result == workout_choices(rows[::-1], POLICY, [relayed_policy])


@pytest.mark.parametrize("broken", ["unknown", "cycle", "double", "omitted"])
def test_invalid_source_policy_cannot_remove_alternatives(broken):
    rows = [workout("DIRECT", SOURCE, "1", 0, 5), workout("GOOGLE", SOURCE, "2", 0, 5)]

    def match(items):
        a, b = map(candidate_key, items)
        return {
            "unknown": SourceSelection((a,), (b,), ((b, CandidateKey("x", "x", "x")),)),
            "cycle": SourceSelection((), (a, b), ((a, b), (b, a))),
            "double": SourceSelection((a,), (b,), ((b, a), (b, a))),
            "omitted": SourceSelection((a,)),
        }[broken]

    with pytest.raises(ValueError):
        workout_choices(rows, POLICY, [match])


def test_daily_activity_and_health_keep_source_alternatives_and_measured_zero():
    reads = [
        DailyRead(
            {
                START.date(): {
                    "activity_distance": DailyValue(v, src, prov),
                    "resting_bpm": DailyValue(v, src, prov),
                }
            }
        )
        for src, prov, v in [(SOURCE, "DIRECT", 12), ("GARMIN", "GARMIN", 0)]
    ]
    choices = daily_choices(reads, POLICY)
    assert choices[START.date(), "activity_distance"].value == 0
    assert choices[START.date(), "resting_bpm"].value == 12
    assert choices[START.date(), "activity_distance"].alternatives[0].value == 12


def test_device_merge_retains_members_metadata_latest_data_and_standalone_ids():
    a = DeviceCandidate(
        CandidateKey(SOURCE, "DIRECT", "direct-123"),
        " NEW   Watch ",
        ("2019 Watch",),
        model="S",
        last_data=START,
        record_counts={"steps": 3},
    )
    b = DeviceCandidate(
        CandidateKey(SOURCE, "GOOGLE", "relay"),
        "old",
        ("2019 WATCH",),
        last_data=START - timedelta(days=1),
    )
    c = replace(b, identity=CandidateKey("FITBIT", "GOOGLE", "relay"))
    d = replace(
        a, identity=CandidateKey(SOURCE, "DIRECT", "solo"), name="Tablet", previous_names=()
    )
    match = partial(match_relayed_devices, source=SOURCE, direct="DIRECT", relay="GOOGLE")
    views = merge_device_views([d, c, b, a], [match])
    merged = next(v for v in views if len(v.reports) > 1)
    assert merged.reports == (b, a) and merged.group.last_data == START
    assert merged.group.providers == ("GOOGLE", "DIRECT") and merged.reports[1].record_counts == {
        "steps": 3
    }
    assert {v.group.primary for v in views} == {b.identity, c.identity, d.identity}
    assert views == merge_device_views([a, b, c, d], [match])
    with pytest.raises(ValueError, match="metadata"):
        merge_device_views(
            [a, b], [lambda _: [replace(device_group(b.identity, [b, a]), last_data=None)]]
        )


async def test_readers_receive_their_own_context_and_window_and_validate_source_status():
    visited = []

    async def handler(call, window):
        visited.append((call, window))
        return SourceAvailability(
            SOURCE, "DIRECT", True, ArchiveBounds(date(2024, 1, 1), START.date())
        )

    async def bounds(call, window):
        return (await handler(call, window)).bounds

    async def devices(call, window):
        return [DeviceCandidate(CandidateKey(SOURCE, "DIRECT", "watch"), "Watch")]

    async def daily(call, window):
        return [DailyRead({START.date(): {"steps": DailyValue(3, SOURCE, "DIRECT")}})]

    async def heart(call, window):
        return HeartRead([reading(0, 0, 60)], SOURCE)

    async def workouts(call, window):
        return [workout("DIRECT", SOURCE, "x", 0, 5)]

    context = object()
    reader = BoundReader(
        BINDING,
        context,
        ArchiveReaders("test", heart, workouts, daily, bounds),
        devices,
        handler,
        source_match=relayed_policy,
    )
    registry = PluginReaders([reader])
    assert (await registry.daily(WINDOW))[0].days[START.date()]["steps"].value == 3
    assert len(await registry.heart(WINDOW)) == len(await registry.workouts(WINDOW)) == 1
    assert (await registry.devices(WINDOW))[0].name == "Watch"
    assert (await registry.status(WINDOW))[0].available
    assert (await registry.bounds(WINDOW)).earliest == date(2024, 1, 1)
    assert visited == [(context, WINDOW)] * 2
    assert not await registry.status(replace(WINDOW, sources=("GARMIN",)))
    assert (
        len(
            (
                await registry.workout_selection(
                    WINDOW, [workout("GOOGLE", SOURCE, "x", 0, 5)], POLICY
                )
            ).selected
        )
        == 1
    )
    wrong = PluginReaders([replace(reader, binding=resolve_source_binding("example.other"))])
    with pytest.raises(ValueError, match="identity_mismatch"):
        await wrong.status(WINDOW)
    with pytest.raises(ValueError, match="identity_mismatch"):
        await wrong.workouts(WINDOW)


async def test_device_read_entrypoint_and_repeated_civil_hour():
    zone = ZoneInfo("Europe/Brussels")
    # After the autumn change, 02:10 is later on the timeline than the first 02:45.
    window = ReadWindow(
        datetime(2026, 10, 25, 2, 45, tzinfo=zone),
        datetime(2026, 10, 25, 2, 10, tzinfo=zone, fold=1),
    )
    local = DeviceCandidate(CandidateKey(SOURCE, "DIRECT", "sensor"), "Watch")
    host = DeviceCandidate(CandidateKey(SOURCE, "GOOGLE", "relay"), "WATCH")

    async def devices(call, window):
        return [local]

    policy = partial(match_relayed_devices, source=SOURCE, direct="DIRECT", relay="GOOGLE")
    registry = PluginReaders(
        [
            BoundReader(
                BINDING, object(), ArchiveReaders("test"), devices=devices, merge_devices=policy
            )
        ]
    )
    merged = await device_views(registry, window, [host])
    assert len(merged) == 1 and merged[0].reports == (host, local)
    row = workout("DIRECT", SOURCE, "dst", 0, 5) | {
        "start_time": window.start,
        "end_time": window.stop,
    }
    assert workout_choices([row], POLICY).selected == (CandidateKey(SOURCE, "DIRECT", "dst"),)
